#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Commits the public address of a static site to environments/<env>/addresses.json on main.

.DESCRIPTION
    Step "Record address" of the Octopus project <slug>-<deployable> whose deployable is a static site (system.json
    hosting "staticwebapp": the health dashboard); octopus/projects.tf inlines this file. It stands right after
    "Smoke" and runs only when every step before it succeeded, so only the address of a site that was deployed and
    answered is recorded.

    Why. Azure assigns a Static Web App its address when the app is created (swa-<slug>-<env>-<deployable>), so no
    convention names it and no file of this repository held it. A person who wants an environment's dashboard had
    to ask Azure. The deployment knows it (the stack reported it to "Update deployable"), so it writes it down, the
    way "Record nodes" writes the nodes of an application with its own runtime: every environment, staging included,
    shows its dashboard in Git without anyone typing it.

    The file is environments/<env>/addresses.json, one JSON object keyed by deployable, only deployables with
    hosting "staticwebapp":
      { "dashboard": { "url": "https://<name>.<n>.azurestaticapps.net" } }
    The address only, no version and no time stamp: a redeployment writes the same text, and a record that is already
    the same is not committed again. A site that is created anew gets another address, and the next deployment
    records it.

    The address is text from "Update deployable", a step of the system's own (scripts/deploy-staticwebapp.ps1; it runs
    nothing of an application's), in its output variable Url. It is still checked before it is written: an https
    address with a public host name, no user information, no port, no path beyond "/", no query or fragment, at most
    200 characters. The entry is written as { "url": <the address without a final "/"> } and nothing else.

    It is committed through the contents API, as the system's own GitHub App or with the stored GitHub.Token of a
    system without one (scripts/github-token.ps1), the way "Record nodes" commits nodes.json (read, compare, write,
    again after a 409). The system workflow ignores a push that changes only this file.

    A record that cannot be written does not fail the deployment: the site is deployed, smoke-tested and answers,
    and taking it back because its address could not be written down would put a worse state in place of a better one.
    So the step ends successfully with ONE warning that says what was not recorded, why, and what follows (an
    address that breaks a rule, an addresses.json on main that is not a JSON object, GitHub not answering after four
    attempts of a known transient failure, a file that changed at each of four attempts to write it, a request
    GitHub refuses, an error of this script). What stays a failure is a system that does not work: the credential did
    not reach the step, the App is configured in part, or GitHub refuses the App a token for a reason that does not
    pass by itself. The next deployment would fail at "Pin version" for the same reason.
#>
# No param block: octopus/projects.tf joins scripts/github-token.ps1 and this file into one script, this one second.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$environmentName = [string] $OctopusParameters['Octopus.Environment.Name']
$deployable = [string] $OctopusParameters['Deployable.Name']
$version = [string] $OctopusParameters['Octopus.Release.Number']
$address = [string] $OctopusParameters['Octopus.Action[Update deployable].Output.Url']

function ConvertTo-AddressRecord {
    # One deployable's entry of addresses.json from an address, as text. Returns Record (the entry) and Problems
    # (what breaks a rule; empty when it holds). Nothing is stripped or repaired but one final "/".
    param([AllowNull()] [object] $Address)
    $problems = [Collections.Generic.List[string]]::new()
    $text = if ($Address -is [string]) { $Address.Trim() } else { '' }
    if ($text.Length -eq 0) { return @{ Record = $null; Problems = [string[]] @('there is no address') } }
    if ($text.Length -gt 200) { return @{ Record = $null; Problems = [string[]] @("the address is $($text.Length) characters, at most 200") } }
    $uri = $null
    if (-not [Uri]::TryCreate($text, [UriKind]::Absolute, [ref] $uri) -or $uri.Scheme -cne 'https') {
        $problems.Add('the address is not an absolute https address')
    }
    else {
        if ($uri.UserInfo) { $problems.Add('the address has user information') }
        if (-not $uri.IsDefaultPort) { $problems.Add('the address names a port') }
        if ($uri.Query -or $uri.Fragment) { $problems.Add('the address has a query or a fragment') }
        if ($uri.AbsolutePath -cne '/') { $problems.Add('the address has a path') }
        $hostName = $uri.DnsSafeHost
        $publicHost = $uri.HostNameType -eq [UriHostNameType]::Dns -and $hostName -cmatch '^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
        if (-not $publicHost) { $problems.Add('the address has no public host name (lower case letters, digits, hyphens and at least one dot)') }
    }
    if ($problems.Count -gt 0) { return @{ Record = $null; Problems = [string[]] $problems.ToArray() } }
    return @{ Record = [ordered] @{ url = $text.TrimEnd('/') }; Problems = [string[]] @() }
}

