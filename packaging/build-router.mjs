#!/usr/bin/env node
// Native, build-time only. The extracted portable package needs no installed Node/Python.
import { build } from "esbuild"
import postject from "postject"
import { copyFile, mkdir, mkdtemp, readFile, rm, chmod, writeFile } from "node:fs/promises"
import { spawnSync } from "node:child_process"
import { createHash } from "node:crypto"
import { fileURLToPath } from "node:url"
import path from "node:path"
import os from "node:os"

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const NODE_VERSION = "22.22.3" // full matching third-party licence is shipped in licenses/
const args = Object.fromEntries(process.argv.slice(2).map((v) => [v.slice(0, v.indexOf("=")), v.slice(v.indexOf("=") + 1)]))
const platform = process.platform === "win32" ? "windows" : process.platform
const output = args["--output"] && path.resolve(args["--output"])
const sha = (buffer) => createHash("sha256").update(buffer).digest("hex")
function run(command, argv) {
  const result = spawnSync(command, argv, { encoding: "utf8", timeout: 120000 })
  if (result.error || result.status !== 0) throw new Error(`${path.basename(command)} failed: ${result.error?.message || result.stderr || result.stdout}`)
  return result.stdout
}
async function main() {
  if (!output || args["--os"] !== platform || args["--arch"] !== process.arch) throw new Error("Free router must be built on its native OS/architecture; pass --output=FILE --os=TARGET --arch=ARCH")
  if (process.versions.node !== NODE_VERSION) throw new Error(`Build the runtime with Node ${NODE_VERSION}, matching the bundled Node licence (current ${process.versions.node})`)
  await readFile(path.join(ROOT, `licenses/node-v${NODE_VERSION}-LICENSE.txt`))
  await mkdir(path.dirname(output), { recursive: true })
  const temporary = await mkdtemp(path.join(os.tmpdir(), "opencode-sea-"))
  try {
    const bundle = path.join(temporary, "runtime.cjs")
    await build({ entryPoints: [path.join(ROOT, "free-router/entry.mjs")], outfile: bundle,
      bundle: true, platform: "node", format: "cjs", target: "node22", logLevel: "silent" })
    const blob = path.join(temporary, "sea.blob")
    const config = path.join(temporary, "sea.json")
    await writeFile(config, JSON.stringify({ main: bundle, output: blob, disableExperimentalSEAWarning: true, useSnapshot: false, useCodeCache: false }))
    run(process.execPath, ["--experimental-sea-config", config])
    await copyFile(process.execPath, output)
    await chmod(output, 0o755)
    if (process.platform === "darwin") run("codesign", ["--remove-signature", output])
    await postject.inject(output, "NODE_SEA_BLOB", await readFile(blob), {
      sentinelFuse: "NODE_SEA_FUSE_fce680ab2cc467b6e072b8b5df1996b2", machoSegmentName: "NODE_SEA",
    })
    if (process.platform === "darwin") {
      run("codesign", ["--force", "--sign", "-", output])
      run("codesign", ["--verify", output])
    }
    const tested = run(output, ["--self-test"])
    if (!JSON.parse(tested).passed) throw new Error("Native free router self-test failed")
    const binary = await readFile(output)
    console.log(JSON.stringify({ version: 1, executable: "bin/" + path.basename(output), node: NODE_VERSION,
      sha256: sha(binary), bundle_sha256: sha(await readFile(bundle)), target: `${platform}-${process.arch}`, offline_self_test: true }))
  } finally { await rm(temporary, { recursive: true, force: true, maxRetries: 5 }) }
}
main().catch((error) => { console.error(error.message); process.exitCode = 1 })
