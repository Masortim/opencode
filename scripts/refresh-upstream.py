#!/usr/bin/env python3
"""Resolve a stable official release to a complete, checksum-pinned portable build.

Never execute downloaded code. Metadata comes only from GitHub and npm; native
builds still verify every downloaded byte against this generated lock. Scheduled
builds use an ephemeral working-tree lock: no bot commits or extra branches.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = "anomalyco/opencode"
DESKTOP = (
    "opencode-desktop-linux-amd64.deb", "opencode-desktop-linux-arm64.deb",
    "opencode-desktop-mac-arm64.app.tar.gz", "opencode-desktop-mac-x64.app.tar.gz",
    "opencode-desktop-win-arm64.exe", "opencode-desktop-win-x64.exe",
)
TARGETS = ("linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64", "windows-x64", "windows-arm64")
STABLE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
MANAGED_TAG = re.compile(r"portable-(v\d+\.\d+\.\d+)-r\d+-a\d+")
MARKER = "<!-- opencode-portable-managed-release -->"
FREE_MARKER = "<!-- opencode-portable-auto-free-v1 -->"


def gh_api(endpoint):
    result = subprocess.run(["gh", "api", endpoint], text=True, encoding="utf-8", capture_output=True)
    if result.returncode:
        raise ValueError(f"GitHub metadata lookup failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def npm_metadata(package, version):
    url = f"https://registry.npmjs.org/{package.replace('/', '%2f')}/{version}"
    with urlopen(Request(url, headers={"User-Agent": "opencode-portable-upstream-check/1"}), timeout=30) as response:
        data = response.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("npm metadata exceeds size limit")
    return json.loads(data)


def build_lock(release, npm_get=npm_metadata):
    tag = release.get("tag_name", "")
    if not STABLE.fullmatch(tag) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError("Only a published stable vX.Y.Z upstream release is supported")
    assets = {}
    for name in DESKTOP:
        found = [item for item in release.get("assets", []) if item.get("name") == name]
        expected_url = f"https://github.com/{UPSTREAM}/releases/download/{tag}/{name}"
        if (len(found) != 1 or found[0].get("state") != "uploaded" or found[0].get("size", 0) <= 0
                or found[0].get("browser_download_url") != expected_url
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", found[0].get("digest") or "")):
            raise ValueError(f"Missing/ambiguous/unverified official desktop asset: {name}; keep the previous release")
        assets[name] = {"url": expected_url, "sha256": found[0]["digest"][7:]}
    npm = {}
    version = tag[1:]
    for target in TARGETS:
        package = f"@opencode/cli-{target}"
        info = npm_get(package, version)
        dist = info.get("dist", {})
        expected_url = f"https://registry.npmjs.org/{package}/-/cli-{target}-{version}.tgz"
        integrity = dist.get("integrity", "")
        try:
            valid = integrity.startswith("sha512-") and len(base64.b64decode(integrity[7:], validate=True)) == 64
        except (ValueError, TypeError):
            valid = False
        if info.get("name") != package or info.get("version") != version or dist.get("tarball") != expected_url or not valid:
            raise ValueError(f"Missing/invalid npm integrity for {package}@{version}; wait for all upstream platforms")
        npm[target] = {"package": package, "url": expected_url, "integrity": integrity}
    return {"repository": UPSTREAM, "version": tag, "assets": assets, "npm": npm}


def encoded_lock(lock):
    return json.dumps(lock, indent=2) + "\n"


def already_published(releases, version):
    requested = tuple(map(int, STABLE.fullmatch(version).groups()))
    for release in releases:
        match = MANAGED_TAG.fullmatch(release.get("tag_name", ""))
        if (match and not release.get("draft") and not release.get("prerelease")
                and MARKER in (release.get("body") or "") and FREE_MARKER in (release.get("body") or "")
                and tuple(map(int, STABLE.fullmatch(match[1]).groups())) >= requested):
            return True
    return False


def resolve(version=None):
    if version is not None and not STABLE.fullmatch(version):
        raise ValueError("--version must be a stable vX.Y.Z tag")
    release = gh_api(f"repos/{UPSTREAM}/releases/" + (f"tags/{version}" if version else "latest"))
    if version is not None and release.get("tag_name") != version:
        raise ValueError("Upstream tag changed unexpectedly")
    return build_lock(release)


def outputs(values):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    print(json.dumps(values))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Stable tag to pin (default: latest published stable)")
    parser.add_argument("--check", action="store_true", help="Read only; compare latest managed Release to upstream")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--expect-lock-sha256", help="Fail if metadata changed since the resolver job")
    args = parser.parse_args()
    try:
        lock = resolve(args.version)
        content = encoded_lock(lock)
        digest = hashlib.sha256(content.encode()).hexdigest()
        if args.expect_lock_sha256 and args.expect_lock_sha256 != digest:
            raise ValueError("Upstream metadata changed between jobs; refusing mixed-version/checksum builds")
        values = {"version": lock["version"], "lock_sha256": digest}
        if args.check:
            if not args.repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
                raise ValueError("--check requires --repo owner/repo")
            values["needed"] = str(not already_published(gh_api(f"repos/{args.repo}/releases?per_page=100"), lock["version"])).lower()
        else:
            (ROOT / "packaging/upstream-lock.json").write_text(content, encoding="utf-8")
            (ROOT / "VERSION").write_text(lock["version"] + "\n", encoding="ascii")
        outputs(values)
    except (ValueError, OSError, URLError, KeyError, TypeError) as error:
        print(f"Upstream check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
