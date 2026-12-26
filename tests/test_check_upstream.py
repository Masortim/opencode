import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_upstream", ROOT / "scripts/check-upstream.py")
upstream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upstream)

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _asset_entry(tag, name, sha, repo=upstream.UPSTREAM_REPO):
    return {"name": name, "digest": f"sha256:{sha}",
            "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/{name}"}


def payload(tag="v2.6.7", sha=SHA_B, asset=upstream.ASSET, repo=upstream.UPSTREAM_REPO, **extra):
    # By default the payload carries every pinned asset (desktop exe `sha`,
    # CLI zip SHA_C); an explicit `asset` narrows it to that single asset.
    if asset == upstream.ASSET:
        entries = [_asset_entry(tag, upstream.ASSET, sha, repo),
                   _asset_entry(tag, upstream.CLI_ZIP_ASSET, SHA_C, repo)]
    else:
        entries = [_asset_entry(tag, asset, sha, repo)]
    data = {"tag_name": tag, "draft": False, "prerelease": False, "assets": entries}
    data.update(extra)
    return data


SOURCE = {"commit": "c" * 40, "tarball_sha256": "d" * 64,
          "tarball_url": "https://codeload.github.com/anomalyco/opencode/tar.gz/" + "c" * 40,
          "bun_version": "1.4.4"}


def lock(version="v2.4.5", sha=SHA_A, source=None):
    repo = upstream.UPSTREAM_REPO
    data = {"repository": repo, "version": version,
            "assets": {upstream.ASSET: {"url": f"https://github.com/{repo}/releases/download/{version}/{upstream.ASSET}",
                                        "sha256": sha},
                       upstream.CLI_ZIP_ASSET: {"url": f"https://github.com/{repo}/releases/download/{version}/{upstream.CLI_ZIP_ASSET}",
                                                "sha256": SHA_C}}}
    if source is not None:
        data["source"] = source
    return data


