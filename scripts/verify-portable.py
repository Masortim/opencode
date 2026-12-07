#!/usr/bin/env python3
"""Verify a packaged folder through its REAL launcher, optionally smoke-test web/GUI/cloud.

Default checks need no provider credentials or model calls. --cloud deliberately makes
one bounded, keyless public-free-model generation/tool round trip. Runtime data stays
in isolated temporary folders; run against a disposable extracted archive.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import ipaddress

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


def spawn(command, env, cwd, name):
    # Electron/CLI may detach a service that inherits stdout. A PIPE + reader thread
    # would hang forever on close even after the launcher exits. Use a bounded log.
    log = cwd / f"{name}-smoke.log"
    with log.open("wb") as output:
        process = subprocess.Popen(command, env=env, cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=os.name != "nt",
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
    return process, log


def output_of(log):
    return log.read_text(encoding="utf-8", errors="replace")[-20000:]


def smoke_web(pkg, env, cwd):
    process, log = spawn(launcher(pkg) + ["--serve"], env, cwd, "web")
    url = password = None
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and not (url and password):
            output = output_of(log)
            if process.poll() is not None:
                raise ValueError(f"Web server exited before readiness (code {process.returncode}): {output}")
            match = re.search(r"server listening on (http://127\.0\.0\.1:\d+)", output)
            if match:
                url = match.group(1)
            match = re.search(r"server password (\S+)", output)
            if match:
                password = match.group(1)
            if not (url and password):
                time.sleep(0.25)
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


def parse_cloud_report(output):
    for line in reversed(output.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("test") == "real-cli-live-free-cloud":
            return value
    return None


def valid_cloud_report(proof):
    return (isinstance(proof, dict) and proof.get("passed") is True and proof.get("live") is True
            and proof.get("toolRoundTrip") is True and proof.get("finalAnswerReturnedProof") is True
            and proof.get("noAccountKey") is True and proof.get("paidFallback") is False)


def cloud_failure_details(proof, exit_code):
    proof = proof if isinstance(proof, dict) else {}
    catalogue = proof.get("catalogue") if isinstance(proof.get("catalogue"), dict) else {}
    attempts = proof.get("attempts") if isinstance(proof.get("attempts"), list) else []
    safe_attempts = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        item = {key: attempt.get(key) for key in ("model", "status", "error") if key in attempt}
        error = attempt.get("synthetic_error")
        if isinstance(error, str):
            item["synthetic_error"] = re.sub(r"[\x00-\x1f\x7f]", " ", error)[:500]
        safe_attempts.append(item)
    return {
        "exitCode": exit_code,
        "catalogue": {key: catalogue.get(key) for key in ("status", "eligible", "error") if key in catalogue},
        "attempts": safe_attempts,
        "toolRoundTrip": proof.get("toolRoundTrip") is True,
        "finalAnswerReturnedProof": proof.get("finalAnswerReturnedProof") is True,
    }


def desktop_service_has_free_model(pkg, cwd):
    registration = pkg / "state/opencode/service.json"
    try:
        service = json.loads(registration.read_text(encoding="utf-8"))
        parsed = urlsplit(service.get("url", ""))
        host = parsed.hostname or ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if parsed.scheme != "http" or not loopback or not parsed.port or not isinstance(service.get("password"), str):
            return False
        token = base64.b64encode(("opencode:" + service["password"]).encode()).decode()
        query = urlencode({"location[directory]": str(cwd)})
        request = Request(service["url"].rstrip("/") + "/api/config?" + query,
                          headers={"Authorization": "Basic " + token})
        with urlopen(request, timeout=4) as response:
            entries = json.load(response)
        return isinstance(entries, list) and any(
            isinstance(entry, dict) and isinstance(entry.get("info"), dict)
            and entry["info"].get("model") == {"providerID": "portable-free", "model": "auto"}
            and "portable-free" in entry["info"].get("providers", {})
            for entry in entries)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        # Only a boolean reaches CI logs; never include the local service password/config.
        return False


def smoke_desktop(pkg, env, cwd):
    if sys.platform.startswith("linux") and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        raise ValueError("GUI smoke-test needs a display, e.g. xvfb-run -a python3 scripts/verify-portable.py ... --desktop")
    process, log = spawn(launcher(pkg) + ["--desktop", "--disable-gpu"], env, cwd, "desktop")
    try:
        deadline = time.monotonic() + 45
        ready_since = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ValueError(f"Desktop exited with code {process.returncode}: {output_of(log)[-3000:]}")
            # compile-cache is created by the main process, not by the wrapper's mkdir.
            if (pkg / "desktop/compile-cache").is_dir():
                ready_since = ready_since or time.monotonic()
                if time.monotonic() - ready_since >= 10 and desktop_service_has_free_model(pkg, cwd):
                    print("  ok: Electron stayed alive; its real package-local CLI background service loaded portable-free/auto")
                    return
            time.sleep(0.5)
        raise ValueError(f"Desktop did not create a live package-local service with the current Auto Free config: {output_of(log)[-3000:]}")
    finally:
        stop(process)


def verify(pkg, web=False, desktop=False, cloud=False):
    pkg = pkg.resolve(strict=True)
    manifest = json.loads((pkg / "BUILD.json").read_text(encoding="utf-8"))
    for file in ("run.sh", "run.command", "run.bat", "run.ps1", "portable.ini", "portable.kind", "cli.path", "VERSION", "README.txt", "LICENSE", "licenses/opencode-MIT.txt", "free-router.path", "licenses/node-v22.22.3-LICENSE.txt"):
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
        if (patches.get("environment") != 1 or patches.get("protocol") != 1
                or patches.get("service_probe") != 1 or patches.get("service_ensure") != 1):
            raise ValueError("Required portable desktop/environment/config-refresh patches are missing")
        resources = (pkg / manifest["cli"]).parent
        if (resources / "app-update.yml").exists():
            raise ValueError("Desktop updater feed must not be present in a portable build")
        archive = Asar(resources / "app.asar")
        if hashlib.sha256(archive.header_string).hexdigest() != patches["asar_header_sha256"]:
            raise ValueError("Patched ASAR header does not match BUILD.json")
        print("  ok: real Electron desktop payload, environment/protocol patches, updater disabled")
    else:
        if desktop:
            raise ValueError("This is a browser-only package; cannot pass a desktop smoke-test")
        print("  note: browser-only package; this does NOT verify Electron desktop")
    free = manifest.get("free_router", {})
    helper = pkg / (pkg / "free-router.path").read_text(encoding="ascii").strip()
    if (not helper.is_file() or free.get("executable") != helper.relative_to(pkg).as_posix()
            or free.get("sha256") != hashlib.sha256(helper.read_bytes()).hexdigest()
            or free.get("target") != manifest["target"] or free.get("node") != "22.22.3"):
        raise ValueError("Bundled native free router provenance/hash/target mismatch")
    print("  ok: bundled native Auto Free helper, target/hash and full Node licence")
    with tempfile.TemporaryDirectory(prefix="opencode-verify-", ignore_cleanup_errors=True) as temp:
        home = Path(temp)
        env = os.environ.copy()
        env.update(HOME=str(home), USERPROFILE=str(home), OPENCODE_PORT="0", OPENCODE_PORTABLE_NONINTERACTIVE="1",
                   TMPDIR=str(pkg / "tmp"), TMP=str(pkg / "tmp"), TEMP=str(pkg / "tmp"))
        for key in list(env):
            if re.search(r"(?:API_KEY|TOKEN|PASSWORD|SECRET)", key, re.IGNORECASE):
                env.pop(key, None)
        for key in ("OPENCODE_CONFIG_CONTENT", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"):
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
        for switch in ("--self-test", "--integration-test"):
            argv = [str(helper), switch] + ([str(pkg / manifest["cli"])] if switch == "--integration-test" else [])
            tested = subprocess.check_output(argv, env=env, cwd=home, text=True, timeout=100)
            if not json.loads(tested).get("passed"):
                raise ValueError("Native free router diagnostic failed")
        print("  ok: shipped helper + real OpenCode CLI -> mocked provider quota 429 -> free-provider SSE response")
        if cloud:
            result = subprocess.run([str(helper), "--cloud-test", str(pkg / manifest["cli"])], env=env, cwd=home,
                                    text=True, capture_output=True, timeout=210)
            proof = parse_cloud_report(result.stdout)
            if result.returncode != 0 or not valid_cloud_report(proof):
                details = cloud_failure_details(proof, result.returncode)
                raise ValueError("Actual public free-cloud/tool/answer generation was not verified; keep the previous release; diagnostic="
                                 + json.dumps(details, sort_keys=True))
            print("  ok: REAL public free cloud + actual CLI read-tool-and-answer round trip: " + json.dumps(proof))
        # Enable the default overlay for the ordinary launcher/web/desktop smokes too.
        (pkg / "config/portable-free.json").write_text(json.dumps({"version": 1, "enabled": True,
            "providers": {"opencode": True, "openrouter": False}, "preferred": [], "openrouterKey": ""}), encoding="utf-8")
        try:
            settings = subprocess.check_output(command + ["debug", "config"], env=env, cwd=home, text=True, timeout=45)
            entries = json.loads(settings)
            if not isinstance(entries, list) or not any(entry.get("info", {}).get("model") == {"providerID": "portable-free", "model": "auto"}
                    and "portable-free" in entry.get("info", {}).get("providers", {}) for entry in entries):
                raise ValueError("Real OpenCode launcher did not receive the Auto Free provider/default config")
            print("  ok: real launcher injects the built-in OpenCode v2 virtual provider/default model")
            if web:
                smoke_web(pkg, env, home)
            if desktop:
                smoke_desktop(pkg, env, home)
        finally:
            subprocess.run(launcher(pkg) + ["--free-stop"], env=env, cwd=home, check=True, timeout=15)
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
    parser.add_argument("--cloud", action="store_true", help="Require actual keyless cloud generation + a safe real-CLI read-tool round trip")
    args = parser.parse_args()
    try:
        verify(args.package, args.web, args.desktop, args.cloud)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
