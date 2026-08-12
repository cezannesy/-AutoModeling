$ErrorActionPreference = 'Stop'
$python = & (Join-Path $PSScriptRoot 'python-path.ps1')
$env:PYTHONPATH = (Resolve-Path (Join-Path $PSScriptRoot '..\apps\api')).Path
$env:PYTHONUTF8 = '1'
$env:MAS_PYTHON = $python
$env:MAS_TEMPLATE_DIR = (Resolve-Path (Join-Path $PSScriptRoot '..\resources\templates')).Path
& $python -m uvicorn amodeling.main:app --host 127.0.0.1 --port 17831 --reload --app-dir (Join-Path $PSScriptRoot '..\apps\api')
exit $LASTEXITCODE
