#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    D2 and D10 of the pipeline standard for project <slug>-system: the restore point of "Apply environment" and the
    revert to the release the environment ran before.

.DESCRIPTION
    One script, four steps of <slug>-system (octopus/projects.tf); what it does follows from the step's name:

    - "Record restore point" (before "Apply environment"): which release the environment runs now, and its commit.
      The release is Octopus.Release.CurrentForEnvironment.Number (the last successful deployment); its commit is the
      resource group's tag systemRelease-<env> ("<release> <commit>"), which "Record applied release" wrote when that
      deployment succeeded. A tag that names another release (or none) is no restore point: the step says so and the
      revert will not guess. (A seed run sets the group's tags anew and so drops it until the next success.)
    - "Record applied release" (last, on success): writes that tag for this release, with the commit of the release
      notes ("Commit <sha>: ..." from job system-release). It never fails the deployment: a tag it could not write
      leaves the next deployment without a restore point, which that deployment says.
    - "Revert environment" (on failure): when the restore point was recorded and the deployment failed after it,
      applies the restore point's commit again: that commit's infra/ and scripts/apply-environment.ps1 (the GitHub
      tarball, read with the system's own token), with today's versions.json, as "Apply environment" would have.
      Output Reverted (True/False) and RevertedRelease.
    - "Verify environment revert" (on failure, joined before scripts/verify-environment.ps1): skips when nothing was
      put back, fails when the revert failed, and otherwise lets the verify that follows check the environment.

    The failed deployment stays Failed either way, so the deployments monitor and auto-promote see it.
#>
# No param block: octopus/projects.tf joins this file with scripts/github-token.ps1 or scripts/verify-environment.ps1.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

function Get-AppliedReleaseTagName {
    param([Parameter(Mandatory)] [string] $Environment)
    "systemRelease-$Environment"
}

function Get-ReleaseCommit {
    # The commit of a <slug>-system release: job system-release writes the notes as "Commit <sha>: <message>".
    param([AllowEmptyString()] [string] $Notes)
    $m = [regex]::Match([string] $Notes, '^\s*Commit ([0-9a-f]{40})\b')
    if ($m.Success) { $m.Groups[1].Value } else { '' }
}

function Resolve-RestorePoint {
    # The restore point, from the release Octopus says the environment runs and the tag the last success wrote.
    param(
        [AllowEmptyString()] [string] $CurrentRelease,
        [AllowEmptyString()] [string] $Tag
    )
    if ([string]::IsNullOrWhiteSpace($CurrentRelease)) {
        return [pscustomobject]@{ Recorded = $false; Release = ''; Commit = ''; Reason = 'the environment has no successful deployment of this project yet' }
    }
    $m = [regex]::Match([string] $Tag, '^(\S+) ([0-9a-f]{40})$')
    if (-not $m.Success) {
        return [pscustomobject]@{ Recorded = $false; Release = $CurrentRelease; Commit = ''; Reason = "no commit is recorded for $CurrentRelease (the tag is missing or unreadable: it is written by 'Record applied release' from the first success with that step)" }
    }
    if ($m.Groups[1].Value -ne $CurrentRelease) {
        return [pscustomobject]@{ Recorded = $false; Release = $CurrentRelease; Commit = ''; Reason = "the recorded commit belongs to $($m.Groups[1].Value), not to $CurrentRelease, the release Octopus says runs here" }
    }
    [pscustomobject]@{ Recorded = $true; Release = $CurrentRelease; Commit = $m.Groups[2].Value; Reason = '' }
}

function Resolve-RevertAction {
    # What "Revert environment" does: Skip (nothing to put back, or nothing to put it back to) or Apply.
    param(
        [AllowEmptyString()] [string] $Recorded,
        [AllowEmptyString()] [string] $Release,
        [AllowEmptyString()] [string] $Commit,
        [AllowEmptyString()] [string] $FailedRelease
    )
    if ($Recorded -eq '') {
        return [pscustomobject]@{ Action = 'Skip'; Reason = 'the deployment failed before its restore point (the sign-off or an earlier step): Apply environment did not run, so nothing changed' }
    }
    if ($Recorded -ne 'True' -or $Commit -notmatch '^[0-9a-f]{40}$') {
        return [pscustomobject]@{ Action = 'Skip'; Reason = 'no restore point was recorded (its step says why), so there is no release to put back: repair by deploying a good release' }
    }
    if ($Release -eq $FailedRelease) {
        return [pscustomobject]@{ Action = 'Skip'; Reason = "the restore point is $Release itself (a redeployment): applying it again would repeat what failed" }
    }
    [pscustomobject]@{ Action = 'Apply'; Reason = '' }
}

function Resolve-RevertVerify {
    # What "Verify environment revert" does with the outputs of "Revert environment".
    param([AllowEmptyString()] [string] $Reverted, [AllowEmptyString()] [string] $Skipped)
    if ($Reverted -eq 'True') { return 'Verify' }
    if ($Skipped -eq 'True') { return 'Skip' }
    'Fail'
}

if ((Get-Variable -Name LoadOnly -ValueOnly -ErrorAction SilentlyContinue) -eq $true) { return }

$ProgressPreference = 'SilentlyContinue'
$env:AZURE_CORE_DISABLE_PROGRESS_BAR = 'true'
$env:AZURE_BICEP_CHECK_VERSION = 'false'

$rbStep = [string] $OctopusParameters['Octopus.Step.Name']
$rbEnvironment = [string] $OctopusParameters['Octopus.Environment.Name']
$rbGroup = [string] $OctopusParameters['Azure.ResourceGroup']
$rbRelease = [string] $OctopusParameters['Octopus.Release.Number']
$rbTagName = Get-AppliedReleaseTagName -Environment $rbEnvironment
$rbPoint = 'Octopus.Action[Record restore point].Output'

function Write-StepLine {
    # The Octopus task log is the host: what a step says goes there.
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification = 'The Octopus task log')]
    param([string] $Message)
    Write-Host $Message
}

