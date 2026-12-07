OpenCode Portable + Auto Free (Electron desktop)
================================================

Extract the WHOLE archive into a writable folder before running it.
Windows: run.bat
Linux:   ./run.sh
macOS:   ./run.command (or run it from Terminal)
Do not start internal executables or the .app directly: the launcher supplies
portable paths and the Auto Free provider. No installed Node/Python/7-Zip needed.

БЫСТРЫЙ СТАРТ AUTO FREE
----------------------
При первом запуске desktop откроется локальная страница настроек; приложение
ждёт её сохранения. Прочитайте предупреждение о передаче истории, включите
Auto Free и нужных провайдеров. Можно локально ввести свой OpenRouter key;
без него доступен только публичный бесплатный пул OpenCode. Не отправляйте ключ
в чат/issue. После сохранения используется виртуальная модель portable-free/auto.
Для CLI сначала выполните run.bat --free-settings или ./run.sh --free-settings.
После последующих изменений режима закройте и снова запустите OpenCode.
Это НЕ безлимитный API: квоты сохраняются. Если всё недоступно, запрос
останавливается, а не переключается на платную модель.

Modes (run.bat / run.command accept the same switches):
  ./run.sh                  Electron desktop (default native package)
  ./run.sh --desktop        Require Electron, never silently use a browser
  ./run.sh --cli            CLI/TUI, in the caller's working directory
  ./run.sh --cli debug paths
  ./run.sh --serve          Explicit local web-server mode
  ./run.sh --free-settings  Local consent/settings page (save to finish)
  ./run.sh --free-status    Pool, last selection/error, cooldowns; no generation
  ./run.sh --free-stop      Stop the portable CLI service + Auto Free router before moving; close apps first
portable.ini: CLI_ONLY=1 changes the default to CLI; explicit switches win.

AUTO FREE RULES AND PRIVACY
---------------------------
Providers: OpenCode public free cloud models; OpenRouter zero-priced :free variants.
OpenRouter key is optional, entered locally or supplied as OPENROUTER_API_KEY.
A paid OpenCode/Zen key is NEVER sent by the router: it uses the public identity.
Review provider terms/privacy/retention before enabling:
  https://opencode.ai/v2/docs/console/models/
  https://openrouter.ai/docs/api-reference/limits

Five-minute HTTPS catalogue refresh; explicit zero prices across billing fields,
known fixed endpoints, text output + function tools, at least 32K context.
No stale/unknown-price fallback. OpenRouter requests also enforce max_price=0.
Ranking: optional manual priority, coding specialization, reasoning, context,
recency. This is a transparent heuristic, NOT an objective quality benchmark.
Text + JSON function tools only; images/audio/paid web plugins are not forwarded.

Before any output, transient errors and explicit model-specific parameter/schema/
context rejections can switch free model/provider (max 6 attempts). Per-API tool
choice, token-limit and reasoning-history requirements are respected. No-op defaults
may be omitted, but tool schemas, optional arguments, strict=true and forced tool
choice are NEVER weakened to fit a model. Known incompatible models are skipped.
Unknown request/schema errors and explicit content-policy rejections are NOT replayed.
401/402/403/429 cool down the WHOLE provider; Retry-After/reset is honored.
Explicit daily quota without reset waits until next UTC midnight; generic "usage
limit reached" waits 24 hours. A model explicitly marked unavailable is cooled for
one hour. Cooldowns survive restarts. No key/account cycling or quota bypass.
No eligible free model: stop with an explanation, never use a paid model.
--free-status/settings show lastError: provider, model, HTTP status, safe category,
known code/parameter. Raw provider errors can echo prompts/keys and are NOT logged
or included in diagnostics. Do not share keys or conversation history for a bug report.
After response/tool-call output starts, NEVER replay automatically: avoid duplicate
side effects. Malformed conversations are not retried across providers.

Enabling failover permits YOUR CONVERSATION HISTORY, CODE AND TOOL RESULTS to be
sent to ANY selected provider. Do not send secrets to unsuitable free services.
Configuration/key: config/portable-free.json, PLAINTEXT portable storage, POSIX
mode 0600. Windows relies on folder/account ACLs; encrypt/protect the folder.
Keys are never returned in UI/status or written to router logs. No keys/history
are included in fresh releases. Do not share your populated portable folder.
The settings page uses a normal browser (its profile remains outside this folder).

