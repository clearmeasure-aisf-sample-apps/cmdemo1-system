#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Applies infra/ to one environment as the deployment stack stack-<slug>-<env>.

.DESCRIPTION
    Step "Apply environment" of the Octopus project <slug>-system; octopus/projects.tf inlines this file. The Azure
    CLI is signed in as the tier's deploy identity (Azure.Account, OIDC).

    - Templates come from the release's package <slug>-system: the commit that was already applied to the earlier
      environments, so a promotion applies exactly what was tested.
    - Versions come from environments/<env>/versions.json on main: the current desired state of the deployables,
      which the deployable projects' pin step writes.
    - The SQL administrator password is read from the environment's vault; the first apply generates it. It reaches
      the deployment through a private parameters file (mode 0600) that is removed afterwards, never a command line.
    - Secrets of a container deployable (system.json deployables[].secrets) stay in the environment's vault. One with
      "generate": true is kept like the SQL passwords: read from the vault, or generated on first use. The others are
      the operator's to write (the kit's set-demo-secret.ps1, straight into the vault): this step only looks which of
      them exist, the app references those, and a deployable with a version stops the apply while one is missing.
      An environment with "secretsFrom": "<env>" (same tier) copies each missing operator secret from that environment's
      vault into its own: before the apply when its vault exists, else right after the first apply creates it (the next
      apply references it). A secret the source does not have either stays missing, as above.
    - Deny settings (denyWriteAndDelete) block changes by anyone but the deploy identity: Git is the way in.
#>
# No param block: octopus/projects.tf joins scripts/github-token.ps1 and this file into one script, this one second.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true

# An Azure step can drop the result message of Fail-Step (exit code 255, no reason): the reason is a plain line too.
$octopusFailStep = if (Test-Path -LiteralPath function:Fail-Step) { ${function:Fail-Step} } else { $null }
function Fail-Step {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '')]
    param([string] $Message)
    Write-Host $Message
    if ($octopusFailStep) { & $octopusFailStep $Message }
    exit -1
}

# The Azure CLI checks once a day whether a newer Bicep exists and says so as a warning on the next command that
# reads a template: a warning in the log that is about nothing in it. The version in use is the installed one.
$env:AZURE_BICEP_CHECK_VERSION = 'false'
$ProgressPreference = 'SilentlyContinue'

# Every step starts in a fresh worker container. The Azure CLI writes progress spinners and, when it installs Bicep,
# a WARNING line to stderr, which Octopus logs as errors ("SuccessWithWarning"): turn both off.
$env:AZURE_CORE_DISABLE_PROGRESS_BAR = 'true'
$env:AZURE_BICEP_USE_BINARY_FROM_PATH = 'false'

$environmentName = [string] $OctopusParameters['Octopus.Environment.Name']
$root = [string] $OctopusParameters['Octopus.Action.Package[system].ExtractedPath']
$repository = [string] $OctopusParameters['System.Repository']
$slug = [string] $OctopusParameters['System.Slug']
$resourceGroup = [string] $OctopusParameters['Azure.ResourceGroup']
$deployPrincipalId = [string] $OctopusParameters['Azure.DeployPrincipalId']
$stackName = "stack-$slug-$environmentName"

function Get-DesiredVersion {
    # environments/<env>/versions.json on main, through the API (raw.githubusercontent.com caches for minutes).
    # As the system's own GitHub App, with a token made now for this repository, or with the stored token of a system
    # that has no App: Get-SystemGitHubToken of scripts/github-token.ps1, which octopus/projects.tf joins with this
    # script into the step's one script body.
    $headers = @{
        Authorization          = "Bearer $(Get-SystemGitHubToken -Permission @{ contents = 'read' })"
        Accept                 = 'application/vnd.github+json'
        'X-GitHub-Api-Version' = '2022-11-28'
    }
    $uri = "https://api.github.com/repos/$repository/contents/environments/$environmentName/versions.json?ref=main"
    try {
        $file = Invoke-RestMethod -Uri $uri -Headers $headers
    }
    catch {
        if ($_.Exception.Response -and [int] $_.Exception.Response.StatusCode -eq 404) {
            Write-Warning "environments/$environmentName/versions.json is not on main yet: every deployable runs its placeholder."
            return @{}
        }
        throw
    }
    $text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(($file.content -replace '\s', '')))
    return $text | ConvertFrom-Json -AsHashtable
}

function Find-EnvironmentVault {
    # The name of this environment's vault when it exists, or $null: from the stack's own resources, else the vault in
    # the resource group that carries this system's and this environment's tags (a resource group holds several
    # environments). A failed apply leaves the stack with no outputs, and a deleted stack leaves its vault behind:
    # neither is a new environment, and its secrets stay.
    param([object[]] $StackResources, [string] $Environment = $environmentName)
    $fromStack = @($StackResources | Where-Object { $_ -and [string] $_['id'] -match '/providers/Microsoft\.KeyVault/vaults/([^/]+)$' } |
            ForEach-Object { [string] ([regex]::Match([string] $_['id'], '/vaults/([^/]+)$').Groups[1].Value) })
    if ($fromStack.Count -gt 0) { return $fromStack[0] }
    $query = "[?tags.system=='$slug' && tags.environment=='$Environment'].name"
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $PSNativeCommandUseErrorActionPreference = $false
        $read = az keyvault list --resource-group $resourceGroup --query $query --output json 2>&1
        $code = $LASTEXITCODE
        $PSNativeCommandUseErrorActionPreference = $true
        if ($code -eq 0) {
            $names = @(("$read" | ConvertFrom-Json) | Where-Object { $_ })
            if ($names.Count -gt 1) { Fail-Step "More than one vault in $resourceGroup carries the tags of ${Environment}: $($names -join ', ')." }
            return $names.Count -eq 1 ? [string] $names[0] : $null
        }
        if ($attempt -eq 3) { Fail-Step "Cannot list the vaults of ${resourceGroup}: $("$read" -replace '\s+', ' ')" }
        Write-Host "Listing the vaults of $resourceGroup failed (attempt $attempt of 3); retrying in 30 seconds."
        Start-Sleep -Seconds 30
    }
}

