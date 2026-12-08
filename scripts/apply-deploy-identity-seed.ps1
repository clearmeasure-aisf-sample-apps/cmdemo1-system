#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Re-applies bootstrap/seed.bicep for deploy-identity OIDC (ACR push federated credentials) and ensures Octopus release identities exist.

.DESCRIPTION
    Reads bootstrap/deploy-identity-seed.parameters.json and runs an incremental subscription deployment of
    bootstrap/seed.bicep, then adds any missing GitHub OIDC identities on the cmdemo1-github service account for
    repositories listed under acrPushNamedRepositories (subject <prefix>:environment:release). Safe to re-run.
#>
[CmdletBinding()]
param(
    [string] $Root = (Split-Path -Parent $PSScriptRoot),
    [switch] $SkipAzure,
    [switch] $SkipOctopus,
    [switch] $GroupAcrPatchOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$env:AZURE_BICEP_CHECK_VERSION = 'false'

function Fail-Step([string] $Message) {
    Write-Error $Message
    exit 1
}

$parametersFile = Join-Path $Root 'bootstrap' 'deploy-identity-seed.parameters.json'
$templateFile = Join-Path $Root 'bootstrap' 'seed.bicep'
$systemFile = Join-Path $Root 'system.json'

if (-not (Test-Path -LiteralPath $parametersFile)) { Fail-Step "Missing $parametersFile" }
if (-not (Test-Path -LiteralPath $templateFile)) { Fail-Step "Missing $templateFile" }
if (-not (Test-Path -LiteralPath $systemFile)) { Fail-Step "Missing $systemFile" }

$parameters = Get-Content -LiteralPath $parametersFile -Raw | ConvertFrom-Json -AsHashtable
$slug = [string] $parameters.parameters.slug.value
$location = [string] $parameters.parameters.location.value
$subscriptionId = [string] (Get-Content -LiteralPath $systemFile -Raw | ConvertFrom-Json).azure.subscriptionId

if ([string]::IsNullOrWhiteSpace($subscriptionId)) { Fail-Step 'system.json azure.subscriptionId is required.' }

if ($GroupAcrPatchOnly) {
  if ($SkipAzure) { Fail-Step '-GroupAcrPatchOnly cannot be combined with -SkipAzure.' }

  $groupTemplate = Join-Path $Root 'bootstrap' 'deploy-identity-acr-fic.bicep'
  if (-not (Test-Path -LiteralPath $groupTemplate)) { Fail-Step "Missing $groupTemplate" }

  $nonprodGroup = [string] $parameters.parameters.nonprodResourceGroupName.value
  if ([string]::IsNullOrWhiteSpace($nonprodGroup)) { Fail-Step 'nonprodResourceGroupName is required for -GroupAcrPatchOnly.' }

  $prefixes = $parameters.parameters.githubSubjectPrefixes.value
  $named = $parameters.parameters.acrPushNamedRepositories.value
  $defaultBranch = @{}
  if ($parameters.parameters.ContainsKey('acrPushDefaultBranchRepositories')) {
    $defaultBranch = $parameters.parameters.acrPushDefaultBranchRepositories.value
  }

  $namedSubjects = @{}
  foreach ($entry in $named.GetEnumerator()) {
    $repository = [string] $entry.Value
    if (-not $prefixes.ContainsKey($repository)) { Fail-Step "githubSubjectPrefixes has no entry for named repository $repository." }
    $namedSubjects[$entry.Key] = "$($prefixes[$repository]):environment:release"
  }

  $defaultBranchSubjects = @{}
  foreach ($entry in $defaultBranch.GetEnumerator()) {
    $repository = [string] $entry.Value
    if (-not $prefixes.ContainsKey($repository)) { Fail-Step "githubSubjectPrefixes has no entry for default-branch repository $repository." }
    $defaultBranchSubjects[$entry.Key] = "$($prefixes[$repository]):ref:refs/heads/master"
  }

  $patchParams = @{
    '$schema' = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#'
    contentVersion = '1.0.0.0'
    parameters = @{
      slug = @{ value = $slug }
      githubIssuer = @{ value = 'https://token.actions.githubusercontent.com' }
      audience = @{ value = 'api://AzureADTokenExchange' }
      acrPushNamedSubjects = @{ value = $namedSubjects }
      acrPushDefaultBranchSubjects = @{ value = $defaultBranchSubjects }
    }
  }
  $patchFile = Join-Path $env:RUNNER_TEMP "deploy-identity-acr-fic-$(Get-Random).parameters.json"
  $patchParams | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $patchFile -Encoding utf8

  Write-Host "Patching acr-push federated credentials in $nonprodGroup..."
  az account set --subscription $subscriptionId
  $deploymentName = "seed-$slug-acr-fic-$(Get-Date -Format 'yyyyMMddHHmmss')"
  az deployment group create --name $deploymentName --resource-group $nonprodGroup `
    --template-file $groupTemplate --parameters "@$patchFile" --output none
  Remove-Item -LiteralPath $patchFile -Force -ErrorAction SilentlyContinue
  Write-Host "Azure group deployment $deploymentName finished."
}
elseif (-not $SkipAzure) {
  Write-Host "Applying seed deployment seed-$slug for deploy-identity OIDC..."
  az account set --subscription $subscriptionId
  $deploymentName = "seed-$slug-deploy-identity-$(Get-Date -Format 'yyyyMMddHHmmss')"
  az deployment sub create --name $deploymentName --location $location `
    --template-file $templateFile --parameters "@$parametersFile" --output none
  Write-Host "Azure seed deployment $deploymentName finished."
}

if (-not $SkipOctopus) {
    $system = Get-Content -LiteralPath $systemFile -Raw | ConvertFrom-Json
    $octopusUrl = [string] $system.octopus.url
    $configuredServiceAccountId = [string] $system.octopus.serviceAccountId
    $serviceAccountApiId = [string] $system.octopus.serviceAccountApiId
    $spaceId = [string] $system.octopus.spaceId
    $prefixes = $parameters.parameters.githubSubjectPrefixes.value
    $named = $parameters.parameters.acrPushNamedRepositories.value
    $githubIssuer = 'https://token.actions.githubusercontent.com'

    if ([string]::IsNullOrWhiteSpace($octopusUrl)) { Fail-Step 'system.json octopus.url is required.' }
    if ([string]::IsNullOrWhiteSpace($configuredServiceAccountId)) { Fail-Step 'system.json octopus.serviceAccountId is required.' }
    if ([string]::IsNullOrWhiteSpace($spaceId)) { Fail-Step 'system.json octopus.spaceId is required for Octopus OIDC identities.' }

    $octopusKey = $env:OCTOPUS_API_KEY
    if ([string]::IsNullOrWhiteSpace($octopusKey)) { Fail-Step 'OCTOPUS_API_KEY is required for Octopus OIDC identities.' }

    $headers = @{
        'X-Octopus-ApiKey' = $octopusKey
        'Accept'           = 'application/json'
        'Octopus-SpaceId'  = $spaceId
    }

    if (-not [string]::IsNullOrWhiteSpace($serviceAccountApiId) -and $serviceAccountApiId -match '^Users-\d+$') {
        $serviceAccountId = $serviceAccountApiId
    }
    elseif ($configuredServiceAccountId -match '^Users-\d+$') {
        $serviceAccountId = $configuredServiceAccountId
    }
    else {
        $users = @(Invoke-RestMethod -Uri "$octopusUrl/api/users/all" -Headers $headers -Method Get)
        $match = @($users | Where-Object {
                $_.Id -eq $configuredServiceAccountId -or
                ($_.ExternalId -and [string] $_.ExternalId -eq $configuredServiceAccountId) -or
                ([string] $_.Username -eq "${slug}-github")
            } | Select-Object -First 1)
        if ($match.Count -eq 0) {
            Fail-Step "Could not resolve Octopus service account $configuredServiceAccountId in $spaceId."
        }
        $serviceAccountId = [string] $match[0].Id
        Write-Host "Resolved Octopus service account $configuredServiceAccountId to $serviceAccountId in $spaceId."
    }

    $listUri = "$octopusUrl/api/serviceaccounts/$serviceAccountId/oidcidentities/v1?skip=0&take=100"
    $identities = Invoke-RestMethod -Uri $listUri -Headers $headers -Method Get
    $oidcAudience = $configuredServiceAccountId

    foreach ($entry in $named.GetEnumerator()) {
        $repository = [string] $entry.Value
        if (-not $prefixes.ContainsKey($repository)) {
            Fail-Step "githubSubjectPrefixes has no entry for named repository $repository."
        }
        $subject = "$($prefixes[$repository]):environment:release"
        $identityName = "$repository-release"
        $exists = @($identities.OidcIdentities | Where-Object { $_.Subject -eq $subject -and $_.Issuer -eq $githubIssuer })
        if ($exists.Count -gt 0) {
            Write-Host "Octopus OIDC identity already trusts $subject"
            continue
        }
        $name = if (@($identities.OidcIdentities | Where-Object { $_.Name -eq $identityName })) { "$identityName-id" } else { $identityName }
        $body = @{
            ServiceAccountId = $serviceAccountId
            Name             = $name
            Issuer           = $githubIssuer
            Subject          = $subject
            Audience         = $oidcAudience
        }
        Invoke-RestMethod -Uri "$octopusUrl/api/serviceaccounts/$serviceAccountId/oidcidentities/create/v1" `
            -Headers $headers -Method Post -Body ($body | ConvertTo-Json) -ContentType 'application/json' | Out-Null
        Write-Host "Octopus OIDC identity created: $subject (name $name)"
        $identities = Invoke-RestMethod -Uri $listUri -Headers $headers -Method Get
    }
}

Write-Host 'Deploy-identity seed apply finished.'