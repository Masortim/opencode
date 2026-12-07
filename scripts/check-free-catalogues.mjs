#!/usr/bin/env node
// CI metadata-only smoke. No credentials, conversation, or generation request is sent.
import { SOURCES, normalizeCatalogue, readJSON } from "../free-router/catalogue.mjs"

const results = await Promise.all(Object.entries(SOURCES).map(async ([provider, source]) => {
  try {
    const response = await fetch(source.catalogue, { redirect: "error", signal: AbortSignal.timeout(20000) })
    const models = normalizeCatalogue(provider, await readJSON(response))
    return { provider, eligible: models.length, sample: models.slice(0, 3).map((m) => m.id) }
  } catch { return { provider, eligible: 0, error: "Catalogue unavailable or incompatible (no stale fallback)" } }
}))
console.log(JSON.stringify({ metadataOnly: true, results }))
if (!results.some((result) => result.eligible > 0)) {
  console.error("No live public catalogue currently provides a verifiably free text/tool model; keep the previous working release.")
  process.exitCode = 1
}
