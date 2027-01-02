import importlib.util
import json as _json
import struct as _struct
import zipfile as _zipfile
import io
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("cli_builder", ROOT / "packaging/build-cli.py")
cli_builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli_builder)

FIXTURES = ROOT / "tests" / "fixtures"
FALLBACK = (ROOT / "packaging" / "patches" / "tls-fallback.ts").read_text(encoding="utf-8")
FREE_LIMIT_FALLBACK = (ROOT / "packaging" / "patches" / "free-limit-fallback.ts").read_text(encoding="utf-8")


def make_tree(base: Path) -> Path:
    util = base / "packages/util/src/effect"
    core = base / "packages/core/src/effect/client-tls"
    ai = base / "packages/ai/src"
    util.mkdir(parents=True)
    core.mkdir(parents=True)
    ai.mkdir(parents=True)
    shutil.copy2(FIXTURES / "app-node-platform-2.6.7.ts", util / "app-node-platform.ts")
    shutil.copy2(FIXTURES / "client-tls.bun-2.6.7.ts", core / "client-tls.bun.ts")
    shutil.copy2(FIXTURES / "provider-error-2.6.7.ts", ai / "provider-error.ts")
    shutil.copy2(FIXTURES / "model-retry-2.6.7.ts", base / "packages/core/src/model-retry.ts")
    return base


class ApplyTlsPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = make_tree(Path(self.temp.name))

    def tearDown(self):
        self.temp.cleanup()

    def test_applies_fallback_to_pinned_tree(self):
        self.assertEqual(cli_builder.apply_tls_patch(self.root, FALLBACK), "applied")
        util = (self.root / "packages/util/src/effect/app-node-platform.ts").read_text()
        core = (self.root / "packages/core/src/effect/client-tls/client-tls.bun.ts").read_text()
        self.assertIn('import { tlsFallbackFetch } from "../tls-fallback.js"', util)
        self.assertIn("@opencode/util/tls-fallback", core)
        self.assertTrue((self.root / "packages/util/src/tls-fallback.ts").is_file())

    def test_second_run_detects_upstream_native(self):
        cli_builder.apply_tls_patch(self.root, FALLBACK)
        self.assertEqual(cli_builder.apply_tls_patch(self.root, FALLBACK), "upstream-native")

    def test_tampered_anchor_fails_closed(self):
        util = self.root / "packages/util/src/effect/app-node-platform.ts"
        util.write_text(util.read_text().replace(
            "return fetch ? (fetch as typeof globalThis.fetch) : yield* FetchHttpClient.Fetch",
            "return fallbackChanged"))
        with self.assertRaisesRegex(ValueError, "matched 0"):
            cli_builder.apply_tls_patch(self.root, FALLBACK)

    def test_partial_patch_fails_closed(self):
        (self.root / "packages/util/src/tls-fallback.ts").write_text(FALLBACK)
        with self.assertRaisesRegex(ValueError, "partially TLS-patched"):
            cli_builder.apply_tls_patch(self.root, FALLBACK)

    def test_incomplete_fallback_file_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cli_builder.apply_tls_patch(self.root, "export {}")


class ApplyProviderRetryPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = make_tree(Path(self.temp.name))

    def tearDown(self):
        self.temp.cleanup()

    def test_applies_provider_patch_to_pinned_tree(self):
        self.assertEqual(cli_builder.apply_provider_retry_patch(self.root), "applied")
        error = (self.root / "packages/ai/src/provider-error.ts").read_text()
        retry = (self.root / "packages/core/src/model-retry.ts").read_text()
        # The generic gateway wrapper message is replaced by the actionable
        # metadata detail, and metadata retry-after feeds the schedule.
        self.assertIn("providerMessageFromRaw(input)", error)
        self.assertIn("retry_after_seconds", error)
        self.assertIn("return new AIError.QuotaExceeded({ ...details, retryAfterMs })", error)
        self.assertNotIn("message: input.message,", error)
        # RateLimit/ProviderInternal get a bounded extra retry budget once the
        # general allowance is spent (saturated shared free-tier pools).
        self.assertIn("PROVIDER_WAIT_MAX_MS = 180_000", retry)
        self.assertIn("providerWaitMs + gap > PROVIDER_WAIT_MAX_MS", retry)
        self.assertIn('reason._tag !== "RateLimit" && !(reason._tag === "Provider" && reason.problem === "internal"', retry)

    def test_second_run_detects_already_applied(self):
        cli_builder.apply_provider_retry_patch(self.root)
        self.assertEqual(cli_builder.apply_provider_retry_patch(self.root), "already-applied")

    def test_applies_to_v270_google_retry_layout(self):
        error = self.root / "packages/ai/src/provider-error.ts"
        shutil.copy2(FIXTURES / "provider-error-2.7.0.ts", error)
        self.assertEqual(cli_builder.apply_provider_retry_patch(self.root), "applied")
        text = error.read_text()
        self.assertIn("providerMessageFromRaw(input)", text)
        self.assertIn("providerRetryAfterMs(input) ?? google.retryAfterMs", text)
        self.assertIn("return new AIError.QuotaExceeded({ ...details, retryAfterMs })", text)
        self.assertNotIn("const retryAfterMs = input.retryAfterMs ?? google.retryAfterMs", text)

    def test_tampered_anchor_fails_closed(self):
        error = self.root / "packages/ai/src/provider-error.ts"
        error.write_text(error.read_text().replace(
            "return new AIError.QuotaExceeded({ ...details, retryAfterMs: input.retryAfterMs })",
            "return new QuotaExceededError(details)"))
        with self.assertRaisesRegex(ValueError, "matched 0"):
            cli_builder.apply_provider_retry_patch(self.root)

    def test_partial_patch_fails_closed(self):
        error = self.root / "packages/ai/src/provider-error.ts"
        error.write_text(error.read_text() + "\n// providerMessageFromRaw(input)\n")
        with self.assertRaisesRegex(ValueError, "partially provider-retry-patched"):
            cli_builder.apply_provider_retry_patch(self.root)


class ApplyFreeLimitFallbackPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        runner = self.root / "packages/core/src/session/runner"
        runner.mkdir(parents=True)
        shutil.copy2(FIXTURES / "free-limit-step-2.7.0.ts", runner / "step.ts")
        shutil.copy2(FIXTURES / "free-limit-llm-2.7.0.ts", runner / "llm.ts")

    def tearDown(self):
        self.temp.cleanup()

    def test_applies_to_pinned_runner_and_vendors_helper(self):
        self.assertEqual(cli_builder.apply_free_limit_fallback_patch(self.root, FREE_LIMIT_FALLBACK), "applied")
        step = (self.root / "packages/core/src/session/runner/step.ts").read_text()
        llm = (self.root / "packages/core/src/session/runner/llm.ts").read_text()
        helper = self.root / "packages/core/src/session/free-limit-fallback.ts"
        self.assertIn('import { isFreeUsageLimit } from "../free-limit-fallback.js"', step)
        self.assertIn("FreeLimit: {}", step)
        self.assertIn("recoverFreeLimit(streamFailure)", step)
        self.assertIn("freeLimitFallbackRef", llm)
        self.assertIn("SessionEvent.ModelSelected", llm)
        self.assertIn("commitFreeLimitFallback", llm)
        self.assertIn('outcome._tag === "Retry" && fallbackPending', llm)
        self.assertIn("if (fallbackPending) yield* commitFreeLimitFallback()", llm)
        self.assertIn("const checked: SessionContext.Loaded =", llm)
        self.assertIn("const loaded: SessionContext.Loaded =", llm)
        self.assertEqual(helper.read_text(), FREE_LIMIT_FALLBACK)

    def test_second_run_detects_already_applied(self):
        cli_builder.apply_free_limit_fallback_patch(self.root, FREE_LIMIT_FALLBACK)
        self.assertEqual(
            cli_builder.apply_free_limit_fallback_patch(self.root, FREE_LIMIT_FALLBACK), "already-applied")

    def test_tampered_anchor_fails_closed(self):
        step = self.root / "packages/core/src/session/runner/step.ts"
        step.write_text(step.read_text().replace(
            "if (publisher.hasStarted()) yield* publisher.streamed()",
            "if (publisher.hasStarted()) yield* publisher.changed()"))
        with self.assertRaisesRegex(ValueError, "matched 0"):
            cli_builder.apply_free_limit_fallback_patch(self.root, FREE_LIMIT_FALLBACK)

    def test_partial_patch_fails_closed(self):
        helper = self.root / "packages/core/src/session/free-limit-fallback.ts"
        helper.write_text(FREE_LIMIT_FALLBACK)
        with self.assertRaisesRegex(ValueError, "partially free-limit-fallback-patched"):
            cli_builder.apply_free_limit_fallback_patch(self.root, FREE_LIMIT_FALLBACK)

    def test_incomplete_helper_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cli_builder.apply_free_limit_fallback_patch(self.root, "export {}")


class ExtractTarballTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    def build_tarball(self, members) -> Path:
        archive = Path(self.temp.name) / "src.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, data, linkname in members:
                info = tarfile.TarInfo(name)
                if linkname is not None:
                    info.type = tarfile.SYMTYPE
                    info.linkname = linkname
                    tar.addfile(info)
                else:
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        return archive

    def test_extracts_files_and_materializes_internal_symlink_as_copy(self):
        archive = self.build_tarball([
            ("root/file.txt", b"hello", None),
            ("root/sub/link.txt", None, "../file.txt"),
        ])
        tree = cli_builder.extract_tarball(archive, Path(self.temp.name) / "out")
        self.assertEqual((tree / "file.txt").read_bytes(), b"hello")
        self.assertEqual((tree / "sub/link.txt").read_bytes(), b"hello")
        self.assertFalse((tree / "sub/link.txt").is_symlink())

    def test_rejects_symlink_escaping_tree(self):
        archive = self.build_tarball([
            ("root/file.txt", b"hello", None),
            ("root/link.txt", None, "../../outside.txt"),
        ])
        with self.assertRaisesRegex(ValueError, "escapes the source tree"):
            cli_builder.extract_tarball(archive, Path(self.temp.name) / "out")

    def test_rejects_unsafe_paths(self):
        archive = self.build_tarball([("../evil.txt", b"x", None)])
        with self.assertRaisesRegex(ValueError, "Unsafe tarball member path"):
            cli_builder.extract_tarball(archive, Path(self.temp.name) / "out")


class SourcePinTests(unittest.TestCase):
    def test_load_source_pin_validates_lock_block(self):
        source = {"commit": "c" * 40, "tarball_sha256": "d" * 64,
                  "tarball_url": "https://codeload.github.com/anomalyco/opencode/tar.gz/" + "c" * 40,
                  "bun_version": "1.4.4"}
        pin = cli_builder.load_source_pin({"source": source}, "anomalyco/opencode")
        self.assertEqual(pin["bun_version"], "1.4.4")
        with self.assertRaisesRegex(ValueError, "no 'source' pin"):
            cli_builder.load_source_pin({}, "anomalyco/opencode")
        with self.assertRaisesRegex(ValueError, "Unexpected source tarball URL"):
            cli_builder.load_source_pin(
                {"source": {**source, "tarball_url": "https://example.invalid/x"}},
                "anomalyco/opencode")




def _fake_archive(entries):
    index = {}
    at = 0
    for key, body in entries:
        index[key] = [at, len(body)]
        at += len(body)
    raw_index = _json.dumps(index, separators=(",", ":")).encode()
    return _struct.pack("<I", len(raw_index)) + raw_index + b"".join(body for _, body in entries)


class CarveAppArchiveTests(unittest.TestCase):
    ENTRIES = [("app.js", b"AAAA"), ("app_bg.wasm", b"WWWWWW"), ("boot.js", b"BB"),
               ("index.html", b"<html>"), ("sub/font.woff2", b"FFFF")]

    def test_carves_archive_embedded_in_binary(self):
        blob = _fake_archive(self.ENTRIES)
        binary = b"MZ" + b"\x00" * 100 + blob + b"TRAILER"
        self.assertEqual(cli_builder.carve_app_archive(binary), blob)

    def test_decoy_needle_before_real_archive_is_skipped(self):
        blob = _fake_archive(self.ENTRIES)
        decoy = b'garbage{"app_bg.wasm":[0,999999],"index.html":[0,1]}tail'
        self.assertEqual(cli_builder.carve_app_archive(b"PRE" + decoy + blob), blob)

    def test_missing_required_asset_fails_closed(self):
        blob = _fake_archive([("app.js", b"AAAA")])
        with self.assertRaisesRegex(ValueError, "not found"):
            cli_builder.carve_app_archive(b"xx" + blob)

    def test_no_archive_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            cli_builder.carve_app_archive(b"plain binary without any archive")

    def test_extract_web_assets_requires_cli_binary_in_zip(self):
        with tempfile.TemporaryDirectory() as temp:
            zip_path = Path(temp) / "opencode-windows-x64.zip"
            with _zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("README.txt", "no cli here")
            with self.assertRaisesRegex(ValueError, "exactly one CLI binary"):
                cli_builder.extract_web_assets(zip_path, Path("bun"), Path(temp))


if __name__ == "__main__":
    unittest.main()
