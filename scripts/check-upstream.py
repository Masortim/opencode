#!/usr/bin/env python3
"""Track the official anomalyco/opencode release and (optionally) bump the pin.

The portable build is pinned to one upstream release in VERSION +
packaging/upstream-lock.json. This script queries the official repository's
latest stable release, verifies the Windows x64 desktop asset and its
sha256 digest from the GitHub API, and reports whether the pin is behind.
With --apply it rewrites VERSION and packaging/upstream-lock.json to the new
release so the scheduled workflow in .github/workflows/auto-update.yml can
commit the bump and dispatch the normal tested portable release build.
Fail-closed: a prerelease/draft, a missing asset, an unexpected download
URL, a missing/malformed digest, a same-version digest change, or an
upstream version behind the pin all abort without touching the pin.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_REPO = "anomalyco/opencode"
ASSET = "opencode-desktop-win-x64.exe"
LOCK_PATH = Path("packaging/upstream-lock.json")
VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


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
    if not isinstance(lock.get("assets", {}).get(ASSET), dict):
        raise ValueError(f"Pinned Windows asset missing from upstream lock: {ASSET}")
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


def apply_plan(root: Path, lock: dict, plan: dict) -> None:
    updated = dict(lock)
    updated["repository"] = plan["repo"]
    updated["version"] = plan["latest_version"]
    assets = dict(lock.get("assets", {}))
    assets[plan["asset"]] = {"url": plan["url"], "sha256": plan["sha256"]}
    updated["assets"] = assets
    (root / "VERSION").write_text(plan["latest_version"] + "\n", encoding="ascii")
    (root / LOCK_PATH).write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")


def fetch_latest(repo: str, token: str | None = None) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "opencode-portable-upstream-check/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers)
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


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
    parser.add_argument("--github-output", help="Append update_available/current_version/latest_version/changed to this file")
    args = parser.parse_args(argv)
    try:
        current, lock = load_current(args.root)
        if lock.get("repository") not in (None, args.repo):
            raise ValueError(f"Upstream lock tracks {lock['repository']!r}, not {args.repo!r}; refusing to switch sources silently")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        plan = plan_update(fetch_latest(args.repo, token), current, lock, repo=args.repo)
        changed = False
        if plan["update_available"] and args.apply:
            apply_plan(args.root, lock, plan)
            changed = True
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
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError) as error:
        print(f"Upstream check error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