function Get-HttpStatus {
    # The status of a failed call, 0 when it had no answer (a name that does not resolve, a timeout, a lost connection).
    param([Parameter(Mandatory)] [Management.Automation.ErrorRecord] $ErrorRecord)
    $response = if ($ErrorRecord.Exception.PSObject.Properties['Response']) { $ErrorRecord.Exception.Response } else { $null }
    if ($response) { return [int] $response.StatusCode }
    return 0
}

function Invoke-GitHub {
    # One call of the contents API, sent again only for a failure that is known to pass (principle 004): no answer,
    # or 408, 429, 500, 502, 503 or 504. Four attempts, 5, 10 and 15 seconds apart; each retry is one line of
    # information. Any other failure, and the fourth of these, is thrown as it came. A write whose answer was lost
    # and that is sent a second time is refused (409: it names the version of the file it replaces), the file is read
    # again, and the record is found written.
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification = 'Octopus shows the host output of a step as its log')]
    param([Parameter(Mandatory)] [hashtable] $Call, [Parameter(Mandatory)] [string] $What)
    for ($attempt = 1; $true; $attempt++) {
        try { return Invoke-RestMethod @Call }
        catch {
            $status = Get-HttpStatus -ErrorRecord $_
            if ($attempt -ge 4 -or $status -notin 0, 408, 429, 500, 502, 503, 504) { throw }
            Write-Host "GitHub did not $What ($(if ($status) { "HTTP $status" } else { 'no answer' }), attempt $attempt of 4); asking again in $(5 * $attempt) seconds."
            Start-Sleep -Seconds (5 * $attempt)
        }
    }
}

function Save-AddressRecord {
    # Commits the record to environments/<env>/addresses.json on main: the loop of scripts/record-nodes.ps1 (read,
    # compare, write, again after a 409). A conflict the next attempt gets past is information, not a warning.
    # Returns nothing when the record is on main, and otherwise why it is not (Why, and Next: what a person does).
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification = 'Octopus shows the host output of a step as its log')]
    param([Parameter(Mandatory)] [Collections.IDictionary] $Record, [Parameter(Mandatory)] [string] $Token)
    $repository = [string] $OctopusParameters['System.Repository']
    $deployment = [string] $OctopusParameters['Octopus.Deployment.Id']
    $path = "environments/$environmentName/addresses.json"
    $uri = "https://api.github.com/repos/$repository/contents/$path"
    $headers = @{
        Authorization          = "Bearer $Token"
        Accept                 = 'application/vnd.github+json'
        'X-GitHub-Api-Version' = '2022-11-28'
    }
    $again = "Deploy $deployable $version to $environmentName again to record it."

    for ($attempt = 1; $attempt -le 4; $attempt++) {
        $sha = $null
        $text = '{}'
        try {
            $file = Invoke-GitHub -What "answer the read of $path" -Call @{ Uri = "${uri}?ref=main"; Headers = $headers }
            $sha = $file.sha
            $text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(($file.content -replace '\s', '')))
        }
        catch {
            # 404: the environment has no record yet.
            $status = Get-HttpStatus -ErrorRecord $_
            if ($status -ne 404) {
                return @{ Why = "$path could not be read from main of $repository ($(if ($status) { "HTTP $status" } else { "no answer: $($_.Exception.Message)" }))"; Next = $again }
            }
        }
        $recorded = try { $text | ConvertFrom-Json -AsHashtable -NoEnumerate } catch { $null }
        if ($recorded -isnot [Collections.IDictionary]) {
            return @{ Why = "$path on main of $repository is not a JSON object"; Next = "Correct the file by pull request, then deploy $deployable $version to $environmentName again." }
        }

        $before = if ($recorded.Contains($deployable)) { $recorded[$deployable] } else { $null }
        if ($before -is [Collections.IDictionary] -and ($before | ConvertTo-Json -Depth 3 -Compress) -ceq ($Record | ConvertTo-Json -Depth 3 -Compress)) {
            Write-Highlight "$path already records $($Record.url) for ${deployable}: nothing to commit."
            return
        }

        $recorded[$deployable] = $Record
        $ordered = [ordered] @{}
        foreach ($key in ($recorded.Keys | Sort-Object)) {
            $ordered[$key] = $recorded[$key]
        }
        $content = ($ordered | ConvertTo-Json -Depth 10) + "`n"
        $body = @{
            message = "Record the address of $deployable $version in $environmentName ($deployment)"
            content = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($content))
            branch  = 'main'
        }
        if ($sha) {
            $body.sha = $sha
        }

        try {
            $commit = Invoke-GitHub -What "answer the write of $path" -Call @{ Uri = $uri; Method = 'Put'; Headers = $headers; Body = ($body | ConvertTo-Json); ContentType = 'application/json' }
            Write-Highlight "Recorded the address of $deployable in ${environmentName}: $($Record.url) ($($commit.commit.html_url))"
            return
        }
        catch {
            # 409: another commit changed the file since it was read (or this write arrived and its answer was lost);
            # 422: the file was created since it was read as missing. Read it again.
            $status = Get-HttpStatus -ErrorRecord $_
            if ($status -in 409, 422 -and $attempt -lt 4) {
                Write-Host "addresses.json changed while recording (attempt $attempt of 4); reading it again."
                Start-Sleep -Seconds (5 * $attempt)
                continue
            }
            if ($status -in 409, 422) {
                return @{ Why = "$path on main of $repository changed at each of four attempts to write it (HTTP $status)"; Next = $again }
            }
            return @{ Why = "$path could not be written to main of $repository ($(if ($status) { "HTTP $status" } else { "no answer: $($_.Exception.Message)" }))"; Next = $again }
        }
    }
}

