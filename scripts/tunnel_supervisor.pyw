from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

ROOT = Path(r"D:\projects\lzx-remote-mcp")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway.win_job import assign_process_to_job, create_kill_on_close_job

LOG_DIR = ROOT / "logs"

logger = logging.getLogger("lzx-tunnel")
logger.setLevel(logging.INFO)


def _configure_logging() -> None:
    if logger.handlers:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        LOG_DIR / "tunnel.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
TUNNEL_HOST = os.environ.get("LZX_TUNNEL_HOST", "vps-do-mcp").strip() or "vps-do-mcp"
TUNNEL_FORWARD_SPEC = "127.0.0.1:18080:127.0.0.1:8765"
MEDIA_FORWARD_SPEC = "127.0.0.1:18082:127.0.0.1:8765"
IMAGE_FORWARD_SPEC = "127.0.0.1:18081:127.0.0.1:18081"
MUTEX_NAME = "Global\\LZX-RemoteMCP-Tunnel-Supervisor-Mutex"
LOCAL_MUTEX_NAME = "Local\\LZX-RemoteMCP-Tunnel-Supervisor-Mutex"

LOCAL_HEALTHZ_URL = os.environ.get("LZX_LOCAL_HEALTHZ_URL", "http://127.0.0.1:8765/healthz?detail=1")
PUBLIC_HEALTHZ_URL = os.environ.get("LZX_PUBLIC_HEALTHZ_URL", "https://lzx-mcp-hk.duckdns.org/healthz")
WATCHDOG_PROXY_URL = os.environ.get("LZX_WATCHDOG_PROXY", "http://127.0.0.1:7897").strip()
WATCHDOG_INTERVAL_SEC = max(5.0, float(os.environ.get("LZX_TUNNEL_WATCHDOG_INTERVAL", "20")))
WATCHDOG_GRACE_SEC = max(2.0, float(os.environ.get("LZX_TUNNEL_WATCHDOG_GRACE", "12")))
WATCHDOG_PROBE_TIMEOUT_SEC = max(1.0, float(os.environ.get("LZX_TUNNEL_WATCHDOG_TIMEOUT", "8")))
WATCHDOG_FAIL_THRESHOLD = max(1, int(os.environ.get("LZX_TUNNEL_WATCHDOG_FAILS", "3")))

ERROR_ALREADY_EXISTS = 183


def _probe_http_detail(url: str, *, timeout: float = WATCHDOG_PROBE_TIMEOUT_SEC) -> tuple[bool, int | None, str]:
    """HTTP(S) health probe returning (ok, status_code, reason).
    Uses WATCHDOG_PROXY_URL when configured (needed to reach vps-do HTTPS from LZX)."""
    try:
        proxy_map: dict[str, str] = {}
        if WATCHDOG_PROXY_URL and WATCHDOG_PROXY_URL.lower() not in ("none", "direct", "off"):
            proxy_map = {"http": WATCHDOG_PROXY_URL, "https": WATCHDOG_PROXY_URL}
        handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler(proxy_map)]
        if url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "lzx-tunnel-watchdog/1.0"})
        with opener.open(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0))
            return (code == 200), code, f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), f"HTTP {exc.code}"
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


def _probe_http_ok(url: str, *, timeout: float = WATCHDOG_PROBE_TIMEOUT_SEC) -> bool:
    """Direct (no-proxy) HTTP(S) health probe returning True only on HTTP 200."""
    ok, _, _ = _probe_http_detail(url, timeout=timeout)
    return ok


