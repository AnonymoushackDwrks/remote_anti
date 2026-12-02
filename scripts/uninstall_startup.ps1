<#
.SYNOPSIS
    Removes the optional Antigravity Companion Windows Scheduled Task.

.EXAMPLE
    .\scripts\uninstall_startup.ps1 -WhatIf
    .\scripts\uninstall_startup.ps1 -Apply
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [switch]$Apply,
    [string]$TaskName = "AntigravityCompanion"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Apply) {
    $ConfirmPreference = 'None'
}

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $existing) {
    Write-Host "Scheduled Task '$TaskName' is not registered; nothing to remove."
    return
}

if ($PSCmdlet.ShouldProcess("Scheduled Task '$TaskName'", "Unregister Windows Scheduled Task")) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed Scheduled Task '$TaskName'."
}