function Write-NotRecorded {
    # The one warning of a record that was not written. The step ends successfully after it: Octopus shows the
    # deployment as succeeded with warnings.
    param([Parameter(Mandatory)] [string] $Why, [Parameter(Mandatory)] [string] $Next)
    Write-Warning "The address of $deployable $version in $environmentName was not recorded: $Why. The deployment does not fail for it: the site was deployed and answered the smoke test. environments/$environmentName/addresses.json on main stays as it is. $Next"
}

$checked = ConvertTo-AddressRecord $address
if ($checked.Problems.Count -gt 0) {
    Write-NotRecorded -Why "the address breaks the rules of a record ($($checked.Problems -join '; '))" -Next "Correct what scripts/deploy-staticwebapp.ps1 sets as the output variable Url, then deploy a new release."
    return
}

# The credential, only now that there is a record to write: the system's own GitHub App, with a token made here for
# this repository and its contents, or the stored token of a system without an App (Get-SystemGitHubToken of
# scripts/github-token.ps1, which stands before this script in the step's script body). The credential is scoped to the
# steps that ask for it (octopus/variables.tf, token_steps): a step it did not reach, and an App configured in part,
# is a system that does not work, not a record that could not be written, and the function fails the step there. So
# does a token that GitHub refuses the App for a reason that does not pass by itself. Only GitHub not answering after
# its four attempts is the one warning of a record that was not written.
$token = ''
$refused = $null
try { $token = Get-SystemGitHubToken -Permission @{ contents = 'write' } }
catch { $refused = $_ }
if ($refused) {
    $status = if ($refused.Exception.Data.Contains('GitHubStatus')) { [int] $refused.Exception.Data['GitHubStatus'] } else { -1 }
    if ($status -notin 0, 408, 429, 500, 502, 503, 504) { Fail-Step $refused.Exception.Message }
    Write-NotRecorded -Why "GitHub gave the system's App no token ($(if ($status) { "HTTP $status" } else { 'no answer' }), four attempts)" -Next "Deploy $deployable $version to $environmentName again to record it."
    return
}

# Whatever else keeps the record from main, an error of this script too, is one warning: a deployment that was just
# verified is not taken back because its address could not be written down.
$failed = $null
try { $failed = Save-AddressRecord -Record $checked.Record -Token $token }
catch { $failed = @{ Why = "the step could not finish ($($_.Exception.Message))"; Next = "Deploy $deployable $version to $environmentName again to record it." } }
if ($failed) { Write-NotRecorded -Why $failed.Why -Next $failed.Next }

# Said as an exit code: Octopus ends a step with the exit code of the last program its script ran, which may be one
# whose refusal was expected and handled (a dormant system's resources that are gone: cmdemo2, 2026-10-15).
exit 0
