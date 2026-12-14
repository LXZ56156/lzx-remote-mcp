param(
  [switch]$CopyPasscode,
  [switch]$NoPause
)

$ErrorActionPreference = "Continue"
$root = "D:\projects\lzx-remote-mcp"
$secFile = Join-Path $root ".secrets\secrets.json"

function Should-PauseOnExit {
  if ($NoPause) { return $false }
  if ([Console]::IsInputRedirected) { return $false }
  try {
    $parentPid = (Get-CimInstance Win32_Process -Filter "ProcessId=$PID").ParentProcessId
    $parentName = (Get-Process -Id $parentPid -ErrorAction SilentlyContinue).ProcessName
    # 在资源管理器双击 / 右键“使用 PowerShell 运行” / Win+R 时父进程通常是 explorer、svchost 或 sihost
    if ($parentName -in @("explorer", "svchost", "sihost")) {
      return $true
    }
  } catch {}
  return $false
}

function Get-RootInstances {
  param([object[]]$Procs)
  if (-not $Procs -or $Procs.Count -eq 0) { return @() }
  $pidSet = @{}
  foreach ($p in $Procs) { $pidSet[[int]$p.ProcessId] = $true }
  # uv venv shim spawns a child pythonw.exe with identical command line; count only top-level instances
  return @($Procs | Where-Object { -not $pidSet.ContainsKey([int]$_.ParentProcessId) })
}

