#!/usr/bin/env python3
"""Build the OpenCode CLI binary from the pinned upstream source, with the
classical-TLS-handshake fallback for networks that drop post-quantum hellos.

Why rebuild at all: the portable package's desktop shell comes from the
official installer (checksum-pinned in packaging/upstream-lock.json), but the
CLI/sidecar binary inside it runs on Bun 1.4.x, whose fetch sends a ~1.5 KB
TLS ClientHello carrying the post-quantum X25519MLKEM768 key share. Networks
whose DPI drops a two-segment ClientHello then reset or hang every request
(ECONNRESET). Inside a compiled Bun binary that handshake cannot be changed
from outside: Bun has no environment variable for the key-exchange groups,
compiled binaries ignore --preload, and NODE_OPTIONS is both ignored by Bun
and harmful to the Electron shell. Upstream's own fix for this
(anomalyco/opencode#64572, a per-host fallback to classical groups on the
shared fetch) was closed unmerged by automated PR cleanup, so this script
rebuilds the CLI from the pinned upstream release source with that fallback
ported in (packaging/patches/tls-fallback.ts plus exact-match wiring), and
packaging/build-portable.py embeds the result in place of the installer's
CLI binary. The desktop shell remains the official binary. The
same rebuild carries a second exact-match patch (apply_provider_retry_patch)
for gateways like OpenRouter that wrap upstream capacity failures as a
generic "Provider returned error": it surfaces the actionable detail from
the error metadata, honours metadata retry-after hints, and grants bounded
extra retries when a shared upstream pool stays saturated past upstream's
general retry allowance. A third exact-match patch adds opt-in recovery from
OpenCode's server-side free-message quota error: when a step has produced no
output, the runner can resolve the user's configured OpenRouter/Groq free model
and retry that step there. The default OpenCode models remain in use until that
error; a missing fallback key or invalid selection leaves the original error
untouched. A usable fallback step commits that model as the session selection;
a fatal attempt before one leaves the original selection unchanged.

Fail-closed like the rest of the pipeline: the source tarball is pinned by
commit + sha256 in the lock, the Bun version must match the lock, the patch
applies only via exact-match anchors (or detects the fix already present
upstream), and any failure aborts without producing a binary. On success a
summary JSON is written next to the binary (<output>.build.json), which
packaging/build-portable.py verifies before embedding it.

Build dependencies: Python 3.10+, the pinned Bun, network access to
github.com, codeload.github.com and registry.npmjs.org.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import struct
import tarfile
import tempfile
import zipfile
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
PATCH_FILE = ROOT / "packaging" / "patches" / "tls-fallback.ts"
FREE_LIMIT_PATCH_FILE = ROOT / "packaging" / "patches" / "free-limit-fallback.ts"
TARGET = "windows-x64"
# The official CLI zip of the pinned release. Its binary embeds the Rune Web
# bundle (packages/cli/src/app-archive.ts: u32 index length + JSON index +
# brotli bodies) that upstream's CLI build embeds via OPENCODE_WEB_DIR;
# carving that archive out of the official binary lets our patched rebuild
# keep the browser-served web UI without a Rust/wasm toolchain build.
CLI_ZIP_ASSET = "opencode-windows-x64.zip"
WEB_REQUIRED_ASSETS = ("index.html", "boot.js", "app.js", "app_bg.wasm")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

# Exact-match patch anchors against the pinned upstream tree. The util wiring
# mirrors anomalyco/opencode#64572; keep the strings byte-identical to the
# pinned release or the build fails closed instead of shipping unpatched.
UTIL_IMPORT_OLD = 'import { makeGlobalNode } from "./app-node.js"'
UTIL_IMPORT_NEW = 'import { tlsFallbackFetch } from "../tls-fallback.js"\n' + UTIL_IMPORT_OLD
UTIL_FETCH_OLD = """export const fetchLayer = (fetch?: Fetch) =>
  Layer.effect(
    FetchHttpClient.Fetch,
    Effect.gen(function* () {
      // Bun's `typeof fetch` adds `preconnect`, which nothing here calls.
      return fetch ? (fetch as typeof globalThis.fetch) : yield* FetchHttpClient.Fetch
    }),
  )"""
UTIL_FETCH_NEW = """export const fetchLayer = (fetch?: Fetch) =>
  Layer.effect(
    FetchHttpClient.Fetch,
    Effect.gen(function* () {
      // Bun's `typeof fetch` adds `preconnect`, which nothing here calls.
      if (fetch) return fetch as typeof globalThis.fetch
      const ambient = yield* FetchHttpClient.Fetch
      if (ambient !== globalThis.fetch) return ambient
      const log = Effect.runForkWith(yield* Effect.context())
      return tlsFallbackFetch({
        onFallback: (origin) =>
          log(
            Effect.logWarning(
              "The network drops the post-quantum TLS handshake to this host; using the classical handshake",
            ).pipe(Effect.annotateLogs({ origin })),
          ),
      }) as typeof globalThis.fetch
    }),
  )"""
CORE_SENDER_OLD = """import type { Sender, Tls } from "./client-tls.js"

// Bun's fetch takes the client certificate per request.
export function sender(tls: Tls): Sender | undefined {
  return { fetch: globalThis.fetch, init: { tls } }
}

export * as ClientTls from "./client-tls.bun.js\""""
CORE_SENDER_NEW = """import { tlsFallbackFetch } from "@opencode/util/tls-fallback"
import type { Sender, Tls } from "./client-tls.js"

// These requests skip the shared fetch, so they need its handshake fallback here.
const fetch = tlsFallbackFetch() as typeof globalThis.fetch

// Bun's fetch takes the client certificate per request.
export function sender(tls: Tls): Sender | undefined {
  return { fetch, init: { tls } }
}

export * as ClientTls from "./client-tls.bun.js\""""


# Provider-retry patch anchors (see apply_provider_retry_patch). Byte-identical
# to the pinned release tree or the build fails closed; v2.7.0 uses the
# Google-aware layout handled below.
PROVIDER_ERROR_DETAILS_OLD = """export function classifyProviderFailure(input: ProviderFailure): AIError["reason"] {
  const details = {
    message: input.message,
    body: input.rawBody,
    http: input.http,
    cause: input.cause,
    code: reportedCode(input.rawBody, input.http),
  }"""

