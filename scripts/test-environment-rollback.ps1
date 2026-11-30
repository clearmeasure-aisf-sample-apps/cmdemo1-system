#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests scripts/environment-rollback.ps1 (D2 restore point and D10 revert of <slug>-system) without Azure, GitHub or
    Octopus: the planners, then each step's run with az, the GitHub download and the Octopus functions stood in for.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-environment-rollback.ps1
#>
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification = 'Test report on the console')]
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidOverwritingBuiltInCmdlets', '', Justification = 'Stands in for the GitHub download')]
[CmdletBinding()]
param()
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'
$script = Join-Path $PSScriptRoot 'environment-rollback.ps1'
Set-Variable -Name LoadOnly -Value $true
. $script
Set-Variable -Name LoadOnly -Value $false

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    $actualJson = ConvertTo-Json -InputObject @($Actual) -Compress -Depth 6
    $expectedJson = ConvertTo-Json -InputObject @($Expected) -Compress -Depth 6
    if ($actualJson -ceq $expectedJson) { Write-Host "PASS $Name" }
    else { Write-Host "FAIL ${Name}: expected $expectedJson, got $actualJson"; $script:failures++ }
}

$sha = 'a' * 40
$old = 'b' * 40

# ---- planners
Test-Case 'commit from the notes of job system-release' (Get-ReleaseCommit "Commit ${sha}: Merge pull request #1 (x)") $sha
Test-Case 'notes without a commit name none' (Get-ReleaseCommit 'manual run') ''
Test-Case 'a short sha is not a commit' (Get-ReleaseCommit 'Commit abc123: x') ''
Test-Case 'tag name per environment' (Get-AppliedReleaseTagName 'uat') 'systemRelease-uat'

$p = Resolve-RestorePoint -CurrentRelease '1.0.280' -Tag "1.0.280 $old"
Test-Case 'restore point: tag of the release Octopus says runs' @($p.Recorded, $p.Release, $p.Commit) @($true, '1.0.280', $old)
$p = Resolve-RestorePoint -CurrentRelease '1.0.280' -Tag "1.0.279 $old"
Test-Case 'restore point: tag of another release is none' @($p.Recorded, $p.Commit) @($false, '')
$p = Resolve-RestorePoint -CurrentRelease '1.0.280' -Tag ''
Test-Case 'restore point: no tag is none' @($p.Recorded, $p.Release) @($false, '1.0.280')
$p = Resolve-RestorePoint -CurrentRelease '' -Tag "1.0.280 $old"
Test-Case 'restore point: no successful deployment yet is none' $p.Recorded $false
$p = Resolve-RestorePoint -CurrentRelease '1.0.280' -Tag "1.0.280 nothex"
Test-Case 'restore point: an unreadable tag is none' $p.Recorded $false

Test-Case 'revert: failed before the restore point skips' (Resolve-RevertAction -Recorded '' -Release '' -Commit '' -FailedRelease '1.0.281').Action 'Skip'
Test-Case 'revert: no restore point skips' (Resolve-RevertAction -Recorded 'False' -Release '1.0.280' -Commit '' -FailedRelease '1.0.281').Action 'Skip'
Test-Case 'revert: recorded but no commit skips' (Resolve-RevertAction -Recorded 'True' -Release '1.0.280' -Commit '' -FailedRelease '1.0.281').Action 'Skip'
Test-Case 'revert: a redeployment of the same release skips' (Resolve-RevertAction -Recorded 'True' -Release '1.0.281' -Commit $old -FailedRelease '1.0.281').Action 'Skip'
Test-Case 'revert: restore point applies' (Resolve-RevertAction -Recorded 'True' -Release '1.0.280' -Commit $old -FailedRelease '1.0.281').Action 'Apply'

