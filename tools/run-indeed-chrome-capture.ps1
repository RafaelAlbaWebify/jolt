[CmdletBinding()]
param(
    [string]$SearchUrl = "https://es.indeed.com/jobs?q=IT+Support",
    [ValidateRange(1, 200)]
    [int]$MaxJobs = 15,
    [ValidateRange(1, 20)]
    [int]$MaxPages = 1,
    [int]$DebugPort = 9222,
    [string]$ApiUrl = "http://127.0.0.1:8000",
    [string]$OutputZip = "",
    [switch]$SkipSync
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BackendRoot = Join-Path $RepoRoot "backend"
$RuntimeRoot = Join-Path $RepoRoot ".jolt"
$ChromeProfileDir = Join-Path $RuntimeRoot "chrome-indeed-cdp"
$Downloads = Join-Path $env:USERPROFILE "Downloads"
$Timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
if (-not $OutputZip) {
    $OutputZip = Join-Path $Downloads "JOLT_INDEED_CHROME_CAPTURE_$Timestamp.zip"
}

$ChromeCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$ChromePath = $ChromeCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $ChromePath) {
    throw "Google Chrome was not found in the standard Windows installation paths."
}

New-Item -ItemType Directory -Force -Path $RuntimeRoot, $ChromeProfileDir, $Downloads | Out-Null

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv is required but was not found."
}

$CdpEndpoint = "http://127.0.0.1:$DebugPort"

try {
    $Health = Invoke-RestMethod -Uri "$ApiUrl/api/health" -TimeoutSec 3
} catch {
    throw "JOLT backend is not reachable at $ApiUrl. Start or restart JOLT before running Indeed capture."
}
if ($Health.status -ne "ok") {
    throw "JOLT backend health check did not return status=ok."
}

Write-Host "Starting Google Chrome for the JOLT Indeed CDP capture POC..."
Write-Host "Chrome executable: $ChromePath"
Write-Host "JOLT Chrome profile: $ChromeProfileDir"
Write-Host "CDP endpoint: $CdpEndpoint"
Write-Host ""

$ChromeArgs = @(
    "--remote-debugging-port=$DebugPort",
    "--user-data-dir=$ChromeProfileDir",
    "--no-first-run",
    "--no-default-browser-check",
    $SearchUrl
)
Start-Process -FilePath $ChromePath -ArgumentList $ChromeArgs | Out-Null

$Ready = $false
for ($Attempt = 0; $Attempt -lt 40; $Attempt++) {
    try {
        $Version = Invoke-RestMethod -Uri "$CdpEndpoint/json/version" -TimeoutSec 1
        if ($Version.webSocketDebuggerUrl) {
            $Ready = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 250
    }
}
if (-not $Ready) {
    throw "Chrome did not expose the CDP endpoint at $CdpEndpoint."
}

Write-Host "Chrome is ready."
Write-Host "Use that Chrome window normally. If Indeed asks for verification, complete it manually."
Write-Host "JOLT will begin automatically as soon as visible Indeed job results are detected."
Write-Host ""

# SF-CR-01 encoding contract: restore the caller's environment on exit.
# SF-CR-01 UTF8 SAVE BEGIN
$PreviousConsoleOutputEncoding = [Console]::OutputEncoding
$PreviousOutputEncoding = $OutputEncoding
$PreviousPythonUTF8 = $env:PYTHONUTF8
$PreviousPythonIOEncoding = $env:PYTHONIOENCODING
# SF-CR-01 UTF8 SAVE END
Push-Location $BackendRoot
try {
    # SF-CR-01 UTF8 SET BEGIN
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $OutputEncoding = [Console]::OutputEncoding
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"
    # SF-CR-01 UTF8 SET END
    if (-not $SkipSync) {
        Write-Host "Preparing Indeed capture runtime..."
        uv sync --all-groups
    } else {
        Write-Host "Using the existing JOLT Python environment."
    }

    uv run --no-sync python -u -m jolt.indeed_chrome_attach `
        --cdp-endpoint $CdpEndpoint `
        --api-url $ApiUrl `
        --search-url $SearchUrl `
        --output-zip $OutputZip `
        --max-jobs $MaxJobs `
        --max-pages $MaxPages

    $CaptureExitCode = $LASTEXITCODE
    if ($CaptureExitCode -ne 0) {
        throw "Indeed Chrome-attached capture failed with exit code $CaptureExitCode. Failure package: $OutputZip"
    }

    if (-not (Test-Path $OutputZip)) {
        throw "Indeed Chrome-attached capture completed without creating the expected ZIP."
    }

    Write-Host ""
    Write-Host "Capture complete: $OutputZip"
}
finally {
    try {
        # SF-CR-01 UTF8 RESTORE BEGIN
        $env:PYTHONIOENCODING = $PreviousPythonIOEncoding
        $env:PYTHONUTF8 = $PreviousPythonUTF8
        $OutputEncoding = $PreviousOutputEncoding
        [Console]::OutputEncoding = $PreviousConsoleOutputEncoding
        # SF-CR-01 UTF8 RESTORE END
    }
    finally {
        Pop-Location
    }
}
