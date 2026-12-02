<#
.SYNOPSIS
    Optionally registers a Windows Scheduled Task to start Antigravity Companion at interactive user logon.

.DESCRIPTION
    Registers a per-user interactive-logon Scheduled Task (LogonType Interactive in WinSta0\Default,
    never Session 0) so the monitoring service has access to %USERPROFILE% and optional tray/toast UI.
    Requires explicit -Apply or interactive -Confirm. Never modifies Windows power settings.

.EXAMPLE
    .\scripts\install_startup.ps1 -WhatIf
    .\scripts\install_startup.ps1 -Apply -Port 8765 -Tray
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [switch]$Apply,
    [int]$Port = 8765,
    [string]$HostAddress = "",
    [switch]$Tray,
    [string]$TaskName = "AntigravityCompanion",
    [string]$PythonExe = "",
    [string]$RepoRoot = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Apply) {
    $ConfirmPreference = 'None'
}

$resolvedRepo = if ($RepoRoot) {
    (Resolve-Path -LiteralPath $RepoRoot).Path
} else {
    Split-Path -Parent $PSScriptRoot
}

$resolvedPython = $PythonExe
if (-not $resolvedPython) {
    $venvPythonW = Join-Path $resolvedRepo ".venv\Scripts\pythonw.exe"
    $venvPython = Join-Path $resolvedRepo ".venv\Scripts\python.exe"
    if ($Tray -and (Test-Path -LiteralPath $venvPythonW)) {
        $resolvedPython = $venvPythonW
    } elseif (Test-Path -LiteralPath $venvPython) {
        $resolvedPython = $venvPython
    } else {
        $cmdName = if ($Tray) { "pythonw.exe" } else { "python.exe" }
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if (-not $cmd -and $Tray) {
            $cmd = Get-Command "python.exe" -ErrorAction SilentlyContinue
        }
        if (-not $cmd) {
            throw "Could not locate Python executable. Pass -PythonExe explicitly."
        }
        $resolvedPython = $cmd.Source
    }
}

$argParts = @("-m", "antigravity_companion", "run", "--port", $Port)
if ($HostAddress) {
    $argParts += @("--host", $HostAddress)
}
if ($Tray) {
    $argParts += "--tray"
}
$argString = $argParts -join " "

$currentUser = if ($env:USERDOMAIN) {
    "$env:USERDOMAIN\$env:USERNAME"
} else {
    $env:USERNAME
}

$action = New-ScheduledTaskAction -Execute $resolvedPython -Argument $argString -WorkingDirectory $resolvedRepo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$targetDesc = "Scheduled Task '$TaskName' for '$currentUser' (LogonType Interactive): `"$resolvedPython`" $argString"

if ($PSCmdlet.ShouldProcess($targetDesc, "Register Windows Scheduled Task")) {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Principal $principal `
        -Settings $settings `
        -Description "Antigravity Companion interactive-logon background monitoring service" `
        -Force | Out-Null

    Write-Host "Registered Scheduled Task '$TaskName' for interactive logon ($currentUser)."
    Write-Host "Command: `"$resolvedPython`" $argString"
    Write-Host "Note: Windows power settings were NOT modified. See README.md for display-off-without-sleep guidance."
}
