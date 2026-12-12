from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import subprocess
import sys
import time
from typing import Any

if sys.platform == "win32":
    # Ensure child console processes (codex-browser, codex-cua, serena, rg, git)
    # never flash or hold visible black console windows when running under pythonw.exe.
    _CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    _CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    _orig_popen_init = subprocess.Popen.__init__

    def _silent_popen_init(self, *args, **kwargs):
        flags = int(kwargs.get("creationflags", 0) or 0)
        if not (flags & _CREATE_NEW_CONSOLE):
            kwargs["creationflags"] = flags | _CREATE_NO_WINDOW
        if sys.stdin is None and kwargs.get("stdin") is None and len(args) < 4:
            kwargs["stdin"] = subprocess.DEVNULL
        return _orig_popen_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _silent_popen_init  # type: ignore[method-assign]

from datetime import datetime, timezone
from urllib.parse import urlparse

from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.transforms import Visibility
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse
import uvicorn

from .config import (
    IMAGE_UPLOAD_BASE_URL,
    LISTEN_HOST,
    LISTEN_PORT,
    OAUTH_DB_FILE,
    PROJECT_ROOT,
    PUBLIC_BASE_URL,
    SERENA_IDLE_TIMEOUT_SEC,
    SERENA_TOOLS_CACHE_FILE,
    find_codex_browser_cmd,
    find_codex_cua_cmd,
    find_serena_cmd,
    load_browser_allowlist,
    load_secrets,
)
from .core_tools import READ_ONLY_ANNOTATIONS, get_core_tools_stats, redact_secrets_text, register_core_tools
from .image_middleware import ImageOptimizationMiddleware, ImagePipeline
from .lazy_serena import LazySerenaManager, build_lazy_serena_server
from .oauth_provider import PersistentNonRotatingOAuthProvider
from .shell_pool import ConPTYShellPool
from .win_job import bind_current_process_to_kill_on_close_job

_LOG_DIR = PROJECT_ROOT / "logs"
UVICORN_KEEP_ALIVE_SEC = 120
log = logging.getLogger("lzx-remote-mcp")


def _configure_logging() -> None:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_handlers: list[logging.Handler] = [
        RotatingFileHandler(
            _LOG_DIR / "gateway.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
    ]
    if sys.stderr is not None:
        log_handlers.append(logging.StreamHandler())

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=log_handlers,
        force=True,
    )

SUBTOOL_CALL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)

_STEP_RE_PREFIX_RE = re.compile(r"\$(?:steps\[(-?\d+)\]|prev)\.re\(")
_STEP_REF_RE = re.compile(
    r"\$(?:steps\[(-?\d+)\]|prev)\.(text|json|int|num)((?:\.[A-Za-z_][A-Za-z0-9_-]*|\[-?\d+\])*)"
)
_PATH_TOKEN_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[(-?\d+)\]")
_FIRST_INT_RE = re.compile(r"-?\d+")


def _eval_step_re_expr(idx_str: str | None, raw_pat: str, full_expr: str, step_outputs: list[dict[str, Any]]) -> str:
    if not step_outputs:
        raise ValueError(f"Cannot resolve '{full_expr}': no previous steps executed yet.")
    idx = int(idx_str) if idx_str is not None else -1
    try:
        entry = step_outputs[idx]
    except IndexError as exc:
        raise ValueError(f"Step reference '{full_expr}' out of range (executed={len(step_outputs)}).") from exc
    pat = raw_pat.strip()
    if len(pat) >= 2 and pat[0] == pat[-1] and pat[0] in ("'", '"'):
        pat = pat[1:-1]
    try:
        m = re.search(pat, entry["text"], re.DOTALL)
    except re.error as exc:
        raise ValueError(f"Invalid regex '{pat}' in '{full_expr}': {exc}") from exc
    if not m:
        raise ValueError(f"Regex '{pat}' did not match step {idx} output.")
    return m.group(1) if m.lastindex and m.lastindex >= 1 else m.group(0)


def _scan_re_close_paren(text: str, start: int) -> int:
    """Find the matching closing ')' for `.re(...)`, respecting quotes, escapes, char classes [...], and nested parens."""
    depth = 1
    in_quote: str | None = None
    in_charclass = False
    i = start
    n = len(text)
    first_non_ws = start
    while first_non_ws < n and text[first_non_ws].isspace():
        first_non_ws += 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        elif in_charclass:
            if ch == "]":
                in_charclass = False
        else:
            if ch in ("'", '"') and i == first_non_ws:
                in_quote = ch
            elif ch == "[":
                in_charclass = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _replace_step_re_refs_with_placeholders(
    text: str, step_outputs: list[dict[str, Any]]
) -> tuple[str, list[tuple[str, str]]]:
    if ".re(" not in text:
        return text, []
    parts: list[str] = []
    placeholders: list[tuple[str, str]] = []
    pos = 0
    for m in _STEP_RE_PREFIX_RE.finditer(text):
        if m.start() < pos:
            continue
        close_idx = _scan_re_close_paren(text, m.end())
        if close_idx == -1:
            raise ValueError(f"Unterminated .re(...) expression starting at '{text[m.start():m.start()+32]}'.")
        parts.append(text[pos : m.start()])
        raw_pat = text[m.end() : close_idx]
        full_expr = text[m.start() : close_idx + 1]
        val = _eval_step_re_expr(m.group(1), raw_pat, full_expr, step_outputs)
        token = f"\x00LZX_RE_PH_{len(placeholders)}\x00"
        placeholders.append((token, val))
        parts.append(token)
        pos = close_idx + 1
    parts.append(text[pos:])
    return "".join(parts), placeholders


