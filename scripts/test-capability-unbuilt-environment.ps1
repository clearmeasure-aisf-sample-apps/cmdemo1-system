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
$fn = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-UnbuiltEnvironment' }, $true)
. ([scriptblock]::Create($fn.Extent.Text))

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

if ($failures -gt 0) { Write-Output "$failures case(s) failed."; exit 1 }
Write-Output 'All unbuilt-environment checks passed.'
exit 0
