$ErrorActionPreference = "Continue"
$root = "D:\projects\lzx-remote-mcp"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir "tunnel.log"

$ssh = (Get-Command ssh -ErrorAction SilentlyContinue)?.Source
if (-not $ssh) { $ssh = "C:\Windows\System32\OpenSSH\ssh.exe" }

$backoffSec = 2

while ($true) {
  if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
    Move-Item -Force $logFile (Join-Path $logDir "tunnel.1.log")
  }
  $startTime = Get-Date
  $ts = $startTime.ToString("yyyy-MM-dd HH:mm:ss")
  "[$ts] Starting OpenSSH reverse tunnel -> zgo-hk (127.0.0.1:18080 -> 127.0.0.1:8765)" | Out-File -FilePath $logFile -Append -Encoding utf8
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
    zgo-hk *>> $logFile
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
