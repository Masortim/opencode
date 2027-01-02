"""Runs on the Windows CI runner using the inbox Windows PowerShell 5 launcher."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(os.name == "nt", "Windows launcher integration tests")
class WindowsLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="OpenCode portable ! ")
        cls.root = Path(cls.temp.name).resolve()  # Windows expands RUNNER~1 in PowerShell's PSScriptRoot.
        cls.pkg = cls.root / "Портативный OpenCode !"
        (cls.pkg / "bin").mkdir(parents=True)
        for name in ("run.bat", "run.ps1", "update.bat", "update.ps1", "portable.ini"):
            shutil.copy2(ROOT / "portable" / name, cls.pkg / name)
        (cls.pkg / "VERSION").write_text("v1.0.0\n", encoding="ascii")
        (cls.pkg / "cli.path").write_text("bin/stub.exe\n", encoding="ascii")
        (cls.pkg / "desktop.path").write_text("bin/stub.exe\n", encoding="ascii")
        source = cls.root / "stub.cs"
        source.write_text(r'''
using System;
using System.IO;
using System.Text;
public class Stub {
  public static int Main(string[] args) {
    Console.OutputEncoding = new UTF8Encoding(false);
    foreach(string key in new string[] {"XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "OPENCODE_DESKTOP_TEST_ROOT", "OPENCODE_DISABLE_AUTOUPDATE", "OPENCODE_PORTABLE_NO_AUTOUPDATE", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "RUNE_DIRS_ROOT", "OPENCODE_FREE_LIMIT_FALLBACK", "OPENCODE_FREE_LIMIT_FALLBACK_PROVIDER", "OPENCODE_FREE_LIMIT_FALLBACK_MODEL", "OPENROUTER_API_KEY", "GROQ_API_KEY"})
      Console.WriteLine(key+"="+Environment.GetEnvironmentVariable(key));
    Console.WriteLine("PWD="+Directory.GetCurrentDirectory());
    for(int i=0;i<args.Length;i++) Console.WriteLine("ARG["+i+"]=<"+args[i]+">");
    return Int32.Parse(Environment.GetEnvironmentVariable("STUB_EXIT") ?? "0");
  }
}
''', encoding="utf-8")
        env = dict(os.environ, STUB_SOURCE=str(source), STUB_BINARY=str(cls.pkg / "bin/stub.exe"))
        subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        'Add-Type -Path $env:STUB_SOURCE -OutputAssembly $env:STUB_BINARY -OutputType ConsoleApplication'],
                       env=env, capture_output=True, check=True)
        cls.cwd = cls.root / "caller project"
        cls.cwd.mkdir()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_launcher(self, *args, exit_code=0, batch=False, extra_env=None):
        command = [str(self.pkg / "run.bat")] if batch else [
            "powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.pkg / "run.ps1")]
        # Background self-update checks stay off in tests (a desktop launch would
        # otherwise try to download a real portable release); the explicit
        # --update test below overrides the repo instead and must fail soft.
        env = dict(os.environ, STUB_EXIT=str(exit_code), OPENCODE_PORTABLE_NO_AUTOUPDATE="1")
        env.update(extra_env or {})
        return subprocess.run(command + list(args), cwd=self.cwd, env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)

    def test_environment_and_batch_cli_argument_is_consumed(self):
        result = self.run_launcher("--cli", "two words", "Код !", batch=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for key, directory in (("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"),
                               ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state"), ("APPDATA", "config")):
            self.assertIn(f"{key}={self.pkg / directory}", result.stdout)
        self.assertIn("OPENCODE_DISABLE_AUTOUPDATE=1", result.stdout)
        self.assertIn(f"RUNE_DIRS_ROOT={self.pkg / 'desktop'}", result.stdout)
        self.assertIn("ARG[0]=<two words>", result.stdout)
        self.assertIn("ARG[1]=<Код !>", result.stdout)
        self.assertNotIn("<--cli>", result.stdout)
        self.assertIn(f"PWD={self.cwd}", result.stdout)
        self.assertIn("USERPROFILE=" + os.environ["USERPROFILE"], result.stdout)

    def test_free_limit_fallback_environment_is_explicit_and_validated(self):
        ini = self.pkg / "portable.ini"
        original = ini.read_text(encoding="utf-8")
        try:
            ini.write_text(original + "\nFREE_LIMIT_FALLBACK=1\nFREE_LIMIT_FALLBACK_PROVIDER=groq\n"
                           "FREE_LIMIT_FALLBACK_MODEL=allam-2-7b\nGROQ_API_KEY=test-groq-key\n", encoding="utf-8")
            result = self.run_launcher("--cli", extra_env={"OPENROUTER_API_KEY": "inherited-key"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OPENCODE_FREE_LIMIT_FALLBACK=1", result.stdout)
            self.assertIn("OPENCODE_FREE_LIMIT_FALLBACK_PROVIDER=groq", result.stdout)
            self.assertIn("OPENCODE_FREE_LIMIT_FALLBACK_MODEL=allam-2-7b", result.stdout)
            self.assertIn("GROQ_API_KEY=test-groq-key", result.stdout)
            self.assertIn("OPENROUTER_API_KEY=inherited-key", result.stdout)
            ini.write_text(original + "\nFREE_LIMIT_FALLBACK=maybe\n", encoding="utf-8")
            result = self.run_launcher("--cli")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("FREE_LIMIT_FALLBACK must be 0 or 1", result.stderr)
        finally:
            ini.write_text(original, encoding="utf-8")

    def test_default_config_created_once_and_never_overwritten(self):
        config_dir = self.pkg / "config" / "opencode"
        config_json = config_dir / "opencode.json"
        config_jsonc = config_dir / "opencode.jsonc"
        for path in (config_json, config_jsonc):
            path.unlink(missing_ok=True)
        try:
            # Fresh portable copy: launching creates the portable analogue of
            # ~/.config/opencode/opencode.json with an empty default config.
            result = self.run_launcher("--cli", "two words")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(config_json.is_file())
            self.assertEqual(config_json.read_text(encoding="utf-8").strip(), "{}")
            # An existing config is the user's: never overwritten by later launches.
            config_json.write_text('{"custom":true}\n', encoding="utf-8")
            result = self.run_launcher("--cli", "two words")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(config_json.read_text(encoding="utf-8"), '{"custom":true}\n')
            # An existing opencode.jsonc also counts as the config: no .json is created.
            config_json.unlink()
            config_jsonc.write_text('{"jsonc":true}\n', encoding="utf-8")
            result = self.run_launcher("--cli", "two words")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(config_json.exists())
            self.assertEqual(config_jsonc.read_text(encoding="utf-8"), '{"jsonc":true}\n')
        finally:
            for path in (config_json, config_jsonc):
                path.unlink(missing_ok=True)

    def test_empty_quotes_and_trailing_backslashes(self):
        values = ["", 'embedded"quote', "C:\\folder with spaces\\", "literal&value", "trailing\\"]
        result = self.run_launcher("--cli", *values)
        self.assertEqual(result.returncode, 0, result.stderr)
        for i, value in enumerate(values):
            self.assertIn(f"ARG[{i}]=<{value}>", result.stdout)

    def test_real_exit_code_and_explicit_serve(self):
        self.assertEqual(self.run_launcher("--desktop", exit_code=37).returncode, 37)
        result = self.run_launcher("--serve")
        for i, value in enumerate(["serve", "--hostname", "127.0.0.1", "--port", "0"]):
            self.assertIn(f"ARG[{i}]=<{value}>", result.stdout)

    def test_help_portable_documents_update_switches(self):
        result = self.run_launcher("--help-portable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--update", result.stdout)
        self.assertIn("--no-update", result.stdout)
        self.assertNotIn("ARG[", result.stdout)

    def test_no_update_switch_is_consumed_and_skips_the_check(self):
        result = self.run_launcher("--no-update", "--cli", "two words")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OPENCODE_PORTABLE_NO_AUTOUPDATE=1", result.stdout)
        self.assertIn("ARG[0]=<two words>", result.stdout)
        self.assertNotIn("<--no-update>", result.stdout)
        self.assertNotIn("<--cli>", result.stdout)

    def test_update_switch_is_consumed_and_failure_still_launches(self):
        # Point the updater at a repository that cannot have a release: the
        # explicit check must fail soft (warning only) and start the stub
        # with --update removed from the application arguments.
        result = self.run_launcher(
            "--update", "--cli", "two words",
            extra_env={"OPENCODE_PORTABLE_UPDATE_REPO": "nobody/opencode-portable-nonexistent-repo"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ARG[0]=<two words>", result.stdout)
        self.assertNotIn("<--update>", result.stdout)
        self.assertNotIn("<--cli>", result.stdout)

    def test_ini_proxy_exported_to_app_environment(self):
        ini_path = self.pkg / "portable.ini"
        original = ini_path.read_text(encoding="utf-8")
        try:
            ini_path.write_text(original + "\nPROXY=http://127.0.0.1:7890\nNO_PROXY=example.internal\n", encoding="utf-8")
            result = self.run_launcher("--cli", "probe")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("HTTPS_PROXY=http://127.0.0.1:7890", result.stdout)
            self.assertIn("HTTP_PROXY=http://127.0.0.1:7890", result.stdout)
            self.assertIn("NO_PROXY=example.internal,localhost,127.0.0.1,::1", result.stdout)
            self.assertIn("ALL_PROXY=http://127.0.0.1:7890", result.stdout)
        finally:
            ini_path.write_text(original, encoding="utf-8")

    def test_invalid_ini_proxy_warns_and_leaves_environment_untouched(self):
        ini_path = self.pkg / "portable.ini"
        original = ini_path.read_text(encoding="utf-8")
        try:
            ini_path.write_text(original + "\nPROXY=not-a-url\n", encoding="utf-8")
            result = self.run_launcher("--cli", "probe", extra_env={"HTTPS_PROXY": "http://shell-proxy:1234"})
            self.assertEqual(result.returncode, 0, result.stderr)
            # Write-Warning renders on the host UI (stdout under -File), not stderr.
            self.assertIn("not a supported proxy URL", result.stdout + result.stderr)
            self.assertIn("HTTPS_PROXY=http://shell-proxy:1234", result.stdout)
        finally:
            ini_path.write_text(original, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
