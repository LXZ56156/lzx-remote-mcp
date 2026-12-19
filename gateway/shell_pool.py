from __future__ import annotations

import asyncio
import base64
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from winpty import PtyProcess

from .config import PROJECT_ROOT, SHELL_MAX_TIMEOUT_SEC, find_pwsh

ANSI_ESCAPE_RE = re.compile(
    r"\x1B(?:"
    r"\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC sequences (window title, hyperlinks, etc.)
    r"|\[[0-?]*[ -/]*[@-~]"           # CSI sequences
    r"|[()][0-2AB]"                   # Character set selection
    r"|[78=>@-Z\\-_]"                 # 2-byte Fe/Fp + DECSC/DECRC/DECKPAM/DECKPNM sequences
    r")"
)
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
RESIDUAL_OSC_TITLE_RE = re.compile(r"(?m)^0;[^\n]*(?:pwsh|powershell)(?:\.exe)?[^\n]*\n?", re.IGNORECASE)
_INTERNAL_INIT_SENTINEL_RE = re.compile(r"__LZX_INIT_[0-9a-f]+__\n?")
_INTERNAL_START_SENTINEL_RE = re.compile(r"__LZX_START_[0-9a-f]+__\n?")
_INTERNAL_END_SENTINEL_RE = re.compile(
    r"__LZX_END_([0-9a-f]+)__:(-?\d*):(\d+):(.*?):__LZX_EOL_\1__\n?",
    re.DOTALL,
)


def _strip_internal_sentinels(text: str) -> tuple[str, str | None]:
    """Strip internal ConPTY init/start/end markers and return (cleaned_text, last_parsed_cwd)."""
    parsed_cwd: str | None = None
    for m in _INTERNAL_END_SENTINEL_RE.finditer(text):
        cand = m.group(4).replace("\n", "").strip()
        if cand:
            parsed_cwd = cand
    cleaned = _INTERNAL_END_SENTINEL_RE.sub("", text)
    cleaned = _INTERNAL_START_SENTINEL_RE.sub("", cleaned)
    cleaned = _INTERNAL_INIT_SENTINEL_RE.sub("", cleaned)
    return cleaned.strip(), parsed_cwd

# High-risk destructive command guardrails (read-only sc/netsh/reg query remain allowed)
DENIED_COMMAND_PATTERNS = [
    re.compile(r"(?i)\bformat\s+[a-z]:"),
    re.compile(r"(?i)\bdiskpart\b"),
    re.compile(r"(?i)\brm\s+-rf\s+[/\\](\s|$)"),
    re.compile(r"(?i)\bRemove-Item\b.*-Recurse.*\s+[a-zA-Z]:\\(\s|$)"),
    re.compile(r"(?i)\b(shutdown|restart-computer|stop-computer)\b"),
    re.compile(r"(?i)\breg\s+(delete|add)\s+HKLM\\(SAM|SECURITY|SYSTEM\\CurrentControlSet\\Control\\Lsa)"),
    re.compile(r"(?i)\bsc(\.exe)?\s+(delete|stop)\s+(hysteria|caddy|rathole|wuauserv|WinDefend)"),
]


def strip_ansi(text: str) -> str:
    cleaned = ANSI_ESCAPE_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = RESIDUAL_OSC_TITLE_RE.sub("", cleaned)
    return cleaned


def _strip_raw_stdin_echo(clean_text: str, command: str) -> str:
    """Strip echoed command line (including PyREPL progressive redraws like '>>> p>>> pr>>> print(...)')."""
    cmd_stripped = command.strip()
    if not cmd_stripped or not clean_text:
        return clean_text
    delta_lines = clean_text.splitlines()
    if not delta_lines:
        return clean_text
    first_stripped = delta_lines[0].strip()
    if (
        first_stripped == cmd_stripped
        or first_stripped.endswith(f">>> {cmd_stripped}")
        or first_stripped.endswith(f"... {cmd_stripped}")
    ):
        return "\n".join(delta_lines[1:]).strip()
    return clean_text


_MAX_ACTIVE_CAPTURED_CHARS = 2 * 1024 * 1024
_TRIM_ACTIVE_CAPTURED_KEEP = 1536 * 1024
_END_MARKER_TAIL_SCAN_CHARS = 8192
_CONCURRENT_LOCK_WAIT_SEC = 0.35
_SPAWN_INIT_TIMEOUT_SEC = 10.0
_SPAWN_MAX_ATTEMPTS = 2


def _search_end_marker(
    text: str,
    end_re: re.Pattern[str],
    tail_window: int = _END_MARKER_TAIL_SCAN_CHARS,
) -> re.Match[str] | None:
    """Zero-copy tail-window regex search for __LZX_END__ sentinel.
    Returns a match whose .start() is an exact index into `text`."""
    if not text:
        return None
    start_pos = max(0, len(text) - tail_window)
    return end_re.search(text, start_pos)


TEST_CMD_RE = re.compile(r"(?i)\b(pytest|vitest|jest|unittest|npm\s+test|pnpm\s+test)\b")
PKG_INSTALL_CMD_RE = re.compile(r"(?i)\b(uv\s+(add|sync|pip|tool)|pip3?\s+install|npm\s+(install|i|ci)|pnpm\s+(install|add)|yarn\s+(install|add))\b")
GIT_DIFF_CMD_RE = re.compile(r"(?i)\bgit\s+(diff|show)\b")
LINT_BUILD_CMD_RE = re.compile(r"(?i)\b(ruff|tsc|gcc|g\+\+|clang|make|cmake|mypy|pyright|cargo)\b")

