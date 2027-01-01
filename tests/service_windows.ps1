# Installs the real package as a real Windows service, with a stand-in for BLR.exe (the game is not ours to ship), and
# checks what the launcher relies on. Needs administrator rights; changes this PC, so it is for the GitHub runner.
#   powershell -File tests\service_windows.ps1 -Package dist\blrc-community-node-windows.zip
param([Parameter(Mandatory)][string]$Package)
$ErrorActionPreference = "Stop"
$name = "BLRCCommunityNode"
$nodeHome = Join-Path $env:ProgramFiles "BLRC Test\Community Node"
if (Get-Service $name -ErrorAction SilentlyContinue) { throw "$name is installed on this PC already" }

function Check($what, $ok) { if (-not $ok) { throw "FAILED: $what" }; Write-Host "ok  $what" }
function Node([string[]]$arguments, $code) {
    $python = Join-Path $nodeHome "package\python\python.exe"
    $lines = if ($code) { $code | & $python -m blr_node service @arguments } else { & $python -m blr_node service @arguments }
    $lines | ForEach-Object { Write-Host "    $_" }
    $global:last = ($lines | Select-Object -Last 1) | ConvertFrom-Json
    return $LASTEXITCODE
}
function Health { Invoke-RestMethod "http://127.0.0.1:$port/api/health" -TimeoutSec 5 }

Expand-Archive $Package (Join-Path $nodeHome "package")
$client = Join-Path $nodeHome "client"
New-Item -ItemType Directory -Force "$client\Binaries\Win32", "$client\FoxGame\DLC\PCConsole", "$client\Engine" | Out-Null
Set-Content "$client\Binaries\Win32\BLR.exe" "a stand-in"
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value

# A first try without the game: a clear message, and nothing left behind.
Move-Item "$client\Binaries\Win32\BLR.exe" "$client\BLR.away"
Check "no game files: refused" ((Node @("install", "--home", $nodeHome, "--source", "C:\nothing")) -eq 1)
Check "no game files: says so" ($last.error -match "was not found")
Check "no game files: no service" (-not (Get-Service $name -ErrorAction SilentlyContinue))
Move-Item "$client\BLR.away" "$client\Binaries\Win32\BLR.exe"

# A stand-in exe is refused at start: the installer passes the node's own words on.
Check "wrong BLR.exe: refused" ((Node @("install", "--home", $nodeHome, "--main", "main.invalid", "--user-sid", $sid)) -eq 1)
Check "wrong BLR.exe: the node's reason" ($last.error -match "not the v1.40 depot build")

$config = Get-Content "$nodeHome\config.toml" -Raw
Check "the Main Server address" ($config.Contains('url = "ws://main.invalid:9010/node"'))
Check "the page is for this PC only" ($config.Contains('host = "127.0.0.1"'))
$config = $config.Replace("[game]", "[game]`nallow_unknown_exe = true") -replace '(?s)\[\[servers\]\].*$', ''
[IO.File]::WriteAllText("$nodeHome\config.toml", $config)
Check "installed over the failed try" ((Node @("install", "--home", $nodeHome, "--user-sid", $sid, "--setup-code-stdin") "abcdef123456") -eq 0)
$port = $last.port
Check "service.json has the port" ((Get-Content "$nodeHome\service.json" -Raw | ConvertFrom-Json).port -eq $port)

$service = Get-CimInstance Win32_Service -Filter "Name='$name'"
Check "running" ($service.State -eq "Running")
Check "starts with Windows" ($service.StartMode -eq "Auto")
Check "under its own account" ($service.StartName -eq "NT SERVICE\$name")
$child = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($service.ProcessId) AND Name='python.exe'"
Check "the node is a child of the service" ($null -ne $child)
Check "the node runs as that account too" ((Invoke-CimMethod $child -MethodName GetOwner).User -eq $name)
Check "no owner yet" (-not (Health).setup_complete)

