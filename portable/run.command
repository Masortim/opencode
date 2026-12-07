#!/usr/bin/env bash
# Finder/Terminal entrypoint; the shared launcher passes the environment to the .app executable directly.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$ROOT/run.sh" "$@"
