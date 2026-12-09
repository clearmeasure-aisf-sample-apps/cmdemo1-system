#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests the smoke test and rollback of static sites (pipeline standard rollout step 6).

.DESCRIPTION
    Reads octopus/projects.tf (no Octopus, no terraform apply): for local.static_deployables, "Smoke" after
    "Verify deployable"; on failure "Revert deployable", "Verify revert", then "Revert pin"; all three in the first
    environment only until the tdd drill has proven them. Then runs scripts/revert-staticwebapp.ps1 and
    scripts/smoke-staticwebapp.ps1 in a child pwsh with nothing to put back, which must pass without any network
    call, and checks that scripts/deploy-staticwebapp.ps1 takes the reverted folder and version.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-static-revert.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    $actualJson = ConvertTo-Json -InputObject @($Actual) -Compress -Depth 6
    $expectedJson = ConvertTo-Json -InputObject @($Expected) -Compress -Depth 6
    if ($actualJson -ceq $expectedJson) { Write-Host "PASS $Name" }
    else { Write-Host "FAIL ${Name}: expected $expectedJson, got $actualJson"; $script:failures++ }
}

$root = Split-Path -Parent $PSScriptRoot
$projects = Get-Content -LiteralPath (Join-Path $root 'octopus/projects.tf') -Raw
$variables = Get-Content -LiteralPath (Join-Path $root 'octopus/variables.tf') -Raw

$steps = @{}
foreach ($block in [regex]::Matches($projects, '(?ms)^resource "octopusdeploy_process_step" "(?<resource>\w+)" \{(?<body>.*?)^\}')) {
    $body = $block.Groups['body'].Value
    $condition = [regex]::Match($body, '(?m)^  condition\s+= "(?<c>[^"]+)"')
    $steps[$block.Groups['resource'].Value] = @{
        Name         = [regex]::Match($body, '(?m)^  name\s+= "(?<n>[^"]+)"').Groups['n'].Value
        Condition    = if ($condition.Success) { $condition.Groups['c'].Value } else { 'Success' }
        Set          = [regex]::Match($body, '(?m)^  for_each = local\.(?<s>\w+)').Groups['s'].Value
        Scripts      = @([regex]::Matches($body, 'scripts/(?<f>[\w.-]+\.ps1)') | ForEach-Object { $_.Groups['f'].Value })
        TddOnly      = $body -match '(?m)^  environments\s+= local\.static_rollback_environments'
    }
}
foreach ($case in @(
        @('smoke_staticwebapp', 'Smoke', 'Success', @('smoke-staticwebapp.ps1')),
        @('revert_staticwebapp', 'Revert deployable', 'Failure', @('revert-staticwebapp.ps1', 'deploy-staticwebapp.ps1')),
        @('verify_static_revert', 'Verify revert', 'Failure', @('smoke-staticwebapp.ps1')))) {
    $s = $steps[$case[0]]
    Test-Case "$($case[0]) is '$($case[1])' on $($case[2]) for static_deployables, scoped by static_rollback_environments" `
        ([object[]]@(($null -ne $s), [string] $s.Name, [string] $s.Condition, [string] $s.Set, [bool] $s.TddOnly, @($s.Scripts))) `
        ([object[]]@($true, $case[1], $case[2], 'static_deployables', $true, $case[3]))
}
# "Record address" (scripts/record-address.ps1): in every environment, on success, right after "Smoke", with the token.
$address = $steps['record_address']
Test-Case "record_address is 'Record address' on Success for static_deployables, in every environment, with its own script" `
    ([object[]]@(($null -ne $address), [string] $address.Name, [string] $address.Condition, [string] $address.Set, [bool] $address.TddOnly, @($address.Scripts))) `
    ([object[]]@($true, 'Record address', 'Success', 'static_deployables', $false, @('record-address.ps1')))
Test-Case 'Record address gets the GitHub App token' `
    ($variables -match 'record_address\[name\]\.action_id') $true
Test-Case 'the rollback steps run in every environment (proven in tdd first, rollout step 6)' `
    ($projects -match 'static_rollback_environments = \[for e in octopusdeploy_environment\.this : e\.id\]') $true
