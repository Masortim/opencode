// Offline fixtures compiled into the helper so native CI can test the exact shipped executable.
// They are reachable only by the explicit diagnostic switches; normal requests use fixed HTTPS hosts.
import assert from "node:assert/strict"
import { mkdtemp, mkdir, rm, readFile, writeFile } from "node:fs/promises"
import path from "node:path"
import os from "node:os"
import { startRouter } from "./router.mjs"
import { SOURCES } from "./catalogue.mjs"
import { openCodeConfig } from "./config.mjs"

export function fixtures() {
  const zero = { prompt: "0", completion: "0", request: "0", image: "0" }
  return {
    openrouter: { data: [
      { id: "fixture/coder:free", name: "Fixture Coder", pricing: zero, context_length: 262144, supported_parameters: ["tools"], architecture: { input_modalities: ["text"], output_modalities: ["text"] } },
      { id: "fixture/paid", name: "Paid: must never be sent", pricing: { prompt: "1", completion: "2" }, context_length: 1048576, supported_parameters: ["tools"], architecture: { output_modalities: ["text"] } },
    ] },
    opencode: { opencode: { models: {
      "fixture-free": { type: "chat", name: "Fixture Free", cost: { text: { input: { price: 0 }, output: { price: 0 } } }, capabilities: { tools: { supported: true } },
        modalities: { input: ["text"], output: ["text"] }, limit: { context: 262144, output: 8192 }, api: { "chat-completions": { base_url: SOURCES.opencode.base,
          compatibility: { reasoning_field: "reasoning_content", max_tokens_field: "max_completion_tokens", stream_usage: false },
          capabilities: { tools: { strict: false, choice: ["auto"] } } } } },
    } } },
  }
}
export function compatibilityFixtures() {
  const samples = fixtures()
  samples.opencode.opencode.models["schema-limited-free"] = structuredClone(samples.opencode.opencode.models["fixture-free"])
  return samples
}
export function textResponse(stream = false, content = "PORTABLE_FREE_OK", delta) {
  const choice = { index: 0, finish_reason: delta ? "tool_calls" : "stop", ...(stream ? { delta: delta || { content } } : { message: { role: "assistant", content } }) }
  const value = { id: "chatcmpl-portable-fixture", object: stream ? "chat.completion.chunk" : "chat.completion", created: Math.floor(Date.now() / 1000), model: "fixture-free", choices: [choice], usage: { prompt_tokens: 10, completion_tokens: 4, total_tokens: 14 } }
  return new Response(stream ? `data: ${JSON.stringify(value)}\n\ndata: [DONE]\n\n` : JSON.stringify(value), { headers: { "content-type": stream ? "text/event-stream" : "application/json" } })
}

