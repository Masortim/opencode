import assert from "node:assert/strict"
import { test } from "node:test"
import { spawn } from "node:child_process"
import { mkdtemp, mkdir, copyFile, readFile, rm, symlink, writeFile } from "node:fs/promises"
import path from "node:path"
import os from "node:os"
import { fileURLToPath } from "node:url"
import { appPath, control, identity, cliArguments, stopManagedService } from "../free-router/runtime.mjs"
import { DEFAULTS } from "../free-router/router.mjs"

const entry = fileURLToPath(new URL("../free-router/entry.mjs", import.meta.url))
function invoke(root, mode, args = [], env = {}) {
  const child = spawn(process.execPath, [entry, root, mode, ...args], { env: { ...process.env, OPENCODE_PORTABLE_NO_BROWSER: "1", ...env }, stdio: ["ignore", "pipe", "pipe"] })
  let output = "", errors = ""
  child.stdout.on("data", (data) => { output += data })
  child.stderr.on("data", (data) => { errors += data })
  const done = new Promise((resolve, reject) => {
    child.on("error", reject)
    child.on("exit", (code) => resolve({ code, output, errors }))
  })
  return { child, done, errors: () => errors }
}
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
async function packageRoot(t, enabled = true) {
  const temp = await mkdtemp(path.join(os.tmpdir(), "portable-runtime-unit-"))
  const root = path.join(temp, "Код portable != folder")
  await mkdir(path.join(root, "bin"), { recursive: true }); await mkdir(path.join(root, "config"))
  const stub = "bin/" + (process.platform === "win32" ? "stub.exe" : "stub")
  if (process.platform === "win32") await copyFile(process.execPath, path.join(root, stub))
  else await symlink(process.execPath, path.join(root, stub))
  await writeFile(path.join(root, "desktop.path"), stub + "\n")
  await writeFile(path.join(root, "cli.path"), stub + "\n")
  await writeFile(path.join(root, "config/portable-free.json"), JSON.stringify({ ...DEFAULTS, enabled }))
  t.after(async () => {
    await invoke(root, "stop").done
    await rm(temp, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 })
  })
  return root
}

test("supervisor reuses one authenticated router across concurrent apps and preserves its identity on restart", { timeout: 45000 }, async (t) => {
  const root = await packageRoot(t)
  const script = 'process.stdout.write(JSON.stringify({config:JSON.parse(process.env.OPENCODE_CONFIG_CONTENT),args:process.argv.slice(1),cwd:process.cwd()}));setTimeout(()=>{},400)'
  const first = invoke(root, "desktop", ["-e", script, "two words", "", 'quote"and\\'])
  const second = invoke(root, "desktop", ["-e", script])
  const [a, b] = await Promise.all([first.done, second.done])
  assert.equal(a.code, 0, a.errors); assert.equal(b.code, 0, b.errors)
  const data = JSON.parse(a.output), other = JSON.parse(b.output)
  assert.equal(data.config.model, "portable-free/auto")
  assert.deepEqual(data.args, ["two words", "", 'quote"and\\'])
  assert.equal(data.config.providers["portable-free"].settings.baseURL, other.config.providers["portable-free"].settings.baseURL)
  const before = await identity(root)
  assert.equal((await invoke(root, "stop").done).code, 0)
  const again = await invoke(root, "desktop", ["-e", script]).done
  assert.equal(again.code, 0, again.errors)
  assert.deepEqual(await identity(root), before)
  assert.equal(JSON.parse(await readFile(path.join(root, "config/portable-free.json"), "utf8")).openrouterKey, "")
})

test("disabled mode does not start a router or inject a provider; app status is preserved", { timeout: 15000 }, async (t) => {
  const root = await packageRoot(t, false)
  const result = await invoke(root, "cli", ["-e", 'console.log(process.env.OPENCODE_CONFIG_CONTENT||"not-injected");process.exit(23)'], { OPENCODE_CONFIG_CONTENT: "" }).done
  assert.equal(result.code, 23, result.errors)
  assert.equal(result.output.trim(), "not-injected")
  assert.equal(await identity(root), null)
})

test("first desktop launch waits for explicit saved consent; settings UI is local and CSP-protected", { timeout: 30000 }, async (t) => {
  const root = await packageRoot(t, false)
  await rm(path.join(root, "config/portable-free.json"))
  const launch = invoke(root, "desktop", ["-e", 'console.log("fixture-app-started")'], { OPENCODE_PORTABLE_NONINTERACTIVE: "0" })
  t.after(() => launch.child.kill())
  let session
  const deadline = Date.now() + 10000
  while (Date.now() < deadline) {
    session = await identity(root)
    if (session) break
    await wait(100)
  }
  assert.ok(session)
  // Wait for the supervisor to begin its consent wait (rather than racing its initial serial read).
  while (!launch.errors().includes("Save the settings")) await wait(50)
  const page = await fetch(session.baseURL + "/ui")
  assert.match(page.headers.get("content-security-policy"), /frame-ancestors 'none'/)
  assert.doesNotMatch(await page.text(), new RegExp(session.token))
  const response = await fetch(session.baseURL + "/settings", { method: "POST", headers: { authorization: "Bearer " + session.token, "content-type": "application/json" }, body: JSON.stringify({ ...DEFAULTS, enabled: true }) })
  assert.equal(response.status, 200)
  const result = await launch.done
  assert.equal(result.code, 0, result.errors)
  assert.match(result.output, /fixture-app-started/)
})

test("internal paths and remote-server bypass are rejected without shell evaluation", { timeout: 15000 }, async (t) => {
  const root = await packageRoot(t)
  await writeFile(path.join(root, "cli.path"), "bin/../../outside\n")
  await assert.rejects(appPath(root, "cli.path"), /Invalid/)
  const result = await invoke(root, "cli", ["--server", "https://not-called.invalid"]).done
  assert.equal(result.code, 1)
  assert.match(result.errors, /cannot be combined/)
  const session = await identity(root)
  assert.equal((await control(session, "/health")).version, 1)
})


test("free-stop calls only the service registered in the portable XDG state directory", { timeout: 15000 }, async (t) => {
  const root = await packageRoot(t)
  const registration = path.join(root, "state", "opencode", "service.json")
  assert.equal(await stopManagedService(root, async () => { throw new Error("must not run without a registration") }), false)
  await mkdir(path.dirname(registration), { recursive: true })
  await writeFile(registration, JSON.stringify({ version: "2.4.5", pid: 12345 }))
  let observed
  assert.equal(await stopManagedService(root, async (executable, args, env) => {
    observed = { executable, args, env }
    await rm(registration)
    return 0
  }), true)
  assert.equal(observed.executable, path.join(root, "bin", "stub" + (process.platform === "win32" ? ".exe" : "")))
  assert.deepEqual(observed.args, ["service", "stop"])
  assert.equal(observed.env.XDG_STATE_HOME, path.join(root, "state"))
  assert.equal(observed.env.OPENCODE_CONFIG_CONTENT, undefined)
  assert.equal(observed.env.OPENROUTER_API_KEY, undefined)
})

test("private CLI server flags do not break local utility commands", () => {
  for (const args of [["debug", "paths"], ["--log-level", "debug", "debug", "paths"], ["--version"], ["service", "status"], ["service", "stop"], ["run", "--help"]]) assert.deepEqual(cliArguments(args), args)
  for (const args of [[], ["run", "hello"], ["debug", "config"], ["models"], ["auth", "list"]]) assert.deepEqual(cliArguments(args), ["--standalone", ...args])
})
