OpenCode Portable for Windows x64 (Rune desktop)
====================================================

Extract the WHOLE ZIP into a writable folder, then run run.bat.
Do not start bin/app/opencode-desktop.exe directly: the launcher configures portable
paths. Node, Python and 7-Zip are not needed to run the finished package.

Modes (run.bat / run.ps1):
  run.bat             Desktop (Rune, default)
  run.bat --desktop   Require the desktop app
  run.bat --cli       CLI/TUI in the current working directory
  run.bat --cli debug paths
  run.bat --serve     Explicitly start the local web server
  run.bat --update    Check now for a newer portable release, update in place
  run.bat --no-update Skip the self-update check for this launch
  update.bat          Same check as --update, without starting the app

portable.ini: CLI_ONLY=1 changes the default to CLI; explicit switches win.
AUTOUPDATE=0 disables automatic checks; see "Automatic updates" below.

Automatic updates:
  On interactive launches (desktop, bare --cli) the launcher checks the latest
  release of the Masortim/opencode repository -- portable builds assembled
  automatically from official anomalyco/opencode releases -- at most once per
  UPDATE_CHECK_INTERVAL_HOURS (default 24, state/update-check.json). A newer
  ZIP and its .sha256 are downloaded and verified (checksum, GitHub asset
  digest and size) before only the program files are replaced in place, with
  rollback from a backup copy if the swap fails. data/, config/, cache/,
  state/, desktop/, session/, tmp/, workspace/ and portable.ini are preserved,
  so sessions, settings and this file's choices survive every update. Opt out
  per launch with --no-update, permanently with AUTOUPDATE=0 in portable.ini
  or OPENCODE_PORTABLE_NO_AUTOUPDATE=1; force a check any time with --update
  or update.bat. Scripted CLI calls (arguments after --cli) and --serve do not
  trigger background checks. No network access means the current version
  simply starts. Copies downloaded before portable self-update existed have
  the old launcher without an updater: download the current ZIP once, after
  that every release updates itself.