PROVIDER_ERROR_DETAILS_NEW = """// Gateways such as OpenRouter wrap upstream failures in a generic
// "Provider returned error" message and put the actionable explanation
// (upstream rate-limit reason, retry guidance) in error.metadata.raw;
// surface that text instead of the generic wrapper.
const providerRawDetail = (rawBody: string | undefined) => {
  try {
    const parsed = JSON.parse(rawBody ?? "") as { error?: { metadata?: { raw?: unknown; retry_after_seconds?: unknown } } }
    return parsed?.error?.metadata
  } catch {
    return undefined
  }
}

const providerMessageFromRaw = (input: ProviderFailure): string => {
  if (!/^provider returned (?:an )?error$/i.test(input.message.trim())) return input.message
  const raw = providerRawDetail(input.rawBody)?.raw
  return typeof raw === "string" && raw.trim().length > 0 ? raw.trim() : input.message
}

const providerRetryAfterMs = (input: ProviderFailure): number | undefined => {
  if (input.retryAfterMs !== undefined) return input.retryAfterMs
  const seconds = providerRawDetail(input.rawBody)?.retry_after_seconds
  return typeof seconds === "number" && seconds > 0 ? seconds * 1000 : undefined
}

export function classifyProviderFailure(input: ProviderFailure): AIError["reason"] {
  const details = {
    message: providerMessageFromRaw(input),
    body: input.rawBody,
    http: input.http,
    cause: input.cause,
    code: reportedCode(input.rawBody, input.http),
  }
  const retryAfterMs = providerRetryAfterMs(input)"""

PROVIDER_QUOTA_OLD = "return new AIError.QuotaExceeded({ ...details, retryAfterMs: input.retryAfterMs })"
PROVIDER_QUOTA_NEW = "return new AIError.QuotaExceeded({ ...details, retryAfterMs })"

PROVIDER_RATELIMIT_OLD = """    return new AIError.RateLimit({
      ...details,
      retryAfterMs: input.retryAfterMs,
      rateLimit: input.rateLimit,
    })"""

PROVIDER_RATELIMIT_NEW = """    return new AIError.RateLimit({
      ...details,
      retryAfterMs,
      rateLimit: input.rateLimit,
    })"""

PROVIDER_INTERNAL_OLD = 'return new AIError.Provider({ ...details, problem: "internal", retryAfterMs: input.retryAfterMs })'

PROVIDER_INTERNAL_NEW = 'return new AIError.Provider({ ...details, problem: "internal", retryAfterMs })'

# v2.7.0 already computes a Google-aware retryAfterMs and uses it at all three
# classification sites. Keep the raw gateway detail patch, but adapt to that
# newer layout instead of trying to replace those already-updated returns.
PROVIDER_ERROR_DETAILS_NEW_V2 = """// Gateways such as OpenRouter wrap upstream failures in a generic
// "Provider returned error" message and put the actionable explanation
// (upstream rate-limit reason, retry guidance) in error.metadata.raw;
// surface that text instead of the generic wrapper.
const providerRawDetail = (rawBody: string | undefined) => {
  try {
    const parsed = JSON.parse(rawBody ?? "") as { error?: { metadata?: { raw?: unknown; retry_after_seconds?: unknown } } }
    return parsed?.error?.metadata
  } catch {
    return undefined
  }
}

const providerMessageFromRaw = (input: ProviderFailure): string => {
  if (!/^provider returned (?:an )?error$/i.test(input.message.trim())) return input.message
  const raw = providerRawDetail(input.rawBody)?.raw
  return typeof raw === "string" && raw.trim().length > 0 ? raw.trim() : input.message
}

const providerRetryAfterMs = (input: ProviderFailure): number | undefined => {
  if (input.retryAfterMs !== undefined) return input.retryAfterMs
  const seconds = providerRawDetail(input.rawBody)?.retry_after_seconds
  return typeof seconds === "number" && seconds > 0 ? seconds * 1000 : undefined
}

export function classifyProviderFailure(input: ProviderFailure): AIError["reason"] {
  const details = {
    message: providerMessageFromRaw(input),
    body: input.rawBody,
    http: input.http,
    cause: input.cause,
    code: reportedCode(input.rawBody, input.http),
  }"""

PROVIDER_GOOGLE_RETRY_OLD = "  const retryAfterMs = input.retryAfterMs ?? google.retryAfterMs"
PROVIDER_GOOGLE_RETRY_NEW = "  const retryAfterMs = providerRetryAfterMs(input) ?? google.retryAfterMs"

RETRY_AFTER_MAX_OLD = 'const RETRY_AFTER_MAX = Duration.toMillis("15 minutes")'

RETRY_AFTER_MAX_NEW = RETRY_AFTER_MAX_OLD + """

/**
 * Extra waiting granted after the general retry allowance is spent on a
 * provider capacity failure (RateLimit, or internal Provider failures): shared upstream
 * pools behind gateways (e.g. free-tier models) stay saturated for minutes
 * while still asking clients to retry shortly, so a few increasingly spaced
 * attempts get about three more minutes before the error surfaces.
 */
const PROVIDER_WAIT_MAX_MS = 180_000"""

POLICY_STATE_OLD = """  let attempt = 1
  let timeouts = 0
  return (input: Input) =>"""

POLICY_STATE_NEW = """  let attempt = 1
  let timeouts = 0
  let providerWaitMs = 0
  let providerRetries = 0
  return (input: Input) =>"""

POLICY_EXHAUSTED_OLD = """      if (!next) return undefined
      const [, duration] = next"""

POLICY_EXHAUSTED_NEW = """      if (!next) {
        const reason = input.cause.reason
        const requested = retryAfter(input)
        if (!input.retry) return undefined
        if (reason._tag !== "RateLimit" && !(reason._tag === "Provider" && reason.problem === "internal" && requested !== undefined)) return undefined
        const gap = Math.max(
          Math.min(30_000, 5_000 * 2 ** providerRetries),
          requested === undefined ? 0 : Math.min(requested, 60_000),
        )
        if (providerWaitMs + gap > PROVIDER_WAIT_MAX_MS) return undefined
        providerWaitMs += gap
        providerRetries++
        attempt++
        return { attempt, delay: gap, retry: true }
      }
      const [, duration] = next"""


