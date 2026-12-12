from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import TextContent
from pydantic import PrivateAttr

log = logging.getLogger("lzx-remote-mcp.serena")

_SERENA_SESSION_RE = re.compile(
    r"(?:session\s+id\s+is\s+`([^`]+)`|<session>.*?`([A-Za-z0-9_-]{4,64})`.*?</session>)",
    re.IGNORECASE | re.DOTALL,
)


class LazySerenaManager:
    """Lazy-starts the Serena MCP stdio subprocess on first actual tool call,
    and automatically shuts it down (reclaiming LSP memory) after idle_timeout_sec."""

    def __init__(
        self,
        *,
        command: str,
        args: list[str],
        env: dict[str, str],
        cache_path: Path,
        idle_timeout_sec: float = 900.0,
    ) -> None:
        self.command = command
        self.args = args
        self.env = env
        self.cache_path = cache_path
        self.idle_timeout_sec = max(5.0, float(idle_timeout_sec))

        self._lock = asyncio.Lock()
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self._reaper_task: asyncio.Task[None] | None = None
        self._last_used: float = 0.0
        self._in_flight: int = 0
        self._start_count: int = 0
        self._reclaim_count: int = 0
        self._call_count: int = 0
        self._cached_tool_count: int = 0
        self._session_id: str | None = None
        self._session_param_tools: set[str] = set()

    def load_cached_schemas(self) -> list[dict[str, Any]]:
        if not self.cache_path.exists():
            return []
        data = json.loads(self.cache_path.read_text(encoding="utf-8-sig"))
        tools = list(data.get("tools", []))
        self._cached_tool_count = len(tools)
        self._session_param_tools = {
            t["name"]
            for t in tools
            if "session" in ((t.get("input_schema") or t.get("inputSchema") or {}).get("properties") or {})
        }
        return tools

    @property
    def is_running(self) -> bool:
        return self._client is not None

    def status(self) -> dict[str, Any]:
        idle_sec = round(time.monotonic() - self._last_used, 1) if self.is_running and self._last_used > 0 else None
        return {
            "running": self.is_running,
            "idle_timeout_sec": self.idle_timeout_sec,
            "idle_seconds": idle_sec,
            "in_flight": self._in_flight,
            "start_count": self._start_count,
            "reclaim_count": self._reclaim_count,
            "call_count": self._call_count,
            "cached_tools": self._cached_tool_count,
            "session_ready": bool(self._session_id),
        }

    async def _bootstrap_session_locked(self, client: Client) -> None:
        try:
            res = await client.call_tool("initial_instructions", {}, raise_on_error=False)
            text = "\n".join(getattr(b, "text", "") for b in (getattr(res, "content", None) or []))
            m = _SERENA_SESSION_RE.search(text)
            if m:
                sid = m.group(1) or m.group(2)
                self._session_id = sid
                log.info("Auto-bootstrapped Serena session id: %s", sid)
            else:
                log.warning("Serena initial_instructions succeeded but no session id matched")
        except Exception as exc:
            log.warning("Failed to auto-bootstrap Serena session id: %s", exc)

    async def _ensure_started_locked(self) -> Client:
        if self._client is not None:
            return self._client
        t0 = time.perf_counter()
        log.info("Lazy-starting Serena MCP subprocess (idle timeout=%.0fs)...", self.idle_timeout_sec)
        stack = AsyncExitStack()
        try:
            transport = StdioTransport(
                command=self.command,
                args=self.args,
                env=self.env,
                keep_alive=True,
            )
            client = Client(transport)
            await stack.enter_async_context(client)
        except Exception:
            await stack.aclose()
            raise

        self._stack = stack
        self._client = client
        self._session_id = None
        self._last_used = time.monotonic()
        self._start_count += 1
        await self._bootstrap_session_locked(client)
        log.info("Serena MCP subprocess ready in %.0fms (start #%d)", (time.perf_counter() - t0) * 1000, self._start_count)
        self._ensure_reaper()
        return client

    def _ensure_reaper(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_task = asyncio.create_task(self._reaper_loop(), name="serena-idle-reaper")

    async def _reaper_loop(self) -> None:
        check_interval = min(30.0, max(1.0, self.idle_timeout_sec / 4.0))
        try:
            while True:
                await asyncio.sleep(check_interval)
                async with self._lock:
                    if self._client is None:
                        return
                    if self._in_flight > 0:
                        continue
                    idle_for = time.monotonic() - self._last_used
                    if idle_for >= self.idle_timeout_sec:
                        log.info("Serena idle for %.1fs (>= %.0fs), reclaiming subprocess...", idle_for, self.idle_timeout_sec)
                        await self._shutdown_locked(reclaimed=True)
                        return
        except asyncio.CancelledError:
            return

    async def _shutdown_locked(self, *, reclaimed: bool = False) -> None:
        stack = self._stack
        self._stack = None
        self._client = None
        self._session_id = None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception as exc:
                log.warning("Error closing Serena subprocess cleanly: %s", exc)
        if reclaimed:
            self._reclaim_count += 1
            log.info("Serena subprocess reclaimed (total reclaims=%d)", self._reclaim_count)

    async def shutdown(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
        async with self._lock:
            await self._shutdown_locked(reclaimed=False)

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        for attempt in range(2):
            async with self._lock:
                client = await self._ensure_started_locked()
                effective_args = dict(arguments or {})
                if (
                    tool_name in self._session_param_tools
                    and not effective_args.get("session")
                    and self._session_id
                ):
                    effective_args["session"] = self._session_id
                self._in_flight += 1
                self._last_used = time.monotonic()
            try:
                result = await client.call_tool(tool_name, effective_args, raise_on_error=False)
                self._call_count += 1
                self._last_used = time.monotonic()
                content = list(getattr(result, "content", None) or [])
                if not content:
                    content = [TextContent(type="text", text="")]
                return ToolResult(
                    content=content,
                    structured_content=getattr(result, "structured_content", None),
                    is_error=bool(getattr(result, "is_error", False)),
                )
            except Exception as exc:
                if attempt == 0:
                    log.warning("Serena call '%s' failed (%s); resetting subprocess and retrying once...", tool_name, exc)
                    async with self._lock:
                        if self._client is client:
                            await self._shutdown_locked(reclaimed=False)
                    continue
                raise
            finally:
                async with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                    self._last_used = time.monotonic()
        return ToolResult(content=[TextContent(type="text", text="Serena call failed")], is_error=True)


class LazySerenaTool(Tool):
    """Schema-backed proxy Tool that never spawns Serena during list_tools/search,
    and delegates actual execution to LazySerenaManager."""

    _manager: LazySerenaManager = PrivateAttr()
    _upstream_name: str = PrivateAttr()

    def __init__(self, *, manager: LazySerenaManager, upstream_name: str, **data: Any) -> None:
        super().__init__(**data)
        self._manager = manager
        self._upstream_name = upstream_name

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await self._manager.call_tool(self._upstream_name, arguments)


def build_lazy_serena_server(manager: LazySerenaManager) -> FastMCP:
    schemas = manager.load_cached_schemas()
    sub = FastMCP(name="serena")
    for item in schemas:
        name = item["name"]
        params = copy.deepcopy(item.get("input_schema") or item.get("inputSchema") or {"type": "object", "properties": {}})
        # Allow callers to omit `session` since LazySerenaManager auto-injects the bootstrapped session id.
        if isinstance(params.get("required"), list) and "session" in params["required"]:
            params["required"] = [r for r in params["required"] if r != "session"]
        props = params.get("properties")
        if isinstance(props, dict) and isinstance(props.get("session"), dict):
            desc = props["session"].get("description", "")
            if "auto-injected" not in desc:
                props["session"]["description"] = (desc + " (Optional: auto-injected by gateway if omitted.)").strip()
        tool = LazySerenaTool(
            manager=manager,
            upstream_name=name,
            name=name,
            description=item.get("description", ""),
            parameters=params,
        )
        sub.add_tool(tool)
    return sub
