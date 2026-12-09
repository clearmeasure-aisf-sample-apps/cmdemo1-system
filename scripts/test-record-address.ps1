#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Proves scripts/record-address.ps1 commits a static site's address to environments/<env>/addresses.json.

.DESCRIPTION
    Runs the step's script with the contents API faked. It proves that the record:
      - is created when the environment has none, with the address only, and keeps the other entries and the key order;
      - is not committed again when it already says the same (a redeployment);
      - is read again after a 409 without a warning, and ends in ONE warning, not a failed deployment, when four
        attempts conflict, when GitHub keeps failing (5xx) or refuses the request, or when addresses.json on main is
        not a JSON object;
      - refuses an address that is not an https address with a public host name (user information, a port, a path, a
        query, an IP address, too long, empty) before any call to GitHub, with ONE warning;
      - fails the step when GitHub refuses the App a token for a reason that does not pass by itself.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-record-address.ps1
#>
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification = 'Test report on the console')]
param()
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    $actualJson = ConvertTo-Json -InputObject @($Actual) -Compress -Depth 8
    $expectedJson = ConvertTo-Json -InputObject @($Expected) -Compress -Depth 8
    if ($actualJson -ceq $expectedJson) { Write-Host "PASS $Name" }
    else { Write-Host "FAIL ${Name}: expected $expectedJson, got $actualJson"; $script:failures++ }
}

function New-HttpStatusException {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '', Justification = 'Builds an object, changes nothing')]
    param([int] $StatusCode)
    $exception = [System.Exception]::new("HTTP $StatusCode")
    Add-Member -InputObject $exception -NotePropertyName Response -NotePropertyValue ([pscustomobject]@{ StatusCode = $StatusCode })
    return $exception
}

$tdd = 'https://jolly-island-04887c610.5.azurestaticapps.net'

function Invoke-RecordAddress {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidOverwritingBuiltInCmdlets', '', Justification = 'The faked GitHub, sleep, log and warning streams of the script under test')]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '', Justification = 'Fail-Step is the name Octopus gives the step function')]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSReviewUnusedParameter', '', Justification = 'Parameters are read by the faked functions below')]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseShouldProcessForStateChangingFunctions', '', Justification = 'Fakes, change nothing')]
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseDeclaredVarsMoreThanAssignments', '', Justification = 'Read by the script under test')]
    # Runs record-address.ps1 with the GitHub calls faked. File: the text of addresses.json on main ($null: no file,
    # the read answers 404). ReadStatus: the status the read fails with instead (0: no failure). PutStatuses: the
    # status of each write in turn (200: the commit succeeds). TokenStatus: the status GitHub gives the App's token
    # request (0: a token is made).
    param(
        [string] $Address = $tdd,
        [AllowNull()] [object] $File = $null,
        [int] $ReadStatus = 0,
        [int[]] $PutStatuses = @(200),
        [int] $TokenStatus = 0
    )

    $script = Join-Path $PSScriptRoot 'record-address.ps1'
    $state = @{
        Reads    = 0
        Puts     = [System.Collections.Generic.List[object]]::new()
        Warnings = [System.Collections.Generic.List[string]]::new()
        Host     = [System.Collections.Generic.List[string]]::new()
        Highlight = [System.Collections.Generic.List[string]]::new()
        Tokens   = 0
        Threw    = $false
        Message  = ''
    }

    $OctopusParameters = @{
        'Octopus.Environment.Name'                         = 'tdd'
        'System.Repository'                                = 'clearmeasure-aisf-sample-apps/cmdemo1-system'
        'Deployable.Name'                                  = 'dashboard'
        'Octopus.Release.Number'                           = '1.0.1500'
        'Octopus.Deployment.Id'                            = 'Deployments-test'
        'Octopus.Action[Update deployable].Output.Url'     = $Address
    }

    function Get-SystemGitHubToken {
        param($Permission)
        $state.Tokens++
        if ($TokenStatus -ne 0) {
            $exception = [System.Exception]::new("GitHub gave no token (HTTP $TokenStatus)")
            $exception.Data['GitHubStatus'] = $TokenStatus
            throw $exception
        }
        return 'test-token'
    }
    function Fail-Step { param([string] $Message) throw "FAILSTEP: $Message" }
    function Write-Highlight { param([Parameter(Position = 0)] [object] $Object) $state.Highlight.Add([string] $Object) }
    function Start-Sleep { param([int] $Seconds) }
    function Write-Warning { param([Parameter(Position = 0)] [object] $Object) $state.Warnings.Add([string] $Object) }
    function Write-Host { param([Parameter(Position = 0)] [object] $Object) $state.Host.Add([string] $Object) }
    function Invoke-RestMethod {
        param($Uri, $Method = 'Get', $Headers, $Body, $ContentType)
        $verb = if ($null -eq $Method -or [string] $Method -eq '') { 'Get' } else { [string] $Method }
        if ($verb -ceq 'Put') {
            $index = $state.Puts.Count
            $status = if ($index -lt $PutStatuses.Count) { $PutStatuses[$index] } else { throw "Unexpected write number $($index + 1)" }
            $state.Puts.Add([pscustomobject]@{ Uri = [string] $Uri; Body = ($Body | ConvertFrom-Json -AsHashtable) })
            if ($status -eq 200) { return [pscustomobject]@{ commit = [pscustomobject]@{ html_url = 'https://example.test/commit/1' } } }
            throw (New-HttpStatusException -StatusCode $status)
        }
        $state.Reads++
        if ($ReadStatus -ne 0) { throw (New-HttpStatusException -StatusCode $ReadStatus) }
        if ($null -eq $File) { throw (New-HttpStatusException -StatusCode 404) }
        return [pscustomobject]@{ sha = 'sha-1'; content = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($File)) }
    }

    try { & $script }
    catch { $state.Threw = $true; $state.Message = [string] $_.Exception.Message }

    $written = if ($state.Puts.Count -gt 0) { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([string] $state.Puts[$state.Puts.Count - 1].Body.content)) } else { $null }
    return [pscustomobject]@{
        Threw     = $state.Threw
        Message   = $state.Message
        Warnings  = @($state.Warnings)
        Host      = @($state.Host)
        Highlight = @($state.Highlight)
        Reads     = $state.Reads
        Puts      = $state.Puts.Count
        PutBody   = if ($state.Puts.Count -gt 0) { $state.Puts[$state.Puts.Count - 1].Body } else { $null }
        PutUri    = if ($state.Puts.Count -gt 0) { $state.Puts[$state.Puts.Count - 1].Uri } else { $null }
        Written   = $written
        Tokens    = $state.Tokens
    }
}

