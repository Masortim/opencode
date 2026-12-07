#!/usr/bin/env python3
"""Stage verified desktop archives in a draft Release, publish atomically, prune old managed releases.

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
FREE_MARKER = "<!-- opencode-portable-auto-free-v1 -->"
TAG_RE = re.compile(r"portable-v\d+\.\d+\.\d+-r\d+-a\d+")
ARCHIVES = (
    "opencode-portable-linux-x64.tar.gz",
    "opencode-portable-windows-x64.zip",
    "opencode-portable-darwin-arm64.tar.gz",
)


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
{FREE_MARKER}
# OpenCode Portable {version} + Auto Free

Native Electron desktop builds assembled from the official `anomalyco/opencode` {version} release.
Source commit: `{commit}`. Main branch is not modified by publishing this release.

| Platform | Archive | Start after extracting the whole archive |
| --- | --- | --- |
| Windows x64 | `opencode-portable-windows-x64.zip` | `run.bat` |
| Linux x64 | `opencode-portable-linux-x64.tar.gz` | `./run.sh` |
| macOS Apple Silicon | `opencode-portable-darwin-arm64.tar.gz` | `./run.command` |

Each archive has a matching `.sha256` file. Node, Python and 7-Zip are **not** required to run.
Use a writable folder; do not start the internal executable directly. Host project tools may be required.

## Auto Free cloud routing
On first desktop launch, a local settings page asks for your consent. Enable Auto Free, select providers and save.
OpenCode uses the virtual **portable-free/auto** model, automatically ranking eligible free text/tool models and
switching provider/model on pre-response transient errors, explicit model-specific schema/parameter incompatibility,
or exhausted quotas. Per-API tool-choice, token-limit and reasoning-history requirements are respected without
weakening tool schemas or forced choices. Unknown invalid requests and explicit content-policy rejections are not replayed.
Safe model/status/reason diagnostics are shown in errors and `--free-status` (`lastError`); raw errors/prompts/keys are not logged.
Reopen settings with
`run.bat --free-settings` / `./run.sh --free-settings` / `./run.command --free-settings`.

Providers: OpenCode public free models (no paid Zen key is sent), and OpenRouter zero-priced `:free` variants
(optional key entered **locally**, never in a GitHub issue/chat). No keys are included in the download.
Catalogues refresh every five minutes. Ranking is a configurable coding/reasoning/context/recency heuristic, not a benchmark.
429 cooldowns apply to the whole provider, survive restarts and honor Retry-After. Explicit free usage-limit responses pause
that provider for 24 hours; unavailable catalogue models cool for one hour. No key/account rotation, no paid fallback.
**This is not unlimited API access:** if all eligible providers are unavailable, the request stops with an explanation.
No automatic replay after content/tool-call output has started. Text + JSON function tools only in this release.

Enabling routing allows conversation history, code and tool results to be sent to any selected provider during failover;
review their privacy/retention terms before consenting. Keys are plaintext portable configuration (POSIX mode 0600;
Windows folder/account ACLs still matter). Close OpenCode before moving its folder; `--free-stop` stops the package-local CLI service and routing helper.
The router stops after about 20 idle seconds without launchers/requests; background tasks require an open portable launcher.
The desktop refreshes its portable CLI background service from the current launch config (with PTY handoff); `--free-stop`
stops that package-scoped service and router before moving the folder. Auto Free blocks ordinary other model providers
and built-in cloud web-search via process-local policy, but is **not** a billing/OS sandbox for arbitrary plugins/tools,
user/organization policy overrides, or explicit remote clients.

Checks before publication: unit/integration tests on all three OSes; extract each actual archive;
real CLI version and data paths; native helper self-test; actual CLI → router → mocked quota 429 → mocked model-specific 400 →
free-provider SSE fixture + safe tool round trip; bundled web UI/JS and authenticated API; Electron process/profile smoke-test.
On Linux, the packaged CLI must also complete one keyless request to the public OpenCode free-model service, read a random
synthetic proof file through its real tool path and return the proof in its final answer. A failed/unavailable live check
blocks publication and preserves the preceding release. Other provider responses and quota exhaustion remain **offline
fixtures**; this does not test OpenRouter credentials or guarantee future third-party availability. No paid model call is made.

Configuration, sessions, databases, cache and Electron profile stay next to the application.
This is not an OS sandbox: Git/SSH, plugins, projects and OS keychains are not virtualized.
Credentials/cookies may require signing in again after moving to another account/computer.
Linux may create a temporary private IPC symlink in the OS runtime directory for long paths;
the socket/files are still stored in the portable folder. macOS is ad-hoc re-signed after the portable patches, not upstream-notarized.

Automatic executable updates and `opencode:` system protocol registration are disabled.
An upstream watcher checks stable releases every six hours on the default branch and rebuilds compatible versions with Auto Free;
failed/incompatible builds leave the working published release intact. Extracted copies do not self-update.
See `BUILD.json` inside each archive for hashes, provenance and patch details; see the repository README for build/update instructions.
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
    archives = [output / name for name in ARCHIVES if (output / name).is_file()]
    if len(archives) != 1:
        raise ValueError("Each build job must upload exactly its own native archive")
    archive = archives[0]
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
    expected = set(ARCHIVES) | {name + ".sha256" for name in ARCHIVES}
    assets = {item["name"]: item for item in current["assets"]}
    if set(assets) != expected or any(item.get("size", 0) <= 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "") for item in assets.values()):
        raise ValueError("Incomplete release: all three native archives and verified checksums are required")
    if not current["draft"]:
        raise ValueError("Release is already published; refusing an unexpected re-publication")
    previous = api(repo, "releases?per_page=100")
    version = tuple(map(int, re.search(r"portable-v(\d+)\.(\d+)\.(\d+)-", tag).groups()))
    for old in previous:
        if not old.get("draft") and TAG_RE.fullmatch(old["tag_name"]) and MARKER in (old.get("body") or ""):
            old_version = tuple(map(int, re.search(r"portable-v(\d+)\.(\d+)\.(\d+)-", old["tag_name"]).groups()))
            if old_version > version or old["created_at"] > current["created_at"]:
                raise ValueError("Refusing to replace a newer published upstream version/build with a stale build")
    published = api(repo, f"releases/{current['id']}", "PATCH", {"draft": False, "prerelease": False, "make_latest": "true"})
    if published["draft"] or published["tag_name"] != tag:
        raise ValueError("Release publication was not confirmed; old releases will not be deleted")
    print(f"Published: {published['html_url']}")
    # Prune ONLY our own earlier releases/drafts, never unrelated or newer releases.
    for old in previous:
        old_tag = old["tag_name"]
        if (old_tag != tag and TAG_RE.fullmatch(old_tag) and MARKER in (old.get("body") or "")
                and old["created_at"] <= current["created_at"]):
            command("release", "delete", old_tag, "--repo", repo, "--yes", "--cleanup-tag")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(f"## Portable desktop ready\n\n[Download the verified release]({published['html_url']})\n")
    return published["html_url"]


def abort(repo, tag):
    current = release(repo, tag)
    if current["draft"]:
        # Draft releases do not yet have a Git ref; --cleanup-tag makes gh report 422 after deletion.
        command("release", "delete", tag, "--repo", repo, "--yes")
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
