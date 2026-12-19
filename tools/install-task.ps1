# Starts Log Sentinel at every logon, hidden, as a scheduled task of the current user.
# Run it from a normal PowerShell window:   .\tools\install-task.ps1
# Remove it again with:                     .\tools\uninstall-task.ps1
$ErrorActionPreference = 'Stop'
$taskName = 'Log Sentinel'
$repo = Split-Path -Parent $PSScriptRoot

$python = (& python -c "import sys; print(sys.executable)").Trim()
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe was not found next to $python" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument '-m logsentinel watch' -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger.Delay = 'PT1M'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

try {
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Force `
        -Description 'Watches the Minecraft servers on the laptop for crashes and sends a Discord message. Read-only.' | Out-Null
} catch {
    Write-Host "Could not create the task: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host 'If this says "Access is denied", open PowerShell with "Run as administrator" and run this script again.'
    exit 1
}

Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 5
& python -m logsentinel status --quick
Write-Host ''
Write-Host "Task '$taskName' is installed and started. It starts by itself one minute after each logon."
