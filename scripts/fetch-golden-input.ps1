[CmdletBinding()]
param(
    [string]$DestinationDirectory,
    [string]$ArchivePath,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = & (Join-Path $PSScriptRoot 'python-path.ps1')
$runner = Join-Path $PSScriptRoot 'golden_runner.py'
$contract = Join-Path $root 'tests\golden\golden-case.json'

if (-not $DestinationDirectory) {
    $DestinationDirectory = Join-Path $root 'build-cache\golden\2024-c\input'
}
if (-not $ArchivePath) {
    $ArchivePath = Join-Path $root 'build-cache\golden\2024-c\CUMCM2024Problems.zip'
}

$arguments = @(
    $runner,
    'fetch',
    '--contract', $contract,
    '--input-dir', $DestinationDirectory,
    '--archive', $ArchivePath
)
if ($Force) {
    $arguments += '--force'
}

$env:PYTHONUTF8 = '1'
& $python @arguments
exit $LASTEXITCODE
