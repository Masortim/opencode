import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_upstream", ROOT / "scripts/check-upstream.py")
upstream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upstream)

SHA_A = "a" * 64
SHA_B = "b" * 64


def payload(tag="v2.6.7", sha=SHA_B, asset=upstream.ASSET, repo=upstream.UPSTREAM_REPO, **extra):
    data = {"tag_name": tag, "draft": False, "prerelease": False,
            "assets": [{"name": asset, "digest": f"sha256:{sha}",
                        "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/{asset}"}]}
    data.update(extra)
    return data


def lock(version="v2.4.5", sha=SHA_A):
    return {"repository": upstream.UPSTREAM_REPO, "version": version,
            "assets": {upstream.ASSET: {"url": f"https://github.com/{upstream.UPSTREAM_REPO}/releases/download/{version}/{upstream.ASSET}",
                                        "sha256": sha}}}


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


if __name__ == "__main__":
    unittest.main()