def _probe_local_activity(url: str = LOCAL_HEALTHZ_URL, *, timeout: float = 2.0) -> tuple[bool, int | None]:
    """Query local gateway /healthz?detail=1 and return (healthy, tool_calls_total)."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, headers={"User-Agent": "lzx-tunnel-watchdog/1.0"})
        with opener.open(req, timeout=timeout) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return False, None
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
                calls = data.get("tool_calls_total")
                return True, int(calls) if isinstance(calls, int) else None
            except Exception:
                return True, None
    except Exception:
        return False, None


def _run_tunnel_watchdog(
    proc: subprocess.Popen[str],
    stop_event: threading.Event,
    *,
    local_probe: Callable[[], bool] | None = None,
    public_probe: Callable[[], bool] | None = None,
    local_activity_probe: Callable[[], tuple[bool, int | None]] | None = None,
    public_detail_probe: Callable[[], tuple[bool, int | None, str]] | None = None,
    grace_sec: float = WATCHDOG_GRACE_SEC,
    interval_sec: float = WATCHDOG_INTERVAL_SEC,
    fail_threshold: int = WATCHDOG_FAIL_THRESHOLD,
) -> None:
    """Detect half-open/stalled SSH tunnels where ssh.exe stays alive but 18080 stops forwarding.
    Avoids false kills during active MCP traffic or brief LZX->HK outbound network jitter."""
    if stop_event.wait(grace_sec):
        return
    if local_activity_probe is not None:
        check_local = local_activity_probe
    elif local_probe is not None:
        check_local = lambda: (bool(local_probe()), None)
    else:
        check_local = lambda: _probe_local_activity(LOCAL_HEALTHZ_URL, timeout=2.0)

    if public_detail_probe is not None:
        check_public = public_detail_probe
    elif public_probe is not None:
        check_public = lambda: (bool(public_probe()), None, "probe_false")
    else:
        check_public = lambda: _probe_http_detail(PUBLIC_HEALTHZ_URL, timeout=WATCHDOG_PROBE_TIMEOUT_SEC)

    consecutive_fails = 0
    last_tool_calls: int | None = None
    while not stop_event.is_set() and proc.poll() is None:
        local_ok, cur_calls = check_local()
        if not local_ok:
            # Local gateway itself is restarting/down; do not blame or kill the tunnel.
            consecutive_fails = 0
            if stop_event.wait(interval_sec):
                return
            continue
        if cur_calls is not None and last_tool_calls is not None and cur_calls > last_tool_calls:
            # External traffic actively arrived at the local gateway; tunnel is provably alive.
            last_tool_calls = cur_calls
            consecutive_fails = 0
            if stop_event.wait(interval_sec):
                return
            continue
        if cur_calls is not None:
            last_tool_calls = cur_calls

        pub_ok, status_code, reason = check_public()
        if pub_ok:
            consecutive_fails = 0
            if stop_event.wait(interval_sec):
                return
            continue

        # Re-check local activity after a failed public probe to avoid killing a busy live tunnel.
        post_ok, post_calls = check_local()
        if post_ok and post_calls is not None and last_tool_calls is not None and post_calls > last_tool_calls:
            last_tool_calls = post_calls
            consecutive_fails = 0
            logger.info(
                "Watchdog public probe failed (%s) but local gateway received active traffic; skipping tunnel kill.",
                reason,
            )
            if stop_event.wait(interval_sec):
                return
            continue

        consecutive_fails += 1
        effective_threshold = min(2, fail_threshold) if status_code in (502, 503, 504) else fail_threshold
        logger.warning(
            "Watchdog public /healthz probe failed (%d/%d, %s) while local gateway is healthy.",
            consecutive_fails,
            effective_threshold,
            reason,
        )
        if consecutive_fails >= effective_threshold:
            logger.warning(
                "Active watchdog detected stalled tunnel (PID %s, %s); killing ssh.exe to force reconnect.",
                getattr(proc, "pid", "?"),
                reason,
            )
            try:
                proc.kill()
            except Exception as exc:
                logger.warning("Watchdog failed to kill ssh.exe: %s", exc)
            return
        # Re-probe before killing
        if stop_event.wait(min(8.0, interval_sec)):
            return


def acquire_single_instance_mutex() -> int | None:
    """Acquire a Windows Named Mutex so only one tunnel_supervisor instance runs at a time."""
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    for name in (MUTEX_NAME, LOCAL_MUTEX_NAME):
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, name)
        err = ctypes.get_last_error()
        if handle:
            if err == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                logger.warning("Another tunnel_supervisor instance is already running (%s); exiting.", name)
                return None
            return int(handle)
    return 1


def cleanup_orphan_tunnel_ssh(forward_spec: str | None = None) -> int:
    """Terminate lingering ssh.exe processes holding our -R 18080 and/or -R 18082 tunnel."""
    if sys.platform != "win32":
        return 0
    ps = shutil.which("pwsh") or shutil.which("powershell") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    specs = [forward_spec] if forward_spec else [TUNNEL_FORWARD_SPEC, MEDIA_FORWARD_SPEC]
    spec_clause = " -or ".join(f"$_.CommandLine -like '*{s}*'" for s in specs)
    script = (
        "$killed = @();"
        "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | Where-Object { "
        f"$_.CommandLine -and ({spec_clause}) -and "
        "($_.CommandLine -like '*vps-do-mcp*' -or $_.CommandLine -like '*zgo-hk*') "
        "} | ForEach-Object { "
        "try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; $killed += $_.ProcessId } catch {} "
        "};"
        "Write-Output ($killed -join ',')"
    )
    try:
        res = subprocess.run(
            [ps, "-NoLogo", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        pids = [x.strip() for x in res.stdout.strip().split(",") if x.strip()]
        if pids:
            logger.warning("Cleaned up orphan tunnel ssh.exe PIDs (%s): %s", ",".join(specs), ", ".join(pids))
            time.sleep(0.5)
        return len(pids)
    except Exception as exc:
        logger.warning("Orphan ssh cleanup check failed: %s", exc)
        return 0


def _run_media_tunnel_loop(ssh: str, job_handle: int | None) -> None:
    """Maintain a dedicated 2nd independent SSH TCP tunnel (-R 18082) for /m/ media streaming."""
    backoff = 2
    cmd = [
        ssh,
        "-N",
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "-o", "TCPKeepAlive=yes",
        "-o", "Compression=no",
        "-o", "ConnectTimeout=10",
        "-R", MEDIA_FORWARD_SPEC,
        TUNNEL_HOST,
    ]
    while True:
        t0 = time.monotonic()
        port_forward_failed = False
        logger.info("Starting dedicated media SSH tunnel -> %s (-R %s)", TUNNEL_HOST, MEDIA_FORWARD_SPEC)
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
            assign_process_to_job(job_handle, proc, logger=logger)
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line:
                    if "remote port forwarding failed for listen port 18082" in line.lower():
                        port_forward_failed = True
                    logger.warning("media-ssh: %s", line)
            rc = proc.wait()
        except Exception as exc:
            logger.error("Media tunnel launch error: %s", exc)
            rc = -1
        finally:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

        lived = time.monotonic() - t0
        if port_forward_failed:
            cleanup_orphan_tunnel_ssh(MEDIA_FORWARD_SPEC)
            backoff = max(5, min(15, backoff * 2 if lived < 30 else 5))
        else:
            backoff = 2 if lived >= 30 else min(15, backoff * 2)
        logger.warning(
            "Media tunnel exited (code=%s, lived=%.1fs, port_fwd_failed=%s), reconnecting in %ds...",
            rc,
            lived,
            port_forward_failed,
            backoff,
        )
        time.sleep(backoff)


def find_ssh() -> str:
    return shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    _configure_logging()
    mutex_handle = acquire_single_instance_mutex()
    if mutex_handle is None:
        return

    job_handle = create_kill_on_close_job(logger=logger)
    cleanup_orphan_tunnel_ssh()

    ssh = find_ssh()
    media_thread = threading.Thread(
        target=_run_media_tunnel_loop,
        args=(ssh, job_handle),
        daemon=True,
        name="media-tunnel-loop",
    )
    media_thread.start()
    backoff = 2
    cmd = [
        ssh,
        "-N",
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "-o", "TCPKeepAlive=yes",
        "-o", "Compression=no",
        "-o", "ConnectTimeout=10",
        "-R", TUNNEL_FORWARD_SPEC,
        "-L", IMAGE_FORWARD_SPEC,
        TUNNEL_HOST,
    ]

    while True:
        t0 = time.monotonic()
        port_forward_failed = False
        logger.info(
            "Starting hidden OpenSSH tunnel -> %s (-R %s, -L %s)",
            TUNNEL_HOST,
            TUNNEL_FORWARD_SPEC,
            IMAGE_FORWARD_SPEC,
        )
        proc: subprocess.Popen[str] | None = None
        watchdog_stop = threading.Event()
        watchdog_thread: threading.Thread | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
            assign_process_to_job(job_handle, proc, logger=logger)
            watchdog_thread = threading.Thread(
                target=_run_tunnel_watchdog,
                args=(proc, watchdog_stop),
                daemon=True,
                name="tunnel-watchdog",
            )
            watchdog_thread.start()
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line:
                    if "remote port forwarding failed for listen port 18080" in line.lower():
                        port_forward_failed = True
                    logger.warning("ssh: %s", line)
            rc = proc.wait()
        except Exception as exc:
            logger.error("Tunnel launch error: %s", exc)
            rc = -1
        finally:
            watchdog_stop.set()
            if watchdog_thread is not None:
                watchdog_thread.join(timeout=1.5)
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

        lived = time.monotonic() - t0
        if port_forward_failed:
            cleanup_orphan_tunnel_ssh(TUNNEL_FORWARD_SPEC)
            # Wait at least 5s so sshd ClientAliveInterval can reap stale 18080 socket
            backoff = max(5, min(15, backoff * 2 if lived < 30 else 5))
        else:
            backoff = 2 if lived >= 30 else min(15, backoff * 2)
        logger.warning(
            "Tunnel exited (code=%s, lived=%.1fs, port_fwd_failed=%s), reconnecting in %ds...",
            rc,
            lived,
            port_forward_failed,
            backoff,
        )
        time.sleep(backoff)


if __name__ == "__main__":
    main()
