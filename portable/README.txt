OpenCode Portable for Windows x64 (Electron desktop)
====================================================

Extract the WHOLE ZIP into a writable folder, then run run.bat.
Do not start bin/app/OpenCode.exe directly: the launcher configures portable
paths. Node, Python and 7-Zip are not needed to run the finished package.

Modes (run.bat / run.ps1):
  run.bat             Electron desktop (default)
  run.bat --desktop   Require Electron desktop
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

Network failures (ECONNRESET: socket connection closed unexpectedly):
  the launcher deliberately does not inject NODE_OPTIONS - packaged
  Electron ignores most Node options and logs "Most NODE_OPTIONs are not
  supported in packaged apps" on every start, and the bundled CLI does
  not honour them either. The updater retries its release check and downloads up to
  4 times with 2/5/10s backoff (a download lands only from a complete
  .part file, checksum verification stays fail-closed). A reset in the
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
  desktop/  Electron userData/compile-cache
  session/  Electron sessionData
  tmp/      application temporary files
  workspace/ optional place for projects (not forced as working directory)

This is not a sandbox. HOME/USERPROFILE, SSH/Git settings, external tools,
plugins and project files remain on the host. Windows DPAPI may bind credentials
or cookies to the current account/computer; moving the folder may require
signing in again. AI features require provider configuration and network access.

The upstream Electron auto-update and automatic opencode: protocol
registration stay disabled; the portable launcher's own updater (above) is
the only update path and it only replaces program files. Manual update is
still possible: close the app, back up your data, obtain a NEW portable
folder, then copy data/config/cache/state/desktop/session into it. Never
replace a live folder or copy an old bin/ over the new one by hand.
BUILD.json records upstream version, verified download hash and portable patches.
Upstream binaries/resources are otherwise preserved; licensing: licenses/.

Upstream: https://github.com/anomalyco/opencode (MIT; see LICENSE).
