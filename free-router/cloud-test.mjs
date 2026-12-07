// Explicit, keyless release/diagnostic check. Never sends the user's workspace/history.
// The real CLI runs in an empty, temporary HOME with only one permitted read-only tool.
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { randomBytes } from "node:crypto"
import { mkdtemp, mkdir, readFile, writeFile, rm } from "node:fs/promises"
import os from "node:os"
import path from "node:path"
import { startRouter } from "./router.mjs"
import { SOURCES, normalizeCatalogue, readText } from "./catalogue.mjs"
import { openCodeConfig } from "./config.mjs"

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

function childEnv(root, overlay) {
  const env = Object.fromEntries(["PATH", "Path", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC", "LANG", "LC_ALL"]
    .filter((key) => process.env[key] !== undefined).map((key) => [key, process.env[key]]))
  return { ...env, HOME: root, USERPROFILE: root, OPENCODE_CONFIG_CONTENT: overlay,
    OPENCODE_DISABLE_MODELS_FETCH: "1", OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_CONFIG_PROJECT_DISABLE: "1",
    XDG_DATA_HOME: path.join(root, "data"), XDG_CONFIG_HOME: path.join(root, "config"),
    XDG_CACHE_HOME: path.join(root, "cache"), XDG_STATE_HOME: path.join(root, "state"),
    TMPDIR: path.join(root, "tmp"), TMP: path.join(root, "tmp"), TEMP: path.join(root, "tmp") }
}

export function finalAssistantText(output) {
  let result = ""
  for (const line of output.split(/\r?\n/)) {
    if (!line.trim()) continue
    try {
      const event = JSON.parse(line)
      if (event?.type === "text" && event.part?.type === "text" && typeof event.part.text === "string") result = event.part.text
    } catch { /* CLI diagnostics are not answer evidence. */ }
  }
  return result
}

export function readProofRoundTrip(request, proof, root) {
  const messages = Array.isArray(request?.messages) ? request.messages : []
  for (let index = 0; index < messages.length; index++) {
    const result = messages[index]
    if (result?.role !== "tool" || !JSON.stringify(result.content).includes(proof)) continue
    const call = messages.slice(0, index).flatMap((message) =>
      message?.role === "assistant" && Array.isArray(message.tool_calls) ? message.tool_calls : [])
      .find((item) => item?.id === result.tool_call_id && item.function?.name === "read")
    if (!call || typeof call.function.arguments !== "string") continue
    try {
      const args = JSON.parse(call.function.arguments)
      if (typeof args.path === "string" && path.resolve(root, args.path) === path.join(root, "portable-cloud-proof.txt")) return true
    } catch { /* malformed tool arguments are not proof */ }
  }
  return false
}

async function stopTree(child, closed) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return
  if (process.platform === "win32") {
    await new Promise((resolve) => {
      let done = false
      const finish = () => { if (!done) { done = true; clearTimeout(timer); resolve() } }
      const killer = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore", windowsHide: true })
      const timer = setTimeout(() => { killer.kill(); finish() }, 5000)
      killer.once("error", finish)
      killer.once("close", finish)
    })
  } else {
    try { process.kill(-child.pid, "SIGKILL") } catch {}
  }
  try { child.kill("SIGKILL") } catch {}
  const terminated = await Promise.race([closed.then(() => true), wait(8000).then(() => false)])
  if (!terminated) throw new Error("Could not terminate the timed-out real CLI process tree")
}

async function runCLI(cli, root, env, timeout) {
  const prompt = "Use the read tool to open ./portable-cloud-proof.txt. Return exactly the token on its first line. Do not use any other tools or modify any files."
  const child = spawn(cli, ["--standalone", "run", "--model", "portable-free/auto", "--format", "json", prompt], {
    cwd: root, env, stdio: ["ignore", "pipe", "pipe"], detached: process.platform !== "win32",
  })
  let output = ""; let timer
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (data) => { output = (output + data).slice(-150000) })
  const closed = new Promise((resolve) => child.once("close", (code, signal) => resolve({ code, signal, output })))
  const started = new Promise((_, reject) => child.once("error", () => reject(new Error("Cannot start the real CLI for the live cloud check"))))
  const timedOut = new Promise((_, reject) => {
    timer = setTimeout(async () => {
      await stopTree(child, closed)
      reject(new Error("Live cloud CLI check timed out"))
    }, timeout)
  })
  try { return await Promise.race([closed, started, timedOut]) }
  finally {
    clearTimeout(timer)
    if (child.exitCode === null && child.signalCode === null) await stopTree(child, closed)
  }
}

