#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Rotates the SQL administrator password of the environment without downtime beyond a container app's restart.

.DESCRIPTION
    Runbook "Rotate SQL password" of the Octopus project <slug>-system (scheduled monthly in every environment;
    octopus/runbooks.tf inlines this file). Capability CAP-056. It generates a password, sets it on the SQL server
    through the ARM API from a private file (never in an argument), writes it and the connection string to the
    environment's Key Vault, restarts each container app's latest revision so it reads the new secret, and checks
    that each of them answers its health path. The next "Apply environment" reads the password from the vault, so Git
    and the environment stay consistent. The container apps are the only apps that sign in to the database: this
    system has no other database login to rotate.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

# An Azure step can drop the result message of Fail-Step (exit code 255, no reason): the reason is a plain line too.
$octopusFailStep = if (Test-Path -LiteralPath function:Fail-Step) { ${function:Fail-Step} } else { $null }
function Fail-Step {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '')]
    param([string] $Message)
    Write-Host $Message
    if ($octopusFailStep) { & $octopusFailStep $Message }
    exit -1
}

# Every step starts in a fresh worker container. The Azure CLI writes progress spinners and, when it installs Bicep,
# a WARNING line to stderr, which Octopus logs as errors ("SuccessWithWarning"): turn both off.
$env:AZURE_CORE_DISABLE_PROGRESS_BAR = 'true'
$env:AZURE_BICEP_USE_BINARY_FROM_PATH = 'false'

$environmentName = [string] $OctopusParameters['Octopus.Environment.Name']
$slug = [string] $OctopusParameters['System.Slug']
$resourceGroup = [string] $OctopusParameters['Azure.ResourceGroup']
$outputs = (az stack group show --name "stack-$slug-$environmentName" --resource-group $resourceGroup --output json | ConvertFrom-Json -AsHashtable).outputs
$server = [string] $outputs.sqlServerName.value
$vault = [string] $outputs.keyVaultName.value

function Get-RotationSummary {
    # The runbook's last line: what was rotated and what was restarted for it. Only container apps read the
    # administrator's connection string; a system without one restarted nothing, and the line must not claim it did.
    param([Parameter(Mandatory)] [string] $Environment, [Parameter(Mandatory)] [int] $Restarted)
    if ($Restarted -eq 0) { return "SQL administrator password of $Environment rotated; no app uses it, so none was restarted." }
    return "SQL administrator password of $Environment rotated; $Restarted container app$(if ($Restarted -ne 1) { 's' }) restarted and healthy."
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

$folder = Join-Path ([IO.Path]::GetTempPath()) "rotate-$([Guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $folder | Out-Null
chmod 700 $folder
try {
    $password = New-SqlPassword
    $connection = ([string] (az keyvault secret show --vault-name $vault --name sql-connection-string --query value --output tsv)).Trim()
    if ($connection -notmatch 'Password=[^;]*;') {
        Fail-Step "The connection string in $vault has no Password=...; part."
    }
    $serverId = ([string] (az sql server show --resource-group $resourceGroup --name $server --query id --output tsv)).Trim()
    $body = Join-Path $folder 'server.json'
    @{ properties = @{ administratorLoginPassword = $password } } | ConvertTo-Json -Compress | Set-Content -LiteralPath $body -NoNewline
    az rest --method patch --url "https://management.azure.com${serverId}?api-version=2023-08-01" --body "@$body" `
        --headers 'Content-Type=application/json' --output none
    Write-Host "Set a new administrator password on $server"

    $secret = Join-Path $folder 'secret'
    Set-Content -LiteralPath $secret -Value $password -NoNewline
    az keyvault secret set --vault-name $vault --name sql-admin-password --file $secret --content-type text/plain --output none
    Set-Content -LiteralPath $secret -Value ($connection -replace 'Password=[^;]*;', "Password=$password;") -NoNewline
    # The same content type as infra/modules/keyvault.bicep, or the nightly drift check reports the secrets.
    az keyvault secret set --vault-name $vault --name sql-connection-string --file $secret --content-type text/plain --output none
    $password = $null
    $connection = $null
    Write-Host "Updated sql-admin-password and sql-connection-string in $vault"
    $rotatedAt = Get-Date
}
finally {
    Remove-Item -LiteralPath $folder -Recurse -Force -ErrorAction SilentlyContinue
}

# Container Apps reads a new version of a Key Vault secret "within 30 minutes" and then restarts the revisions that use
# it by itself; restarting a revision does not bring the new value sooner (scripts/restart-apps.ps1 says why). An app
# that reads the SQL connection string therefore fails its health path, which queries the database, until that read
# happens: the Nov 1 2026 run in prod ended with the ui app at status 0 for the whole of a 10-minute wait, and the run
# failed (cmdemo1-system #494). Each such app gets those 30 minutes plus 10 to start and answer, counted from the
# vault write. An app that holds no SQL connection string (database false) does not use the password: it is left running.
$refreshMinutes = 30
$startMinutes = 10
$deadline = $rotatedAt.AddMinutes($refreshMinutes + $startMinutes)
$failed = 0
$restarted = 0
# A static site has no database access at all: only container apps restart.
foreach ($deployable in @($outputs.deployables.value | Where-Object { $_['containerApp'] })) {
    $app = [string] $deployable.containerApp
    # An app with no secrets at all has none in its configuration: the query then prints nothing (or a blank line), not an error.
    $secretNames = @(az containerapp show --name $app --resource-group $resourceGroup --query 'properties.configuration.secrets[].name' --output tsv | ForEach-Object { "$_".Trim() })
    if ('sql-connection-string' -notin $secretNames) {
        Write-Host "$app holds no SQL connection string: left running"
        continue
    }
    $appId = ([string] (az containerapp show --name $app --resource-group $resourceGroup --query id --output tsv)).Trim()
    $revision = ([string] (az containerapp show --name $app --resource-group $resourceGroup --query properties.latestRevisionName --output tsv)).Trim()
    az rest --method post --url "https://management.azure.com$appId/revisions/$revision/restart?api-version=2024-03-01" --output none
    $uri = "$(([string] $deployable.url).TrimEnd('/'))$($deployable.healthPath)"
    $status = 0
    while ($true) {
        try { $status = [int] (Invoke-WebRequest -Uri $uri -TimeoutSec 60 -SkipHttpErrorCheck).StatusCode } catch { $status = 0 }
        if ($status -eq 200 -or (Get-Date) -ge $deadline) { break }
        Start-Sleep -Seconds 15
    }
    if ($status -eq 200) {
        Write-Host "$app restarted ($revision) and healthy"
        $restarted++
    }
    else {
        Write-Warning "$app did not answer 200 on $uri within $($refreshMinutes + $startMinutes) minutes of the rotation (Container Apps reads a changed Key Vault secret within $refreshMinutes; last $status)."
        $failed++
    }
}
if ($failed -gt 0) {
    Fail-Step "$failed app(s) of $environmentName are unhealthy after the password rotation."
}
Write-Highlight (Get-RotationSummary -Environment $environmentName -Restarted $restarted)

# Said as an exit code: Octopus ends a step with the exit code of the last program its script ran, which may be one
# whose refusal was expected and handled (a dormant system's resources that are gone: cmdemo2, 2026-10-15).
exit 0
