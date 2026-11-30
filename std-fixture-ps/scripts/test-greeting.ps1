# Test of the fixture script (std-ci G3+G4 for the powershell profile).
$ErrorActionPreference = 'Stop'
$out = & pwsh -NoProfile -File (Join-Path $PSScriptRoot 'Get-Greeting.ps1') -Name 'fixture' 6>&1 | Out-String
if ($out.Trim() -ne 'Hello, fixture') { throw "unexpected greeting: $out" }
'greeting test passed'
