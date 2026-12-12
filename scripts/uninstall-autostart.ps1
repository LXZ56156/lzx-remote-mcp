$ErrorActionPreference = "Stop"
foreach ($name in @("LZX-RemoteMCP-Gateway", "LZX-RemoteMCP-Tunnel", "LZX-RemoteMCP-Rathole")) {
  Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
  Write-Output "Removed scheduled task: $name"
}
