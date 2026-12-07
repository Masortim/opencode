import http from "node:http"
import { randomBytes, timingSafeEqual } from "node:crypto"
import { mkdir, readFile, writeFile, rename, chmod } from "node:fs/promises"
import path from "node:path"
import { once } from "node:events"
import { SOURCES, normalizeCatalogue, qualityScore, readJSON, readText, requestFor } from "./catalogue.mjs"
import { compatibleRequest, upstreamFailure, validateRequest } from "./protocol.mjs"
import { PAGE, SCRIPT } from "./settings-ui.mjs"

export const DEFAULTS = Object.freeze({ version: 1, enabled: false, providers: { opencode: true, openrouter: true }, preferred: [], openrouterKey: "" })
export async function atomicJSON(file, data) {
  await mkdir(path.dirname(file), { recursive: true, mode: 0o700 })
  const temporary = file + "." + randomBytes(6).toString("hex") + ".tmp"
  await writeFile(temporary, JSON.stringify(data, null, 2) + "\n", { mode: 0o600 })
  await rename(temporary, file)
  await chmod(file, 0o600)
}
export async function loadConfig(root) {
  try { return validateConfig(JSON.parse(await readFile(path.join(root, "config/portable-free.json"), "utf8"))) }
  catch (error) { if (error.code === "ENOENT") return structuredClone(DEFAULTS); throw new Error("Invalid config/portable-free.json (expected version 1 settings; credentials are not printed)") }
}
export function validateConfig(value) {
  if (!value || value.version !== 1 || typeof value.enabled !== "boolean" || !value.providers ||
      Object.keys(value.providers).some((key) => !Object.hasOwn(SOURCES, key)) || Object.values(value.providers).some((v) => typeof v !== "boolean") ||
      !Array.isArray(value.preferred) || value.preferred.length > 100 || value.preferred.some((v) => typeof v !== "string" || v.length > 240 || /[\r\n]/.test(v)) ||
      typeof (value.openrouterKey ?? "") !== "string" || /[\r\n]/.test(value.openrouterKey || "") || (value.openrouterKey || "").length > 4096) throw new Error("Invalid free router settings")
  return { version: 1, enabled: value.enabled, providers: { opencode: value.providers.opencode === true, openrouter: value.providers.openrouter === true }, preferred: [...value.preferred], openrouterKey: value.openrouterKey || "" }
}
const json = (res, code, value, headers = {}) => {
  res.writeHead(code, { "content-type": "application/json", "cache-control": "no-store", ...headers })
  res.end(JSON.stringify(value))
}
const errorJSON = (res, code, message, type = "free_pool_unavailable", extra = {}) => json(res, code, { error: { type, message, ...extra } })
const nextDay = (now) => Date.UTC(new Date(now).getUTCFullYear(), new Date(now).getUTCMonth(), new Date(now).getUTCDate() + 1)
export function retryUntil(response, text, now) {
  const raw = response.headers.get("retry-after")
  if (raw) {
    const until = /^\d+(?:\.\d+)?$/.test(raw) ? now + Number(raw) * 1000 : Date.parse(raw)
    if (Number.isFinite(until) && until > now) return until
  }
  const reset = response.headers.get("x-ratelimit-reset")
  if (reset && Number.isFinite(Number(reset))) {
    const until = Number(reset) > 1e12 ? Number(reset) : Number(reset) * 1000
    if (until > now) return until
  }
  if (/daily|per.day|quota.*(?:exhaust|exceed)|exhaust.*quota/i.test(text)) return nextDay(now)
  // OpenCode's public service reports exhausted free access as "Free usage limit reached",
  // not as a daily quota. Avoid hammering the same exhausted provider on every CLI request.
  const usageLimit = /usage\s+limit(?:\s+has\s+been)?\s+(?:reached|exhausted|exceeded)/i.test(text) ||
    /(?:reached|exhausted|exceeded)\s+(?:the\s+)?(?:free\s+)?usage\s+limit/i.test(text)
  if (response.status === 429 && usageLimit) return now + 24 * 60 * 60 * 1000
  return now + (response.status === 401 || response.status === 403 || response.status === 402 ? 300000 : 60000)
}
const validID = (id) => typeof id === "string" && /^[\w./:@+-]{1,220}$/.test(id)

