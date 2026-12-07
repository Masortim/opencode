// The virtual model speaks a common text/function subset. Keep tool semantics intact:
// omit only no-op defaults; skip an incompatible model instead of weakening its schema.
const object = (value) => value !== null && typeof value === "object" && !Array.isArray(value)
const named = (value) => typeof value === "string" && value.length > 0 && value.length <= 256
const choiceKind = (choice) => typeof choice === "string" ? choice : choice?.type === "function" ? "tool" : undefined
const hasTools = (request) => Boolean(request.tools?.length)
const tuning = ["temperature", "top_p", "stop", "seed"]

export function validateRequest(body) {
  const invalid = { type: "invalid_request_error", message: "Expected model=auto and a valid OpenAI text/function-tool conversation" }
  if (!object(body) || body.model !== "auto" || !Array.isArray(body.messages) || !body.messages.length ||
      body.stream !== undefined && typeof body.stream !== "boolean" ||
      [body.max_tokens, body.max_completion_tokens].some((v) => v !== undefined && (!Number.isInteger(v) || v < 1 || v > 131072)) ||
      body.parallel_tool_calls !== undefined && typeof body.parallel_tool_calls !== "boolean" ||
      body.temperature !== undefined && (!Number.isFinite(body.temperature) || body.temperature < 0 || body.temperature > 2) ||
      body.top_p !== undefined && (!Number.isFinite(body.top_p) || body.top_p < 0 || body.top_p > 1) ||
      body.seed !== undefined && !Number.isSafeInteger(body.seed) ||
      body.stop !== undefined && typeof body.stop !== "string" && (!Array.isArray(body.stop) || body.stop.length > 4 || body.stop.some((v) => typeof v !== "string"))) return invalid
  if (body.tools !== undefined && (!Array.isArray(body.tools) || body.tools.length > 128 || body.tools.some((tool) =>
    !object(tool) || tool.type !== "function" || !object(tool.function) || !named(tool.function.name) ||
    tool.function.description !== undefined && typeof tool.function.description !== "string" ||
    tool.function.parameters !== undefined && !object(tool.function.parameters) ||
    tool.function.strict !== undefined && typeof tool.function.strict !== "boolean"))) return invalid
  const names = new Set((body.tools || []).map((tool) => tool.function.name))
  if (names.size !== (body.tools?.length || 0)) return invalid
  if (body.tool_choice !== undefined) {
    const kind = choiceKind(body.tool_choice)
    if (!["auto", "none", "required", "tool"].includes(kind) ||
        ["required", "tool"].includes(kind) && !hasTools(body) ||
        kind === "tool" && !names.has(body.tool_choice.function?.name)) return invalid
  }
  const pending = new Set()
  for (const message of body.messages) {
    if (!object(message) || !["system", "developer", "user", "assistant", "tool"].includes(message.role)) return invalid
    if (Array.isArray(message.content) && message.content.some((part) => !object(part) || part.type !== "text")) {
      return { type: "unsupported_media", message: "Auto Free currently supports text and JSON function tools only" }
    }
    if (typeof message.content !== "string" && !(message.role === "assistant" && message.content == null) &&
        !(Array.isArray(message.content) && message.content.every((part) => typeof part.text === "string"))) return invalid
    if (message.name !== undefined && !named(message.name)) return invalid
    if (message.role === "tool") {
      if (!pending.delete(message.tool_call_id)) return invalid
    } else {
      if (pending.size) return invalid // do not replay orphaned/unfinished tool exchanges
      if (message.tool_calls !== undefined) {
        if (message.role !== "assistant" || !Array.isArray(message.tool_calls) || !message.tool_calls.length) return invalid
        for (const call of message.tool_calls) {
          if (!object(call) || !named(call.id) || pending.has(call.id) || call.type !== "function" ||
              !object(call.function) || !named(call.function.name) || typeof call.function.arguments !== "string") return invalid
          pending.add(call.id)
        }
      }
    }
  }
  return pending.size ? invalid : null
}

export function compatibleRequest(candidate, request) {
  const capabilities = candidate.capabilities || {}
  const parameters = candidate.parameters
  if (tuning.some((key) => request[key] !== undefined && (capabilities[key] === false || parameters && !parameters.includes(key)))) return false
  if (!hasTools(request)) return true
  const kind = choiceKind(request.tool_choice)
  if (kind && kind !== "auto" && (capabilities.toolChoice && !capabilities.toolChoice.includes(kind) || parameters && !parameters.includes("tool_choice"))) return false
  if (request.parallel_tool_calls === false && (capabilities.parallelTools === false || parameters && !parameters.includes("parallel_tool_calls"))) return false
  if (request.tools.some((tool) => tool.function.strict === true) && capabilities.strictTools === false) return false
  return true
}

