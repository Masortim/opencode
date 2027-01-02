// Portable free-limit recovery, wired into the pinned CLI by build-cli.py.
// This file is deliberately small: the runner decides when a failed step may be
// retried, while this module only recognizes the OpenCode quota error and reads
// the user's explicit fallback selection. No credential is logged or persisted
// by this module.
import { AIError } from "@opencode/ai/effect"
import { Model } from "@opencode/schema/model"
import { Provider } from "@opencode/schema/provider"

const enabled = (value: string | undefined) => ["1", "true", "yes", "on"].includes(value?.trim().toLowerCase() ?? "")

/** True only for OpenCode's server-side free-message quota rejection. */
export const isFreeUsageLimit = (error: unknown): error is AIError =>
  error instanceof AIError &&
  error.reason._tag === "QuotaExceeded" &&
  typeof error.reason.body === "string" &&
  error.reason.body.includes("FreeUsageLimitError")

/**
 * Read the fallback as separate provider and exact catalog model ID. In
 * particular, OpenRouter IDs such as `openrouter/free` contain a slash; do not
 * parse this setting as the usual `provider/model` shorthand.
 *
 * The key check is intentional: a missing key disables recovery and the
 * original OpenCode error remains visible instead of sending an unauthenticated
 * request to a third-party provider. The portable launcher maps the two
 * provider-specific key settings to these standard OpenCode variables.
 */
export const freeLimitFallbackRef = (): Model.Ref | undefined => {
  if (!enabled(process.env.OPENCODE_FREE_LIMIT_FALLBACK)) return undefined
  const provider = (process.env.OPENCODE_FREE_LIMIT_FALLBACK_PROVIDER ?? "openrouter").trim().toLowerCase()
  if (provider !== "openrouter" && provider !== "groq") return undefined
  const key = provider === "openrouter" ? process.env.OPENROUTER_API_KEY : process.env.GROQ_API_KEY
  if (!key?.trim()) return undefined
  const model = (
    process.env.OPENCODE_FREE_LIMIT_FALLBACK_MODEL ?? (provider === "groq" ? "allam-2-7b" : "openrouter/free")
  ).trim()
  if (!model || /\s/.test(model) || model.includes("#")) return undefined
  return Model.Ref.make({
    providerID: Provider.ID.make(provider),
    id: Model.ID.make(model),
  })
}