class CheckUpstreamTests(unittest.TestCase):
    def test_newer_upstream_is_an_update_with_verified_asset(self):
        plan = upstream.plan_update(payload(), "v2.4.5", lock())
        self.assertTrue(plan["update_available"])
        self.assertEqual(plan["latest_version"], "v2.6.7")
        self.assertEqual(plan["sha256"], SHA_B)
        self.assertTrue(plan["url"].endswith("/v2.6.7/opencode-desktop-win-x64.exe"))

    def test_same_version_same_digest_is_not_an_update(self):
        plan = upstream.plan_update(payload(tag="v2.4.5", sha=SHA_A), "v2.4.5", lock())
        self.assertFalse(plan["update_available"])

    def test_same_version_different_digest_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            upstream.plan_update(payload(tag="v2.4.5", sha=SHA_B), "v2.4.5", lock())

    def test_older_upstream_never_downgrades_the_pin(self):
        with self.assertRaisesRegex(ValueError, "refusing a downgrade"):
            upstream.plan_update(payload(tag="v2.0.0"), "v2.4.5", lock())

    def test_draft_prerelease_and_bad_tags_are_rejected(self):
        for data in (payload(draft=True), payload(prerelease=True), payload(tag="v2.6"), payload(tag="latest")):
            with self.subTest(data=data["tag_name"]), self.assertRaises(ValueError):
                upstream.plan_update(data, "v2.4.5", lock())

    def test_missing_duplicate_or_unexpected_asset_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            upstream.plan_update(payload(asset="opencode-desktop-win-arm64.exe"), "v2.4.5", lock())
        duplicate = payload()
        duplicate["assets"].append(dict(duplicate["assets"][0]))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            upstream.plan_update(duplicate, "v2.4.5", lock())
        wrong_url = payload()
        wrong_url["assets"][0]["browser_download_url"] = "https://example.invalid/evil.exe"
        with self.assertRaisesRegex(ValueError, "Unexpected asset URL"):
            upstream.plan_update(wrong_url, "v2.4.5", lock())

    def test_missing_or_malformed_digest_is_rejected(self):
        for digest in (None, "", "sha256:", "sha256:xyz", "a" * 64, "sha512:" + "a" * 64):
            data = payload()
            data["assets"][0]["digest"] = digest
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "digest"):
                upstream.plan_update(data, "v2.4.5", lock())

    def test_apply_rewrites_version_and_lock_together(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock()))
            plan = upstream.plan_update(payload(), "v2.4.5", lock())
            upstream.apply_plan(root, lock(), plan)
            self.assertEqual((root / "VERSION").read_text().strip(), "v2.6.7")
            updated = json.loads((root / upstream.LOCK_PATH).read_text())
            self.assertEqual(updated["version"], "v2.6.7")
            entry = updated["assets"][upstream.ASSET]
            self.assertEqual(entry["sha256"], SHA_B)
            self.assertIn("/v2.6.7/", entry["url"])
            # The rewritten pin loads cleanly and matches VERSION.
            current, reloaded = upstream.load_current(root)
            self.assertEqual(current, "v2.6.7")
            self.assertEqual(reloaded["version"], "v2.6.7")


    def test_plan_updates_requires_every_pinned_asset(self):
        # A release payload missing the CLI zip asset must fail closed.
        incomplete = payload()
        incomplete["assets"] = [entry for entry in incomplete["assets"]
                                if entry["name"] == upstream.ASSET]
        with self.assertRaisesRegex(ValueError, upstream.CLI_ZIP_ASSET):
            upstream.plan_updates(incomplete, "v2.4.5", lock())

    def test_apply_multi_asset_plan_writes_both_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock()))
            plans = upstream.plan_updates(payload(), "v2.4.5", lock())
            combined = dict(plans[0])
            combined["assets"] = {item["asset"]: {"url": item["url"], "sha256": item["sha256"]}
                                  for item in plans}
            upstream.apply_plan(root, lock(), combined)
            updated = json.loads((root / upstream.LOCK_PATH).read_text())
            self.assertEqual(updated["assets"][upstream.ASSET]["sha256"], SHA_B)
            self.assertEqual(updated["assets"][upstream.CLI_ZIP_ASSET]["sha256"], SHA_C)
            self.assertIn("/v2.6.7/", updated["assets"][upstream.CLI_ZIP_ASSET]["url"])
            current, _ = upstream.load_current(root)
            self.assertEqual(current, "v2.6.7")

    def test_load_current_rejects_missing_cli_zip_asset(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            broken = lock()
            del broken["assets"][upstream.CLI_ZIP_ASSET]
            (root / upstream.LOCK_PATH).write_text(json.dumps(broken))
            with self.assertRaisesRegex(ValueError, "CLI_ZIP_ASSET|opencode-windows-x64.zip"):
                upstream.load_current(root)

    def test_load_current_rejects_version_lock_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v9.9.9\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock()))
            with self.assertRaisesRegex(ValueError, "must pin the same"):
                upstream.load_current(root)

    def test_fetch_latest_sends_token_only_when_given(self):
        seen = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.headers.get("Authorization")
            return Response(json.dumps(payload()).encode())

        with patch.object(upstream, "urlopen", side_effect=fake_urlopen):
            upstream.fetch_latest(upstream.UPSTREAM_REPO, None)
            self.assertEqual(seen["url"], "https://api.github.com/repos/anomalyco/opencode/releases/latest")
            self.assertIsNone(seen["auth"])
            upstream.fetch_latest(upstream.UPSTREAM_REPO, "secret")
            self.assertEqual(seen["auth"], "Bearer secret")


    def test_validate_source_pin_rejects_drift(self):
        self.assertEqual(upstream.validate_source_pin(SOURCE, upstream.UPSTREAM_REPO), SOURCE)
        for bad in ({**SOURCE, "commit": "xyz"}, {**SOURCE, "tarball_sha256": "zz"},
                    {**SOURCE, "tarball_url": "https://example.invalid/x.tar.gz"},
                    {**SOURCE, "bun_version": "latest"}, {}, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                upstream.validate_source_pin(bad, upstream.UPSTREAM_REPO)

    def test_load_current_validates_source_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock(source={**SOURCE, "commit": "bad"})))
            with self.assertRaisesRegex(ValueError, "source pin"):
                upstream.load_current(root)

    def test_apply_plan_writes_source_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock()))
            plan = upstream.plan_update(payload(), "v2.4.5", lock())
            upstream.apply_plan(root, lock(), plan, SOURCE)
            updated = json.loads((root / upstream.LOCK_PATH).read_text())
            self.assertEqual(updated["source"], SOURCE)

    def test_fetch_source_info_pins_commit_tarball_and_bun(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            pkg_bytes = json.dumps({"packageManager": "bun@1.4.4"}).encode()
            info = tarfile.TarInfo("opencode-deadbeef/package.json")
            info.size = len(pkg_bytes)
            tar.addfile(info, io.BytesIO(pkg_bytes))
        tarball = buffer.getvalue()

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            if "/git/refs/tags/" in url:
                return Response(json.dumps({"object": {"sha": "c" * 40, "type": "commit"}}).encode())
            if url.startswith("https://codeload.github.com/"):
                return Response(tarball)
            raise AssertionError(f"unexpected url {url}")

        with patch.object(upstream, "urlopen", side_effect=fake_urlopen):
            source = upstream.fetch_source_info(upstream.UPSTREAM_REPO, "v9.9.9", None)
        self.assertEqual(source["commit"], "c" * 40)
        self.assertEqual(source["bun_version"], "1.4.4")
        self.assertEqual(source["tarball_sha256"], hashlib.sha256(tarball).hexdigest())
        self.assertEqual(source["tarball_url"],
                         f"https://codeload.github.com/{upstream.UPSTREAM_REPO}/tar.gz/{'c' * 40}")

    def test_main_same_version_source_drift_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock(source=SOURCE)))
            with patch.object(upstream, "fetch_latest", return_value=payload(tag="v2.4.5", sha=SHA_A)), \
                    patch.object(upstream, "resolve_tag_commit", return_value="e" * 40):
                self.assertEqual(upstream.main(["--root", str(root)]), 1)

    def test_main_refresh_source_rewrites_only_source_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("v2.4.5\n")
            (root / upstream.LOCK_PATH).write_text(json.dumps(lock()))
            refreshed = {**SOURCE, "bun_version": "1.4.5"}
            with patch.object(upstream, "fetch_latest", return_value=payload(tag="v2.4.5", sha=SHA_A)), \
                    patch.object(upstream, "fetch_source_info", return_value=refreshed) as fetch:
                self.assertEqual(upstream.main(["--root", str(root), "--refresh-source"]), 0)
            self.assertEqual(fetch.call_args.args[:2], (upstream.UPSTREAM_REPO, "v2.4.5"))
            updated = json.loads((root / upstream.LOCK_PATH).read_text())
            self.assertEqual(updated["source"], refreshed)
            self.assertEqual(updated["version"], "v2.4.5")


if __name__ == "__main__":
    unittest.main()
