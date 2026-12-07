import { main } from "./runtime.mjs"

main().then((code) => { process.exitCode = code }, (error) => {
  console.error("OpenCode Portable: " + error.message)
  process.exitCode = 1
})
