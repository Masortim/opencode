#!/usr/bin/env bash
# No downloads or GUI: test the real launchers against stub executables.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
TMP="$(cd "$TMP" && pwd -P)"  # macOS /var is a symlink; launchers use canonical paths.
trap 'rm -rf "$TMP"' EXIT
PKG="$TMP/Портативный OpenCode !"
mkdir -p "$PKG/bin/app" "$TMP/caller" "$TMP/runtime"
cp "$ROOT/portable/"{run.sh,run.command,portable.ini} "$PKG/"
chmod +x "$PKG/"{run.sh,run.command}
printf 'desktop\n' > "$PKG/portable.kind"
printf 'bin/app/desktop\n' > "$PKG/desktop.path"
printf 'bin/opencode\n' > "$PKG/cli.path"
cat > "$PKG/bin/opencode" <<'STUB'
#!/usr/bin/env bash
for name in XDG_DATA_HOME XDG_CONFIG_HOME XDG_CACHE_HOME XDG_STATE_HOME OPENCODE_DESKTOP_TEST_ROOT OPENCODE_DISABLE_AUTOUPDATE TMPDIR HOME XDG_RUNTIME_DIR; do
  printf '%s=%s\n' "$name" "${!name:-}"
done
printf 'PWD=%s\n' "$PWD"
printf 'EXECUTABLE=%s\n' "$0"
printf 'TMP_REAL=%s\n' "$(cd "$TMPDIR" && pwd -P)"
printf 'ONBOARDING=%s\n' "${OPENCODE_TEST_ONBOARDING:-}"
i=0
for arg in "$@"; do printf 'ARG[%d]=<%s>\n' "$i" "$arg"; i=$((i + 1)); done
exit "${STUB_EXIT:-0}"
STUB
cp "$PKG/bin/opencode" "$PKG/bin/app/desktop"
chmod +x "$PKG/bin/opencode" "$PKG/bin/app/desktop"
export XDG_RUNTIME_DIR="$TMP/runtime"
export OPENCODE_TEST_ONBOARDING=1
cd "$TMP/caller"

check() { if ! grep -Fqx -- "$1" <<< "$2"; then printf 'FAIL: %s (missing <%s>)\n' "$3" "$1" >&2; exit 1; fi; printf '  ok: %s\n' "$3"; }
expect_status() {
  local expected="$1"; shift
  local status=0
  "$@" >"$TMP/out" 2>&1 || status=$?
  [ "$status" = "$expected" ] || { cat "$TMP/out" >&2; echo "FAIL: wanted status $expected, got $status" >&2; exit 1; }
}

printf '%s\n' '==> launcher: portable environment / exact arguments / caller CWD'
OUT="$("$PKG/run.sh" --cli hello 'two words' '' 'quotes"slash\' 2>&1)"
for pair in XDG_DATA_HOME:data XDG_CONFIG_HOME:config XDG_CACHE_HOME:cache XDG_STATE_HOME:state TMPDIR:tmp; do
  check "${pair%%:*}=$PKG/${pair#*:}" "$OUT" "${pair%%:*} inside package"
done
check "OPENCODE_DESKTOP_TEST_ROOT=$PKG" "$OUT" 'desktop profile root'
check 'OPENCODE_DISABLE_AUTOUPDATE=1' "$OUT" 'actual upstream no-update variable'
check "HOME=$HOME" "$OUT" 'HOME is unchanged'
check "PWD=$TMP/caller" "$OUT" 'caller project working directory retained'
check "XDG_RUNTIME_DIR=$TMP/runtime" "$OUT" 'Wayland/DBus runtime is retained'
check 'ONBOARDING=' "$OUT" 'random onboarding test mode cleared'
check 'ARG[0]=<hello>' "$OUT" '--cli is consumed'
check 'ARG[1]=<two words>' "$OUT" 'spaces in arguments'
check 'ARG[2]=<>' "$OUT" 'empty arguments'
check 'ARG[3]=<quotes"slash\>' "$OUT" 'quotes and backslashes'

printf '%s\n' '==> desktop default, macOS entrypoint, symlink, exit status'
OUT="$("$PKG/run.sh" 'project with spaces')"
check "EXECUTABLE=$PKG/bin/app/desktop" "$OUT" 'real desktop path selected by default'
check 'ARG[0]=<project with spaces>' "$OUT" 'desktop receives project argument'
OUT="$("$PKG/run.command" --cli --version)"
check 'ARG[0]=<--version>' "$OUT" 'macOS entrypoint forwards mode and arguments'
ln -s "$PKG/run.sh" "$TMP/link"
OUT="$("$TMP/link" --cli)"
check "XDG_DATA_HOME=$PKG/data" "$OUT" 'symlink resolves package root'
expect_status 23 env STUB_EXIT=23 "$PKG/run.sh" --desktop
expect_status 17 env STUB_EXIT=17 "$PKG/run.sh" --cli
printf '%s\n' '  ok: desktop and CLI exit codes preserved'

