#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Validates bootstrap/deploy-identity-seed.parameters.json against pipeline expectations for cmdemo1-recommendations OIDC.
#>
[CmdletBinding()]
param(
    [string] $Root = (Split-Path -Parent $PSScriptRoot)
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    if ($Actual -ceq $Expected) { Write-Host "PASS $Name" }
    else { Write-Host "FAIL ${Name}: expected '$Expected', got '$Actual'"; $script:failures++ }
}

function Test-True([string] $Name, [bool] $Condition) {
    if ($Condition) { Write-Host "PASS $Name" }
    else { Write-Host "FAIL $Name"; $script:failures++ }
}

$parametersFile = Join-Path $Root 'bootstrap' 'deploy-identity-seed.parameters.json'
$workflowFile = Join-Path $Root '.github' 'workflows' 'deploy-identity-seed.yml'
$applyFile = Join-Path $Root 'scripts' 'apply-deploy-identity-seed.ps1'

Test-True 'deploy-identity-seed.parameters.json exists' (Test-Path -LiteralPath $parametersFile)
Test-True 'deploy-identity-seed workflow exists' (Test-Path -LiteralPath $workflowFile)
Test-True 'apply-deploy-identity-seed.ps1 exists' (Test-Path -LiteralPath $applyFile)

$parameters = Get-Content -LiteralPath $parametersFile -Raw | ConvertFrom-Json -AsHashtable
$prefixes = $parameters.parameters.githubSubjectPrefixes.value
$named = $parameters.parameters.acrPushNamedRepositories.value

$recommendationsPrefix = 'repo:clearmeasure-aisf-sample-apps@267457105/cmdemo1-recommendations@1482582689'
Test-Case 'githubSubjectPrefixes cmdemo1-recommendations' ([string] $prefixes['cmdemo1-recommendations']) $recommendationsPrefix
Test-Case 'acrPushNamedRepositories recommendations' ([string] $named['recommendations']) 'cmdemo1-recommendations'

$workflowText = Get-Content -LiteralPath $workflowFile -Raw
Test-True 'workflow runs Octopus trust without Azure' ($workflowText -match 'apply-deploy-identity-seed\.ps1 -SkipAzure')
Test-True 'workflow patches acr OIDC in deploy-identity-seed environment' ($workflowText -match 'environment:\s*deploy-identity-seed')
Test-True 'workflow has subscription seed fallback on octopus environment' ($workflowText -match 'environment:\s*octopus')

$defaultBranch = $parameters.parameters.acrPushDefaultBranchRepositories.value
Test-Case 'acrPushDefaultBranchRepositories recommendations' ([string] $defaultBranch['recommendations']) 'cmdemo1-recommendations'

$groupTemplate = Join-Path $Root 'bootstrap' 'deploy-identity-acr-fic.bicep'
Test-True 'deploy-identity-acr-fic.bicep exists' (Test-Path -LiteralPath $groupTemplate)

$applyText = Get-Content -LiteralPath $applyFile -Raw
Test-True 'apply script references parameters file' ($applyText -match 'deploy-identity-seed\.parameters\.json')
Test-True 'apply script sets Octopus release subject' ($applyText -match ':environment:release')
Test-True 'apply script supports group acr patch' ($applyText -match 'GroupAcrPatchOnly')

if ($failures -gt 0) {
    Write-Host "$failures deploy-identity seed check(s) failed."
    exit 1
}
Write-Host 'All deploy-identity seed checks passed.'