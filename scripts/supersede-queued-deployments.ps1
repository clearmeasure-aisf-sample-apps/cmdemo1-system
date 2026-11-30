#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Cancels queued deployments to the first environment (tdd) that a newer queued release of the same project supersedes, and
    reports why the queue is deep.

.DESCRIPTION
    Every merge to an application's default branch creates a release that deploys to tdd at once (std-release, the lifecycle). With
    the factory merging every few minutes the tdd queue grew faster than tdd deployed (22 queued on Nov 29, 6:07pm PT; dashboard
    releases waited 1.5 hours), and every queued older release still ran in full before the newest one.

    Rule (never loosens a gate):
      - only tasks in state Queued, only deployments to the first environment of system.json, only when a newer release of the same
        project is queued to the same environment: that one deploys and runs every step and gate; the older one never started;
      - an Executing or Cancelling task is never touched; each task's state is read again right before its cancel;
      - uat and prod are never touched here (ui-auto-promote promotes one release at a time).
    -DryRun lists what it would cancel. The report (queue depth, queue wait and run time of recent tdd deployments, what executes)
    goes to the log and to $env:GITHUB_STEP_SUMMARY.

    Credentials: OctopusDeploy/login (OIDC, the system's service account) sets OCTOPUS_ACCESS_TOKEN; no stored secret.

.EXAMPLE
    pwsh -NoProfile -File scripts/supersede-queued-deployments.ps1 -DryRun
#>
[CmdletBinding()]
param([switch] $DryRun, [switch] $LoadOnly, [string] $InspectTask = '')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

function ConvertTo-ReleaseOrder([string] $Version) {
    # 1.0.2290 / 2.4.2956 / 1.0.35.1: numeric parts compared as numbers; a non-numeric tail sorts first.
    $parts = @(($Version -split '[^0-9]+') | Where-Object { $_ -ne '' } | ForEach-Object { [long] $_ })
    while ($parts.Count -lt 4) { $parts += 0 }
    ($parts | Select-Object -First 4 | ForEach-Object { $_.ToString('D12') }) -join '.'
}

function Select-SupersededTask {
    # Queued: @{ TaskId; ProjectId; Project; EnvironmentId; Version; State }. Returns the tasks to cancel, each with SupersededBy, for
    # the given environment only: in every project, every Queued task whose release is older than the newest Queued one.
    param([object[]] $Queued, [string] $EnvironmentId)
    $out = @()
    foreach ($g in @($Queued | Where-Object { $_.State -eq 'Queued' -and $_.EnvironmentId -eq $EnvironmentId } | Group-Object ProjectId)) {
        $sorted = @($g.Group | Sort-Object { ConvertTo-ReleaseOrder $_.Version } -Descending)
        $newest = $sorted[0]
        foreach ($t in @($sorted | Select-Object -Skip 1)) {
            if ((ConvertTo-ReleaseOrder $t.Version) -lt (ConvertTo-ReleaseOrder $newest.Version)) {
                $out += @{ TaskId = $t.TaskId; Project = $t.Project; Version = $t.Version; SupersededBy = $newest.Version; SupersedingTask = $newest.TaskId }
            }
        }
    }
    $out
}

function Get-ActivityStep([object[]] $Nodes, [int] $Depth) {
    # Name=Status of each activity whose name is a step ("Step 3: Smoke" or "Smoke"), searched three levels down.
    foreach ($n in @($Nodes | Where-Object { $null -ne $_ })) {
        $name = [string] $n.Name
        if ($Depth -gt 0 -and $name -match '^Step \d+: ' -and $n.PSObject.Properties['Status']) { "$name=$($n.Status)" }
        if ($Depth -lt 3 -and $n.PSObject.Properties['Children']) { Get-ActivityStep -Nodes @($n.Children) -Depth ($Depth + 1) }
    }
}

function Get-ActivityLine([object[]] $Nodes, [string] $Pattern) {
    # Log lines (first 300 characters) anywhere in the activity tree that match Pattern: what Smoke, Revert deployable and
    # Verify revert said, e.g. "Smoke passed on <url>: serves dashboard 1.0.2240".
    foreach ($n in @($Nodes | Where-Object { $null -ne $_ })) {
        if ($n.PSObject.Properties['LogElements']) {
            foreach ($e in @($n.LogElements)) { $m = [string] $e.MessageText; if ($m -match $Pattern) { $m.Substring(0, [Math]::Min(300, $m.Length)) } }
        }
        if ($n.PSObject.Properties['Children']) { Get-ActivityLine -Nodes @($n.Children) -Pattern $Pattern }
    }
}

function Get-MinuteSpan($From, $To) { if ($From -and $To) { [Math]::Round(([datetime] $To - [datetime] $From).TotalMinutes, 1) } else { $null } }

if ($LoadOnly) { return }

$root = Split-Path -Parent $PSScriptRoot
$system = Get-Content -LiteralPath (Join-Path $root 'system.json') -Raw | ConvertFrom-Json -AsHashtable
$octopus = ([string] $system.octopus.url).TrimEnd('/'); $space = [string] $system.octopus.spaceId
$first = [string] $system.environments[0].name
function Invoke-Octopus([string] $Path, [string] $Method = 'Get') {
    Invoke-RestMethod -Uri "$octopus$Path" -Method $Method -Headers @{ Authorization = "Bearer $env:OCTOPUS_ACCESS_TOKEN" } -TimeoutSec 60
}

$envs = @((Invoke-Octopus "/api/$space/environments/all"))
$tdd = @($envs | Where-Object { $_.Name -eq $first })[0]
if (-not $tdd) { throw "Environment $first is not in space $space." }
$projectNames = @{}
function Get-ProjectName([string] $Id) {
    if (-not $projectNames.ContainsKey($Id)) { $projectNames[$Id] = [string] (Invoke-Octopus "/api/$space/projects/$Id").Name }
    $projectNames[$Id]
}
$envNames = @{}; foreach ($e in $envs) { $envNames[$e.Id] = $e.Name }

function Get-DeployTaskList([string] $States, [int] $Take) {
    @((Invoke-Octopus "/api/$space/tasks?name=Deploy&states=$States&take=$Take").Items)
}
$releaseCache = @{}
function Get-TaskDeployment($Task) {
    $d = Invoke-Octopus "/api/$space/deployments/$($Task.Arguments.DeploymentId)"
    if (-not $releaseCache.ContainsKey($d.ReleaseId)) { $releaseCache[$d.ReleaseId] = (Invoke-Octopus "/api/$space/releases/$($d.ReleaseId)").Version }
    @{ TaskId = $Task.Id; ProjectId = $d.ProjectId; Project = (Get-ProjectName $d.ProjectId); EnvironmentId = $d.EnvironmentId
       Environment = $envNames[$d.EnvironmentId]; Version = $releaseCache[$d.ReleaseId]; State = $Task.State
       Queued = $Task.QueueTime; Started = $Task.StartTime; Completed = $Task.CompletedTime }
}

$queued = @(Get-DeployTaskList 'Queued' 200 | ForEach-Object { Get-TaskDeployment $_ })
$executing = @(Get-DeployTaskList 'Executing,Cancelling' 50 | ForEach-Object { Get-TaskDeployment $_ })
$done = @(Get-DeployTaskList 'Success,Failed,TimedOut,Canceled' 40 | ForEach-Object { Get-TaskDeployment $_ } | Where-Object { $_.EnvironmentId -eq $tdd.Id })
$allExecuting = @((Invoke-Octopus "/api/$space/tasks?states=Executing,Cancelling&take=50").Items)

$report = [Collections.Generic.List[string]]::new()
$report.Add("### $first deployment queue ($(Get-Date -AsUTC -Format 'yyyy-MM-dd HH:mm') UTC)")
$report.Add("Queued: $(@($queued | Where-Object EnvironmentId -eq $tdd.Id).Count) in $first, $($queued.Count) in all environments. Executing tasks in the space: $($allExecuting.Count) ($(@($allExecuting | ForEach-Object { "$($_.Name): $($_.Description)" }) -join '; ')).")
foreach ($g in @($queued | Where-Object EnvironmentId -eq $tdd.Id | Group-Object Project)) {
    $report.Add("- $($g.Name): $($g.Count) queued ($(@($g.Group | Sort-Object { ConvertTo-ReleaseOrder $_.Version } | ForEach-Object Version) -join ', '))")
}
$report.Add('')
$report.Add("Recent $first deployments (queue wait / run, minutes):")
foreach ($t in @($done | Sort-Object Completed -Descending | Select-Object -First 15)) {
    $report.Add("- $($t.Project) $($t.Version) $($t.State): waited $(Get-MinuteSpan $t.Queued $t.Started), ran $(Get-MinuteSpan $t.Started $t.Completed)")
}
$inspect = @($done | Where-Object { $_.State -eq 'Failed' } | Sort-Object Completed -Descending | Select-Object -First 3)
if ($InspectTask) { $inspect = @(Get-TaskDeployment (Invoke-Octopus "/api/$space/tasks/$InspectTask")) + $inspect }
$inspect = @($inspect | Group-Object { $_.TaskId } | ForEach-Object { $_.Group[0] })
foreach ($t in $inspect) {
    # Step outcomes of a recent failed tdd deployment (e.g. the rollback drill: Smoke failed, Revert deployable and Verify revert ran).
    $details = Invoke-Octopus "/api/$space/tasks/$($t.TaskId)/details?verbose=true"
    $steps = @(Get-ActivityStep -Nodes @($details.ActivityLogs) -Depth 0)
    if ($steps.Count -eq 0) { $steps = @("(no step activity; keys: $(@($details.PSObject.Properties.Name) -join ','); activity logs: $(@($details.ActivityLogs).Count))") }
    $report.Add("- steps of $($t.Project) $($t.Version) ($($t.TaskId), $($t.State)): $($steps -join '; ')")
    foreach ($line in @(Get-ActivityLine -Nodes @($details.ActivityLogs) -Pattern '(Smoke passed|Smoke failed|Rollback drill|serves |Putting|Nothing to put back|Nothing was put back|Reverted|not as expected)')) { $report.Add("  - $line") }
}
foreach ($t in $executing) { $report.Add("- executing: $($t.Project) $($t.Version) in $($t.Environment) since $($t.Started) (waited $(Get-MinuteSpan $t.Queued $t.Started))") }

$cancel = @(Select-SupersededTask -Queued $queued -EnvironmentId $tdd.Id)
$report.Add('')
$report.Add("Superseded queued $first deployments: $($cancel.Count)$(if ($DryRun) { ' (dry run: none cancelled)' })")
$canceled = 0
foreach ($c in $cancel) {
    $line = "$($c.Project) $($c.Version) ($($c.TaskId)), superseded by $($c.SupersededBy) ($($c.SupersedingTask))"
    if ($DryRun) { $report.Add("- would cancel $line"); continue }
    $state = [string] (Invoke-Octopus "/api/$space/tasks/$($c.TaskId)").State
    if ($state -ne 'Queued') { $report.Add("- left alone (now $state): $line"); continue }
    try { Invoke-Octopus "/api/$space/tasks/$($c.TaskId)/cancel" 'Post' | Out-Null; $canceled++; $report.Add("- cancelled $line") }
    catch { $report.Add("- cancel REFUSED for ${line}: $($_.Exception.Message)"); $script:refused = $true }
}
$report.Add("Queue depth in ${first}: $(@($queued | Where-Object EnvironmentId -eq $tdd.Id).Count) before, $(@($queued | Where-Object EnvironmentId -eq $tdd.Id).Count - $canceled) after.")
$text = $report -join "`n"
Write-Host $text
if ($env:GITHUB_STEP_SUMMARY) { $text | Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY }
if (Get-Variable -Name refused -Scope Script -ErrorAction SilentlyContinue) { throw 'Octopus refused a cancel (the service account needs TaskCancel in the first environment).' }
