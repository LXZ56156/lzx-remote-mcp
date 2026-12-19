$ErrorActionPreference = "Stop"
$root = "D:\projects\lzx-remote-mcp"
$pythonw = Join-Path $root "gateway\.venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
  throw "Missing pythonw.exe at $pythonw"
}

# Clean legacy task name if present
Stop-ScheduledTask -TaskName "LZX-RemoteMCP-Rathole" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "LZX-RemoteMCP-Rathole" -Confirm:$false -ErrorAction SilentlyContinue

$tasks = @(
  @{
    Name = "LZX-RemoteMCP-Gateway"
    Args = "-m gateway.server"
    Desc = "LZX self-hosted FastMCP 4.2+ Remote MCP Gateway (127.0.0.1:8765, completely hidden via pythonw)"
  },
  @{
    Name = "LZX-RemoteMCP-Tunnel"
    Args = "`"$root\scripts\tunnel_supervisor.pyw`""
    Desc = "LZX OpenSSH dual independent tunnels to vps-do (control 18080/18081 + media 18082 -> 127.0.0.1:8765, completely hidden via pythonw)"
  }
)

foreach ($t in $tasks) {
  $action = New-ScheduledTaskAction -Execute $pythonw -Argument $t.Args -WorkingDirectory $root
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger -Settings $settings -Description $t.Desc -Force | Out-Null
  Write-Output "Registered windowless scheduled task: $($t.Name) ($pythonw $($t.Args))"
}
