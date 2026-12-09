#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Creates what a planned environment needs before its first deployment, per tier, without the subscription seed.

.DESCRIPTION
    The environments come from bootstrap/deploy-identity-seed.parameters.json (environments: every environment the
    system may ever have, with its tier). For each one this makes, idempotently and by name, what bootstrap/seed.bicep
    makes for it (modules/seed-tier.bicep, registry-pull.bicep):

      -Mode Tier -Tier <nonprod|prod>  signed in as id-<slug>-deploy-<tier> (Owner of the tier's resource group):
                 the runtime identity id-<slug>-<env>-app, and one Octopus federated credential per project of
                 octopusProjectSlugs that deploys there (system.json deployables[].environments) on id-<slug>-deploy-<tier> (subject space:<space>:project:<p>:environment:<env>,
                 name octopus-<env>-<project>). A subject the identity already trusts, under any name, is left alone,
                 so the seed's index-named credentials (octopus-0, octopus-1, ...) are never touched.
                 Writes the tier's runtime identities to -AppsPath (JSON, appended).
      -Mode AcrPull                    signed in as id-<slug>-deploy-nonprod (Owner of the group of the registry):
                 AcrPull on the system's registry for every runtime identity in -AppsPath.
      -Mode Record                     no Azure: adds every runtime identity in -AppsPath that system.json
                 azure.identities.apps does not have yet, in the order of the planned environments. Exit code 0;
                 prints "changed=true" when it wrote system.json (the workflow then commits it as the system's App).

    Why not the seed: the subscription-scope apply needs a role at the subscription that no GitHub-trusted identity
    of the system holds (deploy-identity-seed job azure-seed, AuthorizationFailed). Each tier's deploy identity is
    Owner of its own group, and that is all this needs. Nothing here deletes anything.

.EXAMPLE
    ./scripts/apply-environment-identities.ps1 -Mode Tier -Tier prod -AppsPath $env:RUNNER_TEMP/apps.json
#>
[CmdletBinding()]
param(
    [string] $Root = (Split-Path -Parent $PSScriptRoot),
    [ValidateSet('Tier', 'AcrPull', 'Record')]
    [string] $Mode = 'Tier',
    [ValidateSet('nonprod', 'prod')]
    [string] $Tier = 'nonprod',
    [string] $AppsPath = '',
    [switch] $LoadOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

function Write-Step([string] $Message) { Write-Information $Message -InformationAction Continue }

function Get-PlannedEnvironment {
    <# The planned environments of one tier (or every tier with $Tier ''), in the order of the parameters file. #>
    param([Parameter(Mandatory)] $Parameters, [string] $Tier = '')
    @($Parameters.parameters.environments.value | Where-Object { -not $Tier -or [string] $_.tier -ceq $Tier })
}

function Get-OctopusDeploySubject {
    param([Parameter(Mandatory)] [string] $SpaceSlug, [Parameter(Mandatory)] [string] $Project, [Parameter(Mandatory)] [string] $Environment)
    "space:${SpaceSlug}:project:${Project}:environment:${Environment}"
}

function Get-OctopusCredentialName {
    <# octopus-<env>-<project without the "<slug>-" prefix>: unique per identity, stable, at most 120 characters. #>
    param([Parameter(Mandatory)] [string] $Slug, [Parameter(Mandatory)] [string] $Environment, [Parameter(Mandatory)] [string] $Project)
    $short = if ($Project.StartsWith("$Slug-")) { $Project.Substring($Slug.Length + 1) } else { $Project }
    "octopus-$Environment-$short"
}

function Get-EnvironmentProject {
    <# The projects of octopusProjectSlugs that deploy to $Environment: <slug>-system always; <slug>-<deployable> when
       system.json has the deployable, it is not retired, and its "environments" (when it has them) name $Environment.
       A slug with no deployable behind it (not <slug>-system) is left out. #>
    param([Parameter(Mandatory)] [string] $Slug, [string[]] $Projects = @(), [Parameter(Mandatory)] $System, [Parameter(Mandatory)] [string] $Environment)
    @($Projects | Where-Object {
            $project = [string] $_
            if ($project -ceq "$Slug-system") { return $true }
            $deployable = @($System.deployables | Where-Object { "$Slug-$($_.name)" -ceq $project })
            if ($deployable.Count -ne 1) { return $false }
            $d = $deployable[0]
            if ($d.ContainsKey('retired') -and $d.retired -eq $true) { return $false }
            -not $d.ContainsKey('environments') -or @($d.environments) -ccontains $Environment
        })
}

function Get-MissingCredential {
    <# The credentials to create on the tier's deploy identity: one per planned environment and project whose subject
       the identity does not trust yet. $Existing: the identity's credentials (name, issuer, subject). #>
    param(
        [Parameter(Mandatory)] [string] $Slug,
        [Parameter(Mandatory)] [string] $SpaceSlug,
        [Parameter(Mandatory)] [string] $Issuer,
        [string[]] $Environments = @(),
        [string[]] $Projects = @(),
        [object[]] $Existing = @(),
        $System = $null
    )
    $out = [Collections.Generic.List[object]]::new()
    foreach ($environment in $Environments) {
        $environmentProjects = if ($null -ne $System) { @(Get-EnvironmentProject -Slug $Slug -Projects $Projects -System $System -Environment $environment) } else { $Projects }
        foreach ($project in $environmentProjects) {
            $subject = Get-OctopusDeploySubject -SpaceSlug $SpaceSlug -Project $project -Environment $environment
            $trusted = @($Existing | Where-Object { [string] $_.subject -ceq $subject -and ([string] $_.issuer).TrimEnd('/') -ceq $Issuer.TrimEnd('/') })
            if ($trusted.Count -gt 0) { continue }
            $out.Add([ordered]@{ name = (Get-OctopusCredentialName -Slug $Slug -Environment $environment -Project $project); subject = $subject })
        }
    }
    , $out.ToArray()
}

function Merge-SystemApp {
    <# system.json azure.identities.apps with every runtime identity of $Apps it lacks (by environment), ordered by
       $Order (the planned environments); entries of environments not in $Order keep their place at the end. Returns
       @{ Apps; Changed }. #>
    param([object[]] $Current = @(), [object[]] $Apps = @(), [string[]] $Order = @())
    $byEnvironment = [ordered]@{}
    foreach ($entry in $Current) { $byEnvironment[[string] $entry.environment] = $entry }
    $changed = $false
    foreach ($app in $Apps) {
        $name = [string] $app.environment
        if ($byEnvironment.Contains($name)) { continue }
        $byEnvironment[$name] = [ordered]@{
            clientId    = [string] $app.clientId
            environment = $name
            name        = [string] $app.name
            principalId = [string] $app.principalId
            resourceId  = [string] $app.resourceId
        }
        $changed = $true
    }
    $ordered = [Collections.Generic.List[object]]::new()
    foreach ($name in $Order) { if ($byEnvironment.Contains($name)) { $ordered.Add($byEnvironment[$name]) } }
    foreach ($name in $byEnvironment.Keys) { if ($Order -cnotcontains $name) { $ordered.Add($byEnvironment[$name]) } }
    @{ Apps = $ordered.ToArray(); Changed = $changed }
}

function Read-AppList([string] $Path) {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return @() }
    $text = Get-Content -LiteralPath $Path -Raw
    if ([string]::IsNullOrWhiteSpace($text)) { return @() }
    @($text | ConvertFrom-Json -AsHashtable)
}

if ($LoadOnly) { return }

$parametersFile = Join-Path $Root 'bootstrap' 'deploy-identity-seed.parameters.json'
$systemFile = Join-Path $Root 'system.json'
$parameters = Get-Content -LiteralPath $parametersFile -Raw | ConvertFrom-Json -AsHashtable
$p = $parameters.parameters
$slug = [string] $p.slug.value
$location = [string] $p.location.value
$spaceSlug = [string] $p.octopusSpaceSlug.value
$issuer = [string] $p.octopusUrl.value
$projects = @($p.octopusProjectSlugs.value | ForEach-Object { [string] $_ })
$groups = @{ nonprod = [string] $p.nonprodResourceGroupName.value; prod = [string] $p.prodResourceGroupName.value }

switch ($Mode) {
    'Tier' {
        if (-not $AppsPath) { throw '-AppsPath is required for -Mode Tier.' }
        $group = $groups[$Tier]
        $environments = @(Get-PlannedEnvironment -Parameters $parameters -Tier $Tier | ForEach-Object { [string] $_.name })
        $deployName = "id-$slug-deploy-$Tier"
        Write-Step "Tier ${Tier}: group $group, deploy identity $deployName, planned environments: $($environments -join ', ')"
        $apps = [Collections.Generic.List[object]]::new()
        foreach ($app in (Read-AppList $AppsPath)) { $apps.Add($app) }
        foreach ($environment in $environments) {
            $name = "id-$slug-$environment-app"
            $identity = az identity list --resource-group $group --query "[?name=='$name'] | [0]" --output json | ConvertFrom-Json
            if ($null -eq $identity) {
                Write-Step "Creating runtime identity $name in $group"
                $identity = az identity create --name $name --resource-group $group --location $location `
                    --tags "system=$slug" 'purpose=demo' "tier=$Tier" "environment=$environment" --output json | ConvertFrom-Json
            }
            else { Write-Step "Runtime identity $name exists" }
            $apps.Add([ordered]@{
                    environment = $environment
                    name        = [string] $identity.name
                    resourceId  = [string] $identity.id
                    clientId    = [string] $identity.clientId
                    principalId = [string] $identity.principalId
                })
        }
        $existing = @(az identity federated-credential list --identity-name $deployName --resource-group $group --output json | ConvertFrom-Json)
        $system = Get-Content -LiteralPath $systemFile -Raw | ConvertFrom-Json -AsHashtable
        $missing = Get-MissingCredential -Slug $slug -SpaceSlug $spaceSlug -Issuer $issuer -Environments $environments -Projects $projects -Existing $existing -System $system
        Write-Step "$deployName trusts $($existing.Count) subject(s); $(@($missing).Count) to add."
        if ($existing.Count + @($missing).Count -gt 20) {
            throw "$deployName would hold $($existing.Count + @($missing).Count) federated credentials; Azure allows 20 per identity. Trim octopusProjectSlugs or the planned environments."
        }
        # One at a time: Azure refuses concurrent writes to the credentials of one identity.
        foreach ($credential in @($missing)) {
            Write-Step "Adding federated credential $($credential.name): $($credential.subject)"
            az identity federated-credential create --name $credential.name --identity-name $deployName --resource-group $group `
                --issuer $issuer --subject $credential.subject --audiences 'api://AzureADTokenExchange' --output none
        }
        $apps | ConvertTo-Json -Depth 5 -AsArray | Set-Content -LiteralPath $AppsPath -Encoding utf8
    }
    'AcrPull' {
        $system = Get-Content -LiteralPath $systemFile -Raw | ConvertFrom-Json -AsHashtable
        $registryName = [string] $system.azure.registry.name
        $registryId = az acr show --name $registryName --resource-group $groups.nonprod --query id --output tsv
        foreach ($app in (Read-AppList $AppsPath)) {
            $principal = [string] $app.principalId
            $has = az role assignment list --assignee-object-id $principal --scope $registryId --role AcrPull --query 'length(@)' --output tsv
            if ([int] $has -gt 0) { Write-Step "$($app.name) can pull from $registryName"; continue }
            Write-Step "Granting AcrPull on $registryName to $($app.name)"
            az role assignment create --assignee-object-id $principal --assignee-principal-type ServicePrincipal `
                --role AcrPull --scope $registryId --description "$($app.name): pulls the images of $($app.environment)" --output none
        }
    }
    'Record' {
        $text = Get-Content -LiteralPath $systemFile -Raw
        $system = $text | ConvertFrom-Json -AsHashtable
        $order = @(Get-PlannedEnvironment -Parameters $parameters | ForEach-Object { [string] $_.name })
        $merged = Merge-SystemApp -Current @($system.azure.identities.apps) -Apps @(Read-AppList $AppsPath) -Order $order
        if (-not $merged.Changed) { Write-Step 'system.json already records every runtime identity.'; 'changed=false'; return }
        $system.azure.identities.apps = $merged.Apps
        ($system | ConvertTo-Json -Depth 100) + "`n" | Set-Content -LiteralPath $systemFile -Encoding utf8 -NoNewline
        Write-Step "system.json azure.identities.apps: $(@($merged.Apps | ForEach-Object { $_.environment }) -join ', ')"
        'changed=true'
    }
}
