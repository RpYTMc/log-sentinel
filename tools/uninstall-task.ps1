# Stops Log Sentinel and removes its scheduled task. Settings and history stay in %USERPROFILE%\.log-sentinel.
$taskName = 'Log Sentinel'
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if (-not $task) { Write-Host "There is no task '$taskName'."; exit 0 }
Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
Write-Host "Task '$taskName' is stopped and removed."