def _eval_step_ref(match: re.Match[str], step_outputs: list[dict[str, Any]]) -> Any:
    idx_str, kind, path_expr = match.group(1), match.group(2), match.group(3)
    if not step_outputs:
        raise ValueError(f"Cannot resolve '{match.group(0)}': no previous steps executed yet.")
    idx = int(idx_str) if idx_str is not None else -1
    try:
        entry = step_outputs[idx]
    except IndexError as exc:
        raise ValueError(f"Step reference '{match.group(0)}' out of range (executed={len(step_outputs)}).") from exc

    if kind == "text":
        if path_expr:
            raise ValueError(f"Cannot traverse path '{path_expr}' on .text reference '{match.group(0)}'.")
        return entry["text"]

    if kind in ("int", "num"):
        if path_expr:
            raise ValueError(f"Cannot traverse path '{path_expr}' on .{kind} reference '{match.group(0)}'.")
        m_num = _FIRST_INT_RE.search(entry["text"])
        if not m_num:
            raise ValueError(f"No integer found in step {idx} output for reference '{match.group(0)}'.")
        return int(m_num.group(0)) if kind == "int" else m_num.group(0)

    val = entry.get("json")
    if val is None:
        raise ValueError(f"Step {idx} output is not valid JSON for reference '{match.group(0)}'.")
    for tok in _PATH_TOKEN_RE.finditer(path_expr):
        key_name, arr_idx = tok.group(1), tok.group(2)
        if key_name is not None:
            if not isinstance(val, dict) or key_name not in val:
                raise ValueError(f"Key '{key_name}' not found while resolving '{match.group(0)}'.")
            val = val[key_name]
        else:
            pos = int(arr_idx)
            if not isinstance(val, list):
                raise ValueError(f"Expected list for index [{pos}] while resolving '{match.group(0)}'.")
            try:
                val = val[pos]
            except IndexError as exc:
                raise ValueError(f"Index [{pos}] out of range while resolving '{match.group(0)}'.") from exc
    return val


def _resolve_step_templates(obj: Any, step_outputs: list[dict[str, Any]]) -> Any:
    if isinstance(obj, str):
        full = _STEP_REF_RE.fullmatch(obj)
        if full:
            return _eval_step_ref(full, step_outputs)
        if "$" not in obj:
            return obj

        out, placeholders = _replace_step_re_refs_with_placeholders(obj, step_outputs)

        def _repl(m: re.Match[str]) -> str:
            val = _eval_step_ref(m, step_outputs)
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        out = _STEP_REF_RE.sub(_repl, out)
        for token, val in placeholders:
            out = out.replace(token, val)
        return out
    if isinstance(obj, list):
        return [_resolve_step_templates(x, step_outputs) for x in obj]
    if isinstance(obj, dict):
        return {k: _resolve_step_templates(v, step_outputs) for k, v in obj.items()}
    return obj


def _try_parse_json(text: str) -> Any:
    s = text.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def _get_process_rss_mb() -> float | None:
    if sys.platform != "win32":
        return None
    try:
        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(),
            ctypes.byref(counters),
            counters.cb,
        )
        if ok:
            return round(counters.WorkingSetSize / (1024 * 1024), 1)
    except Exception:
        pass
    return None


_SENSITIVE_ARG_RE = re.compile(r"(?i)(token|secret|passcode|password|auth|cookie|key)")


def _summarize_args(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in list(arguments.items())[:8]:
        ks = str(k)
        if _SENSITIVE_ARG_RE.search(ks):
            out[ks] = "***"
        elif isinstance(v, str):
            redacted_v, _ = redact_secrets_text(v)
            out[ks] = redacted_v if len(redacted_v) <= 80 else redacted_v[:77] + "..."
        elif isinstance(v, (int, float, bool)) or v is None:
            out[ks] = v
        elif isinstance(v, list):
            out[ks] = f"<list:{len(v)}>"
        elif isinstance(v, dict):
            out[ks] = f"<dict:{len(v)}>"
        else:
            out[ks] = type(v).__name__
    return out


def _result_is_logical_error(result: Any) -> bool:
    if not isinstance(result, ToolResult):
        return False
    if getattr(result, "is_error", False):
        return True
    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict) and sc.get("ok") is False:
        return True
    blocks = getattr(result, "content", None) or []
    decoder = json.JSONDecoder()
    for blk in blocks:
        if getattr(blk, "type", "") == "text":
            txt = (getattr(blk, "text", "") or "").lstrip()
            if txt.startswith("{") and ('"ok":false' in txt[:256] or '"ok": false' in txt[:256]):
                try:
                    parsed, _ = decoder.raw_decode(txt)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    return True
    return False


