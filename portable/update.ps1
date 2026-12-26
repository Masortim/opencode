# OpenCode Portable self-updater (Windows PowerShell 5.1 compatible; no Python/Node needed).
#
# Dot-sourced by run.ps1 before the app starts, and runnable standalone via update.bat.
# It checks the latest GitHub Release of this portable repository (UPDATE_REPO in
# portable.ini, default Masortim/opencode) -- those releases are built from the
# official anomalyco/opencode releases -- and, when newer, downloads the portable
# ZIP plus its .sha256 asset, verifies both checksums and the GitHub asset size,
# then replaces ONLY the program files in place. User data directories (data,
# config, cache, state, desktop, session, tmp, workspace) and portable.ini are
# never touched. Any failure leaves the current installation untouched and the
# launcher continues with the existing version.
#
# The upstream Electron/CLI auto-updaters stay disabled (OPENCODE_DISABLE_AUTOUPDATE=1
# in run.ps1 and the app-update.yml feed removed at build time); this script is the
# portable package's own updater.
$ErrorActionPreference = 'Stop'

function Write-PortableUpdateInfo {
    param([string]$Message)
    Write-Host "[portable-update] $Message"
}

function Write-PortableUpdateWarning {
    param([string]$Message)
    [Console]::Error.WriteLine("[portable-update] WARNING: $Message")
}

function Get-PortableIniValue {
    param([string]$Root, [string]$Name, [string]$DefaultValue = '')
    $Path = Join-Path $Root 'portable.ini'
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $DefaultValue }
    # Last match wins, mirroring run.ps1: an appended override line beats the
    # shipped default above it.
    $Found = $null
    foreach ($Line in Get-Content -LiteralPath $Path) {
        $Trimmed = $Line.Trim()
        if ($Trimmed -eq '' -or $Trimmed.StartsWith('#') -or $Trimmed.StartsWith(';')) { continue }
        $Equals = $Trimmed.IndexOf('=')
        if ($Equals -lt 0) { continue }
        if ($Trimmed.Substring(0, $Equals).Trim() -eq $Name) {
            $Found = $Trimmed.Substring($Equals + 1).Trim()
        }
    }
    if ($null -ne $Found) { return $Found }
    return $DefaultValue
}

