from __future__ import annotations

import asyncio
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

from fastmcp import Client, FastMCP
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
from .core_tools import READ_ONLY_ANNOTATIONS, get_core_tools_stats, register_core_tools
from .image_middleware import ImageOptimizationMiddleware, ImagePipeline
from .lazy_serena import LazySerenaManager, build_lazy_serena_server
from .oauth_provider import PersistentNonRotatingOAuthProvider
from .shell_pool import ConPTYShellPool
from .win_job import bind_current_process_to_kill_on_close_job

_LOG_DIR = PROJECT_ROOT / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
_log_handlers: list[logging.Handler] = [
    RotatingFileHandler(
        _LOG_DIR / "gateway.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
]
if sys.stderr is not None:
    _log_handlers.append(logging.StreamHandler())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("lzx-remote-mcp")

SUBTOOL_CALL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)

_STEP_REF_RE = re.compile(
    r"\$(?:steps\[(-?\d+)\]|prev)\.(text|json|int|num)((?:\.[A-Za-z_][A-Za-z0-9_-]*|\[-?\d+\])*)"
)
_PATH_TOKEN_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[(-?\d+)\]")
_FIRST_INT_RE = re.compile(r"-?\d+")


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

        def _repl(m: re.Match[str]) -> str:
            val = _eval_step_ref(m, step_outputs)
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        return _STEP_REF_RE.sub(_repl, obj)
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


