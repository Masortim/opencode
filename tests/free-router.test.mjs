import assert from "node:assert/strict"
import { test } from "node:test"
import { mkdtemp, readFile, rm, stat } from "node:fs/promises"
import path from "node:path"
import os from "node:os"
import { DEFAULTS, loadConfig, retryUntil, startRouter, validateConfig } from "../free-router/router.mjs"
import { SOURCES, normalizeCatalogue, openRouterFree, zenFree, qualityScore, requestFor } from "../free-router/catalogue.mjs"
import { fixtures, compatibilityFixtures, selfTest, textResponse } from "../free-router/selftest.mjs"
import { compatibleRequest, upstreamFailure } from "../free-router/protocol.mjs"
import { openCodeConfig } from "../free-router/config.mjs"

const config = (patch = {}) => ({ ...structuredClone(DEFAULTS), enabled: true, openrouterKey: "not-a-real-key", preferred: ["openrouter/fixture/coder:free"], ...patch })
async function setup(t, { complete = () => textResponse(), samples = fixtures(), clock, ...options } = {}) {
  const root = await mkdtemp(path.join(os.tmpdir(), "free-router-unit-")); const calls = []
  const router = await startRouter({ root, config: config(), env: {}, ...(clock ? { now: clock } : {}), ...options,
    fetchImpl: async (url, init = {}) => {
      if (url === SOURCES.openrouter.catalogue) return Response.json(samples.openrouter)
      if (url === SOURCES.opencode.catalogue) return Response.json(samples.opencode)
      const call = { url, ...init, body: JSON.parse(init.body) }; calls.push(call)
      return complete(call, calls.length)
    } })
  t.after(async () => { await router.close(); await rm(root, { recursive: true, force: true, maxRetries: 5 }) })
  const headers = { authorization: "Bearer " + router.token, "content-type": "application/json" }
  const ask = (body = {}, moreHeaders = {}) => fetch(router.baseURL + "/v1/chat/completions", { method: "POST", headers: { ...headers, ...moreHeaders }, body: JSON.stringify({ model: "auto", messages: [{ role: "user", content: "fixture prompt, not to be logged" }], ...body }) })
  return { root, router, calls, ask, headers }
}
async function waitFor(condition) {
  const deadline = Date.now() + 2000
  while (!condition()) {
    if (Date.now() >= deadline) throw new Error("Timed out waiting for concurrent router requests")
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
}

test("strict free prices: require explicit zero for input/output and every billed dimension", () => {
  assert.equal(openRouterFree({ prompt: "0", completion: "0.000", image: "0", request: "0" }), true)
  for (const bad of [{}, { prompt: 0 }, { prompt: "", completion: 0 }, { prompt: 0, completion: 0, request: "0.01" }, { prompt: 0, completion: 0, audio: null }, { prompt: 0, completion: 0, overrides: [{ completion: "1" }] }, { prompt: "NaN", completion: 0 }]) assert.ok(!openRouterFree(bad), JSON.stringify(bad))
  assert.equal(zenFree(fixtures().opencode.opencode.models["fixture-free"].cost), true)
  assert.equal(zenFree({ text: { input: { price: 0, cache: { read: 1 } }, output: { price: 0 } } }), false)
})

test("catalogue excludes paid variants, unknown endpoints, non-tool and non-text models", () => {
  const samples = fixtures()
  assert.deepEqual(normalizeCatalogue("openrouter", samples.openrouter).map((m) => m.id), ["fixture/coder:free"])
  samples.openrouter.data[0].supported_parameters = []
  assert.equal(normalizeCatalogue("openrouter", samples.openrouter).length, 0)
  assert.equal(normalizeCatalogue("opencode", samples.opencode).length, 1)
  samples.opencode.opencode.models["fixture-free"].api["chat-completions"].base_url = "https://untrusted.invalid"
  assert.equal(normalizeCatalogue("opencode", samples.opencode).length, 0)
  assert.throws(() => normalizeCatalogue("unknown", {}), /Unknown/)
})

test("transparent ranking favors coding, reasoning, context and explicit priority", () => {
  const base = { provider: "opencode", id: "fixture-free", name: "Test", context: 32768, released: 0 }
  assert.ok(qualityScore({ ...base, reasoning: true }) > qualityScore(base))
  assert.ok(qualityScore({ ...base, context: 131072 }) > qualityScore(base))
  assert.ok(qualityScore({ ...base, name: "Test Coder" }) > qualityScore(base))
  assert.ok(qualityScore(base, ["opencode/fixture-free"]) > qualityScore({ ...base, name: "Coder", reasoning: true, context: 1000000 }))
})

test("request guard strips paid routing/plugins; caps price, tokens and endpoints", () => {
  const candidate = normalizeCatalogue("openrouter", fixtures().openrouter)[0]
  const request = requestFor(candidate, { messages: [], max_tokens: 100000, provider: { max_price: { prompt: 9 } }, plugins: [{ id: "web" }], models: ["paid"], api_key: "do-not-forward" }, config(), {})
  assert.equal(request.url, SOURCES.openrouter.base + "/chat/completions")
  assert.equal(request.body.max_tokens, 8192)
  assert.equal(request.body.provider.max_price.prompt, "0")
  assert.equal(request.body.plugins, undefined)
  assert.equal(request.body.models, undefined)
  assert.equal(request.body.api_key, undefined)
  assert.throws(() => requestFor({ ...candidate, id: "paid" }, {}, config(), {}), /non-free/)
  const zen = requestFor(normalizeCatalogue("opencode", fixtures().opencode)[0], {}, config(), { OPENCODE_API_KEY: "paid-key-must-never-be-read" })
  assert.equal(zen.headers.authorization, "Bearer public")
})

test("429 is provider-wide, persists across restart, honors Retry-After and falls over", async (t) => {
  const before = Date.now()
  const s = await setup(t, { complete: (call) => call.url.includes("openrouter.ai") ? new Response("daily free quota exhausted", { status: 429, headers: { "retry-after": "120" } }) : textResponse() })
  assert.equal((await s.ask()).status, 200)
  assert.equal((await s.ask()).status, 200)
  assert.equal(s.calls.filter((c) => c.url.includes("openrouter.ai")).length, 1)
  assert.ok(s.router.state.providers.openrouter.until >= before + 120000)
  const file = JSON.parse(await readFile(path.join(s.root, "state/portable-free-router.json"), "utf8"))
  assert.ok(file.providers.openrouter.until > before)
  const restored = await startRouter({ root: s.root, config: config(), env: {}, fetchImpl: async (url) => {
    assert.notEqual(url, SOURCES.openrouter.catalogue, "do not query a blocked provider")
    return Response.json(fixtures().opencode)
  } })
  try { assert.deepEqual((await restored.candidates()).map((m) => m.provider), ["opencode"]) } finally { await restored.close() }
})

test("Retry-After dates and quota resets do not get shortened by the default cooldown", () => {
  const now = Date.UTC(2026, 11, 7, 12)
  assert.equal(retryUntil({ status: 429, headers: new Headers({ "retry-after": "Wed, 09 Dec 2026 00:00:00 GMT" }) }, "", now), Date.UTC(2026, 11, 9))
  assert.equal(retryUntil({ status: 429, headers: new Headers() }, "Daily quota exhausted", now), Date.UTC(2026, 11, 8))
  assert.equal(retryUntil({ status: 429, headers: new Headers() }, "Free usage limit reached. Free models work in OpenCode.", now), now + 24 * 60 * 60 * 1000)
  assert.equal(retryUntil({ status: 429, headers: new Headers({ "x-ratelimit-reset": String((now + 3600000) / 1000) }) }, "", now), now + 3600000)
})

test("a stale catalogue entry marked model unavailable is cooled for an hour, not retried each request", async (t) => {
  const now = Date.now()
  const s = await setup(t, {
    clock: () => now,
    config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/fixture-free"] }),
    complete: () => Response.json({ error: { message: "Upstream request failed: Model is unavailable." } }, { status: 400 }),
  })
  assert.equal((await s.ask()).status, 503)
  assert.match(s.router.state.models["opencode/fixture-free"].reason, /model_unavailable/)
  assert.ok(s.router.state.models["opencode/fixture-free"].until >= now + 3600000)
  assert.equal((await s.ask()).status, 503)
  assert.equal(s.calls.length, 1)
})

test("concurrent completions wait for an unavailable-model cooldown before retrying", async (t) => {
  let started
  const upstreamStarted = new Promise((resolve) => { started = resolve })
  let release
  const upstreamGate = new Promise((resolve) => { release = resolve })
  const s = await setup(t, {
    config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/fixture-free"] }),
    complete: async () => {
      started()
      await upstreamGate
      return Response.json({ error: { message: "Upstream request failed: Model is unavailable." } }, { status: 400 })
    },
  })
  const first = s.ask()
  await upstreamStarted
  const second = s.ask()
  const responses = Promise.all([first, second])
  try {
    await waitFor(() => s.router.activeRequests === 2)
    await new Promise((resolve) => setImmediate(resolve))
  } finally {
    release()
  }
  const [a, b] = await responses
  assert.equal(a.status, 503)
  assert.equal(b.status, 503)
  assert.equal(s.calls.length, 1, "only one concurrent call should reach the unavailable model")
  assert.match(s.router.state.models["opencode/fixture-free"].reason, /model_unavailable/)
})

test("provider-wide quota cooldown prevents concurrent attempts to a different model", async (t) => {
  const samples = compatibilityFixtures()
  const template = samples.opencode.opencode.models["fixture-free"]
  const narrow = structuredClone(template)
  narrow.api["chat-completions"].capabilities.temperature = false
  samples.opencode.opencode.models = { "narrow-free": narrow, "wide-free": structuredClone(template) }
  let started
  const upstreamStarted = new Promise((resolve) => { started = resolve })
  let release
  const upstreamGate = new Promise((resolve) => { release = resolve })
  const s = await setup(t, {
    samples,
    config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/narrow-free", "opencode/wide-free"] }),
    complete: async () => {
      started()
      await upstreamGate
      return Response.json({ error: { message: "Free usage limit reached. Free models work in OpenCode." } }, { status: 429 })
    },
  })
  const first = s.ask({ temperature: 0.2 })
  await upstreamStarted
  const second = s.ask()
  const responses = Promise.all([first, second])
  try {
    await waitFor(() => s.router.activeRequests === 2)
    await new Promise((resolve) => setImmediate(resolve))
  } finally {
    release()
  }
  const [a, b] = await responses
  assert.equal(a.status, 503)
  assert.equal(b.status, 503)
  assert.equal(s.calls.length, 1, "a provider-wide quota must block other models in the same provider")
  assert.equal(s.calls[0].body.model, "wide-free", "the first request must select the only temperature-capable model")
  assert.match(s.router.state.providers.opencode.reason, /provider_rate_limit/)
})

test("a successful provider reservation releases after the first response so concurrent CLI requests can proceed", async (t) => {
  let started
  const upstreamStarted = new Promise((resolve) => { started = resolve })
  let release
  const upstreamGate = new Promise((resolve) => { release = resolve })
  let running = 0
  let maxRunning = 0
  const s = await setup(t, {
    config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/fixture-free"] }),
    complete: async () => {
      running++
      maxRunning = Math.max(maxRunning, running)
      if (running === 1) {
        started()
        await upstreamGate
      }
      running--
      return textResponse()
    },
  })
  const first = s.ask()
  await upstreamStarted
  const second = s.ask()
  const responses = Promise.all([first, second])
  try {
    await waitFor(() => s.router.activeRequests === 2)
    await new Promise((resolve) => setImmediate(resolve))
  } finally {
    release()
  }
  const [a, b] = await responses
  assert.equal(a.status, 200)
  assert.equal(b.status, 200)
  assert.equal(s.calls.length, 2, "a successful model remains available to the next request")
  assert.equal(maxRunning, 1, "model requests should not overlap before the first response is classified")
})

test("all free usage quotas exhausted: return a bounded error, persist cooldowns, never use a paid fallback", async (t) => {
  const s = await setup(t, { complete: () => Response.json({ error: { message: "Free usage limit reached. Free models work in OpenCode." } }, { status: 429 }) })
  const response = await s.ask()
  assert.equal(response.status, 503)
  const value = await response.json()
  assert.match(value.error.message, /no paid fallback/i)
  assert.equal(value.error.attempted.length, 2)
  for (const provider of ["openrouter", "opencode"]) {
    assert.match(s.router.state.providers[provider].reason, /provider_rate_limit/)
    assert.ok(s.router.state.providers[provider].until > Date.now() + 23 * 60 * 60 * 1000)
  }
  assert.equal((await s.ask()).status, 503)
  assert.equal(s.calls.length, 2)
})

test("catalogue refresh fails closed if a formerly free model becomes paid", async (t) => {
  let now = Date.now()
  const samples = fixtures()
  const s = await setup(t, { samples, clock: () => now, config: config({ providers: { openrouter: true, opencode: false } }) })
  assert.equal((await s.ask()).status, 200)
  samples.openrouter.data[0].pricing.prompt = "0.01"
  now += 300001
  assert.equal((await s.ask()).status, 503)
  assert.equal(s.calls.length, 1)
})

test("missing key skips OpenRouter; Zen receives only the public identity", async (t) => {
  const s = await setup(t, { config: config({ openrouterKey: "" }), env: { OPENCODE_API_KEY: "private-paid" } })
  assert.equal((await s.ask()).status, 200)
  assert.equal(s.calls.length, 1)
  assert.equal(s.calls[0].headers.authorization, "Bearer public")
})

test("no suitable context/tools/media: do not call an incompatible model", async (t) => {
  const s = await setup(t)
  assert.equal((await s.ask({ messages: [{ role: "user", content: "x".repeat(270000) }] })).status, 503)
  assert.equal((await s.ask({ messages: [{ role: "user", content: [{ type: "image_url", image_url: { url: "https://not-forwarded.invalid" } }] }] })).status, 400)
  assert.equal(s.calls.length, 0)
})

test("bad schema is not replayed across providers; transient model failure is", async (t) => {
  const invalid = await setup(t, { complete: () => new Response("invalid tool schema", { status: 400 }) })
  assert.equal((await invalid.ask()).status, 400)
  assert.equal(invalid.calls.length, 1)
  const retry = await setup(t, { complete: (_, count) => count === 1 ? new Response("bad gateway", { status: 502 }) : textResponse() })
  assert.equal((await retry.ask()).status, 200)
  assert.equal(retry.calls.length, 2)
})

test("fragmented initial SSE error fails over before emitting any content", async (t) => {
  const s = await setup(t, { complete: (_, count) => count === 1 ? new Response(new ReadableStream({ start(controller) {
    const source = ': keepalive\n\ndata: {"error":{"code":429,"message":"daily quota"}}\n\n'
    for (const part of source) controller.enqueue(new TextEncoder().encode(part))
    controller.close()
  } }), { headers: { "content-type": "text/event-stream" } }) : textResponse(true) })
  const response = await s.ask({ stream: true })
  assert.equal(response.status, 200)
  const text = await response.text()
  assert.match(text, /PORTABLE_FREE_OK/)
  assert.doesNotMatch(text, /quota/)
  assert.equal(s.calls.length, 2)
})

test("a partially emitted response/tool call is NEVER replayed on a different model", async (t) => {
  const s = await setup(t, { complete: () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(new TextEncoder().encode('data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')) },
    async pull(controller) { await new Promise((resolve) => setTimeout(resolve, 30)); controller.error(new Error("connection lost")) },
  }), { headers: { "content-type": "text/event-stream" } }) })
  const response = await s.ask({ stream: true })
  await assert.rejects(response.text())
  assert.equal(s.calls.length, 1)
})