if [ "$(uname -s)" = Linux ]; then
  printf '%s\n' '==> deep Linux paths: short private IPC alias points back to the package'
  DEEP="$TMP/$(printf '%080d' 0)/portable"
  mkdir -p "$(dirname "$DEEP")"
  cp -R "$PKG" "$DEEP"
  OUT="$("$DEEP/run.sh" --desktop)"
  check "TMP_REAL=$DEEP/tmp" "$OUT" 'actual temporary files remain inside the portable folder'
  ALIAS="$(sed -n 's/^TMPDIR=//p' <<< "$OUT")"
  [ "${#ALIAS}" -lt 60 ] && [ ! -e "$ALIAS" ] && [ ! -L "$ALIAS" ]
  printf '%s\n' '  ok: short IPC alias cleaned after application exit'
fi

printf '%s\n' '==> explicit web mode and no silent desktop fallback'
OUT="$("$PKG/run.sh" --serve --log-level debug)"
for pair in '0:serve' '1:--hostname' '2:127.0.0.1' '3:--port' '4:0' '5:--log-level' '6:debug'; do
  check "ARG[${pair%%:*}]=<${pair#*:}>" "$OUT" "serve argument ${pair%%:*}"
done
expect_status 1 env OPENCODE_PORT=oops "$PKG/run.sh" --serve
expect_status 1 env OPENCODE_PORT=65536 "$PKG/run.sh" --serve
mv "$PKG/desktop.path" "$TMP/desktop.path"
expect_status 1 "$PKG/run.sh"
grep -q 'No Electron desktop' "$TMP/out"
printf 'web\n' > "$PKG/portable.kind"
OUT="$("$PKG/run.sh")"
check 'ARG[0]=<serve>' "$OUT" 'only an explicitly built web package defaults to serve'
expect_status 1 "$PKG/run.sh" --desktop
mv "$TMP/desktop.path" "$PKG/desktop.path"
printf 'desktop\n' > "$PKG/portable.kind"

printf '%s\n' '==> config is data, runtime directories, path validation'
printf 'CLI_ONLY=1\r\n' > "$PKG/portable.ini"
OUT="$("$PKG/run.sh" --desktop 'desktop-arg')"
check 'ARG[0]=<desktop-arg>' "$OUT" 'explicit mode overrides CLI_ONLY (CRLF config)'
printf 'CLI_ONLY=$(touch "%s/injected")\n' "$TMP" > "$PKG/portable.ini"
expect_status 1 "$PKG/run.sh"
[ ! -e "$TMP/injected" ]
printf 'CLI_ONLY=0\n' > "$PKG/portable.ini"
for dir in data config cache state desktop session tmp workspace; do [ -d "$PKG/$dir" ] || exit 1; done
printf '%s\n' '==> bundled Auto Free supervisor receives root, mode and unchanged application arguments'
cp "$PKG/bin/opencode" "$PKG/bin/portable-free"
printf 'bin/portable-free\n' > "$PKG/free-router.path"
OUT="$("$PKG/run.sh" --cli 'two words' '')"
check "ARG[0]=<$PKG>" "$OUT" 'supervisor portable root'
check 'ARG[1]=<cli>' "$OUT" 'supervisor consumes CLI mode'
check 'ARG[2]=<two words>' "$OUT" 'supervisor argument spaces'
check 'ARG[3]=<>' "$OUT" 'supervisor empty argument'
OUT="$("$PKG/run.sh" --serve)"
check 'ARG[1]=<web>' "$OUT" 'no duplicated serve arguments before the supervisor'
for pair in '--free-settings:settings' '--free-status:status' '--free-stop:stop'; do
  OUT="$("$PKG/run.sh" "${pair%%:*}")"
  check "ARG[1]=<${pair#*:}>" "$OUT" "supervisor ${pair#*:} mode"
done
expect_status 19 env STUB_EXIT=19 "$PKG/run.sh" --cli
rm "$PKG/free-router.path"
printf 'bin/../../outside\n' > "$PKG/cli.path"
expect_status 1 "$PKG/run.sh" --cli
printf '%s\n' '  ok: no config execution, traversal rejected, all runtime dirs created' '==> PASS'
