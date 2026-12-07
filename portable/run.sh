#!/usr/bin/env bash
# OpenCode Portable: one shared launcher for Linux and macOS. No Node/Python required.
set -euo pipefail
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in /*) ;; *) SOURCE="$DIR/$SOURCE" ;; esac
done
ROOT="$(cd -P "$(dirname "$SOURCE")" && pwd)"
fail() { printf 'OpenCode Portable: %s\n' "$*" >&2; exit 1; }

MODE="$(cat "$ROOT/portable.kind" 2>/dev/null || printf desktop)"
CLI_ONLY=0
if [ -f "$ROOT/portable.ini" ]; then
  while IFS='=' read -r key value || [ -n "$key" ]; do
    key="$(printf '%s' "$key" | tr -d '[:space:]')"
    value="$(printf '%s' "$value" | tr -d '[:space:]')"
    case "$key" in CLI_ONLY) case "$value" in 0|1) CLI_ONLY="$value" ;; *) fail 'CLI_ONLY must be 0 or 1' ;; esac ;; esac
  done < "$ROOT/portable.ini"
fi
[ "$CLI_ONLY" = 0 ] || MODE=cli
case "${1:-}" in
  --cli) MODE=cli; shift ;;
  --serve) MODE=web; shift ;;
  --desktop) MODE=desktop; shift ;;
  --free-settings) MODE=settings; shift ;;
  --free-status) MODE=status; shift ;;
  --free-stop) MODE=stop; shift ;;
  --help-portable)
    printf '%s\n' 'Usage: run.sh [--desktop | --cli | --serve] [application arguments...]' \
      'Desktop is the default; --serve is an explicit browser-only mode.' \
      '--free-settings: configure free routing; --free-status: inspect the pool; --free-stop: stop its helper.'
    exit 0 ;;
esac
case "$MODE" in desktop|cli|web|settings|status|stop) ;; *) fail 'Invalid portable.kind (expected desktop or web)' ;; esac

# Retain the caller working directory, HOME, SSH keys, DISPLAY and system XDG_RUNTIME_DIR.
# In particular, do not give Wayland/DBus a fake runtime directory.
umask 077
for dir in data config cache state desktop session tmp workspace; do
  mkdir -p "$ROOT/$dir" || fail "Cannot write $ROOT (extract to a writable folder)"
done
export XDG_DATA_HOME="$ROOT/data" XDG_CONFIG_HOME="$ROOT/config"
export XDG_CACHE_HOME="$ROOT/cache" XDG_STATE_HOME="$ROOT/state"
export OPENCODE_DESKTOP_TEST_ROOT="$ROOT"
export TMPDIR="$ROOT/tmp" TMP="$ROOT/tmp" TEMP="$ROOT/tmp"
# This is the actual v2.4.5 CLI variable (AUTOUPDATE, not AUTO_UPDATE).
export OPENCODE_DISABLE_AUTOUPDATE=1
export OPENCODE_PORTABLE_TMP="$ROOT/tmp"
# Test-onboarding intentionally uses a random profile; it is incompatible with portable mode.
unset OPENCODE_TEST_ONBOARDING OPENCODE_DESKTOP_USER_DATA

read_app_path() {
  local file="$1" relative
  [ -f "$ROOT/$file" ] || fail "Missing $file; build the portable package first"
  relative="$(tr -d '\r\n' < "$ROOT/$file")"
  case "$relative" in bin/*) ;; *) fail "Invalid path in $file" ;; esac
  case "/$relative/" in */../*|*/./*) fail "Invalid path in $file" ;; esac
  [ -x "$ROOT/$relative" ] || fail "Executable missing: $relative"
  printf '%s' "$ROOT/$relative"
}

HELPER=""
if [ -f "$ROOT/free-router.path" ]; then HELPER="$(read_app_path free-router.path)"; fi
case "$MODE" in
  settings|status|stop)
    [ -n "$HELPER" ] || fail 'This legacy package has no Auto Free helper; download a current release'
    exec "$HELPER" "$ROOT" "$MODE" "$@" ;;
esac

if [ "$MODE" = desktop ]; then
  [ -f "$ROOT/desktop.path" ] || fail 'No Electron desktop bundled. Use --serve explicitly, or build --source github.'
  DESKTOP="$(read_app_path desktop.path)"
  if [ -n "$HELPER" ]; then DESKTOP="$HELPER"; set -- "$ROOT" desktop "$@"; fi
  # Linux AF_UNIX addresses are limited to 108 bytes. Chromium adds scoped_dir.../SingletonSocket
  # under TMPDIR, so deeply nested portable folders need a short pathname to the SAME local tmp.
  # Only a private directory + symlink lives in the OS runtime area; all actual files stay in ROOT/tmp.
  if [ "$(uname -s)" = Linux ] && [ "$(printf '%s' "$TMPDIR" | wc -c)" -gt 60 ]; then
    SHORT_PARENT="${XDG_RUNTIME_DIR:-/tmp}"
    if [ ! -w "$SHORT_PARENT" ] || [ "$(printf '%s' "$SHORT_PARENT" | wc -c)" -gt 35 ]; then SHORT_PARENT=/tmp; fi
    SHORT_DIR="$(mktemp -d "$SHORT_PARENT/ocp.XXXXXXXX")" || fail 'Cannot create a short IPC path'
    cleanup_ipc() { rm -f "$SHORT_DIR/t"; rmdir "$SHORT_DIR" 2>/dev/null || true; }
    trap cleanup_ipc EXIT
    ln -s "$ROOT/tmp" "$SHORT_DIR/t"
    export TMPDIR="$SHORT_DIR/t" TMP="$SHORT_DIR/t" TEMP="$SHORT_DIR/t" OPENCODE_PORTABLE_TMP="$SHORT_DIR/t"
    "$DESKTOP" "$@" &
    APP_PID=$!
    trap 'kill -TERM "$APP_PID" 2>/dev/null || true' INT TERM HUP
    STATUS=0
    wait "$APP_PID" || STATUS=$?
    # A signal can interrupt wait before the child exits. Reap it before removing the IPC alias.
    if kill -0 "$APP_PID" 2>/dev/null; then wait "$APP_PID" || STATUS=$?; fi
    exit "$STATUS"
  fi
  # Do not silently retry with --no-sandbox or hide Electron's diagnostics.
  exec "$DESKTOP" "$@"
fi
CLI="$(read_app_path cli.path)"
if [ -n "$HELPER" ]; then exec "$HELPER" "$ROOT" "$MODE" "$@"; fi
if [ "$MODE" = cli ]; then exec "$CLI" "$@"; fi

PORT="${OPENCODE_PORT:-0}"
case "$PORT" in ''|*[!0-9]*) fail 'OPENCODE_PORT must be 0..65535' ;; esac
[ "${#PORT}" -le 5 ] && [ "$PORT" -le 65535 ] || fail 'OPENCODE_PORT must be 0..65535'
printf '%s\n' 'OpenCode browser mode (not Electron desktop).' \
  'Open the printed local URL in your browser; username: opencode, password: printed by the server.' \
  'The browser keeps its own profile outside this folder. Ctrl+C stops the server.'
# Foreground exec: normal signal handling, real exit status, no orphan server or plaintext-password logfile.
# Local only unless the user explicitly overrides the server arguments.
exec "$CLI" serve --hostname 127.0.0.1 --port "$PORT" "$@"
