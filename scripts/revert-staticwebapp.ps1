#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Puts the previous version of a static site back when its deployment failed (pipeline standard D10).

.DESCRIPTION
    Step "Revert deployable" of an Octopus project <slug>-<deployable> with hosting "staticwebapp", on failure only,
    before "Verify revert" and "Revert pin". octopus/projects.tf joins scripts/github-token.ps1, this file and
    scripts/deploy-staticwebapp.ps1 into one script body: this file finds the previous version's site and hands its
    folder and version to the deployment below it, which deploys it exactly as "Update deployable" deploys a release.

    The previous version is Pin version's PreviousVersion, MAJOR.MINOR.<run number> of the application's build
    workflow (system.json deployables[].buildWorkflow, default build.yml) on its default branch. Its site is that run's
    artifact <deployable>-site (system.json deployables[].siteArtifact), the same files the release zip was made of.
    It is read with the step's GitHub App token (no new credential; the application repositories are public).
    Nothing to put back (no pin committed, no previous version): output Reverted False, and the step passes.
#>
# No param block: joined with scripts/github-token.ps1 before it and scripts/deploy-staticwebapp.ps1 after it.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$revertFailStep = if (Test-Path -LiteralPath function:Fail-Step) { ${function:Fail-Step} } else { $null }
function Fail-Revert {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '')]
    param([string] $Message)
    Write-Host $Message
    if ($revertFailStep) { & $revertFailStep $Message }
    exit -1
}

$revertRepository = [string] $OctopusParameters['System.Repository']
$revertDeployable = [string] $OctopusParameters['Deployable.Name']
$revertPinned = [string] $OctopusParameters['Octopus.Action[Pin version].Output.Pinned']
$revertPrevious = [string] $OctopusParameters['Octopus.Action[Pin version].Output.PreviousVersion']
if ($revertPinned -ne 'True' -or -not $revertPrevious) {
    Set-OctopusVariable -name 'Reverted' -value 'False'
    Write-Highlight "Nothing to put back: this deployment committed no pin, or the environment ran no earlier version."
    exit 0
}

$revertToken = Get-SystemGitHubToken -Permission @{ contents = 'read'; actions = 'read' }
$revertHeaders = @{ Authorization = "Bearer $revertToken"; Accept = 'application/vnd.github+json'; 'X-GitHub-Api-Version' = '2022-11-28' }
try {
    $systemFile = Invoke-RestMethod -Uri "https://api.github.com/repos/$revertRepository/contents/system.json?ref=main" -Headers $revertHeaders
    $revertSystem = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(($systemFile.content -replace '\s', ''))) | ConvertFrom-Json -AsHashtable
    $app = @($revertSystem.deployables | Where-Object { $_.name -eq $revertDeployable }) | Select-Object -First 1
    if (-not $app) { Fail-Revert "system.json on main has no deployable $revertDeployable." }
    $appRepo = "$($revertSystem.system.githubOrg)/$($app.repository)"
    $workflow = if ($app.ContainsKey('buildWorkflow')) { [string] $app.buildWorkflow } else { 'build.yml' }
    $artifactName = if ($app.ContainsKey('siteArtifact')) { [string] $app.siteArtifact } else { "$revertDeployable-site" }
    $runNumber = [int] ($revertPrevious.Split('.')[-1])
    $branch = [string] (Invoke-RestMethod -Uri "https://api.github.com/repos/$appRepo" -Headers $revertHeaders).default_branch

    $run = $null
    for ($page = 1; $page -le 10 -and -not $run; $page++) {
        $runs = Invoke-RestMethod -Uri "https://api.github.com/repos/$appRepo/actions/workflows/$workflow/runs?branch=$branch&status=success&per_page=100&page=$page" -Headers $revertHeaders
        $run = @($runs.workflow_runs | Where-Object { [int] $_.run_number -eq $runNumber }) | Select-Object -First 1
        if (@($runs.workflow_runs).Count -eq 0 -or (@($runs.workflow_runs | ForEach-Object { [int] $_.run_number }) | Measure-Object -Minimum).Minimum -lt $runNumber) { break }
    }
    if (-not $run) { Fail-Revert "No successful $workflow run number $runNumber on $branch of ${appRepo}: the site of $revertDeployable $revertPrevious cannot be found to put it back." }
    $artifacts = Invoke-RestMethod -Uri "https://api.github.com/repos/$appRepo/actions/runs/$($run.id)/artifacts?name=$artifactName" -Headers $revertHeaders
    $artifact = @($artifacts.artifacts | Where-Object { $_.name -eq $artifactName -and -not $_.expired }) | Select-Object -First 1
    if (-not $artifact) { Fail-Revert "Run $($run.html_url) has no unexpired artifact ${artifactName}: $revertDeployable $revertPrevious cannot be put back." }

    $revertStage = Join-Path ([IO.Path]::GetTempPath()) "revert-$revertDeployable-$revertPrevious"
    $zip = "$revertStage.zip"
    Remove-Item -LiteralPath $revertStage, $zip -Recurse -Force -ErrorAction SilentlyContinue
    Invoke-WebRequest -Uri $artifact.archive_download_url -Headers $revertHeaders -OutFile $zip -TimeoutSec 300
    Expand-Archive -LiteralPath $zip -DestinationPath $revertStage -Force
}
catch {
    Fail-Revert "Revert deployable could not fetch $revertDeployable ${revertPrevious}: $($_.Exception.Message)"
}
finally { $revertToken = $null }

if (-not (Test-Path -LiteralPath (Join-Path $revertStage 'index.html'))) { Fail-Revert "The artifact of $revertDeployable $revertPrevious has no index.html at its root." }
Write-Highlight "Putting $revertDeployable $revertPrevious back: site of $($run.html_url) (artifact $artifactName)."
Set-OctopusVariable -name 'Reverted' -value 'True'
$env:STATIC_SITE_REVERT_FOLDER = $revertStage
$env:STATIC_SITE_REVERT_VERSION = $revertPrevious
# scripts/deploy-staticwebapp.ps1 follows in this script body and deploys that folder as version $revertPrevious.
