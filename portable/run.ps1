# OpenCode Portable Windows launcher. PowerShell is built into Windows; no Node/Python needed.
$ErrorActionPreference = 'Stop'
$AppArgs = @($args)
try {
    $Root = $PSScriptRoot
    $Mode = if (Test-Path -LiteralPath "$Root\portable.kind") { (Get-Content -LiteralPath "$Root\portable.kind" -Raw).Trim() } else { 'desktop' }
    $CliOnly = '0'
    if (Test-Path -LiteralPath "$Root\portable.ini") {
        foreach ($Line in Get-Content -LiteralPath "$Root\portable.ini") {
            if ($Line -match '^\s*CLI_ONLY\s*=\s*(.*?)\s*$') { $CliOnly = $Matches[1] }
        }
    }
    if ($CliOnly -notin @('0', '1')) { throw 'CLI_ONLY must be 0 or 1' }
    if ($CliOnly -eq '1') { $Mode = 'cli' }
    if ($AppArgs.Count -gt 0) {
        switch ($AppArgs[0]) {
            '--cli'     { $Mode = 'cli'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--serve'   { $Mode = 'web'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--desktop' { $Mode = 'desktop'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--free-settings' { $Mode = 'settings'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--free-status' { $Mode = 'status'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--free-stop' { $Mode = 'stop'; $AppArgs = @($AppArgs | Select-Object -Skip 1) }
            '--help-portable' { Write-Output 'Usage: run.bat [--desktop | --cli | --serve | --free-settings | --free-status | --free-stop] [arguments...]'; exit 0 }
        }
    }
    if ($Mode -notin @('desktop', 'cli', 'web', 'settings', 'status', 'stop')) { throw 'Invalid portable.kind' }
    foreach ($Directory in @('data', 'config', 'cache', 'state', 'desktop', 'session', 'tmp', 'workspace')) {
        [void][IO.Directory]::CreateDirectory((Join-Path $Root $Directory))
    }
    $env:XDG_DATA_HOME = "$Root\data"
    $env:XDG_CONFIG_HOME = "$Root\config"
    $env:XDG_CACHE_HOME = "$Root\cache"
    $env:XDG_STATE_HOME = "$Root\state"
    $env:OPENCODE_DESKTOP_TEST_ROOT = $Root
    $env:TMP = "$Root\tmp"
    $env:TEMP = "$Root\tmp"
    $env:TMPDIR = "$Root\tmp"
    $env:APPDATA = "$Root\config"
    $env:LOCALAPPDATA = "$Root\config\Local"
    [void][IO.Directory]::CreateDirectory($env:LOCALAPPDATA)
    $env:OPENCODE_DISABLE_AUTOUPDATE = '1'
    $env:OPENCODE_PORTABLE_TMP = "$Root\tmp"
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
    $UseRouter = Test-Path -LiteralPath "$Root\free-router.path"
    if ($Mode -in @('settings', 'status', 'stop')) {
        if (-not $UseRouter) { throw 'This legacy package has no Auto Free helper; download a current release' }
    } elseif ($Mode -eq 'desktop') {
        if (-not (Test-Path -LiteralPath "$Root\desktop.path")) { throw 'No Electron desktop bundled; build --source github or use --serve explicitly.' }
        $Executable = Read-AppPath 'desktop.path'
    } else {
        $Executable = Read-AppPath 'cli.path'
        if ($Mode -eq 'web') {
            $Port = if ($env:OPENCODE_PORT) { $env:OPENCODE_PORT } else { '0' }
            if ($Port -notmatch '^\d{1,5}$' -or [int]$Port -gt 65535) { throw 'OPENCODE_PORT must be 0..65535' }
            Write-Output 'Browser-only mode. Open the printed local URL (username: opencode; password printed by server). Ctrl+C stops it.'
            if (-not $UseRouter) { $AppArgs = @('serve', '--hostname', '127.0.0.1', '--port', $Port) + $AppArgs }
        }
    }
    if ($UseRouter) {
        $Executable = Read-AppPath 'free-router.path'
        $AppArgs = @($Root, $Mode) + $AppArgs
    }
    # Windows PowerShell 5's native-call marshaller drops empty arguments and embedded quotes.
    # Use the documented CommandLineToArgvW escaping rules, without cmd.exe or shell evaluation.
    function Quote-NativeArgument([string]$Value) {
        $Escaped = [regex]::Replace($Value, '(\\*)"', '${1}${1}\"')
        $Escaped = [regex]::Replace($Escaped, '(\\+)$', '${1}${1}')
        return '"' + $Escaped + '"'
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