function Set-PortableUpdaterProxy {
    param([string]$Root)
    # The updater speaks .NET Framework HTTP, which honours only http/https
    # proxies (socks* stays app-only via run.ps1). portable.ini PROXY wins;
    # otherwise an inherited HTTPS_PROXY is used. Anything else keeps the
    # system proxy settings exactly as before. Credentials embedded in the
    # proxy URL (user:pass@host) are honoured, the NO_PROXY list from
    # portable.ini becomes the .NET bypass list, and the log line names the
    # endpoint without ever printing credentials.
    $script:PortableUpdaterProxy = $null
    $script:PortableUpdaterProxyDirect = $false
    $Candidate = Get-PortableIniValue -Root $Root -Name 'PROXY'
    if (-not $Candidate) { $Candidate = $env:HTTPS_PROXY }
    if (-not $Candidate) { return }
    if ($Candidate.Length -ge 2 -and $Candidate.StartsWith('"') -and $Candidate.EndsWith('"')) { $Candidate = $Candidate.Substring(1, $Candidate.Length - 2) }
    if ($Candidate -notmatch '^https?://\S+$') { return }
    try {
        $Uri = [Uri]$Candidate
        $ProxyUser = ''
        $ProxyPassword = ''
        if ($Uri.UserInfo) {
            $Separator = $Uri.UserInfo.IndexOf(':')
            if ($Separator -ge 0) {
                $ProxyUser = [Uri]::UnescapeDataString($Uri.UserInfo.Substring(0, $Separator))
                $ProxyPassword = [Uri]::UnescapeDataString($Uri.UserInfo.Substring($Separator + 1))
            } else {
                $ProxyUser = [Uri]::UnescapeDataString($Uri.UserInfo)
            }
        }
        $ProxyAddress = [UriBuilder]::new($Uri.Scheme, $Uri.Host, $Uri.Port).Uri
        $Proxy = [System.Net.WebProxy]::new($ProxyAddress)
        $Proxy.BypassProxyOnLocal = $true
        if ($ProxyUser) { $Proxy.Credentials = [System.Net.NetworkCredential]::new($ProxyUser, $ProxyPassword) }
        $BypassHosts = @('localhost', '127.0.0.1', '::1')
        $NoProxyText = Get-PortableIniValue -Root $Root -Name 'NO_PROXY'
        if ($NoProxyText) { $BypassHosts += @($NoProxyText -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
        $Proxy.BypassList = @($BypassHosts | Select-Object -Unique | ForEach-Object { [regex]::Escape($_) })
        [System.Net.WebRequest]::DefaultWebProxy = $Proxy
        $script:PortableUpdaterProxy = $Proxy
        Write-PortableUpdateInfo "Using proxy $($ProxyAddress.Scheme)://$($Uri.Host):$($Uri.Port) for update downloads"
    } catch {
        Write-PortableUpdateWarning "The configured proxy could not be applied to the updater ($($_.Exception.Message)); continuing with the system proxy settings"
    }
}

function Disable-PortableUpdaterProxy {
    # Fallback of last resort: an empty WebProxy (no address) makes .NET
    # connect directly. Used only after the configured proxy route failed,
    # and kept for the rest of this updater session.
    if ($null -eq $script:PortableUpdaterProxy -or $script:PortableUpdaterProxyDirect) { return }
    [System.Net.WebRequest]::DefaultWebProxy = [System.Net.WebProxy]::new()
    $script:PortableUpdaterProxyDirect = $true
    Write-PortableUpdateWarning 'The configured proxy failed for update traffic; continuing directly without it for this session. If updates then succeed, the proxy itself is blocking or rate-limiting GitHub - fix or replace PROXY in portable.ini.'
}

function ConvertTo-PortableVersion {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    # Accepts "v2.4.5" (VERSION/upstream) and "portable-v2.4.5-r39-a1" (portable release tags).
    if ($Text -match 'v(\d+)\.(\d+)\.(\d+)') {
        $Major = [int]$Matches[1]; $Minor = [int]$Matches[2]; $Patch = [int]$Matches[3]
        return [pscustomobject]@{
            Version = [Version]::new($Major, $Minor, $Patch)
            Text = "v$Major.$Minor.$Patch"
        }
    }
    return $null
}

function Get-PortableUpdateStatePath {
    param([string]$Root)
    return (Join-Path (Join-Path $Root 'state') 'update-check.json')
}

function Read-PortableUpdateState {
    param([string]$Root)
    $Path = Get-PortableUpdateStatePath $Root
    if (Test-Path -LiteralPath $Path -PathType Leaf) {
        try { return (Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json) } catch { return $null }
    }
    return $null
}

function Write-PortableUpdateState {
    param([string]$Root, $State)
    try {
        $Path = Get-PortableUpdateStatePath $Root
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $Path))
        $Json = ($State | ConvertTo-Json -Compress)
        [IO.File]::WriteAllText($Path, $Json, [System.Text.UTF8Encoding]::new($false))
    } catch {
        # Best effort only: a state file that cannot be written must never block a launch.
    }
}

function Test-PortableUpdateDue {
    param($State, [int]$IntervalHours, [bool]$Explicit)
    if ($Explicit) { return $true }
    if ($IntervalHours -le 0) { return $true }
    if ($null -eq $State -or [string]::IsNullOrWhiteSpace([string]$State.last_check_utc)) { return $true }
    try {
        $Last = [DateTime]::Parse([string]$State.last_check_utc).ToUniversalTime()
        return ((Get-Date).ToUniversalTime() -ge $Last.AddHours($IntervalHours))
    } catch {
        return $true
    }
}

function ConvertTo-PortableReleaseInfo {
    param([string]$Repository, [string]$Tag, [string]$ZipUrl, [long]$ZipSize, [string]$ZipDigest, [string]$ShaUrl)
    $Parsed = ConvertTo-PortableVersion $Tag
    if ($null -eq $Parsed) { throw "Latest release tag '$Tag' does not contain a portable version" }
    # Release tags are portable-vX.Y.Z-r<run>-a<attempt>; the run/attempt numbers let
    # a same-upstream-version rebuild (e.g. a launcher-only fix) update older copies.
    $BuildRun = 0
    $BuildAttempt = 0
    if ($Tag -match '-r(\d+)-a(\d+)$') {
        $BuildRun = [int]$Matches[1]
        $BuildAttempt = [int]$Matches[2]
    }
    return [pscustomobject]@{
        Version = $Parsed.Version
        VersionText = $Parsed.Text
        BuildRun = $BuildRun
        BuildAttempt = $BuildAttempt
        Tag = $Tag
        ZipUrl = $ZipUrl
        ZipSize = $ZipSize
        ZipDigest = $ZipDigest
        ShaUrl = $ShaUrl
    }
}