export function adaptRequest(candidate, request) {
  if (!compatibleRequest(candidate, request)) throw new Error("Model is incompatible with the requested parameters/tool semantics")
  const compatibility = candidate.compatibility || {}
  const body = Object.fromEntries(["stream", ...tuning].filter((key) => request[key] !== undefined).map((key) => [key, request[key]]))
  body.model = candidate.id
  body.messages = (request.messages || []).map((message) => {
    const lowered = { role: message.role === "developer" ? "system" : message.role, content: Array.isArray(message.content) ? message.content.map((part) => part.text).join("") : message.content }
    for (const key of ["name", "tool_calls", "tool_call_id", "refusal"]) if (message[key] !== undefined) lowered[key] = message[key]
    if (message.role === "assistant") {
      // Match the upstream adapter's requirement for reasoning-model tool history.
      // Never invent reasoning text; preserve supplied text or send the required empty field.
      const field = compatibility.reasoningField
      if (field) lowered[field] = message[field] ?? message.reasoning_content ?? message.reasoning ?? message.reasoning_text ?? ""
      else for (const key of ["reasoning_content", "reasoning", "reasoning_text", "reasoning_details", "reasoning_opaque"]) if (message[key] !== undefined) lowered[key] = message[key]
    }
    return lowered
  })
  if (hasTools(request)) {
    body.tools = request.tools.map((tool) => ({ type: "function", function: {
      name: tool.function.name,
      ...(tool.function.description !== undefined ? { description: tool.function.description } : {}),
      ...(tool.function.parameters !== undefined ? { parameters: tool.function.parameters } : {}),
      // false is the non-strict default; some compatible APIs reject the field itself.
      // true is a constraint, NOT a default: it must never be removed or coerced to false.
      ...(tool.function.strict === true ? { strict: true } : {}),
    } }))
    if (request.tool_choice !== undefined && request.tool_choice !== "auto") body.tool_choice = request.tool_choice
    if (request.parallel_tool_calls !== undefined && !(request.parallel_tool_calls === true &&
        (candidate.capabilities?.parallelTools === false || candidate.parameters && !candidate.parameters.includes("parallel_tool_calls")))) body.parallel_tool_calls = request.parallel_tool_calls
  } else if (request.tools) body.tools = [] // some APIs need an empty list when replaying tool history
  const maxField = compatibility.maxTokensField || (candidate.provider === "opencode" ? "max_completion_tokens" : "max_tokens")
  body[maxField] = Math.min(request.max_tokens || request.max_completion_tokens || 8192, candidate.output, 8192)
  if (body.stream && compatibility.streamUsage !== false) body.stream_options = { include_usage: true }
  return body
}

