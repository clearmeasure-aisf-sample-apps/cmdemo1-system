#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests scripts/record-restore-point.ps1 (step "Record restore point") without Azure or Octopus.

.DESCRIPTION
    Runs the step in a child pwsh with stand-ins for az, Set-OctopusVariable and Write-Highlight: a first deployment
    (no release has succeeded in the environment) with a database that has no backup yet succeeds and records no
    restore point; the same database in an environment that already runs a release fails; a database with a backup
    records the restore point either way.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-record-restore-point.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$step = Join-Path $PSScriptRoot 'record-restore-point.ps1'
$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    if (($Actual | ConvertTo-Json -Compress) -ceq ($Expected | ConvertTo-Json -Compress)) { Write-Output "PASS $Name" }
    else { Write-Output "FAIL $Name`n  expected: $($Expected | ConvertTo-Json -Compress)`n  actual:   $($Actual | ConvertTo-Json -Compress)"; $script:failures++ }
}

function Invoke-Step([string] $Current, [bool] $HasBackup) {
    $backup = if ($HasBackup) { '"2026-12-01T00:00:00Z"' } else { 'null' }
    $wrapper = @"
`$OctopusParameters = @{
    'Octopus.Environment.Name' = 'staging'; 'System.Slug' = 'cmdemo1'; 'Azure.ResourceGroup' = 'rg'
    'Octopus.Project.Name' = 'cmdemo1-ui'; 'Octopus.Release.Number' = '2.4.3324'
    'Octopus.Release.CurrentForEnvironment.Number' = '$Current'
}
function az {
    if (`$args[0] -eq 'stack') { '{"outputs":{"sqlServerName":{"value":"sql"},"databaseName":{"value":"db"}}}' }
    else { '{"earliestRestoreDate":$backup}' }
}
function Set-OctopusVariable { param(`$name, `$value) Write-Output "VARIABLE `$name=`$value" }
function Write-Highlight { param(`$Message) Write-Output "HIGHLIGHT `$Message" }
. '$step'
"@
    $file = Join-Path ([IO.Path]::GetTempPath()) "restore-point-$([guid]::NewGuid()).ps1"
    Set-Content -LiteralPath $file -Value $wrapper
    try {
        $out = & pwsh -NoProfile -File $file 2>&1
        $code = $LASTEXITCODE
        @{ Exit = $code; Text = (@($out) -join "`n") }
    }
    finally { Remove-Item -LiteralPath $file -ErrorAction SilentlyContinue }
}

$r = Invoke-Step -Current '' -HasBackup $false
Test-Case 'first deployment, no backup: succeeds' $r.Exit 0
Test-Case 'first deployment, no backup: says no restore point, first deployment' ($r.Text -match 'No restore point: first deployment of cmdemo1-ui 2\.4\.3324 to staging') $true
Test-Case 'first deployment, no backup: no RestorePoint variable' ($r.Text -match 'VARIABLE RestorePoint') $false

$r = Invoke-Step -Current '2.4.3320' -HasBackup $false
# The step ends through Fail-Step (exit -1; Octopus reports 255): what shows it failed is the reason and no success line.
Test-Case 'a release already runs, no backup: records nothing' @(($r.Text -match 'No restore point'), ($r.Text -match 'VARIABLE RestorePoint'), ($r.Text -match 'HIGHLIGHT')) @($false, $false, $false)
Test-Case 'a release already runs, no backup: says why' ($r.Text -match 'has no automatic backup to restore from yet') $true

foreach ($current in '', '2.4.3320') {
    $r = Invoke-Step -Current $current -HasBackup $true
    Test-Case "backup present (current '$current'): succeeds and records the restore point" @($r.Exit, ($r.Text -match 'VARIABLE RestorePoint=20'), ($r.Text -match 'HIGHLIGHT Restore point before cmdemo1-ui 2\.4\.3324')) @(0, $true, $true)
}

if ($failures -gt 0) { Write-Output "$failures case(s) failed."; exit 1 }
Write-Output 'All restore-point cases passed.'
exit 0
