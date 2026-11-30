# Fixture script for std-selftest (the powershell profile of the pipeline standard). Never deployed.
param([string]$Name = 'world')

function Get-Greeting {
    param([Parameter(Mandatory = $true)][string]$Name)
    return "Hello, $Name"
}

Write-Host (Get-Greeting -Name $Name)