test("loopback API rejects missing tokens, hostile Origin/Host and invalid requests", async (t) => {
  const s = await setup(t)
  assert.equal((await fetch(s.router.baseURL + "/health")).status, 401)
  assert.equal((await s.ask({}, { origin: "https://hostile.invalid" })).status, 403)
  assert.equal((await s.ask({ model: "fixture/paid" })).status, 400)
  assert.equal((await s.ask({ max_tokens: -1 })).status, 400)
  assert.equal((await fetch(s.router.baseURL + "/settings", { method: "POST", headers: s.headers, body: "not-json" })).status, 400)
  const { request } = await import("node:http")
  const status = await new Promise((resolve, reject) => { const req = request(s.router.baseURL + "/health", { headers: { ...s.headers, host: "hostile.invalid" } }, (res) => { res.resume(); resolve(res.statusCode) }); req.on("error", reject); req.end() })
  assert.equal(status, 403)
  assert.equal(s.calls.length, 0)
})

test("settings persist privately, never return keys, and disabling stops cloud calls", async (t) => {
  const s = await setup(t)
  const response = await fetch(s.router.baseURL + "/settings", { method: "POST", headers: s.headers, body: JSON.stringify({ enabled: false, openrouterKey: "secret-fixture-value" }) })
  assert.equal(response.status, 200)
  assert.equal((await s.ask()).status, 403)
  const status = await (await fetch(s.router.baseURL + "/status", { headers: s.headers })).text()
  assert.doesNotMatch(status, /secret-fixture-value/)
  assert.equal((await loadConfig(s.root)).openrouterKey, "secret-fixture-value")
  if (process.platform !== "win32") assert.equal((await stat(path.join(s.root, "config/portable-free.json"))).mode & 0o777, 0o600)
  assert.throws(() => validateConfig({ ...config(), providers: { arbitrary: true } }), /Invalid/)
  assert.equal(validateConfig({ ...config(), providers: { opencode: true } }).providers.openrouter, false, "omitted providers must not gain consent")
})