# Free-limit recovery anchors for the pinned v2.7.0 runner. The new module is
# vendored separately; these replacements only wire it into the existing
# recovery loop and never retry after provider output has started.
FREE_STEP_IMPORT_OLD = 'import { SessionRunnerRetry } from "./retry.js"'
FREE_STEP_IMPORT_NEW = 'import { isFreeUsageLimit } from "../free-limit-fallback.js"\n' + FREE_STEP_IMPORT_OLD

FREE_STEP_OUTCOME_OLD = """  RecoverFull: {}
  Compacted: {}"""
FREE_STEP_OUTCOME_NEW = """  FreeLimit: {}
  RecoverFull: {}
  Compacted: {}"""

FREE_STEP_INPUT_OLD = """  readonly recoverContinuation: boolean
  /** A tool whose successful call ends this turn without another model step. */"""
FREE_STEP_INPUT_NEW = """  readonly recoverContinuation: boolean
  /** Resolve a fallback only before any provider output was recorded. */
  readonly recoverFreeLimit?: (failure: AIError) => Effect.Effect<boolean>
  /** A tool whose successful call ends this turn without another model step. */"""

FREE_STEP_RECOVERY_OLD = """        if (publisher.hasStarted()) yield* publisher.streamed()
        if (streamInterrupted) yield* stopTools"""
FREE_STEP_RECOVERY_NEW = """        // A quota rejection before the first event is safe to move to another
        // model: there is no partial assistant response or tool call to repeat.
        // Do this before publisher.streamed(), so the failed attempt leaves no
        // durable Step.Started/Streamed event behind.
        const recoverFreeLimit = input.recoverFreeLimit
        if (
          !streamInterrupted &&
          !publisher.hasStarted() &&
          !publisher.record().outputStarted &&
          isFreeUsageLimit(streamFailure) &&
          recoverFreeLimit !== undefined &&
          (yield* restore(recoverFreeLimit(streamFailure)))
        )
          return Outcome.FreeLimit()
        if (publisher.hasStarted()) yield* publisher.streamed()
        if (streamInterrupted) yield* stopTools"""

FREE_LLM_IMPORT_OLD = 'import { SessionRunnerRetry } from "./retry.js"'
FREE_LLM_IMPORT_NEW = 'import { freeLimitFallbackRef } from "../free-limit-fallback.js"\n' + FREE_LLM_IMPORT_OLD

FREE_LLM_STATE_OLD = """      let retryAttempt: number | undefined
      let compactedSinceStep = false
      while (true) {"""
FREE_LLM_STATE_NEW = """      let retryAttempt: number | undefined
      let compactedSinceStep = false
      let fallbackModel: typeof first.model | undefined
      let fallbackPrevious: typeof first.session.model | undefined
      let fallbackPending = false
      let fallbackRecovered = false
      const commitFreeLimitFallback = Effect.fnUntraced(function* () {
        if (!fallbackPending || fallbackModel === undefined) return
        // Commit only after the fallback has produced a usable step outcome.
        // A fatal fallback error therefore leaves the user's original selection
        // untouched; a retry keeps the fallback in memory until it succeeds.
        yield* bus.publish(SessionEvent.ModelSelected, {
          sessionID,
          model: fallbackModel.ref,
          previous: fallbackPrevious,
        })
        fallbackPending = false
      })
      const resolveFreeLimitFallback = (loaded: SessionContext.Loaded) =>
        Effect.suspend(() => {
          if (
            fallbackRecovered ||
            (loaded.model.ref.providerID !== "opencode" && loaded.model.ref.providerID !== "opencode-go")
          )
            return Effect.succeed(false)
          const ref = freeLimitFallbackRef()
          if (ref === undefined) return Effect.succeed(false)
          return context.resolveModel(
            { ...loaded.session, model: ref },
            { kind: "primary", agent: loaded.agent.id },
          ).pipe(
            Effect.map((model) => {
              // A plugin must not silently redirect the explicitly selected
              // fallback to a different provider or model.
              if (model.ref.providerID !== ref.providerID || model.ref.id !== ref.id) return false
              fallbackModel = model
              fallbackPrevious = loaded.session.model
              fallbackPending = true
              fallbackRecovered = true
              return true
            }),
            // Missing keys, disabled providers and unknown catalog IDs all
            // preserve the original OpenCode error (fail closed).
            Effect.orElseSucceed(() => false),
          )
        })
      while (true) {"""

FREE_LLM_CALL_OLD = """            recoverContinuation,
            recoverOverflow: Effect.suspend(() =>"""
FREE_LLM_CALL_NEW = """            recoverContinuation,
            recoverFreeLimit: () => resolveFreeLimitFallback(loaded),
            recoverOverflow: Effect.suspend(() =>"""

FREE_LLM_OUTCOME_OLD = """          Compacted: Effect.fnUntraced(function* () {
            recoverOverflow = false"""
FREE_LLM_OUTCOME_NEW = """          FreeLimit: Effect.fnUntraced(function* () {
            if (fallbackModel === undefined)
              return yield* Effect.die(new Error("Free-limit fallback was not resolved"))
            // Retry this logical step with the resolved fallback. The durable
            // model-selection event is committed only after a usable outcome;
            // until then a fatal fallback error leaves the original selection.
            initial = {
              ...loaded,
              session: { ...loaded.session, model: fallbackModel.ref },
              model: fallbackModel,
            }
            assistantMessageID = SessionMessage.ID.create()
          }),
          Compacted: Effect.fnUntraced(function* () {
            recoverOverflow = false"""

FREE_LLM_CHECKED_OLD = "        const checked =\n"
FREE_LLM_CHECKED_NEW = "        const checked: SessionContext.Loaded =\n"
FREE_LLM_LOADED_OLD = "        const loaded =\n"
FREE_LLM_LOADED_NEW = "        const loaded: SessionContext.Loaded =\n"

FREE_LLM_COMPACTION_OLD = """        if (compacted.status === "completed") {
          mediaLimits.clearSession(sessionID)"""
