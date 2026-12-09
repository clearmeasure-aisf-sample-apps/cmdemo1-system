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

# Environment identities without the subscription seed (scripts/apply-environment-identities.ps1).
$identitiesFile = Join-Path $Root 'scripts' 'apply-environment-identities.ps1'
Test-True 'apply-environment-identities.ps1 exists' (Test-Path -LiteralPath $identitiesFile)
. $identitiesFile -LoadOnly

Test-True 'workflow runs environment identities in deploy-identity-seed' ($workflowText -match '(?s)environment-identities:.*?environment:\s*deploy-identity-seed')
Test-True 'workflow signs in as deploy-prod from system.json' ($workflowText -match "azure\.identities\.deploy\.prod\.clientId")
Test-True 'workflow watches apply-environment-identities.ps1' ($workflowText -match '- scripts/apply-environment-identities\.ps1')

$projects = @($parameters.parameters.octopusProjectSlugs.value)
Test-Case 'octopusProjectSlugs are the live projects' ($projects -join ',') 'cmdemo1-system,cmdemo1-ui,cmdemo1-dashboard,cmdemo1-recommend'
$prodSubjects = @($parameters.parameters.githubDeployProdSubjects.value)
Test-Case 'deploy-prod trusts only the deploy-identity-seed environment' ($prodSubjects -join ',') 'repo:clearmeasure-aisf-sample-apps@267457105/cmdemo1-system@1402687264:environment:deploy-identity-seed'

$planned = @($parameters.parameters.environments.value)
$system = Get-Content -LiteralPath (Join-Path $Root 'system.json') -Raw | ConvertFrom-Json -AsHashtable
foreach ($e in $system.environments) {
    $entry = @($planned | Where-Object { $_.name -ceq $e.name })
    Test-True "system.json environment $($e.name) is planned with tier $($e.tier)" ($entry.Count -eq 1 -and $entry[0].tier -ceq $e.tier)
}
foreach ($tier in 'nonprod', 'prod') {
    $count = @($planned | Where-Object { $_.tier -ceq $tier }).Count * $projects.Count + 1
    Test-True "deploy-$tier federated credentials fit 20 ($count)" ($count -le 20)
}

Test-Case 'credential name' (Get-OctopusCredentialName -Slug 'cmdemo1' -Environment 'staging' -Project 'cmdemo1-ui') 'octopus-staging-ui'
Test-Case 'subject' (Get-OctopusDeploySubject -SpaceSlug 'cmdemo1-demo' -Project 'cmdemo1-ui' -Environment 'staging') 'space:cmdemo1-demo:project:cmdemo1-ui:environment:staging'
$existing = @(
    @{ name = 'octopus-0'; issuer = 'https://clearmeasure.octopus.app'; subject = 'space:cmdemo1-demo:project:cmdemo1-system:environment:prod' }
    @{ name = 'github-deploy-0'; issuer = 'https://token.actions.githubusercontent.com'; subject = 'repo:x:environment:deploy-identity-seed' }
)
$missing = Get-MissingCredential -Slug 'cmdemo1' -SpaceSlug 'cmdemo1-demo' -Issuer 'https://clearmeasure.octopus.app/' -Environments @('prod', 'staging') -Projects @('cmdemo1-system', 'cmdemo1-ui') -Existing $existing
Test-Case 'missing credentials skip a trusted subject under any name' (@($missing | ForEach-Object { $_.name }) -join ',') 'octopus-prod-ui,octopus-staging-system,octopus-staging-ui'
$none = Get-MissingCredential -Slug 'cmdemo1' -SpaceSlug 'cmdemo1-demo' -Issuer 'https://clearmeasure.octopus.app' -Environments @('prod') -Projects @('cmdemo1-system') -Existing $existing
Test-Case 'nothing missing' @($none).Count 0

$fakeSystem = @{ deployables = @(
        @{ name = 'ui' }
        @{ name = 'recommend'; environments = @('tdd', 'uat') }
        @{ name = 'aisf'; retired = $true }
    ) }
Test-Case 'projects of staging' ((Get-EnvironmentProject -Slug 'cmdemo1' -Projects @('cmdemo1-system', 'cmdemo1-ui', 'cmdemo1-recommend', 'cmdemo1-aisf', 'cmdemo1-other') -System $fakeSystem -Environment 'staging') -join ',') 'cmdemo1-system,cmdemo1-ui'
Test-Case 'projects of uat' ((Get-EnvironmentProject -Slug 'cmdemo1' -Projects @('cmdemo1-system', 'cmdemo1-ui', 'cmdemo1-recommend') -System $fakeSystem -Environment 'uat') -join ',') 'cmdemo1-system,cmdemo1-ui,cmdemo1-recommend'
$scoped = Get-MissingCredential -Slug 'cmdemo1' -SpaceSlug 'cmdemo1-demo' -Issuer 'https://clearmeasure.octopus.app' -Environments @('prod') -Projects @('cmdemo1-system', 'cmdemo1-recommend') -Existing $existing -System $fakeSystem
Test-Case 'no credential for a deployable that is not in the environment' @($scoped).Count 0

# The live repository: every planned environment's credentials as system.json says, no more.
$liveMissing = Get-MissingCredential -Slug 'cmdemo1' -SpaceSlug 'cmdemo1-demo' -Issuer 'https://clearmeasure.octopus.app' -Environments @('prod') -Projects $projects -Existing @() -System $system
Test-Case 'prod credentials from system.json' (@($liveMissing | ForEach-Object { $_.name }) -join ',') 'octopus-prod-system,octopus-prod-ui,octopus-prod-dashboard'

$current = @(
    [ordered]@{ clientId = 'a'; environment = 'tdd'; name = 'id-x-tdd-app'; principalId = 'pa'; resourceId = 'ra' }
    [ordered]@{ clientId = 'c'; environment = 'prod'; name = 'id-x-prod-app'; principalId = 'pc'; resourceId = 'rc' }
)
$apps = @(
    @{ environment = 'prod'; name = 'id-x-prod-app'; clientId = 'other'; principalId = 'other'; resourceId = 'other' }
    @{ environment = 'staging'; name = 'id-x-staging-app'; clientId = 's'; principalId = 'ps'; resourceId = 'rs' }
)
$merged = Merge-SystemApp -Current $current -Apps $apps -Order @('tdd', 'uat', 'staging', 'prod')
Test-Case 'record adds the new environment in planned order' (@($merged.Apps | ForEach-Object { $_.environment }) -join ',') 'tdd,staging,prod'
Test-Case 'record keeps an existing entry' ([string] @($merged.Apps | Where-Object { $_.environment -eq 'prod' })[0].clientId) 'c'
Test-True 'record says changed' $merged.Changed
$same = Merge-SystemApp -Current $current -Apps @($apps[0]) -Order @('tdd', 'prod')
Test-True 'record unchanged when nothing new' (-not $same.Changed)

if ($failures -gt 0) {
    Write-Host "$failures deploy-identity seed check(s) failed."
    exit 1
}
Write-Host 'All deploy-identity seed checks passed.'