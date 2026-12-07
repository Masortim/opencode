import { spawn } from "node:child_process"
import { randomBytes } from "node:crypto"
import { mkdir, open, readFile, rm, stat } from "node:fs/promises"
import { fileURLToPath } from "node:url"
import path from "node:path"
import os from "node:os"
import { once } from "node:events"
import { isSea } from "node:sea"
import { atomicJSON, loadConfig, startRouter } from "./router.mjs"
import { openCodeConfig } from "./config.mjs"

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const identityFile = (root) => path.join(root, "state/portable-free-runtime.json")
const lockFile = (root) => path.join(root, "state/portable-free-router.lock")
const exists = async (file) => stat(file).then(() => true, (error) => { if (error.code === "ENOENT") return false; throw error })
const alive = (pid) => { try { process.kill(pid, 0); return true } catch (error) { return error.code !== "ESRCH" } }

export async function identity(root) {
  try {
    const value = JSON.parse(await readFile(identityFile(root), "utf8"))
    if (value.version !== 1 || !/^[a-f0-9]{64}$/.test(value.token) || !Number.isInteger(value.port) || value.port < 1 || value.port > 65535) throw new Error("Invalid identity")
    return { baseURL: `http://127.0.0.1:${value.port}`, token: value.token }
  } catch (error) { if (error.code === "ENOENT") return null; throw new Error("Invalid state/portable-free-runtime.json; do not reset it while OpenCode is running") }
}
export async function control(session, route, body) {
  const response = await fetch(session.baseURL + route, { method: body ? "POST" : "GET",
    headers: { authorization: "Bearer " + session.token, ...(body ? { "content-type": "application/json" } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(route === "/status" ? 25000 : 5000), redirect: "error" })
  if (!response.ok) throw new Error(`Local router returned HTTP ${response.status}`)
  return response.json()
}
async function healthy(root) {
  const session = await identity(root)
  if (!session) return null
  try { return (await control(session, "/health")).version === 1 ? session : null } catch { return null }
}
async function daemon(root) {
  await mkdir(path.join(root, "state"), { recursive: true, mode: 0o700 })
  let lock
  try { lock = await open(lockFile(root), "wx", 0o600) }
  catch (error) {
    if (error.code !== "EEXIST") throw error
    const text = await readFile(lockFile(root), "utf8")
    const old = JSON.parse(text)
    if (!Number.isInteger(old.pid) || old.pid < 1 || alive(old.pid)) throw new Error("Another router is starting/running; retry after closing it")
    // A dead PID is not a reason to reset persisted cooldowns or the stable local identity.
    if (await readFile(lockFile(root), "utf8") !== text) throw new Error("Router lock changed; retry")
    await rm(lockFile(root))
    lock = await open(lockFile(root), "wx", 0o600)
  }
  await lock.writeFile(JSON.stringify({ pid: process.pid }))
  await lock.close()
  let router; let timer
  let finish
  const stopped = new Promise((resolve) => { finish = resolve })
  const stop = () => finish()
  process.on("SIGINT", stop); process.on("SIGTERM", stop)
  try {
    const saved = await identity(root)
    router = await startRouter({ root, ...(saved ? { port: Number(new URL(saved.baseURL).port), token: saved.token } : {}), onShutdown: stop })
    await atomicJSON(identityFile(root), { version: 1, port: Number(new URL(router.baseURL).port), token: router.token })
    timer = setInterval(() => { if (router.idle()) stop() }, 1000)
    await stopped
  } finally {
    clearInterval(timer)
    await router?.close()
    await rm(lockFile(root), { force: true })
    process.off("SIGINT", stop); process.off("SIGTERM", stop)
  }
}
function selfCommand(...args) {
  // esbuild bundles entry + all runtime modules into the SEA. Source execution remains testable.
  return isSea() ? [process.execPath, args] : [process.execPath, [fileURLToPath(new URL("./entry.mjs", import.meta.url)), ...args]]
}
async function ensureRouter(root) {
  let session = await healthy(root)
  if (session) { await control(session, "/reload", {}); return session }
  const [executable, args] = selfCommand("--router-daemon", root)
  const log = await open(path.join(root, "state/portable-free-router.log"), "a", 0o600)
  let child
  try {
    child = spawn(executable, args, { detached: true, stdio: ["ignore", log.fd, log.fd], windowsHide: true })
    child.unref()
  } finally { await log.close() }
  const failed = new Promise((resolve) => child.once("error", () => resolve(true)))
  const deadline = Date.now() + 12000
  while (Date.now() < deadline) {
    session = await healthy(root)
    if (session) return session
    if (await Promise.race([failed, delay(150).then(() => false)])) break
  }
  throw new Error("Cannot start the portable free router. The stable loopback port may be occupied; close old OpenCode instances and see state/portable-free-router.log (no prompts or provider keys are logged)")
}
function openBrowser(url) {
  // URL is generated locally, never a shell command or untrusted provider-supplied string.
  const command = process.platform === "win32" ? ["rundll32.exe", ["url.dll,FileProtocolHandler", url]] : process.platform === "darwin" ? ["open", [url]] : ["xdg-open", [url]]
  const child = spawn(command[0], command[1], { stdio: "ignore", detached: true, windowsHide: true })
  child.on("error", () => {})
  child.unref()
}
export async function appPath(root, file) {
  const relative = (await readFile(path.join(root, file), "utf8")).trim().replaceAll("\\", "/")
  if (!relative.startsWith("bin/") || relative.split("/").some((v) => v === ".." || v === ".") || relative.includes(":")) throw new Error(`Invalid ${file}`)
  const absolute = path.join(root, relative)
  if (!await exists(absolute)) throw new Error(`Missing executable listed in ${file}`)
  return absolute
}
export async function runChild(executable, args, env = process.env) {
  const child = spawn(executable, args, { env, stdio: "inherit", cwd: process.cwd(), windowsHide: false })
  const handlers = Object.fromEntries(["SIGINT", "SIGTERM", "SIGHUP"].map((signal) => [signal, () => child.kill(signal)]))
  for (const [signal, handler] of Object.entries(handlers)) process.on(signal, handler)
  try {
    const [code, signal] = await once(child, "exit")
    return code ?? (128 + (os.constants.signals[signal] || 1))
  } finally { for (const [signal, handler] of Object.entries(handlers)) process.off(signal, handler) }
}

// The desktop's CLI service is kept in this package's XDG state tree and can outlive Electron.
// Stop it with the official CLI command; never kill a PID discovered outside this portable root.
export async function stopManagedService(root, run = runChild) {
  const registration = path.join(root, "state", "opencode", "service.json")
  if (!await exists(registration)) return false
  const executable = await appPath(root, "cli.path")
  const env = { ...process.env, HOME: root, USERPROFILE: root,
    XDG_DATA_HOME: path.join(root, "data"), XDG_CONFIG_HOME: path.join(root, "config"),
    XDG_CACHE_HOME: path.join(root, "cache"), XDG_STATE_HOME: path.join(root, "state"),
    TMPDIR: path.join(root, "tmp"), TMP: path.join(root, "tmp"), TEMP: path.join(root, "tmp"),
    OPENCODE_DISABLE_MODELS_FETCH: "1", OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_CONFIG_PROJECT_DISABLE: "1" }
  for (const key of ["OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG", "OPENCODE_API_KEY", "OPENROUTER_API_KEY",
    "OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD"]) delete env[key]
  const code = await run(executable, ["service", "stop"], env)
  if (code !== 0 || await exists(registration)) throw new Error("Could not confirm the portable OpenCode background service stopped; do not move the folder yet")
  return true
}

// In v2 --standalone is not actually global: purely local utility subcommands reject it.
export function cliArguments(args) {
  if (args.includes("--standalone") || args.some((arg) => ["--help", "-h", "--version", "-v"].includes(arg))) return args
  const valueFlags = new Set(["--log-level", "--session", "-s", "--prompt", "-p", "--server", "--completions"])
  let index = 0
  while (index < args.length && args[index].startsWith("-")) { const flag = args[index++]; if (valueFlags.has(flag)) index++ }
  const command = args[index]; const subcommand = args[index + 1]
  if (["upgrade", "update", "uninstall", "serve", "service", "acp", "pair"].includes(command) ||
      command === "debug" && ["paths", "heap-dump", undefined].includes(subcommand) ||
      command === "mcp" && ["add", undefined].includes(subcommand) ||
      command === "plugin" && ["add", "remove", undefined].includes(subcommand)) return args
  return ["--standalone", ...args]
}

export async function main(args = process.argv.slice(2)) {
  if (args[0] === "--cloud-test") {
    const { cloudTest } = await import("./cloud-test.mjs")
    await cloudTest(args[1])
    return 0
  }
  if (args[0] === "--self-test" || args[0] === "--integration-test") {
    const { selfTest } = await import("./selftest.mjs")
    await selfTest(args[0] === "--integration-test" ? args[1] : undefined)
    return 0
  }
  if (args[0] === "--router-daemon") { await daemon(path.resolve(args[1])); return 0 }
  const [givenRoot, mode, ...appArgs] = args
  if (!givenRoot || !["desktop", "cli", "web", "settings", "status", "stop"].includes(mode)) throw new Error("Use the portable run launcher, not this internal executable")
  const root = path.resolve(givenRoot)
  if (mode === "web" && (!/^\d{1,5}$/.test(process.env.OPENCODE_PORT || "0") || Number(process.env.OPENCODE_PORT || "0") > 65535)) throw new Error("OPENCODE_PORT must be 0..65535")
  for (const dir of ["config", "state", "tmp"]) await mkdir(path.join(root, dir), { recursive: true, mode: 0o700 })
  if (mode === "stop") {
    const stoppedService = await stopManagedService(root)
    const session = await healthy(root)
    if (session) {
      await control(session, "/shutdown", {})
      const deadline = Date.now() + 4000
      while (await exists(lockFile(root)) && Date.now() < deadline) await delay(50)
    }
    const stopped = [stoppedService && "portable OpenCode background service", session && "Auto Free router"].filter(Boolean)
    console.log(stopped.length ? `Stopped ${stopped.join(" and ")}.` : "No portable OpenCode service or Auto Free router is running.")
    return 0
  }
  const firstDesktop = mode === "desktop" && !await exists(path.join(root, "config/portable-free.json")) && process.env.OPENCODE_PORTABLE_NONINTERACTIVE !== "1"
  let config = await loadConfig(root)
  let session; let timer; let lease
  try {
    if (config.enabled || firstDesktop || mode === "settings" || mode === "status") {
      session = await ensureRouter(root)
      lease = { id: randomBytes(16).toString("hex") }
      await control(session, "/lease", lease)
      timer = setInterval(() => { control(session, "/lease", lease).catch(() => {}) }, 5000)
    }
    if (mode === "status") {
      console.log(JSON.stringify(await control(session, "/status"), null, 2))
      return 0
    }
    if (mode === "settings" || firstDesktop) {
      const serial = (await control(session, "/health")).settingsSerial
      const url = session.baseURL + "/ui#" + session.token
      console.error("Auto Free setup (local only): " + url + "\nSave the settings page to continue. Provider quotas still apply; no paid fallback.")
      if (process.env.OPENCODE_PORTABLE_NO_BROWSER !== "1") openBrowser(url)
      while ((await control(session, "/health")).settingsSerial === serial) await delay(500)
      config = await loadConfig(root)
      if (mode === "settings") return 0
    }
    let env = { ...process.env }
    if (config.enabled) {
      env.OPENCODE_CONFIG_CONTENT = openCodeConfig(session.baseURL, session.token, env.OPENCODE_CONFIG_CONTENT)
      // Never reuse an unrelated/stale CLI background server with a different virtual-provider config.
      if (mode === "cli" && appArgs.some((v) => v === "--server" || v.startsWith("--server="))) throw new Error("--server cannot be combined with Auto Free; disable Auto Free for a remote server")
    }
    const executable = await appPath(root, mode === "desktop" ? "desktop.path" : "cli.path")
    const childArgs = mode === "web" ? ["serve", "--hostname", "127.0.0.1", "--port", process.env.OPENCODE_PORT || "0", ...appArgs] :
      mode === "cli" && config.enabled ? cliArguments(appArgs) : appArgs
    return await runChild(executable, childArgs, env)
  } finally {
    clearInterval(timer)
    if (session && lease) await control(session, "/release", lease).catch(() => {})
  }
}
