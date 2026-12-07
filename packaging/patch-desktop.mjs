// Build-time, fail-closed patch for anomalyco/opencode v2.4.5 main-process bundles.
// Match semantic AST nodes rather than minified variable names. No renderer changes.
import { parse } from "acorn"
import { simple } from "acorn-walk"
import { readdir, readFile, writeFile } from "node:fs/promises"
import { realpathSync } from "node:fs"
import path from "node:path"
import { pathToFileURL } from "node:url"

const staticString = (node) => node?.type === "Literal" ? node.value :
  node?.type === "TemplateLiteral" && node.expressions.length === 0 ? node.quasis[0].value.cooked : undefined
const property = (node, name) => node?.type === "MemberExpression" &&
  (node.computed ? staticString(node.property) === name : node.property.name === name)
const processEnv = (node) => property(node, "env") && node.object.type === "Identifier" && node.object.name === "process"
function memberChain(node) {
  const properties = []
  while (node?.type === "MemberExpression") {
    properties.unshift(node.computed ? staticString(node.property) : node.property.name)
    node = node.object
  }
  return { base: node, properties }
}
function effectFunction(node, name) {
  // Minifiers often collapse `Effect.fn` to a short identifier, but preserve the diagnostic name.
  return node?.type === "CallExpression" && node.callee?.type === "CallExpression" &&
    staticString(node.callee.arguments[0]) === name &&
    ["FunctionExpression", "ArrowFunctionExpression"].includes(node.arguments[0]?.type) ? node.arguments[0] : undefined
}

