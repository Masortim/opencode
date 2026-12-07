import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))
from asar import Asar

spec = importlib.util.spec_from_file_location("portable_builder", ROOT / "packaging/build-portable.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

JS = b'''function prep(){delete process.env.XDG_STATE_HOME;Object.assign(process.env,{...shellEnv,OPENCODE_CLIENT:"desktop"});if(app.isPackaged)app.setAsDefaultProtocolClient("opencode");}const probe=Effect.fn("BackgroundService.probe")(function*(){const service=yield* Effect.promise(takeSidecarProbe);return service;});function start(){const setup={client:{Service:{stop:()=>Promise.resolve(),ensure:()=>Promise.resolve()}}};return setup.client.Service.ensure({});}'''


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


def make_tar(dest, files, links=()):
    with tarfile.open(dest, "w:gz") as archive:
        for name, data in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(data)
            item.mode = 0o755
            archive.addfile(item, io.BytesIO(data))
        for name, target in links:
            item = tarfile.TarInfo(name)
            item.type = tarfile.SYMTYPE
            item.linkname = target
            archive.addfile(item)


def make_deb(dest, tarball):
    def member(name, data):
        header = f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode()
        assert len(header) == 60
        return header + data + (b"\n" if len(data) % 2 else b"")
    dest.write_bytes(b"!<arch>\n" + member("debian-binary", b"2.0\n") + member("data.tar.gz", tarball.read_bytes()))


class BuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="opencode test ! ")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_verify_cache_fail_closed(self):
        source = self.root / "asset"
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

    def test_npm_integrity_sha512(self):
        import base64
        source = self.root / "package.tgz"
        source.write_bytes(b"npm tarball")
        expected = "sha512-" + base64.b64encode(hashlib.sha512(source.read_bytes()).digest()).decode()
        builder.verify(source, expected)
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            builder.verify(source, "sha512-invalid")

    def test_tar_rejects_traversal_and_escaping_symlink(self):
        for name in ("../escape", "/absolute", "C:/outside", "..\\escape"):
            tarball = self.root / "bad.tgz"
            make_tar(tarball, {name: b"bad"})
            with self.assertRaisesRegex(ValueError, "Unsafe archive path"):
                builder.extract_tar(tarball, self.root / "dest")
        make_tar(tarball, {}, [("link", "../../outside")])
        with self.assertRaisesRegex(ValueError, "Symlink escapes"):
            builder.extract_tar(tarball, self.root / "links")

    def test_deb_only_extracts_runtime_and_does_not_run_maintainer_scripts(self):
        payload = self.root / "data.tar.gz"
        make_tar(payload, {"./opt/OpenCode/ai.opencode": b"ELF-fixture", "usr/postinst": b"exit 99"},
                 [("usr/bin/opencode", "/opt/OpenCode/ai.opencode")])
        deb = self.root / "app.deb"
        make_deb(deb, payload)
        builder.extract_deb(deb, self.root / "dest")
        self.assertEqual((self.root / "dest/opt/OpenCode/ai.opencode").read_bytes(), b"ELF-fixture")
        self.assertFalse((self.root / "dest/usr").exists())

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
        # Validate our rewritten format with the official Electron ASAR implementation.
        script = 'import {extractFile} from "@electron/asar";import path from "node:path";process.stdout.write(extractFile(process.argv[1],path.join("out","main","index.js")))'
        output = subprocess.check_output(["node", "--input-type=module", "-e", script, str(file)], cwd=ROOT)
        self.assertEqual(output, new)

    def test_official_asar_unpacked_native_file_survives_patch(self):
        src = self.root / "src"
        (src / "out/main").mkdir(parents=True)
        (src / "out/main/index.js").write_bytes(JS)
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
        self.assertEqual(report["service_probe"], 1)
        self.assertEqual(report["service_ensure"], 1)
        self.assertEqual(native.read_bytes(), before)
        self.assertTrue(Asar(file).entries["addon.node"]["unpacked"])

    def fixture_repo(self):
        repo = self.root / "repo"
        (repo / "packaging").mkdir(parents=True)
        shutil.copytree(ROOT / "portable", repo / "portable")
        shutil.copytree(ROOT / "licenses", repo / "licenses")
        shutil.copy2(ROOT / "LICENSE", repo / "LICENSE")
        (repo / "VERSION").write_text("v2.4.5\n", encoding="ascii")
        shutil.copy2(ROOT / "packaging/patch-desktop.mjs", repo / "packaging/patch-desktop.mjs")
        (repo / "node_modules").symlink_to(ROOT / "node_modules", target_is_directory=True)
        return repo

    def args(self, **overrides):
        values = dict(os="linux", arch="x64", source="github", version=None, output=str(self.root / "dist"),
                      format=None, no_archive=False, downloads=str(self.root / "downloads"), offline=True, seven_zip=None)
        values.update(overrides)
        return argparse.Namespace(**values)

    @unittest.skipIf(os.name == "nt", "POSIX stub executables/symlink test; Windows launcher has separate tests")
    def test_full_offline_native_assembly_patch_archive_and_refuse_overwrite(self):
        repo = self.fixture_repo()
        asar = self.root / "fixture.asar"
        make_asar(asar)
        payload = self.root / "data.tar.gz"
        cli = b'#!/usr/bin/env sh\nprintf "opencode v2.4.5\\n"\n'
        make_tar(payload, {"opt/OpenCode/ai.opencode": cli, "opt/OpenCode/resources/opencode-cli": cli,
                           "opt/OpenCode/resources/app.asar": asar.read_bytes(), "opt/OpenCode/resources/app-update.yml": b"feed"})
        downloads = self.root / "downloads"
        downloads.mkdir()
        deb = downloads / "opencode-desktop-linux-amd64.deb"
        make_deb(deb, payload)
        lock = {"version": "v2.4.5", "repository": "anomalyco/opencode", "assets": {
            deb.name: {"url": "https://github.com/fixture/" + deb.name, "sha256": builder.digest(deb)}}}
        (repo / "packaging/upstream-lock.json").write_text(json.dumps(lock))
        def fixture_router(pkg, os_name, arch):
            executable = pkg / "bin/portable-free"
            executable.write_bytes(cli)
            executable.chmod(0o755)
            (pkg / "free-router.path").write_text("bin/portable-free\n")
            return {"version": 1, "executable": "bin/portable-free", "sha256": builder.digest(executable),
                    "offline_self_test": True}
        with patch.object(builder, "ROOT", repo), patch.object(builder, "build_free_router", side_effect=fixture_router) as router:
            pkg = builder.build(self.args())
            router.assert_called_once()
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                builder.build(self.args())
        manifest = json.loads((pkg / "BUILD.json").read_text())
        self.assertEqual(manifest["kind"], "desktop")
        self.assertTrue(manifest["free_router"]["offline_self_test"])
        self.assertEqual((pkg / "free-router.path").read_text(), "bin/portable-free\n")
        self.assertEqual(manifest["patches"]["environment"], 1)
        self.assertEqual(manifest["patches"]["service_probe"], 1)
        self.assertEqual(manifest["patches"]["service_ensure"], 1)
        self.assertFalse((pkg / "bin/app/resources/app-update.yml").exists())
        self.assertIn(b"__ocPortableRoot", Asar(pkg / "bin/app/resources/app.asar").read("out/main/index.js"))
        self.assertFalse(list((pkg / "data").iterdir()))
        archive = pkg.with_suffix(".tar.gz")
        self.assertTrue(archive.is_file())
        self.assertTrue(Path(str(archive) + ".sha256").read_text().startswith(builder.digest(archive)))
        with tarfile.open(archive) as stream:
            self.assertIn(pkg.name + "/bin/app/resources/opencode-cli", stream.getnames())

    def test_zip_keeps_empty_runtime_directories(self):
        pkg = self.root / "pkg"
        (pkg / "data").mkdir(parents=True)
        (pkg / "file").write_text("content")
        archive = builder.archive_package(pkg, self.root, "zip")
        with zipfile.ZipFile(archive) as stream:
            self.assertIn("pkg/data/", stream.namelist())
            self.assertEqual(stream.read("pkg/file"), b"content")

    @unittest.skipIf(os.name == "nt", "POSIX symlink alias for the macOS /var regression")
    def test_patcher_cli_runs_through_symlinked_parent_directory(self):
        alias = self.root / "aliased-packaging"
        alias.symlink_to(ROOT / "packaging", target_is_directory=True)
        main = self.root / "out/main"
        main.mkdir(parents=True)
        (main / "index.js").write_bytes(JS)
        result = subprocess.check_output(["node", str(alias / "patch-desktop.mjs"), str(main)], text=True)
        self.assertEqual(json.loads(result)["environment"], 1)
        self.assertIn("__ocPortableRoot", (main / "index.js").read_text())

    def test_windows_asar_integrity_fuse_is_checked_not_disabled(self):
        executable = self.root / "OpenCode.exe"
        sentinel = b"MZ fixture dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX"
        executable.write_bytes(sentinel + bytes([1, 8]) + b"10000000")
        builder.check_windows_integrity_fuse(executable)
        executable.write_bytes(sentinel + bytes([1, 8]) + b"10001000")
        with self.assertRaisesRegex(ValueError, "ASAR integrity validation"):
            builder.check_windows_integrity_fuse(executable)
        self.assertTrue(executable.read_bytes().endswith(b"10001000"))
        executable.write_bytes(b"MZ unsupported runtime")
        with self.assertRaisesRegex(ValueError, "fuse wire not found"):
            builder.check_windows_integrity_fuse(executable)

    def test_unknown_version_is_not_silently_built(self):
        with self.assertRaisesRegex(ValueError, "must pin the same"):
            builder.build(self.args(version="v9999.0.0"))


if __name__ == "__main__":
    unittest.main()
