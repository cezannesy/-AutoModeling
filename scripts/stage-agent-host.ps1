$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$target = Join-Path $root 'build-cache\agent-host-deploy'
$resolvedTarget = [IO.Path]::GetFullPath($target)
$resolvedCache = [IO.Path]::GetFullPath((Join-Path $root 'build-cache')).TrimEnd('\') + '\'
if (-not $resolvedTarget.StartsWith($resolvedCache, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Unsafe Agent Host staging path: $resolvedTarget"
}
if (Test-Path -LiteralPath $target) {
    Remove-Item -LiteralPath $target -Recurse -Force
}
Push-Location $root
try {
    & pnpm build:agent-host
    if ($LASTEXITCODE -ne 0) { throw 'Agent Host TypeScript build failed.' }
    # node-linker=hoisted is REQUIRED, not a preference. pnpm's default layout
    # links every top-level package to its .pnpm virtual store entry, and on
    # Windows those links are junctions holding ABSOLUTE paths into this build
    # tree. electron-builder copies reparse points verbatim, so the packaged
    # app shipped 275 links pointing back at build-cache/ — a directory that is
    # gitignored and never distributed. The release then only ran on the build
    # machine; anywhere else (or after cleaning build-cache) importing
    # @openai/codex-sdk and @anthropic-ai/claude-agent-sdk fails and every agent
    # run dies at startup. Hoisting writes real directories instead.
    & pnpm --filter '@mas/agent-host' --prod deploy --legacy --config.node-linker=hoisted $target
    if ($LASTEXITCODE -ne 0) { throw 'Agent Host production dependency deployment failed.' }
} finally {
    Pop-Location
}
if (-not (Test-Path -LiteralPath (Join-Path $target 'dist\index.js') -PathType Leaf)) {
    throw 'Staged Agent Host entrypoint is missing.'
}
# Fail the build rather than shipping a release that silently depends on this
# machine's build tree. Enumerate without following reparse points so a link
# cycle cannot hang the scan.
$modules = Join-Path $target 'node_modules'
if (Test-Path -LiteralPath $modules) {
    $dangling = [Collections.Generic.List[string]]::new()
    $pending = [Collections.Generic.Queue[string]]::new()
    $pending.Enqueue($modules)
    while ($pending.Count -gt 0) {
        $current = $pending.Dequeue()
        foreach ($entry in [IO.Directory]::EnumerateDirectories($current)) {
            $attributes = [IO.File]::GetAttributes($entry)
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                $dangling.Add($entry.Substring($target.Length).TrimStart('\'))
            } else {
                $pending.Enqueue($entry)
            }
        }
    }
    if ($dangling.Count -gt 0) {
        $sample = ($dangling | Select-Object -First 5) -join '; '
        throw "Staged Agent Host still contains $($dangling.Count) link(s); the release would not be self-contained: $sample"
    }
}
foreach ($required in @('@openai\codex-sdk', '@anthropic-ai\claude-agent-sdk')) {
    if (-not (Test-Path -LiteralPath (Join-Path $modules $required) -PathType Container)) {
        throw "Staged Agent Host is missing the $required runtime package."
    }
}
Write-Host "Agent Host staged at $target (self-contained, no links)"
