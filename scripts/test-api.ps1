$ErrorActionPreference = 'Stop'
$python = & (Join-Path $PSScriptRoot 'python-path.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$env:PYTHONPATH = (Resolve-Path (Join-Path $root 'apps\api')).Path
$env:PYTHONUTF8 = '1'
$env:MAS_DATA_DIR = Join-Path $root 'build-cache\test-data\api'
& $python -m pytest (Join-Path $root 'apps\api\tests') -q
exit $LASTEXITCODE
