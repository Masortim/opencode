import argparse
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys_path = str(ROOT / "packaging")
import sys
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)
from asar import Asar

spec = importlib.util.spec_from_file_location("portable_builder", ROOT / "packaging/build-portable.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

JS = b'''function prep(){delete process.env.XDG_STATE_HOME;Object.assign(process.env,{...shellEnv,OPENCODE_CLIENT:"desktop"});if(app.isPackaged)app.setAsDefaultProtocolClient("opencode");}'''
FUSE = b"MZ fixture dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX" + bytes([1, 8]) + b"10000000"


def make_asar(dest, files=None):
    files = files or {"out/main/index.js": JS, "unchanged.txt": b"unchanged data\0"}
    header = {"files": {}}
    offset = 0
    data = b""
    for name, content in files.items():
        parent = header["files"]
        parts = name.split("/")
        for part in parts[:-1]:
            parent = parent.setdefault(part, {"files": {}})["files"]
        parent[parts[-1]] = {"size": len(content), "offset": str(offset), "integrity": {
            "algorithm": "SHA256", "hash": hashlib.sha256(content).hexdigest(), "blockSize": 4194304,
            "blocks": [hashlib.sha256(content).hexdigest()],
        }}
        data += content
        offset += len(content)
    raw = json.dumps(header, separators=(",", ":")).encode()
    padding = b"\0" * (-len(raw) % 4)
    pickle = struct.pack("<II", 4 + len(raw) + len(padding), len(raw)) + raw + padding
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(struct.pack("<II", 4, len(pickle)) + pickle + data)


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

    def test_asar_rewrite_offsets_integrity_and_electron_reader_compatibility(self):
        file = self.root / "app.asar"
        make_asar(file)
        archive = Asar(file)
        new = JS + b"\n// a longer portable main-process bundle"
        archive.rewrite({"out/main/index.js": new})
        result = Asar(file)
        self.assertEqual(result.read("out/main/index.js"), new)
        self.assertEqual(result.read("unchanged.txt"), b"unchanged data\0")
        integrity = result.entries["out/main/index.js"]["integrity"]
        self.assertEqual(integrity["hash"], hashlib.sha256(new).hexdigest())
        self.assertEqual(integrity["blocks"], [hashlib.sha256(new).hexdigest()])
        script = 'import {extractFile} from "@electron/asar";import path from "node:path";process.stdout.write(extractFile(process.argv[1],path.join("out","main","index.js")))'
        output = subprocess.check_output(["node", "--input-type=module", "-e", script, str(file)], cwd=ROOT)
        self.assertEqual(output, new)

    def test_official_asar_unpacked_native_file_survives_patch(self):
        src = self.root / "src"
        (src / "out/main").mkdir(parents=True)
        (src / "out/main/index.js").write_bytes(JS)
        logger = src / "node_modules/electron-log/src/main/initialize.js"
        logger.parent.mkdir(parents=True)
        logger.write_text('externalApi.onEveryWebContentsEvent("console-message",(event,level,message)=>logger.processMessage({data:[message],level:levels[level]}))')
        (src / "addon.node").write_bytes(b"native binary stays outside ASAR")
        file = self.root / "resources/app.asar"
        file.parent.mkdir()
        script = 'import {createPackageWithOptions} from "@electron/asar";await createPackageWithOptions(process.argv[1],process.argv[2],{unpack:"**/*.node"})'
        subprocess.run(["node", "--input-type=module", "-e", script, str(src), str(file)], cwd=ROOT, check=True)
        native = Path(str(file) + ".unpacked") / "addon.node"
        before = native.read_bytes()
        report = builder.patch_desktop(file.parent, self.root / "work")
        self.assertEqual(report["environment"], 1)
        self.assertEqual(report["protocol"], 1)
        self.assertEqual(report["consoleMessage"], 1)
        self.assertEqual(native.read_bytes(), before)
        self.assertTrue(Asar(file).entries["addon.node"]["unpacked"])

    def fixture_repo(self, base=None):
        repo = (base or self.root) / "repo"
        (repo / "packaging").mkdir(parents=True)
        shutil.copytree(ROOT / "portable", repo / "portable")
        shutil.copytree(ROOT / "licenses", repo / "licenses")
        shutil.copy2(ROOT / "LICENSE", repo / "LICENSE")
        shutil.copy2(ROOT / "VERSION", repo / "VERSION")
        shutil.copy2(ROOT / "packaging/patch-desktop.mjs", repo / "packaging/patch-desktop.mjs")
        (repo / "node_modules").mkdir()
        for module in ("acorn", "acorn-walk"):
            shutil.copytree(ROOT / "node_modules" / module, repo / "node_modules" / module)
        return repo

    def args(self, **overrides):
        values = dict(version=None, output=str(self.root / "dist"), no_archive=False,
                      downloads=str(self.root / "downloads"), offline=True, seven_zip=None,
                      cli_binary=None, allow_official_cli=False)
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_full_offline_windows_assembly_zip_and_refuse_overwrite(self):
        repo = self.fixture_repo()
        asar = self.root / "fixture.asar"
        electron_log = b'''externalApi.onEveryWebContentsEvent("console-message", (event, level, message) => { logger.processMessage({ data: [message], level: levels[level], variables: { processType: "renderer" } }) })'''
        make_asar(asar, {"out/main/index.js": JS,
                         "node_modules/electron-log/src/main/initialize.js": electron_log})
        downloads = self.root / "downloads"
        downloads.mkdir()
        installer = downloads / builder.ASSET
        installer.write_bytes(b"fixture installer")
        lock = {"version": "v2.4.5", "repository": "anomalyco/opencode", "assets": {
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
            "version": "v2.4.5", "target": "windows-x64", "commit": "c" * 40,
            "tarball_sha256": "d" * 64, "bun_version": "1.4.4", "tls_patch": "applied",
            "sha256": builder.digest(rebuilt), "size": rebuilt.stat().st_size}))

        def fake_extract(_installer, dest, _tool):
            app = dest / "extracted/OpenCode"
            resources = app / "resources"
            resources.mkdir(parents=True)
            (app / "OpenCode.exe").write_bytes(FUSE)
            (resources / "opencode-cli.exe").write_bytes(b"MZ CLI fixture")
            shutil.copy2(asar, resources / "app.asar")
            (resources / "app-update.yml").write_text("feed")

        with patch.object(builder, "ROOT", repo), patch.object(builder, "seven_zip", return_value="fake-7z"), \
                patch.object(builder, "extract_windows", side_effect=fake_extract):
            pkg = builder.build(self.args(cli_binary=str(rebuilt)))
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                builder.build(self.args(cli_binary=str(rebuilt)))
        manifest = json.loads((pkg / "BUILD.json").read_text())
        self.assertEqual(manifest["target"], "windows-x64")
        self.assertEqual(manifest["kind"], "desktop")
        self.assertEqual(manifest["patches"]["environment"], 1)
        self.assertEqual(manifest["patches"]["consoleMessage"], 1)
        self.assertFalse((pkg / "bin/app/resources/app-update.yml").exists())
        # The installer's CLI binary is replaced by the rebuilt pinned-source one.
        self.assertEqual((pkg / "bin/app/resources/opencode-cli.exe").read_bytes(), b"MZ rebuilt CLI fixture")
        self.assertEqual((pkg / "bin/app/resources/opencode-cli.version").read_text().strip(), "2.4.5")
        self.assertEqual(manifest["cli_build"]["source"], "rebuilt-from-pinned-upstream")
        self.assertEqual(manifest["cli_build"]["commit"], "c" * 40)
        self.assertEqual(manifest["cli_build"]["tarball_sha256"], "d" * 64)
        self.assertEqual(manifest["cli_build"]["tls_patch"], "applied")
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
        patched_archive = Asar(pkg / "bin/app/resources/app.asar")
        self.assertIn(b"__ocPortableRoot", patched_archive.read("out/main/index.js"))
        patched_logger = patched_archive.read("node_modules/electron-log/src/main/initialize.js")
        self.assertIn(b"level: levels[event.level]", patched_logger)
        self.assertIn(b"data: [event.message]", patched_logger)
        self.assertFalse(list((pkg / "data").iterdir()))
        archive = pkg.with_suffix(".zip")
        self.assertTrue(archive.is_file())
        self.assertTrue(Path(str(archive) + ".sha256").read_text().startswith(builder.digest(archive)))
        with zipfile.ZipFile(archive) as stream:
            self.assertIn(pkg.name + "/bin/app/resources/opencode-cli.exe", stream.namelist())

    def test_zip_keeps_empty_runtime_directories(self):
        pkg = self.root / "pkg"
        (pkg / "data").mkdir(parents=True)
        (pkg / "file").write_text("content")
        archive = builder.archive_package(pkg, self.root)
        with zipfile.ZipFile(archive) as stream:
            self.assertIn("pkg/data/", stream.namelist())
            self.assertEqual(stream.read("pkg/file"), b"content")

    def test_windows_asar_integrity_fuse_is_checked_not_disabled(self):
        executable = self.root / "OpenCode.exe"
        executable.write_bytes(FUSE)
        builder.check_windows_integrity_fuse(executable)
        executable.write_bytes(b"MZ fixture dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX" + bytes([1, 8]) + b"10001000")
        with self.assertRaisesRegex(ValueError, "ASAR integrity validation"):
            builder.check_windows_integrity_fuse(executable)
        self.assertTrue(executable.read_bytes().endswith(b"10001000"))
        executable.write_bytes(b"MZ unsupported runtime")
        with self.assertRaisesRegex(ValueError, "fuse wire not found"):
            builder.check_windows_integrity_fuse(executable)

    def assemble(self, tag, *, with_source=True, rebuilt=None, allow_official_cli=False):
        """Run a full fixture assembly in an isolated case dir; returns the package path."""
        case = self.root / tag
        case.mkdir(parents=True)
        repo = self.fixture_repo(case)
        asar = case / "fixture.asar"
        electron_log = b'''externalApi.onEveryWebContentsEvent("console-message", (event, level, message) => { logger.processMessage({ data: [message], level: levels[level], variables: { processType: "renderer" } }) })'''
        make_asar(asar, {"out/main/index.js": JS,
                         "node_modules/electron-log/src/main/initialize.js": electron_log})
        downloads = case / "downloads"
        downloads.mkdir()
        installer = downloads / builder.ASSET
        installer.write_bytes(b"fixture installer")
        lock = {"version": "v2.4.5", "repository": "anomalyco/opencode", "assets": {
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
            summary = {"version": "v2.4.5", "target": "windows-x64", "commit": "c" * 40,
                       "tarball_sha256": "d" * 64, "bun_version": "1.4.4", "tls_patch": "applied",
                       "sha256": builder.digest(cli_binary), "size": cli_binary.stat().st_size}
            if rebuilt == "badsha":
                summary["sha256"] = "e" * 64
            elif rebuilt == "badpatch":
                summary["tls_patch"] = "none"
            if rebuilt != "missing-sidecar":
                (case / "rebuilt" / "opencode-cli.exe.build.json").write_text(json.dumps(summary))
            cli_binary = str(cli_binary)

        def fake_extract(_installer, dest, _tool):
            app = dest / "extracted/OpenCode"
            resources = app / "resources"
            resources.mkdir(parents=True)
            (app / "OpenCode.exe").write_bytes(FUSE)
            (resources / "opencode-cli.exe").write_bytes(b"MZ CLI fixture")
            shutil.copy2(asar, resources / "app.asar")

        with patch.object(builder, "ROOT", repo), patch.object(builder, "seven_zip", return_value="fake-7z"), \
                patch.object(builder, "extract_windows", side_effect=fake_extract):
            return builder.build(self.args(output=str(case / "dist"), downloads=str(downloads),
                                           cli_binary=cli_binary, allow_official_cli=allow_official_cli))

    def test_rebuilt_cli_binary_is_required_by_default(self):
        with self.assertRaisesRegex(ValueError, "rebuilt CLI binary is required"):
            builder.build(self.args())

    def test_allow_official_cli_embeds_installer_binary_for_debug(self):
        pkg = self.assemble("official", with_source=False, allow_official_cli=True)
        self.assertEqual((pkg / "bin/app/resources/opencode-cli.exe").read_bytes(), b"MZ CLI fixture")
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
        with self.assertRaisesRegex(ValueError, "build summary missing"):
            self.assemble("nosidecar", rebuilt="missing-sidecar")

    def test_unknown_version_is_not_silently_built(self):
        with self.assertRaisesRegex(ValueError, "must pin the same"):
            builder.build(self.args(version="v9999.0.0"))


if __name__ == "__main__":
    unittest.main()