export async function cloudTest(cli, { fetchImpl = fetch, timeout = 180000, report = console.log } = {}) {
  assert.ok(cli && path.isAbsolute(cli), "Pass the absolute real CLI path to --cloud-test")
  const root = await mkdtemp(path.join(os.tmpdir(), "portable-cloud-check-"))
  const proof = "PORTABLE_CLOUD_" + randomBytes(16).toString("hex")
  const attempts = []; let generations = 0; let toolRoundTrip = false; let router
  const catalogue = { status: null, eligible: 0 }
  try {
    for (const dir of ["data", "config", "cache", "state", "tmp"]) await mkdir(path.join(root, dir), { recursive: true })
    await writeFile(path.join(root, "portable-cloud-proof.txt"), proof + "\n", { mode: 0o600 })
    router = await startRouter({ root, config: { version: 1, enabled: true,
      providers: { opencode: true, openrouter: false }, openrouterKey: "", preferred: [] }, env: {},
      fetchImpl: async (url, init = {}) => {
        if (url === SOURCES.opencode.catalogue) {
          let response
          try { response = await fetchImpl(url, init) }
          catch { catalogue.error = "network_error"; throw new Error("Live free-model catalogue request failed") }
          catalogue.status = response.status
          if (response.ok) {
            try { catalogue.eligible = normalizeCatalogue("opencode", await response.clone().json()).length }
            catch { catalogue.error = "invalid_catalogue" }
          }
          return response
        }
        assert.equal(url, SOURCES.opencode.base + "/chat/completions", "Live check cannot use another provider/endpoint")
        assert.equal(init.headers.authorization, "Bearer public", "Live check must never use account credentials")
        if (++generations > 10) throw new Error("Live check generation budget exhausted")
        const request = JSON.parse(init.body)
        toolRoundTrip ||= readProofRoundTrip(request, proof, root)
        const attempt = { model: request.model }; attempts.push(attempt)
        let response
        try { response = await fetchImpl(url, init) }
        catch { attempt.error = "network_error"; throw new Error("Live cloud network request failed") }
        attempt.status = response.status
        if (!response.ok) {
          let body = ""
          try { body = await readText(response, 32768) } catch {}
          // The provider sees only this diagnostic's synthetic prompt/file. Never publish headers or raw payloads.
          try {
            const value = JSON.parse(body); const error = value?.error ?? value
            if (typeof error.message === "string") attempt.synthetic_error = error.message.replace(/[\x00-\x1f\x7f]/g, " ").slice(0, 1000)
          } catch { attempt.synthetic_error = "Non-JSON upstream error (body omitted)" }
          return new Response(body, { status: response.status, headers: response.headers })
        }
        return response
      } })
    const overlay = JSON.parse(openCodeConfig(router.baseURL, router.token))
    // OpenCode uses location-relative resources for files inside the working directory.
    const permissions = [{ action: "*", resource: "*", effect: "deny" }, { action: "read", resource: "portable-cloud-proof.txt", effect: "allow" }]
    overlay.agents.build = { ...overlay.agents.build, steps: 3, permissions }
    overlay.policies.push(...["tool.use", "plugin.use", "mcp.use", "skill.use"].map((action) => ({ action, resource: "*", effect: "deny" })),
      { action: "tool.use", resource: "read:*", effect: "allow" })
    let result
    try { result = await runCLI(cli, root, childEnv(root, JSON.stringify(overlay)), timeout) }
    catch (error) {
      report(JSON.stringify({ test: "real-cli-live-free-cloud", passed: false, synthetic: true,
        catalogue, attempts, cliError: error.message, toolRoundTrip, cooldowns: router.state }))
      throw error
    }
    const answer = finalAssistantText(result.output)
    const returnedProof = answer.includes(proof)
    const success = result.code === 0 && toolRoundTrip && returnedProof
    if (!success) {
      report(JSON.stringify({ test: "real-cli-live-free-cloud", passed: false, synthetic: true, catalogue, attempts,
        cliExit: result.code, cliSignal: result.signal, toolRoundTrip, finalAnswerReturnedProof: returnedProof,
        cooldowns: router.state }))
      // Verify the assistant's final answer, not merely a nonce appearing in the CLI's tool-result event.
      throw new Error("Real CLI did not complete the live free-cloud read-tool-and-answer round trip; keep the previous release")
    }
    const value = { test: "real-cli-live-free-cloud", passed: true, synthetic: true, live: fetchImpl === fetch,
      at: new Date().toISOString(), provider: "opencode", model: router.last?.model, catalogue,
      toolRoundTrip: true, finalAnswerReturnedProof: true, noAccountKey: true, paidFallback: false,
      attempts: attempts.map(({ synthetic_error, ...attempt }) => attempt), platform: process.platform, arch: process.arch }
    report(JSON.stringify(value))
    return value
  } finally {
    await router?.close()
    await rm(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 150 }).catch(() => {})
  }
}
