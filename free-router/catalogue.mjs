// Public metadata only. Never infer "free" from missing prices, a trial, or a paid model's name.
export const SOURCES = Object.freeze({
  openrouter: { catalogue: "https://openrouter.ai/api/v1/models", base: "https://openrouter.ai/api/v1", env: "OPENROUTER_API_KEY" },
  opencode: { catalogue: "https://models.opencode.ai/experimental/v2.0/api.json?type=chat", base: "https://opencode.ai/inference/openai/v1" },
})
const zero = (v) => (typeof v === "number" || typeof v === "string" && v.trim() !== "") && Number.isFinite(Number(v)) && Number(v) === 0

export function openRouterFree(pricing) {
  return pricing && zero(pricing.prompt) && zero(pricing.completion) && Object.entries(pricing).every(([key, value]) => {
    if (key === "discount") return Number.isFinite(value) && value >= 0 && value <= 1
    if (key === "overrides") return Array.isArray(value) && value.length === 0 // fail closed on conditional prices
    return zero(value)
  })
}

export function zenFree(cost) {
  if (!zero(cost?.text?.input?.price) || !zero(cost?.text?.output?.price)) return false
  function check(value) {
    if (typeof value === "number" || typeof value === "string") return zero(value)
    if (!value || Array.isArray(value) || typeof value !== "object") return false
    return Object.entries(value).every(([key, item]) => key !== "overrides" && key !== "multipliers" && check(item))
  }
  return check(cost)
}

export function normalizeCatalogue(provider, body) {
  if (provider === "openrouter") return (Array.isArray(body?.data) ? body.data : []).flatMap((m) => {
    if (typeof m.id !== "string" || !m.id.endsWith(":free") || !openRouterFree(m.pricing) || !m.supported_parameters?.includes("tools")) return []
    if (!m.architecture?.output_modalities?.includes("text")) return []
    return [{ provider, id: m.id, name: String(m.name || m.id), context: Number(m.context_length),
      output: Number(m.top_provider?.max_completion_tokens || 8192), reasoning: m.supported_parameters.includes("reasoning"),
      released: Number(m.created || 0) * 1000, input: m.architecture.input_modalities || ["text"] }]
  }).filter(usable)
  if (provider === "opencode") return Object.entries(body?.opencode?.models || {}).flatMap(([id, m]) => {
    if (!m.modalities?.output?.includes("text") || !id.endsWith("-free") || m.type && m.type !== "chat" || !zenFree(m.cost) || m.capabilities?.tools?.supported !== true) return []
    if (m.api?.["chat-completions"]?.base_url?.replace(/\/$/, "") !== SOURCES.opencode.base) return []
    return [{ provider, id, name: String(m.name || id), context: Number(m.limit?.context), output: Number(m.limit?.output || 8192),
      reasoning: m.capabilities?.reasoning?.supported === true, released: Date.parse(m.release_date) || 0,
      input: m.modalities?.input || ["text"] }]
  }).filter(usable)
  throw new Error("Unknown free provider")
}

const usable = (m) => Number.isFinite(m.context) && m.context >= 32768 && Number.isFinite(m.output) && m.output >= 1024

// Transparent heuristic, NOT a benchmark or a claim that a model is objectively the best.
export function qualityScore(model, preferred = [], now = Date.now()) {
  const index = preferred.indexOf(`${model.provider}/${model.id}`)
  const preference = index < 0 ? 0 : 10000 - index
  const coding = /(?:coder|coding|code[- /]|codestral|swe[- /])/i.test(model.id + " " + model.name) ? 20 : 0
  const recent = Math.max(0, 10 - Math.max(0, now - Math.min(model.released, now)) / (30 * 86400000))
  return preference + coding + (model.reasoning ? 8 : 0) + Math.min(20, Math.log2(model.context / 32768) * 4) + recent
}

export async function readText(response, maxBytes = 16 * 1024 * 1024) {
  const chunks = []; let size = 0
  for await (const part of response.body || []) {
    size += part.byteLength
    if (size > maxBytes) throw new Error("Catalogue/request exceeds size limit")
    chunks.push(Buffer.from(part))
  }
  return Buffer.concat(chunks).toString("utf8")
}
export async function readJSON(response, maxBytes) {
  if (!response.ok) throw new Error(`Catalogue HTTP ${response.status}`)
  return JSON.parse(await readText(response, maxBytes))
}

export function requestFor(candidate, request, config, env = process.env) {
  const source = Object.hasOwn(SOURCES, candidate.provider) && SOURCES[candidate.provider]
  if (!source || !candidate.id?.endsWith(candidate.provider === "openrouter" ? ":free" : "-free")) throw new Error("Unknown/non-free provider model")
  // Only protocol fields needed for ordinary text/tool conversations. No client-supplied
  // routing, BYOK, plugins, web search, paid tools, endpoints or account credentials.
  const fields = ["messages", "tools", "tool_choice", "parallel_tool_calls", "stream", "temperature", "top_p", "stop", "seed"]
  const body = Object.fromEntries(fields.filter((k) => request[k] !== undefined).map((k) => [k, request[k]]))
  body.model = candidate.id
  body.max_tokens = Math.min(request.max_tokens || request.max_completion_tokens || 8192, candidate.output, 8192)
  if (body.stream) body.stream_options = { include_usage: true }
  const headers = { "content-type": "application/json" }
  if (candidate.provider === "openrouter") {
    const key = config.openrouterKey || env.OPENROUTER_API_KEY
    if (!key) throw new Error("OpenRouter key is not configured")
    headers.authorization = `Bearer ${key}`
    // :free variant AND zero catalogue prices AND a server-side zero-price ceiling.
    body.provider = { max_price: { prompt: "0", completion: "0", image: "0", audio: "0", request: "0" }, require_parameters: true }
  } else {
    // Never read/send a user's paid Zen key: the public identity cannot spend their balance.
    headers.authorization = "Bearer public"
  }
  return { url: source.base + "/chat/completions", headers, body }
}