// Error bodies can echo prompts, schemas and credentials. Inspect them only in memory;
// diagnostics use fixed categories and allowlisted codes/parameter paths, never raw text.
const codes = new Set(["invalid_request_error", "invalid_request", "invalid_json", "invalid_json_schema", "invalid_tool_schema", "invalid_function_parameters", "unsupported_parameter", "unsupported_value", "unsupported_feature", "context_length_exceeded", "context_window_exceeded", "max_context_length", "prompt_too_long", "input_too_long", "content_filter", "content_policy_violation", "moderation_blocked", "rate_limit_exceeded", "rate_limit_error", "insufficient_quota", "invalid_api_key", "authentication_error", "permission_denied", "model_not_found"])
const parameters = new Set(["tools", "messages", "tool_choice", "parallel_tool_calls", "max_tokens", "max_completion_tokens", "stream_options", "temperature", "top_p", "stop", "seed", "reasoning_content", "reasoning", "reasoning_text"])
const pathParts = new Set([...parameters, "function", "parameters", "strict", "properties", "required", "additionalProperties", "items", "anyOf", "oneOf", "allOf", "type", "role", "content", "tool_calls", "tool_call_id", "include_usage"])
function safeParameter(value) {
  if (typeof value !== "string") return undefined
  const parts = value.replace(/\[(\d+)\]/g, ".$1").split(".")
  if (!parameters.has(parts[0])) return undefined
  return parts.length <= 12 && parts.every((part) => pathParts.has(part) || /^\d{1,4}$/.test(part)) ? parts.join(".") : parts[0]
}
function errorInfo(input) {
  let value = input
  if (typeof value === "string") { try { value = JSON.parse(value) } catch { return { text: value.slice(0, 65536) } } }
  const error = value?.error ?? value
  if (typeof error === "string") return { text: error.slice(0, 65536) }
  if (!object(error)) return { text: "" }
  const status = [error.status, error.status_code, error.code].map(Number).find((value) => Number.isInteger(value) && value >= 400 && value <= 599)
  const info = { text: typeof error.message === "string" ? error.message.slice(0, 65536) : "", code: error.code, type: error.type, status, parameter: safeParameter(error.param ?? error.parameter) }
  // OpenRouter wraps the provider's error under metadata.raw. Do not publish that raw body.
  if (typeof error.metadata?.raw === "string") {
    let raw
    try { raw = JSON.parse(error.metadata.raw.slice(0, 65536)) } catch {}
    const nested = raw?.error ?? raw
    if (object(nested)) {
      if (typeof nested.message === "string") info.text += "\n" + nested.message.slice(0, 65536)
      info.code = nested.code ?? info.code
      info.type = nested.type ?? info.type
      info.parameter = safeParameter(nested.param) ?? info.parameter
    }
  }
  return info
}
export function upstreamFailure(model, status, input) {
  const info = errorInfo(input)
  const code = [info.code, info.type].filter((value) => typeof value === "string").map((value) => value.toLowerCase()).find((value) => codes.has(value))
  const text = `${[info.code, info.type].filter((value) => typeof value === "string").join(" ")}\n${info.text}`
  if (!(Number.isInteger(status) && status >= 400 && status <= 599)) {
    status = info.status ?? (
      ["rate_limit_exceeded", "rate_limit_error", "insufficient_quota"].includes(code) ? 429 :
      ["invalid_api_key", "authentication_error"].includes(code) ? 401 :
      code === "permission_denied" ? 403 : code === "model_not_found" ? 404 : code || /invalid (?:request|tool schema|json schema|conversation)|bad request/i.test(text) ? 400 : 502)
  }
  let reason = "upstream_unavailable", retryable = true
  if (/content[_ -]?(?:policy[_ -]?violation|filter)|moderation[_ -]?blocked|blocked (?:by|due to) (?:the )?(?:safety|content)|violat(?:es|ion of).*content policy/i.test(text)) {
    reason = "content_policy_rejection"; retryable = false
  } else if ([400, 413, 422].includes(status)) {
    if (code === "invalid_json") { reason = "invalid_request"; retryable = false }
    else if (/context_length_exceeded|context_window_exceeded|max_context_length|prompt_too_long|input_too_long|(?:context (?:length|window)|input tokens|prompt length).*(?:exceed|too (?:long|large)|limit)|(?:exceed|too (?:long|large)).*context (?:length|window)/i.test(text)) reason = "context_limit"
    else if (/model_not_found|model[^\n]*(?:not found|not available|unavailable|does not exist|decommissioned)|unknown model/i.test(text)) reason = "model_unavailable"
    else if (/(?:reasoning_content|reasoning_text).*(?:required|missing|must|empty)|(?:missing|required).*(?:reasoning_content|reasoning_text)/i.test(text)) reason = "model_incompatible"
    else if (/unsupported_parameter|unsupported_feature|(?:not support|unsupported|unrecognized|unknown (?:parameter|field)|extra inputs are not permitted)/i.test(text) &&
        (info.parameter || /tools?|tool_choice|parallel_tool_calls|max_(?:completion_)?tokens|stream_options|temperature|top_p|reasoning_content|(?:system|developer) (?:role|message)|json schema|schema (?:keyword|feature)/i.test(text))) reason = "model_incompatible"
    else if (/(?:tool|function|schema)/i.test(text) && /(?:only|must|required|require).*strict|strict.*(?:only|required|require)|additionalProperties.*(?:required|false)|required.*(?:every|all).*propert/i.test(text)) reason = "tool_schema_incompatible"
    else { reason = "invalid_request"; retryable = false }
  } else if (status === 429) reason = "provider_rate_limit"
  else if ([401, 402, 403].includes(status)) reason = "provider_access"
  else if (status === 404) reason = "model_unavailable"
  const explanations = {
    invalid_request: "Free provider rejected the conversation or tool schema; the request was not replayed",
    model_incompatible: "Free model does not support this request's parameters or schema features",
    tool_schema_incompatible: "Free model requires a different tool-schema dialect; tool constraints were not weakened",
    context_limit: "Conversation exceeds this free model's context limit",
    content_policy_rejection: "Provider content-policy rejection; the request was not replayed",
    provider_rate_limit: "Free provider quota or rate limit reached",
    provider_access: "Free provider denied access",
    model_unavailable: "Free model is unavailable",
    upstream_unavailable: "Free provider is temporarily unavailable or returned an invalid response",
  }
  return { provider: model.provider, model: model.id, status, reason, retryable, message: explanations[reason], ...(code ? { code } : {}), ...(info.parameter ? { parameter: info.parameter } : {}) }
}
