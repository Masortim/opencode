# Windows build entrypoint. Never runs the NSIS installer.
# Requires Python 3.10+, Node 22.12+ (`npm ci`) and 7-Zip on the build machine only.
param(
    [ValidateSet('x64', 'arm64')][string]$Arch = 'x64',
    [ValidateSet('github', 'npm')][string]$Source = 'github',
    [string]$Version,
    [string]$Output = "$PSScriptRoot\..\dist",
    [string]$Downloads,
    [string]$SevenZip,
    [switch]$Offline,
    [switch]$NoArchive
)
$ErrorActionPreference = 'Stop'
$BuildArgs = @("$PSScriptRoot\build-portable.py", '--os', 'windows', '--arch', $Arch, '--source', $Source, '--output', $Output)
if ($Version) { $BuildArgs += @('--version', $Version) }
if ($Downloads) { $BuildArgs += @('--downloads', $Downloads) }
if ($SevenZip) { $BuildArgs += @('--seven-zip', $SevenZip) }
if ($Offline) { $BuildArgs += '--offline' }
if ($NoArchive) { $BuildArgs += '--no-archive' }
if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 @BuildArgs
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python @BuildArgs
} else {
    throw 'Python 3.10+ is needed to build, but is not required to run the finished portable app.'
}
exit $LASTEXITCODE
