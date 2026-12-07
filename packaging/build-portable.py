#!/usr/bin/env python3
"""Assemble a portable OpenCode folder, without running an installer.

Native desktop is the default. --source npm is a separately named browser-only
package, never an implicit fallback for a failed desktop download.
Build dependencies: Python 3.10+, Node 22.12+ with `npm ci`; 7-Zip for Windows
payloads; macOS/codesign for re-signing macOS bundles after the portable patch.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from urllib.error import URLError
from urllib.request import Request, urlopen
import zipfile

from asar import Asar

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIRS = ("data", "config", "cache", "state", "desktop", "session", "tmp", "workspace")
DESKTOP_ASSETS = {
    "linux-x64": "opencode-desktop-linux-amd64.deb",
    "linux-arm64": "opencode-desktop-linux-arm64.deb",
    "windows-x64": "opencode-desktop-win-x64.exe",
    "windows-arm64": "opencode-desktop-win-arm64.exe",
    "darwin-x64": "opencode-desktop-mac-x64.app.tar.gz",
    "darwin-arm64": "opencode-desktop-mac-arm64.app.tar.gz",
}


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
        verify(dest, expected)  # A cache hit is not a reason to skip verification.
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
    # Reject both Windows and POSIX traversal, including when cross-building.
    name = name.replace("\\", "/")
    parts = PurePosixPath(name)
    if parts.is_absolute() or ".." in parts.parts or ":" in name:
        raise ValueError(f"Unsafe archive path: {name}")
    result = root.joinpath(*parts.parts)
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Archive path escapes destination: {name}")
    return result


def extract_tar(file: Path, dest: Path, prefix: str | None = None):
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(file, "r:*") as archive:
        for item in archive:
            target = safe_path(dest, item.name)
            if prefix and not PurePosixPath(item.name).as_posix().startswith(prefix):
                continue  # .deb system links/desktop entries are not part of the portable runtime.
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif item.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(item.mode & 0o777)  # Do not preserve setuid/setgid bits.
            elif item.issym():
                if Path(item.linkname).is_absolute() or "\\" in item.linkname:
                    raise ValueError(f"Unsafe symlink: {item.name}")
                resolved = (target.parent / item.linkname).resolve()
                if not resolved.is_relative_to(dest.resolve()):
                    raise ValueError(f"Symlink escapes destination: {item.name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(item.linkname)
            elif item.islnk():
                source = safe_path(dest, item.linkname)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(source, target)
            else:
                raise ValueError(f"Unsupported archive entry: {item.name}")


def extract_deb(file: Path, dest: Path):
    # Read the ar container directly: no dpkg, root, package manager, or postinst.
    with file.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError("Invalid Debian ar container")
        while header := stream.read(60):
            if len(header) != 60 or header[58:] != b"`\n":
                raise ValueError("Invalid ar member header")
            name = header[:16].decode("ascii").strip().rstrip("/")
            size = int(header[48:58])
            if name.startswith("data.tar"):
                if name.endswith(".zst"):
                    raise ValueError("Unsupported zstd .deb; this builder expects the pinned xz/gzip release")
                payload = dest.parent / "data-payload.tar"
                with payload.open("wb") as output:
                    remaining = size
                    while remaining:
                        block = stream.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValueError("Truncated .deb payload")
                        output.write(block)
                        remaining -= len(block)
                try:
                    extract_tar(payload, dest, prefix="opt/")
                finally:
                    payload.unlink()
                return
            stream.seek(size + size % 2, 1)
    raise ValueError("No data.tar payload in .deb")


def seven_zip(explicit=None) -> str:
    candidates = [explicit, shutil.which("7z"), shutil.which("7zz"), shutil.which("7za")]
    if os.name == "nt":
        candidates.append(str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "7-Zip/7z.exe"))
    for value in candidates:
        if value and Path(value).is_file():
            return str(Path(value).resolve())
    raise ValueError("Windows assembly requires 7-Zip at build time only (use --seven-zip PATH)")


def extract_windows(installer: Path, dest: Path, arch: str, tool: str):
    # Electron-builder's NSIS installer contains the runtime as app-64.7z/app-arm64.7z.
    # Extract as DATA. Never run /S, msiexec, an installer, or registry-writing code.
    outer = dest.parent / "nsis"
    subprocess.run([tool, "x", "-y", f"-o{outer}", str(installer)], check=True, stdout=subprocess.DEVNULL)
    name = "app-arm64.7z" if arch == "arm64" else "app-64.7z"
    matches = list(outer.rglob(name))
    # v2.4.5 also embeds the same payload as staged.7z for its update staging path.
    if not matches:
        matches = list(outer.rglob("staged.7z"))
    if not matches:
        raise ValueError(f"NSIS payload {name} not found; unsupported upstream installer layout")
    subprocess.run([tool, "x", "-y", f"-o{dest}", str(matches[0])], check=True, stdout=subprocess.DEVNULL)


def check_windows_integrity_fuse(executable: Path):
    # Rewriting app.asar is safe only when the Windows Electron binary does not enforce
    # the OLD ASAR hash embedded in its PE resources. Do not disable a security fuse.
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
    main = work / "main"
    for name in archive.entries:
        if name.startswith("out/main/") and name.endswith((".js", ".mjs", ".cjs")):
            target = safe_path(main, name.removeprefix("out/main/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
    if not main.exists():
        raise ValueError("No out/main bundles in app.asar; unsupported upstream layout")
    result = subprocess.run(["node", str(ROOT / "packaging/patch-desktop.mjs"), str(main)],
                            text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"Portable desktop patch failed: {result.stderr.strip()}")
    report = json.loads(result.stdout)
    changes = {"out/main/" + name: safe_path(main, name).read_bytes() for name in report["files"]}
    report["asar_header_sha256"] = archive.rewrite(changes)
    feed = resources / "app-update.yml"
    report["updater_feed_removed"] = feed.exists()
    feed.unlink(missing_ok=True)
    return report


def install_native(asset: Path, pkg: Path, os_name: str, arch: str, work: Path, tool=None) -> tuple[str, str, dict]:
    unpack = work / "unpack"
    if os_name == "linux":
        extract_deb(asset, unpack)
    elif os_name == "darwin":
        extract_tar(asset, unpack)
    else:
        extract_windows(asset, unpack, arch, tool)
    archives = list(unpack.rglob("app.asar"))
    if len(archives) != 1:
        raise ValueError(f"Expected one app.asar, found {len(archives)}")
    original_resources = archives[0].parent
    if os_name == "darwin":
        bundles = list(unpack.glob("*.app"))
        if len(bundles) != 1:
            raise ValueError("Expected a single top-level macOS .app bundle")
        app = pkg / "bin/OpenCode.app"
        shutil.move(str(bundles[0]), app)
        resources = app / "Contents/Resources"
        info_file = app / "Contents/Info.plist"
        info = plistlib.loads(info_file.read_bytes())
        desktop = app / "Contents/MacOS" / info["CFBundleExecutable"]
    else:
        app = pkg / "bin/app"
        shutil.move(str(original_resources.parent), app)
        resources = app / "resources"
        desktop = app / ("OpenCode.exe" if os_name == "windows" else "ai.opencode")
    cli = resources / ("opencode-cli.exe" if os_name == "windows" else "opencode-cli")
    for file in (desktop, cli, resources / "app.asar"):
        if not file.is_file() or file.stat().st_size == 0:
            raise ValueError(f"Required desktop file missing: {file}")
    if os_name == "windows":
        check_windows_integrity_fuse(desktop)
    report = patch_desktop(resources, work)
    if os_name == "darwin":
        if "ElectronAsarIntegrity" in info:
            info["ElectronAsarIntegrity"]["Resources/app.asar"] = {
                "algorithm": "SHA256", "hash": report["asar_header_sha256"]}
            info_file.write_bytes(plistlib.dumps(info))
        # Main bundle and update feed changed: never ship a broken upstream signature.
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-",
                        "--preserve-metadata=identifier,entitlements,flags,runtime", str(app)], check=True)
        subprocess.run(["codesign", "--verify", "--deep", str(app)], check=True)
        report["macos_signature"] = "ad-hoc"
    else:
        report["macos_signature"] = None
    if os_name != "windows":
        desktop.chmod(desktop.stat().st_mode | 0o111)
        cli.chmod(cli.stat().st_mode | 0o111)
    return desktop.relative_to(pkg).as_posix(), cli.relative_to(pkg).as_posix(), report


def install_web(asset: Path, pkg: Path, os_name: str, work: Path) -> str:
    unpack = work / "npm"
    extract_tar(asset, unpack)
    source = unpack / "package/bin/opencode"
    if not source.is_file():
        source = source.with_name("opencode.exe")
    if not source.is_file():
        raise ValueError("No CLI binary in npm tarball")
    dest = pkg / "bin" / ("opencode.exe" if os_name == "windows" else "opencode")
    shutil.copy2(source, dest)
    dest.chmod(dest.stat().st_mode | 0o111)
    return dest.relative_to(pkg).as_posix()


def build_free_router(pkg: Path, os_name: str, arch: str) -> dict:
    executable = pkg / "bin" / ("portable-free.exe" if os_name == "windows" else "portable-free")
    result = subprocess.run(["node", str(ROOT / "packaging/build-router.mjs"), f"--output={executable}",
                             f"--os={os_name}", f"--arch={arch}"], text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"Portable free router build failed: {result.stderr.strip()}")
    report = json.loads(result.stdout)
    if (report.get("executable") != executable.relative_to(pkg).as_posix()
            or report.get("sha256") != digest(executable) or report.get("offline_self_test") is not True):
        raise ValueError("Free router build/hash/self-test was not confirmed")
    (pkg / "free-router.path").write_text(report["executable"] + "\n", encoding="ascii")
    return report


def archive_package(pkg: Path, output: Path, kind: str) -> Path:
    if kind == "zip":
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
    else:
        archive = output / (pkg.name + ".tar.gz")
        with tarfile.open(archive, "w:gz") as stream:
            stream.add(pkg, arcname=pkg.name)
    (output / (archive.name + ".sha256")).write_text(f"{digest(archive)}  {archive.name}\n", encoding="ascii")
    return archive


def build(args) -> Path:
    lock = json.loads((ROOT / "packaging/upstream-lock.json").read_text())
    version = args.version or (ROOT / "VERSION").read_text().strip()
    if version != lock["version"]:
        raise ValueError("VERSION and packaging/upstream-lock.json must pin the same upstream release")
    target = f"{args.os}-{args.arch}"
    if target not in DESKTOP_ASSETS:
        raise ValueError(f"Unsupported target: {target}")
    web = args.source == "npm"
    kind = "web" if web else "desktop"
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    name = f"opencode-{'web-' if web else ''}portable-{target}"
    dest = output / name
    fmt = args.format or ("zip" if args.os == "windows" else "tar.gz")
    if dest.exists() or (not args.no_archive and (output / f"{name}.{fmt}").exists()):
        raise ValueError(f"Refusing to overwrite {dest} or its archive (it may contain user data). Use a new --output.")
    tool = None
    if not shutil.which("node") or not (ROOT / "node_modules/esbuild").is_dir():
        raise ValueError("Assembly requires native Node 22.22.3 and `npm ci --ignore-scripts` first (bundled free-router runtime)")
    if not web:
        if not (ROOT / "node_modules/acorn").is_dir() or not shutil.which("node"):
            raise ValueError("Native assembly requires Node 22.12+ and `npm ci` in the repository first")
        if args.os == "windows":
            tool = seven_zip(args.seven_zip)
        if args.os == "darwin" and (sys.platform != "darwin" or not shutil.which("codesign")):
            raise ValueError("Build macOS desktop on macOS with codesign (portable patch requires ad-hoc re-signing)")
    cache = Path(args.downloads).resolve() if args.downloads else output / ".downloads" / version
    if web:
        entry = lock["npm"][target]
        expected = entry["integrity"]
    else:
        entry = lock["assets"][DESKTOP_ASSETS[target]]
        expected = entry["sha256"]
    print(f"==> OpenCode {version}: {kind}, {target}", flush=True)
    asset = download(entry["url"], cache / entry["url"].rsplit("/", 1)[-1], expected, args.offline)
    with tempfile.TemporaryDirectory(prefix=".assemble-", dir=output) as temp:
        work = Path(temp)
        pkg = work / name
        (pkg / "bin").mkdir(parents=True)
        patches = {}
        desktop_path = None
        if web:
            cli_path = install_web(asset, pkg, args.os, work)
        else:
            desktop_path, cli_path, patches = install_native(asset, pkg, args.os, args.arch, work, tool)
        free_router = build_free_router(pkg, args.os, args.arch)
        for file in ("run.sh", "run.command", "run.bat", "run.ps1", "portable.ini", "README.txt"):
            shutil.copy2(ROOT / "portable" / file, pkg / file)
        for file in ("run.sh", "run.command"):
            (pkg / file).chmod(0o755)
        for directory in RUNTIME_DIRS:
            (pkg / directory).mkdir(mode=0o700)
        shutil.copytree(ROOT / "licenses", pkg / "licenses")
        shutil.copy2(ROOT / "LICENSE", pkg / "LICENSE")
        (pkg / "VERSION").write_text(version + "\n", encoding="ascii")
        (pkg / "portable.kind").write_text(kind + "\n", encoding="ascii")
        (pkg / "cli.path").write_text(cli_path + "\n", encoding="ascii")
        if desktop_path:
            (pkg / "desktop.path").write_text(desktop_path + "\n", encoding="ascii")
        manifest = {"upstream": lock["repository"], "version": version, "target": target, "kind": kind,
                    "source": args.source, "asset": entry["url"], "asset_checksum": expected,
                    "cli": cli_path, "desktop": desktop_path, "patches": patches, "free_router": free_router,
                    "upstream_lock_sha256": digest(ROOT / "packaging/upstream-lock.json")}
        (pkg / "BUILD.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        # Never mix a new application build with an old profile, cached binary, or smoke-test database.
        pkg.rename(dest)
    if not args.no_archive:
        archive = archive_package(dest, output, fmt)
        print(f"    archive: {archive} ({archive.stat().st_size // 1024 // 1024} MiB)")
    print(f"==> Ready: {dest}")
    if web:
        print("    Browser-only package, NOT an Electron desktop build. Browser profile is outside this folder.")
    print(f"    Start: {dest / ('run.bat' if args.os == 'windows' else 'run.command' if args.os == 'darwin' else 'run.sh')}")
    return dest


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    host = {"Linux": "linux", "Windows": "windows", "Darwin": "darwin"}.get(platform.system(), "linux")
    cpu = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    parser.add_argument("--os", choices=("linux", "windows", "darwin"), default=host)
    parser.add_argument("--arch", choices=("x64", "arm64"), default=cpu)
    parser.add_argument("--source", choices=("github", "npm"), default="github")
    parser.add_argument("--version", help="Must match VERSION and upstream-lock.json (no floating latest)")
    parser.add_argument("--output", default=str(ROOT / "dist"))
    parser.add_argument("--downloads", help="Verified asset cache (also usable for offline assembly)")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--no-archive", action="store_true")
    parser.add_argument("--format", choices=("zip", "tar.gz"))
    parser.add_argument("--seven-zip", help="Path to the build-time 7z/7zz executable")
    args = parser.parse_args()
    try:
        build(args)
    except (ValueError, OSError, URLError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        if args.source == "github":
            print("Desktop download/assembly failed; no browser-only substitute was produced.\n"
                  "If release-assets.githubusercontent.com is blocked, build in GitHub Actions or supply\n"
                  "the official asset with --downloads DIR --offline. See README.md.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