test("OpenCode v2 overlay is transient, preserves user settings, routes auxiliary models and denies paid providers", () => {
  const parsed = JSON.parse(openCodeConfig("http://127.0.0.1:1234", "local-token", JSON.stringify({ username: "test", agents: { custom: { system: "Keep this", model: "paid/model" } }, providers: { custom: { name: "Unchanged" } } })))
  assert.equal(parsed.model, "portable-free/auto")
  assert.equal(parsed.agents.custom.model, parsed.model)
  assert.equal(parsed.agents.custom.system, "Keep this")
  assert.equal(parsed.username, "test")
  assert.equal(parsed.providers["portable-free"].package, "@opencode/ai/providers/openai-compatible")
  assert.equal(parsed.providers["portable-free"].settings.baseURL, "http://127.0.0.1:1234/v1")
  assert.ok(parsed.policies.some((p) => p.action === "provider.use" && p.resource === "*" && p.effect === "deny"))
  assert.throws(() => openCodeConfig("", "", "{secret-broken-json"), (error) => !error.message.includes("secret-broken-json"))
})

test("the same offline fixture self-test is available in the native helper", async () => { await selfTest() })

const functionTool = (strict = false) => ({ type: "function", function: { name: "fixture_tool", description: "Offline fixture", strict,
  parameters: { type: "object", properties: { value: { type: "number" }, optional: { type: "string" } }, required: ["value"], additionalProperties: false } } })
