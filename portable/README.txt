OpenCode Portable (Electron desktop)
====================================

Extract the WHOLE archive into a writable folder before running it.
Windows: run.bat
Linux:   ./run.sh
macOS:   ./run.command (or run it from Terminal)
Do not start bin/app/OpenCode.exe or the .app directly: portable paths
are supplied by the launcher. Node, Python and 7-Zip are not needed to run.

Modes (run.bat / run.command accept the same switches):
  ./run.sh             Electron desktop (default native package)
  ./run.sh --desktop   Require Electron, never silently use a browser
  ./run.sh --cli       CLI/TUI, in the caller's working directory
  ./run.sh --cli debug paths
  ./run.sh --serve     Explicit local web-server mode

portable.ini: CLI_ONLY=1 changes the default to CLI; explicit switches win.

Local application data:
  data/     sessions, database and logs    (XDG_DATA_HOME)
  config/   configuration/authorization   (XDG_CONFIG_HOME)
  cache/    caches/downloaded tools       (XDG_CACHE_HOME)
  state/    CLI state                     (XDG_STATE_HOME)
  desktop/  Electron userData/compile-cache
  session/  Electron sessionData
  tmp/      application temporary files
  workspace/ optional place for your projects (not forced as working directory)

Credentials, prompts and session history may be sensitive. Back up the folder
securely; do not commit runtime data to Git or share it with other people.

PORTABILITY LIMITS
------------------
This is NOT a sandbox or a guarantee of zero OS traces. HOME/USERPROFILE,
SSH/Git settings, external tools/plugins and project files are not virtualized.
OS keychains/DPAPI encrypt some credentials/cookies: moving to another
computer/account may require signing in again. Use a matching OS/architecture
build; a Windows package does not run on Linux or macOS.
Linux needs normal Electron system libraries, a graphical session and support
for Chromium's sandbox. No FUSE required. The launcher never disables sandbox.
For long Linux folder names, a short private IPC symlink is temporarily created
in the OS runtime directory and removed on exit; socket/temp files still live
inside this folder's tmp/. A forced kill may leave the alias until OS cleanup.
On macOS the portable patch is ad-hoc re-signed, not upstream-notarized; approve
a trusted build using the normal macOS security UI if required.
AI features require provider configuration/login and network access. Git and
project tools are taken from the host; they are not bundled by this wrapper.

UPDATES
-------
Executable auto-updates and automatic opencode: protocol registration are
intentionally disabled. To update, close the app, back up your data, build a
NEW portable folder, then copy data/config/cache/state/desktop/session into it.
Never replace a live folder or copy an old bin/ over the new one.
BUILD.json records upstream version, verified download hash and portable patches.
Upstream binaries/resources are otherwise preserved; licensing: licenses/.

BROWSER-ONLY PACKAGE
--------------------
If portable.kind contains "web", this is the separately named npm/CLI build,
NOT an Electron desktop build. The default starts `opencode serve`.
The server prints its localhost URL and random password (username: opencode).
Open the URL in your browser. Ctrl+C stops the server. OPENCODE_PORT can set a
fixed port; default is a random free loopback port. The browser stores its own
profile OUTSIDE this portable folder. Passwords are not put into launch URLs.

Upstream: https://github.com/anomalyco/opencode (MIT)
Build instructions and platform requirements: repository README.md.
