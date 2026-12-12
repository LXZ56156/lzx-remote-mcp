$ErrorActionPreference = "Stop"
$root = "D:\projects\lzx-remote-mcp"
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$logFile = Join-Path $logDir "gateway.log"
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
  Move-Item -Force $logFile (Join-Path $logDir "gateway.1.log")
}

$env:PYTHONPATH = $root
$env:PYTHONUNBUFFERED = "1"
$env:LZX_MCP_HOST = "127.0.0.1"
$env:LZX_MCP_PORT = "8765"
$env:LZX_MCP_PUBLIC_URL = "https://lzx-mcp-hk.duckdns.org"

$python = Join-Path $root "gateway\.venv\Scripts\python.exe"
Set-Location $root

& $python -m gateway.server *>> $logFile
