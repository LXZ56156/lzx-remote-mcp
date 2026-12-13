from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import subprocess
import sys
from typing import Any

log = logging.getLogger("lzx-win-job")

JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

# Keep process-wide Job handle alive until process exit so KILL_ON_JOB_CLOSE
# only fires when this process terminates.
_SELF_JOB_HANDLE: int | None = None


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


def create_kill_on_close_job(
    logger: logging.Logger | None = None,
    *,
    allow_breakaway: bool = True,
) -> int | None:
    """Create a Win32 Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (and optional BREAKAWAY_OK)."""
    lg = logger or log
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
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            lg.warning("CreateJobObjectW failed (err=%d)", ctypes.get_last_error())
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if allow_breakaway:
            limit_flags |= JOB_OBJECT_LIMIT_BREAKAWAY_OK
        info.BasicLimitInformation.LimitFlags = limit_flags
        ok = kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            lg.warning("SetInformationJobObject failed (err=%d)", ctypes.get_last_error())
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception as exc:
        lg.warning("Job Object setup skipped: %s", exc)
        return None


def assign_process_to_job(
    job_handle: int | None,
    proc: subprocess.Popen[Any],
    logger: logging.Logger | None = None,
) -> bool:
    """Assign a subprocess.Popen child process to an existing Win32 Job Object."""
    lg = logger or log
    if not job_handle or sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        ok = bool(
            kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(job_handle),
                wintypes.HANDLE(int(proc_handle)),
            )
        )
        if not ok:
            lg.warning("AssignProcessToJobObject failed for pid=%s (err=%d)", proc.pid, ctypes.get_last_error())
        return ok
    except Exception as exc:
        lg.warning("AssignProcessToJobObject error: %s", exc)
        return False


def bind_current_process_to_kill_on_close_job(logger: logging.Logger | None = None) -> int | None:
    """Bind the current process to a KILL_ON_JOB_CLOSE Job Object.
    On Windows 8+, all child processes automatically inherit this Job Object and
    are terminated synchronously by the OS if the parent process exits or is killed."""
    global _SELF_JOB_HANDLE
    lg = logger or log
    if sys.platform != "win32":
        return None
    if _SELF_JOB_HANDLE is not None:
        return _SELF_JOB_HANDLE

    job = create_kill_on_close_job(logger=lg, allow_breakaway=True)
    if not job:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        ok = bool(
            kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(job),
                kernel32.GetCurrentProcess(),
            )
        )
        if not ok:
            lg.warning("AssignProcessToJobObject(self) failed (err=%d)", ctypes.get_last_error())
            kernel32.CloseHandle(wintypes.HANDLE(job))
            return None
        _SELF_JOB_HANDLE = job
        lg.info(
            "Bound current process to Win32 KILL_ON_JOB_CLOSE|BREAKAWAY_OK Job Object (handle=%#x)",
            job,
        )
        return job
    except Exception as exc:
        lg.warning("bind_current_process_to_kill_on_close_job error: %s", exc)
        return None
