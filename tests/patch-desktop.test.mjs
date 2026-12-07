import assert from "node:assert/strict"
import { test } from "node:test"
import vm from "node:vm"
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import os from "node:os"
import path from "node:path"
import { patchBundle, patchDirectory } from "../packaging/patch-desktop.mjs"

const source = `
function prepare(){
  if(!shellEnv?.XDG_STATE_HOME) delete process.env.XDG_STATE_HOME;
  Object.assign(process.env,{...shellEnv,OPENCODE_EXPERIMENTAL_ICON_DISCOVERY:"true",OPENCODE_CLIENT:"desktop"});
  if(app.isPackaged||process.env.OPENCODE_DESKTOP_DISABLE_PROTOCOL_REGISTRATION!=="1")app.setAsDefaultProtocolClient("opencode");
}
const probe=Effect.fn("BackgroundService.probe")(function*(){const service=yield* Effect.promise(takeSidecarProbe);return service;});
function startService(){
  const setup={file:"/portable/state/opencode/service.json",client:{Service:{
    stop:(options)=>{events.push(["stop",options]);return Promise.resolve()},
    ensure:(options)=>{events.push(["ensure",options]);return Promise.resolve("ready")}
  }}};
  const run=(version)=>setup.client.Service.ensure({version});
  return run("2.4.5");
}
prepare();`

