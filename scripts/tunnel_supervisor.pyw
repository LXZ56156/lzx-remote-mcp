from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(r"D:\projects\lzx-remote-mcp")
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger("lzx-tunnel")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(
    LOG_DIR / "tunnel.log",
    maxBytes=10 * 1024 * 1024,
    backupCount=2,
    encoding="utf-8",
)
handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(handler)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
TUNNEL_FORWARD_SPEC = "127.0.0.1:18080:127.0.0.1:8765"
MUTEX_NAME = "Global\\LZX-RemoteMCP-Tunnel-Supervisor-Mutex"
LOCAL_MUTEX_NAME = "Local\\LZX-RemoteMCP-Tunnel-Supervisor-Mutex"

ERROR_ALREADY_EXISTS = 183
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def acquire_single_instance_mutex() -> int | None:
    """Acquire a Windows Named Mutex so only one tunnel_supervisor instance runs at a time."""
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    for name in (LOCAL_MUTEX_NAME, MUTEX_NAME):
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


def create_kill_on_close_job() -> int | None:
    """Create a Win32 Job Object with KILL_ON_JOB_CLOSE so child ssh.exe dies with supervisor."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            logger.warning("CreateJobObjectW failed (err=%d)", ctypes.get_last_error())
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            logger.warning("SetInformationJobObject failed (err=%d)", ctypes.get_last_error())
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception as exc:
        logger.warning("Job Object setup skipped: %s", exc)
        return None


def assign_process_to_job(job_handle: int | None, proc: subprocess.Popen[str]) -> None:
    if not job_handle or sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        proc_handle = getattr(proc, "_handle", None)
        if proc_handle:
            ok = kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), wintypes.HANDLE(int(proc_handle)))
            if not ok:
                logger.warning("AssignProcessToJobObject failed for pid=%s (err=%d)", proc.pid, ctypes.get_last_error())
    except Exception as exc:
        logger.warning("AssignProcessToJobObject error: %s", exc)


def cleanup_orphan_tunnel_ssh() -> int:
    """Terminate any lingering ssh.exe processes holding our -R 127.0.0.1:18080:127.0.0.1:8765 zgo-hk tunnel."""
    if sys.platform != "win32":
        return 0
    ps = shutil.which("pwsh") or shutil.which("powershell") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    script = (
        "$killed = @();"
        "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | Where-Object { "
        "$_.CommandLine -and $_.CommandLine -like '*127.0.0.1:18080:127.0.0.1:8765*' -and $_.CommandLine -like '*zgo-hk*' "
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
            logger.warning("Cleaned up orphan tunnel ssh.exe PIDs: %s", ", ".join(pids))
            time.sleep(0.5)
        return len(pids)
    except Exception as exc:
        logger.warning("Orphan ssh cleanup check failed: %s", exc)
        return 0


def find_ssh() -> str:
    return shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    mutex_handle = acquire_single_instance_mutex()
    if mutex_handle is None:
        return

    job_handle = create_kill_on_close_job()
    cleanup_orphan_tunnel_ssh()

    ssh = find_ssh()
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
        "zgo-hk",
    ]

    while True:
        t0 = time.monotonic()
        port_forward_failed = False
        logger.info("Starting hidden OpenSSH reverse tunnel -> zgo-hk (127.0.0.1:18080 -> 127.0.0.1:8765)")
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
            assign_process_to_job(job_handle, proc)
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

        lived = time.monotonic() - t0
        if port_forward_failed:
            cleanup_orphan_tunnel_ssh()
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