const toolHistory = () => [
  { role: "user", content: "fixture" },
  { role: "assistant", content: null, reasoning: "supplied fixture reasoning", tool_calls: [{ id: "call-1", type: "function", function: { name: "fixture_tool", arguments: '{"value":1}' } }] },
  { role: "tool", tool_call_id: "call-1", content: "fixture result" },
]

test("per-API capabilities and token/reasoning compatibility survive catalogue normalization", () => {
  const samples = fixtures()
  const raw = samples.opencode.opencode.models["fixture-free"]
  raw.capabilities.temperature = false
  raw.api["chat-completions"].capabilities.top_p = false
  let model = normalizeCatalogue("opencode", samples.opencode)[0]
  assert.deepEqual(model.compatibility, { maxTokensField: "max_completion_tokens", reasoningField: "reasoning_content", streamUsage: false })
  assert.deepEqual(model.capabilities, { strictTools: false, toolChoice: ["auto"], temperature: false, top_p: false })
  raw.api["chat-completions"].compatibility = { max_tokens_field: "paid_routing", reasoning_field: "content" }
  model = normalizeCatalogue("opencode", samples.opencode)[0]
  assert.deepEqual(model.compatibility, {}, "untrusted metadata cannot write arbitrary protocol fields")
  raw.api["chat-completions"].capabilities.tools.supported = false
  assert.equal(normalizeCatalogue("opencode", samples.opencode).length, 0, "global tools support does not override this API")
  assert.deepEqual(normalizeCatalogue("openrouter", samples.openrouter)[0].parameters, ["tools"])
})

