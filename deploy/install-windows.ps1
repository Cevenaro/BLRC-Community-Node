# Runs blr-node at boot on Windows, by default as a dedicated low-privilege local account (not SYSTEM): the node
# talks to the network and starts a game process, so a bug there should not be a path to the whole machine.
# Uses NSSM (a real service with restarts) when nssm.exe is on PATH, otherwise a Scheduled Task that starts at boot.
#   powershell -ExecutionPolicy Bypass -File deploy\install-windows.ps1 [-Python C:\Python313\python.exe]
#       [-ServiceUser blr-node] [-RunAsSystem] [-Remove]
# The account is created if missing (random password, never shown or stored outside Windows' own credential store for
# the service/task) and gets only: modify on this folder, read on Python and on the client folder, modify on the
# client's FoxGame\Logs, \Config, \Cache (the game writes there). RunAsSystem keeps the old behaviour.
# Untested with a real game server under the low-privilege account: if a server fails to boot, check logs\node.log
# and the client folder's permissions first, and fall back to -RunAsSystem.
param(
    [string]$Python = (Get-Command python -ErrorAction SilentlyContinue).Source,
    [string]$Name = "blr-node",
    [string]$ServiceUser = "blr-node",
    [switch]$RunAsSystem,
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$nssm = Get-Command nssm -ErrorAction SilentlyContinue

if ($Remove) {
    if ($nssm) { & nssm stop $Name; & nssm remove $Name confirm } else { Unregister-ScheduledTask -TaskName $Name -Confirm:$false }
    return
}
if (-not $Python) { throw "python not found; pass -Python C:\path\to\python.exe (64-bit Python 3.11+)" }
if (-not (Test-Path "$root\config.toml")) { throw "create $root\config.toml from config.example.toml first" }
& $Python -m pip install -r "$root\requirements.txt"

$password = $null
if (-not $RunAsSystem) {
    $account = ".\$ServiceUser"
    if (-not (Get-LocalUser -Name $ServiceUser -ErrorAction SilentlyContinue)) {
        $bytes = New-Object byte[] 24
        [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $password = [Convert]::ToBase64String($bytes) + "aA1!"
        New-LocalUser -Name $ServiceUser -Password (ConvertTo-SecureString $password -AsPlainText -Force) `
            -PasswordNeverExpires -UserMayNotChangePassword -Description "blr-node service account" | Out-Null
        Write-Host "created local account $ServiceUser"
    } else {
        # An existing account: Windows needs its password to register the service/task.
        $secure = Read-Host "Password of the existing account $ServiceUser" -AsSecureString
        $password = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
    }
    function Grant($path, $rights) {
        if (Test-Path $path) { & icacls $path /grant "${ServiceUser}:(OI)(CI)$rights" /T /C | Out-Null }
    }
    Grant $root "M"
    Grant (Split-Path -Parent $Python) "RX"
    $exe = (Select-String "$root\config.toml" -Pattern "exe\s*=\s*['""](.+?)['""]").Matches
    if ($exe) {
        $client = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $exe[0].Groups[1].Value))   # ...\Live
        Grant $client "RX"
        foreach ($sub in "FoxGame\Logs", "FoxGame\Config", "FoxGame\Cache", "Engine\Logs") { Grant "$client\$sub" "M" }
    } else { Write-Warning "no [game] exe in config.toml; grant $ServiceUser read access to the client folder yourself" }
    # data\node.key (private key): this account, SYSTEM and Administrators only.
    if (Test-Path "$root\data\node.key") {
        & icacls "$root\data\node.key" /inheritance:r /grant:r "${ServiceUser}:(R)" "SYSTEM:(F)" "Administrators:(F)" | Out-Null
    }
}

if ($nssm) {
    & nssm install $Name $Python "-m" "blr_node" "run"
    & nssm set $Name AppDirectory $root
    & nssm set $Name AppStdout "$root\logs\service.log"
    & nssm set $Name AppStderr "$root\logs\service.log"
    & nssm set $Name AppExit Default Restart
    & nssm set $Name AppRestartDelay 5000
    if (-not $RunAsSystem) { & nssm set $Name ObjectName $account $password }
    & nssm start $Name
} else {
    $action = New-ScheduledTaskAction -Execute $Python -Argument "-m blr_node run --respawn" -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    if ($RunAsSystem) {
        $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings `
            -User $account -Password $password -RunLevel Limited -Force | Out-Null
    }
    Start-ScheduledTask -TaskName $Name
}
$password = $null
# Game traffic: the UDP port range from config.toml.
$range = (Select-String "$root\config.toml" -Pattern 'port_range\s*=\s*\[(\d+),\s*(\d+)\]').Matches
if ($range) {
    $ports = "$($range[0].Groups[1].Value)-$($range[0].Groups[2].Value)"
    New-NetFirewallRule -DisplayName "BLR game servers ($Name)" -Direction Inbound -Protocol UDP -LocalPort $ports -Action Allow -ErrorAction SilentlyContinue | Out-Null
}
Write-Host "$Name installed$(if ($RunAsSystem) { ' (as SYSTEM)' } else { " (as $ServiceUser)" })"
