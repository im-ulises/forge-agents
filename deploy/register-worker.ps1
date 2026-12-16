param(
    [Parameter(Mandatory=$true)][string]$ConfigPath,
    [Parameter(Mandatory=$true)][string]$PythonPath
)
$ErrorActionPreference = "Stop"
$configFile = (Resolve-Path -LiteralPath $ConfigPath).Path
$pythonFile = (Resolve-Path -LiteralPath $PythonPath).Path
$appFile = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\forge_link.py")).Path
foreach ($path in @($configFile, $pythonFile, $appFile)) {
    if ($path.Contains('"')) { throw "La ruta no puede contener comillas." }
}
$taskName = "ForgeLink-Worker"
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Ya existe ForgeLink-Worker. Elimina o edita la tarea existente antes de crear otra."
}
$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '"{0}" worker --config "{1}"' -f $appFile, $configFile
$action = New-ScheduledTaskAction -Execute $pythonFile -Argument $arguments -WorkingDirectory (Split-Path $appFile)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description "Forge Link worker for the current user" | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Forge Link iniciara con tu sesion de Windows. Tarea: $taskName"
