$ErrorActionPreference = 'Stop'

$candidates = @($env:MAS_PYTHON) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }

if ($candidates.Count -eq 0) {
    $command = Get-Command py -ErrorAction SilentlyContinue
    if ($command) {
        & $command.Source -3.11 -c 'import sys; print(sys.executable)'
        exit $LASTEXITCODE
    }
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($command) {
        & $command.Source -c 'import sys; print(sys.executable)'
        exit $LASTEXITCODE
    }
    throw 'No Python interpreter found. Install Python 3.11+ or set MAS_PYTHON.'
}

@($candidates)[0]
