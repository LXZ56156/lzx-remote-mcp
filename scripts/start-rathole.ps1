$ErrorActionPreference = "Stop"
$root = "D:\projects\lzx-remote-mcp"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$rathole = Join-Path $root "bin\rathole.exe"
$cfg = Join-Path $root ".secrets\rathole-client.toml"
$logFile = Join-Path $logDir "rathole.log"
Set-Location $root

& $rathole --client $cfg *>> $logFile
