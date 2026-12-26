#!/usr/bin/env python3
"""Stream a CI command and attach failure details to its GitHub check annotation.

The annotation is readable via the checks API even when Actions log storage is
not reachable. Preserve the actual exit status, without shell interpolation.
"""
import collections
import os
import subprocess
import sys


def main():
    if len(sys.argv) < 2:
        print("Usage: python scripts/ci-run.py COMMAND [ARGUMENTS...]", file=sys.stderr)
        return 2
    tail = collections.deque(maxlen=250)
    try:
        process = subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace")
        for line in process.stdout:
            print(line, end="", flush=True)
            tail.append(line)
        process.stdout.close()
        code = process.wait()
    except OSError as error:
        tail.append(str(error))
        code = 1
    if code and os.environ.get("GITHUB_ACTIONS") == "true":
        # Emit the tail as one annotation per line (capped): a single huge
        # ::error line was silently dropped by GitHub when a Windows build
        # failed, leaving only "Process completed with exit code 1".
        def esc(text: str) -> str:
            return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")[:900]

        lines = [line.rstrip("\n") for line in tail]
        flagged = [line for line in lines if "ERROR" in line or "error:" in line.lower()]
        print(f"::error title=Command failed (exit {code})::{esc(flagged[-1] if flagged else 'see following annotations')}", flush=True)
        for line in lines[-24:]:
            print(f"::error::{esc(line)}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
