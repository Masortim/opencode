import base64
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("upstream", ROOT / "scripts/refresh-upstream.py")
upstream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upstream)


def release(version="v2.4.6"):
    return {"tag_name": version, "draft": False, "prerelease": False, "assets": [
        {"name": name, "size": 123, "state": "uploaded", "digest": "sha256:" + "a" * 64,
         "browser_download_url": f"https://github.com/anomalyco/opencode/releases/download/{version}/{name}"}
        for name in upstream.DESKTOP]}


def npm(package, version):
    target = package.removeprefix("@opencode/cli-")
    return {"name": package, "version": version, "dist": {
        "tarball": f"https://registry.npmjs.org/{package}/-/cli-{target}-{version}.tgz",
        "integrity": "sha512-" + base64.b64encode(b"0" * 64).decode()}}


class UpstreamTests(unittest.TestCase):
    def test_complete_metadata_pins_all_platforms_and_both_checksums(self):
        lock = upstream.build_lock(release(), npm)
        self.assertEqual(lock["version"], "v2.4.6")
        self.assertEqual(len(lock["assets"]), 6)
        self.assertEqual(len(lock["npm"]), 6)
        self.assertEqual(json.loads(upstream.encoded_lock(lock)), lock)

    def test_never_accepts_prerelease_draft_or_untrusted_tag(self):
        for patch_values in ({"prerelease": True}, {"draft": True}, {"tag_name": "v3.0.0-beta.1"}, {"tag_name": "../../other"}):
            data = {**release(), **patch_values}
            with self.subTest(patch_values=patch_values), self.assertRaisesRegex(ValueError, "stable"):
                upstream.build_lock(data, npm)

    def test_missing_duplicate_unhashed_or_redirected_desktop_assets_fail_closed(self):
        for change in ("missing", "duplicate", "digest", "origin", "size", "state"):
            data = release()
            if change == "missing":
                data["assets"].pop()
            elif change == "duplicate":
                data["assets"].append(data["assets"][0].copy())
            else:
                key, value = {"digest": ("digest", None), "origin": ("browser_download_url", "https://untrusted.invalid/payload"), "size": ("size", 0), "state": ("state", "new")}[change]
                data["assets"][0][key] = value
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "desktop asset"):
                upstream.build_lock(data, npm)

    def test_missing_npm_integrity_or_wrong_version_origin_never_floats_to_latest(self):
        for field, value in (("integrity", "sha512-invalid!"), ("tarball", "https://untrusted.invalid/pkg.tgz"), ("version", "2.4.5")):
            def invalid(package, version):
                data = npm(package, version)
                (data if field == "version" else data["dist"])[field] = value
                return data
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "npm integrity"):
                upstream.build_lock(release(), invalid)

    def test_skip_only_verified_published_managed_free_router_releases_and_never_downgrade(self):
        item = {"tag_name": "portable-v2.4.6-r1-a1", "body": upstream.MARKER + upstream.FREE_MARKER, "draft": False}
        self.assertTrue(upstream.already_published([item], "v2.4.6"))
        self.assertTrue(upstream.already_published([item], "v2.4.5"))
        self.assertFalse(upstream.already_published([item], "v2.4.7"))
        for overrides in ({"draft": True}, {"prerelease": True}, {"body": upstream.MARKER}, {"tag_name": "user-v2.4.6"}):
            self.assertFalse(upstream.already_published([{**item, **overrides}], "v2.4.6"))

    def test_read_only_check_and_mixed_metadata_guard_do_not_write_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "packaging").mkdir()
            (root / "VERSION").write_text("unchanged")
            lock = upstream.build_lock(release(), npm)
            with patch.object(upstream, "ROOT", root), patch.object(upstream, "resolve", return_value=lock), patch.object(upstream, "gh_api", return_value=[]), patch.object(upstream, "outputs") as output:
                with patch("sys.argv", ["refresh", "--check", "--repo", "owner/repo"]):
                    self.assertEqual(upstream.main(), 0)
                self.assertEqual(output.call_args[0][0]["needed"], "true")
                self.assertFalse((root / "packaging/upstream-lock.json").exists())
                self.assertEqual((root / "VERSION").read_text(), "unchanged")
                with patch("sys.argv", ["refresh", "--expect-lock-sha256", "0" * 64]):
                    self.assertEqual(upstream.main(), 1)
                self.assertEqual((root / "VERSION").read_text(), "unchanged")


if __name__ == "__main__":
    unittest.main()