Test-Case 'verify revert: reverted verifies' (Resolve-RevertVerify -Reverted 'True' -Skipped 'False') 'Verify'
Test-Case 'verify revert: skipped skips' (Resolve-RevertVerify -Reverted 'False' -Skipped 'True') 'Skip'
Test-Case 'verify revert: failed revert fails' (Resolve-RevertVerify -Reverted 'False' -Skipped 'False') 'Fail'
Test-Case 'verify revert: revert never ran fails' (Resolve-RevertVerify -Reverted '' -Skipped '') 'Fail'

# ---- the steps, with stand-ins
# State the stand-ins share with the step script, which runs in a scope of its own and finds $state by dynamic scope.
$state = @{ outputs = @{}; highlights = @(); azCalls = @(); tags = @{}; failed = ''; downloaded = ''; appliedFrom = ''; verifyRan = $false }
$OctopusParameters = [Collections.Generic.Dictionary[string, string]]::new()
function Set-OctopusVariable {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '', Justification = 'Stands in for Octopus')]
    param([string] $name, [string] $value)
    $state.outputs[$name] = $value
}
function Write-Highlight([string] $Message) { $state.highlights += $Message }
function Fail-Step {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '', Justification = 'Stands in for Octopus')]
    param([string] $Message)
    $state.failed = $Message
}
function Get-SystemGitHubToken($Permission) { 'test-token' }
function az {
    $state.azCalls += ($args -join ' ')
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'group' -and $args -contains 'tags') { return ($state.tags | ConvertTo-Json -Compress) }
    if ($args[0] -eq 'group' -and $args -contains 'id') { return '/subscriptions/s/resourceGroups/rg-test' }
    if ($args[0] -eq 'tag') { return }
}
function Invoke-Step([hashtable] $Parameters) {
    $state.outputs = @{}; $state.highlights = @(); $state.azCalls = @(); $state.failed = ''
    $OctopusParameters.Clear()
    foreach ($k in $Parameters.Keys) { $OctopusParameters[$k] = $Parameters[$k] }
    & $script
    $LASTEXITCODE
}
$base = @{ 'Octopus.Environment.Name' = 'uat'; 'Azure.ResourceGroup' = 'rg-test'; 'Octopus.Release.Number' = '1.0.281'; 'System.Repository' = 'org/repo' }

$state.tags = @{ 'systemRelease-uat' = "1.0.280 $old"; other = 'kept' }
$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Record restore point'; 'Octopus.Release.CurrentForEnvironment.Number' = '1.0.280' })
Test-Case 'step restore point: outputs' @($code, $state.outputs.Recorded, $state.outputs.Release, $state.outputs.Commit) @(0, 'True', '1.0.280', $old)

$state.tags = @{}
$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Record restore point'; 'Octopus.Release.CurrentForEnvironment.Number' = '1.0.280' })
Test-Case 'step restore point: none without the tag, and says so' @($code, $state.outputs.Recorded, ($state.highlights[0] -like 'No restore point for uat*')) @(0, 'False', $true)

$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Record applied release'; 'Octopus.Release.Notes' = "Commit ${sha}: change" })
Test-Case 'step record applied: merges the tag' @($code, [string] @($state.azCalls | Where-Object { $_ -like 'tag update *' })[0]) @(0, "tag update --resource-id /subscriptions/s/resourceGroups/rg-test --operation Merge --tags systemRelease-uat=1.0.281 $sha --output none")

$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Record applied release'; 'Octopus.Release.Notes' = 'manual run' })
Test-Case 'step record applied: notes without a commit write nothing and pass' @($code, @($state.azCalls).Count) @(0, 0)

$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Revert environment' })
Test-Case 'step revert: failure before the restore point reverts nothing' @($code, $state.outputs.Reverted, $state.outputs.Skipped, $state.failed) @(0, 'False', 'True', '')