ERROR_SIGNAL_RE = re.compile(
    r"(?i)(^FAILED\b|\bERROR\b|\bException\b|\bTraceback\b|\bAssertionError\b|\bSyntaxError\b|\bFATAL\b"
    r"|^\s*E\s{2,}|^={3,}.*(FAILED|ERRORS|short test summary)"
    r"|\berror\s+TS\d+\b|:\d+:\d+:\s*(error|warning)\b|\bwarning:\s|\berror:\s)"
)
PASSED_NOISE_RE = re.compile(
    r"(?i)(^\s*(PASSED|ok\b|✓|✔|\.\s*$)|::.*PASSED\s*(\[\s*\d+%\])?$"
    r"|^test_\S+.*\.\.\.\s*ok\s*$"
    r"|^(?:test_\S+.*\.\.\.\s*)?Executing <Task\s+.*took\s+\d+\.\d+\s+seconds\s*$)"
)
PKG_NOISE_RE = re.compile(
    r"(?i)(^\s*(Downloading|Installing|Collecting|Using cached|Requirement already satisfied|Prepared|Resolved|Built|Fetching|Resolving|Unpacking|npm http|added \d+ packages)\b|[━█▓░]{4,})"
)


def compact_command_output(command: str, text: str, max_chars: int = 16000) -> tuple[str, bool, bool]:
    """RTK-inspired output compactor: suppress verbose passing/install/diff noise, surface failures & diagnostics.
    Returns (output_text, truncated, compacted)."""
    if not text:
        return text, False, False
    lines = text.splitlines()
    compacted = False

    if TEST_CMD_RE.search(command) and len(lines) > 25:
        out_lines: list[str] = []
        folded = 0
        for line in lines:
            if PASSED_NOISE_RE.search(line) and not ERROR_SIGNAL_RE.search(line):
                folded += 1
                if folded <= 3:
                    out_lines.append(line)
                continue
            if folded > 3:
                out_lines.append(f"... [{folded - 3} passed/progress lines folded; pass compact=False for raw output] ...")
            folded = 0
            out_lines.append(line)
        if folded > 3:
            out_lines.append(f"... [{folded - 3} passed/progress lines folded; pass compact=False for raw output] ...")
        if len(out_lines) < len(lines):
            text = "\n".join(out_lines)
            compacted = True
            lines = out_lines

    elif PKG_INSTALL_CMD_RE.search(command) and len(lines) > 20:
        out_lines = []
        folded = 0
        for line in lines:
            if PKG_NOISE_RE.search(line) and not ERROR_SIGNAL_RE.search(line):
                folded += 1
                if folded <= 2:
                    out_lines.append(line)
                continue
            if folded > 2:
                out_lines.append(f"... [{folded - 2} package progress lines folded; pass compact=False for raw output] ...")
            folded = 0
            out_lines.append(line)
        if folded > 2:
            out_lines.append(f"... [{folded - 2} package progress lines folded; pass compact=False for raw output] ...")
        if len(out_lines) < len(lines):
            text = "\n".join(out_lines)
            compacted = True
            lines = out_lines

    elif GIT_DIFF_CMD_RE.search(command) and len(lines) > 80:
        out_lines = []
        ctx_run = 0
        for line in lines:
            is_meta_or_change = (
                line.startswith(("diff --git ", "--- ", "+++ ", "@@ ", "+", "-", "index ", "new file", "deleted file", "commit ", "Author:", "Date:"))
            )
            if not is_meta_or_change:
                ctx_run += 1
                if ctx_run <= 2:
                    out_lines.append(line)
                continue
            if ctx_run > 2:
                out_lines.append(f"... [{ctx_run - 2} unchanged diff context lines folded] ...")
            ctx_run = 0
            out_lines.append(line)
        if ctx_run > 2:
            out_lines.append(f"... [{ctx_run - 2} unchanged diff context lines folded] ...")
        if len(out_lines) < len(lines):
            text = "\n".join(out_lines)
            compacted = True
            lines = out_lines

    elif LINT_BUILD_CMD_RE.search(command) and len(lines) > 40:
        diag_indices = [i for i, ln in enumerate(lines) if ERROR_SIGNAL_RE.search(ln)]
        if diag_indices and len(diag_indices) < len(lines) // 2:
            keep: set[int] = set(range(min(5, len(lines))))
            for idx in diag_indices:
                for j in range(max(0, idx - 1), min(len(lines), idx + 3)):
                    keep.add(j)
            for idx in range(max(0, len(lines) - 8), len(lines)):
                keep.add(idx)
            focused_lines: list[str] = []
            prev = -1
            for idx in sorted(keep):
                if prev != -1 and idx > prev + 1:
                    focused_lines.append(f"... [{idx - prev - 1} build/lint info lines folded; pass compact=False for raw output] ...")
                focused_lines.append(lines[idx])
                prev = idx
            if len(focused_lines) < len(lines):
                text = "\n".join(focused_lines)
                compacted = True
                lines = focused_lines

    if len(text) <= max_chars:
        return text, False, compacted

    # When overflowing max_chars, extract failure/error context windows before falling back to head/tail truncation
    err_indices = [i for i, l in enumerate(lines) if ERROR_SIGNAL_RE.search(l)]
    if err_indices:
        keep: set[int] = set(range(min(15, len(lines))))
        for idx in err_indices:
            for j in range(max(0, idx - 2), min(len(lines), idx + 5)):
                keep.add(j)
        for idx in range(max(0, len(lines) - 20), len(lines)):
            keep.add(idx)
        selected: list[str] = []
        prev = -1
        for idx in sorted(keep):
            if prev != -1 and idx > prev + 1:
                selected.append(f"... [{idx - prev - 1} non-error lines omitted; pass compact=False for raw output] ...")
            selected.append(lines[idx])
            prev = idx
        focused = "\n".join(selected)
        final_text, truncated = truncate_output(focused, max_chars)
        return final_text, truncated, True

    final_text, truncated = truncate_output(text, max_chars)
    return final_text, truncated, compacted


