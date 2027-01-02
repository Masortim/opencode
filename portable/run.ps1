# OpenCode Portable Windows launcher. PowerShell is built into Windows; no Node/Python needed.
# Before starting the app it checks (throttled, see portable.ini) for a newer portable
# release and updates the program files in place when one exists; see update.ps1.
$ErrorActionPreference = 'Stop'
$AppArgs = @($args)
try {
    $Root = $PSScriptRoot
    $Mode = 'desktop'
    $CliOnly = '0'
    $Proxy = ''
    $NoProxy = ''
    $Fallback = '1'
    $FallbackProvider = 'openrouter'
    $FallbackModel = 'openrouter/free'
    $OpenRouterKey = ''
    $GroqKey = ''
    if (Test-Path -LiteralPath "$Root\portable.ini") {
        foreach ($Line in Get-Content -LiteralPath "$Root\portable.ini") {
            if ($Line -match '^\s*CLI_ONLY\s*=\s*(.*?)\s*$') { $CliOnly = $Matches[1] }
            if ($Line -match '^\s*PROXY\s*=\s*(.*?)\s*$') { $Proxy = $Matches[1] }
            if ($Line -match '^\s*NO_PROXY\s*=\s*(.*?)\s*$') { $NoProxy = $Matches[1] }
            if ($Line -match '^\s*FREE_LIMIT_FALLBACK\s*=\s*(.*?)\s*$') { $Fallback = $Matches[1] }
            if ($Line -match '^\s*FREE_LIMIT_FALLBACK_PROVIDER\s*=\s*(.*?)\s*$') { $FallbackProvider = $Matches[1] }
            if ($Line -match '^\s*FREE_LIMIT_FALLBACK_MODEL\s*=\s*(.*?)\s*$') { $FallbackModel = $Matches[1] }
            if ($Line -match '^\s*OPENROUTER_API_KEY\s*=\s*(.*?)\s*$') { $OpenRouterKey = $Matches[1] }
            if ($Line -match '^\s*GROQ_API_KEY\s*=\s*(.*?)\s*$') { $GroqKey = $Matches[1] }
        }
    }
    if ($Proxy.Length -ge 2 -and $Proxy.StartsWith('"') -and $Proxy.EndsWith('"')) { $Proxy = $Proxy.Substring(1, $Proxy.Length - 2) }
    if ($NoProxy.Length -ge 2 -and $NoProxy.StartsWith('"') -and $NoProxy.EndsWith('"')) { $NoProxy = $NoProxy.Substring(1, $NoProxy.Length - 2) }
    if ($CliOnly -notin @('0', '1')) { throw 'CLI_ONLY must be 0 or 1' }
    if ($Fallback -notin @('0', '1')) { throw 'FREE_LIMIT_FALLBACK must be 0 or 1' }
    if ($FallbackProvider -notin @('openrouter', 'groq')) { throw 'FREE_LIMIT_FALLBACK_PROVIDER must be openrouter or groq' }
    if ([string]::IsNullOrWhiteSpace($FallbackModel) -or $FallbackModel -match '\s' -or $FallbackModel.Contains('#')) {
        throw 'FREE_LIMIT_FALLBACK_MODEL must be one non-empty exact catalog model ID without whitespace or #'
    }
    if ($CliOnly -eq '1') { $Mode = 'cli' }
    $ForceUpdate = $false
    $NoUpdate = $false
    # Consume leading portable-only switches; stop at the first application argument
    # (e.g. "--cli --version" or "--cli debug paths" keep their remaining arguments).
    $ParsingPortable = $true
    while ($ParsingPortable -and $AppArgs.Count -gt 0) {
        $First = $AppArgs[0]
        if ($First -eq '--cli') {
            $Mode = 'cli'; $AppArgs = @($AppArgs | Select-Object -Skip 1)
        } elseif ($First -eq '--serve') {
            $Mode = 'web'; $AppArgs = @($AppArgs | Select-Object -Skip 1)
        } elseif ($First -eq '--desktop') {
            $Mode = 'desktop'; $AppArgs = @($AppArgs | Select-Object -Skip 1)
        } elseif ($First -eq '--update') {
            $ForceUpdate = $true; $NoUpdate = $false; $AppArgs = @($AppArgs | Select-Object -Skip 1)
        } elseif ($First -eq '--no-update') {
            $NoUpdate = $true; $ForceUpdate = $false; $AppArgs = @($AppArgs | Select-Object -Skip 1)
        } elseif ($First -eq '--help-portable') {
            Write-Output 'Usage: run.bat [--desktop | --cli | --serve] [--update | --no-update] [application arguments...]'
            Write-Output '  --update     Check now for a newer portable release, update in place, then start'
            Write-Output '  --no-update  Skip the portable self-update check for this launch'
            exit 0
        } elseif ($First -eq '--') {
            $AppArgs = @($AppArgs | Select-Object -Skip 1); $ParsingPortable = $false
        } else {
            $ParsingPortable = $false
        }
    }
    if ($Mode -notin @('desktop', 'cli', 'web')) { throw 'Invalid portable mode' }
    foreach ($Directory in @('data', 'config', 'cache', 'state', 'desktop', 'session', 'tmp', 'workspace')) {
        [void][IO.Directory]::CreateDirectory((Join-Path $Root $Directory))
    }
    $env:XDG_DATA_HOME = "$Root\data"
    $env:XDG_CONFIG_HOME = "$Root\config"
    $env:XDG_CACHE_HOME = "$Root\cache"
    $env:XDG_STATE_HOME = "$Root\state"
    $env:OPENCODE_DESKTOP_TEST_ROOT = $Root
    # Upstream >= v2.6.7 desktop is the native Rune shell: RUNE_DIRS_ROOT moves
    # every folder it writes (profile, CLI staging, browser engine) under one
    # root - point it at the preserved portable desktop/ directory.
    $env:RUNE_DIRS_ROOT = "$Root\desktop"
    $env:TMP = "$Root\tmp"
    $env:TEMP = "$Root\tmp"
    $env:TMPDIR = "$Root\tmp"
    $env:APPDATA = "$Root\config"
    $env:LOCALAPPDATA = "$Root\config\Local"
    [void][IO.Directory]::CreateDirectory($env:LOCALAPPDATA)
    # The app's own (upstream) auto-updater stays off; update.ps1 updates the whole
    # portable package from this repository's releases instead.
    $env:OPENCODE_DISABLE_AUTOUPDATE = '1'
    # Optional proxy for provider connections (portable.ini PROXY=/NO_PROXY=).
    # The Bun-based app honours HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY for
    # its fetch calls - directly in CLI mode, and in desktop mode through the
    # sidecar, which inherits this process' environment - so a proxy
    # prescribed in portable.ini applies to every provider connection (both
    # spellings are set: some HTTP stacks read only the lowercase names).
    # Empty PROXY leaves any inherited proxy environment untouched.
    if ($Proxy -match '^(https?|socks4|socks5)://\S+$') {
        $env:HTTPS_PROXY = $Proxy
        $env:HTTP_PROXY = $Proxy
        $env:ALL_PROXY = $Proxy
        $env:https_proxy = $Proxy
        $env:http_proxy = $Proxy
        $env:all_proxy = $Proxy
        $NoProxyList = ((@($NoProxy -split ',') + @('localhost', '127.0.0.1', '::1')) | ForEach-Object { $_.Trim() } | Where-Object { $_ } | Select-Object -Unique) -join ','
        $env:NO_PROXY = $NoProxyList
        $env:no_proxy = $NoProxyList
    } elseif ($Proxy) {
        Write-Warning "portable.ini PROXY is not a supported proxy URL (expected http://, https://, socks4:// or socks5:// followed by host[:port]); ignoring it"
    }
    # Deliberately do NOT inject NODE_OPTIONS here (e.g. --dns-result-order):
    # packaged Electron ignores most Node options and logs "Most NODE_OPTIONs
    # are not supported in packaged apps" (electron/shell/common/
    # node_bindings.cc) on every start, and the bundled Bun CLI does not honour
    # them either - such a workaround would be pure startup noise, confirmed in
    # practice. A user-supplied NODE_OPTIONS from the outer environment is left
    # untouched. The portable layer's ECONNRESET mitigation for its own network
    # operations lives in update.ps1 retries; see README "Сетевые сбои (ECONNRESET)".
    # Free-limit recovery is opt-in through portable.ini. Keep the selection in
    # explicit environment variables so both the CLI and the desktop sidecar
    # inherit exactly the same settings. Non-empty ini keys override inherited
    # provider keys; blank keys leave an explicitly exported Windows key intact.
    $env:OPENCODE_FREE_LIMIT_FALLBACK = $Fallback
    $env:OPENCODE_FREE_LIMIT_FALLBACK_PROVIDER = $FallbackProvider
    $env:OPENCODE_FREE_LIMIT_FALLBACK_MODEL = $FallbackModel
    if ($OpenRouterKey.Length -gt 0) { $env:OPENROUTER_API_KEY = $OpenRouterKey }
    if ($GroqKey.Length -gt 0) { $env:GROQ_API_KEY = $GroqKey }

    Remove-Item Env:OPENCODE_TEST_ONBOARDING, Env:OPENCODE_DESKTOP_USER_DATA -ErrorAction SilentlyContinue

    function Read-AppPath([string]$Name) {
        $File = Join-Path $Root $Name
        if (-not (Test-Path -LiteralPath $File)) { throw "Missing $Name; build the portable package first" }
        $Relative = (Get-Content -LiteralPath $File -Raw).Trim().Replace('/', '\')
        if (-not $Relative.StartsWith('bin\') -or $Relative.Split('\') -contains '..' -or $Relative.Contains(':')) {
            throw "Invalid path in $Name"
        }
        $Executable = Join-Path $Root $Relative
        if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) { throw "Executable missing: $Relative" }
        return $Executable
    }
    # Windows PowerShell 5's native-call marshaller drops empty arguments and embedded quotes.
    # Use the documented CommandLineToArgvW escaping rules, without cmd.exe or shell evaluation.
    function Quote-NativeArgument([string]$Value) {
        $Escaped = [regex]::Replace($Value, '(\\*)"', '${1}${1}\"')
        $Escaped = [regex]::Replace($Escaped, '(\\+)$', '${1}${1}')
        return '"' + $Escaped + '"'
    }

    # Portable self-update, before the executables are resolved. Background checks run
    # for interactive launches only (desktop, or bare "--cli" TUI): scripted CLI calls
    # with arguments and "--serve" start the current build immediately. "--update"
    # forces a check now; "--no-update" and OPENCODE_PORTABLE_NO_AUTOUPDATE=1 skip it;
    # portable.ini AUTOUPDATE=0 disables background checks (handled inside update.ps1).
    $ShouldUpdate = $false
    if ($ForceUpdate) {
        $ShouldUpdate = $true
    } elseif (-not $NoUpdate) {
        if ($Mode -eq 'desktop') { $ShouldUpdate = $true }
        elseif ($Mode -eq 'cli' -and $AppArgs.Count -eq 0) { $ShouldUpdate = $true }
    }
    if ($ShouldUpdate) {
        $UpdateScript = Join-Path $Root 'update.ps1'
        if (Test-Path -LiteralPath $UpdateScript -PathType Leaf) {
            . $UpdateScript
            $UpdateResult = Invoke-PortableAutoUpdate -Root $Root -Explicit:$ForceUpdate
            if ($UpdateResult.Updated) {
                # Program files (including this launcher) were replaced; relaunch the
                # new launcher instead of continuing with the old in-memory script.
                Write-Host "[portable-update] Relaunching updated portable OpenCode $($UpdateResult.LatestVersion)..."
                $RelaunchArgs = @()
                if ($Mode -eq 'cli') { $RelaunchArgs += '--cli' }
                elseif ($Mode -eq 'web') { $RelaunchArgs += '--serve' }
                else { $RelaunchArgs += '--desktop' }
                $RelaunchArgs += '--no-update'
                $RelaunchArgs += $AppArgs
                $PowerShellExe = $null
                try { $PowerShellExe = (Get-Process -Id $PID).Path } catch { $PowerShellExe = $null }
                if (-not $PowerShellExe) {
                    $PowerShellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
                }
                $RelaunchInfo = New-Object System.Diagnostics.ProcessStartInfo
                $RelaunchInfo.FileName = $PowerShellExe
                $RelaunchInfo.UseShellExecute = $false
                $RelaunchInfo.WorkingDirectory = (Get-Location).ProviderPath
                $RelaunchInfo.Arguments = (@('-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $Root 'run.ps1')) + $RelaunchArgs | ForEach-Object { Quote-NativeArgument $_ }) -join ' '
                $PreviousNoAutoUpdate = $env:OPENCODE_PORTABLE_NO_AUTOUPDATE
                $env:OPENCODE_PORTABLE_NO_AUTOUPDATE = '1'
                $RelaunchProcess = [System.Diagnostics.Process]::Start($RelaunchInfo)
                try {
                    $RelaunchProcess.WaitForExit()
                    $RelaunchCode = $RelaunchProcess.ExitCode
                } finally {
                    $RelaunchProcess.Dispose()
                    if ($null -eq $PreviousNoAutoUpdate) {
                        Remove-Item Env:OPENCODE_PORTABLE_NO_AUTOUPDATE -ErrorAction SilentlyContinue
                    } else {
                        $env:OPENCODE_PORTABLE_NO_AUTOUPDATE = $PreviousNoAutoUpdate
                    }
                }
                exit $RelaunchCode
            }
        } else {
            [Console]::Error.WriteLine('OpenCode Portable: update.ps1 missing; skipping self-update check.')
        }
    }

    # OpenCode only writes its global config file when a setting changes (and then
    # defaults to opencode.jsonc), so a fresh copy has no config file to find or
    # edit after launch. Create the portable analogue of
    # ~/.config/opencode/opencode.json (XDG_CONFIG_HOME is <root>\config above;
    # OPENCODE_CONFIG_DIR, when set, is where upstream looks instead) with an empty
    # default config - but never overwrite an existing one: an existing
    # opencode.jsonc is the user's config too, and upstream prefers it when writing.
    try {
        $GlobalConfigDir = $env:OPENCODE_CONFIG_DIR
        if ([string]::IsNullOrWhiteSpace($GlobalConfigDir)) {
            $GlobalConfigDir = Join-Path (Join-Path $Root 'config') 'opencode'
        }
        $GlobalConfigJson = Join-Path $GlobalConfigDir 'opencode.json'
        $GlobalConfigJsonc = Join-Path $GlobalConfigDir 'opencode.jsonc'
        if (-not (Test-Path -LiteralPath $GlobalConfigJson) -and -not (Test-Path -LiteralPath $GlobalConfigJsonc)) {
            [void][IO.Directory]::CreateDirectory($GlobalConfigDir)
            [IO.File]::WriteAllText($GlobalConfigJson, "{}`n", [System.Text.UTF8Encoding]::new($false))
        }
    } catch {
        [Console]::Error.WriteLine("OpenCode Portable: warning: could not create the default config file: $($_.Exception.Message)")
    }

    if ($Mode -eq 'desktop') {
        if (-not (Test-Path -LiteralPath "$Root\desktop.path")) { throw 'No Electron desktop bundled; rebuild this Windows package.' }
        $Executable = Read-AppPath 'desktop.path'
    } else {
        $Executable = Read-AppPath 'cli.path'
        if ($Mode -eq 'web') {
            $Port = if ($env:OPENCODE_PORT) { $env:OPENCODE_PORT } else { '0' }
            if ($Port -notmatch '^\d{1,5}$' -or [int]$Port -gt 65535) { throw 'OPENCODE_PORT must be 0..65535' }
            Write-Output 'Local server mode. Open the printed URL (username: opencode; password printed by server). Ctrl+C stops it.'
            $AppArgs = @('serve', '--hostname', '127.0.0.1', '--port', $Port) + $AppArgs
        }
    }
    $Info = New-Object System.Diagnostics.ProcessStartInfo
    $Info.FileName = $Executable
    $Info.UseShellExecute = $false
    $Info.WorkingDirectory = (Get-Location).ProviderPath
    $Info.Arguments = (@($AppArgs | ForEach-Object { Quote-NativeArgument $_ })) -join ' '
    $Process = [System.Diagnostics.Process]::Start($Info)
    try {
        $Process.WaitForExit()
        $Code = $Process.ExitCode
    } finally {
        $Process.Dispose()
    }
    exit $Code
} catch {
    [Console]::Error.WriteLine("OpenCode Portable: $($_.Exception.Message)")
    exit 1
}
