"""Static contract for the launcher self-updater and the release automation.

The PowerShell behaviour itself is covered on Windows by
tests/test_windows_launcher.py; these checks pin the cross-file contract
(builder -> package -> launcher -> updater -> release workflow) on any OS.
"""
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent


def read(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


class PortableUpdaterTests(unittest.TestCase):
    def test_updater_checks_this_repo_latest_release_and_verifies_download(self):
        script = read("portable/update.ps1")
        self.assertIn("api.github.com/repos/$Repository/releases/latest", script)
        self.assertIn("'Masortim/opencode'", script)
        self.assertIn("OPENCODE_PORTABLE_NO_AUTOUPDATE", script)
        self.assertIn("AUTOUPDATE", script)
        self.assertIn("UPDATE_CHECK_INTERVAL_HOURS", script)
        self.assertIn("Get-FileHash", script)
        self.assertIn("ZipDigest", script)
        self.assertIn("Expand-Archive", script)
        # Program files are swapped generically, user data + portable.ini preserved.
        for preserved in ("'data'", "'config'", "'cache'", "'state'", "'desktop'", "'session'", "'tmp'", "'workspace'", "'portable.ini'"):
            self.assertIn(preserved, script)
        self.assertIn("rolled back", script)
        self.assertIn("opencode-portable-windows-x64.zip.sha256", script)
        # Same-version rebuilds (newer release run/attempt) also count as updates.
        self.assertIn("BuildRun", script)
        self.assertIn("BuildAttempt", script)
        self.assertIn("LocalBuildRun", script)
        # Local (unnumbered) builds must not be replaced by an older published
        # release of the same upstream version.
        self.assertIn("$LocalBuildRun -gt 0", script)

    def test_launcher_consumes_update_switches_before_app_args(self):
        script = read("portable/run.ps1")
        for switch in ("'--update'", "'--no-update'", "'--help-portable'"):
            self.assertIn(switch, script)
        self.assertIn("Invoke-PortableAutoUpdate", script)
        self.assertIn("update.ps1", script)
        # Upstream in-app autoupdate stays off; the launcher updater replaces it.
        self.assertIn("$env:OPENCODE_DISABLE_AUTOUPDATE = '1'", script)
        # Rune desktop (>= v2.6.7) roots all of its writes at RUNE_DIRS_ROOT.
        self.assertIn('$env:RUNE_DIRS_ROOT = "$Root\\desktop"', script)
        # A relaunch must not loop into another check.
        self.assertIn("'--no-update'", script)

    def test_portable_ini_defaults_to_autoupdate_from_this_repo(self):
        ini = read("portable/portable.ini")
        self.assertRegex(ini, r"(?m)^AUTOUPDATE=1$")
        self.assertRegex(ini, r"(?m)^UPDATE_REPO=Masortim/opencode$")
        self.assertRegex(ini, r"(?m)^UPDATE_CHECK_INTERVAL_HOURS=24$")

    def test_updater_retries_transient_network_failures_with_backoff(self):
        script = read("portable/update.ps1")
        self.assertIn("function Invoke-PortableWithRetry", script)
        self.assertIn("[int]$MaxAttempts = 4", script)
        self.assertIn("Start-Sleep -Seconds $Delay", script)
        # Both the release lookup and the downloads go through the retry helper,
        # and downloads land in place only from a completed .part file.
        self.assertIn("Checking the latest portable release", script)
        self.assertIn("Downloading opencode-portable-windows-x64.zip\"", script)
        self.assertIn('"$ZipPath.part"', script)
        self.assertIn('"$ShaPath.part"', script)
        self.assertIn("Move-Item -LiteralPath $ZipPart -Destination $ZipPath -Force", script)

    def test_portable_ini_ships_empty_proxy_setting(self):
        ini = read("portable/portable.ini")
        self.assertRegex(ini, r"(?m)^PROXY=$")
        self.assertRegex(ini, r"(?m)^NO_PROXY=$")

    def test_launcher_exports_ini_proxy_to_app_environment(self):
        script = read("portable/run.ps1")
        self.assertIn(r"^\s*PROXY\s*=", script)
        self.assertIn(r"^\s*NO_PROXY\s*=", script)
        self.assertIn("^(https?|socks4|socks5)://\\S+$", script)
        self.assertIn("$env:HTTPS_PROXY = $Proxy", script)
        self.assertIn("$env:HTTP_PROXY = $Proxy", script)
        self.assertIn("$env:NO_PROXY = $NoProxyList", script)
        self.assertIn("$env:ALL_PROXY = $Proxy", script)
        self.assertIn("$env:all_proxy = $Proxy", script)
        self.assertIn("$env:https_proxy = $Proxy", script)
        self.assertIn("'localhost', '127.0.0.1', '::1'", script)
        self.assertIn("not a supported proxy URL", script)
        # An empty PROXY must leave inherited proxy environment untouched.
        self.assertNotIn("$env:HTTPS_PROXY = ''", script)

    def test_updater_applies_ini_proxy_to_its_downloads(self):
        script = read("portable/update.ps1")
        self.assertIn("function Set-PortableUpdaterProxy", script)
        self.assertIn("Get-PortableIniValue -Root $Root -Name 'PROXY'", script)
        self.assertIn("DefaultWebProxy", script)
        self.assertIn("^https?://\\S+$", script)
        self.assertIn("Set-PortableUpdaterProxy -Root $Root", script)

    def test_updater_proxy_route_has_redirect_api_direct_fallback_chain(self):
        script = read("portable/update.ps1")
        # Latest-release lookup: github.com redirect first (not subject to the
        # per-IP GitHub API rate limit that shared proxy IPs exhaust -> 403),
        # API only as fallback, then the same lookups directly without proxy.
        self.assertIn("function Get-PortableLatestReleaseViaRedirect", script)
        self.assertIn("https://github.com/$Repository/releases/latest", script)
        self.assertIn("$Request.AllowAutoRedirect = $false", script)
        self.assertIn("/releases/tag/([^/?#]+)", script)
        self.assertIn("releases/download/$Tag", script)
        self.assertIn("function Get-PortableLatestReleaseViaApi", script)
        self.assertIn("function Disable-PortableUpdaterProxy", script)
        self.assertIn("retrying without the proxy", script)
        self.assertIn("Invoke-PortableDownload -Url $Latest.ZipUrl", script)
        self.assertIn("function Invoke-PortableDownload", script)
        # Permanent HTTP errors (403/404/407) fail fast with the response body
        # instead of being retried four times; proxy credentials and the
        # NO_PROXY bypass list are honoured, endpoint logged credential-free.
        self.assertIn("not retrying a permanent HTTP error", script)
        self.assertIn("Get-PortableHttpErrorDetail", script)
        self.assertIn("NetworkCredential", script)
        self.assertIn("BypassList", script)
        self.assertIn("Using proxy ", script)
        self.assertIn("$ProxyAddress.Scheme", script)

    def test_launcher_does_not_inject_node_options(self):
        # Regression guard: packaged Electron ignores most NODE_OPTIONs and logs
        # "Most NODE_OPTIONs are not supported in packaged apps" on every start
        # (electron/shell/common/node_bindings.cc), so the launcher must never
        # set NODE_OPTIONS itself; a user-supplied value stays untouched.
        script = read("portable/run.ps1")
        self.assertNotIn("$env:NODE_OPTIONS =", script)
        self.assertNotIn("dns-result-order=ipv4first", script)
        self.assertIn("Most NODE_OPTIONs", script)

    def test_launcher_creates_default_opencode_config_without_overwriting(self):
        script = read("portable/run.ps1")
        # Upstream writes no config file on a plain launch; the launcher creates
        # the portable analogue of ~/.config/opencode/opencode.json instead.
        self.assertIn("opencode.json", script)
        self.assertIn("opencode.jsonc", script)
        self.assertIn("OPENCODE_CONFIG_DIR", script)
        self.assertIn("WriteAllText", script)

    def test_update_bat_delegates_to_update_ps1(self):
        batch = read("portable/update.bat")
        self.assertIn('"%~dp0update.ps1"', batch)
        self.assertIn("exit /b %ERRORLEVEL%", batch)

    def test_builder_ships_updater_and_declares_it_in_build_json_source(self):
        builder = read("packaging/build-portable.py")
        self.assertIn('"update.bat", "update.ps1"', builder)
        self.assertIn('PORTABLE_RELEASE_REPOSITORY = "Masortim/opencode"', builder)
        self.assertIn('"autoupdate": {"enabled": True', builder)
        self.assertIn("GITHUB_RUN_NUMBER", builder)

    def test_release_notes_describe_launcher_autoupdate_not_disabled_updates(self):
        notes = read("scripts/release-portable.py")
        self.assertIn("run.bat --update", notes)
        self.assertIn("AUTOUPDATE=0", notes)
        self.assertNotIn("Automatic executable updates and `opencode:` system protocol registration are disabled.", notes)

    def test_scheduled_workflow_tracks_official_releases_and_dispatches_build(self):
        workflow = read(".github/workflows/auto-update.yml")
        self.assertRegex(workflow, r"(?m)^\s+- cron:")
        self.assertIn("python scripts/check-upstream.py --apply", workflow)
        self.assertIn("gh workflow run build-portable.yml --ref main", workflow)
        self.assertIn("git push origin HEAD:main", workflow)
        self.assertIn("contents: write", workflow)
        # The checker defaults to the official repository, not this fork.
        checker = read("scripts/check-upstream.py")
        self.assertIn('UPSTREAM_REPO = "anomalyco/opencode"', checker)

    def test_verify_requires_updater_and_disables_it_for_smoke_tests(self):
        verify = read("scripts/verify-portable.py")
        self.assertIn('"update.ps1"', verify)
        self.assertIn('OPENCODE_PORTABLE_NO_AUTOUPDATE="1"', verify)
        self.assertIn("must default to AUTOUPDATE=1", verify)

    def test_lock_and_version_stay_in_sync(self):
        version = read("VERSION").strip()
        lock = json.loads(read("packaging/upstream-lock.json"))
        self.assertEqual(lock["version"], version)
        self.assertEqual(lock["repository"], "anomalyco/opencode")
        self.assertTrue(re.fullmatch(r"v\d+\.\d+\.\d+", version))


if __name__ == "__main__":
    unittest.main()