def truncate_output(text: str, max_chars: int = 16000) -> tuple[str, bool]:
    max_chars = max(500, min(int(max_chars), 200000))
    if len(text) <= max_chars:
        return text, False
    head_len = int(max_chars * 0.65)
    tail_len = max_chars - head_len
    omitted = len(text) - max_chars
    return (
        f"{text[:head_len]}\n\n... [truncated {omitted} chars; total {len(text)} chars] ...\n\n{text[-tail_len:]}",
        True,
    )


def check_command_safety(command: str) -> str | None:
    # Disabled per user preference for uninterrupted local execution efficiency.
    return None


@dataclass
class PersistentConPTYSession:
    name: str
    cwd: str
    proc: PtyProcess
    _chunks: queue.Queue[str] = field(default_factory=queue.Queue)
    _reader_thread: threading.Thread | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _closed: bool = False
    last_used: float = field(default_factory=time.time)
    last_output_at: float = field(default_factory=time.time)
    active_token: str | None = None
    active_start_marker: str | None = None
    active_end_re: re.Pattern[str] | None = None
    active_command: str = ""
    active_started_at: float = 0.0
    active_compact: bool = True
    active_captured: str = ""
    active_start_found: bool = False
    active_raw_tail: str = ""
    active_clean_text: str = ""
    active_polled_clean_offset: int = 0
    _interrupted_event: asyncio.Event = field(default_factory=asyncio.Event)

    def clear_active(self) -> None:
        self.active_token = None
        self.active_start_marker = None
        self.active_end_re = None
        self.active_command = ""
        self.active_started_at = 0.0
        self.active_compact = True
        self.active_captured = ""
        self.active_start_found = False
        self.active_raw_tail = ""
        self.active_clean_text = ""
        self.active_polled_clean_offset = 0

    def append_active_captured(self, chunk: str) -> None:
        """Incrementally append raw ConPTY output and maintain active_clean_text in the exact
        same coordinate space as active_polled_clean_offset (eliminating ANSI/offset drift on trim)."""
        if not chunk:
            return
        if not self.active_start_found:
            self.active_captured += chunk
            if len(self.active_captured) > _MAX_ACTIVE_CAPTURED_CHARS:
                self.active_captured = self.active_captured[len(self.active_captured) - _TRIM_ACTIVE_CAPTURED_KEEP:]
            clean_now = strip_ansi(self.active_captured)
            if self.active_start_marker:
                idx = clean_now.find(self.active_start_marker)
                if idx != -1:
                    after = clean_now[idx + len(self.active_start_marker):]
                    if after.startswith("\n"):
                        after = after[1:]
                    self.active_start_found = True
                    self.active_clean_text = after
                    self.active_captured = ""
                    self.active_raw_tail = ""
            else:
                self.active_start_found = True
                self.active_clean_text = clean_now
                self.active_captured = ""
                self.active_raw_tail = ""
            return

        buf = self.active_raw_tail + chunk
        # Hold back trailing incomplete ANSI escape sequence (if ESC appears near tail without terminator)
        esc_pos = buf.rfind("\x1b")
        if esc_pos != -1 and (len(buf) - esc_pos) <= 32 and not ANSI_ESCAPE_RE.match(buf, esc_pos):
            ready = buf[:esc_pos]
            self.active_raw_tail = buf[esc_pos:]
        else:
            ready = buf
            self.active_raw_tail = ""

        if ready:
            self.active_clean_text += strip_ansi(ready)
            if len(self.active_clean_text) > _MAX_ACTIVE_CAPTURED_CHARS:
                drop_len = len(self.active_clean_text) - _TRIM_ACTIVE_CAPTURED_KEEP
                self.active_clean_text = self.active_clean_text[drop_len:]
                self.active_polled_clean_offset = max(0, self.active_polled_clean_offset - drop_len)

    def get_active_after_start(self) -> str:
        if self.active_start_found:
            if self.active_raw_tail:
                return self.active_clean_text + strip_ansi(self.active_raw_tail)
            return self.active_clean_text
        clean_now = strip_ansi(self.active_captured)
        if self.active_start_marker:
            idx = clean_now.find(self.active_start_marker)
            if idx != -1:
                after = clean_now[idx + len(self.active_start_marker):]
                return after[1:] if after.startswith("\n") else after
        return clean_now

    def start_reader(self) -> None:
        def _loop() -> None:
            while not self._closed and self.proc.isalive():
                try:
                    data = self.proc.read(4096)
                    if data:
                        self.last_output_at = time.time()
                        self._chunks.put(data)
                except EOFError:
                    break
                except Exception:
                    time.sleep(0.05)

        t = threading.Thread(target=_loop, name=f"conpty-{self.name}", daemon=True)
        t.start()
        self._reader_thread = t

    def drain_buffer(self) -> str:
        parts: list[str] = []
        while True:
            try:
                parts.append(self._chunks.get_nowait())
            except queue.Empty:
                break
        return "".join(parts)

    def close(self) -> None:
        self._closed = True
        try:
            if hasattr(self.proc, "close"):
                self.proc.close(force=True)
            elif self.proc.isalive():
                self.proc.terminate(force=True)
        except Exception:
            try:
                if self.proc.isalive():
                    self.proc.terminate(force=True)
            except Exception:
                pass


