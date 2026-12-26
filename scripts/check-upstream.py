#!/usr/bin/env python3
"""Track the official anomalyco/opencode release and (optionally) bump the pin.

The portable build is pinned to one upstream release in VERSION +
packaging/upstream-lock.json. This script queries the official repository's
latest stable release, verifies the Windows x64 desktop and CLI zip
assets and their sha256 digests from the GitHub API, and reports whether
the pin is behind. (The CLI zip is pinned too: its binary embeds the Rune
Web bundle that packaging/build-cli.py reuses for the rebuilt CLI.)
With --apply it rewrites VERSION and packaging/upstream-lock.json to the new
release so the scheduled workflow in .github/workflows/auto-update.yml can
commit the bump and dispatch the normal tested portable release build.
The lock also pins the release source tree (commit, codeload tarball sha256,
Bun version) used by packaging/build-cli.py to rebuild the CLI binary with
the classical-TLS fallback; --apply refreshes it for the new release and
--refresh-source re-pins it for the current one.
Fail-closed: a prerelease/draft, a missing asset, an unexpected download
URL, a missing/malformed digest, a same-version digest change, or an
upstream version behind the pin all abort without touching the pin.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_REPO = "anomalyco/opencode"
ASSET = "opencode-desktop-win-x64.exe"
CLI_ZIP_ASSET = "opencode-windows-x64.zip"
ASSETS = (ASSET, CLI_ZIP_ASSET)
LOCK_PATH = Path("packaging/upstream-lock.json")
VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
BUN_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")


def validate_source_pin(source, repo: str) -> dict:
    """Validate (and normalize) a lock 'source' block; fail closed on any drift."""
    if not isinstance(source, dict):
        raise ValueError("Upstream lock 'source' pin is malformed")
    commit = source.get("commit") or ""
    tarball_sha256 = source.get("tarball_sha256") or ""
    tarball_url = source.get("tarball_url") or ""
    bun_version = source.get("bun_version") or ""
    if not COMMIT_RE.fullmatch(commit):
        raise ValueError(f"Upstream source pin has no valid commit: {commit!r}")
    if not SHA256_RE.fullmatch(tarball_sha256):
        raise ValueError("Upstream source pin has no valid tarball_sha256")
    if tarball_url != f"https://codeload.github.com/{repo}/tar.gz/{commit}":
        raise ValueError(f"Unexpected source tarball URL in lock: {tarball_url!r}")
    if not BUN_VERSION_RE.fullmatch(bun_version):
        raise ValueError(f"Upstream source pin has no valid bun_version: {bun_version!r}")
    return {"commit": commit, "tarball_sha256": tarball_sha256,
            "tarball_url": tarball_url, "bun_version": bun_version}


def version_key(text: str) -> tuple[int, int, int]:
    match = VERSION_RE.fullmatch(text or "")
    if not match:
        raise ValueError(f"Expected a vX.Y.Z version, got {text!r}")
    return tuple(int(part) for part in match.groups())


def load_current(root: Path) -> tuple[str, dict]:
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    version_key(version)
    lock = json.loads((root / LOCK_PATH).read_text(encoding="utf-8"))
    if lock.get("version") != version:
        raise ValueError("VERSION and packaging/upstream-lock.json must pin the same upstream release")
    for asset in ASSETS:
        if not isinstance(lock.get("assets", {}).get(asset), dict):
            raise ValueError(f"Pinned Windows asset missing from upstream lock: {asset}")
    if "source" in lock:
        validate_source_pin(lock["source"], lock.get("repository") or UPSTREAM_REPO)
    return version, lock


def plan_update(payload: dict, current_version: str, lock: dict,
                repo: str = UPSTREAM_REPO, asset: str = ASSET) -> dict:
    """Pure decision logic: latest-release API payload + current pin -> plan."""
    if payload.get("draft") or payload.get("prerelease"):
        raise ValueError("Upstream latest release is a draft/prerelease; refusing to track it")
    latest = payload.get("tag_name") or ""
    latest_key = version_key(latest)
    current_key = version_key(current_version)
    if latest_key < current_key:
        raise ValueError(f"Upstream latest {latest} is behind pinned {current_version}; refusing a downgrade")
    matches = [item for item in payload.get("assets", []) if item.get("name") == asset]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {asset} asset in upstream release {latest}, found {len(matches)}")
    entry = matches[0]
    url = entry.get("browser_download_url") or ""
    expected_url = f"https://github.com/{repo}/releases/download/{latest}/{asset}"
    if url != expected_url:
        raise ValueError(f"Unexpected asset URL for {asset}: {url!r} (expected {expected_url!r})")
    digest = entry.get("digest") or ""
    if not digest.startswith("sha256:") or not SHA256_RE.fullmatch(digest[len("sha256:"):]):
        raise ValueError(f"Upstream {asset} asset has no usable sha256 digest; refusing to pin it unverified")
    sha256 = digest[len("sha256:"):]
    pinned = lock["assets"][asset]
    if latest_key == current_key:
        if pinned.get("url") != url or pinned.get("sha256") != sha256:
            raise ValueError(
                f"Pinned {asset} for {latest} does not match the upstream asset (url/sha256 drift); "
                "refusing to silently re-pin the same version - review manually")
        return {"repo": repo, "asset": asset, "current_version": current_version,
                "latest_version": latest, "url": url, "sha256": sha256, "update_available": False}
    return {"repo": repo, "asset": asset, "current_version": current_version,
            "latest_version": latest, "url": url, "sha256": sha256, "update_available": True}


def plan_updates(payload: dict, current_version: str, lock: dict,
                 repo: str = UPSTREAM_REPO) -> list[dict]:
    """Plan the bump for every pinned asset; all-or-nothing, fail closed."""
    return [plan_update(payload, current_version, lock, repo=repo, asset=asset) for asset in ASSETS]


def apply_plan(root: Path, lock: dict, plan: dict, source: dict | None = None) -> None:
    updated = dict(lock)
    updated["repository"] = plan["repo"]
    updated["version"] = plan["latest_version"]
    assets = dict(lock.get("assets", {}))
    if "assets" in plan:
        for name, entry in plan["assets"].items():
            assets[name] = {"url": entry["url"], "sha256": entry["sha256"]}
    else:
        assets[plan["asset"]] = {"url": plan["url"], "sha256": plan["sha256"]}
    updated["assets"] = assets
    if source is not None:
        updated["source"] = validate_source_pin(source, plan["repo"])
    (root / "VERSION").write_text(plan["latest_version"] + "\n", encoding="ascii")
    (root / LOCK_PATH).write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")


def fetch_latest(repo: str, token: str | None = None) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "opencode-portable-upstream-check/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers)
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _api_json(url: str, token: str | None = None) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "opencode-portable-upstream-check/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def resolve_tag_commit(repo: str, tag: str, token: str | None = None) -> str:
    """Resolve a release tag to its commit SHA (dereferencing annotated tags)."""
    ref = _api_json(f"https://api.github.com/repos/{repo}/git/refs/tags/{tag}", token)
    obj = ref.get("object") or {}
    sha, kind = obj.get("sha") or "", obj.get("type") or ""
    if kind == "commit" and COMMIT_RE.fullmatch(sha):
        return sha
    if kind == "tag" and COMMIT_RE.fullmatch(sha):
        tagged = _api_json(f"https://api.github.com/repos/{repo}/git/tags/{sha}", token)
        target = tagged.get("object") or {}
        if target.get("type") == "commit" and COMMIT_RE.fullmatch(target.get("sha") or ""):
            return target["sha"]
    raise ValueError(f"Could not resolve {repo} tag {tag} to a commit (got type={kind!r} sha={sha!r})")


def fetch_source_info(repo: str, tag: str, token: str | None = None) -> dict:
    """Pin the release source tree: commit, codeload tarball sha256, Bun version.

    Downloads the tag tarball once (to a temp file) to hash it and read the
    root package.json `packageManager` Bun pin. Fail-closed on any mismatch.
    """
    commit = resolve_tag_commit(repo, tag, token)
    tarball_url = f"https://codeload.github.com/{repo}/tar.gz/{commit}"
    headers = {"User-Agent": "opencode-portable-upstream-check/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with tempfile.TemporaryDirectory(prefix="opencode-source-") as temp:
        archive = Path(temp) / "source.tar.gz"
        with urlopen(Request(tarball_url, headers=headers), timeout=120) as response, archive.open("wb") as stream:
            shutil.copyfileobj(response, stream, 1024 * 1024)
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        tarball_sha256 = digest.hexdigest()
        bun_version = None
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                parts = [part for part in member.name.split("/") if part not in ("", ".")]
                if len(parts) == 2 and parts[1] == "package.json" and member.isfile():
                    root_pkg = json.loads(tar.extractfile(member).read().decode("utf-8"))
                    package_manager = str(root_pkg.get("packageManager") or "")
                    if package_manager.startswith("bun@"):
                        bun_version = package_manager[len("bun@"):]
                    break
    if not bun_version or not BUN_VERSION_RE.fullmatch(bun_version):
        raise ValueError(f"Upstream {tag} source has no usable Bun packageManager pin: {bun_version!r}")
    return validate_source_pin({"commit": commit, "tarball_sha256": tarball_sha256,
                                  "tarball_url": tarball_url, "bun_version": bun_version}, repo)


def write_github_output(path: str | None, values: dict) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("OPENCODE_UPSTREAM_REPO", UPSTREAM_REPO),
                        help="Official upstream repository (default: anomalyco/opencode)")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root holding VERSION and the lock")
    parser.add_argument("--apply", action="store_true",
                        help="Rewrite VERSION and packaging/upstream-lock.json when upstream is newer")
    parser.add_argument("--refresh-source", action="store_true",
                        help="Re-pin only the 'source' block (commit/tarball/Bun) for the currently pinned version")
    parser.add_argument("--github-output", help="Append update_available/current_version/latest_version/changed to this file")
    args = parser.parse_args(argv)
    try:
        current, lock = load_current(args.root)
        if lock.get("repository") not in (None, args.repo):
            raise ValueError(f"Upstream lock tracks {lock['repository']!r}, not {args.repo!r}; refusing to switch sources silently")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        payload = fetch_latest(args.repo, token)
        plans = plan_updates(payload, current, lock, repo=args.repo)
        plan = dict(plans[0])
        plan["assets"] = {item["asset"]: {"url": item["url"], "sha256": item["sha256"]} for item in plans}
        plan["update_available"] = all(item["update_available"] for item in plans)
        changed = False
        if args.refresh_source:
            source = fetch_source_info(args.repo, current, token)
            updated = dict(lock)
            updated["source"] = source
            (args.root / LOCK_PATH).write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            changed = True
            print(f"Refreshed the source pin for {current}: commit {source['commit'][:12]}..., "
                  f"tarball sha256 {source['tarball_sha256'][:12]}..., Bun {source['bun_version']}.")
        elif plan["update_available"] and args.apply:
            source = fetch_source_info(args.repo, plan["latest_version"], token)
            apply_plan(args.root, lock, plan, source)
            changed = True
        elif not plan["update_available"] and isinstance(lock.get("source"), dict):
            resolved = resolve_tag_commit(args.repo, current, token)
            if resolved != lock["source"].get("commit"):
                raise ValueError(f"Pinned source commit for {current} drifted: lock pins "
                                 f"{lock['source'].get('commit')!r}, tag now resolves to {resolved!r}; "
                                 "refusing to proceed - review manually")
        write_github_output(args.github_output, {
            "update_available": "true" if plan["update_available"] else "false",
            "changed": "true" if changed else "false",
            "current_version": plan["current_version"],
            "latest_version": plan["latest_version"],
        })
        if plan["update_available"]:
            suffix = " (VERSION and upstream-lock.json updated)" if changed else " (run with --apply to bump the pin)"
            print(f"Upstream {args.repo} {plan['latest_version']} is newer than pinned {plan['current_version']}{suffix}.")
        else:
            print(f"Pinned {plan['current_version']} already matches the latest {args.repo} release.")
        print(json.dumps({"assets": plan["assets"], "current_version": plan["current_version"],
                            "latest_version": plan["latest_version"],
                            "update_available": plan["update_available"]}, indent=2, sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError, tarfile.TarError) as error:
        print(f"Upstream check error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