Proxy for provider connections:
  Set PROXY in portable.ini (for example PROXY=http://127.0.0.1:7890) and
  every provider connection made by the app - CLI and desktop alike - goes
  through that proxy (http://, https://, socks4:// and socks5:// are
  accepted, credentials in the URL are honoured). NO_PROXY lists hosts
  that bypass it; localhost, 127.0.0.1 and ::1 are always bypassed. The
  self-updater applies the same proxy to its own requests when it is
  http/https, but never depends on it alone: it checks for new releases
  primarily via the github.com/releases/latest redirect (not subject to
  the GitHub API per-IP rate limit that shared proxy IPs exhaust, which
  used to surface as "403 Forbidden"), falls back to the API, and finally
  retries directly without the proxy if the proxy route fails. Permanent
  HTTP errors are reported with the server response body instead of being
  retried blindly. Empty PROXY (the default) changes nothing:
  system/shell proxy settings keep working as before. Credentials
  embedded in the proxy URL are stored in plaintext in portable.ini -
  prefer credential-free local proxies. Free-tier provider rate limits
  (for example OpenRouter free models answering 429 "Provider returned
  error"): the app retries them with a countdown for several minutes, and
  if the provider pool stays saturated the final error shows the
  provider's own explanation instead of the generic wrapper message.

OpenCode free-message quota fallback:
  The default OpenCode free models remain primary. If OpenCode returns its
  server-side FreeUsageLimitError/provider.free-limit BEFORE the first response
  output, the rebuilt CLI can retry that step with your own OpenRouter or Groq
  free model. Configure it in portable.ini:
    FREE_LIMIT_FALLBACK=1
    FREE_LIMIT_FALLBACK_PROVIDER=openrouter       # or groq
    FREE_LIMIT_FALLBACK_MODEL=openrouter/free     # exact catalog model ID
    OPENROUTER_API_KEY=your_key                   # or GROQ_API_KEY=your_key
  For Groq use FREE_LIMIT_FALLBACK_PROVIDER=groq and
  FREE_LIMIT_FALLBACK_MODEL=allam-2-7b. Model IDs are exact catalog IDs, not
  the usual provider/model shorthand; OpenRouter IDs can contain slashes.
  Alternatively export OPENROUTER_API_KEY or GROQ_API_KEY in Windows before
  launching. A blank/missing key, unknown provider/model, or invalid selection
  leaves the original OpenCode error visible. The fallback is not a way to
  remove OpenCode's server-side quota: it spends your provider's own quota and
  is subject to that provider's limits and terms. Keys in portable.ini are
  plaintext and portable.ini is preserved by self-updates; prefer Windows
  environment credentials and never commit a real key. Recovery is only done
  before output, so a partially streamed response is never duplicated.
  After a usable fallback step, the session's model selection is updated. A
  fatal fallback error before that leaves the original selection untouched.

Network failures (ECONNRESET: socket connection closed unexpectedly):
  the launcher deliberately does not inject NODE_OPTIONS - the bundled CLI
  does not honour them, and the packaged desktop shell does not apply them
  either (older Electron builds logged "Most NODE_OPTIONs are not supported
  in packaged apps" on every start). The updater retries its release check and downloads up to
  4 times with 2/5/10s backoff (a download lands only from a complete
  .part file, checksum verification stays fail-closed).
  A separate built-in workaround covers networks whose DPI drops the
  post-quantum TLS handshake itself: Bun's ~1.5 KB ClientHello (with the
  X25519MLKEM768 key share) arrives in two TCP segments and is reset,
  while small classical hellos pass, so requests hang or fail with
  ECONNRESET before any response even though curl works. The bundled CLI
  binary is rebuilt for this portable from the pinned upstream release
  source with a per-host fallback (the approach of upstream PR #64572,
  closed unmerged): each host first tries the standard handshake, and only
  if that fails while the classical one completes does it switch to
  classical groups (X25519:P-256:P-384) for that and later requests.
  Certificate verification is unchanged and healthy networks keep
  post-quantum handshakes. BUILD.json (cli_build) records the provenance;
  no admin rights, VPN or external DPI-bypass tool is needed. A reset in the
  middle of a model response stream is upstream behaviour and may still
  require resuming the session manually; newer upstream releases classify
  such network failures and retry them, and portable auto-releases pick
  those versions up automatically.

Local application data:
  data/     sessions, database and logs
  config/   configuration and authorization (opencode/opencode.json is created
            with an empty default config on first launch if neither it nor
            opencode.jsonc exists yet; an existing config is never overwritten)
  cache/    caches and downloaded tools
  state/    CLI state
  desktop/  Rune desktop profile (RUNE_DIRS_ROOT), staged CLI copies
  session/  desktop session data
  tmp/      application temporary files
  workspace/ optional place for projects (not forced as working directory)

This is not a sandbox. HOME/USERPROFILE, SSH/Git settings, external tools,
plugins and project files remain on the host. Windows DPAPI may bind credentials
or cookies to the current account/computer; moving the folder may require
signing in again. AI features require provider configuration and network access.

The upstream desktop auto-update and automatic opencode: protocol
registration stay disabled; the portable launcher's own updater (above) is
the only update path and it only replaces program files. Manual update is
still possible: close the app, back up your data, obtain a NEW portable
folder, then copy data/config/cache/state/desktop/session into it. Never
replace a live folder or copy an old bin/ over the new one by hand.
BUILD.json records upstream version, verified download hash, the desktop
payload kind and the rebuilt CLI provenance (cli_build). Upstream binaries/resources are
otherwise preserved - the CLI binary is rebuilt from the pinned upstream
source as described above; licensing: licenses/.

Upstream: https://github.com/anomalyco/opencode (MIT; see LICENSE).
