#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests the Octopus reads of the status workflows without Octopus: a timeout on every request, bounded retries.

.DESCRIPTION
    Issue #1282: Invoke-Octopus in write-delivery.ps1, write-deployments.ps1 and test-capabilities.ps1 called
    Invoke-RestMethod without -TimeoutSec, so a read that stopped answering held the run (and its concurrency group)
    until the job timed out. For each of the three scripts this loads only Invoke-Octopus and Test-OctopusTransient,
    with Invoke-RestMethod and Start-Sleep replaced, and proves: every request passes -TimeoutSec 30; a timeout, a
    dropped connection, 429 or 5xx is tried at most three times in all and then thrown; 404 (and any other 4xx) is
    thrown at once, unchanged, so Test-NotFound still sees it; a success after a retry returns the answer.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-octopus-reads.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$script:failures = 0
function Test-Case([string] $Name, [bool] $Condition, [string] $Detail = '') {
    if ($Condition) { Write-Host "PASS $Name" } else { Write-Host "FAIL $Name $Detail"; $script:failures++ }
}

# What the replaced Invoke-RestMethod does on each call, in order: 'ok', 'timeout', 'refused', or an HTTP status.
$script:plan = @()
$script:calls = [Collections.Generic.List[hashtable]]::new()
$script:slept = [Collections.Generic.List[int]]::new()
function Invoke-RestMethod {
    param([string] $Uri, $Headers, [int] $TimeoutSec)
    $script:calls.Add(@{ Uri = $Uri; TimeoutSec = $TimeoutSec })
    $step = if ($script:calls.Count -le $script:plan.Count) { $script:plan[$script:calls.Count - 1] } else { 'ok' }
    switch ($step) {
        'ok' { return [pscustomobject] @{ Items = @([pscustomobject] @{ Id = 'Tasks-1' }) } }
        'timeout' { throw [System.Threading.Tasks.TaskCanceledException]::new('timed out', [System.TimeoutException]::new()) }
        'refused' { throw [System.Net.Http.HttpRequestException]::new('Connection refused') }
        default { throw [Microsoft.PowerShell.Commands.HttpResponseException]::new("status $step", [System.Net.Http.HttpResponseMessage]::new([int] $step)) }
    }
}
function Start-Sleep { param([int] $Seconds) $script:slept.Add($Seconds) }
function Reset-Fake([string[]] $Plan) { $script:plan = $Plan; $script:calls.Clear(); $script:slept.Clear() }
function Invoke-Read {
    # The outcome of one Invoke-Octopus: the answer, or the error record it threw.
    try { @{ Answer = (Invoke-Octopus '/api/Spaces-1/tasks?take=10'); Error = $null } }
    catch { @{ Answer = $null; Error = $_ } }
}

# What each script reads its base address from (PowerShell variable names ignore case: one $octopusUrl serves two).
$octopusUrl = 'https://octopus.example'
$system = @{ octopus = @{ url = 'https://octopus.example' } }
$env:OCTOPUS_ACCESS_TOKEN = 'not-a-credential'

foreach ($name in 'write-delivery.ps1', 'write-deployments.ps1', 'test-capabilities.ps1') {
    $scriptPath = Join-Path $PSScriptRoot $name
    $parseTokens = $null
    $parseErrors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref] $parseTokens, [ref] $parseErrors)
    if ($parseErrors.Count -gt 0) { Test-Case "$name parses" $false "$($parseErrors[0])"; continue }
    $wanted = @($ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in 'Invoke-Octopus', 'Test-OctopusTransient' }, $true))
    Test-Case "$name defines Invoke-Octopus and Test-OctopusTransient" ($wanted.Count -eq 2) "found $($wanted.Count)"
    if ($wanted.Count -ne 2) { continue }
    foreach ($fn in $wanted) { . ([scriptblock]::Create($fn.Extent.Text)) }

    Reset-Fake @('ok')
    $result = Invoke-Read
    Test-Case "${name}: a read answers" ($null -eq $result.Error -and $script:calls.Count -eq 1 -and $script:calls[0].Uri -eq 'https://octopus.example/api/Spaces-1/tasks?take=10')
    Test-Case "${name}: every request has a 30 s timeout" (@($script:calls | Where-Object { $_.TimeoutSec -ne 30 }).Count -eq 0)

    Reset-Fake @('timeout', 'ok')
    $result = Invoke-Read
    Test-Case "${name}: a timeout is tried again and the answer returned" ($null -eq $result.Error -and $script:calls.Count -eq 2 -and @($result.Answer.Items).Count -eq 1)

    Reset-Fake @('timeout', 'timeout', 'timeout', 'ok')
    $result = Invoke-Read
    Test-Case "${name}: three timeouts in a row are thrown (bounded)" ($null -ne $result.Error -and $script:calls.Count -eq 3 -and ($script:slept -join ',') -eq '5,15') "calls $($script:calls.Count), slept $($script:slept -join ',')"

    Reset-Fake @('503', 'refused', 'ok')
    $result = Invoke-Read
    Test-Case "${name}: 503 and a refused connection are tried again" ($null -eq $result.Error -and $script:calls.Count -eq 3)

    Reset-Fake @('429', 'ok')
    $result = Invoke-Read
    Test-Case "${name}: 429 is tried again" ($null -eq $result.Error -and $script:calls.Count -eq 2)

    Reset-Fake @('404')
    $result = Invoke-Read
    $is404 = $null -ne $result.Error -and $result.Error.Exception -is [Microsoft.PowerShell.Commands.HttpResponseException] -and [int] $result.Error.Exception.Response.StatusCode -eq 404
    Test-Case "${name}: 404 is thrown at once, unchanged" ($is404 -and $script:calls.Count -eq 1 -and $script:slept.Count -eq 0)

    Reset-Fake @('401')
    $result = Invoke-Read
    Test-Case "${name}: 401 is thrown at once" ($null -ne $result.Error -and $script:calls.Count -eq 1)
}

if ($script:failures -gt 0) {
    Write-Host "$($script:failures) Octopus read check(s) failed."
    exit 1
}
Write-Host 'All Octopus read checks passed.'
