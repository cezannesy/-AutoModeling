$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$tracked = @(& git -C $root ls-files)
if ($LASTEXITCODE -ne 0) { throw 'Unable to enumerate tracked source files.' }

$excluded = @(
    'apps/api/tests/test_project_archive.py'
)
$patterns = @(
    '(?i)\b(?:sk|rk|pk)-[A-Za-z0-9_-]{24,}\b',
    '(?i)\b(?:service_role_key|database_password|cloud_access_token)\s*[:=]\s*["''][^"'']{12,}',
    '(?i)\bpostgres(?:ql)?://[^\s"'']+:[^\s"'']+@',
    'eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}'
)
$violations = [Collections.Generic.List[string]]::new()
foreach ($relative in $tracked) {
    $normalized = $relative.Replace('\', '/')
    if ($excluded -contains $normalized) { continue }
    $path = Join-Path $root $relative
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
    $info = Get-Item -LiteralPath $path
    if ($info.Length -gt 5MB) { continue }
    try { $content = [IO.File]::ReadAllText($path) } catch { continue }
    foreach ($pattern in $patterns) {
        if ($content -match $pattern) {
            $violations.Add("$normalized matched a forbidden secret pattern")
            break
        }
    }
}
if ($violations.Count -gt 0) { throw ($violations -join [Environment]::NewLine) }
Write-Host "Secret scan passed for $($tracked.Count) tracked paths."
