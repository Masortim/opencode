#!/usr/bin/env bash
# Native desktop assembly; see build-portable.py --help. Python and Node are build-time only.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT/packaging/build-portable.py" "$@"
