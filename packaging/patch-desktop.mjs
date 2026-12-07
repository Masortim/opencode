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

export function patchBundle(code) {
  const ast = parse(code, { ecmaVersion: "latest", sourceType: "module", allowHashBang: true })
  const edits = []
  let environment = 0
  let protocol = 0
  let consoleMessage = 0
  simple(ast, {
    CallExpression(node) {
      if (property(node.callee, "onEveryWebContentsEvent") && staticString(node.arguments[0]) === "console-message") {
        const listener = node.arguments[1]
        if ((listener?.type === "ArrowFunctionExpression" || listener?.type === "FunctionExpression") && listener.params.length >= 3) {
          const [eventParam, levelParam, messageParam] = listener.params
          if ([eventParam, levelParam, messageParam].every((param) => param.type === "Identifier")) {
            const candidates = []
            simple(listener.body, {
              CallExpression(call) {
                if (!property(call.callee, "processMessage") || call.arguments[0]?.type !== "ObjectExpression") return
                const get = (key) => call.arguments[0].properties.find((item) => item.type === "Property" &&
                  (item.key.name ?? staticString(item.key)) === key)?.value
                const data = get("data")
                const level = get("level")
                if (data?.type !== "ArrayExpression" || data.elements.length !== 1 ||
                    data.elements[0]?.type !== "Identifier" || data.elements[0].name !== messageParam.name ||
                    level?.type !== "MemberExpression" || !level.computed || level.property.type !== "Identifier" ||
                    level.property.name !== levelParam.name) return
                candidates.push({ message: data.elements[0], level: level.property })
              },
            })
            if (candidates.length === 1) {
              const match = candidates[0]
              edits.push({ start: eventParam.start, end: listener.params.at(-1).end, text: eventParam.name })
              edits.push({ start: match.message.start, end: match.message.end, text: `${eventParam.name}.message` })
              edits.push({ start: match.level.start, end: match.level.end, text: `${eventParam.name}.level` })
              consoleMessage++
            }
          }
        }
      }
      if (property(node.callee, "assign") && node.callee.object.name === "Object" && processEnv(node.arguments[0])) {
        const settings = node.arguments.find((arg) => arg.type === "ObjectExpression" && arg.properties.some((p) =>
          p.type === "Property" && (p.key.name ?? staticString(p.key)) === "OPENCODE_CLIENT" && staticString(p.value) === "desktop"))
        if (settings) {
          environment++
          // Capture the root BEFORE upstream environment merging; restore all portable roots afterwards.
          const roots = Object.entries({ XDG_DATA_HOME: "data", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache", XDG_STATE_HOME: "state" })
            .map(([key, value]) => `${key}:__ocPortableRoot+${JSON.stringify("/" + value)}`).join(",")
          const temporary = '__ocPortableRoot+"/tmp"'
          const overrides = `{${roots},TMPDIR:${temporary},TMP:${temporary},TEMP:${temporary},OPENCODE_DESKTOP_TEST_ROOT:__ocPortableRoot,OPENCODE_DISABLE_AUTOUPDATE:"1"}`
          const original = code.slice(node.start, node.end - 1)
          edits.push({ start: node.start, end: node.end,
            text: `((__ocPortableRoot)=>${original},__ocPortableRoot?${overrides}:{ }))(process.env.OPENCODE_DESKTOP_TEST_ROOT)` })
        }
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
  return { code: output, environment, protocol, consoleMessage }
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
  const report = { environment: 0, protocol: 0, consoleMessage: 0, files: [] }
  const changes = []
  const samples = []
  for (const file of await filesIn(root)) {
    const input = await readFile(file, "utf8")
    // Avoid parsing large unrelated bundles (the Effect runtime, etc.).
    if (!input.includes("OPENCODE_CLIENT") && !input.includes("setAsDefaultProtocolClient") && !input.includes("console-message")) continue
    for (const marker of ["OPENCODE_CLIENT", "setAsDefaultProtocolClient", "console-message"]) {
      const at = input.indexOf(marker)
      if (at !== -1) samples.push(input.slice(Math.max(0, at - 100), at + 150))
    }
    const result = patchBundle(input)
    report.environment += result.environment
    report.protocol += result.protocol
    report.consoleMessage += result.consoleMessage
    if (result.code !== input) {
      report.files.push(path.relative(root, file).split(path.sep).join("/"))
      changes.push([file, result.code])
    }
  }
  if (report.environment !== 1 || report.protocol !== 1) {
    throw new Error(`Unsupported upstream bundle: expected exactly one environment merge and one protocol registration, got ${JSON.stringify(report)}; source samples: ${JSON.stringify(samples)}`)
  }
  for (const [file, code] of changes) await writeFile(file, code)
  return report
}

// Resolve the entry module's real path so invocation through a symlink stays reliable.
if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  try {
    if (!process.argv[2]) throw new Error("Usage: node packaging/patch-desktop.mjs <extracted-out/main>")
    console.log(JSON.stringify(await patchDirectory(process.argv[2])))
  } catch (error) {
    console.error(error.message)
    process.exitCode = 1
  }
}
