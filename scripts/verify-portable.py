#!/usr/bin/env python3
"""Verify the extracted Windows portable ZIP using its real launcher and Electron app."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))


def launcher(pkg):
    return ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(pkg / "run.ps1")]


def stop(process):
    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    # Electron can detach renderer/crashpad children from the PowerShell launcher.
    # On this disposable CI runner, also stop any remaining packaged app processes.
    subprocess.run(["taskkill", "/IM", "OpenCode.exe", "/T", "/F"], capture_output=True)
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def spawn(command, env, cwd, name):
    log = cwd / f"{name}-smoke.log"
    with log.open("wb") as output:
        process = subprocess.Popen(command, env=env, cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    return process, log


def output_of(log):
    return log.read_text(encoding="utf-8", errors="replace")[-20000:]


def smoke_desktop(pkg, env, cwd):
    process, log = spawn(launcher(pkg) + ["--desktop", "--disable-gpu"], env, cwd, "desktop")
    try:
        deadline = time.monotonic() + 45
        ready_since = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ValueError(f"Desktop exited with code {process.returncode}: {output_of(log)[-3000:]}")
            if (pkg / "desktop/compile-cache").is_dir():
                ready_since = ready_since or time.monotonic()
                if time.monotonic() - ready_since >= 10:
                    print("  ok: Electron stayed alive and created its portable profile")
                    return
            time.sleep(0.5)
        raise ValueError(f"Desktop did not create its portable profile: {output_of(log)[-3000:]}")
    finally:
        stop(process)


def verify(pkg):
    if os.name != "nt":
        raise ValueError("The Windows portable package must be verified on Windows")
    pkg = pkg.resolve(strict=True)
    manifest = json.loads((pkg / "BUILD.json").read_text(encoding="utf-8"))
    if manifest.get("target") != "windows-x64" or manifest.get("kind") != "desktop":
        raise ValueError("Expected a Windows x64 Electron desktop package")
    for file in ("run.bat", "run.ps1", "update.bat", "update.ps1", "portable.ini", "cli.path", "desktop.path", "VERSION", "README.txt", "LICENSE", "licenses/opencode-MIT.txt"):
        if not (pkg / file).is_file():
            raise ValueError(f"Missing package file: {file}")
    for directory in ("data", "config", "cache", "state", "desktop", "session", "tmp", "workspace"):
        if not (pkg / directory).is_dir():
            raise ValueError(f"Missing runtime directory: {directory}")
    for key in ("cli", "desktop"):
        if not manifest.get(key) or not (pkg / manifest[key]).is_file():
            raise ValueError(f"Missing {key} executable")
    patches = manifest["patches"]
    if patches.get("environment") != 1 or patches.get("protocol") != 1 or patches.get("consoleMessage") != 1:
        raise ValueError("Required portable environment, protocol, or console-message patches are missing")
    cli_build = manifest.get("cli_build") or {}
    if cli_build.get("source") != "rebuilt-from-pinned-upstream":
        raise ValueError("CLI binary was not rebuilt from pinned upstream source (packaging/build-cli.py); "
                         "refusing to verify an unpatched official binary")
    if cli_build.get("tls_patch") not in ("applied", "upstream-native"):
        raise ValueError("CLI binary lacks TLS-fallback provenance in BUILD.json")
    if not re.fullmatch(r"[0-9a-f]{40}", cli_build.get("commit") or "") \
            or not re.fullmatch(r"[0-9a-f]{64}", cli_build.get("tarball_sha256") or "") \
            or not re.fullmatch(r"[0-9a-f]{64}", cli_build.get("sha256") or ""):
        raise ValueError("CLI build provenance in BUILD.json is incomplete")
    autoupdate = manifest.get("autoupdate") or {}
    if autoupdate.get("enabled") is not True or not autoupdate.get("repository") or autoupdate.get("updater") != "update.ps1":
        raise ValueError("Portable self-updater is not declared in BUILD.json")
    ini = (pkg / "portable.ini").read_text(encoding="utf-8", errors="replace")
    if not re.search(r"(?m)^AUTOUPDATE=1\s*$", ini):
        raise ValueError("portable.ini must default to AUTOUPDATE=1 so released copies self-update")
    if not re.search(r"(?m)^PROXY=", ini):
        raise ValueError("portable.ini must ship a PROXY= setting so users can prescribe a proxy for provider connections")
    resources = (pkg / manifest["cli"]).parent
    if (resources / "app-update.yml").exists():
        raise ValueError("Desktop updater feed must not be present in a portable build")
    from asar import Asar
    import hashlib
    archive = Asar(resources / "app.asar")
    if hashlib.sha256(archive.header_string).hexdigest() != patches["asar_header_sha256"]:
        raise ValueError("Patched ASAR header does not match BUILD.json")
    cli_exe = pkg / manifest["cli"]
    if hashlib.sha256(cli_exe.read_bytes()).hexdigest() != cli_build.get("sha256"):
        raise ValueError("Packaged CLI binary does not match BUILD.json sha256")
    cli_version_file = cli_exe.parent / "opencode-cli.version"
    if not cli_version_file.is_file() \
            or cli_version_file.read_text(encoding="utf-8").strip() != manifest["version"].removeprefix("v"):
        raise ValueError("Packaged opencode-cli.version does not match BUILD.json version")
    print("  ok: Electron payload, portable patches, rebuilt CLI provenance and updater removal")

    # Electron descendants may briefly retain the inherited smoke-log handle after
    # taskkill returns. Best-effort cleanup prevents that transient Windows lock
    # from invalidating an otherwise successful app smoke-test.
    with tempfile.TemporaryDirectory(prefix="opencode-verify-", ignore_cleanup_errors=True) as temp:
        home = Path(temp)
        env = os.environ.copy()
        # The smoke-tested copy must never phone home or replace itself mid-test.
        env.update(HOME=str(home), USERPROFILE=str(home), OPENCODE_PORT="0", OPENCODE_PORTABLE_NO_AUTOUPDATE="1")
        env.pop("OPENCODE_PASSWORD", None)
        env.pop("OPENCODE_SERVER_PASSWORD", None)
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
        print("  ok: CLI data/config/cache/state/tmp remain inside the package")
        config_file = pkg / "config" / "opencode" / "opencode.json"
        if not config_file.is_file():
            raise ValueError("Launcher did not create the default config/opencode/opencode.json on launch")
        parsed_config = json.loads(config_file.read_text(encoding="utf-8"))
        if not isinstance(parsed_config, dict):
            raise ValueError("Default config/opencode/opencode.json must be a JSON object")
        print("  ok: launcher created the default config/opencode/opencode.json (portable ~/.config/opencode/opencode.json)")
        smoke_desktop(pkg, env, home)
        if list(home.glob("AppData/**/opencode*")):
            raise ValueError("OpenCode data leaked into the temporary test profile")
    print("==> PASS (Windows x64 desktop)")


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    args = parser.parse_args()
    try:
        verify(args.package)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
