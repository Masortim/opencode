export const PROVIDER = "portable-free"
export const MODEL = `${PROVIDER}/auto`

// Use OpenCode v2's built-in adapter, not an npm SDK downloaded on the user's machine.
// The overlay is process-local: no generated API token/baseURL is written to opencode.json.
export function openCodeConfig(baseURL, token, content) {
  let previous
  try { previous = content ? JSON.parse(content) : {} }
  catch { throw new Error("OPENCODE_CONFIG_CONTENT must be valid JSON to merge the Auto Free overlay (its contents are not printed)") }
  if (!previous || typeof previous !== "object" || Array.isArray(previous)) throw new Error("OPENCODE_CONFIG_CONTENT must be a JSON object")
  return JSON.stringify({
    ...previous,
    model: MODEL,
    update: "disable",
    // Do not let auxiliary title/summary agents silently use a configured paid model.
    agents: Object.fromEntries([...new Set(["build", "plan", "title", ...Object.keys(previous.agents || {})])]
      .map((id) => [id, { ...previous.agents?.[id], model: MODEL }])),
    policies: [
      ...(previous.policies || []),
      { action: "provider.use", resource: "*", effect: "deny" },
      { action: "provider.use", resource: PROVIDER, effect: "allow" },
      { action: "websearch.use", resource: "*", effect: "deny" },
    ],
    providers: {
      ...previous.providers,
      [PROVIDER]: {
        name: "Auto Free · portable",
        package: "@opencode/ai/providers/openai-compatible",
        settings: { baseURL: baseURL + "/v1", apiKey: token, provider: PROVIDER },
        models: {
          auto: { name: "Auto Free · ranked text + tools", type: "chat",
            capabilities: { tools: true, input: ["text"], output: ["text"], reasoning: { supported: false } },
            cost: { input: 0, output: 0 }, limit: { context: 32768, output: 8192 } },
        },
      },
    },
  })
}