# --- No record yet: the file is created, the address only.
$first = Invoke-RecordAddress
Test-Case 'no file: does not throw' $first.Threw $false
Test-Case 'no file: no warning' @($first.Warnings) @()
Test-Case 'no file: one write to the file of the environment on main' @($first.Puts, $first.PutUri, $first.PutBody.branch) @(1, 'https://api.github.com/repos/clearmeasure-aisf-sample-apps/cmdemo1-system/contents/environments/tdd/addresses.json', 'main')
Test-Case 'no file: the write names no sha (it creates the file)' $first.PutBody.ContainsKey('sha') $false
Test-Case 'no file: the content is the address and nothing else, one object per deployable' ($first.Written | ConvertFrom-Json -AsHashtable | ConvertTo-Json -Compress -Depth 5) '{"dashboard":{"url":"https://jolly-island-04887c610.5.azurestaticapps.net"}}'
Test-Case 'no file: the text ends in a new line' $first.Written.EndsWith("`n") $true
Test-Case 'no file: the commit message names the deployable, version and environment' ([string] $first.PutBody.message) 'Record the address of dashboard 1.0.1500 in tdd (Deployments-test)'

# --- A final slash is not part of the record.
$slash = Invoke-RecordAddress -Address "$tdd/"
Test-Case 'a final slash is dropped' (($slash.Written | ConvertFrom-Json -AsHashtable).dashboard.url) $tdd

# --- Same record: nothing to commit.
$same = Invoke-RecordAddress -File "{`n  `"dashboard`": {`n    `"url`": `"$tdd`"`n  }`n}`n"
Test-Case 'same address: no write' $same.Puts 0
Test-Case 'same address: no warning, no throw' @($same.Warnings, $same.Threw) @(@(), $false)
Test-Case 'same address: the log says there is nothing to commit' (@($same.Highlight | Where-Object { $_ -like '*already records*nothing to commit*' }).Count) 1

# --- Another address of the same deployable, and another deployable's entry: replaced / kept, keys in order.
$other = '{"zeta":{"url":"https://zeta.example.test"},"dashboard":{"url":"https://old-name-000000000.1.azurestaticapps.net"}}'
$changed = Invoke-RecordAddress -File $other
Test-Case 'changed address: one write naming the sha of the file it replaces' @($changed.Puts, $changed.PutBody.sha) @(1, 'sha-1')
Test-Case 'changed address: the new address replaces the old one and the other entry stays, keys in order' ($changed.Written | ConvertFrom-Json -AsHashtable | ConvertTo-Json -Compress -Depth 5) "{`"dashboard`":{`"url`":`"$tdd`"},`"zeta`":{`"url`":`"https://zeta.example.test`"}}"
Test-Case 'changed address: the written keys are in order (dashboard before zeta)' ($changed.Written.IndexOf('"dashboard"') -lt $changed.Written.IndexOf('"zeta"')) $true