function Get-PortableLatestReleaseViaRedirect {
    param([string]$Repository)
    # Primary lookup: github.com answers /releases/latest with a redirect to
    # the releases/tag/<tag> page. Unlike api.github.com this web endpoint is
    # not subject to the per-IP API rate limit (60 requests/hour
    # unauthenticated) that shared proxy exit IPs exhaust around the clock -
    # the failure mode behind "403 Forbidden" when a public proxy is set.
    # The release asset URLs are deterministic, so no API payload is needed.
    $Url = "https://github.com/$Repository/releases/latest"
    $Request = [System.Net.HttpWebRequest]::Create($Url)
    $Request.Method = 'GET'
    $Request.AllowAutoRedirect = $false
    $Request.UserAgent = 'OpenCodePortable-Updater/1'
    $Request.Timeout = 30000
    $Request.ReadWriteTimeout = 30000
    $Response = $null
    try {
        $Response = $Request.GetResponse()
        $StatusCode = [int]$Response.StatusCode
        $Location = $Response.Headers.Get('Location')
    } catch {
        throw "Latest-release redirect lookup failed: $(Get-PortableHttpErrorDetail $_)"
    } finally {
        if ($null -ne $Response) { $Response.Dispose() }
    }
    if ($StatusCode -lt 300 -or $StatusCode -gt 399 -or -not $Location) {
        throw "Latest-release redirect lookup returned HTTP $StatusCode without a Location header"
    }
    if ($Location -notmatch '/releases/tag/([^/?#]+)') {
        throw "Latest-release redirect Location '$Location' does not name a release tag"
    }
    $Tag = [Uri]::UnescapeDataString($Matches[1])
    $Base = "https://github.com/$Repository/releases/download/$Tag"
    return ConvertTo-PortableReleaseInfo -Repository $Repository -Tag $Tag -ZipUrl "$Base/opencode-portable-windows-x64.zip" -ZipSize 0 -ZipDigest '' -ShaUrl "$Base/opencode-portable-windows-x64.zip.sha256"
}

function Get-PortableLatestReleaseViaApi {
    param([string]$Repository)
    # Fallback lookup through the GitHub API (it also supplies the asset size
    # and digest, but its per-IP rate limit makes it unusable behind shared
    # proxies - hence it is only the fallback now).
    $Url = "https://api.github.com/repos/$Repository/releases/latest"
    try {
        $Release = Invoke-RestMethod -Uri $Url -Headers @{ Accept = 'application/vnd.github+json' } -UserAgent 'OpenCodePortable-Updater/1' -TimeoutSec 30 -UseBasicParsing
    } catch {
        throw "GitHub API latest-release lookup failed: $(Get-PortableHttpErrorDetail $_)"
    }
    $ZipAsset = $null
    $ShaAsset = $null
    foreach ($Asset in @($Release.assets)) {
        if ($Asset.name -eq 'opencode-portable-windows-x64.zip') { $ZipAsset = $Asset }
        if ($Asset.name -eq 'opencode-portable-windows-x64.zip.sha256') { $ShaAsset = $Asset }
    }
    if ($null -eq $ZipAsset -or $null -eq $ShaAsset) {
        throw "Latest portable release $($Release.tag_name) is missing the ZIP or .sha256 asset"
    }
    $Digest = ''
    if (-not [string]::IsNullOrWhiteSpace([string]$ZipAsset.digest)) {
        $Digest = ([string]$ZipAsset.digest).Replace('sha256:', '').ToLowerInvariant()
    }
    return ConvertTo-PortableReleaseInfo -Repository $Repository -Tag ([string]$Release.tag_name) -ZipUrl ([string]$ZipAsset.browser_download_url) -ZipSize ([long]$ZipAsset.size) -ZipDigest $Digest -ShaUrl ([string]$ShaAsset.browser_download_url)
}

