#!/usr/bin/env pwsh
#Requires -Version 7.4

<#
.SYNOPSIS
    Tests scripts/deploy-storagewebsite.ps1 without Azure or Octopus: no az argument a shell would split or expand.

.DESCRIPTION
    az on the Octopus worker passes its arguments on unquoted, so the worker's shell splits a value at a space and
    expands *, ? and [...] (Deployments-61448: '--num-results *' became the file names of the step's folder). Loads the
    file's functions only, replaces az with a recorder, and proves: every az command of the storage-website path has
    shell-safe arguments, Invoke-StorageCommand refuses an unsafe one before az runs, the Content-Types carry no space,
    and the listing is read from JSON with its limit enforced.

.EXAMPLE
    pwsh -NoProfile -File scripts/test-deploy-storagewebsite.ps1
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $true
$ProgressPreference = 'SilentlyContinue'

$scriptPath = Join-Path $PSScriptRoot 'deploy-storagewebsite.ps1'
$parseTokens = $null
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref] $parseTokens, [ref] $parseErrors)
if ($parseErrors.Count -gt 0) {
    Write-Output "FAIL deploy-storagewebsite.ps1 does not parse: $($parseErrors[0])"
    exit 1
}
foreach ($fn in $ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([scriptblock]::Create($fn.Extent.Text))
}

$failures = 0
function Test-Case([string] $Name, $Actual, $Expected) {
    $actualJson = ConvertTo-Json -InputObject @($Actual) -Compress -Depth 8
    $expectedJson = ConvertTo-Json -InputObject @($Expected) -Compress -Depth 8
    if ($actualJson -ceq $expectedJson) { Write-Output "PASS $Name" }
    else { Write-Output "FAIL ${Name}: expected $expectedJson, got $actualJson"; $script:failures++ }
}

# A recorder in place of az: it keeps every argument list and answers a listing with JSON.
$script:azCalls = [Collections.Generic.List[object]]::new()
function az {
    $script:azCalls.Add([string[]] $args)
    Set-Variable -Name LASTEXITCODE -Value 0 -Scope Global
    if ($args -contains 'list') { '[', '  { "name": "index.html" },', '  { "name": "_framework/dotnet.wasm" }', ']' }
}

Test-Case -Name 'unsafe: star, space, question mark and brackets' -Actual @(Get-UnsafeStorageArgument -Arguments @('*', 'a b', 'x?', '[].name', '$web', 'text/html;charset=utf-8')) -Expected @('*', 'a b', 'x?', '[].name')
$refused = Invoke-StorageCommand -Arguments @('storage', 'blob', 'list', '--num-results', '*')
Test-Case -Name 'an unsafe argument is refused before az runs' -Actual @($refused.Code, $script:azCalls.Count, ($refused.Errors[0] -match 'split or expand')) -Expected @(2, 0, $true)

$types = @('.html', '.htm', '.css', '.js', '.mjs', '.json', '.map', '.wasm', '.txt', '.puml', '.svg', '.unknown') | ForEach-Object { Get-StorageContentType -Extension $_ }
Test-Case -Name 'no Content-Type has a space' -Actual @($types | Where-Object { $_ -match '\s' }) -Expected @()
Test-Case -Name 'html is text/html with its charset' -Actual (Get-StorageContentType -Extension '.html') -Expected 'text/html;charset=utf-8'

Test-Case -Name 'listing names from JSON' -Actual @(Get-StorageBlobName -Lines @('[', '{ "name": "a.js" },', '{ "name": "_framework/b.wasm" }', ']')) -Expected @('a.js', '_framework/b.wasm')
Test-Case -Name 'empty listing' -Actual @(Get-StorageBlobName -Lines @('[]')).Count -Expected 0
$limitHit = try { Get-StorageBlobName -Lines @('[{ "name": "a" }, { "name": "b" }]') -Limit 2; 'no throw' } catch { 'throws' }
Test-Case -Name 'a listing that reaches the limit fails' -Actual $limitHit -Expected 'throws'

# Every literal argument of every az command in the file (the arrays handed to Invoke-StorageCommand) is shell-safe.
$source = Get-Content -Raw -LiteralPath $scriptPath
$literals = @($ast.FindAll({ param($node) $node -is [Management.Automation.Language.ArrayLiteralAst] -and $node.Extent.Text -match "^'storage'" }, $true) |
        ForEach-Object { $_.Elements } | Where-Object { $_ -is [Management.Automation.Language.StringConstantExpressionAst] } | ForEach-Object { $_.Value })
Test-Case -Name 'the az commands have literal arguments' -Actual ($literals.Count -gt 20) -Expected $true
Test-Case -Name 'no literal az argument a shell would change' -Actual @(Get-UnsafeStorageArgument -Arguments $literals) -Expected @()
Test-Case -Name 'no --num-results *' -Actual ($source -match "'--num-results', '\*'") -Expected $false

# The listing as Publish-StorageWebsite runs it, through the recorder.
$script:azCalls.Clear()
$listed = Invoke-StorageCommand -Arguments @('storage', 'blob', 'list', '--container-name', '$web', '--num-results', '5000', '--output', 'json', '--account-name', 'stx', '--auth-mode', 'login', '--only-show-errors')
Test-Case -Name 'a safe listing runs az once' -Actual $script:azCalls.Count -Expected 1
Test-Case -Name 'a safe listing reads its names' -Actual @(Get-StorageBlobName -Lines $listed.Output) -Expected @('index.html', '_framework/dotnet.wasm')

if ($failures -gt 0) { Write-Output "$failures FAILED"; exit 1 }
Write-Output 'OK'
