#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests Get-UnbuiltEnvironment: the environments of system.json the capability checks leave out until the system's
    first deployment to them succeeds.

.DESCRIPTION
    Loads only Get-UnbuiltEnvironment out of scripts/test-capabilities.ps1 (that script runs its checks at the top
    level, so it cannot be dot-sourced). Staging (Dec 9 2026) was declared before its first system deployment: every
    check that read its stack, Application Insights, dashboard entry or cost line failed, so every system release was
    a red build and none could reach staging to create them. No Octopus, no Azure.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-capability-unbuilt-environment.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$scriptPath = Join-Path $PSScriptRoot 'test-capabilities.ps1'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref] $tokens, [ref] $errors)
if ($errors.Count -gt 0) { Write-Output "FAIL test-capabilities.ps1 does not parse: $($errors[0])"; exit 1 }
foreach ($name in 'Get-UnbuiltEnvironment', 'Get-NewEnvironment') {
    $fn = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }, $true)
    . ([scriptblock]::Create($fn.Extent.Text))
}

$failures = 0
function Test-That([string] $Name, [bool] $Ok) {
    if ($Ok) { Write-Output "PASS $Name" } else { Write-Output "FAIL $Name"; $script:failures++ }
}

$envs = @(@{ name = 'tdd' }, @{ name = 'uat' }, @{ name = 'staging' }, @{ name = 'prod' })
$deployed = @('tdd', 'uat', 'prod')
$got = @(Get-UnbuiltEnvironment -Environments $envs -HasSystemDeployment { param($e) $deployed -contains $e }.GetNewClosure())
Test-That 'a declared environment the system never deployed is unbuilt' (($got -join ',') -eq 'staging')

$got = @(Get-UnbuiltEnvironment -Environments $envs -HasSystemDeployment { $true })
Test-That 'every environment deployed: none is left out' ($got.Count -eq 0)

$threw = $false
try { $null = Get-UnbuiltEnvironment -Environments $envs -HasSystemDeployment { param($e) throw "Octopus read of $e failed" } } catch { $threw = $true }
Test-That 'a failed read throws, never treated as unbuilt' $threw

# CAP-070 and CAP-074: an environment the deployable never deployed to is left out of the telemetry checks (the same
# function, asked about the deployable's project instead of the system's).
$telemetry = @('tdd', 'uat', 'staging', 'prod')
$uiDeployed = @('tdd', 'uat', 'prod')
$got = @(Get-UnbuiltEnvironment -Environments @($telemetry | ForEach-Object { @{ name = $_ } }) -HasSystemDeployment { param($e) $uiDeployed -contains $e }.GetNewClosure())
Test-That 'telemetry: an environment ui never deployed to is left out' (($got -join ',') -eq 'staging')
$got = @(Get-UnbuiltEnvironment -Environments @(@{ name = 'staging' }) -HasSystemDeployment { $false })
Test-That 'telemetry: when ui deployed nowhere every environment is left out (the check skips)' (($got -join ',') -eq 'staging')

# CAP-083: a brand-new environment has 24 hours for its first cost.
$now = [datetime]::Parse('2026-12-10T12:00:00Z').ToUniversalTime()
$first = @{ staging = $now.AddHours(-3); uat = $now.AddHours(-30); prod = $null; edge = $now.AddHours(-24) }
$got = @(Get-NewEnvironment -Environments @('staging', 'uat', 'prod', 'edge') -FirstDeployed { param($e) $first[$e] }.GetNewClosure() -Now $now)
Test-That 'cost grace: 3 hours old is new' ($got -contains 'staging')
Test-That 'cost grace: 30 hours old is not' ($got -notcontains 'uat')
Test-That 'cost grace: never deployed (or too old to tell) is not' ($got -notcontains 'prod')
Test-That 'cost grace: exactly 24 hours is not (the grace is over)' ($got -notcontains 'edge')
Test-That 'cost grace: only staging' (($got -join ',') -eq 'staging')
$got = @(Get-NewEnvironment -Environments @() -FirstDeployed { throw 'not read' } -Now $now)
Test-That 'cost grace: nothing absent reads nothing' ($got.Count -eq 0)
$threw = $false
try { $null = Get-NewEnvironment -Environments @('staging') -FirstDeployed { param($e) throw "Octopus read of $e failed" } -Now $now } catch { $threw = $true }
Test-That 'cost grace: a failed read throws, never treated as new or not new' $threw

if ($failures -gt 0) { Write-Output "$failures case(s) failed."; exit 1 }
Write-Output 'All unbuilt-environment checks passed.'
exit 0