function Get-PortableLatestRelease {
    param([string]$Repository)
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    # Reliability chain: redirect lookup, then API lookup - both over whatever
    # route is currently configured - and, when a proxy from portable.ini is
    # configured and both failed, the same lookups again directly. A proxy
    # that blocks or rate-limits GitHub must not brick self-update while a
    # direct connection works (the app itself keeps using the proxy env).
    $Attempts = @(
        @{ Route = 'configured'; Method = 'redirect' },
        @{ Route = 'configured'; Method = 'api' }
    )
    if ($null -ne $script:PortableUpdaterProxy) {
        $Attempts += @(
            @{ Route = 'direct'; Method = 'redirect' },
            @{ Route = 'direct'; Method = 'api' }
        )
    }
    $Errors = @()
    foreach ($Attempt in $Attempts) {
        if ($Attempt.Route -eq 'direct') { Disable-PortableUpdaterProxy }
        try {
            if ($Attempt.Method -eq 'redirect') {
                return Get-PortableLatestReleaseViaRedirect -Repository $Repository
            }
            return Get-PortableLatestReleaseViaApi -Repository $Repository
        } catch {
            $Via = 'configured route'
            if ($Attempt.Route -eq 'direct') { $Via = 'direct' }
            $Message = [string]$_.Exception.Message
            if ($Message.Length -gt 220) { $Message = $Message.Substring(0, 220) }
            $Errors += "$($Attempt.Method) via $Via : $Message"
            Write-PortableUpdateWarning "Checking the latest portable release ($($Attempt.Method), via $Via) failed: $Message"
        }
    }
    throw "Could not determine the latest portable release from $Repository - $($Errors -join '; ')"
}

function Test-PortableAppRunning {
    param([string]$Root)
    $Prefix = (Join-Path $Root 'bin') + '\'
    foreach ($Process in @(Get-Process -ErrorAction SilentlyContinue)) {
        try {
            if ($Process.Path -and $Process.Path.StartsWith($Prefix, [StringComparison]::OrdinalIgnoreCase)) { return $true }
        } catch { }
    }
    return $false
}