Test-Case 'Revert deployable gets the GitHub App token' `
    ($variables -match 'revert_staticwebapp\[name\]\.action_id') $true

$order = [regex]::Match($projects, '(?ms)^resource "octopusdeploy_process_steps_order" "deployable" \{(?<body>.*?)^\}').Groups['body'].Value
$sequence = @([regex]::Matches($order, 'octopusdeploy_process_step\.(?<r>\w+)\[each\.key\]\.id') | ForEach-Object { $_.Groups['r'].Value })
$at = @{}; foreach ($r in 'verify', 'smoke_staticwebapp', 'record_address', 'revert_staticwebapp', 'verify_static_revert', 'revert_pin') { $at[$r] = [array]::IndexOf($sequence, $r) }
Test-Case 'order: Verify deployable, Smoke ... Revert deployable, Verify revert, Revert pin' `
    ([object[]]@(($at.verify -ge 0), ($at.smoke_staticwebapp -eq $at.verify + 1), ($at.revert_staticwebapp -gt $at.smoke_staticwebapp), ($at.verify_static_revert -eq $at.revert_staticwebapp + 1), ($at.revert_pin -eq $at.verify_static_revert + 1))) `
    ([object[]]@($true, $true, $true, $true, $true))
Test-Case 'order: Smoke, Record address, then the rollback steps' `
    ([object[]]@(($at.record_address -eq $at.smoke_staticwebapp + 1), ($at.record_address -lt $at.revert_staticwebapp))) `
    ([object[]]@($true, $true))

# Nothing to put back: both scripts pass and set Reverted False, before any token or HTTP call.
function Invoke-Step([string] $Script, [hashtable] $Parameters, [string] $Drill = '') {
    $harness = @'
param($ScriptPath, $ParametersJson, $DrillJson)
$global:OctopusParameters = $ParametersJson | ConvertFrom-Json -AsHashtable
$global:TestDrillJson = $DrillJson
$global:Set = @{}
function Set-OctopusVariable($name, $value) { $global:Set[$name] = $value; Write-Host "SET $name=$value" }
function Write-Highlight($m) { Write-Host $m }
function Get-SystemGitHubToken { Write-Host 'TOKEN-REQUESTED'; throw 'no token in tests' }
if ($DrillJson) {
    # A healthy site serving the release, and environments/tdd/drill.json as GitHub's raw content answers it.
    function az { '{"outputs":{"deployables":{"value":[{"name":"dashboard","url":"https://site.test"}]}}}' }
    function Invoke-RestMethod { $global:TestDrillJson }
    function Invoke-WebRequest($Uri) {
        $body = switch -Wildcard ($Uri) {
            '*/version.json' { '{"version":"' + $global:OctopusParameters['Octopus.Release.Number'] + '"}' }
            '*/build-facts.json' { '{"commit":"abc"}' }
            '*/topology.json' { '{"generated":"now"}' }
            default { '<html></html>' }
        }
        [pscustomobject] @{ StatusCode = 200; Content = $body }
    }
}
else {
    function Invoke-RestMethod { Write-Host 'HTTP-CALLED'; throw 'no network in tests' }
    function Invoke-WebRequest { Write-Host 'HTTP-CALLED'; throw 'no network in tests' }
}
# exit inside a dot-sourced script ends only that script; pass its exit code on as the harness's.
$global:LASTEXITCODE = 0
. $ScriptPath
exit $LASTEXITCODE
'@
    $file = Join-Path ([IO.Path]::GetTempPath()) "static-revert-harness-$PID.ps1"
    Set-Content -LiteralPath $file -Value $harness
    # The child's exit code is the result under test, not an error.
    $PSNativeCommandUseErrorActionPreference = $false
    $out = & pwsh -NoProfile -File $file -ScriptPath (Join-Path $root "scripts/$Script") -ParametersJson ($Parameters | ConvertTo-Json -Compress) -DrillJson $Drill 2>&1 | Out-String
    $code = $LASTEXITCODE
    Remove-Item -LiteralPath $file -Force
    return @{ Code = $code; Out = $out }
}
$base = @{ 'System.Repository' = 'org/sys'; 'Deployable.Name' = 'dashboard'; 'Octopus.Environment.Name' = 'tdd' }
$r = Invoke-Step 'revert-staticwebapp.ps1' ($base + @{ 'Octopus.Action[Pin version].Output.Pinned' = 'False'; 'Octopus.Action[Pin version].Output.PreviousVersion' = '1.0.1' })
Test-Case 'revert with no pin: passes, Reverted False, no token, no HTTP' `
    ([object[]]@($r.Code, ($r.Out -match 'SET Reverted=False'), ($r.Out -match 'TOKEN-REQUESTED|HTTP-CALLED'))) ([object[]]@(0, $true, $false))