function Get-StackOutput {
    # Only an environment without a vault means "first apply". A stack that does not exist or has no outputs (a failed
    # apply) is looked up by its vault, and any other failure to read it is retried, then stops the step: an apply that
    # wrongly takes the environment for new generates new SQL passwords and secrets (it happened in cmdemo1's prod, and
    # in cmdemo1's tdd after a failed apply, issue #93).
    $errorFile = Join-Path ([IO.Path]::GetTempPath()) "stack-show-$([Guid]::NewGuid().ToString('N')).err"
    try {
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            $PSNativeCommandUseErrorActionPreference = $false
            $json = az stack group show --name $stackName --resource-group $resourceGroup --output json 2>$errorFile
            $code = $LASTEXITCODE
            $PSNativeCommandUseErrorActionPreference = $true
            if ($code -eq 0) {
                $stack = $json | ConvertFrom-Json -AsHashtable
                $stackOutputs = $stack['outputs']
                if ($stackOutputs -and $stackOutputs.ContainsKey('keyVaultName')) {
                    return $stackOutputs
                }
                $vault = Find-EnvironmentVault -StackResources @($stack['resources'])
                if (-not $vault) {
                    Write-Host "Stack $stackName is $($stack['provisioningState']) with no outputs, and $environmentName has no vault yet: a first apply."
                    return $null
                }
                Write-Highlight "Stack $stackName is $($stack['provisioningState']) with no outputs: the secrets are read from its vault $vault."
                $kept = if ($stackOutputs) { $stackOutputs } else { @{} }
                $kept['keyVaultName'] = @{ value = $vault }
                return $kept
            }
            $stderr = ((Get-Content -LiteralPath $errorFile -Raw -ErrorAction SilentlyContinue) ?? '').Trim()
            if ($stderr -match 'DeploymentStackNotFound|ResourceNotFound|could not be found|was not found') {
                $vault = Find-EnvironmentVault -StackResources @()
                if (-not $vault) { return $null }
                Write-Highlight "Stack $stackName does not exist, but $environmentName's vault $vault does: the secrets are read from it."
                return @{ keyVaultName = @{ value = $vault } }
            }
            if ($attempt -eq 3) {
                Fail-Step "Cannot read ${stackName}: $stderr"
            }
            Write-Host "Reading $stackName failed (attempt $attempt of 3); retrying in 30 seconds: $stderr"
            Start-Sleep -Seconds 30
        }
    }
    finally {
        Remove-Item -LiteralPath $errorFile -Force -ErrorAction SilentlyContinue
    }
}

function New-SqlPassword {
    # 32 characters with every class SQL Server's complexity rule asks for, from a cryptographic generator.
    $classes = @('ABCDEFGHJKLMNPQRSTUVWXYZ', 'abcdefghijkmnopqrstuvwxyz', '23456789', '-_.~')
    $all = -join $classes
    $characters = [Collections.Generic.List[char]]::new()
    foreach ($class in $classes) {
        $characters.Add($class[[Security.Cryptography.RandomNumberGenerator]::GetInt32($class.Length)])
    }
    while ($characters.Count -lt 32) {
        $characters.Add($all[[Security.Cryptography.RandomNumberGenerator]::GetInt32($all.Length)])
    }
    return -join ($characters | Sort-Object { [Security.Cryptography.RandomNumberGenerator]::GetInt32([int]::MaxValue) })
}

function Get-SqlPassword {
    param([hashtable] $Outputs)

    if (-not $Outputs -or -not $Outputs.ContainsKey('keyVaultName')) {
        Write-Highlight "Stack $stackName does not exist yet: generating the SQL administrator password."
        return New-SqlPassword
    }
    $vault = [string] $Outputs.keyVaultName.value
    # The vault role of the deploy identity can take a few minutes to apply after the first stack.
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        $PSNativeCommandUseErrorActionPreference = $false
        $value = az keyvault secret show --vault-name $vault --name sql-admin-password --query value --output tsv 2>$null
        $read = $LASTEXITCODE -eq 0
        $PSNativeCommandUseErrorActionPreference = $true
        if ($read -and $value) {
            return ([string] $value).Trim()
        }
        Write-Host "Waiting for read access to vault $vault (attempt $attempt of 6)"
        Start-Sleep -Seconds 30
    }
    Fail-Step "Cannot read sql-admin-password from vault $vault as the deploy identity. Check its Key Vault Secrets Officer assignment."
}

function Read-VaultSecret {
    # The value of a vault secret, or $null when the vault or the secret does not exist yet. Any other failure to read
    # it is retried, then stops the step: taking an unreadable secret for a missing one would replace it.
    param([hashtable] $Outputs, [Parameter(Mandatory)] [string] $Name)
    if (-not $Outputs -or -not $Outputs.ContainsKey('keyVaultName')) { return $null }
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $PSNativeCommandUseErrorActionPreference = $false
        $read = az keyvault secret show --vault-name ([string] $Outputs.keyVaultName.value) --name $Name --query value --output tsv 2>&1
        $code = $LASTEXITCODE
        $PSNativeCommandUseErrorActionPreference = $true
        if ($code -eq 0) { return ([string] $read).Trim() }
        if ("$read" -match 'SecretNotFound|was not found') { return $null }
        if ($attempt -eq 3) { Fail-Step "Cannot read ${Name}: the vault answered $("$read" -replace '\s+', ' ')" }
        Write-Host "Reading $Name failed (attempt $attempt of 3); retrying in 30 seconds."
        Start-Sleep -Seconds 30
    }
}

function Get-DeployableSecret {
    # The secrets the container deployables of this environment declare, by vault name <deployable>-<secret>:
    #   Generated  name -> value, for "generate": true: the vault's value, or a new one (64 hexadecimal characters)
    #   Present    the operator-supplied ones that exist in the vault; the app references only these
    #   Missing    deployable -> the operator-supplied ones that do not exist yet
    param([hashtable] $Outputs, [object[]] $Deployables)
    $result = @{ Generated = @{}; Present = [Collections.Generic.List[string]]::new(); Missing = [ordered] @{} }
    foreach ($deployable in $Deployables) {
        if ($deployable.ContainsKey('hosting') -and $deployable.hosting -ne 'containerapp') { continue }
        foreach ($secret in @($deployable['secrets'] | Where-Object { $_ })) {
            $vaultName = "$($deployable.name)-$($secret.name)"
            $value = Read-VaultSecret -Outputs $Outputs -Name $vaultName
            if ($secret['generate'] -eq $true) {
                if (-not $value) {
                    Write-Host "Generating secret $vaultName."
                    $value = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
                }
                $result.Generated[$vaultName] = $value
            }
            elseif ($value) {
                $result.Present.Add($vaultName)
            }
            else {
                if (-not $result.Missing.Contains([string] $deployable.name)) { $result.Missing[[string] $deployable.name] = @() }
                $result.Missing[[string] $deployable.name] += [string] $secret.name
            }
            $value = $null
        }
    }
    return $result
}

function Get-SecretSourceEnvironment {
    # environments[].secretsFrom: the environment of the same tier whose vault seeds this one's operator secrets, or $null.
    param([Parameter(Mandatory)] [hashtable] $System, [Parameter(Mandatory)] [string] $Environment)
    $entry = @($System.environments | Where-Object { $_.name -eq $Environment })[0]
    if ($null -eq $entry -or -not $entry.ContainsKey('secretsFrom') -or -not [string] $entry.secretsFrom) { return $null }
    $source = @($System.environments | Where-Object { $_.name -eq [string] $entry.secretsFrom })[0]
    if ($null -eq $source -or $source.name -eq $Environment -or $source.tier -ne $entry.tier) {
        Fail-Step "environments[$Environment].secretsFrom must name another environment of the same tier (was '$($entry.secretsFrom)')."
    }
    return [string] $source.name
}

function Get-MissingSecretVaultName {
    # The vault names (<deployable>-<secret>) of Get-DeployableSecret's Missing map.
    param([Collections.IDictionary] $Missing)
    foreach ($deployableName in @($Missing.Keys)) {
        foreach ($secretName in @($Missing[$deployableName])) { "$deployableName-$secretName" }
    }
}