export async function startRouter({ root, config, fetchImpl = fetch, env = process.env, now = Date.now, catalogueTTL = 300000, onSettings = () => {}, token = randomBytes(32).toString("hex"), port = 0, onShutdown = () => {} }) {
  let settings = validateConfig(config || await loadConfig(root))
  let state = { version: 1, providers: {}, models: {} }
  const stateFile = path.join(root, "state/portable-free-router.json")
  try {
    const saved = JSON.parse(await readFile(stateFile, "utf8"))
    if (saved.version === 1) for (const group of ["providers", "models"]) {
      for (const [key, value] of Object.entries(saved[group] || {})) if (Number.isFinite(value.until) && typeof value.reason === "string") state[group][key] = { until: value.until, reason: value.reason.slice(0, 80) }
    }
  } catch (error) { if (error.code !== "ENOENT") throw new Error("Invalid router cooldown state; keep it or repair it rather than silently resetting provider limits") }
  let saving = Promise.resolve()
  const save = () => (saving = saving.then(() => atomicJSON(stateFile, state)))
  const cache = new Map(); const loading = new Map()
  let last = null; let lastError = null; let active = 0; let settingsSerial = 0; let touchedAt = now()
  const leases = new Map()
  // Multiple CLI requests (for example the main response and a session title) can
  // race through the same provider before a model/provider cooldown is recorded.
  // Serialize each provider's initial response so those cooldowns take effect first.
  const inFlightProviders = new Map()
  const hasKey = () => Boolean(settings.openrouterKey || env.OPENROUTER_API_KEY)
  const providerEnabled = (id) => settings.providers[id] && (id !== "openrouter" || hasKey())
  const blocked = (model) => (state.providers[model.provider]?.until || 0) > now() || (state.models[`${model.provider}/${model.id}`]?.until || 0) > now()

  async function reserveProvider(provider, signal) {
    while (!signal.aborted) {
      const current = inFlightProviders.get(provider)
      if (!current) {
        let unlock
        const entry = { promise: new Promise((resolve) => { unlock = resolve }) }
        inFlightProviders.set(provider, entry)
        let released = false
        return () => {
          if (released) return
          released = true
          if (inFlightProviders.get(provider) === entry) inFlightProviders.delete(provider)
          unlock()
        }
      }
      const released = await new Promise((resolve) => {
        const onAbort = () => {
          signal.removeEventListener("abort", onAbort)
          resolve(false)
        }
        const onRelease = () => {
          signal.removeEventListener("abort", onAbort)
          resolve(true)
        }
        signal.addEventListener("abort", onAbort, { once: true })
        if (signal.aborted) return onAbort()
        current.promise.then(onRelease)
      })
      if (!released) return
    }
  }

  async function catalogue(id) {
    if (!providerEnabled(id)) return []
    if (cache.get(id)?.expires > now()) return cache.get(id).models
    if (loading.has(id)) return loading.get(id)
    const task = (async () => {
      try {
        const response = await fetchImpl(SOURCES[id].catalogue, { signal: AbortSignal.timeout(20000), redirect: "error" })
        const models = normalizeCatalogue(id, await readJSON(response)).filter((m) => validID(m.id))
        cache.set(id, { expires: now() + catalogueTTL, models })
        return models
      } catch { return [] } // no stale, unverified price fallback
      finally { loading.delete(id) }
    })()
    loading.set(id, task)
    return task
  }
  async function candidates(request = {}) {
    const input = Buffer.byteLength(JSON.stringify({ messages: request.messages || [], tools: request.tools || [] })) // conservative UTF-8 bound, not exact tokens
    const output = Math.min(request.max_tokens || request.max_completion_tokens || 8192, 8192)
    const all = (await Promise.all(Object.keys(SOURCES).filter((id) => (state.providers[id]?.until || 0) <= now()).map(catalogue))).flat()
    return all.filter((m) => m.context >= input + output + 1024 && !blocked(m) && compatibleRequest(m, request))
      .sort((a, b) => qualityScore(b, settings.preferred, now()) - qualityScore(a, settings.preferred, now()) || a.id.localeCompare(b.id))
  }
  async function cool(model, response, text = "", reason = "") {
    const shared = [401, 402, 403, 429].includes(response.status)
    // A catalogue can lag a model removal. Keep a model marked "unavailable" out of rotation
    // much longer than ordinary transient/schema incompatibility failures.
    const modelUnavailable = response.status === 404 || reason === "model_unavailable"
    const modelCooldown = modelUnavailable ? 3600000 : 30000
    const until = shared ? retryUntil(response, text, now()) : now() + modelCooldown
    const target = shared ? state.providers : state.models
    target[shared ? model.provider : `${model.provider}/${model.id}`] = { until, reason: `HTTP ${response.status}${reason ? " " + reason : ""}` }
    await save()
  }

  async function completion(req, res, body) {
    if (!settings.enabled) return errorJSON(res, 403, "Auto Free is disabled; enable it in the portable settings first", "router_disabled")
    const invalid = validateRequest(body)
    if (invalid) return errorJSON(res, 400, invalid.message, invalid.type)
    if (active >= 2) return errorJSON(res, 429, "Two free requests are already active; wait before retrying", "router_busy")
    active++
    const abort = new AbortController()
    const disconnect = () => { if (!res.writableEnded) abort.abort() }
    res.on("close", disconnect)
    const attempted = []; const failures = []
    const failed = async (model, status, headers, payload = "") => {
      const failure = upstreamFailure(model, status, payload)
      failures.push(failure)
      lastError = { ...failure, at: now() }
      if (!failure.retryable) {
        const detail = [failure.code, failure.parameter].filter(Boolean).join(", ")
        const { message, ...diagnostic } = failure
        errorJSON(res, failure.status, `${message} (${model.provider}/${model.id}, HTTP ${failure.status}${detail ? "; " + detail : ""}). No paid fallback was attempted.`, "upstream_request_error", { ...diagnostic, attempted })
        return true
      }
      // Genuine request errors do not poison a model for unrelated conversations.
      // Compatibility failures cool only that model; quotas/access still cool the provider.
      await cool(model, { status: failure.status, headers }, typeof payload === "string" ? payload : JSON.stringify(payload), failure.reason)
      return false
    }
    try {
      const pool = await candidates(body)
      for (const model of pool) {
        if (abort.signal.aborted) return
        if (attempted.length >= 6) break
        if (blocked(model) || !providerEnabled(model.provider)) continue
        const releaseProvider = await reserveProvider(model.provider, abort.signal)
        if (!releaseProvider) return
        try {
          // A concurrent attempt may have cooled this model/provider while we waited.
          if (blocked(model) || !providerEnabled(model.provider)) continue
          if (!settings.enabled) return errorJSON(res, 403, "Auto Free was disabled; no further provider was contacted", "router_disabled")
          attempted.push(`${model.provider}/${model.id}`)
          const outgoing = requestFor(model, body, settings, env, req.headers)
          let response
          try {
            response = await fetchImpl(outgoing.url, { method: "POST", headers: outgoing.headers, body: JSON.stringify(outgoing.body),
              signal: AbortSignal.any([abort.signal, AbortSignal.timeout(120000)]), redirect: "error" })
          } catch {
            if (abort.signal.aborted) return
            await failed(model, 503, new Headers())
            continue
          }
          if (!response.ok) {
            let text = ""
            try { text = await readText(response, 65536) } catch {}
            if (await failed(model, response.status, response.headers, text)) return
            continue
          }
          if (!body.stream || response.headers.get("content-type")?.includes("application/json")) {
            let value
            try { value = await readJSON(response, 8 * 1024 * 1024) } catch { await failed(model, 502, response.headers); continue }
            if (value?.error) { if (await failed(model, 200, response.headers, value)) return; continue }
            if (body.stream || !Array.isArray(value?.choices) || !value.choices.length) { await failed(model, 502, response.headers); continue }
            last = { provider: model.provider, model: model.id, at: now() }
            return json(res, 200, value, { "x-portable-free-model": attempted.at(-1) })
          }
          const reader = response.body?.getReader()
          const prefix = []; let size = 0; let initialError; let initialChoice = false
          // Hold complete SSE events before committing headers. Errors can be split across TCP
          // chunks or preceded by keepalives. Once any choice is emitted, NEVER replay it.
          try {
            while (reader && size < 1024 * 1024 && !initialChoice && !initialError) {
              const part = await reader.read()
              if (part.done) break
              prefix.push(Buffer.from(part.value)); size += part.value.byteLength
              const events = Buffer.concat(prefix).toString("utf8").split(/\r?\n\r?\n/).slice(0, -1)
              for (const event of events) {
                const data = event.split(/\r?\n/).filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n")
                if (!data || data === "[DONE]") continue
                const parsed = JSON.parse(data)
                if (parsed.error) { initialError = parsed.error; break }
                if (Array.isArray(parsed.choices) && parsed.choices.length) { initialChoice = true; break }
              }
            }
          } catch { /* malformed/closed stream, no content committed */ }
          if (abort.signal.aborted) { await reader?.cancel().catch(() => {}); return }
          if (!initialChoice) {
            await reader?.cancel().catch(() => {})
            if (await failed(model, initialError ? 200 : 502, response.headers, initialError || "")) return
            continue
          }
          last = { provider: model.provider, model: model.id, at: now() }
          // The model has produced a valid first event. Let another request start even
          // while this response is still streaming; failures release only after cooldown.
          releaseProvider()
          res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store", "x-portable-free-model": attempted.at(-1) })
          try {
            if (!res.write(Buffer.concat(prefix))) await once(res, "drain", { signal: abort.signal })
            while (true) {
              const chunk = await reader.read()
              if (chunk.done) break
              if (!res.write(Buffer.from(chunk.value))) await once(res, "drain", { signal: abort.signal })
            }
            res.end()
          } catch { res.destroy() }
          finally { await reader.cancel().catch(() => {}) }
          return // NEVER replay a partially emitted response or tool call on another model.
        } finally { releaseProvider() }
      }
      const until = [...Object.values(state.providers), ...Object.values(state.models)].map((v) => v.until).filter((v) => v > now()).sort((a, b) => a - b)[0]
      return errorJSON(res, 503, "No compatible free tool-capable model is available. Check provider keys, request compatibility and cooldowns; no paid fallback was attempted.", "free_pool_unavailable", { attempted, failures, retry_at: until ? new Date(Math.min(until, 8640000000000000)).toISOString() : null })
    } finally { active--; touchedAt = now(); res.off("close", disconnect) }
  }

  async function readBody(req, max = 4 * 1024 * 1024) {
    const chunks = []; let size = 0
    for await (const chunk of req) { size += chunk.length; if (size > max) throw Object.assign(new Error("Request too large"), { status: 413 }); chunks.push(chunk) }
    try { return JSON.parse(Buffer.concat(chunks).toString("utf8")) }
    catch { throw Object.assign(new Error("Invalid JSON"), { status: 400 }) }
  }
  const authorized = (value) => typeof value === "string" && Buffer.byteLength(value) === token.length + 7 && timingSafeEqual(Buffer.from(value), Buffer.from("Bearer " + token))
  const server = http.createServer(async (req, res) => {
    const host = `127.0.0.1:${server.address().port}`
    if (req.headers.host !== host || req.headers.origin && req.headers.origin !== "http://" + host) return errorJSON(res, 403, "Loopback origin required", "forbidden")
    const url = new URL(req.url, "http://" + host)
    if (req.method === "GET" && ["/ui", "/ui.js"].includes(url.pathname)) {
      res.writeHead(200, { "content-type": url.pathname === "/ui" ? "text/html; charset=utf-8" : "application/javascript", "cache-control": "no-store", "x-content-type-options": "nosniff",
        "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'" })
      return res.end(url.pathname === "/ui" ? PAGE : SCRIPT)
    }
    if (!authorized(req.headers.authorization)) return errorJSON(res, 401, "Local router authentication required", "unauthorized")
    try {
      if (req.method === "GET" && url.pathname === "/health") return json(res, 200, { version: 1, pid: process.pid, settingsSerial, enabled: settings.enabled })
      if (req.method === "POST" && ["/lease", "/release"].includes(url.pathname)) {
        const body = await readBody(req, 256)
        if (!/^[a-f0-9]{32}$/.test(body.id || "")) return errorJSON(res, 400, "Invalid local lease", "invalid_request_error")
        if (url.pathname === "/lease") leases.set(body.id, now() + 20000)
        else leases.delete(body.id)
        touchedAt = now()
        return json(res, 200, { ok: true })
      }
      if (req.method === "POST" && url.pathname === "/shutdown") {
        json(res, 200, { stopping: true })
        setImmediate(onShutdown)
        return
      }
      if (req.method === "POST" && url.pathname === "/reload") {
        settings = await loadConfig(root)
        cache.clear()
        return json(res, 200, { reloaded: true })
      }
      if (req.method === "GET" && url.pathname === "/v1/models") return json(res, 200, { object: "list", data: [{ id: "auto", object: "model", owned_by: "portable-free" }] })
      if (req.method === "GET" && url.pathname === "/status") return json(res, 200, {
        settings: { ...settings, openrouterKey: undefined, hasOpenrouterKey: hasKey() }, last, lastError,
        models: (await candidates()).map((m) => ({ ...m, score: qualityScore(m, settings.preferred, now()) })), cooldowns: state,
      })
      if (req.method === "POST" && url.pathname === "/settings") {
        const patch = await readBody(req, 16384)
        const next = validateConfig({ ...settings, ...patch, providers: { ...settings.providers, ...patch.providers }, openrouterKey: patch.removeOpenrouterKey ? "" : patch.openrouterKey || settings.openrouterKey })
        await atomicJSON(path.join(root, "config/portable-free.json"), next)
        settings = next
        cache.clear()
        settingsSerial++
        onSettings(settings)
        return json(res, 200, { saved: true, restartRequired: true })
      }
      if (req.method === "POST" && url.pathname === "/v1/chat/completions") return await completion(req, res, await readBody(req))
      return errorJSON(res, 404, "Unknown router endpoint", "not_found")
    } catch (error) {
      if (!res.headersSent) errorJSON(res, [400, 413].includes(error.status) ? error.status : 500, "Router request failed; no credentials or prompt were logged", "router_error")
      else res.destroy()
    }
  })
  server.requestTimeout = 150000
  server.headersTimeout = 15000
  server.listen(port, "127.0.0.1")
  await once(server, "listening")
  const baseURL = `http://127.0.0.1:${server.address().port}`
  return { baseURL, token, settingsURL: `${baseURL}/ui#${token}`, candidates, get state() { return state }, get last() { return last },
    get activeRequests() { return active },
    idle: () => {
      for (const [id, until] of leases) if (until <= now()) leases.delete(id)
      return !leases.size && !active && now() - touchedAt > 20000
    },
    close: async () => { server.closeAllConnections(); await new Promise((resolve) => server.close(resolve)); await saving } }
}
