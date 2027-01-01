# Install or remove the Windows scheduled task for when_ready.py for the current user.
param(
    [string]$TaskName = "when-ready",
    [switch]$Highest,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

if ($Remove) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Removed scheduled task '$TaskName'."
    } else {
        Write-Output "Scheduled task '$TaskName' was not present."
    }
    exit 0
}

$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$whenReadyScript = Join-Path $scriptDirectory "when_ready.py"
$pythonWindowless = (Get-Command pythonw.exe -ErrorAction Stop).Source

$action = New-ScheduledTaskAction `
    -Execute $pythonWindowless `
    -Argument "`"$whenReadyScript`" tick" `
    -WorkingDirectory $scriptDirectory

$trigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$runLevel = if ($Highest) { "Highest" } else { "Limited" }
$principal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel $runLevel

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Force | Out-Null

Write-Output "Installed scheduled task '$TaskName' using $pythonWindowless."