# The first setup, as the launcher does it.
$owner = @{ code = "abcdef123456"; username = "owner"; password = "a long password" } | ConvertTo-Json
Invoke-RestMethod "http://127.0.0.1:$port/api/setup/owner" -Method Post -Body $owner -SessionVariable web | Out-Null
$settings = @{ name = "Test node"; region = "AU"; public_host = "203.0.113.5"; max_servers = 3 } | ConvertTo-Json
Invoke-RestMethod "http://127.0.0.1:$port/api/settings" -Method Put -Body $settings -WebSession $web | Out-Null
Check "owner made" (Health).setup_complete
Check "settings saved by the service account" ((Health).name -eq "Test node")

# Who can read and write what.
$acl = (Get-Acl "$nodeHome\data").Access | ForEach-Object { $_.IdentityReference.Value }
Check "data is closed to other accounts" (-not ($acl -match "Users|Everyone"))
Check "the key is closed to other accounts" (-not ((Get-Acl "$nodeHome\data\node.key").Access.IdentityReference.Value -match "Users|Everyone"))
$program = (Get-Acl "$nodeHome\package\app\blr_node\agent.py").Access | Where-Object { $_.IdentityReference.Value -match $name }
Check "the service cannot change its own program" (-not $program)
$maps = (Get-Acl "$client\FoxGame\DLC\PCConsole").Access | Where-Object { $_.FileSystemRights -match "Modify" -and -not $_.IsInherited }
Check "the person may add map packs" ($maps.Count -ge 1)
Check "listens on this PC only" ((Get-NetTCPConnection -State Listen -LocalPort $port).LocalAddress -eq "127.0.0.1")
$rules = Get-NetFirewallRule -DisplayName "BLRC Community Node*"
Check "two firewall rules" ($rules.Count -eq 2)
# sdshow writes some accounts as two letters, so compare the accounts themselves. 0x10 is start, 0x20 is stop.
$rights = [Security.AccessControl.RawSecurityDescriptor]::new(((sc.exe sdshow $name) -join "").Trim())
$mine = $rights.DiscretionaryAcl | Where-Object { $_.SecurityIdentifier.Value -eq $sid -and ($_.AccessMask -band 0x30) -eq 0x30 }
Check "the person may start and stop it" ($null -ne $mine)

# Crash, stop, start.
Stop-Process -Id $child.ProcessId -Force
Start-Sleep 1
$end = (Get-Date).AddSeconds(60); $back = $null
while (-not $back -and (Get-Date) -lt $end) { Start-Sleep 1; try { $back = Health } catch { } }
Check "comes back after a crash" ($null -ne $back)
Check "still has its owner" $back.setup_complete
$clock = [Diagnostics.Stopwatch]::StartNew()
Stop-Service $name
Check "stops cleanly" ((Get-Service $name).Status -eq "Stopped" -and $clock.Elapsed.TotalSeconds -lt 25)
Check "leaves no process behind" (-not (Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like "$nodeHome\*" }))
Check "says goodbye in the log" ((Get-Content "$nodeHome\logs\node.log" -Raw) -match "stopping the node")
Check "an update keeps the owner" ((Node @("install", "--home", $nodeHome, "--user-sid", $sid, "--setup-code-stdin") "zzzzzz999999") -eq 0)
Check "an update keeps the settings" ((Health).name -eq "Test node" -and (Health).setup_complete)

Check "removed" ((Node @("uninstall", "--home", $nodeHome)) -eq 0)
Check "no service left" (-not (Get-Service $name -ErrorAction SilentlyContinue))
Check "no firewall rule left" (-not (Get-NetFirewallRule -DisplayName "BLRC Community Node*" -ErrorAction SilentlyContinue))
Check "the key is kept" (Test-Path "$nodeHome\data\node.key")
Check "removed with its data" ((Node @("uninstall", "--home", $nodeHome, "--delete-data")) -eq 0)
Check "nothing but the program left" (((Get-ChildItem $nodeHome).Name -join ",") -eq "package")
Remove-Item (Split-Path $nodeHome) -Recurse -Force
Write-Host "All checks passed."