export async function selfTest(cli) {
  const root = await mkdtemp(path.join(os.tmpdir(), "portable-free-test-"))
  const samples = compatibilityFixtures(); const sent = []
  let router
  try {
    router = await startRouter({ root, config: { version: 1, enabled: true, providers: { opencode: true, openrouter: true }, openrouterKey: "fixture-key-not-real", preferred: ["openrouter/fixture/coder:free", "opencode/schema-limited-free", "opencode/fixture-free"] },
      env: {}, fetchImpl: async (url, options = {}) => {
        if (url === SOURCES.openrouter.catalogue) return Response.json(samples.openrouter)
        if (url === SOURCES.opencode.catalogue) return Response.json(samples.opencode)
        const request = JSON.parse(options.body)
        sent.push({ url, request })
        if (url === SOURCES.openrouter.base + "/chat/completions") {
          assert.equal(request.model, "fixture/coder:free")
          assert.deepEqual(request.provider.max_price, { prompt: "0", completion: "0", image: "0", audio: "0", request: "0" })
          return Response.json({ error: { message: "Free daily quota exhausted" } }, { status: 429 })
        }
        assert.equal(url, SOURCES.opencode.base + "/chat/completions")
        assert.equal(options.headers.authorization, "Bearer public")
        if (request.model === "schema-limited-free") return Response.json({ error: { code: "invalid_function_parameters", param: "tools", message: "Unsupported JSON schema keyword for this model's function tools" } }, { status: 400 })
        assert.equal(request.model, "fixture-free")
        assert.equal(request.max_tokens, undefined)
        assert.equal(request.max_completion_tokens, 8192)
        assert.equal(request.stream_options, undefined)
        assert.ok((request.tools || []).every((tool) => tool.function.strict === undefined))
        assert.ok(request.messages.filter((m) => m.role === "assistant").every((m) => typeof m.reasoning_content === "string"))
        if (cli) {
          assert.match(options.headers["user-agent"], /opencode.*portable-auto-free/i)
          assert.ok(options.headers["x-opencode-session"], "The real OpenCode conversation identity was dropped")
        }
        const tool = cli ? "glob" : "fixture_tool"
        if (request.stream && request.tools?.some((item) => item.function.name === tool) && !request.messages.some((m) => m.role === "tool")) {
          const args = cli ? '{"pattern":"*.fixture"}' : '{"value":1}'
          return textResponse(true, "", { role: "assistant", tool_calls: [{ index: 0, id: "fixture-call", type: "function", function: { name: tool, arguments: args } }] })
        }
        return textResponse(request.stream)
      } })
    const headers = { authorization: "Bearer " + router.token, "content-type": "application/json" }
    const ask = (body) => fetch(router.baseURL + "/v1/chat/completions", { method: "POST", headers, body: JSON.stringify({ model: "auto", ...body }) })
    if (cli) {
      for (const dir of ["data", "config", "cache", "state", "tmp"]) await mkdir(path.join(root, dir), { recursive: true })
      await writeFile(path.join(root, "portable-free.fixture"), "Offline tool-cycle fixture, not a provider response.\n")
      const { spawn } = await import("node:child_process")
      const env = { ...process.env, HOME: root, USERPROFILE: root, OPENCODE_CONFIG_CONTENT: openCodeConfig(router.baseURL, router.token), OPENCODE_DISABLE_MODELS_FETCH: "1", OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_DESKTOP_TEST_ROOT: root,
        XDG_DATA_HOME: path.join(root, "data"), XDG_CONFIG_HOME: path.join(root, "config"), XDG_CACHE_HOME: path.join(root, "cache"), XDG_STATE_HOME: path.join(root, "state"), TMPDIR: path.join(root, "tmp"), TMP: path.join(root, "tmp"), TEMP: path.join(root, "tmp") }
      const result = await new Promise((resolve, reject) => {
        const child = spawn(cli, ["--standalone", "run", "--model", "portable-free/auto", "--format", "json", "Reply PORTABLE_FREE_OK"], { env, cwd: root, stdio: ["ignore", "pipe", "pipe"] })
        let output = ""
        const timeout = setTimeout(() => { child.kill(); reject(new Error("Real CLI fixture timed out")) }, 75000)
        child.stdout.on("data", (data) => { output = (output + data).slice(-100000) })
        child.stderr.on("data", (data) => { output = (output + data).slice(-100000) })
        child.on("error", (error) => { clearTimeout(timeout); reject(error) })
        child.on("exit", (code) => { clearTimeout(timeout); resolve({ code, output }) })
      })
      assert.equal(result.code, 0, result.output)
      assert.match(result.output, /PORTABLE_FREE_OK/, result.output)
      assert.ok(sent.some((item) => item.request.messages.some((m) => m.role === "tool")), "Real CLI did not execute and replay the safe glob fixture tool")
    } else {
      let response = await ask({ messages: [{ role: "user", content: "fixture" }], tools: [{ type: "function", function: { name: "fixture_tool", strict: false, parameters: { type: "object", properties: { value: { type: "number" } } } } }] })
      assert.equal(response.status, 200)
      assert.equal((await response.json()).choices[0].message.content, "PORTABLE_FREE_OK")
      response = await ask({ stream: true, messages: [{ role: "user", content: "fixture tool" }], tools: [{ type: "function", function: { name: "fixture_tool", parameters: { type: "object", properties: { value: { type: "number" } } } } }] })
      assert.match(await response.text(), /fixture_tool/)
      response = await ask({ stream: true, messages: [{ role: "user", content: "fixture tool" }, { role: "assistant", content: null, tool_calls: [{ id: "fixture-call", type: "function", function: { name: "fixture_tool", arguments: '{"value":1}' } }] }, { role: "tool", tool_call_id: "fixture-call", content: "fixture result" }] })
      assert.match(await response.text(), /PORTABLE_FREE_OK/)
    }
    assert.equal(sent.filter((item) => item.url.startsWith(SOURCES.openrouter.base + "/chat")).length, 1, "Do not cycle models to bypass an account-wide 429")
    const state = JSON.parse(await readFile(path.join(root, "state/portable-free-router.json"), "utf8"))
    assert.ok(state.providers.openrouter.until > Date.now())
    assert.equal(sent.filter((item) => item.request.model === "schema-limited-free").length, 1, "Do not abort or repeatedly hit a schema-incompatible model")
    assert.equal(state.models["opencode/schema-limited-free"].reason, "HTTP 400 model_incompatible")
    console.log(JSON.stringify({ test: cli ? "real-cli-auto-free-failover" : "portable-free-selftest", passed: true, compatibility400: true, toolCycle: true, node: process.versions.node, arch: process.arch, platform: process.platform }))
  } finally {
    await router?.close()
    await rm(root, { recursive: true, force: true, maxRetries: 8, retryDelay: 150 }).catch(() => {})
  }
}
