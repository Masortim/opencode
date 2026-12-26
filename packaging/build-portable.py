#!/usr/bin/env python3
"""Assemble the Windows x64 OpenCode desktop portable package without installing it.

Build dependencies: Python 3.10+, Node 22.12+ with `npm ci`, and 7-Zip.
The installer is only opened as an archive; its setup program is never run.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.error import URLError
from urllib.request import Request, urlopen
import zipfile

from asar import Asar

ROOT = Path(__file__).resolve().parent.parent
TARGET = "windows-x64"
ASSET = "opencode-desktop-win-x64.exe"
# Repository whose GitHub Releases ship the portable builds. The launcher's
# self-updater (portable/update.ps1) follows its latest release; those releases
# are themselves built automatically from official anomalyco/opencode releases
# (see .github/workflows/auto-update.yml and scripts/check-upstream.py).
PORTABLE_RELEASE_REPOSITORY = "Masortim/opencode"
RUNTIME_DIRS = ("data", "config", "cache", "state", "desktop", "session", "tmp", "workspace")


def digest(file: Path, algorithm="sha256") -> str:
    value = hashlib.new(algorithm)
    with file.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verify(file: Path, expected: str):
    if expected.startswith("sha512-"):
        actual = base64.b64encode(bytes.fromhex(digest(file, "sha512"))).decode("ascii")
        valid = actual == expected[7:]
    else:
        valid = bool(re.fullmatch(r"[0-9a-f]{64}", expected)) and digest(file) == expected
    if not valid:
        raise ValueError(f"Checksum mismatch: {file.name}. Remove the bad cached file and retry.")


def download(url: str, dest: Path, expected: str, offline=False) -> Path:
    if dest.is_file():
        verify(dest, expected)
        print(f"    verified cache: {dest.name}", flush=True)
        return dest
    if offline:
        raise ValueError(f"Offline asset missing: {dest}")
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        print(f"    downloading: {dest.name}", flush=True)
        request = Request(url, headers={"User-Agent": "opencode-portable-builder/1"})
        with urlopen(request, timeout=90) as response, part.open("wb") as stream:
            shutil.copyfileobj(response, stream, 1024 * 1024)
        verify(part, expected)
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)
    return dest


def safe_path(root: Path, name: str) -> Path:
    name = name.replace("\\", "/")
    parts = PurePosixPath(name)
    if parts.is_absolute() or ".." in parts.parts or ":" in name:
        raise ValueError(f"Unsafe archive path: {name}")
    result = root.joinpath(*parts.parts)
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Archive path escapes destination: {name}")
    return result


def seven_zip(explicit=None) -> str:
    candidates = [explicit, shutil.which("7z"), shutil.which("7zz"), shutil.which("7za")]
    if os.name == "nt":
        candidates.append(str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "7-Zip/7z.exe"))
    for value in candidates:
        if value and Path(value).is_file():
            return str(Path(value).resolve())
    raise ValueError("Windows assembly requires 7-Zip at build time only (use --seven-zip PATH)")


def extract_windows(installer: Path, dest: Path, tool: str):
    # Electron-builder's NSIS installer contains the runtime as app-64.7z.
    # Extract as DATA. Never run /S, msiexec, an installer, or registry-writing code.
    outer = dest.parent / "nsis"
    subprocess.run([tool, "x", "-y", f"-o{outer}", str(installer)], check=True, stdout=subprocess.DEVNULL)
    matches = list(outer.rglob("app-64.7z"))
    if not matches:
        matches = list(outer.rglob("staged.7z"))
    if not matches:
        raise ValueError("NSIS payload app-64.7z not found; unsupported upstream installer layout")
    subprocess.run([tool, "x", "-y", f"-o{dest}", str(matches[0])], check=True, stdout=subprocess.DEVNULL)


def check_windows_integrity_fuse(executable: Path):
    # Rewriting app.asar is safe only when Electron does not enforce the OLD embedded hash.
    import mmap
    sentinel = b"dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX"
    with executable.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        offset = data.find(sentinel)
        if offset < 0:
            raise ValueError("Electron fuse wire not found; unsupported Windows runtime")
        start = offset + len(sentinel)
        wire = data[start:start + 7]
        if len(wire) < 7 or wire[0] != 1 or wire[1] <= 4 or wire[6] != ord("0"):
            raise ValueError("Windows ASAR integrity validation is enabled/unknown; refusing to ship a stale embedded hash")


def patch_desktop(resources: Path, work: Path) -> dict:
    archive = Asar(resources / "app.asar")
    tree = work / "asar-tree"
    console_logger = [name for name in archive.entries if name.endswith("node_modules/electron-log/src/main/initialize.js")]
    if len(console_logger) != 1:
        raise ValueError(f"Expected one electron-log console handler in app.asar, found {len(console_logger)}")
    for name in archive.entries:
        if (name.startswith("out/main/") and name.endswith((".js", ".mjs", ".cjs"))) or name in console_logger:
            target = safe_path(tree, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
    if not (tree / "out/main").is_dir():
        raise ValueError("No out/main bundles in app.asar; unsupported upstream layout")
    result = subprocess.run(["node", str(ROOT / "packaging/patch-desktop.mjs"), str(tree)],
                            text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"Portable desktop patch failed: {result.stderr.strip()}")
    report = json.loads(result.stdout)
    if report.get("consoleMessage") != 1:
        raise ValueError("Expected exactly one legacy electron-log console-message handler to patch")
    changes = {name: safe_path(tree, name).read_bytes() for name in report["files"]}
    report["asar_header_sha256"] = archive.rewrite(changes)
    feed = resources / "app-update.yml"
    report["updater_feed_removed"] = feed.exists()
    feed.unlink(missing_ok=True)
    return report


def load_cli_build_summary(binary: Path, version: str, source_pin: dict) -> dict:
    """Verify a rebuilt CLI binary against its build-cli.py sidecar summary."""
    if not binary.is_file() or binary.stat().st_size == 0:
        raise ValueError(f"Rebuilt CLI binary missing or empty: {binary}")
    sidecar = binary.with_name(binary.name + ".build.json")
    if not sidecar.is_file():
        raise ValueError(f"CLI build summary missing ({sidecar.name}); build the binary with "
                         "packaging/build-cli.py so its provenance is recorded")
    try:
        summary = json.loads(sidecar.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"CLI build summary {sidecar.name} is not valid JSON: {error}") from error
    if summary.get("sha256") != digest(binary):
        raise ValueError("CLI build summary sha256 does not match the binary; rebuild it with packaging/build-cli.py")
    if summary.get("version") != version:
        raise ValueError(f"CLI build summary is for {summary.get('version')!r}, expected {version!r}")
    if summary.get("commit") != source_pin.get("commit") \
            or summary.get("tarball_sha256") != source_pin.get("tarball_sha256"):
        raise ValueError("CLI binary was not built from the source pinned in upstream-lock.json; "
                         "rebuild it with packaging/build-cli.py")
    if summary.get("tls_patch") not in ("applied", "upstream-native"):
        raise ValueError(f"CLI build summary has no usable tls_patch provenance: {summary.get('tls_patch')!r}")
    return {"source": "rebuilt-from-pinned-upstream", "commit": summary["commit"],
            "tarball_sha256": summary["tarball_sha256"], "bun_version": summary.get("bun_version") or "",
            "tls_patch": summary["tls_patch"], "sha256": summary["sha256"]}


def install_native(asset: Path, pkg: Path, work: Path, tool: str, cli_binary=None, version=None) -> tuple[str, str, dict, dict]:
    unpack = work / "unpack"
    extract_windows(asset, unpack, tool)
    archives = list(unpack.rglob("app.asar"))
    if len(archives) != 1:
        raise ValueError(f"Expected one app.asar, found {len(archives)}")
    original_resources = archives[0].parent
    app = pkg / "bin/app"
    shutil.move(str(original_resources.parent), app)
    resources = app / "resources"
    desktop = app / "OpenCode.exe"
    cli = resources / "opencode-cli.exe"
    for file in (desktop, cli, resources / "app.asar"):
        if not file.is_file() or file.stat().st_size == 0:
            raise ValueError(f"Required desktop file missing: {file}")
    check_windows_integrity_fuse(desktop)
    report = patch_desktop(resources, work)
    if cli_binary is not None:
        # Replace the installer's CLI binary with the one rebuilt from the pinned
        # source by packaging/build-cli.py (classical-TLS fallback; see there).
        replacement = Path(cli_binary)
        if not replacement.is_file() or replacement.stat().st_size == 0:
            raise ValueError(f"Rebuilt CLI binary missing or empty: {replacement}")
        shutil.copy2(replacement, cli)
        (resources / "opencode-cli.version").write_text(version.removeprefix("v") + "\n", encoding="ascii")
        cli_info = {"source": "rebuilt", "sha256": digest(cli)}
    else:
        cli_info = {"source": "official", "sha256": digest(cli)}
    return desktop.relative_to(pkg).as_posix(), cli.relative_to(pkg).as_posix(), report, cli_info


def archive_package(pkg: Path, output: Path) -> Path:
    archive = output / (pkg.name + ".zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as stream:
        for file in sorted(pkg.rglob("*")):
            name = file.relative_to(output).as_posix()
            if file.is_symlink():
                entry = zipfile.ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                stream.writestr(entry, os.readlink(file))
            else:
                stream.write(file, name)
    (Path(str(archive) + ".sha256")).write_text(f"{digest(archive)}  {archive.name}\n", encoding="ascii")
    return archive


def build(args) -> Path:
    lock = json.loads((ROOT / "packaging/upstream-lock.json").read_text())
    version = args.version or (ROOT / "VERSION").read_text().strip()
    if version != lock["version"]:
        raise ValueError("VERSION and packaging/upstream-lock.json must pin the same upstream release")
    entry = lock["assets"].get(ASSET)
    if not entry:
        raise ValueError(f"Pinned Windows asset missing from upstream lock: {ASSET}")
    cli_binary = args.cli_binary or os.environ.get("OPENCODE_CLI_BINARY")
    cli_build = None
    if cli_binary:
        cli_binary = Path(cli_binary).resolve()
        source_pin = lock.get("source")
        if not isinstance(source_pin, dict) or not source_pin.get("commit") \
                or not source_pin.get("tarball_sha256") or not source_pin.get("bun_version"):
            raise ValueError("packaging/upstream-lock.json has no usable 'source' pin for the rebuilt CLI; "
                             "run: python scripts/check-upstream.py --refresh-source")
        cli_build = load_cli_build_summary(cli_binary, version, source_pin)
    elif not args.allow_official_cli:
        raise ValueError("A rebuilt CLI binary is required: pass --cli-binary PATH (built by "
                         "packaging/build-cli.py), because the official installer's binary sends "
                         "post-quantum TLS ClientHellos that some networks drop (ECONNRESET). "
                         "Pass --allow-official-cli to embed the unpatched official binary (not for release).")
    else:
        print("    WARNING: embedding the UNPATCHED official CLI binary (--allow-official-cli)", flush=True)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    name = f"opencode-portable-{TARGET}"
    dest = output / name
    if dest.exists() or (not args.no_archive and (output / f"{name}.zip").exists()):
        raise ValueError(f"Refusing to overwrite {dest} or its archive (it may contain user data). Use a new --output.")
    if not (ROOT / "node_modules/acorn").is_dir() or not shutil.which("node"):
        raise ValueError("Windows assembly requires Node 22.12+ and `npm ci` in the repository first")
    tool = seven_zip(args.seven_zip)
    cache = Path(args.downloads).resolve() if args.downloads else output / ".downloads" / version
    asset = download(entry["url"], cache / entry["url"].rsplit("/", 1)[-1], entry["sha256"], args.offline)
    print(f"==> OpenCode {version}: Windows x64 desktop", flush=True)
    with tempfile.TemporaryDirectory(prefix=".assemble-", dir=output) as temp:
        work = Path(temp)
        pkg = work / name
        (pkg / "bin").mkdir(parents=True)
        desktop_path, cli_path, patches, cli_info = install_native(asset, pkg, work, tool, cli_binary, version)
        for file in ("run.bat", "run.ps1", "update.bat", "update.ps1", "portable.ini", "README.txt"):
            shutil.copy2(ROOT / "portable" / file, pkg / file)
        for directory in RUNTIME_DIRS:
            (pkg / directory).mkdir(mode=0o700)
        shutil.copytree(ROOT / "licenses", pkg / "licenses")
        shutil.copy2(ROOT / "LICENSE", pkg / "LICENSE")
        (pkg / "VERSION").write_text(version + "\n", encoding="ascii")
        (pkg / "cli.path").write_text(cli_path + "\n", encoding="ascii")
        (pkg / "desktop.path").write_text(desktop_path + "\n", encoding="ascii")
        manifest = {"upstream": lock["repository"], "version": version, "target": TARGET,
                    # GitHub run identity, when built in Actions; the launcher compares
                    # (version, build, build_attempt) so a same-version rebuild (e.g. a
                    # launcher-only fix) still updates already-downloaded copies.
                    "build": int(os.environ["GITHUB_RUN_NUMBER"]) if os.environ.get("GITHUB_RUN_NUMBER", "").isdigit() else 0,
                    "build_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]) if os.environ.get("GITHUB_RUN_ATTEMPT", "").isdigit() else 0,
                    "kind": "desktop", "asset": entry["url"], "asset_checksum": entry["sha256"],
                    "cli": cli_path, "desktop": desktop_path, "patches": patches,
                    "cli_build": cli_build or {"source": "official-installer", "tls_patch": "none",
                                                "sha256": cli_info["sha256"]},
                    "autoupdate": {"enabled": True, "repository": PORTABLE_RELEASE_REPOSITORY,
                                   "asset": f"opencode-portable-{TARGET}.zip", "updater": "update.ps1"}}
        (pkg / "BUILD.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        pkg.rename(dest)
    if not args.no_archive:
        archive = archive_package(dest, output)
        print(f"    archive: {archive} ({archive.stat().st_size // 1024 // 1024} MiB)")
    print(f"==> Ready: {dest}")
    print(f"    Start: {dest / 'run.bat'}")
    return dest


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", help="Must match VERSION and upstream-lock.json (no floating latest)")
    parser.add_argument("--output", default=str(ROOT / "dist"))
    parser.add_argument("--downloads", help="Verified Windows installer cache (also usable offline)")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--no-archive", action="store_true")
    parser.add_argument("--seven-zip", help="Path to the build-time 7z/7zz executable")
    parser.add_argument("--cli-binary", help="Rebuilt CLI binary from packaging/build-cli.py (required for release builds)")
    parser.add_argument("--allow-official-cli", action="store_true",
                        help="Embed the installer's unpatched CLI binary (debug only; not for release)")
    args = parser.parse_args()
    try:
        build(args)
    except (ValueError, OSError, URLError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        print("Windows desktop download/assembly failed; no partial package was produced.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