export function patchBundle(code) {
  const ast = parse(code, { ecmaVersion: "latest", sourceType: "module", allowHashBang: true })
  const edits = []
  let environment = 0
  let protocol = 0
  let service_probe = 0
  let service_ensure = 0
  simple(ast, {
    CallExpression(node) {
      if (property(node.callee, "assign") && node.callee.object.name === "Object" && processEnv(node.arguments[0])) {
        const settings = node.arguments.find((arg) => arg.type === "ObjectExpression" && arg.properties.some((p) =>
          p.type === "Property" && (p.key.name ?? staticString(p.key)) === "OPENCODE_CLIENT" && staticString(p.value) === "desktop"))
        if (settings) {
          environment++
          // Capture the root BEFORE login-shell environment is merged. Upstream deletes XDG_STATE_HOME on Windows
          // and shell startup files may override every XDG variable. Restore all portable roots afterwards.
          const roots = Object.entries({ XDG_DATA_HOME: "data", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache", XDG_STATE_HOME: "state" })
            .map(([key, value]) => `${key}:__ocPortableRoot+${JSON.stringify("/" + value)}`).join(",")
          const temporary = '__ocPortableTmp||__ocPortableRoot+"/tmp"'
          const overrides = `{${roots},TMPDIR:${temporary},TMP:${temporary},TEMP:${temporary},OPENCODE_PORTABLE_TMP:${temporary},OPENCODE_DESKTOP_TEST_ROOT:__ocPortableRoot,OPENCODE_DISABLE_AUTOUPDATE:"1",...(__ocPortableConfig===undefined?{}:{OPENCODE_CONFIG_CONTENT:__ocPortableConfig})}`
          const original = code.slice(node.start, node.end - 1)
          edits.push({ start: node.start, end: node.end,
            text: `((__ocPortableRoot,__ocPortableTmp,__ocPortableConfig)=>${original},__ocPortableRoot?${overrides}:{ }))(process.env.OPENCODE_DESKTOP_TEST_ROOT,process.env.OPENCODE_PORTABLE_TMP,process.env.OPENCODE_CONFIG_CONTENT)` })
        }
      }
      const probe = effectFunction(node, "BackgroundService.probe")
      if (probe) {
        service_probe++
        // A persistent CLI server keeps its original process environment. Do not publish a probed
        // service to renderers before the portable environment has been applied to a fresh service.
        const at = probe.body.start + 1
        edits.push({ start: at, end: at, text: 'if(process.env.OPENCODE_DESKTOP_TEST_ROOT)return void 0;' })
      }
      const chain = memberChain(node.callee)
      if (node.type === "CallExpression" && chain.base?.type === "Identifier" &&
          chain.properties.join(".") === "client.Service.ensure") {
        service_ensure++
        const setup = code.slice(chain.base.start, chain.base.end)
        const service = code.slice(node.callee.object.start, node.callee.object.end)
        const ensure = code.slice(node.start, node.end)
        // Restart only the service registered under this package's XDG_STATE_HOME. PTYs are handed
        // off safely; an unrelated installed OpenCode instance is never targeted. Normal nonportable
        // desktop runs keep upstream's reuse behavior.
        edits.push({ start: node.start, end: node.end,
          text: `(process.env.OPENCODE_DESKTOP_TEST_ROOT?${service}.stop({file:${setup}.file,pty:"handoff"}).then(()=>${ensure}):${ensure})` })
      }
      // Packaged upstream always registers the opencode: protocol, even when its disable env flag is set.
      // A portable copy must not overwrite the installed copy's OS association on every start.
      if (property(node.callee, "setAsDefaultProtocolClient") && staticString(node.arguments[0]) === "opencode") {
        protocol++
        edits.push({ start: node.start, end: node.end, text: "false/* portable: no OS protocol registration */" })
      }
    },
  })
  let output = code
  for (const edit of edits.sort((a, b) => b.start - a.start)) {
    output = output.slice(0, edit.start) + edit.text + output.slice(edit.end)
  }
  // Do not ship syntactically invalid JavaScript even if the upstream bundler changes.
  if (edits.length) parse(output, { ecmaVersion: "latest", sourceType: "module", allowHashBang: true })
  return { code: output, environment, protocol, service_probe, service_ensure }
}

async function filesIn(root) {
  const files = []
  for (const item of await readdir(root, { withFileTypes: true })) {
    const file = path.join(root, item.name)
    if (item.isDirectory()) files.push(...await filesIn(file))
    else if (item.name.endsWith(".js") || item.name.endsWith(".mjs") || item.name.endsWith(".cjs")) files.push(file)
  }
  return files
}

export async function patchDirectory(root) {
  const report = { environment: 0, protocol: 0, service_probe: 0, service_ensure: 0, files: [] }
  const changes = []
  const samples = []
  for (const file of await filesIn(root)) {
    const input = await readFile(file, "utf8")
    // Avoid parsing large unrelated bundles (the Effect runtime, etc.).
    const markers = ["OPENCODE_CLIENT", "setAsDefaultProtocolClient", "BackgroundService.probe", "keepServiceRunning"]
    if (!markers.some((marker) => input.includes(marker))) continue
    for (const marker of markers) {
      const at = input.indexOf(marker)
      if (at !== -1) samples.push(input.slice(Math.max(0, at - 100), at + 150))
    }
    const result = patchBundle(input)
    for (const key of ["environment", "protocol", "service_probe", "service_ensure"]) report[key] += result[key]
    if (result.code !== input) {
      report.files.push(path.relative(root, file).split(path.sep).join("/"))
      changes.push([file, result.code])
    }
  }
  if (report.environment !== 1 || report.protocol !== 1 || report.service_probe !== 1 || report.service_ensure !== 1) {
    throw new Error(`Unsupported upstream bundle: expected exactly one environment merge, protocol registration and portable service config refresh, got ${JSON.stringify(report)}; source samples: ${JSON.stringify(samples)}`)
  }
  for (const [file, code] of changes) await writeFile(file, code)
  return report
}

// Node resolves the entry module's real path; argv may still contain macOS /var -> /private/var.
if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  try {
    if (!process.argv[2]) throw new Error("Usage: node packaging/patch-desktop.mjs <extracted-out/main>")
    console.log(JSON.stringify(await patchDirectory(process.argv[2])))
  } catch (error) {
    console.error(error.message)
    process.exitCode = 1
  }
}