function Copy-SourceSecret {
    # Copies each named secret from the source vault to the target vault when the source has it; returns the copied
    # names. The value goes through a private file (mode 0600, removed afterwards), never a command line or the log.
    # A new vault's role for the deploy identity can take minutes to apply: a refused write is retried.
    param([Parameter(Mandatory)] [string] $SourceVault, [Parameter(Mandatory)] [string] $TargetVault, [string[]] $Name)
    foreach ($secretName in @($Name | Where-Object { $_ })) {
        $value = Read-VaultSecret -Outputs @{ keyVaultName = @{ value = $SourceVault } } -Name $secretName
        if (-not $value) { Write-Warning "Secret $secretName is not in $SourceVault either."; continue }
        $file = Join-Path ([IO.Path]::GetTempPath()) "secret-$([Guid]::NewGuid().ToString('N'))"
        try {
            New-Item -ItemType File -Path $file | Out-Null
            if (-not $IsWindows) { [IO.File]::SetUnixFileMode($file, [IO.UnixFileMode]::UserRead -bor [IO.UnixFileMode]::UserWrite) }
            [IO.File]::WriteAllText($file, $value)
            $value = $null
            for ($attempt = 1; $attempt -le 6; $attempt++) {
                $PSNativeCommandUseErrorActionPreference = $false
                $out = az keyvault secret set --vault-name $TargetVault --name $secretName --file $file --encoding utf-8 --query name --output tsv 2>&1
                $code = $LASTEXITCODE
                $PSNativeCommandUseErrorActionPreference = $true
                if ($code -eq 0) { break }
                if ($attempt -eq 6) { Fail-Step "Cannot write $secretName to ${TargetVault}: $("$out" -replace '\s+', ' ')" }
                Write-Warning "Writing $secretName to $TargetVault failed (attempt $attempt of 6); retrying in 30 seconds."
                Start-Sleep -Seconds 30
            }
        }
        finally {
            Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
        }
        Write-Highlight "Copied secret $secretName from $SourceVault to $TargetVault (secretsFrom)."
        $secretName
    }
}

$template = Join-Path $root 'infra' 'main.bicep'
if (-not (Test-Path -LiteralPath $template)) {
    Fail-Step "Package <slug>-system has no infra/main.bicep under $root."
}

$versions = Get-DesiredVersion
$outputs = Get-StackOutput
$system = Get-Content -LiteralPath (Join-Path $root 'system.json') -Raw | ConvertFrom-Json -AsHashtable
# A retired deployable (deployables[].retired, decision 0058) is in no environment: nothing below sees it, but the
# app it had here until this apply is still there when the apply starts, and its removal is the change, not downtime.
$retiredDeployables = @($system.deployables | Where-Object { $_['retired'] -eq $true } | ForEach-Object { [string] $_.name })
$system.deployables = @($system.deployables | Where-Object { $_['retired'] -ne $true })
# system.azureExcludeDeployables (#542): omit from Azure only (infra/main.bicep). Match that filter here so secrets,
# SQL, and the availability probe do not treat those apps as still required; their removal is the change, not downtime.
# Octopus projects for those names stay until a later follow-up removes them.
$azureExcludedDeployables = @()
if ($system.system.ContainsKey('azureExcludeDeployables')) {
    $azureExcludedDeployables = @($system.system.azureExcludeDeployables | ForEach-Object { [string] $_ })
}
# deployables[].environments: a deployable may exist in some environments only; this one's are the rest of the work.
$deployablesHere = @($system.deployables | Where-Object {
        (-not $_.ContainsKey('environments') -or @($_.environments) -contains $environmentName) -and
        $azureExcludedDeployables -notcontains [string] $_.name
    })
# The same rule as infra/main.bicep (hasDatabase): a container deployable uses the database unless it says
# "database": false. Without one the environment has no SQL server, and there is no administrator password to read or
# generate.
$hasDatabase = @($deployablesHere | Where-Object {
        $hosting = if ($_.ContainsKey('hosting')) { [string] $_.hosting } else { 'containerapp' }
        $hosting -eq 'containerapp' -and -not ($_.ContainsKey('database') -and $_.database -eq $false)
    }).Count -gt 0
$password = if ($hasDatabase) { Get-SqlPassword -Outputs $outputs } else { Write-Host "No app in $environmentName uses a database: no SQL server, no SQL password."; '' }
$secrets = Get-DeployableSecret -Outputs $outputs -Deployables $deployablesHere
# environments[].secretsFrom: missing operator secrets come from the source environment's vault (same tier, same group).
$secretSource = Get-SecretSourceEnvironment -System $system -Environment $environmentName
$secretSourceVault = $null
if ($secretSource -and $secrets.Missing.Count -gt 0) {
    $secretSourceVault = Find-EnvironmentVault -StackResources @() -Environment $secretSource
    if (-not $secretSourceVault) {
        Write-Highlight "secretsFrom ${secretSource}: $secretSource has no vault in $resourceGroup, so nothing is copied."
    }
    elseif ($outputs -and $outputs.ContainsKey('keyVaultName')) {
        $copied = @(Copy-SourceSecret -SourceVault $secretSourceVault -TargetVault ([string] $outputs.keyVaultName.value) -Name @(Get-MissingSecretVaultName -Missing $secrets.Missing))
        if ($copied.Count -gt 0) { $secrets = Get-DeployableSecret -Outputs $outputs -Deployables $deployablesHere }
    }
}
# system.llm.environments: the llama.cpp model server (infra/own/main.bicep) of those environments has one more
# generated secret, its API key, kept in the vault like the others: the vault's value, or a new one (64 hexadecimal
# characters) on the first apply.
if ($system.system.ContainsKey('llm') -and @($system.system.llm.environments) -contains $environmentName) {
    $llmKey = Read-VaultSecret -Outputs $outputs -Name 'llm-api-key'
    if (-not $llmKey) {
        $llmKey = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).ToLowerInvariant()
    }
    $secrets.Generated['llm-api-key'] = $llmKey
    $llmKey = $null
}
foreach ($name in $secrets.Missing.Keys) {
    $absent = @($secrets.Missing[$name])
    $how = "the operator writes each one to the vault with the kit's set-demo-secret.ps1 (-Environment $environmentName -Deployable $name -Name <secret>), then this release is deployed to $environmentName again"
    if ($versions[$name]) {
        # Fail fast, with the reason: the running version would restart without its secrets.
        Fail-Step "$name runs $($versions[$name]) in $environmentName, but its secret(s) $($absent -join ', ') are not in the environment's vault: $how."
    }
    Write-Highlight "$name in ${environmentName}: secret(s) $($absent -join ', ') are not in the vault yet, so its app does not reference them. Before the first release of ${name}: $how."
}
Write-Host "Environment $environmentName, resource group $resourceGroup, stack $stackName"
Write-Host "Versions on main: $(if ($versions.Count) { ($versions.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ', ' } else { 'none (placeholders)' })"