function Remove-PortablePath {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# Transient network failures (connection resets such as ECONNRESET, timeouts,
# dropped routes) are common on real networks and usually succeed on a retry.
# Retry the updater's own HTTP operations - the GitHub API lookup and the
# release downloads - a few times with backoff before giving up. Integrity is
# unaffected: callers still verify size/checksums after a successful download,
# and a download is only moved into place from its .part file on success.
function Get-PortableHttpStatusCode {
    param($ErrorRecord)
    try {
        $Response = $ErrorRecord.Exception.Response
        if ($null -ne $Response) { return [int]$Response.StatusCode }
    } catch { }
    return 0
}

function Get-PortableHttpErrorDetail {
    param($ErrorRecord)
    # One-line, length-capped description of an HTTP failure including the
    # response body when available: GitHub explains rate limits in the body
    # and proxies explain their rejections there too, both hidden by the
    # bare "(403) Forbidden" exception message.
    $StatusCode = Get-PortableHttpStatusCode $ErrorRecord
    $Body = ''
    try {
        if ($ErrorRecord.ErrorDetails -and $ErrorRecord.ErrorDetails.Message) {
            $Body = [string]$ErrorRecord.ErrorDetails.Message
        }
    } catch { }
    if (-not $Body) {
        try {
            $Response = $ErrorRecord.Exception.Response
            if ($null -ne $Response) {
                $Stream = $Response.GetResponseStream()
                if ($null -ne $Stream) {
                    $Reader = [IO.StreamReader]::new($Stream)
                    $Body = $Reader.ReadToEnd()
                }
            }
        } catch { }
    }
    $Body = ([string]$Body -replace '\s+', ' ').Trim()
    if ($Body.Length -gt 180) { $Body = $Body.Substring(0, 180) }
    if ($StatusCode -gt 0) {
        if ($Body) { return "HTTP $StatusCode $Body" }
        return "HTTP $StatusCode $($ErrorRecord.Exception.Message)"
    }
    if ($Body) { return $Body }
    return $ErrorRecord.Exception.Message
}

function Invoke-PortableWithRetry {
    param([scriptblock]$Operation, [string]$Description, [int]$MaxAttempts = 4)
    $Delays = @(2, 5, 10)
    $Attempt = 0
    while ($true) {
        $Attempt++
        try {
            $Result = & $Operation
            return $Result
        } catch {
            $StatusCode = Get-PortableHttpStatusCode $_
            if ($StatusCode -ge 400 -and $StatusCode -lt 500 -and $StatusCode -ne 408 -and $StatusCode -ne 429) {
                # Permanent client error (403 rate limit, 404, 407 proxy auth):
                # retrying seconds later cannot heal it - fail fast with the
                # server's own explanation instead of burning four attempts.
                throw "$Description failed with $(Get-PortableHttpErrorDetail $_) (not retrying a permanent HTTP error)"
            }
            $Detail = Get-PortableHttpErrorDetail $_
            if ($Attempt -ge $MaxAttempts) { throw "$Description failed: $Detail" }
            $Delay = $Delays[[Math]::Min($Attempt - 1, $Delays.Count - 1)]
            Write-PortableUpdateWarning "$Description failed (attempt $Attempt/$MaxAttempts): $Detail. Retrying in ${Delay}s..."
            Start-Sleep -Seconds $Delay
        }
    }
}

function Invoke-PortableDownload {
    param([string]$Url, [string]$OutFile, [string]$Description, [int]$TimeoutSec)
    $Operation = {
        if (Test-Path -LiteralPath $OutFile) { Remove-Item -LiteralPath $OutFile -Force }
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing -TimeoutSec $TimeoutSec
    }
    try {
        Invoke-PortableWithRetry -Description $Description -Operation $Operation
    } catch {
        $Detail = Get-PortableHttpErrorDetail $_
        if ($null -ne $script:PortableUpdaterProxy -and -not $script:PortableUpdaterProxyDirect) {
            Write-PortableUpdateWarning "$Description failed via the configured proxy ($Detail); retrying without the proxy..."
            Disable-PortableUpdaterProxy
            Invoke-PortableWithRetry -Description $Description -Operation $Operation
        } else {
            throw "$Description failed: $Detail"
        }
    }
}

function Invoke-PortableAutoUpdate {
    param([string]$Root, [switch]$Explicit, [switch]$FailOnError)
    $Result = [pscustomobject]@{ Updated = $false; Error = $null; CurrentVersion = ''; LatestVersion = '' }
    $LockStream = $null
    $Staging = $null
    $CurrentParsed = $null
    try {
        $Root = (Resolve-Path -LiteralPath $Root).ProviderPath

        if (-not $Explicit) {
            $AutoUpdateSetting = Get-PortableIniValue -Root $Root -Name 'AUTOUPDATE' -DefaultValue '1'
            if ($AutoUpdateSetting -eq '0') { return $Result }
            if ([Environment]::GetEnvironmentVariable('OPENCODE_PORTABLE_NO_AUTOUPDATE') -eq '1') { return $Result }
        }

        $Repository = Get-PortableIniValue -Root $Root -Name 'UPDATE_REPO' -DefaultValue 'Masortim/opencode'
        $RepositoryEnv = [Environment]::GetEnvironmentVariable('OPENCODE_PORTABLE_UPDATE_REPO')
        if (-not [string]::IsNullOrWhiteSpace($RepositoryEnv)) { $Repository = $RepositoryEnv.Trim() }
        if ($Repository -notmatch '^[\w.-]+/[\w.-]+$') { throw "Invalid UPDATE_REPO '$Repository' (expected owner/repo)" }
        Set-PortableUpdaterProxy -Root $Root

        $IntervalHours = 24
        $IntervalText = Get-PortableIniValue -Root $Root -Name 'UPDATE_CHECK_INTERVAL_HOURS' -DefaultValue '24'
        $ParsedInterval = 0
        if ([int]::TryParse($IntervalText, [ref]$ParsedInterval) -and $ParsedInterval -ge 0 -and $ParsedInterval -le 168) {
            $IntervalHours = $ParsedInterval
        }

        $LocalText = ''
        $VersionPath = Join-Path $Root 'VERSION'
        if (Test-Path -LiteralPath $VersionPath -PathType Leaf) {
            $LocalText = (Get-Content -LiteralPath $VersionPath -Raw).Trim()
        }
        $CurrentParsed = ConvertTo-PortableVersion $LocalText
        if ($null -eq $CurrentParsed) { throw "Cannot read the local portable version from $VersionPath" }
        $Result.CurrentVersion = $CurrentParsed.Text
        $LocalBuildRun = 0
        $LocalBuildAttempt = 0
        $LocalBuildPath = Join-Path $Root 'BUILD.json'
        if (Test-Path -LiteralPath $LocalBuildPath -PathType Leaf) {
            try {
                $LocalManifest = Get-Content -LiteralPath $LocalBuildPath -Raw | ConvertFrom-Json
                $LocalBuildRun = [int]$LocalManifest.build
                $LocalBuildAttempt = [int]$LocalManifest.build_attempt
            } catch {
                $LocalBuildRun = 0
                $LocalBuildAttempt = 0
            }
        }

        $State = Read-PortableUpdateState $Root
        if (-not (Test-PortableUpdateDue -State $State -IntervalHours $IntervalHours -Explicit ([bool]$Explicit))) {
            return $Result
        }

        [void][IO.Directory]::CreateDirectory((Join-Path $Root 'tmp'))
        [void][IO.Directory]::CreateDirectory((Join-Path $Root 'state'))
        # Record the attempt before any network use so failures are throttled too.
        Write-PortableUpdateState -Root $Root -State @{
            last_check_utc = (Get-Date).ToUniversalTime().ToString('o')
            local_version = $CurrentParsed.Text
        }

        $LockPath = Join-Path (Join-Path $Root 'tmp') '.portable-update.lock'
        try {
            $LockStream = [IO.File]::Open($LockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        } catch {
            Write-PortableUpdateWarning 'Another portable update is already running; skipping this check.'
            return $Result
        }

        $Latest = Get-PortableLatestRelease -Repository $Repository
        $Result.LatestVersion = $Latest.VersionText
        Write-PortableUpdateState -Root $Root -State @{
            last_check_utc = (Get-Date).ToUniversalTime().ToString('o')
            local_version = $CurrentParsed.Text
            latest_version = $Latest.VersionText
            latest_tag = $Latest.Tag
        }

        $IsNewer = $false
        if ($Latest.Version -gt $CurrentParsed.Version) {
            $IsNewer = $true
        } elseif ($Latest.Version -eq $CurrentParsed.Version -and $LocalBuildRun -gt 0) {
            # Same-version rebuilds only replace released copies (BUILD.json build > 0).
            # A locally built copy (build 0) may already contain newer code than the
            # latest published release of the same version and must never be
            # "updated" backwards into it; version bumps above still apply to it.
            if ($Latest.BuildRun -gt $LocalBuildRun) { $IsNewer = $true }
            elseif ($Latest.BuildRun -eq $LocalBuildRun -and $Latest.BuildAttempt -gt $LocalBuildAttempt) { $IsNewer = $true }
        }
        if (-not $IsNewer) {
            if ($Explicit) {
                Write-PortableUpdateInfo "Portable OpenCode is up to date ($($CurrentParsed.Text); latest portable release $($Latest.Tag))."
            }
            return $Result
        }

        Write-PortableUpdateInfo "Newer portable OpenCode $($Latest.VersionText) is available (current $($CurrentParsed.Text), release $($Latest.Tag)). Downloading..."
        if (Test-PortableAppRunning $Root) {
            Write-PortableUpdateWarning 'A portable OpenCode process from this folder is already running; close it and relaunch to update.'
            return $Result
        }

        $Staging = Join-Path (Join-Path $Root 'tmp') ("update-" + $Latest.VersionText + "-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
        [void][IO.Directory]::CreateDirectory($Staging)
        $ZipPath = Join-Path $Staging 'opencode-portable-windows-x64.zip'
        $ShaPath = Join-Path $Staging 'opencode-portable-windows-x64.zip.sha256'
        $PreviousProgressPreference = $ProgressPreference
        try {
            $ProgressPreference = 'SilentlyContinue'
            $ZipPart = "$ZipPath.part"
            Invoke-PortableDownload -Url $Latest.ZipUrl -OutFile $ZipPart -Description "Downloading opencode-portable-windows-x64.zip" -TimeoutSec 1800
            Move-Item -LiteralPath $ZipPart -Destination $ZipPath -Force
            $ShaPart = "$ShaPath.part"
            Invoke-PortableDownload -Url $Latest.ShaUrl -OutFile $ShaPart -Description "Downloading opencode-portable-windows-x64.zip.sha256" -TimeoutSec 60
            Move-Item -LiteralPath $ShaPart -Destination $ShaPath -Force
        } finally {
            $ProgressPreference = $PreviousProgressPreference
        }

        $Expected = ''
        $ShaText = (Get-Content -LiteralPath $ShaPath -Raw).Trim()
        if ($ShaText) { $Expected = (($ShaText -split '\s+')[0]).ToLowerInvariant() }
        if ($Expected -notmatch '^[0-9a-f]{64}$') { throw "Invalid .sha256 asset for $($Latest.VersionText)" }
        if ($Latest.ZipSize -gt 0 -and (Get-Item -LiteralPath $ZipPath).Length -ne $Latest.ZipSize) {
            throw "Downloaded ZIP size does not match the release asset size"
        }
        $Actual = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($Actual -ne $Expected) { throw "Downloaded ZIP checksum does not match the .sha256 asset; refusing to update" }
        if ($Latest.ZipDigest -ne '' -and $Actual -ne $Latest.ZipDigest) {
            throw "Downloaded ZIP checksum does not match the GitHub asset digest; refusing to update"
        }

        $ExtractDir = Join-Path $Staging 'extracted'
        Expand-Archive -LiteralPath $ZipPath -DestinationPath $ExtractDir -Force
        $Candidate = Join-Path $ExtractDir 'opencode-portable-windows-x64'
        if (-not (Test-Path -LiteralPath (Join-Path $Candidate 'VERSION') -PathType Leaf)) { $Candidate = $ExtractDir }
        $CandidateParsed = ConvertTo-PortableVersion ((Get-Content -LiteralPath (Join-Path $Candidate 'VERSION') -Raw).Trim())
        if ($null -eq $CandidateParsed -or $CandidateParsed.Version -ne $Latest.Version) {
            throw "Downloaded package VERSION does not match release $($Latest.Tag)"
        }
        $BuildManifest = Get-Content -LiteralPath (Join-Path $Candidate 'BUILD.json') -Raw | ConvertFrom-Json
        if ([string]$BuildManifest.version -ne $Latest.VersionText -or [string]$BuildManifest.target -ne 'windows-x64') {
            throw "Downloaded package BUILD.json does not match release $($Latest.Tag)"
        }
        foreach ($Required in @('bin', 'run.bat', 'run.ps1', 'update.ps1', 'update.bat', 'cli.path', 'desktop.path')) {
            if (-not (Test-Path -LiteralPath (Join-Path $Candidate $Required))) {
                throw "Downloaded package is missing required item: $Required"
            }
        }
        foreach ($PathFile in @('cli.path', 'desktop.path')) {
            $Relative = (Get-Content -LiteralPath (Join-Path $Candidate $PathFile) -Raw).Trim().Replace('/', '\')
            if (-not (Test-Path -LiteralPath (Join-Path $Candidate $Relative) -PathType Leaf)) {
                throw "Downloaded package executable is missing: $Relative"
            }
        }

        # Replace only the items a portable release ships. Preserved names -- user
        # data/config dirs, tmp (the staging area itself) and portable.ini -- are
        # excluded, so user settings survive every update; new top-level program
        # items added by future releases are picked up automatically.
        $PreserveNames = @('data', 'config', 'cache', 'state', 'desktop', 'session', 'tmp', 'workspace', 'portable.ini')
        $BackupDir = Join-Path $Staging 'backup'
        [void][IO.Directory]::CreateDirectory($BackupDir)
        $Installed = @()
        $BackedUp = @()
        try {
            foreach ($Item in @(Get-ChildItem -LiteralPath $Candidate -Force | Where-Object { $PreserveNames -notcontains $_.Name })) {
                $OldPath = Join-Path $Root $Item.Name
                $NewPath = Join-Path $Candidate $Item.Name
                if ($Item.PSIsContainer) {
                    if (Test-Path -LiteralPath $OldPath) {
                        Move-Item -LiteralPath $OldPath -Destination (Join-Path $BackupDir $Item.Name)
                        $BackedUp += $Item.Name
                    }
                    Move-Item -LiteralPath $NewPath -Destination $OldPath
                } else {
                    if (Test-Path -LiteralPath $OldPath) {
                        Copy-Item -LiteralPath $OldPath -Destination (Join-Path $BackupDir $Item.Name) -Force
                        $BackedUp += $Item.Name
                    }
                    Copy-Item -LiteralPath $NewPath -Destination $OldPath -Force
                }
                $Installed += $Item.Name
            }
            $InstalledParsed = ConvertTo-PortableVersion ((Get-Content -LiteralPath $VersionPath -Raw).Trim())
            if ($null -eq $InstalledParsed -or $InstalledParsed.Version -ne $Latest.Version) {
                throw "Installed VERSION does not match release $($Latest.Tag) after the file swap"
            }
        } catch {
            $SwapMessage = $_.Exception.Message
            for ($i = $Installed.Count - 1; $i -ge 0; $i--) {
                Remove-PortablePath (Join-Path $Root $Installed[$i])
            }
            foreach ($Name in $BackedUp) {
                # Best effort per item: one failed restore must not stop the others.
                try {
                    $BackupPath = Join-Path $BackupDir $Name
                    $RestorePath = Join-Path $Root $Name
                    Remove-PortablePath $RestorePath
                    if ((Get-Item -LiteralPath $BackupPath).PSIsContainer) {
                        Move-Item -LiteralPath $BackupPath -Destination $RestorePath
                    } else {
                        Copy-Item -LiteralPath $BackupPath -Destination $RestorePath -Force
                    }
                } catch {
                    Write-PortableUpdateWarning "Rollback could not restore $Name from the update backup in $BackupDir"
                }
            }
            throw "Portable update failed during the file swap and was rolled back: $SwapMessage"
        }

        $Result.Updated = $true
        Write-PortableUpdateState -Root $Root -State @{
            last_check_utc = (Get-Date).ToUniversalTime().ToString('o')
            local_version = $Latest.VersionText
            latest_version = $Latest.VersionText
            latest_tag = $Latest.Tag
            installed_version = $Latest.VersionText
        }
        Write-PortableUpdateInfo "Portable OpenCode updated in place to $($Latest.VersionText); data/config/cache/state/desktop/session and portable.ini were preserved."
    } catch {
        $Result.Error = $_.Exception.Message
        if (-not $FailOnError) {
            $CurrentText = 'unknown'
            if ($CurrentParsed) { $CurrentText = $CurrentParsed.Text }
            Write-PortableUpdateWarning "Self-update check failed ($($_.Exception.Message)); continuing with the current portable OpenCode $CurrentText."
        }
    } finally {
        if ($null -ne $LockStream) { $LockStream.Dispose(); $LockStream = $null }
        if ($null -ne $Staging) { Remove-PortablePath $Staging }
    }
    if ($FailOnError -and $null -ne $Result.Error) { throw $Result.Error }
    return $Result
}

# Standalone mode (update.bat): check now, update if available, never start the app.
if ($MyInvocation.InvocationName -ne '.') {
    $StandaloneRoot = $PSScriptRoot
    if ([string]::IsNullOrWhiteSpace($StandaloneRoot)) {
        $StandaloneRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
    }
    try {
        $StandaloneResult = Invoke-PortableAutoUpdate -Root $StandaloneRoot -Explicit -FailOnError
    } catch {
        [Console]::Error.WriteLine("[portable-update] ERROR: $($_.Exception.Message)")
        exit 1
    }
    if ($StandaloneResult.Updated) {
        Write-PortableUpdateInfo "Done: portable OpenCode is now $($StandaloneResult.LatestVersion) in $StandaloneRoot"
    } elseif (-not [string]::IsNullOrWhiteSpace([string]$StandaloneResult.LatestVersion)) {
        Write-PortableUpdateInfo "Done: $($StandaloneRoot) is already at the latest portable release ($($StandaloneResult.CurrentVersion))."
    }
    exit 0
}
