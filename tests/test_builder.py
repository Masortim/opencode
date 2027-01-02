import argparse
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("portable_builder", ROOT / "packaging/build-portable.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

class BuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="opencode test ! ")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_verify_cache_fail_closed(self):
        source = self.root / "asset.exe"
        source.write_bytes(b"release")
        expected = builder.digest(source)
        self.assertEqual(builder.download("https://invalid.example/unused", source, expected), source)
        source.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            builder.download("https://invalid.example/unused", source, expected)
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            builder.verify(source, "")
        with self.assertRaisesRegex(ValueError, "Offline asset missing"):
            builder.download("https://invalid.example/unused", self.root / "missing", expected, offline=True)
        self.assertFalse((self.root / "missing.part").exists())

    def test_failed_or_bad_download_cleans_partial_file(self):
        from urllib.error import URLError
        target = self.root / "download"
        with patch.object(builder, "urlopen", side_effect=URLError("blocked release host")):
            with self.assertRaises(URLError):
                builder.download("https://github.com/fixture", target, "0" * 64)
        self.assertFalse(target.exists())
        with patch.object(builder, "urlopen", return_value=io.BytesIO(b"bad download")):
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                builder.download("https://github.com/fixture", target, "0" * 64)
        self.assertFalse(target.exists())
        self.assertFalse(target.with_name("download.part").exists())

    def test_rejects_unsafe_archive_paths(self):
        for name in ("../escape", "/absolute", "C:/outside", "..\\escape"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Unsafe archive path"):
                builder.safe_path(self.root / "dest", name)

    def fixture_repo(self, base=None):
        repo = (base or self.root) / "repo"
        (repo / "packaging").mkdir(parents=True)
        shutil.copytree(ROOT / "portable", repo / "portable")
        shutil.copytree(ROOT / "licenses", repo / "licenses")
        shutil.copy2(ROOT / "LICENSE", repo / "LICENSE")
        shutil.copy2(ROOT / "VERSION", repo / "VERSION")
        return repo

    def args(self, **overrides):
        values = dict(version=None, output=str(self.root / "dist"), no_archive=False,
                      downloads=str(self.root / "downloads"), offline=True,
                      cli_binary=None, allow_official_cli=False)
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_full_offline_windows_assembly_zip_and_refuse_overwrite(self):
        repo = self.fixture_repo()
        version = (repo / "VERSION").read_text(encoding="utf-8").strip()
        downloads = self.root / "downloads"
        downloads.mkdir()
        installer = downloads / builder.ASSET
        installer.write_bytes(b"fixture installer")
        lock = {"version": version, "repository": "anomalyco/opencode", "assets": {
            installer.name: {"url": "https://github.com/fixture/" + installer.name,
                             "sha256": builder.digest(installer)}},
            "source": {"commit": "c" * 40, "tarball_sha256": "d" * 64,
                       "tarball_url": "https://codeload.github.com/anomalyco/opencode/tar.gz/" + "c" * 40,
                       "bun_version": "1.4.4"}}
        (repo / "packaging/upstream-lock.json").write_text(json.dumps(lock))
        rebuilt = self.root / "rebuilt" / "opencode-cli.exe"
        rebuilt.parent.mkdir()
        rebuilt.write_bytes(b"MZ rebuilt CLI fixture")
        (self.root / "rebuilt" / "opencode-cli.exe.build.json").write_text(json.dumps({
            "version": version, "target": "windows-x64", "commit": "c" * 40,
            "tarball_sha256": "d" * 64, "bun_version": "1.4.4", "tls_patch": "applied",
            "free_limit_fallback_patch": "applied",
            "sha256": builder.digest(rebuilt), "size": rebuilt.stat().st_size}))

        def fake_setup(_installer, dest, _log):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "opencode-desktop.exe").write_bytes(b"MZ desktop fixture")
            (dest / "opencode-cli.exe").write_bytes(b"MZ CLI fixture")
            (dest / "opencode-cli.version").write_text("0.0.0-fixture\n")

        with patch.object(builder, "ROOT", repo), \
                patch.object(builder, "run_windows_setup", side_effect=fake_setup):
            pkg = builder.build(self.args(cli_binary=str(rebuilt)))
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                builder.build(self.args(cli_binary=str(rebuilt)))
        manifest = json.loads((pkg / "BUILD.json").read_text())
        self.assertEqual(manifest["target"], "windows-x64")
        self.assertEqual(manifest["kind"], "desktop")
        self.assertEqual(manifest["patches"]["desktop_kind"], "rune")
        # The installer's CLI binary (beside the desktop exe in the Rune app
        # folder) is replaced by the rebuilt pinned-source one, and the
        # sibling version file Rune checks is rewritten to match.
        self.assertEqual((pkg / "bin/app/opencode-cli.exe").read_bytes(), b"MZ rebuilt CLI fixture")
        self.assertEqual((pkg / "bin/app/opencode-cli.version").read_text().strip(), version.removeprefix("v"))
        self.assertEqual(manifest["cli_build"]["source"], "rebuilt-from-pinned-upstream")
        self.assertEqual(manifest["cli_build"]["commit"], "c" * 40)
        self.assertEqual(manifest["cli_build"]["tarball_sha256"], "d" * 64)
        self.assertEqual(manifest["cli_build"]["tls_patch"], "applied")
        self.assertEqual(manifest["cli_build"]["free_limit_fallback_patch"], "applied")
        self.assertEqual(manifest["cli_build"]["sha256"], builder.digest(rebuilt))
        # Every built/released copy carries the launcher self-updater, on by default.
        for shipped in ("update.ps1", "update.bat", "run.ps1", "run.bat"):
            self.assertTrue((pkg / shipped).is_file(), shipped)
        self.assertTrue(manifest["autoupdate"]["enabled"])
        self.assertEqual(manifest["autoupdate"]["repository"], builder.PORTABLE_RELEASE_REPOSITORY)
        self.assertEqual(manifest["autoupdate"]["updater"], "update.ps1")
        self.assertIsInstance(manifest["build"], int)
        self.assertIsInstance(manifest["build_attempt"], int)
        self.assertIn("AUTOUPDATE=1", (pkg / "portable.ini").read_text())
        self.assertFalse(list((pkg / "data").iterdir()))
        archive = pkg.with_suffix(".zip")
        self.assertTrue(archive.is_file())
        self.assertTrue(Path(str(archive) + ".sha256").read_text().startswith(builder.digest(archive)))
        with zipfile.ZipFile(archive) as stream:
            self.assertIn(pkg.name + "/bin/app/opencode-cli.exe", stream.namelist())
            self.assertIn(pkg.name + "/bin/app/opencode-desktop.exe", stream.namelist())

    def test_zip_keeps_empty_runtime_directories(self):
        pkg = self.root / "pkg"
        (pkg / "data").mkdir(parents=True)
        (pkg / "file").write_text("content")
        archive = builder.archive_package(pkg, self.root)
        with zipfile.ZipFile(archive) as stream:
            self.assertIn("pkg/data/", stream.namelist())
            self.assertEqual(stream.read("pkg/file"), b"content")

    def assemble(self, tag, *, with_source=True, rebuilt=None, allow_official_cli=False):
        """Run a full fixture assembly in an isolated case dir; returns the package path."""
        case = self.root / tag
        case.mkdir(parents=True)
        repo = self.fixture_repo(case)
        version = (repo / "VERSION").read_text(encoding="utf-8").strip()
        downloads = case / "downloads"
        downloads.mkdir()
        installer = downloads / builder.ASSET
        installer.write_bytes(b"fixture installer")
        lock = {"version": version, "repository": "anomalyco/opencode", "assets": {
            installer.name: {"url": "https://github.com/fixture/" + installer.name,
                             "sha256": builder.digest(installer)}}}
        if with_source:
            lock["source"] = {"commit": "c" * 40, "tarball_sha256": "d" * 64,
                              "tarball_url": "https://codeload.github.com/anomalyco/opencode/tar.gz/" + "c" * 40,
                              "bun_version": "1.4.4"}
        (repo / "packaging/upstream-lock.json").write_text(json.dumps(lock))
        cli_binary = None
        if rebuilt is not None:
            cli_binary = case / "rebuilt" / "opencode-cli.exe"
            cli_binary.parent.mkdir()
            cli_binary.write_bytes(b"MZ rebuilt CLI fixture")
            summary = {"version": version, "target": "windows-x64", "commit": "c" * 40,
                       "tarball_sha256": "d" * 64, "bun_version": "1.4.4", "tls_patch": "applied",
                       "free_limit_fallback_patch": "applied",
                       "sha256": builder.digest(cli_binary), "size": cli_binary.stat().st_size}
            if rebuilt == "badsha":
                summary["sha256"] = "e" * 64
            elif rebuilt == "badpatch":
                summary["tls_patch"] = "none"
            elif rebuilt == "nofree":
                summary.pop("free_limit_fallback_patch")
            if rebuilt != "missing-sidecar":
                (case / "rebuilt" / "opencode-cli.exe.build.json").write_text(json.dumps(summary))
            cli_binary = str(cli_binary)

        def fake_setup(_installer, dest, _log):
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "opencode-desktop.exe").write_bytes(b"MZ desktop fixture")
            (dest / "opencode-cli.exe").write_bytes(b"MZ CLI fixture")
            (dest / "opencode-cli.version").write_text("0.0.0-fixture\n")

        with patch.object(builder, "ROOT", repo), \
                patch.object(builder, "run_windows_setup", side_effect=fake_setup):
            return builder.build(self.args(output=str(case / "dist"), downloads=str(downloads),
                                           cli_binary=cli_binary, allow_official_cli=allow_official_cli))

    def test_rebuilt_cli_binary_is_required_by_default(self):
        with self.assertRaisesRegex(ValueError, "rebuilt CLI binary is required"):
            builder.build(self.args())

    def test_allow_official_cli_embeds_installer_binary_for_debug(self):
        pkg = self.assemble("official", with_source=False, allow_official_cli=True)
        self.assertEqual((pkg / "bin/app/opencode-cli.exe").read_bytes(), b"MZ CLI fixture")
        # The official-CLI debug path leaves the payload's version file untouched.
        self.assertEqual((pkg / "bin/app/opencode-cli.version").read_text().strip(), "0.0.0-fixture")
        manifest = json.loads((pkg / "BUILD.json").read_text())
        self.assertEqual(manifest["cli_build"]["source"], "official-installer")
        self.assertEqual(manifest["cli_build"]["tls_patch"], "none")

    def test_rebuilt_cli_requires_source_pin_and_valid_summary(self):
        with self.assertRaisesRegex(ValueError, "no usable 'source' pin"):
            self.assemble("nosrc", with_source=False, rebuilt="ok")
        with self.assertRaisesRegex(ValueError, "does not match the binary"):
            self.assemble("badsha", rebuilt="badsha")
        with self.assertRaisesRegex(ValueError, "tls_patch"):
            self.assemble("badpatch", rebuilt="badpatch")
        with self.assertRaisesRegex(ValueError, "free_limit_fallback_patch"):
            self.assemble("nofree", rebuilt="nofree")
        with self.assertRaisesRegex(ValueError, "build summary missing"):
            self.assemble("nosidecar", rebuilt="missing-sidecar")

    def test_unknown_version_is_not_silently_built(self):
        with self.assertRaisesRegex(ValueError, "must pin the same"):
            builder.build(self.args(version="v9999.0.0"))


if __name__ == "__main__":
    unittest.main()