function Write-StackParametersFile {
    # The parameters file of the environment's stack (mode 0600, the caller removes it). Secrets is Get-DeployableSecret's
    # result: the apply after the operator secrets were seeded passes a new one, so the apps reference them.
    param([Parameter(Mandatory)] [hashtable] $Secrets, [Parameter(Mandatory)] [string] $EnvironmentName, [Parameter(Mandatory)] [hashtable] $Versions,
          [Parameter(Mandatory)] [AllowEmptyString()] [string] $SqlAdminValue, [Parameter(Mandatory)] [string] $DeployPrincipalId)
    $parameters = @{
        '$schema'      = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#'
        contentVersion = '1.0.0.0'
        parameters     = @{
            environmentName   = @{ value = $EnvironmentName }
            versions          = @{ value = $Versions }
            sqlAdminPassword  = @{ value = $SqlAdminValue }
            deployPrincipalId = @{ value = $DeployPrincipalId }
            presentSecrets    = @{ value = @($Secrets.Present) }
            generatedSecrets  = @{ value = $Secrets.Generated }
        }
    }
    $file = Join-Path ([IO.Path]::GetTempPath()) "stack-$([Guid]::NewGuid().ToString('N')).json"
    New-Item -ItemType File -Path $file | Out-Null
    if (-not $IsWindows) {
        [IO.File]::SetUnixFileMode($file, [IO.UnixFileMode]::UserRead -bor [IO.UnixFileMode]::UserWrite)
    }
    $parameters | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $file -Encoding utf8NoBOM
    return $file
}
function Test-SecondApplyNeeded {
    # A first apply creates the vault, so the operator secrets can only be copied into it afterwards, and the apps
    # reference a secret only when the stack is applied again with it present. Without that second apply the app
    # waited for the next system release to the environment (staging, Dec 9 2026: ui 2.4.3326 stopped at "does not
    # reference the secret ai-openai-apikey" and no system release could reach staging to fix it).
    param([bool] $VaultExistedBefore, [bool] $VaultInApply, [int] $CopiedCount)
    return (-not $VaultExistedBefore) -and $VaultInApply -and $CopiedCount -gt 0
}
$parametersFile = Write-StackParametersFile -Secrets $secrets -EnvironmentName $environmentName -Versions $versions -SqlAdminValue $password -DeployPrincipalId $deployPrincipalId

# Zero downtime, measured: while this step changes the environment, a background probe asks every app's health
# endpoint every few seconds. It follows the apps as they are, not as they were: every 15 seconds it lists the
# environment's container apps (tag "deployable"), so a move's new app is watched from the moment it exists, next to the
# old one. A deployable is available when any of its apps answers 200. Before its first 200 (an app waking from zero,
# a new environment) nothing counts; after it, two checks in a row (about 6 seconds) without a 200 are downtime.
function Start-AvailabilityProbe {
    param([Parameter(Mandatory)] [string] $Group, [Parameter(Mandatory)] [string] $Environment, [hashtable] $Outputs, [string] $Only = '', [string[]] $Ignore = @())
    $paths = @{}
    $static = @{}
    if ($Outputs -and $Outputs.ContainsKey('deployables')) {
        foreach ($entry in @($Outputs.deployables.value)) {
            $paths[[string] $entry.name] = [string] $entry.healthPath
            # Static sites keep the URL the stack reports; container apps are listed below.
            if ($entry['hosting'] -in 'staticwebapp', 'storagewebsite') { $static[[string] $entry.name] = [string] $entry.url }
        }
    }
    $probe = [hashtable]::Synchronized(@{ Stop = $false; Samples = [Collections.Generic.List[object]]::new(); Error = '' })
    if ($Only) { foreach ($name in @($static.Keys)) { if ($name -ne $Only) { $static.Remove($name) } } }
    $probeGroup = $Group
    $probeEnvironment = $Environment
    $probeIgnore = @($Ignore)
    $job = Start-ThreadJob -ScriptBlock {
        # $using: in a thread job passes the objects themselves: $probe is the shared, synchronized table.
        $probe = $using:probe
        $group = $using:probeGroup
        $environment = $using:probeEnvironment
        $paths = $using:paths
        $static = $using:static
        $only = $using:Only
        $ignore = $using:probeIgnore
        $targets = @{}
        $listed = [datetime]::MinValue
        $tick = 0
        try {
            while (-not $probe.Stop) {
                if (([datetime]::UtcNow - $listed).TotalSeconds -ge 15) {
                    $json = az containerapp list --resource-group $group --query "[?tags.environment=='$environment'].{name: name, deployable: tags.deployable, fqdn: properties.configuration.ingress.fqdn}" --output json 2>$null
                    if ($LASTEXITCODE -eq 0 -and $json) {
                        foreach ($app in @($json | ConvertFrom-Json)) {
                            if ($app.fqdn -and $app.deployable -and $ignore -notcontains $app.deployable -and (-not $only -or $app.deployable -eq $only)) { $targets["https://$($app.fqdn)"] = @{ Deployable = [string] $app.deployable; Name = [string] $app.name } }
                        }
                    }
                    foreach ($name in $static.Keys) { $targets[$static[$name]] = @{ Deployable = $name; Name = $static[$name] } }
                    $listed = [datetime]::UtcNow
                }
                $tick++
                foreach ($url in @($targets.Keys)) {
                    $target = $targets[$url]
                    $path = if ($paths.ContainsKey($target.Deployable) -and $paths[$target.Deployable]) { $paths[$target.Deployable] } else { '/' }
                    $failure = ''
                    $status = try { [int] (Invoke-WebRequest -Uri "$url$path" -TimeoutSec 15 -SkipHttpErrorCheck).StatusCode } catch { $failure = $_.Exception.Message; 0 }
                    $probe.Samples.Add([pscustomobject] @{ Tick = $tick; Time = [datetime]::UtcNow; Deployable = $target.Deployable; App = $target.Name; Status = $status; Failure = $failure })
                }
                Start-Sleep -Seconds 3
            }
        }
        catch { $probe.Error = $_.Exception.Message }
    }
    return @{ Probe = $probe; Job = $job }
}

function Stop-AvailabilityProbe {
    # Stops the probe and reports per deployable; returns the number of downtime periods.
    param([Parameter(Mandatory)] [hashtable] $Handle)
    $Handle.Probe.Stop = $true
    $null = Wait-Job -Job $Handle.Job -Timeout 60
    Remove-Job -Job $Handle.Job -Force
    if ($Handle.Probe.Error) { Write-Host "Availability probe stopped early: $($Handle.Probe.Error)" }
    $downtimes = 0
    $samples = @($Handle.Probe.Samples)
    foreach ($group in @($samples | Group-Object Deployable)) {
        $ticks = @($group.Group | Group-Object Tick | Sort-Object { [int] $_.Name })
        $own = 0
        $seenHealthy = $false
        $missed = 0
        $gapStart = $null
        foreach ($tickGroup in $ticks) {
            $healthy = @($tickGroup.Group | Where-Object Status -eq 200).Count -gt 0
            if ($healthy) {
                if ($missed -ge 2) {
                    $own++
                    Write-Host "Downtime of $($group.Name): no app answered 200 from $($gapStart.ToString('HH:mm:ss')) to $(($tickGroup.Group[0].Time).ToString('HH:mm:ss'))"
                }
                $seenHealthy = $true
                $missed = 0
            }
            elseif ($seenHealthy) {
                if ($missed -eq 0) { $gapStart = $tickGroup.Group[0].Time }
                $missed++
            }
        }
        if ($seenHealthy -and $missed -ge 2) {
            $own++
            Write-Host "Downtime of $($group.Name): no app answered 200 from $($gapStart.ToString('HH:mm:ss')) to the end of the step"
        }
        $served = @($group.Group | Where-Object Status -eq 200 | Group-Object App | ForEach-Object {
                $first = ($_.Group | Measure-Object Time -Minimum).Minimum
                $last = ($_.Group | Measure-Object Time -Maximum).Maximum
                "$($_.Name) $($first.ToString('HH:mm:ss'))-$($last.ToString('HH:mm:ss'))"
            })
        $summary = if (-not $seenHealthy) { 'not available yet (nothing to keep up)' } elseif ($served.Count -gt 0) { "served by $($served -join ', ')" } else { '' }
        $downtimes += $own
        Write-Highlight "Availability of $($group.Name) in ${environmentName}: $($ticks.Count) checks, $(if ($own) { "$own downtime period(s)" } else { 'no downtime' }); $summary"
    }
    return $downtimes
}

