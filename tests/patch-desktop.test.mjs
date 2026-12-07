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
prepare();`

test("Windows: preserve portable paths through upstream environment merge/deletion", () => {
  let registrations = 0
  const root = "C:/USB folder/Код!"
  const process = { platform: "win32", env: { OPENCODE_DESKTOP_TEST_ROOT: root, XDG_STATE_HOME: root + "/state" } }
  const { code, environment, protocol } = patchBundle(source)
  const shellEnv = {
    XDG_DATA_HOME: "C:/host/data", XDG_CONFIG_HOME: "C:/host/config", XDG_STATE_HOME: "C:/host/state",
    OPENCODE_DESKTOP_TEST_ROOT: "C:/wrong-root", PATH: "C:/host/bin",
  }
  vm.runInNewContext(code, { process, shellEnv, app: { isPackaged: true, setAsDefaultProtocolClient() { registrations++ } } })
  assert.equal(environment, 1)
  assert.equal(protocol, 1)
  for (const [key, dir] of Object.entries({ XDG_DATA_HOME: "data", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache", XDG_STATE_HOME: "state", TMPDIR: "tmp" })) {
    assert.equal(process.env[key], root + "/" + dir)
  }
  assert.equal(process.env.OPENCODE_DESKTOP_TEST_ROOT, root)
  assert.equal(process.env.OPENCODE_DISABLE_AUTOUPDATE, "1")
  assert.equal(process.env.PATH, "C:/host/bin")
  assert.equal(registrations, 0)
})

test("Electron console-message callback uses the event object, not deprecated positional args", () => {
  const input = `externalApi.onEveryWebContentsEvent("console-message",(event,level,message)=>{
    logger.processMessage({data:[message],level:levels[level],variables:{processType:"renderer"}})
  })`
  const result = patchBundle(input)
  assert.equal(result.consoleMessage, 1)
  assert.match(result.code, /\(event\)=>/)
  assert.match(result.code, /data:\[event\.message\]/)
  assert.match(result.code, /level:levels\[event\.level\]/)
  const messages = []
  vm.runInNewContext(result.code, {
    levels: ["debug", "info", "warn", "error"],
    logger: { processMessage: (value) => messages.push(value) },
    externalApi: { onEveryWebContentsEvent: (_name, callback) => callback({ level: 3, message: "test", lineNumber: 4, sourceId: "test.js" }) },
  })
  assert.deepEqual(JSON.parse(JSON.stringify(messages)), [{ data: ["test"], level: "error", variables: { processType: "renderer" } }])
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