test("adapt no-op defaults without rewriting optional tool properties or losing reasoning/tool history", () => {
  const model = normalizeCatalogue("opencode", fixtures().opencode)[0]
  const body = { messages: [{ role: "developer", content: [{ type: "text", text: "first" }, { type: "text", text: " second" }] }, ...toolHistory()], tools: [functionTool()], tool_choice: "auto", stream: true, max_tokens: 4096 }
  const before = structuredClone(body)
  const outgoing = requestFor({ ...model, output: 2048 }, body, config(), {}).body
  assert.equal(outgoing.max_completion_tokens, 2048)
  assert.equal(outgoing.max_tokens, undefined)
  assert.equal(outgoing.stream_options, undefined)
  assert.equal(outgoing.tool_choice, undefined)
  assert.equal(outgoing.tools[0].function.strict, undefined)
  assert.deepEqual(outgoing.tools[0].function.parameters, body.tools[0].function.parameters)
  assert.deepEqual(outgoing.messages[0], { role: "system", content: "first second" })
  assert.equal(outgoing.messages[2].reasoning_content, "supplied fixture reasoning")
  assert.deepEqual(outgoing.messages[2].tool_calls, body.messages[2].tool_calls)
  assert.deepEqual(outgoing.messages[3], body.messages[3])
  assert.deepEqual(body, before, "candidate adaptation must not mutate requests used by later attempts")
  const alternate = requestFor({ ...model, compatibility: { maxTokensField: "max_tokens", streamUsage: true } }, body, config(), {}).body
  assert.equal(alternate.max_tokens, 4096)
  assert.equal(alternate.max_completion_tokens, undefined)
  assert.deepEqual(alternate.stream_options, { include_usage: true })
})