# A deployable that brings its own runtime (hosting "own") is not this step's to keep available: its own project
# deploys and verifies it. That matters on the one apply after a deployable changes to "own": the stack removes the
# app it created, which the application's next deployment creates again, and that is the change, not downtime.
$ownRuntime = @($system.deployables | Where-Object { $_['hosting'] -eq 'own' } | ForEach-Object { [string] $_.name })
if ($ownRuntime.Count -gt 0) { Write-Host "Not watched here (they bring their own runtime): $($ownRuntime -join ', ')" }
# A deployable that system.json no longer places in this environment (deployables[].environments, retired, or
# azureExcludeDeployables) is removed by this apply, and its app going away is the change, not downtime: it is not
# watched either. Without azureExclude here, 1.0.178 failed tdd after the stack deleted aisf/fworker (#542).
$notPlacedHere = @(@($system.deployables | Where-Object { $deployablesHere.name -notcontains $_.name } | ForEach-Object { [string] $_.name }) + $retiredDeployables)
if ($notPlacedHere.Count -gt 0) { Write-Host "Not watched here (the apply removes them from $environmentName): $($notPlacedHere -join ', ')" }
$probe = Start-AvailabilityProbe -Group $resourceGroup -Environment $environmentName -Outputs $outputs -Ignore @($ownRuntime + $notPlacedHere)
function Invoke-StackApply {
    # Applies a template as a deployment stack with deny settings; returns the stack as JSON.
    # New role assignments and identities take a few minutes to propagate, and Azure sometimes reports
    # DeploymentStackTenantRegistrationFailed on a stack with deny settings, and a runbook (restore test, password
    # rotation) may hold the database briefly (ConflictingDatabaseOperation): the apply is retried. An error the retry
    # recovers from is information, so az's stderr is kept and shown only when it is not a known transient one, or
    # when the last attempt fails (no broken windows: a healthy run logs no error).
    param(
        [Parameter(Mandatory)] [string] $Name,
        [Parameter(Mandatory)] [string] $Group,
        [Parameter(Mandatory)] [string] $TemplateFile,
        [Parameter(Mandatory)] [string] $ParametersFile
    )
    $transient = 'DeploymentStackTenantRegistrationFailed|PrincipalNotFound|InvalidAuthenticationToken|ConflictingDatabaseOperation'
    # system.denyExcludedActions: the control-plane actions a system lets anyone with a role on the resource call
    # through the deny assignment (cmdemo1: starting and stopping its runner jobs, issue #94). The Azure CLI takes
    # them as one space-separated value.
    $excluded = @()
    if ($system.system.ContainsKey('denyExcludedActions') -and @($system.system.denyExcludedActions).Count -gt 0) {
        $excluded = @('--deny-settings-excluded-actions', (@($system.system.denyExcludedActions) -join ' '))
    }
    $errorFile = Join-Path ([IO.Path]::GetTempPath()) "stack-$([Guid]::NewGuid().ToString('N')).err"
    try {
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            $PSNativeCommandUseErrorActionPreference = $false
            $json = az stack group create `
                --name $Name `
                --resource-group $Group `
                --template-file $TemplateFile `
                --parameters "@$ParametersFile" `
                --action-on-unmanage deleteResources `
                --deny-settings-mode denyWriteAndDelete `
                --deny-settings-excluded-principals $deployPrincipalId `
                @excluded `
                --yes `
                --output json 2>$errorFile
            $applied = $LASTEXITCODE -eq 0
            $PSNativeCommandUseErrorActionPreference = $true
            $stderr = (Get-Content -LiteralPath $errorFile -Raw -ErrorAction SilentlyContinue) ?? ''
            if ($applied) {
                # A successful apply that still wrote something (a Bicep warning) is a finding: show it.
                if ($stderr.Trim()) { Write-Warning $stderr.Trim() }
                return $json
            }
            if ($attempt -eq 3) {
                Write-Host $stderr
                Fail-Step "az stack group create failed three times for $Name; the error is above."
            }
            $code = [regex]::Match($stderr, $transient).Value
            if ($code) {
                Write-Host "Azure reported $code, a transient error (attempt $attempt of 3); retrying in 90 seconds."
            }
            else {
                Write-Warning "az stack group create failed (attempt $attempt of 3); retrying in 90 seconds:`n$($stderr.Trim())"
            }
            Start-Sleep -Seconds 90
        }
    }
    finally {
        Remove-Item -LiteralPath $errorFile -Force -ErrorAction SilentlyContinue
    }
}

# This system has no App Service hosting, so an App Service plan an earlier apply made for this environment (its tag)
# leaves the stack with this apply, and Azure refuses to delete a plan that still holds a web app. The tier's other
# environments ran their web apps on the plan of the tier's first environment (app2-ui in uat on asp-<slug>-tdd), so
# every web app on such a plan is deleted first, as this tier's deploy identity, which the stacks' deny settings
# exclude. The stack that listed a deleted web app finds it gone at its own next apply. Without such a plan: nothing.
$PSNativeCommandUseErrorActionPreference = $false
$retiredPlans = @(az resource list --resource-group $resourceGroup --resource-type Microsoft.Web/serverfarms --query "[?tags.environment=='$environmentName'].id" --output json 2>$null | ConvertFrom-Json)
$PSNativeCommandUseErrorActionPreference = $true
if ($retiredPlans.Count -gt 0) {
    $sites = @(az webapp list --resource-group $resourceGroup --query '[].{id: id, name: name, plan: serverFarmId}' --output json | ConvertFrom-Json)
    foreach ($site in @($sites | Where-Object { $plan = [string] $_.plan; @($retiredPlans | Where-Object { $_ -ieq $plan }).Count -gt 0 })) {
        Write-Host "Deleting web app $($site.name): its App Service plan leaves stack $stackName with this apply."
        az resource delete --ids ([string] $site.id) --output none
    }
}