function Exit-RollbackStep([string] $Message) {
    # An Azure step can drop the result message of Fail-Step (exit code 255, no reason): the reason is a plain line too.
    Write-StepLine $Message
    Fail-Step $Message
    exit -1
}

switch ($rbStep) {
    'Record restore point' {
        $PSNativeCommandUseErrorActionPreference = $true
        $tags = az group show --name $rbGroup --query tags --output json | ConvertFrom-Json -AsHashtable
        $tag = if ($tags -and $tags.ContainsKey($rbTagName)) { [string] $tags[$rbTagName] } else { '' }
        $current = [string] $OctopusParameters['Octopus.Release.CurrentForEnvironment.Number']
        $point = Resolve-RestorePoint -CurrentRelease $current -Tag $tag
        Set-OctopusVariable -name 'Recorded' -value ([string] $point.Recorded)
        Set-OctopusVariable -name 'Release' -value $point.Release
        Set-OctopusVariable -name 'Commit' -value $point.Commit
        if ($point.Recorded) {
            Write-Highlight "Restore point of ${rbEnvironment}: release $($point.Release), commit $($point.Commit). A failure from here on applies it again (Revert environment)."
        }
        else {
            Write-Highlight "No restore point for ${rbEnvironment}: $($point.Reason). A failure of this deployment is not reverted."
        }
        exit 0
    }
    'Record applied release' {
        $commit = Get-ReleaseCommit -Notes ([string] $OctopusParameters['Octopus.Release.Notes'])
        if (-not $commit) {
            Write-Highlight "Release $rbRelease names no commit in its notes: no restore point is recorded for it, so a failure of the next deployment to $rbEnvironment is not reverted."
            exit 0
        }
        $PSNativeCommandUseErrorActionPreference = $false
        $id = az group show --name $rbGroup --query id --output tsv 2>$null
        if ($LASTEXITCODE -eq 0 -and $id) { az tag update --resource-id $id --operation Merge --tags "$rbTagName=$rbRelease $commit" --output none 2>$null }
        if ($LASTEXITCODE -ne 0 -or -not $id) {
            Write-Highlight "Could not record release $rbRelease ($commit) on $rbGroup (tag $rbTagName): the next deployment to $rbEnvironment has no restore point and says so."
            exit 0
        }
        Write-Highlight "$rbEnvironment runs release $rbRelease (commit $commit): recorded as the restore point of the next deployment."
        exit 0
    }
    'Revert environment' {
        $plan = Resolve-RevertAction -Recorded ([string] $OctopusParameters["$rbPoint.Recorded"]) -Release ([string] $OctopusParameters["$rbPoint.Release"]) -Commit ([string] $OctopusParameters["$rbPoint.Commit"]) -FailedRelease $rbRelease
        if ($plan.Action -eq 'Skip') {
            Set-OctopusVariable -name 'Reverted' -value 'False'
            Set-OctopusVariable -name 'Skipped' -value 'True'
            Write-Highlight "The deployment of $rbRelease to $rbEnvironment failed; nothing is reverted: $($plan.Reason)."
            exit 0
        }
        $previous = [string] $OctopusParameters["$rbPoint.Release"]
        $commit = [string] $OctopusParameters["$rbPoint.Commit"]
        Set-OctopusVariable -name 'Reverted' -value 'False'
        Set-OctopusVariable -name 'Skipped' -value 'False'
        Set-OctopusVariable -name 'RevertedRelease' -value $previous
        Write-StepLine "The deployment of $rbRelease to $rbEnvironment failed: applying the restore point, release $previous (commit $commit), again."
        $repository = [string] $OctopusParameters['System.Repository']
        $work = Join-Path ([IO.Path]::GetTempPath()) "revert-$([Guid]::NewGuid().ToString('N'))"
        New-Item -ItemType Directory -Path $work | Out-Null
        $archive = Join-Path $work 'release.tar.gz'
        $headers = @{
            Authorization          = "Bearer $(Get-SystemGitHubToken -Permission @{ contents = 'read' })"
            Accept                 = 'application/vnd.github+json'
            'X-GitHub-Api-Version' = '2022-11-28'
        }
        try {
            Invoke-WebRequest -Uri "https://api.github.com/repos/$repository/tarball/$commit" -Headers $headers -OutFile $archive
        }
        catch {
            Exit-RollbackStep "The revert of $rbEnvironment to $previous failed: commit $commit of $repository could not be read ($($_.Exception.Message))."
        }
        $PSNativeCommandUseErrorActionPreference = $true
        tar -xzf $archive -C $work
        $root = @(Get-ChildItem -LiteralPath $work -Directory)[0].FullName
        $apply = Join-Path $root 'scripts' 'apply-environment.ps1'
        if (-not (Test-Path -LiteralPath $apply)) { Exit-RollbackStep "The revert of $rbEnvironment to $previous failed: commit $commit has no scripts/apply-environment.ps1." }
        # The previous release's own script and templates, as its "Apply environment" ran them; it reads the package
        # from this variable.
        $OctopusParameters['Octopus.Action.Package[system].ExtractedPath'] = $root
        $PSNativeCommandUseErrorActionPreference = $false
        & $apply
        $code = $LASTEXITCODE
        if ($code -ne 0) { Exit-RollbackStep "The revert of $rbEnvironment to $previous failed: its Apply environment ended with exit code $code (above)." }
        Set-OctopusVariable -name 'Reverted' -value 'True'
        Write-Highlight "$rbEnvironment runs release $previous (commit $commit) again: the failed deployment of $rbRelease is reverted. Verify environment revert checks it."
        exit 0
    }
    'Verify environment revert' {
        $verdict = Resolve-RevertVerify -Reverted ([string] $OctopusParameters['Octopus.Action[Revert environment].Output.Reverted']) -Skipped ([string] $OctopusParameters['Octopus.Action[Revert environment].Output.Skipped'])
        if ($verdict -eq 'Skip') {
            Write-Highlight "Nothing was reverted in $rbEnvironment (Revert environment says why), so there is no revert to verify."
            exit 0
        }
        if ($verdict -eq 'Fail') {
            Exit-RollbackStep "The revert is not verified: Revert environment did not put the previous release back in $rbEnvironment (its step is above)."
        }
        Write-StepLine "Verifying $rbEnvironment after the revert to $([string] $OctopusParameters['Octopus.Action[Revert environment].Output.RevertedRelease'])."
        # Falls through to scripts/verify-environment.ps1, joined after this file.
    }
    default { Exit-RollbackStep "scripts/environment-rollback.ps1 does not know step '$rbStep'." }
}