test("forward actual OpenCode session/client identity, never arbitrary headers or paid credentials", () => {
  const model = normalizeCatalogue("opencode", fixtures().opencode)[0]
  const client = { "user-agent": "opencode/2.4.5", "x-opencode-session": "ses_fixture_123", "x-opencode-client": "opencode", authorization: "Bearer local-only", cookie: "secret", "x-opencode-project": "private-project", "x-forwarded-for": "192.0.2.1" }
  const outgoing = requestFor(model, { messages: [] }, config(), { OPENCODE_API_KEY: "never-send" }, client)
  assert.deepEqual(outgoing.headers, { "content-type": "application/json", authorization: "Bearer public", "user-agent": "opencode/2.4.5 portable-auto-free/1", "x-opencode-session": "ses_fixture_123", "x-opencode-client": "opencode" })
  const rejected = requestFor(model, {}, config(), {}, { "x-opencode-session": "bad\r\nheader", "user-agent": "bad\nagent" })
  assert.equal(rejected.headers["x-opencode-session"], undefined)
  assert.equal(rejected.headers["user-agent"], "OpenCode-Portable-Auto-Free/1")
  assert.equal(requestFor(normalizeCatalogue("openrouter", fixtures().openrouter)[0], {}, config(), {}, client).headers["x-opencode-session"], undefined)
})