# Deprecated aisf/fworker container apps and fwrunner jobs in prod (#575). Retirement (deployables[].retired,
# decision 0058 / #617) already omits them from the stack template, and --action-on-unmanage deleteResources removes
# stack-managed ones. This deletes the four exact prod names when they are still in the group (jobs that left the
# stack oddly, or a prior apply that did not finish the delete), as the prod deploy identity, idempotently. tdd/uat
# are left alone here: uat was #574. Identities, storage and AI leftovers stay for #578.
function Get-DeprecatedProdComputeName {
    param(
        [Parameter(Mandatory)] [string] $Slug,
        [Parameter(Mandatory)] [string] $Environment,
        [string[]] $Retired = @()
    )
    # Always [string[]] (possibly empty). A unary-comma empty return wrapped in @() nests an empty array so .Count
    # is 1 and -Name fails (system 1.0.208 in tdd after #674). Plain empty becomes $null on assignment; the caller
    # normalizes null to [string[]]@().
    if ($Environment -cne 'prod') { return [string[]]@() }
    $retiredSet = @($Retired | ForEach-Object { [string] $_ })
    if ($retiredSet -cnotcontains 'aisf' -or $retiredSet -cnotcontains 'fworker') { return [string[]]@() }
    # Exact names from issue #575 (resource group rg-<slug>-prod). The container-app suffix is the live prod name.
    return [string[]]@(
        "ca-$Slug-prod-aisf-bhj5"
        "ca-$Slug-prod-fworker-bhj5"
        "caj-$Slug-prod-fwrunner"
        "caj-$Slug-prod-fwrunner-codex"
    )
}
function Select-PresentResourceName {
    # Names from -Wanted that appear in -Present (case-insensitive Azure resource names). Pure: no Azure call.
    param([string[]] $Wanted = @(), [string[]] $Present = @())
    $presentLower = @{}
    foreach ($name in @($Present)) { if ($name) { $presentLower[([string] $name).ToLowerInvariant()] = [string] $name } }
    $found = [string[]]@($Wanted | Where-Object { $_ -and $presentLower.ContainsKey(([string] $_).ToLowerInvariant()) } | ForEach-Object { $presentLower[([string] $_).ToLowerInvariant()] })
    if ($null -eq $found) { return [string[]]@() }
    return $found
}
function Remove-DeprecatedProdCompute {
    param(
        [Parameter(Mandatory)] [string] $Group,
        # AllowEmptyCollection: safe if called with @(). Prefer skipping the call when Count is 0 (tdd/uat).
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]] $Name
    )
    if ($Name.Count -eq 0) { return }
    $PSNativeCommandUseErrorActionPreference = $false
    $listed = @(az resource list --resource-group $Group --query '[].{id:id,name:name}' --output json 2>$null | ConvertFrom-Json)
    $PSNativeCommandUseErrorActionPreference = $true
    $presentNames = @($listed | ForEach-Object { [string] $_.name })
    $toRemove = @(Select-PresentResourceName -Wanted $Name -Present $presentNames)
    if ($toRemove.Count -eq 0) {
        Write-Host "Deprecated prod aisf/fworker/fwrunner compute (#575): none of $($Name -join ', ') remain in $Group."
        return
    }
    foreach ($gone in $toRemove) {
        $id = [string] (@($listed | Where-Object { [string] $_.name -ieq $gone })[0].id)
        Write-Host "Deleting deprecated prod compute $($gone) (#575): retired aisf/fworker; stack apply would omit it."
        az resource delete --ids $id --output none
    }
}
# Normalize: empty [string[]] from the function becomes $null on assignment in PowerShell.
$deprecatedProdCompute = Get-DeprecatedProdComputeName -Slug $slug -Environment $environmentName -Retired $retiredDeployables
if ($null -eq $deprecatedProdCompute) { $deprecatedProdCompute = [string[]]@() }
elseif ($deprecatedProdCompute -isnot [string[]]) { $deprecatedProdCompute = [string[]]@($deprecatedProdCompute) }
# Only call when prod has names: nested empty arrays from an old `return , @()` + `@()` wrapper made Count 1 and
# failed system 1.0.208 in tdd (#575 / #674).
if ($deprecatedProdCompute.Length -gt 0) {
    Remove-DeprecatedProdCompute -Group $resourceGroup -Name $deprecatedProdCompute
}