# --- 409: read again, no warning.
$conflict = Invoke-RecordAddress -PutStatuses @(409, 200)
Test-Case '409 then success: no warning and no throw' @($conflict.Warnings, $conflict.Threw) @(@(), $false)
Test-Case '409 then success: two writes, two reads' @($conflict.Puts, $conflict.Reads) @(2, 2)
Test-Case '409 then success: the conflict is information' (@($conflict.Host | Where-Object { $_ -eq 'addresses.json changed while recording (attempt 1 of 4); reading it again.' }).Count) 1

$exhausted = Invoke-RecordAddress -PutStatuses @(409, 409, 409, 409)
Test-Case '409 four times: the deployment does not fail' $exhausted.Threw $false
Test-Case '409 four times: ONE warning that names the file and HTTP 409' @($exhausted.Warnings.Count, [bool] ($exhausted.Warnings[0] -match 'environments/tdd/addresses.json.*four attempts.*409')) @(1, $true)
Test-Case '409 four times: four writes' $exhausted.Puts 4

# --- GitHub fails: one warning.
$down = Invoke-RecordAddress -PutStatuses @(503, 503, 503, 503)
Test-Case '503 on every write: one warning, no throw, four tries' @($down.Warnings.Count, $down.Threw, $down.Puts) @(1, $false, 4)
$slow = Invoke-RecordAddress -PutStatuses @(502, 200)
Test-Case '502 then success: recorded without a warning' @($slow.Warnings, $slow.Threw, $slow.Puts) @(@(), $false, 2)
$refused = Invoke-RecordAddress -PutStatuses @(403)
Test-Case '403 on the write: one warning, no retry' @($refused.Warnings.Count, $refused.Threw, $refused.Puts, [bool] ($refused.Warnings[0] -match 'could not be written.*HTTP 403')) @(1, $false, 1, $true)
$unreadable = Invoke-RecordAddress -ReadStatus 500
Test-Case 'read keeps failing (500): one warning, nothing written' @($unreadable.Warnings.Count, $unreadable.Threw, $unreadable.Puts) @(1, $false, 0)
$notObject = Invoke-RecordAddress -File '["dashboard"]'
Test-Case 'addresses.json on main is not an object: one warning, nothing written' @($notObject.Warnings.Count, $notObject.Threw, $notObject.Puts) @(1, $false, 0)
Test-Case 'addresses.json on main is not an object: the warning says how to correct it' ([bool] ($notObject.Warnings[0] -match 'not a JSON object.*Correct the file by pull request')) $true

# --- An address that breaks a rule is not written, and GitHub is not asked.
$tooLong = "https://$('a' * 190).example.test"
foreach ($case in @(
        @('http, not https', 'http://jolly-island-04887c610.5.azurestaticapps.net'),
        @('user information', 'https://user:secret@jolly-island-04887c610.5.azurestaticapps.net'),
        @('a port', 'https://jolly-island-04887c610.5.azurestaticapps.net:8443'),
        @('a path', 'https://jolly-island-04887c610.5.azurestaticapps.net/index.html'),
        @('a query', 'https://jolly-island-04887c610.5.azurestaticapps.net/?a=1'),
        @('a fragment', 'https://jolly-island-04887c610.5.azurestaticapps.net/#x'),
        @('an IP address', 'https://10.0.0.4'),
        @('a name with no dot', 'https://localhost'),
        @('a name with an underscore', 'https://jolly_island.azurestaticapps.net'),
        @('not an address', 'jolly-island-04887c610'),
        @('more than 200 characters', $tooLong),
        @('nothing', ''))) {
    $bad = Invoke-RecordAddress -Address $case[1]
    Test-Case "refused ($($case[0])): ONE warning, no throw, no read, no write, no token" @($bad.Warnings.Count, $bad.Threw, $bad.Reads, $bad.Puts, $bad.Tokens) @(1, $false, 0, 0, 0)
}
$leak = Invoke-RecordAddress -Address 'https://user:secret@jolly-island-04887c610.5.azurestaticapps.net'
Test-Case 'a refused address is named by its fault, and its text (user information may be a secret) is not in the warning' @([bool] ($leak.Warnings[0] -match 'user information'), [bool] ($leak.Warnings[0] -match 'secret')) @($true, $false)

# --- The credential.
$noToken = Invoke-RecordAddress -TokenStatus 401
Test-Case 'GitHub refuses the App a token (401): the step fails' @($noToken.Threw, [bool] ($noToken.Message -match '^FAILSTEP:')) @($true, $true)
$tokenDown = Invoke-RecordAddress -TokenStatus 503
Test-Case 'GitHub gives no token after its retries (503): one warning, the deployment does not fail' @($tokenDown.Threw, $tokenDown.Warnings.Count, $tokenDown.Puts) @($false, 1, 0)

if ($failures -gt 0) { Write-Host "$failures check(s) failed."; exit 1 }
Write-Host 'OK'
