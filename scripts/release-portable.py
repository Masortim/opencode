#!/usr/bin/env python3
"""Stage the verified Windows ZIP in a draft Release, publish it, and prune old managed releases.

Release assets, not Actions artifacts: no Actions artifact-storage allocation.
Every remote operation goes through gh with the job-scoped GITHUB_TOKEN.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
MARKER = "<!-- opencode-portable-managed-release -->"
TAG_RE = re.compile(r"portable-v\d+\.\d+\.\d+-r\d+-a\d+")
ARCHIVE = "opencode-portable-windows-x64.zip"


def command(*args, capture=False):
    result = subprocess.run(["gh", *args], text=True, encoding="utf-8", capture_output=capture)
    if result.returncode:
        raise ValueError(f"gh {' '.join(args[:3])} failed: {(result.stderr or '').strip()}")
    return result.stdout.strip() if capture else None


def api(repo, endpoint, method="GET", payload=None):
    args = ["gh", "api", f"repos/{repo}/{endpoint}", "--method", method]
    data = None
    if payload is not None:
        args += ["--input", "-"]
        data = json.dumps(payload)
    result = subprocess.run(args, input=data, text=True, encoding="utf-8", capture_output=True)
    if result.returncode:
        raise ValueError(f"GitHub {method} {endpoint} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def release(repo, tag):
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"Not an automation-managed portable tag: {tag}")
    # Draft tags may not exist as Git refs until publication. The authenticated list
    # includes drafts regardless, unlike relying on a public /releases/tags lookup.
    matches = [item for item in api(repo, "releases?per_page=100") if item["tag_name"] == tag]
    if len(matches) != 1:
        raise ValueError(f"Expected one staging release for {tag}, found {len(matches)}")
    result = matches[0]
    if MARKER not in (result.get("body") or ""):
        raise ValueError("Refusing to modify a release not created by this portable workflow")
    return result


def notes(version, commit):
    return f"""{MARKER}
# OpenCode Portable {version}

Native Electron desktop builds assembled from the official `anomalyco/opencode` {version} release.
Source commit: `{commit}`. Main branch is not modified by publishing this release.

| Platform | Archive | Start after extracting the whole archive |
| --- | --- | --- |
| Windows x64 | `opencode-portable-windows-x64.zip` | `run.bat` |

The ZIP has a matching `.sha256` file. Node, Python and 7-Zip are **not** required to run.
Use a writable folder; do not start the internal executable directly. Provider login/network and host project tools may be required.

Checks before publication: Windows unit/integration tests; extract the actual ZIP;
real CLI version and data paths; Electron process/profile smoke-test.
No paid provider/model call was made as part of verification.

Configuration, sessions, databases, cache and Electron profile stay next to the application.
This is not an OS sandbox: Git/SSH, plugins, projects and OS keychains are not virtualized.
Credentials/cookies may require signing in again after moving to another account/computer.
Windows paths and credentials follow the current Windows account and machine.

