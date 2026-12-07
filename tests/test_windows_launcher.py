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
        for name in ("run.bat", "run.ps1", "portable.ini"):
            shutil.copy2(ROOT / "portable" / name, cls.pkg / name)
        (cls.pkg / "portable.kind").write_text("desktop\n", encoding="ascii")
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
    foreach(string key in new string[] {"XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "OPENCODE_DESKTOP_TEST_ROOT", "OPENCODE_DISABLE_AUTOUPDATE", "APPDATA", "LOCALAPPDATA", "USERPROFILE"})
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

    def run_launcher(self, *args, exit_code=0, batch=False):
        command = [str(self.pkg / "run.bat")] if batch else [
            "powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.pkg / "run.ps1")]
        return subprocess.run(command + list(args), cwd=self.cwd, env=dict(os.environ, STUB_EXIT=str(exit_code)),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)

    def test_environment_and_batch_cli_argument_is_consumed(self):
        result = self.run_launcher("--cli", "two words", "Код !", batch=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for key, directory in (("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"),
                               ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state"), ("APPDATA", "config")):
            self.assertIn(f"{key}={self.pkg / directory}", result.stdout)
        self.assertIn("OPENCODE_DISABLE_AUTOUPDATE=1", result.stdout)
        self.assertIn("ARG[0]=<two words>", result.stdout)
        self.assertIn("ARG[1]=<Код !>", result.stdout)
        self.assertNotIn("<--cli>", result.stdout)
        self.assertIn(f"PWD={self.cwd}", result.stdout)
        self.assertIn("USERPROFILE=" + os.environ["USERPROFILE"], result.stdout)

    def test_empty_quotes_and_trailing_backslashes(self):
        values = ["", 'embedded"quote', "C:\\folder with spaces\\", "literal&value", "trailing\\"]
        result = self.run_launcher("--cli", *values)
        self.assertEqual(result.returncode, 0, result.stderr)
        for i, value in enumerate(values):
            self.assertIn(f"ARG[{i}]=<{value}>", result.stdout)

    def test_free_supervisor_modes_and_arguments(self):
        pointer = self.pkg / "free-router.path"
        pointer.write_text("bin/stub.exe\n", encoding="ascii")
        try:
            result = self.run_launcher("--cli", "two words", "", 'embedded"quote')
            self.assertEqual(result.returncode, 0, result.stderr)
            for i, value in enumerate([str(self.pkg), "cli", "two words", "", 'embedded"quote']):
                self.assertIn(f"ARG[{i}]=<{value}>", result.stdout)
            for flag, mode in (("--free-settings", "settings"), ("--free-status", "status"), ("--free-stop", "stop"), ("--serve", "web")):
                result = self.run_launcher(flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"ARG[1]=<{mode}>", result.stdout)
            self.assertEqual(self.run_launcher("--cli", exit_code=19).returncode, 19)
        finally:
            pointer.unlink()

    def test_real_exit_code_and_explicit_serve(self):
        self.assertEqual(self.run_launcher("--desktop", exit_code=37).returncode, 37)
        result = self.run_launcher("--serve")
        for i, value in enumerate(["serve", "--hostname", "127.0.0.1", "--port", "0"]):
            self.assertIn(f"ARG[{i}]=<{value}>", result.stdout)


if __name__ == "__main__":
    unittest.main()
