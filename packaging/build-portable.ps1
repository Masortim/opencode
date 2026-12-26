# Windows x64 build entrypoint. Runs the upstream Rune setup silently into a
# scratch folder to unpack its payload (never into a real install location).
# Requires Python 3.10+ on a Windows host.
# Release builds first rebuild the CLI binary with packaging/build-cli.py
# and pass it via -CliBinary (see README, ECONNRESET section).
param(
    [string]$Version,
    [string]$Output = "$PSScriptRoot\..\dist",
    [string]$Downloads,
    [switch]$Offline,
    [switch]$NoArchive,
    [string]$CliBinary
)
$ErrorActionPreference = 'Stop'
$BuildArgs = @("$PSScriptRoot\build-portable.py", '--output', $Output)
if ($Version) { $BuildArgs += @('--version', $Version) }
if ($Downloads) { $BuildArgs += @('--downloads', $Downloads) }
if ($Offline) { $BuildArgs += '--offline' }
if ($NoArchive) { $BuildArgs += '--no-archive' }
if ($CliBinary) { $BuildArgs += @('--cli-binary', $CliBinary) }
if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 @BuildArgs
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python @BuildArgs
} else {
    throw 'Python 3.10+ is needed to build, but is not required to run the finished portable app.'
}
exit $LASTEXITCODE