$r = Invoke-Step 'revert-staticwebapp.ps1' ($base + @{ 'Octopus.Action[Pin version].Output.Pinned' = 'True'; 'Octopus.Action[Pin version].Output.PreviousVersion' = '' })
Test-Case 'revert with no previous version: passes, Reverted False, no token' `
    ([object[]]@($r.Code, ($r.Out -match 'SET Reverted=False'), ($r.Out -match 'TOKEN-REQUESTED'))) ([object[]]@(0, $true, $false))
$r = Invoke-Step 'revert-staticwebapp.ps1' ($base + @{ 'Octopus.Action[Pin version].Output.Pinned' = 'True'; 'Octopus.Action[Pin version].Output.PreviousVersion' = '1.0.2262' })
Test-Case 'revert with a previous version asks for the token (read-only) and fails closed without it' `
    ([object[]]@(($r.Code -ne 0), ($r.Out -match 'TOKEN-REQUESTED'), ($r.Out -match 'SET Reverted=True'))) ([object[]]@($true, $true, $false))
$r = Invoke-Step 'smoke-staticwebapp.ps1' ($base + @{ 'Octopus.Step.Name' = 'Verify revert'; 'Octopus.Action[Revert deployable].Output.Reverted' = 'False' })
Test-Case 'Verify revert with nothing reverted passes without HTTP' `
    ([object[]]@($r.Code, ($r.Out -match 'HTTP-CALLED'))) ([object[]]@(0, $false))

# Rollback drill: environments/tdd/drill.json fails Smoke on tdd until its "until" (an instant, whatever the worker's
# time zone), and never in another environment or after it expires.
$smoke = $base + @{ 'Octopus.Step.Name' = 'Smoke'; 'Octopus.Release.Number' = '1.0.9'; 'System.Slug' = 'cmdemo1'; 'Azure.ResourceGroup' = 'rg' }
function New-Drill([DateTimeOffset] $Until) { '{"smokeFail":{"deployable":"dashboard","until":"' + $Until.UtcDateTime.ToString('yyyy-MM-ddTHH:mm:ssZ') + '","reason":"drill"}}' }
$soon = New-Drill ([DateTimeOffset]::UtcNow.AddMinutes(20))
$past = New-Drill ([DateTimeOffset]::UtcNow.AddMinutes(-20))
foreach ($zone in 'UTC', 'America/Los_Angeles', 'Asia/Tokyo') {
    $env:TZ = $zone
    $r = Invoke-Step 'smoke-staticwebapp.ps1' $smoke $soon
    Test-Case "drill in 20 minutes fails Smoke on tdd (worker in $zone)" ([object[]]@(($r.Code -ne 0), ($r.Out -match 'Rollback drill'))) ([object[]]@($true, $true))
    $r = Invoke-Step 'smoke-staticwebapp.ps1' $smoke $past
    Test-Case "drill that expired 20 minutes ago passes Smoke (worker in $zone)" ([object[]]@($r.Code, ($r.Out -match 'expired'))) ([object[]]@(0, $true))
}
Remove-Item Env:TZ
$uat = $smoke.Clone(); $uat['Octopus.Environment.Name'] = 'uat'
$r = Invoke-Step 'smoke-staticwebapp.ps1' $uat $soon
Test-Case 'drill never fails Smoke in uat' $r.Code 0

$revertScript = Get-Content -LiteralPath (Join-Path $root 'scripts/revert-staticwebapp.ps1') -Raw
Test-Case 'revert asks only for contents:read and actions:read' `
    ($revertScript -match "Get-SystemGitHubToken -Permission @\{ contents = 'read'; actions = 'read' \}") $true
$deploy = Get-Content -LiteralPath (Join-Path $root 'scripts/deploy-staticwebapp.ps1') -Raw
Test-Case 'deploy takes the reverted folder and version' `
    ([object[]]@(($deploy -match '\$folder = \$env:STATIC_SITE_REVERT_FOLDER'), ($deploy -match '\$version = \$env:STATIC_SITE_REVERT_VERSION'))) ([object[]]@($true, $true))

if ($failures -gt 0) { Write-Host "$failures FAILED"; exit 1 }
Write-Host 'OK'
