param(
    [switch]$Dev,
    [switch]$DryRun,
    [switch]$PruneCache
)

$syncArgs = @()
if ($Dev) { $syncArgs += '--dev' }
if ($DryRun) { $syncArgs += '--dry-run' }
if ($PruneCache) { $syncArgs += '--prune-cache' }

uv run --no-project python (Join-Path $PSScriptRoot 'scripts/sync_env.py') @syncArgs
exit $LASTEXITCODE