FREE_LLM_COMPACTION_NEW = """        if (compacted.status === "completed") {
          // Compaction itself may have used the fallback before its first
          // provider step; preserve that selection for the reloaded context.
          if (fallbackPending) yield* commitFreeLimitFallback()
          mediaLimits.clearSession(sessionID)"""

FREE_LLM_COMMIT_OLD = """        })
        if (completed !== undefined) return completed"""
FREE_LLM_COMMIT_NEW = """        })
        if (outcome._tag === "Retry" && fallbackPending && fallbackModel !== undefined) {
          // A transparent retry stays on the fallback too, without committing
          // the Session selection until one of those attempts succeeds.
          initial = {
            ...loaded,
            session: { ...loaded.session, model: fallbackModel.ref },
            model: fallbackModel,
          }
        }
        if (
          fallbackPending &&
          (outcome._tag === "Completed" ||
            outcome._tag === "Reloaded" ||
            outcome._tag === "OutputLimit" ||
            outcome._tag === "EmptyResponse" ||
            outcome._tag === "Compacted" ||
            outcome._tag === "TrimMedia" ||
            outcome._tag === "RequireSignature" ||
            outcome._tag === "RecoverFull")
        )
          yield* commitFreeLimitFallback()
        if (completed !== undefined) return completed"""


def digest(file: Path, algorithm="sha256") -> str:
    value = hashlib.new(algorithm)
    with file.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify(file: Path, expected: str):
    if not SHA256_RE.fullmatch(expected or "") or digest(file) != expected:
        raise ValueError(f"Checksum mismatch: {file.name}. Remove the bad cached file and retry.")


def download(url: str, dest: Path, expected: str, offline=False) -> Path:
    if dest.is_file():
        verify(dest, expected)
        print(f"    verified cache: {dest.name}", flush=True)
        return dest
    if offline:
        raise ValueError(f"Offline asset missing: {dest}")
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        print(f"    downloading: {url}", flush=True)
        request = Request(url, headers={"User-Agent": "opencode-portable-cli-builder/1"})
        with urlopen(request, timeout=120) as response, part.open("wb") as stream:
            shutil.copyfileobj(response, stream, 1024 * 1024)
        verify(part, expected)
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)
    return dest


