import assert from "node:assert/strict"
import { test } from "node:test"
import { mkdtemp, readFile, rm, stat } from "node:fs/promises"
import path from "node:path"
import os from "node:os"
import { DEFAULTS, loadConfig, retryUntil, startRouter, validateConfig } from "../free-router/router.mjs"
import { SOURCES, normalizeCatalogue, openRouterFree, zenFree, qualityScore, requestFor } from "../free-router/catalogue.mjs"
import { fixtures, selfTest, textResponse } from "../free-router/selftest.mjs"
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
  assert.equal(retryUntil({ status: 429, headers: new Headers({ "x-ratelimit-reset": String((now + 3600000) / 1000) }) }, "", now), now + 3600000)
})

test("all quotas exhausted: return a bounded, explanatory error and never a paid fallback", async (t) => {
  const s = await setup(t, { complete: () => Response.json({ error: { message: "daily quota exhausted" } }, { status: 429 }) })
  const response = await s.ask()
  assert.equal(response.status, 503)
  const value = await response.json()
  assert.match(value.error.message, /no paid fallback/i)
  assert.equal(value.error.attempted.length, 2)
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
