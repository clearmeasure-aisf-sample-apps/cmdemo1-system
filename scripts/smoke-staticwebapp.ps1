#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Smoke test of a static site (the health dashboard) after its deployment, read-only and safe in every environment.

.DESCRIPTION
    Step "Smoke" (pipeline standard D6 + D8) of an Octopus project <slug>-<deployable> with hosting "staticwebapp", right
    after "Verify deployable"; octopus/projects.tf inlines this file. Over HTTP only, against the site the stack created
    (stack output deployables[].url), each read retried while the platform publishes:
      /                  200 and an HTML page
      /version.json      200 and "version" equal to the release (D6: the site serves this release)
      /build-facts.json  200 and JSON naming a commit
      /topology.json     200 and JSON with "generated" (written by the deployment)
    A failure fails the deployment, and the failure-only steps put the previous version back ("Revert deployable",
    "Verify revert", "Revert pin").

    The same file is step "Verify revert" (on failure only): it then expects the version the environment ran before
    (Pin version's PreviousVersion), and passes at once when "Revert deployable" had nothing to put back.

    Rollback drill (tdd only, never uat or prod): while environments/tdd/drill.json on main names this deployable under
    "smokeFail" with an "until" in the future, step "Smoke" fails on purpose, so the rollback is proven on tdd.
#>
# No param block: octopus/projects.tf inlines this file as the step's script body.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$octopusFailStep = if (Test-Path -LiteralPath function:Fail-Step) { ${function:Fail-Step} } else { $null }
function Fail-Step {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '')]
    param([string] $Message)
    Write-Host $Message
    if ($octopusFailStep) { & $octopusFailStep $Message }
    exit -1
}

$environmentName = [string] $OctopusParameters['Octopus.Environment.Name']
$slug = [string] $OctopusParameters['System.Slug']
$repository = [string] $OctopusParameters['System.Repository']
$resourceGroup = [string] $OctopusParameters['Azure.ResourceGroup']
$name = [string] $OctopusParameters['Deployable.Name']
$step = [string] $OctopusParameters['Octopus.Step.Name']
$isRevertCheck = $step -eq 'Verify revert'

if ($isRevertCheck) {
    if ([string] $OctopusParameters['Octopus.Action[Revert deployable].Output.Reverted'] -ne 'True') {
        Write-Highlight "Nothing was put back (Revert deployable did not revert): no revert to verify."
        exit 0
    }
    $expected = [string] $OctopusParameters['Octopus.Action[Pin version].Output.PreviousVersion']
}
else {
    $expected = [string] $OctopusParameters['Octopus.Release.Number']
}

$outputs = (az stack group show --name "stack-$slug-$environmentName" --resource-group $resourceGroup --output json | ConvertFrom-Json -AsHashtable).outputs
$entry = @($outputs.deployables.value | Where-Object { $_.name -eq $name }) | Select-Object -First 1
if (-not $entry) { Fail-Step "Stack stack-$slug-$environmentName has no deployable named $name." }
$url = ([string] $entry.url).TrimEnd('/')

function Get-Page {
    # One read, retried up to 6 times 10 seconds apart while the site does not answer as expected (the platform
    # publishes a deployment for a moment). Returns the text of the last answer and its status.
    param([Parameter(Mandatory)] [string] $Path, [Parameter(Mandatory)] [scriptblock] $Accept)
    $last = ''
    for ($try = 1; $try -le 6; $try++) {
        try {
            $answer = Invoke-WebRequest -Uri "$url$Path" -Headers @{ 'Cache-Control' = 'no-cache' } -TimeoutSec 60 -SkipHttpErrorCheck
            $text = if ($answer.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($answer.Content) } else { [string] $answer.Content }
            $status = [int] $answer.StatusCode
            if ($status -eq 200 -and (& $Accept $text)) { return $text }
            $last = "HTTP $status"
        }
        catch { $last = $_.Exception.Message }
        if ($try -lt 6) { Write-Host "$url$Path not as expected yet ($last), attempt $try of 6"; Start-Sleep -Seconds 10 }
    }
    Fail-Step "Smoke failed: $url$Path answered '$last' after 6 attempts."
}

function Test-JsonText([string] $Text) { try { $null = $Text | ConvertFrom-Json -AsHashtable; $true } catch { $false } }

$null = Get-Page -Path '/' -Accept { param($t) $t -match '<html' }
$served = Get-Page -Path '/version.json' -Accept { param($t) (Test-JsonText $t) -and ([string] ($t | ConvertFrom-Json -AsHashtable).version) -eq $expected }
$null = Get-Page -Path '/build-facts.json' -Accept { param($t) (Test-JsonText $t) -and $t -match '"commit"' }
$null = Get-Page -Path '/topology.json' -Accept { param($t) (Test-JsonText $t) -and $t -match '"generated"' }
Write-Host "Smoke passed on ${url}: serves $name $expected ($(($served | ConvertFrom-Json -AsHashtable).version))"

# Rollback drill: tdd only, by a file on main that expires by itself.
if (-not $isRevertCheck -and $environmentName -eq 'tdd') {
    $drill = $null
    try {
        $drill = Invoke-RestMethod -Uri "https://api.github.com/repos/$repository/contents/environments/tdd/drill.json?ref=main" -Headers @{ Accept = 'application/vnd.github.raw' } -TimeoutSec 30
    }
    catch { $drill = $null }
    if ($drill -is [string]) { $drill = $drill | ConvertFrom-Json -AsHashtable }
    elseif ($drill) { $drill = $drill | ConvertTo-Json -Depth 5 | ConvertFrom-Json -AsHashtable }
    if ($drill -and $drill.ContainsKey('smokeFail') -and [string] $drill.smokeFail.deployable -eq $name) {
        # ConvertFrom-Json turns an ISO 8601 string into a local DateTime; read it as the instant it names.
        $rawUntil = $drill.smokeFail.until
        $until = if ($rawUntil -is [datetime]) { [DateTimeOffset] $rawUntil.ToUniversalTime() }
        else { [DateTimeOffset]::Parse([string] $rawUntil, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AssumeUniversal) }
        if ($until -gt [DateTimeOffset]::UtcNow) {
            Fail-Step "Rollback drill (environments/tdd/drill.json, until $($until.ToString('u'))): smoke fails on purpose so the rollback runs. $([string] $drill.smokeFail.reason)"
        }
        Write-Host "Rollback drill in environments/tdd/drill.json expired at $($until.ToString('u')); not failing."
    }
}
exit 0
