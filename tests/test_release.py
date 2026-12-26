import copy
import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("portable_release", ROOT / "scripts/release-portable.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def current(self):
        return {"id": 1, "tag_name": "portable-v2.4.5-r8-a1", "draft": True, "created_at": "2026-12-07T01:00:00Z",
                "html_url": "https://github.com/owner/repo/releases/tag/portable-v2.4.5-r8-a1", "body": release.MARKER,
                "assets": [{"name": name, "size": 100, "digest": "sha256:" + "a" * 64} for name in
                           (release.ARCHIVE, release.ARCHIVE + ".sha256")]}

    def test_incomplete_draft_never_publishes_or_deletes_old_release(self):
        current = self.current()
        current["assets"].pop()
        with patch.object(release, "api", return_value=[current]) as api, patch.object(release, "command") as command:
            with self.assertRaisesRegex(ValueError, "Incomplete release"):
                release.publish("owner/repo", current["tag_name"])
            self.assertEqual(api.call_count, 1)
            command.assert_not_called()

    def test_publish_new_first_then_prune_only_older_managed_portable_releases(self):
        current = self.current()
        previous = dict(current, id=2, tag_name="portable-v2.4.4-r7-a1", draft=False)
        unrelated = dict(current, id=3, tag_name="v1.0.0", draft=False, body="unrelated product")
        newer = dict(current, id=4, tag_name="portable-v2.4.6-r9-a1", created_at="2026-12-08T00:00:00Z")
        events = []
        def api(repo, endpoint, method="GET", payload=None):
            events.append((method, endpoint))
            if len(events) == 1:
                return [current]
            if method == "PATCH":
                return dict(current, draft=False)
            return [current, previous, unrelated, newer]
        def command(*args, **kwargs):
            events.append(("delete", args[2]))
        with patch.object(release, "api", side_effect=api), patch.object(release, "command", side_effect=command):
            release.publish("owner/repo", current["tag_name"])
        self.assertEqual(events, [("GET", "releases?per_page=100"), ("PATCH", "releases/1"),
                                  ("GET", "releases?per_page=100"), ("delete", previous["tag_name"])])

    def test_failed_publication_preserves_old_releases(self):
        current = self.current()
        with patch.object(release, "api", side_effect=[[current], current]), patch.object(release, "command") as command:
            with self.assertRaisesRegex(ValueError, "publication was not confirmed"):
                release.publish("owner/repo", current["tag_name"])
            command.assert_not_called()

    def test_abort_never_deletes_a_published_release(self):
        current = dict(self.current(), draft=False)
        with patch.object(release, "api", return_value=[current]) as api, patch.object(release, "command") as command:
            release.abort("owner/repo", current["tag_name"])
            self.assertEqual(api.call_count, 1)
            command.assert_not_called()

    def test_abort_deletes_draft_without_requiring_a_tag_ref(self):
        current = self.current()
        calls = []
        def api(repo, endpoint, method="GET", payload=None):
            calls.append((endpoint, method))
            return [current] if method == "GET" else None
        with patch.object(release, "api", side_effect=api), patch.object(release, "command") as command:
            release.abort("owner/repo", current["tag_name"])
        self.assertEqual(calls, [("releases?per_page=100", "GET"), ("releases/1", "DELETE")])
        command.assert_not_called()

    def test_abort_is_idempotent_when_failed_draft_was_already_removed(self):
        with patch.object(release, "api", return_value=[]) as api, patch.object(release, "command") as command:
            release.abort("owner/repo", "portable-v2.4.5-r33-a1")
        api.assert_called_once_with("owner/repo", "releases?per_page=100")
        command.assert_not_called()

    def test_only_automation_owned_tags_and_marker_can_be_changed(self):
        with patch.object(release, "api") as api:
            with self.assertRaisesRegex(ValueError, "Not an automation-managed"):
                release.release("owner/repo", "main")
            api.assert_not_called()
        with patch.object(release, "api", return_value=[dict(self.current(), body="manual release")]):
            with self.assertRaisesRegex(ValueError, "not created by this portable workflow"):
                release.release("owner/repo", "portable-v2.4.5-r8-a1")

    def test_release_notes_offer_launcher_autoupdate_from_official_releases(self):
        text = release.notes("v2.4.5", "0" * 40)
        self.assertIn("run.bat --update", text)
        self.assertIn("AUTOUPDATE=0", text)
        self.assertIn("anomalyco/opencode", text)
        self.assertNotIn("Automatic executable updates and `opencode:` system protocol registration are disabled.", text)

    def test_upload_verifies_local_checksum_and_github_digest(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            file = output / release.ARCHIVE
            file.write_bytes(b"native archive fixture")
            checksum = Path(str(file) + ".sha256")
            checksum.write_text(f"{release.file_hash(file)}  {file.name}\n")
            current = self.current()
            uploaded = dict(current, assets=[{"name": f.name, "size": f.stat().st_size,
                "digest": "sha256:" + release.file_hash(f)} for f in (file, checksum)])
            with patch.object(release, "release", side_effect=[current, uploaded]), patch.object(release, "command") as command:
                release.upload("owner/repo", current["tag_name"], output)
                self.assertEqual(command.call_args.args[:3], ("release", "upload", current["tag_name"]))
            bad = copy.deepcopy(uploaded)
            bad["assets"][0]["digest"] = "sha256:" + "0" * 64
            with patch.object(release, "release", side_effect=[current, bad]), patch.object(release, "command"):
                with self.assertRaisesRegex(ValueError, "size/digest verification"):
                    release.upload("owner/repo", current["tag_name"], output)
            checksum.write_text("wrong")
            with patch.object(release, "release", return_value=current), patch.object(release, "command") as command:
                with self.assertRaisesRegex(ValueError, "checksum do not match"):
                    release.upload("owner/repo", current["tag_name"], output)
                command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
