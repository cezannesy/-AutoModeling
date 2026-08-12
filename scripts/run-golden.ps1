[CmdletBinding()]
param(
    [string]$InputDirectory,
    [string]$AppUrl = $env:MAS_GOLDEN_APP_URL,
    [switch]$UseSavedConnection,
    [string]$SavedDataDirectory,
    [string]$ConnectionId,
    [switch]$ProbeOnly,
    [int]$TimeoutSeconds = 0,
    [switch]$SkipFetch
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = & (Join-Path $PSScriptRoot 'python-path.ps1')
$runner = Join-Path $PSScriptRoot 'golden_runner.py'
$contract = Join-Path $root 'tests\golden\golden-case.json'

if (-not $InputDirectory) {
    $InputDirectory = Join-Path $root 'build-cache\golden\2024-c\input'
}

if ($ProbeOnly -and -not $UseSavedConnection) {
    throw '-ProbeOnly requires -UseSavedConnection.'
}
if (($SavedDataDirectory -or $ConnectionId) -and -not $UseSavedConnection) {
    throw '-SavedDataDirectory and -ConnectionId require -UseSavedConnection.'
}
if ($UseSavedConnection -and $AppUrl) {
    throw 'Use either -UseSavedConnection or -AppUrl, not both.'
}
if ($UseSavedConnection -and -not $SavedDataDirectory) {
    if (-not $env:APPDATA) {
        throw 'APPDATA is unavailable; pass -SavedDataDirectory explicitly.'
    }
    $SavedDataDirectory = Join-Path $env:APPDATA 'AModeling'
}

if (-not $ProbeOnly -and -not $SkipFetch) {
    & (Join-Path $PSScriptRoot 'fetch-golden-input.ps1') -DestinationDirectory $InputDirectory
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($ProbeOnly) {
    $arguments = @(
        $runner,
        'probe-saved',
        '--saved-data-dir', $SavedDataDirectory
    )
} else {
    $arguments = @(
        $runner,
        'run',
        '--contract', $contract,
        '--input-dir', $InputDirectory
    )
    if ($AppUrl) {
        $arguments += @('--app-url', $AppUrl)
    }
    if ($UseSavedConnection) {
        $arguments += @('--saved-data-dir', $SavedDataDirectory)
    }
    if ($TimeoutSeconds -gt 0) {
        $arguments += @('--timeout-seconds', [string]$TimeoutSeconds)
    }
}
if ($ConnectionId) {
    $arguments += @('--saved-connection-id', $ConnectionId)
}

$env:PYTHONUTF8 = '1'
& $python @arguments
exit $LASTEXITCODE