The upstream Electron updater and `opencode:` system protocol registration remain disabled
inside the app. Instead the portable launcher self-updates the whole package: on interactive
launches it checks this repository's latest portable release (throttled, default every 24h),
and when a newer portable build is available - those are built automatically from newer
official `anomalyco/opencode` releases by a scheduled workflow - it downloads the ZIP and
its `.sha256`, verifies checksum/digest/size, and replaces only the program files in place.
`data/config/cache/state/desktop/session/tmp/workspace` and `portable.ini` are preserved.
Opt out with `AUTOUPDATE=0` in `portable.ini` or `--no-update` for one launch; force a check
with `run.bat --update` or `update.bat`. Portable copies downloaded before the launcher had
an updater need one manual download of this ZIP; every release from now on updates itself.
See `BUILD.json` inside the ZIP for hashes, provenance and patch details; see the repository README for build/update instructions.
Previous **automation-managed portable releases** are removed only after this release is complete and published.
"""


def prepare(repo, commit):
    version = (ROOT / "VERSION").read_text().strip()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise ValueError("Expected a pinned semver VERSION")
    number, attempt = os.environ["GITHUB_RUN_NUMBER"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not number.isdigit() or not attempt.isdigit() or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid run/commit identity")
    tag = f"portable-{version}-r{number}-a{attempt}"
    text = notes(version, commit)
    api(repo, "releases", "POST", {"tag_name": tag, "target_commitish": commit,
        "name": f"OpenCode Portable {version} (build {number})", "body": text, "draft": True, "prerelease": False})
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"tag={tag}\n")
    print(f"Created draft {tag}; it will not be published until every desktop check passes.")
    return tag


def file_hash(file):
    value = hashlib.sha256()
    with file.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def upload(repo, tag, output):
    current = release(repo, tag)
    if not current["draft"]:
        raise ValueError("Never replace assets in an already published release")
    archive = output / ARCHIVE
    if not archive.is_file():
        raise ValueError(f"Windows build archive is missing: {archive.name}")
    checksum = Path(str(archive) + ".sha256")
    expected = f"{file_hash(archive)}  {archive.name}"
    if checksum.read_text(encoding="ascii").strip() != expected:
        raise ValueError("Local archive and checksum do not match")
    command("release", "upload", tag, str(archive), str(checksum), "--repo", repo, "--clobber")
    uploaded = {item["name"]: item for item in release(repo, tag)["assets"]}
    for file in (archive, checksum):
        asset = uploaded.get(file.name, {})
        if asset.get("size") != file.stat().st_size or asset.get("digest") != "sha256:" + file_hash(file):
            raise ValueError(f"Uploaded asset failed GitHub size/digest verification: {file.name}")
    print(f"Verified draft assets: {archive.name}, {checksum.name}")


def publish(repo, tag):
    current = release(repo, tag)
    expected = {ARCHIVE, ARCHIVE + ".sha256"}
    assets = {item["name"]: item for item in current["assets"]}
    if set(assets) != expected or any(item.get("size", 0) <= 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "") for item in assets.values()):
        raise ValueError("Incomplete release: the Windows ZIP and its verified checksum are required")
    if not current["draft"]:
        raise ValueError("Release is already published; refusing an unexpected re-publication")
    published = api(repo, f"releases/{current['id']}", "PATCH", {"draft": False, "prerelease": False, "make_latest": "true"})
    if published["draft"] or published["tag_name"] != tag:
        raise ValueError("Release publication was not confirmed; old releases will not be deleted")
    print(f"Published: {published['html_url']}")
    # Prune ONLY our own earlier releases/drafts, never unrelated or newer releases.
    for old in api(repo, "releases?per_page=100"):
        old_tag = old["tag_name"]
        if (old_tag != tag and TAG_RE.fullmatch(old_tag) and MARKER in (old.get("body") or "")
                and old["created_at"] <= current["created_at"]):
            command("release", "delete", old_tag, "--repo", repo, "--yes", "--cleanup-tag")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(f"## Portable desktop ready\n\n[Download the verified release]({published['html_url']})\n")
    return published["html_url"]


def abort(repo, tag):
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"Not an automation-managed portable tag: {tag}")
    matches = [item for item in api(repo, "releases?per_page=100") if item["tag_name"] == tag]
    if not matches:
        print(f"No staging release found for {tag}; nothing to clean up.")
        return
    if len(matches) != 1:
        raise ValueError(f"Expected one staging release for {tag}, found {len(matches)}")
    current = matches[0]
    if MARKER not in (current.get("body") or ""):
        raise ValueError("Refusing to delete a release not created by this portable workflow")
    if current["draft"]:
        # Drafts may not have a Git ref yet. Delete the release API object directly;
        # `gh release delete --cleanup-tag` fails with 422 when that ref is absent.
        api(repo, f"releases/{current['id']}", "DELETE")
        print(f"Removed incomplete draft {tag}; published releases were not touched.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "upload", "publish", "abort"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--tag")
    parser.add_argument("--commit", default=os.environ.get("GITHUB_SHA"))
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        if not args.repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
            raise ValueError("Expected owner/repo")
        if args.action == "prepare":
            prepare(args.repo, args.commit or "")
        elif not args.tag:
            raise ValueError("--tag is required")
        elif args.action == "upload":
            upload(args.repo, args.tag, args.output)
        elif args.action == "publish":
            publish(args.repo, args.tag)
        else:
            abort(args.repo, args.tag)
    except (ValueError, OSError, KeyError) as error:
        print(f"Release error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
