#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests Select-SupersededTask of scripts/supersede-queued-deployments.ps1 (pure, no Octopus).
.EXAMPLE
    pwsh -NoProfile -File scripts/test-supersede-queued-deployments.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
. (Join-Path $PSScriptRoot 'supersede-queued-deployments.ps1') -LoadOnly

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    $a = ConvertTo-Json -InputObject @($Actual) -Compress -Depth 5; $e = ConvertTo-Json -InputObject @($Expected) -Compress -Depth 5
    if ($a -ceq $e) { Write-Host "PASS $Name" } else { Write-Host "FAIL ${Name}: expected $e, got $a"; $script:failures++ }
}
function T($id, $proj, $ver, $state = 'Queued', $env = 'E-tdd') { @{ TaskId = $id; ProjectId = $proj; Project = $proj; EnvironmentId = $env; Version = $ver; State = $state } }

$q = @((T 't1' 'dash' '1.0.2252'), (T 't2' 'dash' '1.0.2290'), (T 't3' 'dash' '1.0.2293'), (T 't4' 'ui' '2.4.2952'), (T 't5' 'ui' '2.4.2965'), (T 't6' 'sys' '1.0.272'))
$c = @(Select-SupersededTask -Queued $q -EnvironmentId 'E-tdd')
Test-Case 'older queued releases of each project are superseded' @($c | ForEach-Object TaskId | Sort-Object) @('t1', 't2', 't4')
Test-Case 'superseded by the newest queued release' @($c | Where-Object TaskId -eq 't1' | ForEach-Object SupersededBy) @('1.0.2293')
Test-Case 'a project with one queued release keeps it' (@($c | Where-Object Project -eq 'sys').Count) 0
Test-Case 'numeric, not text, order (1.0.999 < 1.0.1000)' @(Select-SupersededTask -Queued @((T 'a' 'p' '1.0.1000'), (T 'b' 'p' '1.0.999')) -EnvironmentId 'E-tdd' | ForEach-Object TaskId) @('b')
Test-Case 'executing tasks are never selected' @(Select-SupersededTask -Queued @((T 'x' 'p' '1.0.1' 'Executing'), (T 'y' 'p' '1.0.2')) -EnvironmentId 'E-tdd').Count 0
Test-Case 'other environments are never selected' @(Select-SupersededTask -Queued @((T 'u1' 'p' '1.0.1' 'Queued' 'E-uat'), (T 'u2' 'p' '1.0.2' 'Queued' 'E-uat')) -EnvironmentId 'E-tdd').Count 0
Test-Case 'the same release queued twice is not superseded' @(Select-SupersededTask -Queued @((T 'd1' 'p' '1.0.5'), (T 'd2' 'p' '1.0.5')) -EnvironmentId 'E-tdd').Count 0
Test-Case 'four-part prerelease order' (ConvertTo-ReleaseOrder '1.0.35.1') '000000000001.000000000000.000000000035.000000000001'

if ($failures -gt 0) { Write-Host "$failures FAILED"; exit 1 }
Write-Host 'OK'
