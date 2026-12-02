<#
Installa il server sul PC corrente. Da lanciare nella cartella del progetto:

    powershell -ExecutionPolicy Bypass -File .\install.ps1
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Autostart
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -RemoveAutostart

-Autostart avvia server e icona a ogni accesso e li riavvia se si fermano.
Richiede Python 3.12 o successivo. L'accesso a Roborock si fa a parte:
    .\.venv\Scripts\python.exe -m server.login
#>
param(
    [switch]$Autostart,
    [switch]$RemoveAutostart
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$serverTask = 'Roborock Server'
$trayTask = 'Roborock Tray'

if ($RemoveAutostart) {
    foreach ($name in $serverTask, $trayTask) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    }
    Write-Host 'Avvio automatico rimosso.'
    exit 0
}

$venv = Join-Path $root '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Host 'Creo l''ambiente Python...'
    & python -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Creazione dell''ambiente Python non riuscita' }
}
& $python -m pip install --quiet -r (Join-Path $root 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Installazione delle dipendenze non riuscita' }

$bridge = (Join-Path $root 'server\mcp_bridge.py') -replace '\\', '/'
$config = @{ mcpServers = @{ roborock = @{ command = ($python -replace '\\', '/'); args = @($bridge) } } }
[IO.File]::WriteAllText((Join-Path $root '.mcp.json'), ($config | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
Write-Host 'Dipendenze e configurazione MCP pronte.'

if ($Autostart) {
    $pythonw = Join-Path $venv 'Scripts\pythonw.exe'
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    foreach ($item in @(@($serverTask, 'server'), @($trayTask, 'server.tray'))) {
        $action = New-ScheduledTaskAction -Execute $pythonw -Argument "-m $($item[1])" -WorkingDirectory $root
        Register-ScheduledTask -TaskName $item[0] -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    }
    Start-ScheduledTask -TaskName $serverTask
    Start-ScheduledTask -TaskName $trayTask
    Write-Host 'Avvio automatico attivo.'
}

if (-not (Test-Path (Join-Path $root 'data\session.json'))) {
    Write-Host 'Ora esegui l''accesso:  .\.venv\Scripts\python.exe -m server.login'
}
