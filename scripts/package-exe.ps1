$ErrorActionPreference = 'Stop'
$env:CI = 'true'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $root

if (-not (Test-Path -LiteralPath 'build-cache\agent-host-deploy\dist\index.js')) {
    throw 'Missing staged Agent Host. Run scripts/stage-agent-host.ps1 first.'
}
if (-not (Test-Path -LiteralPath 'build-cache\.skill-catalog-staging\catalog.json')) {
    throw 'Missing Skill Catalog. Run pnpm build:skills first.'
}
& pnpm --dir apps/web build
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& pnpm --dir apps/desktop build
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& pnpm --dir apps/desktop package
exit $LASTEXITCODE