try {
  if ($CopyPasscode) {
    if (-not (Test-Path $secFile)) {
      Write-Error "Missing $secFile"
      exit 1
    }
    $sec = Get-Content $secFile -Raw | ConvertFrom-Json
    Set-Clipboard -Value $sec.admin_passcode
    Write-Host "[OK] admin_passcode copied to clipboard (not printed to terminal)." -ForegroundColor Green
  } else {
    Write-Host "=== LZX Remote MCP Status Dashboard ===" -ForegroundColor Cyan

    Write-Host "`n[1] Windows Scheduled Tasks:" -ForegroundColor Yellow
    Get-ScheduledTask -TaskName "LZX-RemoteMCP-*" -ErrorAction SilentlyContinue |
      Select-Object TaskName, State | Format-Table -AutoSize

    Write-Host "[2] Public HTTPS /healthz (https://lzx-mcp-hk.duckdns.org/healthz):" -ForegroundColor Yellow
    try {
      $sw = [System.Diagnostics.Stopwatch]::StartNew()
      $h = $null
      $healthSource = "public HTTPS"
      try {
        $h = Invoke-RestMethod -Uri "https://lzx-mcp-hk.duckdns.org/healthz" -TimeoutSec 6
      } catch {
        # Fallback 1: explicit local Clash proxy via curl.exe
        $rawHealth = & curl.exe -x "http://127.0.0.1:7897" -fsS --max-time 6 "https://lzx-mcp-hk.duckdns.org/healthz" 2>$null
        if ($LASTEXITCODE -eq 0 -and $rawHealth) {
          $h = $rawHealth | ConvertFrom-Json
          $healthSource = "public HTTPS (via 127.0.0.1:7897)"
        } else {
          # Fallback 2: local gateway /healthz when public proxy is unreachable from LZX
          $h = Invoke-RestMethod -Uri "http://127.0.0.1:8765/healthz" -TimeoutSec 5
          $healthSource = "local 127.0.0.1:8765 fallback (public HTTPS unreachable from LZX)"
        }
      }
      $sw.Stop()
      Write-Host "  Status: OK ($($sw.ElapsedMilliseconds)ms, via $healthSource)" -ForegroundColor Green
      if ($null -ne $h.uptime_sec -or $null -ne $h.process_rss_mb) {
        $upStr = if ($null -ne $h.uptime_sec) { "$($h.uptime_sec)s" } else { "n/a" }
        $rssStr = if ($null -ne $h.process_rss_mb) { "$($h.process_rss_mb) MB" } else { "n/a" }
        $callsStr = if ($null -ne $h.tool_calls_total) { "$($h.tool_calls_total) (err=$($h.tool_errors_total))" } else { "n/a" }
        Write-Host "  Runtime: uptime=$upStr, rss=$rssStr, tool_calls=$callsStr"
      }
      if ($h.core_tools) {
        $undoKb = [Math]::Round(($h.core_tools.undo_buffer_bytes / 1024.0), 1)
        Write-Host "  CoreTools: observed=$($h.core_tools.observed_files), undo_files=$($h.core_tools.undo_files) (${undoKb} KB)"
      }
      Write-Host "  Subsystems: $($h.subsystems -join ', ')"
      if ($null -ne $h.cached_subtools) {
        $warmStr = "cua=$($h.cua_warmed)($($h.cua_warmup_ms)ms), browser=$($h.browser_warmed)($($h.browser_warmup_ms)ms)"
        Write-Host "  Cached Subtools: $($h.cached_subtools) | Warmup: $warmStr"
      }
      if ($h.conpty) {
        $sessList = if ($h.conpty.session_names -and $h.conpty.session_names.Count -gt 0) { $h.conpty.session_names -join ", " } else { "none" }
        Write-Host ("  ConPTY: active={0} ({1}), idle_timeout={2}s, reclaims={3}" -f `
          $h.conpty.active_sessions, $sessList, $h.conpty.idle_timeout_sec, $h.conpty.reclaim_count)
      }
      if ($h.serena) {
        $idleDisplay = if ($null -ne $h.serena.idle_seconds) { "$($h.serena.idle_seconds)s" } else { "idle(stopped)" }
        Write-Host ("  Serena: running={0}, session_ready={1}, idle={2}/{3}s, starts={4}, reclaims={5}, calls={6}" -f `
          $h.serena.running, $h.serena.session_ready, $idleDisplay, $h.serena.idle_timeout_sec, `
          $h.serena.start_count, $h.serena.reclaim_count, $h.serena.call_count)
      }
    } catch {
      Write-Host "  Status: FAILED ($($_.Exception.Message))" -ForegroundColor Red
    }

    try {
      $swM = [System.Diagnostics.Stopwatch]::StartNew()
      $hm = $null
      $mediaSource = "public HTTPS"
      try {
        $hm = Invoke-RestMethod -Uri "https://lzx-mcp-hk.duckdns.org/m/_ping" -TimeoutSec 6
      } catch {
        $rawMedia = & curl.exe -x "http://127.0.0.1:7897" -fsS --max-time 6 "https://lzx-mcp-hk.duckdns.org/m/_ping" 2>$null
        if ($LASTEXITCODE -eq 0 -and $rawMedia) {
          $hm = $rawMedia | ConvertFrom-Json
          $mediaSource = "public HTTPS (via 127.0.0.1:7897)"
        } else {
          $hm = Invoke-RestMethod -Uri "http://127.0.0.1:8765/m/_ping" -TimeoutSec 5
          $mediaSource = "local 127.0.0.1:8765 fallback"
        }
      }
      $swM.Stop()
      if ($hm -and $hm.ok -and $hm.channel -eq "media") {
        Write-Host "  Media Tunnel (/m/_ping): OK ($($swM.ElapsedMilliseconds)ms, channel=$($hm.channel), via $mediaSource)" -ForegroundColor Green
      } else {
        Write-Host "  Media Tunnel (/m/_ping): UNEXPECTED ($($hm | ConvertTo-Json -Compress))" -ForegroundColor Red
      }
    } catch {
      Write-Host "  Media Tunnel (/m/_ping): FAILED ($($_.Exception.Message))" -ForegroundColor Red
    }

    Write-Host "`n[3] TLS Certificate Expiry (lzx-mcp-hk.duckdns.org:443):" -ForegroundColor Yellow
    try {
      $tcp = $null
      $ssl = $null
      $tlsVia = "direct"
      $issuerStr = $null
      $notAfter = $null
      try {
        # Primary: connect via local HTTP CONNECT proxy (127.0.0.1:7897) to inspect live TLS cert
        $tcp = [System.Net.Sockets.TcpClient]::new("127.0.0.1", 7897)
        $ns = $tcp.GetStream()
        $ns.ReadTimeout = 5000
        $ns.WriteTimeout = 5000
        $connectReq = [System.Text.Encoding]::ASCII.GetBytes("CONNECT lzx-mcp-hk.duckdns.org:443 HTTP/1.1`r`nHost: lzx-mcp-hk.duckdns.org:443`r`n`r`n")
        $ns.Write($connectReq, 0, $connectReq.Length)
        $buf = New-Object byte[] 4096
        $n = $ns.Read($buf, 0, $buf.Length)
        $respText = [System.Text.Encoding]::ASCII.GetString($buf, 0, $n)
        if ($respText -notmatch '^HTTP/1\.[01] 200') { throw "Proxy CONNECT failed: $($respText.Split("`r`n")[0])" }
        $ssl = [System.Net.Security.SslStream]::new($ns, $false)
        $ssl.AuthenticateAsClient("lzx-mcp-hk.duckdns.org")
        $tlsVia = "HTTPS via 127.0.0.1:7897"
      } catch {
        if ($ssl) { $ssl.Dispose(); $ssl = $null }
        if ($tcp) { $tcp.Dispose(); $tcp = $null }
        try {
          # Fallback 1: direct TCP + SNI
          $tcp = [System.Net.Sockets.TcpClient]::new("lzx-mcp-hk.duckdns.org", 443)
          $ssl = [System.Net.Security.SslStream]::new($tcp.GetStream(), $false)
          $ssl.AuthenticateAsClient("lzx-mcp-hk.duckdns.org")
          $tlsVia = "direct"
        } catch {
          if ($ssl) { $ssl.Dispose(); $ssl = $null }
          if ($tcp) { $tcp.Dispose(); $tcp = $null }
          # Fallback 2: query local Nginx cert on vps-do via SSH ProxyCommand
          $proxyOpt = "ProxyCommand=D:/projects/lzx-remote-mcp/gateway/.venv/Scripts/python.exe D:/projects/lzx-remote-mcp/scripts/ssh_http_proxy.py %h %p"
          $sshOut = & ssh -o $proxyOpt -o ConnectTimeout=8 -o BatchMode=yes vps-do "openssl s_client -servername lzx-mcp-hk.duckdns.org -connect 24.199.121.61:443 </dev/null 2>/dev/null | openssl x509 -noout -issuer -enddate" 2>$null
          if ($LASTEXITCODE -eq 0 -and $sshOut) {
            foreach ($line in $sshOut) {
              if ($line -match '^issuer=(.+)$') { $issuerStr = $matches[1].Trim() }
              elseif ($line -match '^notAfter=(.+)$') {
                $rawDate = ($matches[1].Trim() -replace '\s+', ' ') -replace '\s+GMT$', ''
                $notAfter = [datetime]::ParseExact($rawDate, "MMM d HH:mm:ss yyyy", [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::AssumeUniversal)
              }
            }
            $tlsVia = "vps-do SSH fallback"
          } else {
            throw
          }
        }
      }
      if ($ssl -and $ssl.RemoteCertificate) {
        $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($ssl.RemoteCertificate)
        $issuerStr = $cert.Issuer
        $notAfter = $cert.NotAfter
        $ssl.Dispose(); $tcp.Dispose()
      }
      if ($null -eq $notAfter) { throw "Unable to parse certificate expiry." }
      $daysLeft = [Math]::Round(($notAfter - (Get-Date)).TotalDays, 2)
      Write-Host "  Issuer: $issuerStr (via $tlsVia)"
      Write-Host "  Valid Until: $($notAfter.ToString('yyyy-MM-dd HH:mm:ss')) ($daysLeft days left)" -ForegroundColor Green
    } catch {
      Write-Host "  TLS Check Failed: $($_.Exception.Message)" -ForegroundColor Red
    }

    Write-Host "`n[4] Process Uniqueness & Tunnel Log Health:" -ForegroundColor Yellow
    $allProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    $gwProcs = @($allProcs | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -match '-m\s+gateway\.server' })
    $supProcs = @($allProcs | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -match 'tunnel_supervisor\.pyw' })
    $sshProcs = @($allProcs | Where-Object { $_.Name -ieq 'ssh.exe' -and $_.CommandLine -like '*127.0.0.1:18080:127.0.0.1:8765*' -and ($_.CommandLine -like '*vps-do-mcp*' -or $_.CommandLine -like '*zgo-hk*') })
    $sshMediaProcs = @($allProcs | Where-Object { $_.Name -ieq 'ssh.exe' -and $_.CommandLine -like '*127.0.0.1:18082:127.0.0.1:8765*' -and ($_.CommandLine -like '*vps-do-mcp*' -or $_.CommandLine -like '*zgo-hk*') })

    $gwRoots = Get-RootInstances -Procs $gwProcs
    $supRoots = Get-RootInstances -Procs $supProcs
    $supPidSet = @{}
    foreach ($sp in $supProcs) { $supPidSet[[int]$sp.ProcessId] = $true }
    $orphanSsh = @($sshProcs | Where-Object { -not $supPidSet.ContainsKey([int]$_.ParentProcessId) })
    $orphanMediaSsh = @($sshMediaProcs | Where-Object { -not $supPidSet.ContainsKey([int]$_.ParentProcessId) })

    $gwColor = if ($gwRoots.Count -eq 1) { "Green" } else { "Red" }
    $supColor = if ($supRoots.Count -eq 1) { "Green" } else { "Red" }
    $sshColor = if ($sshProcs.Count -eq 1 -and $orphanSsh.Count -eq 0) { "Green" } else { "Red" }
    $sshMediaColor = if ($sshMediaProcs.Count -eq 1 -and $orphanMediaSsh.Count -eq 0) { "Green" } else { "Red" }

    Write-Host ("  gateway.server instances: {0} (PIDs: {1})" -f $gwRoots.Count, (($gwRoots.ProcessId) -join ", ")) -ForegroundColor $gwColor
    Write-Host ("  tunnel_supervisor instances: {0} (PIDs: {1})" -f $supRoots.Count, (($supRoots.ProcessId) -join ", ")) -ForegroundColor $supColor
    Write-Host ("  main tunnel ssh.exe (18080): {0} (PIDs: {1}, orphans: {2})" -f $sshProcs.Count, (($sshProcs.ProcessId) -join ", "), $orphanSsh.Count) -ForegroundColor $sshColor
    Write-Host ("  media tunnel ssh.exe (18082): {0} (PIDs: {1}, orphans: {2})" -f $sshMediaProcs.Count, (($sshMediaProcs.ProcessId) -join ", "), $orphanMediaSsh.Count) -ForegroundColor $sshMediaColor

    if ($orphanSsh.Count -gt 0 -or $sshProcs.Count -gt 1 -or $orphanMediaSsh.Count -gt 0 -or $sshMediaProcs.Count -gt 1) {
      $badPids = ((@($orphanSsh) + @($orphanMediaSsh)).ProcessId -join ", ")
      Write-Host "  [ALERT] Orphan/duplicate tunnel ssh.exe detected (orphan PIDs: $badPids). Restart LZX-RemoteMCP-Tunnel task or run: Stop-Process -Id $badPids -Force" -ForegroundColor Red
    }

    $tunnelLog = Join-Path $root "logs\tunnel.log"
    if (Test-Path $tunnelLog) {
      $cutoff = (Get-Date).AddMinutes(-5)
      $recentFwdErrors = 0
      $tailLines = Get-Content -Path $tunnelLog -Tail 80 -ErrorAction SilentlyContinue
      foreach ($ln in $tailLines) {
        if ($ln -match '^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ .*remote port forwarding failed for listen port (18080|18082)') {
          try {
            $ts = [datetime]::ParseExact($matches[1], "yyyy-MM-dd HH:mm:ss", $null)
            if ($ts -ge $cutoff) { $recentFwdErrors++ }
          } catch {}
        }
      }
      if ($recentFwdErrors -ge 2) {
        Write-Host "  [ALERT] tunnel.log recorded $recentFwdErrors port-18080/18082 forwarding failures in the last 5 minutes!" -ForegroundColor Red
      } else {
        Write-Host "  tunnel.log (last 5m): OK (port-18080/18082 failures: $recentFwdErrors)" -ForegroundColor Green
      }
    }

    Write-Host "`n[5] Tip:" -ForegroundColor Yellow
    Write-Host "  Run '.\scripts\status.ps1 -CopyPasscode' to copy admin_passcode to clipboard for Gemini OAuth consent."
  }
} finally {
  if (Should-PauseOnExit) {
    Write-Host ""
    Read-Host "Press Enter to close..." | Out-Null
  }
}