Auto Free injects transient OpenCode v2 defaults/agent overrides and policy that
blocks ordinary other model providers and built-in cloud web-search. opencode.json
is not rewritten. Explicit CLI --server is rejected while Auto Free is enabled.
This is NOT a billing firewall for arbitrary tools/plugins, remote clients or
higher-priority user/organization policies. Disabling Auto Free restores ordinary
OpenCode provider configuration, which can include paid models.
An old session with an explicitly selected model may need portable-free/auto
selected manually. Cloud availability and genuinely unlimited usage are NOT promised.

One authenticated loopback helper is shared by launchers, with a stable identity
in state/. It exits after about 20 idle seconds without launchers/requests.
The desktop refreshes its managed CLI service with the current portable config on
launch (preserving PTY handoff); background generation needs an open portable
launcher. Close apps, then use --free-stop before moving/ejecting the folder; it
stops the service registered in this package's state tree and the router. Do not
reset identity/cooldown files while OpenCode is running.

LOCAL DATA AND PORTABILITY LIMITS
---------------------------------
  data/     sessions, database and logs    (XDG_DATA_HOME)
  config/   configuration/authorization   (XDG_CONFIG_HOME)
  cache/    caches/downloaded tools       (XDG_CACHE_HOME)
  state/    CLI state + router identity/cooldowns
  desktop/  Electron userData/compile-cache
  session/  Electron sessionData
  tmp/      application temporary files
  workspace/ optional place for projects (not forced as working directory)
Back up this folder securely. Never commit runtime data or keys to Git.

This is NOT a sandbox or a guarantee of zero OS traces. HOME/USERPROFILE,
SSH/Git settings, external tools/plugins and project files are not virtualized.
OS keychains/DPAPI encrypt some credentials/cookies: moving to another
computer/account may require signing in again. Use a matching OS/architecture.
Linux needs normal Electron libraries, a graphical session and Chromium sandbox
support. No FUSE required; the launcher never disables the sandbox. Long Linux
paths may need a private short IPC symlink in OS runtime/tmp, pointing to this
folder's tmp/. It is removed on exit (a forced kill may leave it until OS cleanup).
macOS builds are ad-hoc re-signed, not upstream-notarized; use normal OS approval.
Cloud AI needs network access. Git/project tools come from the host, not the bundle.

UPDATES AND VERIFICATION
------------------------
Executable auto-updates and automatic opencode: protocol registration are disabled.
The repository watcher checks stable upstream releases every six hours once enabled
on its default branch; compatible versions are rebuilt with Auto Free, tested on
all three OSes and published to GitHub Release (not Actions artifact storage).
Failed/incompatible builds keep the previous working Release. Check Actions status.
This is NEW RELEASE automation, NOT a self-updater for already extracted folders.
Download: https://github.com/Masortim/opencode/releases/latest
Close the app, back up data, extract a NEW folder, then copy only
 data/config/cache/state/desktop/session into it; never copy an old bin/ over it.

BUILD.json records upstream version/hash, lock hash, helper runtime/hash and patches.
Native CI checks the real CLI/web/auth/Electron, helper failover with MOCKED quota,
errors and responses on all OSes, and one keyless live OpenCode free-cloud/tool/answer
round trip on Linux using only a random synthetic file. OpenRouter authentication,
quota exhaustion and model quality remain untested; no paid generation or user key is
required. A temporary live-provider outage blocks a new release rather than replacing
the previous one.
Upstream binaries/resources are otherwise preserved; full licensing: licenses/.
Internal helper is a standalone Node SEA with its full matching third-party licence.

BROWSER-ONLY PACKAGE
--------------------
If portable.kind is "web", this is the separately named npm/CLI package, NOT
Electron desktop. Default is `opencode serve`. The server prints its loopback URL
and random password (username: opencode). Ctrl+C stops it; OPENCODE_PORT sets a
fixed port, otherwise a random free one. Browser profile stays OUTSIDE the folder.

Upstream: https://github.com/anomalyco/opencode (MIT)
Source/build/security details: repository README.md.
