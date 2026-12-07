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

portable.ini: CLI_ONLY=1 changes the default to CLI; explicit switches win.

Local application data:
  data/     sessions, database and logs
  config/   configuration and authorization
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

Executable auto-updates and automatic opencode: protocol registration are
disabled. To update, close the app, back up your data, build or obtain a NEW
portable folder, then copy data/config/cache/state/desktop/session into it.
Never replace a live folder or copy an old bin/ over the new one.
BUILD.json records upstream version, verified download hash and portable patches.
Upstream binaries/resources are otherwise preserved; licensing: licenses/.

Upstream: https://github.com/anomalyco/opencode (MIT; see LICENSE).
