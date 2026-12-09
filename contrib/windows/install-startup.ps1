# Register MeetNote daemon (and optional global hotkey listener) to start silently at Windows login
param(
    [switch]$WithHotkey
)

$MeetNoteCmd = (Get-Command meetnote -ErrorAction Stop).Source
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)

$DaemonAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$MeetNoteCmd' daemon`""
Register-ScheduledTask -TaskName "MeetNoteDaemon" -Action $DaemonAction -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Registered scheduled task: MeetNoteDaemon"

if ($WithHotkey) {
    $HotkeyAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$MeetNoteCmd' hotkey`""
    Register-ScheduledTask -TaskName "MeetNoteHotkey" -Action $HotkeyAction -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Write-Host "Registered scheduled task: MeetNoteHotkey"
}