class _GatewayActivityMiddleware(Middleware):
    """Tracks gateway-wide tool activity (for CUA conditional keepalive) and lightweight per-tool metrics."""

    def __init__(self, on_activity: Any, tool_counts: dict[str, int], error_counter: list[int]) -> None:
        self._on_activity = on_activity
        self._tool_counts = tool_counts
        self._error_counter = error_counter

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        self._on_activity()
        name = str(getattr(context.message, "name", "") or "unknown")
        self._tool_counts[name] = self._tool_counts.get(name, 0) + 1
        try:
            result = await call_next(context)
            if isinstance(result, ToolResult) and getattr(result, "is_error", False):
                self._error_counter[0] += 1
            return result
        except Exception:
            self._error_counter[0] += 1
            raise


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
    cua_warmed = False
    cua_warmup_ms: float | None = None
    cua_last_active_at: float = 0.0
    gateway_started_at: float = time.monotonic()
    last_gateway_activity_at: float = gateway_started_at
    tool_call_counts: dict[str, int] = {}
    tool_error_counter: list[int] = [0]
    cua_warmup_task: asyncio.Task[None] | None = None
    cua_keepalive_task: asyncio.Task[None] | None = None

    def _touch_gateway_activity() -> None:
        nonlocal last_gateway_activity_at
        last_gateway_activity_at = time.monotonic()

    @asynccontextmanager
    async def gateway_lifespan(_server: FastMCP):
        nonlocal cua_warmup_task, cua_keepalive_task
        shell_pool.start_reaper()
        if cua_mounted:
            async def _warmup_cua() -> None:
                nonlocal cua_warmed, cua_warmup_ms, cua_last_active_at
                try:
                    await asyncio.sleep(3.0)
                    t_w = time.perf_counter()
                    # Call desktop_list_windows (read-only) to fully warm both the Node MCP wrapper
                    # and the underlying @oai/sky native binary so first user call is <200ms.
                    await sub_hub.call_tool("desktop_list_windows", {})
                    cua_warmed = True
                    cua_warmup_ms = round((time.perf_counter() - t_w) * 1000, 1)
                    cua_last_active_at = time.monotonic()
                    log.info("codex-cua full silent warmup completed in %.1f ms", cua_warmup_ms)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    log.warning("codex-cua silent warmup skipped: %s", exc)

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

            cua_warmup_task = asyncio.create_task(_warmup_cua(), name="codex-cua-warmup")
            cua_keepalive_task = asyncio.create_task(_keepalive_cua(), name="codex-cua-keepalive")
        try:
            yield
        finally:
            log.info("Shutting down LZX Remote MCP Gateway resources...")
            if cua_warmup_task is not None and not cua_warmup_task.done():
                cua_warmup_task.cancel()
            if cua_keepalive_task is not None and not cua_keepalive_task.done():
                cua_keepalive_task.cancel()
            shell_pool.close_all()
            if serena_manager is not None:
                await serena_manager.shutdown()
            await image_pipeline.aclose()

    mcp = FastMCP(
        name="lzx-remote-mcp",
        instructions=(
            "LZX self-hosted Windows 11 Remote MCP Gateway (8 tools). "
            "Use direct tools for everyday work: "
            "shell_run (persistent ConPTY, clean multi-line PowerShell, accurate Stopwatch elapsed_ms, clean timeout polling, raw_stdin=True interactive REPL, close=True session release, RTK-style compact output for tests/installs/git diff/builds), "
            "read_file (line pagination, >1MB streaming, start_line<0 reverse tail, outline=True <5ms AST/regex/Markdown skeleton for .py/.ts/.js/.go/.rs/.ps1/.c/.cpp/.md, paths=[...] batch read, recursive directory tree with git context & .secrets skip, and paginated .pdf/.docx/.xlsx including '#Sheet!A1:D50' ranges), "
            "write_or_edit_file (atomic os.replace writes & CRLF-safe append, LF/CRLF & BOM preservation, indent-adaptive whitespace-tolerant fallback, CAS warning / strict_cas, mode='undo' rollback, unified diff + zero-disk syntax verify), "
            "search_files (rg/fd/Python with unified ignore_case, context_lines=0..10, dynamic max-count, glob, include_hidden, literal, auto-excluding .git/__pycache__/node_modules/.venv/.secrets), and "
            "read_image_fast (direct WebP + 10-min HTTPS short URL for files, 'clipboard', or 'screen' with optional crop=[x,y,w,h] & all_screens). "
            "Use search, get_schema, and call_subtool (supports single tool_name or multi-step local pipeline via steps=[{tool_name, arguments}] with $steps[i].text / $steps[i].json.a.b[0] / $prev.json.xxx variable passing) "
            "to invoke allowlisted Edge browser (browser_*, including browser_codex_user_tabs + browser_codex_claim_tab), desktop CUA (desktop_*), and lazy Serena LSP (serena_*, session auto-injected) tools."
        ),
        auth=oauth_provider,
        middleware=[
            _GatewayActivityMiddleware(_touch_gateway_activity, tool_call_counts, tool_error_counter),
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
    ) -> ToolResult:
        """Invoke an allowlisted subtool (browser_*, desktop_*, or serena_*) using structured JSON arguments,
        OR execute a multi-step local pipeline in a single RTT via steps=[{tool_name, arguments}, ...].
        Pipeline arguments support referencing prior step outputs via $steps[i].text, $steps[i].json.a.b[0],
        $steps[i].int (first integer as int), $steps[i].num (first integer as string, e.g. browser tab_id),
        or $prev.* equivalents (preserving native JSON types when used as a standalone value).
        Use search and get_schema first if unsure of exact names or parameter schemas."""
        nonlocal last_gateway_activity_at, cua_last_active_at
        last_gateway_activity_at = time.monotonic()
        _, tool_map = await get_subtools_cached(refresh=False)

        if steps:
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
                    parsed_json = _try_parse_json(combined_full)
                    if parsed_json is None and getattr(s_res, "structured_content", None) is not None:
                        parsed_json = s_res.structured_content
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
                    if isinstance(parsed_json, dict) and parsed_json and _try_parse_json(combined_full) is None:
                        step_summary["json_keys"] = list(parsed_json.keys())[:12]
                    step_summaries.append(step_summary)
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
    async def healthz(_request: Request) -> JSONResponse:
        now_m = time.monotonic()
        cua_idle = round(now_m - cua_last_active_at, 1) if cua_last_active_at > 0 else None
        return JSONResponse(
            {
                "ok": True,
                "service": "lzx-remote-mcp",
                "public_base_url": PUBLIC_BASE_URL,
                "uptime_sec": round(now_m - gateway_started_at, 1),
                "process_rss_mb": _get_process_rss_mb(),
                "tool_calls_total": sum(tool_call_counts.values()),
                "tool_errors_total": tool_error_counter[0],
                "tool_call_counts": dict(tool_call_counts),
                "core_tools": get_core_tools_stats(),
                "subsystems": mounted_subsystems,
                "cached_subtools": len(subtools_cache_list) if subtools_cache_list is not None else 0,
                "cua_warmed": cua_warmed,
                "cua_warmup_ms": cua_warmup_ms,
                "cua_last_active_sec": cua_idle,
                "conpty": shell_pool.status(),
                "serena": serena_manager.status() if serena_manager else None,
            }
        )

    return mcp


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    bind_current_process_to_kill_on_close_job(logger=log)
    mcp = build_gateway()
    app = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=False,
        session_idle_timeout=1800.0,
    )
    log.info(
        "Starting LZX Remote MCP Gateway on http://%s:%d/mcp (public: %s/mcp, stateful session_idle_timeout=1800s)",
        LISTEN_HOST,
        LISTEN_PORT,
        PUBLIC_BASE_URL,
    )
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()
