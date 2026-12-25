param([ValidateRange(1, 20)][int]$Count = 5, [ValidateRange(1, 170)][int]$RetryBudget = 120)
# Kill the current Primary, verify, let the node rejoin, repeat. Stops at the first failure and keeps its evidence.
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$batch = 'repeat-' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
New-Item -ItemType Directory -Path "results/$batch" | Out-Null
$runs = @()
try {
    for ($i = 1; $i -le $Count; $i++) {
        $known = @(Get-ChildItem results -Directory -Filter 'primary-*' | ForEach-Object Name)
        try { & "$PSScriptRoot/primary_failover.ps1" -RetryBudget $RetryBudget | Out-Null }
        finally {
            # Record the run even when it failed, so the aggregate cannot hide it.
            $run = Get-ChildItem results -Directory -Filter 'primary-*' | Where-Object Name -notin $known | Select-Object -First 1
            if ($run) { $runs += $run.Name; $runs | Set-Content "results/$batch/runs.txt" -Encoding ascii }
        }
        $summary = Get-Content "results/$($run.Name)/failover-summary.json" -Raw | ConvertFrom-Json
        Write-Output "[$i/$Count] $($run.Name) $($summary.target) -> $($summary.new_primary) write resume $($summary.application_recovery_observed_seconds)s"
        & "$PSScriptRoot/rejoin_node.ps1" -Node $summary.target -Observer $summary.new_primary -WorkloadRun $run.Name | Out-Null
        if ($i -lt $Count) { Start-Sleep -Seconds 15 }
    }
} finally {
    if ($runs) { & docker compose run --rm workload python -m workload.analyze_repeats "results/$batch" }
}