# A revert that applies: the restore point's commit comes as a GitHub tarball holding its own apply-environment.ps1.
$fixture = Join-Path ([IO.Path]::GetTempPath()) "rollback-test-$([Guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path (Join-Path $fixture 'org-repo-bbbbbbb' 'scripts') -Force | Out-Null
Set-Content -LiteralPath (Join-Path $fixture 'org-repo-bbbbbbb' 'scripts' 'apply-environment.ps1') -Value @'
$state.appliedFrom = [string] $OctopusParameters['Octopus.Action.Package[system].ExtractedPath']
exit ([int] $env:ROLLBACK_TEST_EXIT)
'@
tar -czf (Join-Path $fixture 'release.tar.gz') -C $fixture 'org-repo-bbbbbbb'
function Invoke-WebRequest([string] $Uri, $Headers, [string] $OutFile) {
    $state.downloaded = $Uri
    Copy-Item -LiteralPath (Join-Path $fixture 'release.tar.gz') -Destination $OutFile
}
$revert = $base + @{
    'Octopus.Step.Name'                                  = 'Revert environment'
    'Octopus.Action[Record restore point].Output.Recorded' = 'True'
    'Octopus.Action[Record restore point].Output.Release'  = '1.0.280'
    'Octopus.Action[Record restore point].Output.Commit'   = $old
}
$env:ROLLBACK_TEST_EXIT = '0'
$code = Invoke-Step $revert
Test-Case 'step revert: applies the restore point commit with its own script' @($code, $state.outputs.Reverted, $state.outputs.RevertedRelease, $state.downloaded, ((Split-Path -Leaf $state.appliedFrom) -eq 'org-repo-bbbbbbb')) @(0, 'True', '1.0.280', "https://api.github.com/repos/org/repo/tarball/$old", $true)

$env:ROLLBACK_TEST_EXIT = '3'
$code = Invoke-Step $revert
Test-Case 'step revert: a failed apply of the restore point fails the step' @($code, $state.outputs.Reverted, ($state.failed -like '*exit code 3*')) @(-1, 'False', $true)
Remove-Item Env:ROLLBACK_TEST_EXIT
Remove-Item -LiteralPath $fixture -Recurse -Force

$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Verify environment revert'; 'Octopus.Action[Revert environment].Output.Reverted' = 'False'; 'Octopus.Action[Revert environment].Output.Skipped' = 'True' })
Test-Case 'step verify revert: nothing reverted passes' @($code, $state.failed) @(0, '')
$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Verify environment revert'; 'Octopus.Action[Revert environment].Output.Reverted' = 'False'; 'Octopus.Action[Revert environment].Output.Skipped' = 'False' })
Test-Case 'step verify revert: failed revert fails' @($code, ($state.failed -like 'The revert is not verified*')) @(-1, $true)

# The step body Terraform builds for "Verify environment revert": this file, then verify-environment.ps1 as a script
# block (it has a param block), so a revert to verify falls through to it.
$body = Join-Path ([IO.Path]::GetTempPath()) "verify-revert-$([Guid]::NewGuid().ToString('N')).ps1"
Set-Content -LiteralPath $body -Value (@((Get-Content -Raw $script), '$rbVerify = {', (Get-Content -Raw (Join-Path $PSScriptRoot 'verify-environment.ps1')), '}', '& $rbVerify -LoadOnly; $state.verifyRan = $true; exit 0') -join "`n")
$state.verifyRan = $false
$script = $body
$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Verify environment revert'; 'Octopus.Action[Revert environment].Output.Reverted' = 'True'; 'Octopus.Action[Revert environment].Output.RevertedRelease' = '1.0.280' })
Test-Case 'step verify revert: a revert falls through to verify-environment.ps1' @($code, $state.verifyRan) @(0, $true)
Remove-Item -LiteralPath $body -Force

$unknown = Join-Path $PSScriptRoot 'environment-rollback.ps1'
$script = $unknown
$code = Invoke-Step ($base + @{ 'Octopus.Step.Name' = 'Something else' })
Test-Case 'an unknown step fails' $code (-1)

if ($failures -gt 0) { Write-Host "$failures FAILED"; exit 1 }
Write-Host 'All environment-rollback checks passed.'
