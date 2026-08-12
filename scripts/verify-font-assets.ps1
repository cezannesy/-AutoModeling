$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$templates = Join-Path $root 'resources\templates'
$fontRoot = Join-Path $root 'runtime\fonts\noto-cjk'
$allowed = @(
    'LICENSE',
    'NotoSerifCJKsc-Regular.otf',
    'NotoSerifCJKsc-Bold.otf',
    'NotoSansCJKsc-Regular.otf',
    'NotoSansCJKsc-Bold.otf',
    'NotoSansMonoCJKsc-Regular.otf'
)

$templateFonts = @(Get-ChildItem -LiteralPath $templates -Recurse -File | Where-Object {
    $_.Extension.ToLowerInvariant() -in @('.ttf', '.ttc', '.otf')
})
if ($templateFonts.Count -gt 0) {
    $relative = $templateFonts | ForEach-Object { $_.FullName.Substring($templates.Length + 1) }
    throw "Template directories contain forbidden font files: $($relative -join ', ')"
}

if (-not (Test-Path -LiteralPath $fontRoot)) { throw "Missing audited font bundle: $fontRoot" }
$actual = @(Get-ChildItem -LiteralPath $fontRoot -File | Select-Object -ExpandProperty Name)
$missing = @($allowed | Where-Object { $_ -notin $actual })
$unexpected = @($actual | Where-Object { $_ -notin $allowed })
if ($missing.Count -gt 0) { throw "Audited Noto bundle is incomplete: $($missing -join ', ')" }
if ($unexpected.Count -gt 0) { throw "Audited Noto bundle contains unexpected files: $($unexpected -join ', ')" }

Write-Host 'Font asset policy verification passed: templates contain no fonts; runtime contains only audited Noto CJK fallbacks.'
exit 0