# Leftover AISF/fworker identities, fwrunner storage and unused AI accounts in prod and uat (#578). #542 removed them
# from infra/own; stack --action-on-unmanage deleteResources may have already cleared them. This deletes the exact
# names when still present, as the tier deploy identity, after confirming the env's aisf/fworker apps and fwrunner
# jobs are gone (#574 / #575). Keep-list identities and storage (app/ui/deploy/plan/acr/octopus/scorecard-site,
# st…ssc…, st…tf…) are never in the wanted set. tdd has no leftovers here.
function Get-DeprecatedAisfLeftoverName {
    param(
        [Parameter(Mandatory)] [string] $Slug,
        [Parameter(Mandatory)] [string] $Environment,
        [string[]] $Retired = @()
    )
    if ($Environment -cnotin @('prod', 'uat')) { return [string[]]@() }
    $retiredSet = @($Retired | ForEach-Object { [string] $_ })
    if ($retiredSet -cnotcontains 'aisf' -or $retiredSet -cnotcontains 'fworker') { return [string[]]@() }
    # Exact names from issue #578. Storage suffixes are the live uniqueString values for this system's groups.
    $storage = if ($Environment -ceq 'prod') { "st${Slug}prodfwrj7265dy3" } else { "st${Slug}uatfwr2bttonyso" }
    return [string[]]@(
        "id-$Slug-$Environment-aisf"
        "id-$Slug-$Environment-fworker"
        "id-$Slug-$Environment-fwrunner"
        $storage
        "aif-$Slug-$Environment"
    )
}
function Get-DeprecatedAisfComputePrerequisiteName {
    # Apps/jobs that must already be gone before leftover delete (#574 uat, #575 prod). Exact live suffixes.
    param(
        [Parameter(Mandatory)] [string] $Slug,
        [Parameter(Mandatory)] [string] $Environment
    )
    if ($Environment -ceq 'prod') {
        return [string[]]@(
            "ca-$Slug-prod-aisf-bhj5"
            "ca-$Slug-prod-fworker-bhj5"
            "caj-$Slug-prod-fwrunner"
            "caj-$Slug-prod-fwrunner-codex"
        )
    }
    if ($Environment -ceq 'uat') {
        return [string[]]@(
            "ca-$Slug-uat-aisf-fccv"
            "ca-$Slug-uat-fworker-fccv"
            "caj-$Slug-uat-fwrunner"
            "caj-$Slug-uat-fwrunner-codex"
        )
    }
    return [string[]]@()
}
function Get-AisfLeftoverKeepName {
    # Names #578 must never delete (identities/storage that stay). Used by tests and as a belt-and-braces filter.
    param([Parameter(Mandatory)] [string] $Slug)
    return [string[]]@(
        "id-$Slug-tdd-app"
        "id-$Slug-uat-app"
        "id-$Slug-prod-app"
        "id-$Slug-tdd-ui"
        "id-$Slug-uat-ui"
        "id-$Slug-prod-ui"
        "id-$Slug-deploy-nonprod"
        "id-$Slug-deploy-prod"
        "id-$Slug-plan"
        "id-$Slug-acr-push"
        "id-$Slug-octopus-config"
        "id-$Slug-prod-scorecard-site"
        "st${Slug}prodsscj7265dy3"
        "st${Slug}tfchu4gq"
    )
}
function Write-StorageAccountBlobInventory {
    # List container names and blob counts before deleting a fwrunner storage account (#578 rollback note). No blob
    # content, no keys: auth-mode login as the deploy identity. Missing account is a no-op line.
    param([Parameter(Mandatory)] [string] $AccountName, [Parameter(Mandatory)] [string] $Group)
    $PSNativeCommandUseErrorActionPreference = $false
    $exists = az storage account show --name $AccountName --resource-group $Group --query name --output tsv 2>$null
    $PSNativeCommandUseErrorActionPreference = $true
    if (-not $exists) {
        Write-Host "Blob inventory $($AccountName): account already absent in $Group (nothing to list)."
        return
    }
    $PSNativeCommandUseErrorActionPreference = $false
    $containersJson = az storage container list --account-name $AccountName --auth-mode login --query '[].name' --output json 2>$null
    $listCode = $LASTEXITCODE
    $PSNativeCommandUseErrorActionPreference = $true
    if ($listCode -ne 0 -or -not $containersJson) {
        Write-Host "Blob inventory $($AccountName): could not list containers (exit $listCode); delete continues."
        return
    }
    $containers = @($containersJson | ConvertFrom-Json)
    if ($containers.Count -eq 0) {
        Write-Host "Blob inventory $($AccountName): 0 containers."
        return
    }
    foreach ($container in $containers) {
        $PSNativeCommandUseErrorActionPreference = $false
        $count = az storage blob list --account-name $AccountName --container-name $container --auth-mode login --query 'length(@)' --output tsv 2>$null
        $PSNativeCommandUseErrorActionPreference = $true
        if (-not $count) { $count = '?' }
        Write-Host "Blob inventory $($AccountName): container '$container' blobCount=$count"
    }
}
function Test-UiReferencesAisfLeftover {
    # Pure: true when a ui app-settings JSON (az containerapp show) still names any leftover. ui uses its own OpenAI
    # endpoint (system.json AI_OpenAI_Url), not aif-cmdemo1-*.
    param([string] $SettingsJson = '', [string[]] $LeftoverName = @())
    if (-not $SettingsJson -or $LeftoverName.Count -eq 0) { return $false }
    $lower = $SettingsJson.ToLowerInvariant()
    foreach ($name in $LeftoverName) {
        if ($name -and $lower.Contains(([string] $name).ToLowerInvariant())) { return $true }
    }
    return $false
}
function Remove-DeprecatedAisfLeftover {
    param(
        [Parameter(Mandatory)] [string] $Group,
        [Parameter(Mandatory)] [string] $Slug,
        [Parameter(Mandatory)] [string] $Environment,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]] $Name,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]] $PrerequisiteName
    )
    if ($Name.Count -eq 0) { return }
    $keep = @(Get-AisfLeftoverKeepName -Slug $Slug)
    $keepLower = @{}
    foreach ($k in $keep) { $keepLower[$k.ToLowerInvariant()] = $true }
    $blocked = @($Name | Where-Object { $_ -and $keepLower.ContainsKey(([string] $_).ToLowerInvariant()) })
    if ($blocked.Count -gt 0) {
        Fail-Step "Deprecated aisf leftovers (#578): refused to delete keep-list name(s) $($blocked -join ', ')."
    }
    $PSNativeCommandUseErrorActionPreference = $false
    $listed = @(az resource list --resource-group $Group --query '[].{id:id,name:name,type:type}' --output json 2>$null | ConvertFrom-Json)
    $PSNativeCommandUseErrorActionPreference = $true
    $presentNames = @($listed | ForEach-Object { [string] $_.name })
    $prereqStillThere = @(Select-PresentResourceName -Wanted $PrerequisiteName -Present $presentNames)
    if ($prereqStillThere.Count -gt 0) {
        Fail-Step "Deprecated aisf leftovers (#578): prerequisite compute still present in ${Group}: $($prereqStillThere -join ', '). Finish #574/#575 (aisf/fworker apps and fwrunner jobs) before removing identities/storage/AI accounts."
    }
    # ui app settings must not still name a leftover (Key Vault secret refs / OpenAI endpoint / identity ids).
    $uiNamePattern = '^ca-' + [regex]::Escape($Slug) + '-' + [regex]::Escape($Environment) + '-ui'
    $uiApps = @($listed | Where-Object { [string] $_.type -ieq 'Microsoft.App/containerApps' -and [string] $_.name -match $uiNamePattern })
    foreach ($ui in $uiApps) {
        $PSNativeCommandUseErrorActionPreference = $false
        $settingsJson = az containerapp show --ids ([string] $ui.id) --query 'properties.template.containers[0].env' --output json 2>$null
        $PSNativeCommandUseErrorActionPreference = $true
        if (Test-UiReferencesAisfLeftover -SettingsJson ([string] $settingsJson) -LeftoverName $Name) {
            Fail-Step "Deprecated aisf leftovers (#578): ui app $([string] $ui.name) still references a leftover name. Clear that reference before delete."
        }
    }
    $toRemove = @(Select-PresentResourceName -Wanted $Name -Present $presentNames)
    if ($toRemove.Count -eq 0) {
        Write-Host "Deprecated aisf/fworker leftovers (#578): none of $($Name -join ', ') remain in $Group."
        return
    }
    foreach ($gone in $toRemove) {
        $row = @($listed | Where-Object { [string] $_.name -ieq $gone })[0]
        $id = [string] $row.id
        $type = [string] $row.type
        if ($type -ieq 'Microsoft.Storage/storageAccounts') {
            Write-StorageAccountBlobInventory -AccountName $gone -Group $Group
        }
        Write-Host "Deleting deprecated aisf/fworker leftover $($gone) (#578): identities/storage/AI left by retired aisf/fworker."
        az resource delete --ids $id --output none
    }
}
$deprecatedAisfLeftover = Get-DeprecatedAisfLeftoverName -Slug $slug -Environment $environmentName -Retired $retiredDeployables
if ($null -eq $deprecatedAisfLeftover) { $deprecatedAisfLeftover = [string[]]@() }
elseif ($deprecatedAisfLeftover -isnot [string[]]) { $deprecatedAisfLeftover = [string[]]@($deprecatedAisfLeftover) }
$deprecatedAisfPrereq = Get-DeprecatedAisfComputePrerequisiteName -Slug $slug -Environment $environmentName
if ($null -eq $deprecatedAisfPrereq) { $deprecatedAisfPrereq = [string[]]@() }
elseif ($deprecatedAisfPrereq -isnot [string[]]) { $deprecatedAisfPrereq = [string[]]@($deprecatedAisfPrereq) }
if ($deprecatedAisfLeftover.Length -gt 0) {
    Remove-DeprecatedAisfLeftover -Group $resourceGroup -Slug $slug -Environment $environmentName -Name $deprecatedAisfLeftover -PrerequisiteName $deprecatedAisfPrereq
}