for (const platform of ["linux", "darwin", "win32"]) {
  test(`${platform}: preserve all portable paths through login-shell merge/deletion`, () => {
    let registrations = 0
    const root = platform === "win32" ? "C:/USB folder/Код!" : "/media/USB folder/Код!"
    const process = { platform, env: { OPENCODE_DESKTOP_TEST_ROOT: root, XDG_STATE_HOME: root + "/state" } }
    const { code, environment, protocol } = patchBundle(source)
    const shellEnv = platform === "win32" ? null : {
      XDG_DATA_HOME: "/host/data", XDG_CONFIG_HOME: "/host/config", XDG_STATE_HOME: "/host/state",
      OPENCODE_DESKTOP_TEST_ROOT: "/wrong-root", PATH: "/host/bin",
    }
    vm.runInNewContext(code, { process, shellEnv, Effect: { fn: () => (value) => value }, events: [],
      app: { isPackaged: true, setAsDefaultProtocolClient() { registrations++ } } })
    assert.equal(environment, 1)
    assert.equal(protocol, 1)
    for (const [key, dir] of Object.entries({ XDG_DATA_HOME: "data", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache", XDG_STATE_HOME: "state", TMPDIR: "tmp" })) {
      assert.equal(process.env[key], root + "/" + dir)
    }
    assert.equal(process.env.OPENCODE_DESKTOP_TEST_ROOT, root)
    assert.equal(process.env.OPENCODE_DISABLE_AUTOUPDATE, "1")
    assert.equal(registrations, 0)
    if (shellEnv) assert.equal(process.env.PATH, "/host/bin")
  })
}

test("portable desktop skips stale sidecar adoption and replaces only its local service with PTY handoff", async () => {
  const process = { env: { OPENCODE_DESKTOP_TEST_ROOT: "/portable" } }
  const events = []
  const patched = patchBundle(source + String.fromCharCode(10) + ";globalThis.probeFixture=probe;globalThis.startServiceFixture=startService;")
  assert.equal(patched.service_probe, 1)
  assert.equal(patched.service_ensure, 1)
  const context = { process, shellEnv: null, events, Effect: { fn: () => (value) => value },
    app: { isPackaged: true, setAsDefaultProtocolClient() {} } }
  vm.runInNewContext(patched.code, context)
  const probed = context.probeFixture().next()
  assert.equal(probed.done, true)
  assert.equal(probed.value, undefined)
  await context.startServiceFixture()
  assert.deepEqual(JSON.parse(JSON.stringify(events)), [
    ["stop", { file: "/portable/state/opencode/service.json", pty: "handoff" }],
    ["ensure", { version: "2.4.5" }],
  ])

  const ordinaryEvents = []
  const ordinary = { process: { env: {} }, shellEnv: null, events: ordinaryEvents,
    Effect: { fn: () => (value) => value }, app: { isPackaged: true, setAsDefaultProtocolClient() {} } }
  vm.runInNewContext(patched.code, ordinary)
  await ordinary.startServiceFixture()
  assert.deepEqual(JSON.parse(JSON.stringify(ordinaryEvents)), [["ensure", { version: "2.4.5" }]])
})

test("preserve Linux short IPC alias across shell environment merge", () => {
  const process = { env: { OPENCODE_DESKTOP_TEST_ROOT: "/a/deeply/nested/portable", OPENCODE_PORTABLE_TMP: "/tmp/ocp.test/t" } }
  vm.runInNewContext(patchBundle(source).code, { process, shellEnv: { TMPDIR: "/host/tmp", OPENCODE_PORTABLE_TMP: "/wrong" },
    Effect: { fn: () => (value) => value }, events: [], app: { isPackaged: true } })
  assert.equal(process.env.TMPDIR, "/tmp/ocp.test/t")
  assert.equal(process.env.TEMP, "/tmp/ocp.test/t")
  assert.equal(process.env.OPENCODE_PORTABLE_TMP, "/tmp/ocp.test/t")
  assert.equal(process.env.XDG_STATE_HOME, "/a/deeply/nested/portable/state")
})

test("keep the virtual free provider config through an overriding login shell", () => {
  const content = '{"model":"portable-free/auto","providers":{"portable-free":{"settings":{"apiKey":"local-only"}}}}'
  const process = { env: { OPENCODE_DESKTOP_TEST_ROOT: "/portable", OPENCODE_CONFIG_CONTENT: content } }
  vm.runInNewContext(patchBundle(source).code, { process, shellEnv: { OPENCODE_CONFIG_CONTENT: '{"model":"paid/model"}' },
    Effect: { fn: () => (value) => value }, events: [], app: { isPackaged: true } })
  assert.equal(process.env.OPENCODE_CONFIG_CONTENT, content)
})

test("minified/computed property names and unrelated Object.assign calls", () => {
  const input = 'let a=Object.assign({},x);Object["assign"](process["env"],{...b,"OPENCODE_CLIENT":"desktop"});p["setAsDefaultProtocolClient"]("opencode");'
  const result = patchBundle(input)
  assert.equal(result.environment, 1)
  assert.equal(result.protocol, 1)
  assert.ok(result.code.startsWith("let a=Object.assign({},x);"))
})

test("Rolldown production minifier uses static template literals", () => {
  const input = 'Object.assign(process.env,{...b,OPENCODE_CLIENT:`desktop`});p.setAsDefaultProtocolClient(`opencode`);'
  const result = patchBundle(input)
  assert.equal(result.environment, 1)
  assert.equal(result.protocol, 1)
  const computed = 'Object[`assign`](process[`env`],{...b,[`OPENCODE_CLIENT`]:`desktop`});p[`setAsDefaultProtocolClient`](`opencode`);'
  assert.equal(patchBundle(computed).environment, 1)
  assert.equal(patchBundle(computed).protocol, 1)
})

test("no portable root: don't invent relative XDG paths", () => {
  const process = { env: {} }
  const input = 'Object.assign(process.env,{...shellEnv,OPENCODE_CLIENT:"desktop"})'
  vm.runInNewContext(patchBundle(input).code, { process, shellEnv: { XDG_DATA_HOME: "/normal" } })
  assert.equal(process.env.XDG_DATA_HOME, "/normal")
  assert.equal(process.env.XDG_STATE_HOME, undefined)
})

test("fail closed on unsupported/duplicate matches, without partial writes", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "oc-patch-"))
  try {
    await writeFile(path.join(root, "a.js"), source)
    await writeFile(path.join(root, "b.js"), source)
    await assert.rejects(patchDirectory(root), /expected exactly one/)
    assert.equal(await readFile(path.join(root, "a.js"), "utf8"), source)
    await rm(path.join(root, "b.js"))
    const result = await patchDirectory(root)
    assert.deepEqual(result.files, ["a.js"])
    assert.equal(result.protocol, 1)
    await assert.rejects(patchDirectory(root), /expected exactly one/)
  } finally { await rm(root, { recursive: true, force: true }) }
})