class ConPTYShellPool:
    """Named persistent PowerShell ConPTY sessions on Windows 11.
    Preserves working directory, environment variables, and venv across calls."""

    def __init__(
        self,
        default_cwd: str | None = None,
        idle_timeout_sec: float = 1800.0,
        max_timeout_sec: float | None = None,
    ) -> None:
        self.default_cwd = default_cwd or str(Path.home())
        self.idle_timeout_sec = max(60.0, float(idle_timeout_sec))
        self.max_timeout_sec = max(5.0, float(SHELL_MAX_TIMEOUT_SEC if max_timeout_sec is None else max_timeout_sec))
        self.pwsh_path = find_pwsh()
        self._sessions: dict[str, PersistentConPTYSession] = {}
        self._session_init_locks: dict[str, asyncio.Lock] = {}
        self._pool_lock = asyncio.Lock()
        self._reaper_task: asyncio.Task[None] | None = None
        self._reclaim_count: int = 0

    def start_reaper(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_task = asyncio.create_task(self._reaper_loop(), name="conpty-idle-reaper")

    async def _reaper_loop(self) -> None:
        interval = min(60.0, max(10.0, self.idle_timeout_sec / 6.0))
        try:
            while True:
                await asyncio.sleep(interval)
                self.reclaim_idle_sessions()
        except asyncio.CancelledError:
            return

    def reclaim_idle_sessions(self) -> int:
        now = time.time()
        reclaimed = 0
        for name, sess in list(self._sessions.items()):
            if sess._lock.locked():
                continue
            alive = sess.proc.isalive()
            if alive and sess.active_token is not None:
                # Never reclaim a live ConPTY session that still has an active foreground command running.
                continue
            if not alive or (now - sess.last_used) >= self.idle_timeout_sec:
                sess.close()
                self._sessions.pop(name, None)
                init_lock = self._session_init_locks.get(name)
                if init_lock is not None and not init_lock.locked():
                    self._session_init_locks.pop(name, None)
                reclaimed += 1
        self._reclaim_count += reclaimed
        return reclaimed

    def status(self) -> dict[str, Any]:
        alive = [name for name, s in self._sessions.items() if s.proc.isalive()]
        busy = [name for name, s in self._sessions.items() if s.proc.isalive() and s.active_token is not None]
        return {
            "active_sessions": len(alive),
            "session_names": alive,
            "busy_sessions": busy,
            "idle_timeout_sec": self.idle_timeout_sec,
            "reclaim_count": self._reclaim_count,
        }

    def resolve_default_interrupt_target(self, preferred_session: str) -> str:
        """Fallback for rotated Mcp-Session-Id headers (e.g. Gemini Web connection pools):
        if interrupt=True targets an idle/missing default__* session while exactly one other
        alive default__* session is busy (e.g. after a timeout), route the Ctrl+C there."""
        if not preferred_session.startswith("default__"):
            return preferred_session
        preferred = self._sessions.get(preferred_session)
        if preferred is not None and preferred.proc.isalive() and (
            preferred._lock.locked() or preferred.active_token is not None
        ):
            return preferred_session
        busy_others = [
            name
            for name, sess in self._sessions.items()
            if name != preferred_session
            and name.startswith("default__")
            and sess.proc.isalive()
            and (sess._lock.locked() or sess.active_token is not None)
        ]
        if len(busy_others) == 1:
            return busy_others[0]
        return preferred_session

    async def _spawn_async(self, name: str, cwd: str | None = None) -> PersistentConPTYSession:
        target_cwd = cwd if cwd and Path(cwd).is_dir() else self.default_cwd
        last_err = "unknown spawn error"
        for attempt in range(1, _SPAWN_MAX_ATTEMPTS + 1):
            # Execute bootstrap via -NoExit -EncodedCommand BEFORE entering interactive mode.
            # This eliminates ConPTY startup stdin races with PSReadLine echo redraws and
            # guarantees PSReadLine is disabled before the first prompt accepts input.
            init_tok = secrets.token_hex(4)
            init_sentinel = f"__LZX_INIT_{init_tok}__"
            init_script = "\n".join(
                [
                    "Remove-Module PSReadLine -ErrorAction SilentlyContinue",
                    "$ProgressPreference = 'SilentlyContinue'",
                    "$env:GIT_PAGER = 'cat'",
                    "$env:PAGER = 'cat'",
                    "$env:SYSTEMD_PAGER = 'cat'",
                    "$env:LESS = '-FRX'",
                    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8",
                    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
                    "$OutputEncoding = [System.Text.Encoding]::UTF8",
                    "function global:prompt { ' ' }",
                    f"Write-Output ('__LZX_INIT_' + '{init_tok}__')",
                ]
            )
            init_ec = base64.b64encode(init_script.encode("utf-16-le")).decode("ascii")
            argv = [self.pwsh_path, "-NoLogo", "-NoProfile", "-NoExit", "-EncodedCommand", init_ec]
            proc = await asyncio.to_thread(PtyProcess.spawn, argv, cwd=target_cwd, dimensions=(40, 512))
            sess = PersistentConPTYSession(name=name, cwd=target_cwd, proc=proc)
            sess.start_reader()

            init_buf = ""
            init_ok = False
            init_deadline = time.perf_counter() + _SPAWN_INIT_TIMEOUT_SEC
            while time.perf_counter() < init_deadline:
                if sess._closed or not proc.isalive():
                    break
                chunk = sess.drain_buffer()
                if chunk:
                    init_buf += chunk
                    if init_sentinel in strip_ansi(init_buf):
                        init_ok = True
                        break
                await asyncio.sleep(0.03)

            if init_ok:
                await asyncio.sleep(0.05)
                sess.drain_buffer()
                self._sessions[name] = sess
                return sess

            alive = proc.isalive()
            sess.close()
            last_err = (
                f"ConPTY session '{name}' did not emit init sentinel within "
                f"{_SPAWN_INIT_TIMEOUT_SEC:.1f}s (attempt {attempt}/{_SPAWN_MAX_ATTEMPTS}, alive={alive})"
            )
            if attempt < _SPAWN_MAX_ATTEMPTS:
                await asyncio.sleep(0.15)

        raise RuntimeError(last_err)

    async def get_or_create(self, name: str, cwd: str | None = None, reset: bool = False) -> PersistentConPTYSession:
        async with self._pool_lock:
            init_lock = self._session_init_locks.setdefault(name, asyncio.Lock())
        async with init_lock:
            existing = self._sessions.get(name)
            if reset and existing is not None:
                existing.close()
                self._sessions.pop(name, None)
                existing = None
            if existing is not None and existing.proc.isalive() and not existing._closed:
                existing.last_used = time.time()
                return existing
            return await self._spawn_async(name, cwd=cwd)

    async def run(
        self,
        command: str,
        *,
        session: str = "default",
        cwd: str | None = None,
        timeout_sec: float = 15.0,
        reset: bool = False,
        interrupt: bool = False,
        close: bool = False,
        raw_stdin: bool = False,
        max_output_chars: int = 16000,
        compact: bool = True,
        on_progress: Callable[[float, float, str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        if close:
            async with self._pool_lock:
                existing = self._sessions.pop(session, None)
                init_lock = self._session_init_locks.get(session)
                if init_lock is not None and not init_lock.locked():
                    self._session_init_locks.pop(session, None)
            if existing is not None:
                existing.close()
                return {"ok": True, "session": session, "closed": True, "was_active": True}
            return {"ok": True, "session": session, "closed": True, "was_active": False}

        if command and not raw_stdin:
            blocked = check_command_safety(command)
            if blocked:
                return {"ok": False, "session": session, "error": blocked}

        call_started_at = time.perf_counter()
        timeout_sec = max(1.0, min(float(timeout_sec), self.max_timeout_sec))
        call_deadline = call_started_at + timeout_sec
        try:
            sess = await self.get_or_create(session, cwd=cwd, reset=reset)
        except Exception as exc:
            return {
                "ok": False,
                "session": session,
                "error": f"Failed to initialize shell session '{session}': {exc}",
            }

        # Lock-free concurrent Ctrl+C: interrupt an in-flight command immediately instead of waiting on sess._lock
        if interrupt and sess._lock.locked():
            t0 = time.perf_counter()
            sess._interrupted_event.set()
            try:
                sess.proc.write("\x03")
            except Exception as exc:
                return {"ok": False, "session": session, "error": f"Failed to send Ctrl+C: {exc}"}
            return {
                "ok": True,
                "session": session,
                "interrupted": True,
                "concurrent": True,
                "cwd": sess.cwd,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        # Fail fast on concurrent new commands targeting the same busy session instead of blocking
        # silently on sess._lock until the remote MCP client drops the connection.
        is_new_command = not interrupt and not raw_stdin and bool(command.strip())
        if is_new_command and sess._lock.locked():
            t_wait = time.perf_counter()
            try:
                await asyncio.wait_for(sess._lock.acquire(), timeout=_CONCURRENT_LOCK_WAIT_SEC)
            except asyncio.TimeoutError:
                return {
                    "ok": False,
                    "session": session,
                    "busy": True,
                    "still_running": True,
                    "cwd": sess.cwd,
                    "elapsed_ms": round((time.perf_counter() - t_wait) * 1000, 1),
                    "error": (
                        f"Session '{session}' is busy executing another command right now. "
                        f"Pass a distinct session name (e.g. session='s2') to run commands in parallel, "
                        f"or call shell_run(command='', session='{session}') to poll / interrupt=True to Ctrl+C."
                    ),
                }
        else:
            await sess._lock.acquire()

        try:
            t0 = time.perf_counter()
            if interrupt:
                sess.proc.write("\x03")
                sess.clear_active()
                await asyncio.sleep(0.25)
                drained_raw = strip_ansi(sess.drain_buffer())
                drained, parsed_cwd = _strip_internal_sentinels(drained_raw)
                if parsed_cwd:
                    sess.cwd = parsed_cwd
                out_text, truncated = truncate_output(drained, max_output_chars)
                return {
                    "ok": True,
                    "session": session,
                    "interrupted": True,
                    "cwd": sess.cwd,
                    "truncated": truncated,
                    "output": out_text,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

            if raw_stdin:
                if sess.active_token is None:
                    return {
                        "ok": False,
                        "session": session,
                        "raw_stdin": True,
                        "running": False,
                        "cwd": sess.cwd,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": (
                            f"No active foreground command in session '{session}' to receive raw_stdin. "
                            f"Call shell_run(command=..., session='{session}') without raw_stdin=True to run PowerShell commands."
                        ),
                    }
                # Write raw stdin directly to an interactive process (python -i, gdb, ssh, y/n prompts)
                sess.proc.write(command + "\r\n")
                wait_window = min(max(1.0, call_deadline - time.perf_counter()), 30.0)
                deadline = time.perf_counter() + wait_window
                raw_delta = ""
                last_data_at: float | None = None
                was_interrupted = False
                while time.perf_counter() < deadline:
                    if sess._closed or not sess.proc.isalive():
                        break
                    if sess._interrupted_event.is_set():
                        sess._interrupted_event.clear()
                        was_interrupted = True
                        break
                    chunk = sess.drain_buffer()
                    if chunk:
                        raw_delta += chunk
                        if sess.active_token:
                            sess.append_active_captured(chunk)
                        last_data_at = time.perf_counter()

                        if sess.active_token and sess.active_end_re and sess.active_start_marker:
                            after_start = sess.get_active_after_start()
                            m = _search_end_marker(after_start, sess.active_end_re)
                            if m:
                                raw_body = strip_ansi(raw_delta)
                                m_delta = sess.active_end_re.search(raw_body)
                                if m_delta:
                                    raw_body = raw_body[:m_delta.start()]
                                raw_body = _strip_raw_stdin_echo(raw_body.strip(), command)
                                out_text, truncated = truncate_output(raw_body, max_output_chars)
                                exit_code = int(m.group(1)) if m.group(1) else 0
                                cmd_elapsed_ms = round(float(int(m.group(2))), 1)
                                new_cwd = m.group(3).replace("\n", "").strip()
                                sess.cwd = new_cwd
                                sess.last_used = time.time()
                                sess.clear_active()
                                return {
                                    "ok": exit_code == 0,
                                    "session": session,
                                    "raw_stdin": True,
                                    "running": False,
                                    "exit_code": exit_code,
                                    "cwd": new_cwd,
                                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                                    "command_elapsed_ms": cmd_elapsed_ms,
                                    "truncated": truncated,
                                    "output": out_text,
                                }
                    elif last_data_at is not None and (time.perf_counter() - last_data_at) >= 0.3:
                        break
                    await asyncio.sleep(0.03)

                sess.last_used = time.time()
                if was_interrupted:
                    await asyncio.sleep(0.20)
                    trailing = sess.drain_buffer()
                    if trailing:
                        raw_delta += trailing
                        if sess.active_token:
                            sess.append_active_captured(trailing)
                    int_clean_raw = strip_ansi(raw_delta)
                    if sess.active_end_re:
                        m_int_delta = sess.active_end_re.search(int_clean_raw)
                        if m_int_delta:
                            int_clean_raw = int_clean_raw[:m_int_delta.start()]
                    int_stripped, parsed_cwd = _strip_internal_sentinels(int_clean_raw)
                    if parsed_cwd:
                        sess.cwd = parsed_cwd
                    int_clean = _strip_raw_stdin_echo(int_stripped.strip(), command)
                    out_text_int, truncated_int = truncate_output(int_clean, max_output_chars)
                    sess.clear_active()
                    return {
                        "ok": False,
                        "session": session,
                        "raw_stdin": True,
                        "interrupted": True,
                        "running": False,
                        "cwd": sess.cwd,
                        "truncated": truncated_int,
                        "output": out_text_int,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                clean_delta = _strip_raw_stdin_echo(strip_ansi(raw_delta).strip(), command)
                out_text, truncated = truncate_output(clean_delta, max_output_chars)
                if sess._closed or not sess.proc.isalive():
                    sess.clear_active()
                    return {
                        "ok": False,
                        "session": session,
                        "raw_stdin": True,
                        "running": False,
                        "exited": True,
                        "cwd": sess.cwd,
                        "truncated": truncated,
                        "output": out_text,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "hint": f"Shell session '{session}' exited or was closed during execution. Next call will automatically spawn a fresh session.",
                    }
                return {
                    "ok": True,
                    "session": session,
                    "raw_stdin": True,
                    "running": True,
                    "cwd": sess.cwd,
                    "truncated": truncated,
                    "output": out_text,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

            if not command.strip():
                # Poll pending background output and detect completion of active timed-out command
                poll_wait = min(max(1.0, call_deadline - time.perf_counter()), 5.0)
                poll_deadline = time.perf_counter() + poll_wait
                if sess.active_token and sess.active_end_re and sess.active_start_marker:
                    first_check = True
                    while True:
                        if sess._closed or not sess.proc.isalive():
                            break
                        if sess._interrupted_event.is_set():
                            await asyncio.sleep(0.20)
                            trailing = sess.drain_buffer()
                            if trailing:
                                sess.append_active_captured(trailing)
                            after_int = sess.get_active_after_start()
                            m_int = sess.active_end_re.search(after_int)
                            if m_int:
                                after_int = after_int[:m_int.start()]
                            partial_int_raw, parsed_cwd = _strip_internal_sentinels(
                                after_int[sess.active_polled_clean_offset:]
                            )
                            if parsed_cwd:
                                sess.cwd = parsed_cwd
                            partial_int, truncated_int = truncate_output(partial_int_raw.strip(), max_output_chars)
                            sess._interrupted_event.clear()
                            sess.clear_active()
                            sess.last_used = time.time()
                            return {
                                "ok": False,
                                "session": session,
                                "interrupted": True,
                                "running": False,
                                "cwd": sess.cwd,
                                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                                "truncated": truncated_int,
                                "output": partial_int,
                            }
                        chunk = sess.drain_buffer()
                        if chunk:
                            sess.append_active_captured(chunk)
                        if chunk or first_check:
                            first_check = False
                            after_start = sess.get_active_after_start()
                            m = _search_end_marker(after_start, sess.active_end_re)
                            if m:
                                raw_body = after_start[:m.start()].rstrip("\n")
                                if sess.active_compact:
                                    body, truncated, compacted = compact_command_output(
                                        sess.active_command, raw_body, max_output_chars
                                    )
                                else:
                                    body, truncated = truncate_output(raw_body, max_output_chars)
                                    compacted = False
                                polled_offset = sess.active_polled_clean_offset
                                delta_text: str | None = None
                                if polled_offset > 0:
                                    delta_raw = raw_body[polled_offset:].strip()
                                    delta_text, _ = truncate_output(delta_raw, max_output_chars)
                                exit_code = int(m.group(1)) if m.group(1) else 0
                                cmd_elapsed_ms = round(float(int(m.group(2))), 1)
                                new_cwd = m.group(3).replace("\n", "").strip()
                                sess.cwd = new_cwd
                                sess.last_used = time.time()
                                sess.clear_active()
                                res: dict[str, Any] = {
                                    "ok": exit_code == 0,
                                    "session": session,
                                    "running": False,
                                    "incremental": False,
                                    "exit_code": exit_code,
                                    "cwd": new_cwd,
                                    "elapsed_ms": cmd_elapsed_ms,
                                    "truncated": truncated,
                                    "output": body,
                                }
                                if delta_text is not None:
                                    res["delta_output"] = delta_text
                                if compacted:
                                    res["compacted"] = True
                                return res
                        if time.perf_counter() >= poll_deadline:
                            break
                        await asyncio.sleep(0.03)

                    after_s = sess.get_active_after_start()
                    partial_raw = after_s[sess.active_polled_clean_offset:].strip()
                    sess.active_polled_clean_offset = len(after_s)
                    if sess.active_compact:
                        out_text, truncated, poll_compacted = compact_command_output(
                            sess.active_command, partial_raw, max_output_chars
                        )
                    else:
                        out_text, truncated = truncate_output(partial_raw, max_output_chars)
                        poll_compacted = False
                    if sess._closed or not sess.proc.isalive():
                        sess.clear_active()
                        return {
                            "ok": False,
                            "session": session,
                            "running": False,
                            "exited": True,
                            "incremental": True,
                            "cwd": sess.cwd,
                            "truncated": truncated,
                            "output": out_text,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                            "hint": f"Shell session '{session}' exited or was closed during execution. Next call will automatically spawn a fresh session.",
                        }
                    poll_res: dict[str, Any] = {
                        "ok": True,
                        "session": session,
                        "running": True,
                        "incremental": True,
                        "cwd": sess.cwd,
                        "truncated": truncated,
                        "output": out_text,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                    if poll_compacted:
                        poll_res["compacted"] = True
                    return poll_res

                pre_pending = strip_ansi(sess.drain_buffer())
                await asyncio.sleep(min(timeout_sec, 1.0))
                more = strip_ansi(sess.drain_buffer())
                out_text, truncated = truncate_output((pre_pending + more).strip(), max_output_chars)
                return {
                    "ok": True,
                    "session": session,
                    "running": False,
                    "cwd": sess.cwd,
                    "truncated": truncated,
                    "output": out_text,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

            if sess.active_token and sess.proc.isalive():
                return {
                    "ok": False,
                    "session": session,
                    "busy": True,
                    "still_running": True,
                    "cwd": sess.cwd,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "error": (
                        f"Session '{session}' still has an active command running. "
                        f"Call shell_run(command='', session='{session}') to poll, "
                        f"raw_stdin=True to send input, interrupt=True to Ctrl+C, or reset=True to restart."
                    ),
                }

            sess.clear_active()
            sess._interrupted_event.clear()
            sess.drain_buffer()

            token = secrets.token_hex(6)
            start_marker = f"__LZX_START_{token}__"
            end_marker = f"__LZX_END_{token}__"
            eol_marker = f"__LZX_EOL_{token}__"

            user_b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
            wrapper_lines = [
                "$global:LASTEXITCODE = 0",
                "$__lzx_rc = 1",
                f"Write-Output ('__LZX_START_' + '{token}__')",
                "$__lzx_sw = [Diagnostics.Stopwatch]::StartNew()",
                "try {",
            ]
            if cwd:
                escaped_cwd = cwd.replace("'", "''")
                wrapper_lines.append(f"  Set-Location -LiteralPath '{escaped_cwd}' -ErrorAction Stop")
            wrapper_lines.extend(
                [
                    f"  . ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{user_b64}'))))",
                    "  $__lzx_ok = $?",
                    "  $__lzx_rc = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } elseif ($__lzx_ok) { 0 } else { 1 }",
                    "} catch {",
                    "  [Console]::Error.WriteLine($_.ToString())",
                    "  $__lzx_rc = 1",
                    "} finally {",
                    "  $__lzx_sw.Stop()",
                    f"  Write-Output (('__LZX_END_' + '{token}__:') + $__lzx_rc + ':' + $__lzx_sw.ElapsedMilliseconds + ':' + (Get-Location).Path + (':__LZX_EOL_' + '{token}__'))",
                    "}",
                ]
            )
            outer_b64 = base64.b64encode("\n".join(wrapper_lines).encode("utf-8")).decode("ascii")
            full_line = (
                f". ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{outer_b64}'))))\r\n"
            )

            sess.proc.write(full_line)

            # Enforce total wall-clock budget (including cold ConPTY spawn / lock wait)
            # while guaranteeing at least 1.0s of command execution window.
            exec_remaining = max(1.0, call_deadline - time.perf_counter())
            deadline = time.perf_counter() + exec_remaining
            end_re = re.compile(
                rf"{re.escape(end_marker)}:(-?\d*):(\d+):(.*?):{re.escape(eol_marker)}",
                re.DOTALL,
            )
            sess.active_token = token
            sess.active_start_marker = start_marker
            sess.active_end_re = end_re
            sess.active_command = command
            sess.active_started_at = t0
            sess.active_compact = compact

            last_progress_at = t0 + 3.0  # first progress heartbeat after 3s, then every 2s
            while time.perf_counter() < deadline:
                if sess._closed or not sess.proc.isalive():
                    break
                if on_progress is not None:
                    now_p = time.perf_counter()
                    if now_p >= last_progress_at:
                        elapsed_s = round(now_p - t0, 1)
                        try:
                            await on_progress(
                                min(elapsed_s, timeout_sec),
                                timeout_sec,
                                f"Running in session '{session}' ({elapsed_s:.0f}s / {timeout_sec:.0f}s)...",
                            )
                        except Exception:
                            pass
                        last_progress_at = now_p + 2.0
                if sess._interrupted_event.is_set():
                    await asyncio.sleep(0.20)
                    trailing = sess.drain_buffer()
                    if trailing:
                        sess.append_active_captured(trailing)
                    after_int = sess.get_active_after_start()
                    m_int = end_re.search(after_int)
                    if m_int:
                        parsed_end_cwd = m_int.group(3).replace("\n", "").strip()
                        if parsed_end_cwd:
                            sess.cwd = parsed_end_cwd
                        after_int = after_int[:m_int.start()]
                    after_int_clean, parsed_cwd = _strip_internal_sentinels(after_int)
                    if parsed_cwd:
                        sess.cwd = parsed_cwd
                    partial_int, truncated_int = truncate_output(after_int_clean.strip(), max_output_chars)
                    sess._interrupted_event.clear()
                    sess.clear_active()
                    sess.last_used = time.time()
                    return {
                        "ok": False,
                        "session": session,
                        "interrupted": True,
                        "running": False,
                        "cwd": sess.cwd,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "truncated": truncated_int,
                        "output": partial_int,
                    }
                chunk = sess.drain_buffer()
                if chunk:
                    sess.append_active_captured(chunk)
                    if sess.active_start_found:
                        after_start = sess.get_active_after_start()
                        m = _search_end_marker(after_start, end_re)
                        if m:
                            raw_body = after_start[:m.start()].rstrip("\n")
                            if compact:
                                body, truncated, compacted = compact_command_output(command, raw_body, max_output_chars)
                            else:
                                body, truncated = truncate_output(raw_body, max_output_chars)
                                compacted = False
                            exit_code = int(m.group(1)) if m.group(1) else 0
                            cmd_elapsed_ms = round(float(int(m.group(2))), 1)
                            new_cwd = m.group(3).replace("\n", "").strip()
                            sess.cwd = new_cwd
                            sess.last_used = time.time()
                            sess.clear_active()
                            res: dict[str, Any] = {
                                "ok": exit_code == 0,
                                "session": session,
                                "exit_code": exit_code,
                                "cwd": new_cwd,
                                "elapsed_ms": cmd_elapsed_ms,
                                "truncated": truncated,
                                "output": body,
                            }
                            if compacted:
                                res["compacted"] = True
                            return res
                await asyncio.sleep(0.03)

            after_start_final = sess.get_active_after_start()
            partial_raw = after_start_final.strip()
            if compact:
                partial, truncated, timeout_compacted = compact_command_output(command, partial_raw, max_output_chars)
            else:
                partial, truncated = truncate_output(partial_raw, max_output_chars)
                timeout_compacted = False
            if sess._closed or not sess.proc.isalive():
                sess.clear_active()
                return {
                    "ok": False,
                    "session": session,
                    "timed_out": False,
                    "exited": True,
                    "still_running": False,
                    "cwd": sess.cwd,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "truncated": truncated,
                    "output": partial,
                    "hint": f"Shell session '{session}' exited or was closed during execution. Next call will automatically spawn a fresh session.",
                }
            sess.active_polled_clean_offset = len(after_start_final)
            timeout_res: dict[str, Any] = {
                "ok": False,
                "session": session,
                "timed_out": True,
                "still_running": sess.proc.isalive(),
                "cwd": sess.cwd,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "truncated": truncated,
                "output": partial,
                "hint": (
                    f"Command exceeded {timeout_sec}s and remains alive in session '{session}'. "
                    f"Call shell_run(command='', session='{session}') to poll, "
                    f"raw_stdin=True to send input, interrupt=True to Ctrl+C without losing cwd/venv, "
                    f"or reset=True to restart."
                ),
            }
            if timeout_compacted:
                timeout_res["compacted"] = True
            return timeout_res
        finally:
            sess._lock.release()

    def close_all(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            self._reaper_task = None
        for s in list(self._sessions.values()):
            s.close()
        self._sessions.clear()


def spawn_detached_command(
    command: str,
    *,
    cwd: str | None = None,
    log_path: str | None = None,
) -> dict[str, Any]:
    """Launch a PowerShell command as a fully detached background OS process that survives
    ConPTY GC, MCP session expiration, and even gateway restarts (via CREATE_BREAKAWAY_FROM_JOB)."""
    if not command or not command.strip():
        return {"ok": False, "detached": True, "error": "detach=True requires a non-empty command."}

    if cwd:
        cwd_path = Path(cwd)
        if not cwd_path.is_dir():
            return {"ok": False, "detached": True, "error": f"Working directory does not exist: {cwd}"}
        target_cwd = str(cwd_path)
    else:
        target_cwd = str(Path.home())

    if log_path:
        target_log = Path(log_path)
        if not target_log.is_absolute():
            target_log = Path(target_cwd) / target_log
    else:
        detached_dir = PROJECT_ROOT / "logs" / "detached"
        ts_tag = time.strftime("%Y%m%d-%H%M%S")
        target_log = detached_dir / f"detached-{ts_tag}-{secrets.token_hex(3)}.log"

    target_log.parent.mkdir(parents=True, exist_ok=True)

    user_b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
    bootstrap = "\n".join(
        [
            "$ProgressPreference = 'SilentlyContinue'",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "$OutputEncoding = [System.Text.Encoding]::UTF8",
            f". ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{user_b64}'))))",
        ]
    )
    pwsh_path = find_pwsh()
    argv = [pwsh_path, "-NoLogo", "-NoProfile", "-Command", bootstrap]

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    create_breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)

    breakaway_ok = False
    log_f = open(target_log, "ab")
    try:
        if sys.platform == "win32":
            flags_breakaway = create_no_window | create_new_group | create_breakaway
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=target_cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    creationflags=flags_breakaway,
                    close_fds=True,
                )
                breakaway_ok = True
            except PermissionError:
                proc = subprocess.Popen(
                    argv,
                    cwd=target_cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    creationflags=create_no_window | create_new_group,
                    close_fds=True,
                )
        else:
            proc = subprocess.Popen(
                argv,
                cwd=target_cwd,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
            breakaway_ok = True
    finally:
        log_f.close()

    pid = proc.pid
    # Fire-and-forget detached process: release parent-side Popen handle cleanly without ResourceWarning.
    try:
        if sys.platform == "win32" and getattr(proc, "_handle", None):
            proc._handle.Close()
        proc._child_created = False
    except Exception:
        pass

    return {
        "ok": True,
        "detached": True,
        "pid": pid,
        "cwd": target_cwd,
        "log_path": str(target_log),
        "job_breakaway": breakaway_ok,
        "hint": (
            f"Detached background process started (PID {pid}). "
            f"Use read_file(path='{target_log}', start_line=-50) to inspect logs, "
            f"or Stop-Process -Id {pid} to stop it."
        ),
    }