try {
    $result = Invoke-StackApply -Name $stackName -Group $resourceGroup -TemplateFile $template -ParametersFile $parametersFile
}
finally {
    Remove-Item -LiteralPath $parametersFile -Force -ErrorAction SilentlyContinue
}
$applied = ($result | ConvertFrom-Json -AsHashtable).outputs
# A first apply has just created the vault: seed the missing operator secrets now, then apply the stack once more so
# the apps reference them (they are not referenced until they are in the vault).
if ($secretSourceVault -and -not ($outputs -and $outputs.ContainsKey('keyVaultName')) -and $applied -and $applied.ContainsKey('keyVaultName')) {
    $seeded = @(Copy-SourceSecret -SourceVault $secretSourceVault -TargetVault ([string] $applied.keyVaultName.value) -Name @(Get-MissingSecretVaultName -Missing $secrets.Missing))
    if (Test-SecondApplyNeeded -VaultExistedBefore $false -VaultInApply $true -CopiedCount $seeded.Count) {
        Write-Highlight "Seeded $($seeded.Count) operator secret(s) from ${secretSource}: applying stack ${stackName} again so the apps reference them."
        $secrets = Get-DeployableSecret -Outputs $applied -Deployables $deployablesHere
        $parametersFile = Write-StackParametersFile -Secrets $secrets -EnvironmentName $environmentName -Versions $versions -SqlAdminValue $password -DeployPrincipalId $deployPrincipalId
        try {
            $result = Invoke-StackApply -Name $stackName -Group $resourceGroup -TemplateFile $template -ParametersFile $parametersFile
        }
        finally {
            Remove-Item -LiteralPath $parametersFile -Force -ErrorAction SilentlyContinue
        }
        $applied = ($result | ConvertFrom-Json -AsHashtable).outputs
    }
}
# Capability "frontdoor": the environment's public address, one Front Door endpoint per deployable in the system's
# profile (system.json azure.frontDoor; the seed creates it in a resource group of its own, shared by both tiers). It is
# a stack of its own in that group, stack-<slug>-<env>-edge, with the apps this stack reports as origins. Its deny
# settings exclude only this tier's deploy identity. Without the capability, a stack left from before is removed with
# its endpoints.
$frontDoor = if ($system.azure.ContainsKey('frontDoor')) { $system.azure.frontDoor } else { @{} }
$edgeStackName = "$stackName-edge"
$endpoints = @()
# azure.frontDoor.dormant (set-demo-frontdoor.ps1 -Dormant): between classes the profile, the one part with a monthly
# fee, is deleted; the capability stays declared, and the endpoints come back when the system is awake again.
$dormant = [bool] $frontDoor['dormant']
$environmentEntry = $system.environments | Where-Object { $_.name -eq $environmentName } | Select-Object -First 1
if (@($applied.capabilities.value) -contains 'frontdoor' -and -not $dormant) {
    if (-not $frontDoor['profile']) {
        Fail-Step "Environment $environmentName has capability frontdoor, but system.json has no azure.frontDoor: run the seed with azure.frontDoor in the demo file, and add its output to system.json."
    }
    # A static site (hosting "staticwebapp" or "storagewebsite") gets no endpoint: it is served under an address of
    # its own.
    $edgeDeployables = @(foreach ($deployable in @($applied.deployables.value | Where-Object { $_['hosting'] -notin 'staticwebapp', 'storagewebsite' })) {
            @{ name = [string] $deployable.name; origins = @(@{ name = 'primary'; hostName = ([uri] [string] $deployable.url).Host; priority = 1 }) }
        })
    $edgeParameters = @{
        '$schema'      = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#'
        contentVersion = '1.0.0.0'
        parameters     = @{
            slug            = @{ value = $slug }
            environmentName = @{ value = $environmentName }
            profileName     = @{ value = [string] $frontDoor.profile }
            tags            = @{ value = @{ system = $slug; environment = $environmentName; purpose = 'demo' } }
            deployables     = @{ value = $edgeDeployables }
            # Front Door probes every origin from every edge location. Every 10 seconds on a Basic plan
            # (system.planSku for the tier); every 30 on the Free plan, where the probes' answers count against the
            # plan's 165 MB of outbound data a day.
            probeIntervalInSeconds = @{ value = $(if ($system.system.ContainsKey('planSku') -and $system.system.planSku[[string] $environmentEntry.tier] -eq 'B1') { 10 } else { 30 }) }
        }
    }
    $edgeParametersFile = Join-Path ([IO.Path]::GetTempPath()) "stack-$([Guid]::NewGuid().ToString('N')).json"
    $edgeParameters | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $edgeParametersFile -Encoding utf8NoBOM
    try {
        Write-Host "Front Door: stack $edgeStackName in $($frontDoor.resourceGroup), profile $($frontDoor.profile)"
        $edgeResult = Invoke-StackApply -Name $edgeStackName -Group ([string] $frontDoor.resourceGroup) `
            -TemplateFile (Join-Path $root 'infra' 'modules' 'frontdoor.bicep') -ParametersFile $edgeParametersFile
    }
    finally {
        Remove-Item -LiteralPath $edgeParametersFile -Force -ErrorAction SilentlyContinue
    }
    $endpoints = @(($edgeResult | ConvertFrom-Json -AsHashtable).outputs.endpoints.value)
}
elseif ($frontDoor['resourceGroup']) {
    $PSNativeCommandUseErrorActionPreference = $false
    az stack group show --name $edgeStackName --resource-group ([string] $frontDoor.resourceGroup) --output none 2>$null
    $hasEdgeStack = $LASTEXITCODE -eq 0
    $PSNativeCommandUseErrorActionPreference = $true
    if ($hasEdgeStack) {
        # The operator may be removing the same stack, or its group, at this moment (going dormant): only a stack
        # that is still there afterwards is a failure.
        $PSNativeCommandUseErrorActionPreference = $false
        az stack group delete --name $edgeStackName --resource-group ([string] $frontDoor.resourceGroup) --action-on-unmanage deleteResources --yes --output none 2>$null
        # A delete refused because the other one is under way leaves the stack there for a few minutes more: wait for
        # it to go before calling it a failure (cmdemo2, 2026-10-06: the stack was gone two minutes after this step failed).
        $stillThere = $true
        foreach ($attempt in 1..30) {
            az stack group show --name $edgeStackName --resource-group ([string] $frontDoor.resourceGroup) --output none 2>$null
            if ($LASTEXITCODE -ne 0) { $stillThere = $false; break }
            Start-Sleep -Seconds 20
        }
        $PSNativeCommandUseErrorActionPreference = $true
        if ($stillThere) { Fail-Step "Stack $edgeStackName could not be removed from $($frontDoor.resourceGroup)." }
        Write-Highlight "Front Door endpoints of $environmentName removed ($(if ($dormant) { 'the system is dormant' } else { 'capability frontdoor is off' }))."
    }
    elseif ($dormant) {
        Write-Host "Front Door is dormant: $environmentName has no public address until the system is awake again."
    }
}

# A little longer than the apply: the stack removes replaced apps at its end, and the new ones take over.
Start-Sleep -Seconds 30
$downtime = Stop-AvailabilityProbe -Handle $probe
if ($downtime -gt 0) {
    Fail-Step "The apply of $stackName caused $downtime downtime period(s); the timeline is above."
}

$stack = $result | ConvertFrom-Json -AsHashtable
foreach ($deployable in $stack.outputs.deployables.value) {
    $label = if ($deployable.version) { $deployable.version } else { 'placeholder' }
    Write-Highlight "$($deployable.name) in ${environmentName}: $($deployable.url) ($label)"
    Set-OctopusVariable -name "Url.$($deployable.name)" -value $deployable.url
}
foreach ($endpoint in $endpoints) {
    Write-Highlight "$($endpoint.name) in ${environmentName} behind Front Door: $($endpoint.url) ($(@($endpoint.origins).Count) origin(s), probe $($endpoint.probePath))"
    Set-OctopusVariable -name "FrontDoorUrl.$($endpoint.name)" -value $endpoint.url
}
Write-Highlight "Capabilities of ${environmentName}: $($stack.outputs.capabilities.value -join ', ')"
# Said as an exit code: Octopus ends the step with the exit code of the last program the script ran, which may be one
# whose refusal was expected and handled (a dormant system's edge stack is looked for in a group that is gone:
# cmdemo2, release 1.0.61 in tdd, 2026-10-15, failed after everything had been applied).
exit 0
