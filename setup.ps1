param(
    [switch]$Dev,
    [switch]$DryRun,
    [switch]$PruneCache
)

$syncArgs = @()
if ($Dev) { $syncArgs += '--dev' }
if ($DryRun) {
    $syncArgs += '--dry-run'
    if ($PruneCache) { $syncArgs += '--prune-cache' }
}

uv run --no-project python (Join-Path $PSScriptRoot 'scripts/sync_env.py') @syncArgs
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    exit $exitCode
}

if ($PruneCache -and -not $DryRun) {
    Write-Output 'uv cache prune'
    uv cache prune
    exit $LASTEXITCODE
}

exit 0
