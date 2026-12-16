<#
setup.ps1: one-time setup of the iPhone MCP server on this Windows PC.

  powershell -ExecutionPolicy Bypass -File windows\setup.ps1            full setup
  powershell -ExecutionPolicy Bypass -File windows\setup.ps1 -SkipPair  phone not plugged in (already paired)

What it does (re-running is safe; it keeps an existing secret):
  1. Creates windows\.venv and installs requirements.txt (Python 3.13).
  2. With the phone plugged in by USB and unlocked: pairs it (lockdown + RemotePairing record).
  3. Finds the phone's Tailscale IP and this PC's Tailscale name; writes windows\config.json.
  4. Registers a logon task "iPhone MCP server" that runs the server hidden and restarts it.
  5. Publishes 127.0.0.1:<port> with Tailscale Funnel and prints the connector URL.
No admin rights needed.
#>
param(
    [switch]$SkipPair,
    [string]$PhoneAddress = "",
    [int]$Port = 8788
)
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
# Short path on purpose: deep folders push the venv's DLL paths past Windows'
# 260-character limit ("DLL load failed ... filename or extension is too long").
$Venv = Join-Path $env:USERPROFILE ".iphone-mcp\venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$PyW = Join-Path $Venv "Scripts\pythonw.exe"
$ConfigPath = Join-Path $Here "config.json"
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')

function Step($m) { Write-Host "`n== $m" -ForegroundColor Cyan }

# 1 ── Python environment
Step "Python environment"
if (-not (Test-Path $Py)) {
    $base = (& py -3.13 -c "import sys; print(sys.executable)" 2>$null)
    if (-not $base) { $base = (Get-Command python -ErrorAction Stop).Source }
    & $base -m venv $Venv
}
& $Py -m pip install --quiet --upgrade pip
& $Py -m pip install --quiet -r (Join-Path $Here "requirements.txt")
& $Py -c "import sys; assert sys.version_info >= (3,13), 'Python 3.13+ is required (TLS-PSK)'; print(sys.version)"

# 2 ── pairing (USB)
$udid = $null
if (-not $SkipPair) {
    Step "Pairing with the iPhone over USB (keep it unlocked; tap Trust if asked)"
    # Python logs to stderr; in PowerShell 5.1 that would trip ErrorAction Stop.
    $ErrorActionPreference = "Continue"
    $info = & $Py -m pymobiledevice3 lockdown info 2>$null | Out-String
    if (-not $info) { throw "No iPhone found over USB. Plug it in, unlock it, tap Trust, and re-run." }
    $j = $info | ConvertFrom-Json
    $udid = $j.UniqueDeviceID
    Write-Host "Found $($j.DeviceName) ($($j.ProductType), iOS $($j.ProductVersion)) UDID $udid"
    & $Py -m pymobiledevice3 lockdown remotepairing --pair 2>$null | Out-Null
    $ErrorActionPreference = "Stop"
    if (-not (Test-Path "$env:USERPROFILE\.pymobiledevice3\remote_$udid.plist")) { throw "RemotePairing record was not written." }
    Write-Host "RemotePairing record saved."
}

# 3 ── config.json
Step "Configuration"
$cfg = @{}
if (Test-Path $ConfigPath) { (Get-Content $ConfigPath -Raw | ConvertFrom-Json).psobject.Properties | ForEach-Object { $cfg[$_.Name] = $_.Value } }
if ($udid) { $cfg.udid = $udid }
if (-not $cfg.udid) {
    $rec = Get-ChildItem "$env:USERPROFILE\.pymobiledevice3\remote_*.plist" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($rec) { $cfg.udid = $rec.BaseName -replace '^remote_','' } else { throw "No pairing record yet: run without -SkipPair with the phone plugged in." }
}
$ts = tailscale status --json | ConvertFrom-Json
if (-not $PhoneAddress) {
    $peer = $ts.Peer.psobject.Properties.Value | Where-Object { $_.OS -eq 'iOS' } | Select-Object -First 1
    if (-not $peer) { throw "No iOS device on your tailnet. Install Tailscale on the iPhone, sign in with the same account, re-run." }
    $PhoneAddress = ($peer.TailscaleIPs | Where-Object { $_ -match '^\d+\.' } | Select-Object -First 1)
    Write-Host "Phone on tailnet: $($peer.HostName) $PhoneAddress"
}
$cfg.phone_address = $PhoneAddress
$cfg.public_host = $ts.Self.DNSName.TrimEnd('.')
$cfg.port = $Port
function New-Secret { $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    [Convert]::ToBase64String($b).TrimEnd('=').Replace('+','-').Replace('/','_') }
if (-not $cfg.secret) { $cfg.secret = New-Secret }              # connector URL path (Funnel side)
if (-not $cfg.runner_token) { $cfg.runner_token = New-Secret }  # phone runner (Wi-Fi side)
if (-not $cfg.ContainsKey('keep_warm')) { $cfg.keep_warm = $true }
($cfg | ConvertTo-Json) | Set-Content -Path $ConfigPath -Encoding utf8
# Only this user may read the secret.
icacls $ConfigPath /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
Write-Host "Wrote $ConfigPath"

# 4 ── logon task
Step "Autostart (scheduled task at logon)"
$taskName = "iPhone MCP server"
$action = New-ScheduledTaskAction -Execute $PyW -Argument "`"$(Join-Path $Here 'server.py')`"" -WorkingDirectory $Here
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName $taskName
Start-Sleep 4
try {
    $h = Invoke-RestMethod "http://127.0.0.1:$Port/$($cfg.secret)/healthz" -TimeoutSec 10
    Write-Host "Server is running. Runner: $($h.runner)"
} catch { Write-Warning "Server didn't answer yet; see $Here\logs\server.log" }

# 5 ── Funnel
Step "Tailscale Funnel"
tailscale funnel --bg $Port
$url = "https://$($cfg.public_host)/$($cfg.secret)/mcp"
Write-Host "`nConnector URL (keep it private; it's the only key):" -ForegroundColor Green
Write-Host $url
Set-Content -Path (Join-Path $Here "connector-url.txt") -Value $url -Encoding utf8
icacls (Join-Path $Here "connector-url.txt") /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
