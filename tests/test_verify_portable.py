import base64
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec_path = ROOT / "scripts" / "verify-portable.py"
sys.path.insert(0, str(ROOT / "packaging"))
import importlib.util

spec = importlib.util.spec_from_file_location("verify_portable", spec_path)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class VerifyPortableTests(unittest.TestCase):
    def test_cloud_report_requires_live_real_cli_tool_answer_and_safe_diagnostics(self):
        proof = {"test": "real-cli-live-free-cloud", "passed": True, "live": True,
                 "toolRoundTrip": True, "finalAnswerReturnedProof": True, "noAccountKey": True,
                 "paidFallback": False, "catalogue": {"status": None, "eligible": 0, "error": "network_error"},
                 "attempts": [{"model": "fixture-free", "status": 400, "synthetic_error": "bad\n" + "x" * 600,
                               "secret": "must not be surfaced"}], "unrelated": "must not be surfaced"}
        encoded = json.dumps(proof)
        parsed = verify.parse_cloud_report("helper startup line\n" + encoded + "\n")
        self.assertEqual(parsed, proof)
        self.assertTrue(verify.valid_cloud_report(parsed))
        self.assertFalse(verify.valid_cloud_report({**proof, "live": False}))
        self.assertFalse(verify.valid_cloud_report({**proof, "paidFallback": True}))
        details = verify.cloud_failure_details(parsed, 1)
        self.assertEqual(details["catalogue"], {"status": None, "eligible": 0, "error": "network_error"})
        self.assertEqual(len(details["attempts"][0]["synthetic_error"]), 500)
        self.assertNotIn("\n", details["attempts"][0]["synthetic_error"])
        self.assertNotIn("secret", json.dumps(details))
        self.assertNotIn("unrelated", json.dumps(details))

    def test_real_desktop_config_probe_authenticates_only_to_loopback_and_checks_virtual_model(self):
        with tempfile.TemporaryDirectory() as temp:
            pkg = pathlib.Path(temp)
            registration = pkg / "state/opencode/service.json"
            registration.parent.mkdir(parents=True)
            registration.write_text(json.dumps({"url": "http://127.0.0.1:14567", "password": "local-only-pass"}))
            body = json.dumps([
                {"info": {
                    "model": {"providerID": "portable-free", "model": "auto"},
                    "providers": {"portable-free": {"name": "Auto Free"}},
                }}
            ]).encode()

            def response(request, timeout):
                self.assertEqual(timeout, 4)
                self.assertEqual(request.get_header("Authorization"), "Basic " + base64.b64encode(b"opencode:local-only-pass").decode())
                self.assertIn("/api/config?", request.full_url)
                self.assertIn("location%5Bdirectory%5D=", request.full_url)
                return io.BytesIO(body)

            with patch.object(verify, "urlopen", side_effect=response):
                self.assertTrue(verify.desktop_service_has_free_model(pkg, pkg))

    def test_desktop_config_probe_refuses_non_loopback_registration(self):
        with tempfile.TemporaryDirectory() as temp:
            pkg = pathlib.Path(temp)
            registration = pkg / "state/opencode/service.json"
            registration.parent.mkdir(parents=True)
            registration.write_text(json.dumps({"url": "http://example.com:14567", "password": "must-not-leak"}))
            with patch.object(verify, "urlopen", side_effect=AssertionError("must not send credentials remotely")):
                self.assertFalse(verify.desktop_service_has_free_model(pkg, pkg))


if __name__ == "__main__":
    unittest.main()
