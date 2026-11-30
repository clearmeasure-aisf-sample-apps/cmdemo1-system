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
    Test-Case "$($case[0]) is '$($case[1])' on $($case[2]) for static_deployables, tdd only" `
        ([object[]]@(($null -ne $s), [string] $s.Name, [string] $s.Condition, [string] $s.Set, [bool] $s.TddOnly, @($s.Scripts))) `
        ([object[]]@($true, $case[1], $case[2], 'static_deployables', $true, $case[3]))
}
Test-Case 'the rollback steps run in the first environment only' `
    ($projects -match 'static_rollback_environments = \[octopusdeploy_environment\.this\[local\.first_environment\]\.id\]') $true
Test-Case 'Revert deployable gets the GitHub App token' `
    ($variables -match 'revert_staticwebapp\[name\]\.action_id') $true

$order = [regex]::Match($projects, '(?ms)^resource "octopusdeploy_process_steps_order" "deployable" \{(?<body>.*?)^\}').Groups['body'].Value
$sequence = @([regex]::Matches($order, 'octopusdeploy_process_step\.(?<r>\w+)\[each\.key\]\.id') | ForEach-Object { $_.Groups['r'].Value })
$at = @{}; foreach ($r in 'verify', 'smoke_staticwebapp', 'revert_staticwebapp', 'verify_static_revert', 'revert_pin') { $at[$r] = [array]::IndexOf($sequence, $r) }
Test-Case 'order: Verify deployable, Smoke ... Revert deployable, Verify revert, Revert pin' `
    ([object[]]@(($at.verify -ge 0), ($at.smoke_staticwebapp -eq $at.verify + 1), ($at.revert_staticwebapp -gt $at.smoke_staticwebapp), ($at.verify_static_revert -eq $at.revert_staticwebapp + 1), ($at.revert_pin -eq $at.verify_static_revert + 1))) `
    ([object[]]@($true, $true, $true, $true, $true))

# Nothing to put back: both scripts pass and set Reverted False, before any token or HTTP call.
function Invoke-Step([string] $Script, [hashtable] $Parameters) {
    $harness = @'
param($ScriptPath, $ParametersJson)
$global:OctopusParameters = $ParametersJson | ConvertFrom-Json -AsHashtable
$global:Set = @{}
function Set-OctopusVariable($name, $value) { $global:Set[$name] = $value; Write-Host "SET $name=$value" }
function Write-Highlight($m) { Write-Host $m }
function Get-SystemGitHubToken { Write-Host 'TOKEN-REQUESTED'; throw 'no token in tests' }
function Invoke-RestMethod { Write-Host 'HTTP-CALLED'; throw 'no network in tests' }
function Invoke-WebRequest { Write-Host 'HTTP-CALLED'; throw 'no network in tests' }
. $ScriptPath
'@
    $file = Join-Path ([IO.Path]::GetTempPath()) "static-revert-harness-$PID.ps1"
    Set-Content -LiteralPath $file -Value $harness
    # The child's exit code is the result under test, not an error.
    $PSNativeCommandUseErrorActionPreference = $false
    $out = & pwsh -NoProfile -File $file -ScriptPath (Join-Path $root "scripts/$Script") -ParametersJson ($Parameters | ConvertTo-Json -Compress) 2>&1 | Out-String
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

$revertScript = Get-Content -LiteralPath (Join-Path $root 'scripts/revert-staticwebapp.ps1') -Raw
Test-Case 'revert asks only for contents:read and actions:read' `
    ($revertScript -match "Get-SystemGitHubToken -Permission @\{ contents = 'read'; actions = 'read' \}") $true
$deploy = Get-Content -LiteralPath (Join-Path $root 'scripts/deploy-staticwebapp.ps1') -Raw
Test-Case 'deploy takes the reverted folder and version' `
    ([object[]]@(($deploy -match '\$folder = \$env:STATIC_SITE_REVERT_FOLDER'), ($deploy -match '\$version = \$env:STATIC_SITE_REVERT_VERSION'))) ([object[]]@($true, $true))

if ($failures -gt 0) { Write-Host "$failures FAILED"; exit 1 }
Write-Host 'OK'
