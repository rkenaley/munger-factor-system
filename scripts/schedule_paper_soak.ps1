<#
.SYNOPSIS
    Schedules a daily weekday Windows Task Scheduler job to accumulate the required
    90-day paper-trading soak ledger for either `alpaca-bot` or `ibkr-bot`.

.EXAMPLE
    .\scripts\schedule_paper_soak.ps1 -Broker alpaca -DryRun
    .\scripts\schedule_paper_soak.ps1 -Broker alpaca -Time "10:00"
    .\scripts\schedule_paper_soak.ps1 -Broker alpaca -DisableXspOverlay
    .\scripts\schedule_paper_soak.ps1 -Broker ibkr -TaxableAccount DU123456 -RothAccount DU654321
    .\scripts\schedule_paper_soak.ps1 -Broker alpaca -Uninstall
#>

[CmdletBinding()]
param(
    [ValidateSet("alpaca", "ibkr")]
    [string]$Broker = "alpaca",

    [string]$Time = "10:00",

    [string]$TaxableAccount = "",

    [string]$RothAccount = "",

    [switch]$DisableXspOverlay,

    [switch]$DryRun,

    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$TaskName = "MungerFactor-$($Broker.ToUpper())-PaperSoak"
$ExeName = if ($Broker -eq "alpaca") { "alpaca-bot.exe" } else { "ibkr-bot.exe" }
$BotExe = Join-Path $RepoRoot ".venv\Scripts\$ExeName"
$LogFile = Join-Path $RepoRoot "output\paper_soak_$Broker.log"

if ($Uninstall) {
    if ($DryRun) {
        Write-Host "[DRY-RUN] Would unregister scheduled task '$TaskName'."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$TaskName' (if it existed)."
    exit 0
}

if (-not (Test-Path $BotExe)) {
    throw "Bot executable not found at '$BotExe'. Run 'uv sync' first."
}

$BotArgs = @("--mode", "paper")
if ($Broker -eq "alpaca") {
    if ($TaxableAccount) { $BotArgs += @("--account", $TaxableAccount) }
    if ($DisableXspOverlay) { $BotArgs += "--disable-xsp-overlay" }
} else {
    if ($TaxableAccount) { $BotArgs += @("--taxable-account", $TaxableAccount) }
    if ($RothAccount) { $BotArgs += @("--roth-account", $RothAccount) }
    if ($DisableXspOverlay) { $BotArgs += "--disable-xsp-overlay" }
}

$ArgString = $BotArgs -join " "
$RunnerCmd = "Set-Location '$RepoRoot'; New-Item -ItemType Directory -Force -Path 'output' | Out-Null; & '$BotExe' $ArgString *>> '$LogFile'"
$PwshArgs = "-NoProfile -WindowStyle Hidden -Command `"$RunnerCmd`""

Write-Host "Task Name : $TaskName"
Write-Host "Schedule  : Monday-Friday at $Time (local time)"
Write-Host "Command   : $BotExe $ArgString"
Write-Host "Log File  : $LogFile"

if ($Broker -eq "alpaca") {
    Write-Host "Note      : Ensure APCA_API_KEY_ID and APCA_API_SECRET_KEY are set in your User environment variables."
} else {
    Write-Host "Note      : Ensure IB Gateway Paper (port 4002) is running before $Time."
}

if ($DryRun) {
    Write-Host "[DRY-RUN] Verified configuration. Re-run without -DryRun to register task."
    exit 0
}

$Action = New-ScheduledTaskAction -Execute "pwsh.exe" -Argument $PwshArgs -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $Time
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Registered Windows Scheduled Task '$TaskName' successfully."
