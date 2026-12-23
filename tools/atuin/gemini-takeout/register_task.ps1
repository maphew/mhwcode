<#
.SYNOPSIS
    Register or remove the AtuinGeminiIngest Windows Scheduled Task.

.DESCRIPTION
    Schedules import_gemini_threads.py via uv and run_hidden.vbs so recurring
    runs stay hidden (no console flash) under the current user account without
    requiring elevation.

.EXAMPLE
    pwsh -File register_task.ps1 -WhatIf
.EXAMPLE
    pwsh -File register_task.ps1 -WatchDir "C:\Users\you\Takeout"
.EXAMPLE
    pwsh -File register_task.ps1 -Unregister
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = 'AtuinGeminiIngest',
    [string]$WatchDir = (Join-Path $env:USERPROFILE 'Takeout'),
    [ValidateSet('Weekly', 'Daily')]
    [string]$Schedule = 'Weekly',
    [ValidateSet('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')]
    [string]$DayOfWeek = 'Sunday',
    [string]$At = '09:00',
    [switch]$NoLogonTrigger,
    [string]$Harness = 'antigravity',
    [ValidateSet('auto', 'day', 'turn')]
    [string]$Grouping = 'auto',
    [switch]$Unregister
)

$ErrorActionPreference = 'Stop'

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "Scheduled task '$TaskName' is not registered."
        return
    }
    if ($PSCmdlet.ShouldProcess($TaskName, 'Unregister-ScheduledTask')) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    }
    return
}

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    throw "Could not find 'uv' on PATH. Install uv or add it to PATH before registering."
}
$uvPath = $uvCmd.Source

$scriptDir = $PSScriptRoot
$vbsPath = Join-Path $scriptDir 'run_hidden.vbs'
$pyPath = Join-Path $scriptDir 'import_gemini_threads.py'

if (-not (Test-Path -LiteralPath $vbsPath)) {
    throw "Missing launcher script: $vbsPath"
}
if (-not (Test-Path -LiteralPath $pyPath)) {
    throw "Missing ingestor script: $pyPath"
}

$wscriptPath = Join-Path $env:SystemRoot 'System32\wscript.exe'
$vbsArgs = @(
    '//B'
    '//Nologo'
    ('"{0}"' -f $vbsPath)
    ('"{0}"' -f $uvPath)
    'run'
    '--script'
    ('"{0}"' -f $pyPath)
    '--watch-dir'
    ('"{0}"' -f $WatchDir)
    '--harness'
    ('"{0}"' -f $Harness)
    '--grouping'
    ('"{0}"' -f $Grouping)
) -join ' '

$userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
$atTime = [DateTime]::ParseExact($At, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
$triggers = @()
if ($Schedule -eq 'Weekly') {
    $triggers += New-ScheduledTaskTrigger -Weekly -DaysOfWeek $DayOfWeek -At $atTime
}
else {
    $triggers += New-ScheduledTaskTrigger -Daily -At $atTime
}
if (-not $NoLogonTrigger) {
    $logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $logonTrigger.Delay = 'PT2M'
    $triggers += $logonTrigger
}

$action = New-ScheduledTaskAction -Execute $wscriptPath -Argument $vbsArgs -WorkingDirectory $scriptDir
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -MultipleInstances IgnoreNew

$targetDesc = "Task '$TaskName' ($Schedule at $At, WatchDir='$WatchDir', Harness='$Harness', Grouping='$Grouping')"
if ($PSCmdlet.ShouldProcess($targetDesc, 'Register-ScheduledTask')) {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $triggers `
        -Principal $principal `
        -Settings $settings `
        -Description 'Ingest Google Takeout Gemini Apps & AI Mode MyActivity.json archives into Atuin threads.' `
        -Force | Out-Null
    Write-Host "Registered scheduled task '$TaskName'."
    Write-Host "  WatchDir: $WatchDir"
    Write-Host "  Schedule: $Schedule at $At"
    Write-Host "  Action:   $wscriptPath $vbsArgs"
}