test("skip auto-only/strict-incompatible models rather than weaken forced tool choice or strict=true", async (t) => {
  const samples = compatibilityFixtures()
  samples.opencode.opencode.models["schema-limited-free"].api["chat-completions"].capabilities.tools = { strict: true, choice: ["auto", "none", "required", "tool"] }
  const s = await setup(t, { samples, config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/fixture-free"] }) })
  const tool = functionTool(true)
  const response = await s.ask({ tools: [tool], tool_choice: { type: "function", function: { name: "fixture_tool" } } })
  assert.equal(response.status, 200)
  assert.equal(s.calls.length, 1)
  assert.equal(s.calls[0].body.model, "schema-limited-free")
  assert.deepEqual(s.calls[0].body.tools, [tool])
  assert.deepEqual(s.calls[0].body.tool_choice, { type: "function", function: { name: "fixture_tool" } })
  const skipped = await setup(t, { config: config({ providers: { opencode: true, openrouter: false } }) })
  assert.equal((await skipped.ask({ tools: [functionTool(true)] })).status, 503)
  assert.equal((await skipped.ask({ tools: [functionTool()], tool_choice: "required" })).status, 503)
  assert.equal(skipped.calls.length, 0)
})

test("known unsupported sampling/parallel parameters skip candidates; parallel=false is never silently dropped", async (t) => {
  const samples = fixtures()
  const openrouter = normalizeCatalogue("openrouter", samples.openrouter)[0]
  assert.equal(compatibleRequest(openrouter, { temperature: 0.7 }), false)
  assert.equal(compatibleRequest(openrouter, { tools: [functionTool()], parallel_tool_calls: false }), false)
  const s = await setup(t, { samples })
  assert.equal((await s.ask({ tools: [functionTool()], parallel_tool_calls: false })).status, 200)
  assert.equal(s.calls.length, 1)
  assert.equal(s.calls[0].body.parallel_tool_calls, false)
  assert.equal(s.calls[0].body.model, "fixture-free")
  const limited = { ...normalizeCatalogue("opencode", samples.opencode)[0], capabilities: { parallelTools: false } }
  assert.equal(compatibleRequest(limited, { tools: [functionTool()], parallel_tool_calls: false }), false)
  assert.equal(requestFor(limited, { tools: [functionTool()], parallel_tool_calls: true }, config(), {}).body.parallel_tool_calls, undefined)
})

test("invalid protocol/tool exchanges are rejected locally without contacting any free model", async (t) => {
  const s = await setup(t)
  for (const body of [
    { tools: [null] }, { tools: [{ type: "function", function: null }] },
    { tools: [{ type: "function", function: { name: "fixture_tool", parameters: [] } }] },
    { tools: [functionTool(), functionTool()] }, { parallel_tool_calls: "false" },
    { tool_choice: "required" }, { tools: [functionTool()], tool_choice: { type: "function", function: { name: "absent" } } },
    { messages: [{ role: "user", content: {} }] }, { messages: [{ role: "user", content: [{ type: "text", text: 12 }] }] },
    { messages: [{ role: "tool", tool_call_id: "orphan", content: "result" }] },
    { messages: toolHistory().slice(0, -1) }, { messages: [...toolHistory().slice(0, -1), { role: "user", content: "unresolved tool call" }] },
    { temperature: -1 }, { top_p: 2 }, { stop: [null] },
  ]) assert.equal((await s.ask(body)).status, 400, JSON.stringify(body))
  assert.equal(s.calls.length, 0)
})

test("a model-specific 400 fails over within the free provider and cools only the incompatible model", async (t) => {
  const s = await setup(t, { samples: compatibilityFixtures(), config: config({ providers: { opencode: true, openrouter: false }, preferred: ["opencode/schema-limited-free"] }),
    complete: (call) => call.body.model === "schema-limited-free" ? Response.json({ error: { code: "invalid_function_parameters", param: "tools", message: "Unsupported JSON schema keyword for this model's tools" } }, { status: 400 }) : textResponse() })
  const response = await s.ask({ tools: [functionTool()] })
  assert.equal(response.status, 200)
  assert.equal(response.headers.get("x-portable-free-model"), "opencode/fixture-free")
  assert.equal(s.calls.length, 2)
  assert.deepEqual(s.router.state.providers, {})
  assert.match(s.router.state.models["opencode/schema-limited-free"].reason, /model_incompatible/)
  assert.deepEqual(s.calls[0].body.tools, s.calls[1].body.tools, "do not strip schema constraints to make a retry succeed")
  assert.equal((await s.ask({ tools: [functionTool()] })).status, 200)
  assert.equal(s.calls.length, 3)
})

test("explicit strict-schema and context-limit rejections can use another free model before output", async (t) => {
  for (const error of [
    { code: "invalid_function_parameters", message: "Function tools schema: additionalProperties is required to be false" },
    { code: "invalid_function_parameters", message: "Only strict function tools are supported by this model" },
    { code: "context_length_exceeded", message: "Context length exceeded" },
    { type: "invalid_request_error", message: "reasoning_content is required on assistant tool messages" },
    { code: "model_not_found", message: "This free model is unavailable" },
  ]) {
    const s = await setup(t, { complete: (_, count) => count === 1 ? Response.json({ error }, { status: 422 }) : textResponse() })
    assert.equal((await s.ask({ tools: [functionTool()] })).status, 200)
    assert.equal(s.calls.length, 2)
    assert.equal(s.calls[1].body.tools[0].function.parameters.required.length, 1, "optional arguments must not be made mandatory")
  }
})

test("HTTP, successful-HTTP JSON errors and fragmented SSE errors share the same conservative classifier", async (t) => {
  for (const mode of ["http", "json", "sse"]) {
    const s = await setup(t, { complete: (_, count) => {
      if (count > 1) return textResponse(true)
      const error = { code: "unsupported_parameter", param: "tools.0.function.strict", message: "Unsupported parameter for this model" }
      if (mode === "http") return Response.json({ error }, { status: 400 })
      if (mode === "json") return Response.json({ error })
      return new Response(new ReadableStream({ start(controller) {
        for (const part of `: keepalive\n\ndata: ${JSON.stringify({ error })}\n\n`) controller.enqueue(new TextEncoder().encode(part))
        controller.close()
      } }), { headers: { "content-type": "text/event-stream" } })
    } })
    const response = await s.ask({ stream: true, tools: [functionTool()] })
    assert.equal(response.status, 200, mode)
    assert.match(await response.text(), /PORTABLE_FREE_OK/)
    assert.equal(s.calls.length, 2, mode)
  }
})

test("unknown request/schema errors, including HTTP-200 error envelopes, are not blindly replayed", async (t) => {
  for (const status of [200, 400, 413, 422]) {
    const s = await setup(t, { complete: () => Response.json({ error: { type: "invalid_request_error", message: "invalid tool schema" } }, { status }) })
    const response = await s.ask({ stream: true })
    const value = await response.json()
    assert.equal(response.status, status === 200 ? 400 : status)
    assert.equal(value.error.reason, "invalid_request")
    assert.match(value.error.message, /openrouter\/fixture\/coder:free/)
    assert.equal(s.calls.length, 1)
    assert.deepEqual(s.router.state.models, {}, "a malformed request must not poison the model for unrelated requests")
  }
})

test("content-policy rejections are never routed around, including pre-output SSE/JSON errors", async (t) => {
  for (const mode of ["http", "json", "sse"]) {
    const s = await setup(t, { complete: () => {
      const error = { code: "content_policy_violation", message: "Blocked by safety policy" }
      if (mode === "http") return Response.json({ error }, { status: 403 })
      if (mode === "json") return Response.json({ error })
      return new Response(`data: ${JSON.stringify({ error })}\n\n`, { headers: { "content-type": "text/event-stream" } })
    } })
    const response = await s.ask({ stream: true })
    assert.ok([400, 403].includes(response.status))
    assert.equal((await response.json()).error.reason, "content_policy_rejection")
    assert.equal(s.calls.length, 1)
  }
})

test("diagnostics expose model/status/category, never raw echoed prompts, schemas, secrets or arbitrary codes", async (t) => {
  const secret = "secret-fixture-key-and-prompt"
  const s = await setup(t, { complete: () => Response.json({ error: { type: "invalid_request_error", code: secret, param: "tools.0.function.parameters.properties." + secret,
    message: "invalid tool schema, echoed " + secret, metadata: { raw: JSON.stringify({ error: { message: "Echoed fixture data: " + secret } }) } } }, { status: 400 }) })
  const response = await s.ask()
  const text = await response.text()
  assert.doesNotMatch(text, new RegExp(secret))
  const value = JSON.parse(text).error
  assert.equal(value.provider, "openrouter")
  assert.equal(value.model, "fixture/coder:free")
  assert.equal(value.status, 400)
  assert.equal(value.code, "invalid_request_error")
  assert.equal(value.parameter, "tools")
  const status = await (await fetch(s.router.baseURL + "/status", { headers: s.headers })).text()
  assert.doesNotMatch(status, new RegExp(secret))
  assert.equal(JSON.parse(status).lastError.reason, "invalid_request")
  const nested = upstreamFailure({ provider: "openrouter", id: "fixture:free" }, 400, { error: { metadata: { raw: JSON.stringify({ error: { code: "unsupported_parameter", param: "stream_options.include_usage", message: "Unknown parameter" } }) } } })
  assert.equal(nested.reason, "model_incompatible")
  assert.equal(nested.parameter, "stream_options.include_usage")
  assert.equal(nested.retryable, true)
  assert.equal(upstreamFailure({ provider: "opencode", id: "fixture-free" }, 200, { error: { message: "invalid tool schema" } }).retryable, false)
  assert.equal(upstreamFailure({ provider: "opencode", id: "fixture-free" }, 200, { error: { type: "invalid_request_error", code: "content_filter" } }).reason, "content_policy_rejection")
})

test("compatibility failover is capped at six free attempts with useful, bounded exhaustion details", async (t) => {
  const samples = fixtures(); const model = samples.opencode.opencode.models["fixture-free"]
  samples.opencode.opencode.models = Object.fromEntries(Array.from({ length: 9 }, (_, n) => [`candidate-${n}-free`, structuredClone(model)]))
  const s = await setup(t, { samples, config: config({ providers: { opencode: true, openrouter: false } }), complete: () => Response.json({ error: { code: "unsupported_parameter", param: "tools", message: "Unsupported JSON schema keyword" } }, { status: 400 }) })
  const response = await s.ask({ tools: [functionTool()], stream: true })
  const value = await response.json()
  assert.equal(response.status, 503)
  assert.match(value.error.message, /no paid fallback/)
  assert.equal(value.error.attempted.length, 6)
  assert.equal(value.error.failures.length, 6)
  assert.ok(value.error.failures.every((failure) => failure.reason === "model_incompatible" && failure.provider === "opencode"))
  assert.equal(s.calls.length, 6)
  assert.ok(s.calls.every((call) => call.url === SOURCES.opencode.base + "/chat/completions" && call.headers.authorization === "Bearer public"))
  assert.deepEqual(s.router.state.providers, {})
  const persisted = await readFile(path.join(s.root, "state/portable-free-router.json"), "utf8")
  assert.doesNotMatch(persisted, /fixture prompt|schema keyword|Unsupported/)
})

test("even a tool-call-only committed SSE delta prevents replay on a later schema error", async (t) => {
  const s = await setup(t, { complete: () => new Response('data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call-1","type":"function","function":{"name":"fixture_tool","arguments":"{"}}]}}]}\n\ndata: {"error":{"code":400,"message":"Unsupported tool schema"}}\n\n', { headers: { "content-type": "text/event-stream" } }) })
  const response = await s.ask({ stream: true, tools: [functionTool()] })
  assert.equal(response.status, 200)
  assert.match(await response.text(), /tool_calls/)
  assert.equal(s.calls.length, 1)
})
