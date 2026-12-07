#!/usr/bin/env python3
"""Verify a packaged folder through its REAL launcher, optionally smoke-test web/GUI.

No provider credentials or model calls required. Runtime data stays in the tested
package; run against a disposable extracted archive, not a user's live profile.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))
from asar import Asar


def launcher(pkg):
    if os.name == "nt":
        return ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(pkg / "run.ps1")]
    return [str(pkg / ("run.command" if sys.platform == "darwin" else "run.sh"))]


def stop(process):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait(timeout=5)


def spawn(command, env, cwd):
    return subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt",
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)


def smoke_web(pkg, env, cwd):
    process = spawn(launcher(pkg) + ["--serve"], env, cwd)
    lines = queue.Queue()
    def read_lines():
        for line in process.stdout:
            lines.put(line)
    reader = threading.Thread(target=read_lines, daemon=True)
    reader.start()
    url = password = None
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and not (url and password):
            if process.poll() is not None and lines.empty():
                raise ValueError(f"Web server exited before readiness (code {process.returncode})")
            try:
                line = lines.get(timeout=0.25)
            except queue.Empty:
                continue
            match = re.search(r"server listening on (http://127\.0\.0\.1:\d+)", line)
            if match:
                url = match.group(1)
            match = re.search(r"server password (\S+)", line)
            if match:
                password = match.group(1)
        if not url or not password:
            raise ValueError("Timed out waiting for loopback server URL/password")
        with urlopen(url + "/", timeout=10) as response:
            html = response.read().decode()
            if response.status != 200 or "OpenCode" not in html:
                raise ValueError("Web UI HTML was not served")
        script = re.search(r'<script[^>]+src="([^"]+\.js)"', html)
        if not script or not script.group(1).startswith("/"):
            raise ValueError("Missing bundled web UI script")
        with urlopen(url + script.group(1), timeout=10) as response:
            if response.status != 200 or len(response.read()) < 100:
                raise ValueError("Web UI bundle could not be loaded")
        try:
            urlopen(url + "/api/session", timeout=10)
            raise ValueError("API did not require authentication")
        except HTTPError as error:
            if error.code != 401:
                raise
        token = base64.b64encode(("opencode:" + password).encode()).decode()
        request = Request(url + "/api/session", headers={"Authorization": "Basic " + token})
        with urlopen(request, timeout=10) as response:
            data = json.load(response)
            if not isinstance(data.get("data"), list):
                raise ValueError("Authenticated sessions API returned an unexpected response")
        print("  ok: real web UI + JS bundle, unauthorized API rejected, authenticated API responds")
    finally:
        stop(process)
        reader.join(timeout=3)
        process.stdout.close()


def smoke_desktop(pkg, env, cwd):
    if sys.platform.startswith("linux") and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        raise ValueError("GUI smoke-test needs a display, e.g. xvfb-run -a python3 scripts/verify-portable.py ... --desktop")
    process = spawn(launcher(pkg) + ["--desktop", "--disable-gpu"], env, cwd)
    output = []
    def drain():
        for line in process.stdout:
            output.append(line)
            if len(output) > 200:
                del output[:100]
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 45
        ready_since = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ValueError(f"Desktop exited with code {process.returncode}: {''.join(output)[-3000:]}")
            # compile-cache is created by the main process, not by the wrapper's mkdir.
            if (pkg / "desktop/compile-cache").is_dir():
                ready_since = ready_since or time.monotonic()
                if time.monotonic() - ready_since >= 10:
                    print("  ok: Electron main process stayed alive and created the local desktop profile")
                    return
            time.sleep(0.5)
        raise ValueError(f"Desktop did not create its portable profile: {''.join(output)[-3000:]}")
    finally:
        stop(process)
        reader.join(timeout=3)
        process.stdout.close()


def verify(pkg, web=False, desktop=False):
    pkg = pkg.resolve(strict=True)
    manifest = json.loads((pkg / "BUILD.json").read_text(encoding="utf-8"))
    for file in ("run.sh", "run.command", "run.bat", "run.ps1", "portable.ini", "portable.kind", "cli.path", "VERSION", "README.txt", "LICENSE", "licenses/opencode-MIT.txt"):
        if not (pkg / file).is_file():
            raise ValueError(f"Missing package file: {file}")
    for directory in ("data", "config", "cache", "state", "desktop", "session", "tmp", "workspace"):
        if not (pkg / directory).is_dir():
            raise ValueError(f"Missing runtime directory: {directory}")
    for key in ("cli", "desktop"):
        if manifest.get(key) and not (pkg / manifest[key]).is_file():
            raise ValueError(f"Missing {key} executable")
    if manifest["kind"] == "desktop":
        if not manifest.get("desktop"):
            raise ValueError("A desktop package must include a real Electron executable")
        patches = manifest["patches"]
        if patches.get("environment") != 1 or patches.get("protocol") != 1:
            raise ValueError("Required portable desktop patches are missing")
        resources = (pkg / manifest["cli"]).parent
        if (resources / "app-update.yml").exists():
            raise ValueError("Desktop updater feed must not be present in a portable build")
        archive = Asar(resources / "app.asar")
        import hashlib
        if hashlib.sha256(archive.header_string).hexdigest() != patches["asar_header_sha256"]:
            raise ValueError("Patched ASAR header does not match BUILD.json")
        print("  ok: real Electron desktop payload, environment/protocol patches, updater disabled")
    else:
        if desktop:
            raise ValueError("This is a browser-only package; cannot pass a desktop smoke-test")
        print("  note: browser-only package; this does NOT verify Electron desktop")
    with tempfile.TemporaryDirectory(prefix="opencode-verify-") as temp:
        home = Path(temp)
        env = os.environ.copy()
        env.update(HOME=str(home), USERPROFILE=str(home), OPENCODE_PORT="0")
        for key in ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD"):
            env.pop(key, None)
        command = launcher(pkg) + ["--cli"]
        version = subprocess.check_output(command + ["--version"], env=env, cwd=home, text=True, timeout=30).strip()
        if manifest["version"].removeprefix("v") not in version:
            raise ValueError(f"Unexpected CLI version: {version}")
        print(f"  ok: launcher --cli --version: {version}")
        paths = subprocess.check_output(command + ["debug", "paths"], env=env, cwd=home, text=True, timeout=30)
        parsed = dict(re.findall(r"^(data|config|cache|state|tmp)\s+(.+)$", paths, re.MULTILINE))
        if len(parsed) != 5:
            raise ValueError(f"Could not read CLI paths: {paths}")
        for key, value in parsed.items():
            if not Path(value.strip()).resolve().is_relative_to(pkg):
                raise ValueError(f"{key} leaked outside the portable folder: {value}")
        print("  ok: real launcher keeps data/config/cache/state/tmp inside package")
        if web:
            smoke_web(pkg, env, home)
        if desktop:
            smoke_desktop(pkg, env, home)
        for pattern in (".local/**/opencode", ".config/**/opencode*", ".cache/**/opencode*", "AppData/**/opencode*"):
            if list(home.glob(pattern)):
                raise ValueError(f"OpenCode data leaked into the test HOME: {pattern}")
        print("  ok: no OpenCode directories leaked into test HOME")
    print(f"==> PASS ({manifest['kind']}, {manifest['target']})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--web", action="store_true", help="Start real server and verify HTML/JS/authenticated API")
    parser.add_argument("--desktop", action="store_true", help="Start real Electron app (requires GUI/Xvfb)")
    args = parser.parse_args()
    try:
        verify(args.package, args.web, args.desktop)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