def carve_app_archive(data: bytes) -> bytes:
    """Locate the embedded Rune Web AppArchive inside a compiled CLI binary.

    Format (packages/cli/src/app-archive.ts): little-endian u32 byte length of
    a JSON index, the index mapping asset path -> [offset, length] within the
    brotli-compressed body that follows, all stored verbatim in the binary.
    Every candidate is validated structurally (length prefix matches, index
    parses, required assets present, ranges in bounds); if none validates we
    fail closed rather than guess.
    """
    needle = b'"app_bg.wasm":['
    start = 0
    while True:
        hit = data.find(needle, start)
        if hit < 0:
            break
        start = hit + 1
        # Walk back to candidate object starts (b'{"') near the needle.
        window = max(0, hit - 1024 * 1024)
        probe = hit
        while True:
            brace = data.rfind(b'{"', window, probe)
            if brace < 0 or brace < 4:
                break
            probe = brace
            (index_len,) = struct.unpack_from("<I", data, brace - 4)
            index_end = brace + index_len
            if index_len == 0 or index_end > len(data):
                continue
            try:
                index = json.loads(data[brace:index_end].decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(index, dict):
                continue
            if any(key not in index for key in WEB_REQUIRED_ASSETS):
                continue
            valid = True
            total = 0
            for entry in index.values():
                if not (isinstance(entry, list) and len(entry) == 2
                        and all(isinstance(value, int) and value >= 0 for value in entry)):
                    valid = False
                    break
                offset, size = entry
                if offset != total:  # entries are packed back to back
                    valid = False
                    break
                total += size
            if not valid or brace - 4 + 4 + index_len + total > len(data):
                continue
            return data[brace - 4:index_end + total]
    raise ValueError("Rune Web app archive not found in the official CLI binary; "
                     "upstream embedding layout changed - review manually")


WEB_DECODE_SCRIPT = """
import { brotliDecompressSync } from "node:zlib"
import { readFileSync, writeFileSync, mkdirSync } from "node:fs"
import path from "node:path"
const [archivePath, destDir] = process.argv.slice(2)
const archive = readFileSync(archivePath)
const indexLength = archive.readUInt32LE(0)
const index = JSON.parse(archive.subarray(4, 4 + indexLength).toString("utf8"))
const bodyStart = 4 + indexLength
for (const [key, [offset, size]] of Object.entries(index)) {
  const parts = key.split("/").filter((part) => part && part !== ".")
  if (parts.includes("..") || path.isAbsolute(key)) throw new Error(`unsafe asset path: ${key}`)
  const target = path.join(destDir, ...parts)
  mkdirSync(path.dirname(target), { recursive: true })
  writeFileSync(target, brotliDecompressSync(archive.subarray(bodyStart + offset, bodyStart + offset + size)))
}
"""


def extract_web_assets(cli_zip: Path, bun: Path, work: Path) -> Path:
    """Carve the Rune Web bundle out of the official CLI zip into work/web.

    The zip (pinned by sha256 in the lock) contains the official CLI binary;
    its embedded AppArchive is carved, validated, then decoded to plain files
    with the pinned Bun (the same runtime upstream's build uses), producing
    the directory build.ts expects via OPENCODE_WEB_DIR.
    """
    with zipfile.ZipFile(cli_zip) as archive:
        names = [name for name in archive.namelist()
                 if Path(name).name in ("opencode.exe", "opencode") and not name.endswith("/")]
    if len(names) != 1:
        raise ValueError(f"Expected exactly one CLI binary in {CLI_ZIP_ASSET}, found {len(names)}")
    with zipfile.ZipFile(cli_zip) as archive:
        binary = archive.read(names[0])
    blob = carve_app_archive(binary)
    archive_file = work / "web-app-archive.bin"
    archive_file.write_bytes(blob)
    web_dir = work / "web"
    web_dir.mkdir(parents=True, exist_ok=True)
    script_file = work / "decode-web-assets.mjs"
    script_file.write_text(WEB_DECODE_SCRIPT, encoding="utf-8")
    subprocess.run([str(bun), str(script_file), str(archive_file), str(web_dir)],
                   check=True, capture_output=True, text=True)
    for asset in WEB_REQUIRED_ASSETS:
        file = web_dir / asset
        if not file.is_file() or file.stat().st_size == 0:
            raise ValueError(f"Carved Rune Web bundle is missing {asset}; refusing to build a web-less CLI")
    return web_dir


def load_source_pin(lock: dict, repo: str) -> dict:
    source = lock.get("source")
    if not isinstance(source, dict):
        raise ValueError("packaging/upstream-lock.json has no 'source' pin "
                         "(commit/tarball_sha256/bun_version); run: python scripts/check-upstream.py --refresh-source")
    pin = {"commit": source.get("commit") or "",
           "tarball_sha256": source.get("tarball_sha256") or "",
           "tarball_url": source.get("tarball_url") or "",
           "bun_version": source.get("bun_version") or ""}
    if not COMMIT_RE.fullmatch(pin["commit"]):
        raise ValueError(f"Upstream source pin has no valid commit: {pin['commit']!r}")
    if not SHA256_RE.fullmatch(pin["tarball_sha256"]):
        raise ValueError("Upstream source pin has no valid tarball_sha256")
    if pin["tarball_url"] != f"https://codeload.github.com/{repo}/tar.gz/{pin['commit']}":
        raise ValueError(f"Unexpected source tarball URL in lock: {pin['tarball_url']!r}")
    if not VERSION_RE.fullmatch(pin["bun_version"]):
        raise ValueError(f"Upstream source pin has no valid bun_version: {pin['bun_version']!r}")
    return pin


def _normalized_parts(path_text: str):
    """Normalize a posix path to parts, or None if it escapes above its start."""
    parts = []
    for part in PurePosixPath(path_text).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return tuple(parts)


def extract_tarball(archive: Path, dest: Path) -> Path:
    """Extract a codeload tarball under dest/<single-root>/, rejecting unsafe members.

    Regular files and directories are extracted directly. Symlinks/hardlinks
    must resolve inside the single archive root and are materialized as copies
    (portable across Windows, where symlink creation needs extra privilege).
    """
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError("Source tarball is empty")
        roots = set()
        by_path = {}
        for member in members:
            parts = tuple(part for part in PurePosixPath(member.name).parts if part != ".")
            if (not parts or parts[0] == ".." or ".." in parts
                    or PurePosixPath(member.name).is_absolute() or ":" in member.name):
                raise ValueError(f"Unsafe tarball member path: {member.name}")
            roots.add(parts[0])
            by_path[parts] = member
        if len(roots) != 1:
            raise ValueError(f"Expected one tarball root directory, found {sorted(roots)}")
        root_name = roots.pop()

        def link_target_parts(member):
            if not member.linkname or ":" in member.linkname:
                raise ValueError(f"Unsafe tarball link target: {member.name} -> {member.linkname!r}")
            if member.issym():
                link_dirs = tuple(part for part in PurePosixPath(member.name).parts if part != ".")[:-1]
                resolved = _normalized_parts(str(PurePosixPath(*link_dirs) / member.linkname))
            else:  # hardlink targets are archive-root relative
                resolved = _normalized_parts(member.linkname)
            if resolved is None or not resolved or resolved[0] != root_name:
                raise ValueError(f"Tarball link escapes the source tree: {member.name} -> {member.linkname}")
            return resolved

        extracted_root = dest / root_name
        extracted_root.mkdir(parents=True, exist_ok=True)
        links = []
        for member in members:
            parts = tuple(part for part in PurePosixPath(member.name).parts if part != ".")
            rel = parts[1:]
            if member.issym() or member.islnk():
                link_target_parts(member)  # validate now, materialize below
                links.append((member, parts))
                continue
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported tarball member type: {member.name}")
            if not rel:
                continue
            target_path = extracted_root.joinpath(*rel)
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
                continue
            target_path.parent.mkdir(parents=True, exist_ok=True)
            source_stream = tar.extractfile(member)
            if source_stream is None:
                raise ValueError(f"Cannot read tarball member: {member.name}")
            with source_stream, target_path.open("wb") as output:
                shutil.copyfileobj(source_stream, output)
        for member, parts in links:
            final_parts = link_target_parts(member)
            hops = 0
            while final_parts in by_path and (by_path[final_parts].issym() or by_path[final_parts].islnk()):
                hops += 1
                if hops > 10:
                    raise ValueError(f"Tarball link chain too deep at {member.name}")
                final_parts = link_target_parts(by_path[final_parts])
            source_path = extracted_root.joinpath(*final_parts[1:])
            target_path = extracted_root.joinpath(*parts[1:])
            if not source_path.is_file():
                raise ValueError(f"Tarball link target is not a regular file in the tree: {member.name} -> {member.linkname}")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.exists() or target_path.is_symlink():
                target_path.unlink()
            shutil.copy2(source_path, target_path)
    if not extracted_root.is_dir():
        raise ValueError("Extracted source tree is missing its root directory")
    return extracted_root


def _replace_once(text: str, old: str, new: str, where: str) -> str:
    count = text.count(old)
    if count != 1:
        raise ValueError(f"Patch anchor in {where} matched {count} times (expected exactly 1); "
                         "the pinned upstream tree changed - update packaging/build-cli.py anchors")
    return text.replace(old, new)


def apply_tls_patch(tree: Path, fallback_text: str) -> str:
    """Wire the classical-handshake fallback into the pinned source tree.

    Returns "applied" when this build ported the fallback, or
    "upstream-native" when the pinned release already contains it.
    """
    if "tlsFallbackFetch" not in fallback_text or "CLASSICAL_GROUPS" not in fallback_text:
        raise ValueError("Vendored tls-fallback.ts patch file is incomplete; refusing to build")
    util_file = tree / "packages/util/src/effect/app-node-platform.ts"
    core_file = tree / "packages/core/src/effect/client-tls/client-tls.bun.ts"
    new_file = tree / "packages/util/src/tls-fallback.ts"
    for required in (util_file, core_file):
        if not required.is_file():
            raise ValueError(f"Pinned source tree is missing {required.relative_to(tree)}; unsupported upstream layout")
    util_text = util_file.read_text(encoding="utf-8")
    core_text = core_file.read_text(encoding="utf-8")
    wired = "tlsFallbackFetch" in util_text and "tlsFallbackFetch" in core_text
    if wired and new_file.is_file():
        return "upstream-native"
    if wired or new_file.exists():
        raise ValueError("Pinned source tree is only partially TLS-patched; refusing to build on an unexpected tree")
    util_text = _replace_once(util_text, UTIL_IMPORT_OLD, UTIL_IMPORT_NEW, "packages/util/src/effect/app-node-platform.ts (import)")
    util_text = _replace_once(util_text, UTIL_FETCH_OLD, UTIL_FETCH_NEW, "packages/util/src/effect/app-node-platform.ts (fetchLayer)")
    core_text = _replace_once(core_text, CORE_SENDER_OLD, CORE_SENDER_NEW, "packages/core/src/effect/client-tls/client-tls.bun.ts")
    new_file.write_text(fallback_text, encoding="utf-8")
    util_file.write_text(util_text, encoding="utf-8")
    core_file.write_text(core_text, encoding="utf-8")
    if "tlsFallbackFetch" not in util_file.read_text(encoding="utf-8") \
            or "tlsFallbackFetch" not in core_file.read_text(encoding="utf-8") \
            or not new_file.is_file():
        raise ValueError("TLS patch verification failed after applying anchors")
    return "applied"


def apply_provider_retry_patch(tree: Path) -> str:
    """Port the provider-error/retry resilience patch into the pinned tree.

    Gateways such as OpenRouter answer capacity failures from a saturated
    shared upstream pool with a generic "Provider returned error" body whose
    actionable detail (rate-limit reason, retry_after_seconds) lives in
    error.metadata - and those pools stay saturated for minutes, past
    upstream's ~84s general retry allowance. The patch surfaces the real
    reason as the error message, feeds metadata retry-after into the retry
    schedule, and grants RateLimit/ProviderInternal failures a bounded
    extra retry budget (see PROVIDER_WAIT_MAX_MS in model-retry.ts).

    Returns "applied" when this build ported the patch, or
    "already-applied" when the pinned tree already carries it.
    """
    error_file = tree / "packages/ai/src/provider-error.ts"
    retry_file = tree / "packages/core/src/model-retry.ts"
    for required in (error_file, retry_file):
        if not required.is_file():
            raise ValueError(f"Pinned source tree is missing {required.relative_to(tree)}; unsupported upstream layout")
    error_text = error_file.read_text(encoding="utf-8")
    retry_text = retry_file.read_text(encoding="utf-8")
    error_patched = "providerMessageFromRaw(input)" in error_text
    retry_patched = "PROVIDER_WAIT_MAX_MS" in retry_text and "providerWaitMs" in retry_text
    error_unpatched = "message: input.message," in error_text
    retry_unpatched = "if (!next) return undefined" in retry_text
    if error_patched and retry_patched and not error_unpatched and not retry_unpatched:
        return "already-applied"
    if error_patched or retry_patched or not error_unpatched or not retry_unpatched:
        raise ValueError("Pinned source tree is only partially provider-retry-patched; refusing to build on an unexpected tree")
    error_where = "packages/ai/src/provider-error.ts"
    retry_where = "packages/core/src/model-retry.ts"
    if PROVIDER_GOOGLE_RETRY_OLD in error_text:
        # v2.7.0 already has the Google retry-after calculation and updated
        # QuotaExceeded/RateLimit/Provider returns.
        error_text = _replace_once(
            error_text, PROVIDER_ERROR_DETAILS_OLD, PROVIDER_ERROR_DETAILS_NEW_V2, error_where + " (v2.7.0)")
        error_text = _replace_once(
            error_text, PROVIDER_GOOGLE_RETRY_OLD, PROVIDER_GOOGLE_RETRY_NEW, error_where + " (retry-after)")
    else:
        error_text = _replace_once(error_text, PROVIDER_QUOTA_OLD, PROVIDER_QUOTA_NEW, error_where)
        error_text = _replace_once(error_text, PROVIDER_RATELIMIT_OLD, PROVIDER_RATELIMIT_NEW, error_where)
        error_text = _replace_once(error_text, PROVIDER_INTERNAL_OLD, PROVIDER_INTERNAL_NEW, error_where)
        error_text = _replace_once(error_text, PROVIDER_ERROR_DETAILS_OLD, PROVIDER_ERROR_DETAILS_NEW, error_where)
    retry_text = _replace_once(retry_text, RETRY_AFTER_MAX_OLD, RETRY_AFTER_MAX_NEW, retry_where)
    retry_text = _replace_once(retry_text, POLICY_STATE_OLD, POLICY_STATE_NEW, retry_where)
    retry_text = _replace_once(retry_text, POLICY_EXHAUSTED_OLD, POLICY_EXHAUSTED_NEW, retry_where)
    error_file.write_text(error_text, encoding="utf-8")
    retry_file.write_text(retry_text, encoding="utf-8")
    if "providerMessageFromRaw(input)" not in error_file.read_text(encoding="utf-8") \
            or "PROVIDER_WAIT_MAX_MS" not in retry_file.read_text(encoding="utf-8"):
        raise ValueError("Provider-retry patch verification failed after applying anchors")
    return "applied"


def apply_free_limit_fallback_patch(tree: Path, fallback_text: str | None = None) -> str:
    """Wire the opt-in OpenCode free-quota fallback into the pinned runner.

    The recovery is deliberately fail-closed: it runs only for the recognized
    ``FreeUsageLimitError`` before any output/event was recorded, and a missing
    key, unknown provider/model, or plugin redirection leaves the original
    error in place. Returns ``applied`` or ``already-applied``; an unexpected
    partially patched tree is rejected rather than built.
    """
    step_file = tree / "packages/core/src/session/runner/step.ts"
    llm_file = tree / "packages/core/src/session/runner/llm.ts"
    helper_file = tree / "packages/core/src/session/free-limit-fallback.ts"
    for required in (step_file, llm_file):
        if not required.is_file():
            raise ValueError(f"Pinned source tree is missing {required.relative_to(tree)}; unsupported upstream layout")
    if fallback_text is None:
        fallback_text = FREE_LIMIT_PATCH_FILE.read_text(encoding="utf-8")
    if "isFreeUsageLimit" not in fallback_text or "freeLimitFallbackRef" not in fallback_text:
        raise ValueError("Vendored free-limit-fallback.ts patch file is incomplete")
    step_text = step_file.read_text(encoding="utf-8")
    llm_text = llm_file.read_text(encoding="utf-8")
    step_patched = "isFreeUsageLimit" in step_text and "Outcome.FreeLimit()" in step_text
    llm_patched = "freeLimitFallbackRef" in llm_text and "FreeLimit: Effect.fnUntraced" in llm_text
    helper_present = helper_file.exists()
    if step_patched and llm_patched and helper_present \
            and helper_file.read_text(encoding="utf-8") == fallback_text:
        return "already-applied"
    if step_patched or llm_patched or helper_present:
        raise ValueError("Pinned source tree is only partially free-limit-fallback-patched; refusing to build")

    step_where = "packages/core/src/session/runner/step.ts"
    llm_where = "packages/core/src/session/runner/llm.ts"
    step_text = _replace_once(step_text, FREE_STEP_IMPORT_OLD, FREE_STEP_IMPORT_NEW, step_where + " (import)")
    step_text = _replace_once(step_text, FREE_STEP_OUTCOME_OLD, FREE_STEP_OUTCOME_NEW, step_where + " (outcome)")
    step_text = _replace_once(step_text, FREE_STEP_INPUT_OLD, FREE_STEP_INPUT_NEW, step_where + " (input)")
    step_text = _replace_once(step_text, FREE_STEP_RECOVERY_OLD, FREE_STEP_RECOVERY_NEW, step_where + " (recovery)")
    llm_text = _replace_once(llm_text, FREE_LLM_IMPORT_OLD, FREE_LLM_IMPORT_NEW, llm_where + " (import)")
    llm_text = _replace_once(llm_text, FREE_LLM_STATE_OLD, FREE_LLM_STATE_NEW, llm_where + " (state)")
    llm_text = _replace_once(llm_text, FREE_LLM_CHECKED_OLD, FREE_LLM_CHECKED_NEW, llm_where + " (checked type)")
    llm_text = _replace_once(llm_text, FREE_LLM_LOADED_OLD, FREE_LLM_LOADED_NEW, llm_where + " (loaded type)")
    llm_text = _replace_once(llm_text, FREE_LLM_COMPACTION_OLD, FREE_LLM_COMPACTION_NEW, llm_where + " (compaction)")
    llm_text = _replace_once(llm_text, FREE_LLM_CALL_OLD, FREE_LLM_CALL_NEW, llm_where + " (attempt input)")
    llm_text = _replace_once(llm_text, FREE_LLM_OUTCOME_OLD, FREE_LLM_OUTCOME_NEW, llm_where + " (outcome)")
    llm_text = _replace_once(llm_text, FREE_LLM_COMMIT_OLD, FREE_LLM_COMMIT_NEW, llm_where + " (commit)")

    helper_file.write_text(fallback_text, encoding="utf-8")
    step_file.write_text(step_text, encoding="utf-8")
    llm_file.write_text(llm_text, encoding="utf-8")
    if "isFreeUsageLimit" not in step_file.read_text(encoding="utf-8") \
            or "freeLimitFallbackRef" not in llm_file.read_text(encoding="utf-8") \
            or not helper_file.is_file():
        raise ValueError("Free-limit fallback patch verification failed after applying anchors")
    return "applied"


def find_bun(explicit=None, expected_version=None) -> Path:
    bun = None
    for candidate in (explicit, os.environ.get("BUN_PATH"), shutil.which("bun")):
        if candidate and Path(candidate).is_file():
            bun = Path(candidate).resolve()
            break
    if bun is None:
        raise ValueError("Bun not found: install the pinned Bun or pass --bun PATH")
    version = subprocess.run([str(bun), "--version"], capture_output=True, text=True, check=True).stdout.strip()
    if expected_version and version != expected_version:
        raise ValueError(f"Expected Bun {expected_version} (pinned in upstream-lock.json), found {version}")
    return bun


def build(args) -> dict:
    lock = json.loads((ROOT / "packaging/upstream-lock.json").read_text(encoding="utf-8"))
    version = args.version or (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if version != lock.get("version"):
        raise ValueError("VERSION and packaging/upstream-lock.json must pin the same upstream release")
    repo = lock.get("repository") or "anomalyco/opencode"
    pin = load_source_pin(lock, repo)
    bun = find_bun(args.bun, pin["bun_version"])
    plain_version = version.removeprefix("v")
    env = os.environ.copy()
    env["PATH"] = str(bun.parent) + os.pathsep + env.get("PATH", "")
    env["OPENCODE_VERSION"] = plain_version
    env["OPENCODE_TARGET"] = args.target

    temp = None
    if args.work:
        work = Path(args.work).resolve()
        work.mkdir(parents=True, exist_ok=True)
    else:
        # Build under the (short) repository dist directory rather than the
        # system temp dir: together with the short extracted-root rename
        # below, the deepest tree paths stay well under Windows' MAX_PATH.
        dist_dir = ROOT / "dist"
        dist_dir.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix="opencode-cli-build-", dir=dist_dir)
        work = Path(temp.name)
    try:
        downloads = Path(args.downloads).resolve() if args.downloads else work / "downloads"
        tarball_name = f"opencode-{pin['commit']}.tar.gz"
        if args.source_tarball:
            tarball = Path(args.source_tarball).resolve()
            verify(tarball, pin["tarball_sha256"])
            print(f"    verified source tarball: {tarball.name}", flush=True)
        else:
            tarball = download(pin["tarball_url"], downloads / tarball_name,
                               pin["tarball_sha256"], args.offline)
        print(f"==> Building CLI {version} ({args.target}) from pinned upstream source", flush=True)
        src_dest = work / "src"
        if src_dest.exists():
            shutil.rmtree(src_dest)
        extracted = extract_tarball(tarball, src_dest)
        # Drop the tarball's long opencode-<commit> root name for path below.
        src = src_dest / "src"
        extracted.rename(src)
        root_pkg = json.loads((src / "package.json").read_text(encoding="utf-8"))
        if str(root_pkg.get("version")) != plain_version:
            raise ValueError(f"Pinned source tree is version {root_pkg.get('version')!r}, expected {plain_version!r}")
        if root_pkg.get("packageManager") != f"bun@{pin['bun_version']}":
            raise ValueError(f"Pinned source tree uses packageManager {root_pkg.get('packageManager')!r}, "
                             f"expected bun@{pin['bun_version']}")
        fallback_text = PATCH_FILE.read_text(encoding="utf-8")
        patch_mode = apply_tls_patch(src, fallback_text)
        print(f"    TLS handshake fallback: {patch_mode}", flush=True)
        retry_patch_mode = apply_provider_retry_patch(src)
        print(f"    Provider error/retry patch: {retry_patch_mode}", flush=True)
        free_limit_patch_mode = apply_free_limit_fallback_patch(src)
        print(f"    Free-limit fallback patch: {free_limit_patch_mode}", flush=True)
        web_assets_mode = "skipped"
        if not args.skip_web_ui:
            # Upstream's CLI build embeds the Rune Web bundle; without it the
            # binary serves no browser UI. Reuse the official bundle of this
            # exact release (pinned zip asset) instead of building the Rust/
            # wasm web app here: carve its embedded archive and hand the
            # decoded files to build.ts via OPENCODE_WEB_DIR.
            cli_zip_pin = (lock.get("assets") or {}).get(CLI_ZIP_ASSET)
            if not isinstance(cli_zip_pin, dict) or not cli_zip_pin.get("sha256"):
                raise ValueError(f"upstream-lock.json has no pinned {CLI_ZIP_ASSET} asset; "
                                 "run: python scripts/check-upstream.py --apply")
            cli_zip = download(cli_zip_pin["url"], downloads / CLI_ZIP_ASSET,
                               cli_zip_pin["sha256"], args.offline)
            web_dir = extract_web_assets(cli_zip, bun, work)
            env["OPENCODE_WEB_DIR"] = str(web_dir)
            web_assets_mode = "official-cli-archive"
            print(f"    Rune Web bundle: {web_assets_mode}", flush=True)
        print("   Installing dependencies (bun install --frozen-lockfile)...", flush=True)
        subprocess.run([str(bun), "install", "--frozen-lockfile"], cwd=src, env=env, check=True)
        # No --skip-install: upstream's build script installs the cross-platform
        # native packages (@opentui/core, @opencode/pty) the target needs.
        build_flags = ["run", "script/build.ts"]
        if args.skip_web_ui:
            build_flags.append("--skip-web-ui")
        if args.skip_ripgrep:
            build_flags.append("--skip-ripgrep")
        print("   Building the CLI binary...", flush=True)
        subprocess.run([str(bun), *build_flags], cwd=src / "packages" / "cli", env=env, check=True)
        binary_name = "opencode.exe" if args.target.startswith("windows") else "opencode"
        binary = src / "packages" / "cli" / "dist" / f"cli-{args.target}" / "bin" / binary_name
        if not binary.is_file() or binary.stat().st_size <= 1_000_000:
            raise ValueError(f"CLI build did not produce a plausible binary at {binary}")
        host_matches = (os.name == "nt") == args.target.startswith("windows")
        if host_matches:
            try:
                shown = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                                       timeout=180, check=False).stdout
            except (subprocess.TimeoutExpired, OSError) as error:
                raise ValueError(f"Built CLI --version smoke check failed to run: {error}") from error
            if plain_version not in shown:
                raise ValueError(f"Built CLI --version does not report {plain_version}: {shown.strip()!r}")
        else:
            print("   Skipping --version smoke check (cross-built binary)", flush=True)
        summary = {"version": version, "target": args.target, "commit": pin["commit"],
                   "tarball_sha256": pin["tarball_sha256"], "bun_version": pin["bun_version"],
                   "tls_patch": patch_mode, "provider_retry_patch": retry_patch_mode,
                   "free_limit_fallback_patch": free_limit_patch_mode,
                   "web_assets": web_assets_mode,
                   "sha256": digest(binary),
                   "size": binary.stat().st_size}
        output = Path(args.output).resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(binary, output)
        summary["output"] = str(output)
        (output.with_name(output.name + ".build.json")).write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"==> CLI binary ready: {output} ({summary['size']} bytes)", flush=True)
        print(f"    sha256 {summary['sha256']}  tls_patch={patch_mode}  provider_retry_patch={retry_patch_mode}  free_limit_fallback_patch={free_limit_patch_mode}  commit={pin['commit'][:12]}", flush=True)
        return summary
    finally:
        if temp is not None:
            if args.keep_work:
                print(f"    kept work directory: {work}", flush=True)
            else:
                temp.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", help="Must match VERSION and upstream-lock.json (no floating latest)")
    parser.add_argument("--output", default=str(ROOT / "dist" / "opencode-cli.exe"),
                        help="Where to write the CLI binary (a <output>.build.json summary is written next to it)")
    parser.add_argument("--target", default=TARGET, help="Upstream CLI build target (default: windows-x64)")
    parser.add_argument("--bun", help="Path to the pinned Bun binary (default: $BUN_PATH or PATH)")
    parser.add_argument("--work", help="Scratch directory for download/extract/build (default: temporary)")
    parser.add_argument("--keep-work", action="store_true", help="Keep the temporary work directory (debugging)")
    parser.add_argument("--downloads", help="Verified source-tarball cache directory")
    parser.add_argument("--offline", action="store_true", help="Never download; require a verified cached tarball")
    parser.add_argument("--source-tarball", help="Use this local tarball instead of downloading (still sha256-verified)")
    parser.add_argument("--skip-web-ui", action="store_true", help="Build without the embedded web UI (faster; not for release)")
    parser.add_argument("--skip-ripgrep", action="store_true", help="Build without the embedded ripgrep binary (offline builds)")
    args = parser.parse_args()
    try:
        build(args)
    except (ValueError, OSError, URLError, subprocess.SubprocessError, tarfile.TarError, KeyError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        print("Windows CLI build failed; no binary was produced.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