class _OriginGuardASGI:
    """ASGI middleware validating HTTP Origin header against an allowlist to block DNS Rebinding / CSRF."""

    def __init__(self, app: Any, *, allowed_origins: set[str]) -> None:
        self._app = app
        self._allowed = {o.rstrip("/").lower() for o in allowed_origins if o}

    def _is_origin_allowed(self, origin: str) -> bool:
        norm = origin.strip().rstrip("/").lower()
        if not norm:
            return True
        if norm in self._allowed:
            return True
        try:
            parsed = urlparse(norm)
            if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                return True
        except Exception:
            return False
        return False

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = scope.get("headers") or []
            origin_val = ""
            for k, v in headers:
                if k.lower() == b"origin":
                    origin_val = v.decode("latin-1", errors="ignore")
                    break
            if origin_val and not self._is_origin_allowed(origin_val):
                body = json.dumps(
                    {"ok": False, "error": f"Forbidden Origin: {origin_val}"},
                    ensure_ascii=False,
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)


def _create_audit_logger() -> logging.Logger:
    audit_log = logging.getLogger("lzx-remote-mcp.audit")
    audit_log.setLevel(logging.INFO)
    audit_log.propagate = False
    if not audit_log.handlers:
        try:
            logs_dir = PROJECT_ROOT / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            ah = RotatingFileHandler(
                logs_dir / "audit.jsonl",
                maxBytes=10 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            ah.setFormatter(logging.Formatter("%(message)s"))
            audit_log.addHandler(ah)
        except Exception as exc:
            log.warning("Failed to initialize audit.jsonl logger: %s", exc)
    return audit_log


class _GatewayActivityMiddleware(Middleware):
    """Tracks gateway-wide tool activity, accurate logical/exception error rates,
    per-tool latency stats, a bounded 100-entry recent call ring buffer, and optional audit.jsonl persistence."""

    def __init__(
        self,
        on_activity: Any,
        tool_counts: dict[str, int],
        tool_error_counts: dict[str, int],
        tool_latency: dict[str, dict[str, float]],
        error_counter: list[int],
        recent_calls: deque[dict[str, Any]],
        audit_logger: logging.Logger | None = None,
    ) -> None:
        self._on_activity = on_activity
        self._tool_counts = tool_counts
        self._tool_error_counts = tool_error_counts
        self._tool_latency = tool_latency
        self._error_counter = error_counter
        self._recent_calls = recent_calls
        self._audit_logger = audit_logger

    def _record_latency(self, name: str, elapsed_ms: float) -> None:
        stat = self._tool_latency.get(name)
        if stat is None:
            self._tool_latency[name] = {"count": 1.0, "total_ms": elapsed_ms, "max_ms": elapsed_ms}
        else:
            stat["count"] += 1.0
            stat["total_ms"] += elapsed_ms
            if elapsed_ms > stat["max_ms"]:
                stat["max_ms"] = elapsed_ms

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        self._on_activity()
        name = str(getattr(context.message, "name", "") or "unknown")
        args_preview = _summarize_args(getattr(context.message, "arguments", None))
        self._tool_counts[name] = self._tool_counts.get(name, 0) + 1
        t0 = time.perf_counter()
        ok = True
        try:
            result = await call_next(context)
            if _result_is_logical_error(result):
                ok = False
                self._error_counter[0] += 1
                self._tool_error_counts[name] = self._tool_error_counts.get(name, 0) + 1
            return result
        except Exception:
            ok = False
            self._error_counter[0] += 1
            self._tool_error_counts[name] = self._tool_error_counts.get(name, 0) + 1
            raise
        finally:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            self._record_latency(name, elapsed_ms)
            entry = {
                "ts": round(time.time(), 1),
                "ts_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tool": name,
                "ok": ok,
                "elapsed_ms": elapsed_ms,
                "args": args_preview,
            }
            self._recent_calls.append(entry)
            if self._audit_logger is not None:
                try:
                    self._audit_logger.info(json.dumps(entry, ensure_ascii=False))
                except Exception:
                    pass


def build_gateway() -> FastMCP:
    secrets = load_secrets()

    oauth_provider = PersistentNonRotatingOAuthProvider(
        base_url=PUBLIC_BASE_URL,
        db_path=OAUTH_DB_FILE,
        admin_passcode=secrets.admin_passcode,
    )

    image_pipeline = ImagePipeline(
        public_base_url=PUBLIC_BASE_URL,
        upload_base_url=IMAGE_UPLOAD_BASE_URL,
        upload_token=secrets.img_upload_token,
    )
    shell_pool = ConPTYShellPool()

    serena_manager: LazySerenaManager | None = None
    serena_spec = find_serena_cmd()
    if serena_spec and SERENA_TOOLS_CACHE_FILE.exists():
        cmd, args, env = serena_spec
        serena_manager = LazySerenaManager(
            command=cmd,
            args=args,
            env=env,
            cache_path=SERENA_TOOLS_CACHE_FILE,
            idle_timeout_sec=SERENA_IDLE_TIMEOUT_SEC,
        )

    cua_mounted = False
    browser_mounted = False
    cua_warmed = False
    cua_warmup_ms: float | None = None
    browser_warmed = False
    browser_warmup_ms: float | None = None
    cua_last_active_at: float = 0.0
    gateway_started_at: float = time.monotonic()
    last_gateway_activity_at: float = gateway_started_at
    tool_call_counts: dict[str, int] = {}
    tool_error_counts: dict[str, int] = {}
    tool_latency_stats: dict[str, dict[str, float]] = {}
    tool_error_counter: list[int] = [0]
    recent_tool_calls: deque[dict[str, Any]] = deque(maxlen=100)
    subsystems_warmup_task: asyncio.Task[None] | None = None
    cua_keepalive_task: asyncio.Task[None] | None = None
    cua_rewarm_task: asyncio.Task[None] | None = None

    async def _rewarm_cua_background() -> None:
        nonlocal cua_last_active_at
        try:
            t_r = time.perf_counter()
            await sub_hub.call_tool("desktop_list_windows", {})
            cua_last_active_at = time.monotonic()
            log.info("codex-cua wakeup re-warmup completed in %.1f ms", (time.perf_counter() - t_r) * 1000)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.debug("codex-cua wakeup re-warmup skipped: %s", exc)

    def _touch_gateway_activity() -> None:
        nonlocal last_gateway_activity_at, cua_rewarm_task
        now_m = time.monotonic()
        last_gateway_activity_at = now_m
        if (
            cua_mounted
            and cua_warmed
            and cua_last_active_at > 0
            and (now_m - cua_last_active_at) > 480.0
            and (cua_rewarm_task is None or cua_rewarm_task.done())
        ):
            try:
                loop = asyncio.get_running_loop()
                cua_rewarm_task = loop.create_task(_rewarm_cua_background(), name="codex-cua-wakeup-rewarm")
            except RuntimeError:
                pass

    @asynccontextmanager
    async def gateway_lifespan(_server: FastMCP):
        nonlocal subsystems_warmup_task, cua_keepalive_task
        shell_pool.start_reaper()
        if cua_mounted or browser_mounted:
            async def _warmup_one_cua() -> None:
                nonlocal cua_warmed, cua_warmup_ms, cua_last_active_at
                try:
                    t_w = time.perf_counter()
                    await sub_hub.call_tool("desktop_list_windows", {})
                    cua_warmed = True
                    cua_warmup_ms = round((time.perf_counter() - t_w) * 1000, 1)
                    cua_last_active_at = time.monotonic()
                    log.info("codex-cua full silent warmup completed in %.1f ms", cua_warmup_ms)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    log.warning("codex-cua silent warmup skipped: %s", exc)

            async def _warmup_one_browser() -> None:
                nonlocal browser_warmed, browser_warmup_ms
                try:
                    t_b = time.perf_counter()
                    await sub_hub.call_tool("browser_codex_doctor", {})
                    browser_warmed = True
                    browser_warmup_ms = round((time.perf_counter() - t_b) * 1000, 1)
                    log.info("codex-browser silent warmup completed in %.1f ms", browser_warmup_ms)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    log.warning("codex-browser silent warmup skipped: %s", exc)

            async def _warmup_subsystems() -> None:
                try:
                    await asyncio.sleep(2.5)
                    tasks = []
                    if cua_mounted:
                        tasks.append(_warmup_one_cua())
                    if browser_mounted:
                        tasks.append(_warmup_one_browser())
                    if tasks:
                        await asyncio.gather(*tasks)
                except asyncio.CancelledError:
                    return

            subsystems_warmup_task = asyncio.create_task(_warmup_subsystems(), name="subsystems-warmup")

        if cua_mounted:
            async def _keepalive_cua() -> None:
                nonlocal cua_last_active_at
                try:
                    while True:
                        await asyncio.sleep(480.0)
                        now_m = time.monotonic()
                        # Only keep CUA warm if gateway had user activity within last 30 min
                        if (now_m - last_gateway_activity_at) > 1800.0:
                            continue
                        if cua_last_active_at > 0 and (now_m - cua_last_active_at) < 420.0:
                            continue
                        try:
                            await sub_hub.call_tool("desktop_list_windows", {})
                            cua_last_active_at = time.monotonic()
                        except Exception as exc:
                            log.debug("codex-cua conditional keepalive skipped: %s", exc)
                except asyncio.CancelledError:
                    return

            cua_keepalive_task = asyncio.create_task(_keepalive_cua(), name="codex-cua-keepalive")
        try:
            yield
        finally:
            log.info("Shutting down LZX Remote MCP Gateway resources...")
            if subsystems_warmup_task is not None and not subsystems_warmup_task.done():
                subsystems_warmup_task.cancel()
            if cua_keepalive_task is not None and not cua_keepalive_task.done():
                cua_keepalive_task.cancel()
            if cua_rewarm_task is not None and not cua_rewarm_task.done():
                cua_rewarm_task.cancel()
            shell_pool.close_all()
            if serena_manager is not None:
                await serena_manager.shutdown()
            await image_pipeline.aclose()

    mcp = FastMCP(
        name="lzx-remote-mcp",
        instructions=(
            "LZX self-hosted Windows 11 Remote MCP Gateway (8 tools). "
            "Use direct tools for everyday work: "
            "shell_run (persistent ConPTY, clean multi-line PowerShell, accurate Stopwatch elapsed_ms, clean timeout polling, zero-false-timeout concurrent interrupt=True, raw_stdin=True interactive REPL, close=True session release, RTK-style compact output for tests/installs/git diff/builds), "
            "read_file (line pagination, >1MB streaming, start_line<0 reverse tail, outline=True <5ms AST/regex/Markdown skeleton for .py/.ts/.js/.go/.rs/.ps1/.c/.cpp/.md, paths=[...] concurrent batch read with water-filling budget redistribution, recursive directory tree with git context & .secrets skip, and paginated .pdf/.docx/.xlsx including '#Sheet!A1:D50' ranges), "
            "write_or_edit_file (atomic os.replace writes & CRLF-safe append, mode='mkdir'/'move', native .xlsx/#Sheet!A1:C5 range write, LF/CRLF & BOM preservation, indent-adaptive whitespace-tolerant fallback, CAS warning / strict_cas, mode='undo' rollback, unified diff + zero-disk syntax verify including PowerShell .ps1 AST), "
            "search_files (rg/fd/Python with unified ignore_case, context_lines=0..10, dynamic max-count, glob, include_hidden, literal, auto-excluding .git/__pycache__/node_modules/.venv/.secrets), and "
            "read_image_fast (direct WebP + 10-min HTTPS short URL for files, 'clipboard', or 'screen' with optional crop=[x,y,w,h] & all_screens). "
            "Use search, get_schema, and call_subtool (supports single tool_name or multi-step local pipeline via steps=[{tool_name, arguments}] or {'sleep_ms': N} with $steps[i].text / $steps[i].json.a.b[0] / $steps[i].re(pattern) / $prev.* variable passing) "
            "to invoke allowlisted Edge browser (browser_*, including browser_codex_user_tabs + browser_codex_claim_tab), desktop CUA (desktop_*), and lazy Serena LSP (serena_*, session auto-injected) tools."
        ),
        auth=oauth_provider,
        middleware=[
            _GatewayActivityMiddleware(
                _touch_gateway_activity,
                tool_call_counts,
                tool_error_counts,
                tool_latency_stats,
                tool_error_counter,
                recent_tool_calls,
                audit_logger=_create_audit_logger(),
            ),
            ImageOptimizationMiddleware(image_pipeline),
        ],
        lifespan=gateway_lifespan,
    )

    # 1. High-frequency direct tools (5 tools, zero discovery overhead)
    register_core_tools(mcp, shell_pool=shell_pool, image_pipeline=image_pipeline)

    # 2. Internal subsystem hub (browser 16 + desktop CUA 14 + lazy Serena 23 = 53 structured subtools)
    sub_hub = FastMCP(name="lzx-subsystems")
    mounted_subsystems: list[str] = []

    browser_spec = find_codex_browser_cmd()
    if browser_spec:
        cmd, args, env = browser_spec
        allowed_tools, _ = load_browser_allowlist()
        browser_proxy = create_proxy(
            Client(StdioTransport(command=cmd, args=args, env=env, keep_alive=True)),
            name="codex-browser",
        )
        browser_proxy.add_transform(Visibility(False, components={"tool"}, match_all=True))
        browser_proxy.add_transform(Visibility(True, names=set(allowed_tools), components={"tool"}))
        sub_hub.mount(browser_proxy, namespace="browser")
        browser_mounted = True
        mounted_subsystems.append(f"codex-browser({len(allowed_tools)} allowlisted)")
        log.info("Mounted codex-browser into subsystem hub (%d allowlisted tools)", len(allowed_tools))
    else:
        log.warning("codex-browser-bridge.exe not found; skipping browser mount")

    cua_spec = find_codex_cua_cmd()
    if cua_spec:
        cmd, args, env = cua_spec
        cua_proxy = create_proxy(
            Client(StdioTransport(command=cmd, args=args, env=env, keep_alive=True)),
            name="codex-cua",
        )
        sub_hub.mount(cua_proxy, namespace="desktop")
        cua_mounted = True
        mounted_subsystems.append("codex-cua(14)")
        log.info("Mounted codex-cua into subsystem hub")
    else:
        log.warning("codex-cua not found; skipping desktop CUA mount")

    if serena_manager is not None:
        serena_sub = build_lazy_serena_server(serena_manager)
        sub_hub.mount(serena_sub, namespace="serena")
        mounted_subsystems.append(
            f"serena({serena_manager.status()['cached_tools']} lazy, idle={int(SERENA_IDLE_TIMEOUT_SEC)}s)"
        )
        log.info(
            "Mounted lazy Serena into subsystem hub (%d cached tools, idle reclaim=%ds)",
            serena_manager.status()["cached_tools"],
            int(SERENA_IDLE_TIMEOUT_SEC),
        )
    else:
        log.warning("Serena binary or schema cache not found; skipping Serena mount")

    # 3. Declarative discovery & dispatch meta-tools (3 tools -> total 8 exposed tools, zero arbitrary-code-exec trigger)
    subtools_lock = asyncio.Lock()
    subtools_cache_list: list[Any] | None = None
    subtools_cache_map: dict[str, Any] = {}

    async def get_subtools_cached(*, refresh: bool = False) -> tuple[list[Any], dict[str, Any]]:
        nonlocal subtools_cache_list, subtools_cache_map
        if not refresh and subtools_cache_list is not None:
            return subtools_cache_list, subtools_cache_map
        async with subtools_lock:
            if not refresh and subtools_cache_list is not None:
                return subtools_cache_list, subtools_cache_map
            fetched = list(await sub_hub.list_tools())
            subtools_cache_list = fetched
            subtools_cache_map = {t.name: t for t in fetched}
            log.info("Cached %d subtool metadata entries in memory (refresh=%s)", len(fetched), refresh)
            return subtools_cache_list, subtools_cache_map

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search(query: str = "", limit: int = 20, refresh: bool = False) -> dict[str, Any]:
        """Search available allowlisted subtools across Edge browser (browser_*), Windows desktop CUA (desktop_*),
        and Serena LSP semantic code tools (serena_*). Pass an empty query to browse top tools, or refresh=True to reload subtool cache."""
        limit = max(1, min(int(limit), 60))
        all_tools, _ = await get_subtools_cached(refresh=refresh)
        terms = [t.lower() for t in query.strip().split() if t.strip()]
        scored: list[tuple[int, Any]] = []
        for t in all_tools:
            name_l = t.name.lower()
            desc_l = (t.description or "").lower()
            if not terms:
                scored.append((1, t))
                continue
            score = 0
            for term in terms:
                if term in name_l:
                    score += 3
                elif term in desc_l:
                    score += 1
            if score > 0:
                scored.append((score, t))
        scored.sort(key=lambda x: (-x[0], x[1].name))
        items = [
            {
                "name": t.name,
                "summary": (t.description or "").splitlines()[0][:180] if t.description else "",
            }
            for _, t in scored[:limit]
        ]
        return {
            "ok": True,
            "total_subtools": len(all_tools),
            "matched": len(scored),
            "results": items,
        }

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def get_schema(tool_name: str, refresh: bool = False) -> dict[str, Any]:
        """Get the full description and JSON input schema for a specific allowlisted subtool before calling call_subtool."""
        all_tools, tool_map = await get_subtools_cached(refresh=refresh)
        t = tool_map.get(tool_name)
        if t is not None:
            return {
                "ok": True,
                "name": t.name,
                "description": t.description or "",
                "parameters": t.parameters,
            }
        suggestions = [x.name for x in all_tools if tool_name.lower() in x.name.lower()][:8]
        return {
            "ok": False,
            "error": f"Unknown subtool '{tool_name}'. Call search() to find valid names.",
            "suggestions": suggestions,
        }

    @mcp.tool(annotations=SUBTOOL_CALL_ANNOTATIONS)
    async def call_subtool(
        tool_name: str = "",
        arguments: dict[str, Any] | None = None,
        steps: list[dict[str, Any]] | None = None,
        stop_on_error: bool = True,
        ctx: Context | None = None,
    ) -> ToolResult:
        """Invoke an allowlisted subtool (browser_*, desktop_*, or serena_*) using structured JSON arguments,
        OR execute a multi-step local pipeline in a single RTT via steps=[{tool_name, arguments}, ...]
        (also supports {"sleep_ms": N} wait steps, 1..10000ms).
        Pipeline arguments support referencing prior step outputs via $steps[i].text, $steps[i].json.a.b[0],
        $steps[i].re(pattern) (regex capture extraction), $steps[i].int (first integer as int),
        $steps[i].num (first integer as string, e.g. browser tab_id), or $prev.* equivalents
        (preserving native JSON types when used as a standalone value).
        Use search and get_schema first if unsure of exact names or parameter schemas."""
        nonlocal last_gateway_activity_at, cua_last_active_at
        last_gateway_activity_at = time.monotonic()
        _, tool_map = await get_subtools_cached(refresh=False)

        if steps is not None:
            if len(steps) == 0:
                return ToolResult(
                    content=[TextContent(type="text", text="Pipeline 'steps' must be a non-empty list.")],
                    is_error=True,
                )
            if len(steps) > 15:
                return ToolResult(
                    content=[TextContent(type="text", text="Pipeline exceeds maximum 15 steps.")],
                    is_error=True,
                )
            t_all = time.perf_counter()
            step_summaries: list[dict[str, Any]] = []
            step_outputs: list[dict[str, Any]] = []
            extra_blocks: list[Any] = []
            any_error = False
            success_count = 0

            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    any_error = True
                    step_outputs.append({"text": "", "json": None})
                    step_summaries.append(
                        {
                            "step": idx + 1,
                            "tool_name": "",
                            "ok": False,
                            "error": f"Step {idx + 1} must be a JSON object (got {type(step).__name__}).",
                        }
                    )
                    if stop_on_error:
                        break
                    continue
                if "sleep_ms" in step and not (step.get("tool_name") or step.get("name")):
                    t_step = time.perf_counter()
                    try:
                        raw_sleep = step["sleep_ms"]
                        if isinstance(raw_sleep, bool) or raw_sleep is None:
                            raise ValueError("sleep_ms must be an integer between 1 and 10000.")
                        sleep_ms = max(1, min(int(raw_sleep), 10000))
                    except (ValueError, TypeError) as exc:
                        any_error = True
                        step_outputs.append({"text": "", "json": None})
                        step_summaries.append(
                            {
                                "step": idx + 1,
                                "tool_name": "sleep",
                                "ok": False,
                                "elapsed_ms": round((time.perf_counter() - t_step) * 1000, 1),
                                "error": f"Invalid sleep_ms value: {exc}",
                            }
                        )
                        if stop_on_error:
                            break
                        continue
                    await asyncio.sleep(sleep_ms / 1000.0)
                    step_outputs.append({"text": f"slept {sleep_ms}ms", "json": {"slept_ms": sleep_ms}})
                    step_summaries.append(
                        {
                            "step": idx + 1,
                            "tool_name": "sleep",
                            "ok": True,
                            "elapsed_ms": round((time.perf_counter() - t_step) * 1000, 1),
                            "output": f"slept {sleep_ms}ms",
                        }
                    )
                    success_count += 1
                    if ctx is not None:
                        try:
                            await ctx.report_progress(
                                progress=idx + 1,
                                total=len(steps),
                                message=f"Step {idx + 1}/{len(steps)}: sleep({sleep_ms}ms)",
                            )
                        except Exception:
                            pass
                    continue

                s_name = str(step.get("tool_name") or step.get("name") or "").strip()
                raw_args = step.get("arguments") or {}
                if not s_name or s_name not in tool_map:
                    any_error = True
                    step_outputs.append({"text": "", "json": None})
                    step_summaries.append(
                        {
                            "step": idx + 1,
                            "tool_name": s_name,
                            "ok": False,
                            "error": f"Unknown subtool '{s_name}'.",
                        }
                    )
                    if stop_on_error:
                        break
                    continue

                t_step = time.perf_counter()
                try:
                    s_args = _resolve_step_templates(raw_args, step_outputs)
                    s_res = await sub_hub.call_tool(s_name, s_args)
                    if s_name.startswith("desktop_"):
                        cua_last_active_at = time.monotonic()
                    s_is_err = bool(getattr(s_res, "is_error", False))
                    texts: list[str] = []
                    for blk in getattr(s_res, "content", None) or []:
                        if getattr(blk, "type", "") == "text":
                            texts.append(getattr(blk, "text", ""))
                        else:
                            extra_blocks.append(blk)
                    combined_full = "\n".join(texts)
                    text_parsed_json = _try_parse_json(combined_full)
                    parsed_json = text_parsed_json
                    if parsed_json is None and getattr(s_res, "structured_content", None) is not None:
                        parsed_json = s_res.structured_content
                    if not s_is_err and isinstance(parsed_json, dict) and parsed_json.get("ok") is False:
                        s_is_err = True
                    step_outputs.append({"text": combined_full, "json": parsed_json})

                    combined = combined_full
                    if len(combined) > 6000:
                        combined = combined[:5800] + f"\n... [truncated {len(combined) - 5800} chars]"
                    step_summary: dict[str, Any] = {
                        "step": idx + 1,
                        "tool_name": s_name,
                        "ok": not s_is_err,
                        "elapsed_ms": round((time.perf_counter() - t_step) * 1000, 1),
                        "output": combined,
                    }
                    if isinstance(parsed_json, dict) and parsed_json and text_parsed_json is None:
                        step_summary["json_keys"] = list(parsed_json.keys())[:12]
                    step_summaries.append(step_summary)
                    if ctx is not None:
                        try:
                            await ctx.report_progress(
                                progress=idx + 1,
                                total=len(steps),
                                message=f"Step {idx + 1}/{len(steps)}: {s_name}",
                            )
                        except Exception:
                            pass
                    if s_is_err:
                        any_error = True
                        if stop_on_error:
                            break
                    else:
                        success_count += 1
                except Exception as exc:
                    any_error = True
                    step_outputs.append({"text": "", "json": None})
                    step_summaries.append(
                        {
                            "step": idx + 1,
                            "tool_name": s_name,
                            "ok": False,
                            "elapsed_ms": round((time.perf_counter() - t_step) * 1000, 1),
                            "error": str(exc),
                        }
                    )
                    if stop_on_error:
                        break

            payload = {
                "ok": not any_error,
                "mode": "pipeline",
                "steps_total": len(steps),
                "steps_executed": len(step_summaries),
                "steps_succeeded": success_count,
                "elapsed_ms": round((time.perf_counter() - t_all) * 1000, 1),
                "results": step_summaries,
            }
            content_blocks: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
            content_blocks.extend(extra_blocks)
            should_mark_error = (stop_on_error and any_error) or (any_error and success_count == 0)
            return ToolResult(content=content_blocks, is_error=should_mark_error)

        if not tool_name or tool_name not in tool_map:
            return ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=f"Unknown subtool '{tool_name}'. Call search() to discover valid allowlisted subtools, or pass steps=[...].",
                    )
                ],
                is_error=True,
            )
        if tool_name.startswith("desktop_"):
            cua_last_active_at = time.monotonic()
        return await sub_hub.call_tool(tool_name, arguments or {})

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        now_m = time.monotonic()
        cua_idle = round(now_m - cua_last_active_at, 1) if cua_last_active_at > 0 else None
        latency_summary = {
            name: {
                "avg": round(st["total_ms"] / st["count"], 1) if st["count"] > 0 else 0.0,
                "max": round(st["max_ms"], 1),
            }
            for name, st in tool_latency_stats.items()
        }
        payload: dict[str, Any] = {
            "ok": True,
            "service": "lzx-remote-mcp",
            "public_base_url": PUBLIC_BASE_URL,
            "uptime_sec": round(now_m - gateway_started_at, 1),
            "process_rss_mb": _get_process_rss_mb(),
            "tool_calls_total": sum(tool_call_counts.values()),
            "tool_errors_total": tool_error_counter[0],
            "tool_call_counts": dict(tool_call_counts),
            "tool_error_counts": dict(tool_error_counts),
            "tool_latency_ms": latency_summary,
            "core_tools": get_core_tools_stats(),
            "subsystems": mounted_subsystems,
            "cached_subtools": len(subtools_cache_list) if subtools_cache_list is not None else 0,
            "cua_warmed": cua_warmed,
            "cua_warmup_ms": cua_warmup_ms,
            "cua_last_active_sec": cua_idle,
            "browser_warmed": browser_warmed,
            "browser_warmup_ms": browser_warmup_ms,
            "conpty": shell_pool.status(),
            "serena": serena_manager.status() if serena_manager else None,
        }
        if request.query_params.get("detail", "").lower() in ("1", "true", "yes"):
            peer_host = request.client.host if request.client else ""
            is_local_direct = (
                peer_host in ("127.0.0.1", "::1", "localhost")
                and not request.headers.get("x-forwarded-for")
            )
            authed_bearer = False
            if not is_local_direct:
                auth_hdr = request.headers.get("authorization", "")
                if auth_hdr.lower().startswith("bearer "):
                    tok = auth_hdr[7:].strip()
                    if tok:
                        authed_bearer = (await oauth_provider.load_access_token(tok)) is not None
            if is_local_direct or authed_bearer:
                payload["recent_calls"] = list(recent_tool_calls)[-50:]
            else:
                payload["detail_restricted"] = True
        return JSONResponse(payload)

    return mcp


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    _configure_logging()
    bind_current_process_to_kill_on_close_job(logger=log)
    mcp = build_gateway()
    app = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=False,
        session_idle_timeout=1800.0,
    )
    log.info(
        "Starting LZX Remote MCP Gateway on http://%s:%d/mcp (public: %s/mcp, stateful session_idle_timeout=1800s, keepalive=%ds)",
        LISTEN_HOST,
        LISTEN_PORT,
        PUBLIC_BASE_URL,
        UVICORN_KEEP_ALIVE_SEC,
    )
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        timeout_keep_alive=UVICORN_KEEP_ALIVE_SEC,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()
