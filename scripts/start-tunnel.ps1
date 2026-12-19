# LEGACY FALLBACK: Single-tunnel PowerShell wrapper (-R 18080 + -L 18081 only, no media tunnel -R 18082 or watchdog).
# Production autostart uses scripts/tunnel_supervisor.pyw (dual independent OpenSSH tunnels -> vps-do).
$ErrorActionPreference = "Continue"
$root = "D:\projects\lzx-remote-mcp"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir "tunnel.log"

$ssh = (Get-Command ssh -ErrorAction SilentlyContinue)?.Source
if (-not $ssh) { $ssh = "C:\Windows\System32\OpenSSH\ssh.exe" }

$tunnelHost = if ($env:LZX_TUNNEL_HOST) { $env:LZX_TUNNEL_HOST } else { "vps-do-mcp" }
$backoffSec = 2

while ($true) {
  if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
    Move-Item -Force $logFile (Join-Path $logDir "tunnel.1.log")
  }
  $startTime = Get-Date
  $ts = $startTime.ToString("yyyy-MM-dd HH:mm:ss")
  "[$ts] Starting OpenSSH tunnel -> $tunnelHost (-R 127.0.0.1:18080:127.0.0.1:8765 -L 127.0.0.1:18081:127.0.0.1:18081)" | Out-File -FilePath $logFile -Append -Encoding utf8
  & $ssh `
    -N -T `
    -o BatchMode=yes `
    -o ExitOnForwardFailure=yes `
    -o ServerAliveInterval=15 `
    -o ServerAliveCountMax=2 `
    -o TCPKeepAlive=yes `
    -o Compression=no `
    -o ConnectTimeout=10 `
    -R 127.0.0.1:18080:127.0.0.1:8765 `
    -L 127.0.0.1:18081:127.0.0.1:18081 `
    $tunnelHost *>> $logFile
  $ranSeconds = ((Get-Date) - $startTime).TotalSeconds
  if ($ranSeconds -ge 30) {
    $backoffSec = 2
  } else {
    $backoffSec = [Math]::Min(15, $backoffSec * 2)
  }
  $ts2 = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  "[$ts2] Tunnel exited (code=$LASTEXITCODE, lived=$([Math]::Round($ranSeconds,1))s), reconnecting in ${backoffSec}s..." | Out-File -FilePath $logFile -Append -Encoding utf8
  Start-Sleep -Seconds $backoffSec
}
