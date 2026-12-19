from __future__ import annotations

import asyncio
from collections import deque
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastmcp.tools import ToolResult
from mcp.types import TextContent

from gateway.core_tools import (
    _redistribute_batch_budget,
    _run_quick_verify,
    _write_xlsx_range,
    _read_rich_document,
)
from gateway.oauth_provider import PersistentNonRotatingOAuthProvider
from gateway.server import (
    _GatewayActivityMiddleware,
    _resolve_step_templates,
    _result_is_logical_error,
    _summarize_args,
)
from gateway.shell_pool import ConPTYShellPool, PersistentConPTYSession


class TestV8CoreAndServer(unittest.IsolatedAsyncioTestCase):
    def test_redistribute_batch_budget_water_filling(self) -> None:
        results = [
            {"ok": True, "path": "short.txt", "content": "A" * 200, "truncated": False},
            {"ok": True, "path": "big.txt", "content": "B" * 3000, "truncated": False},
        ]
        _redistribute_batch_budget(results, total_budget=2000)
        self.assertEqual(len(results[0]["content"]), 200)
        self.assertFalse(results[0]["truncated"])
        # Big file should receive ~1800 chars (not rigid 1000)
        self.assertGreater(len(results[1]["content"]), 1500)
        self.assertTrue(results[1]["truncated"])

    def test_step_re_template_extraction(self) -> None:
        outputs = [
            {"text": "bridge v2.1.1 created tab_id=987654 on 2026-12-12", "json": None},
        ]
        resolved = _resolve_step_templates(
            {"tab": "$prev.re(tab_id=(\\d+))", "label": "id=$steps[0].re('tab_id=(\\d+)')"},
            outputs,
        )
        self.assertEqual(resolved["tab"], "987654")
        self.assertEqual(resolved["label"], "id=987654")

    async def test_activity_middleware_counts_logical_errors_and_masks_args(self) -> None:
        counts: dict[str, int] = {}
        err_counts: dict[str, int] = {}
        latency: dict[str, dict[str, float]] = {}
        err_total = [0]
        recent: deque = deque(maxlen=100)
        mw = _GatewayActivityMiddleware(lambda: None, counts, err_counts, latency, err_total, recent)

        ctx = SimpleNamespace(
            message=SimpleNamespace(
                name="read_file",
                arguments={"path": "foo.bin", "api_token": "super_secret_123"},
            )
        )

        async def fake_next(_ctx):
            return ToolResult(content=[TextContent(type="text", text=json.dumps({"ok": False, "error": "binary"}))])

        await mw.on_call_tool(ctx, fake_next)
        self.assertEqual(counts["read_file"], 1)
        self.assertEqual(err_total[0], 1)
        self.assertEqual(err_counts["read_file"], 1)
        self.assertEqual(len(recent), 1)
        self.assertFalse(recent[0]["ok"])
        self.assertEqual(recent[0]["args"]["api_token"], "***")
        self.assertTrue(_result_is_logical_error(ToolResult(content=[TextContent(type="text", text='{"ok": false}')])))

    def test_oauth_client_ip_anti_spoof(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lzx_v8_oauth_") as td:
            prov = PersistentNonRotatingOAuthProvider(
                base_url="https://lzx-mcp-hk.duckdns.org",
                db_path=Path(td) / "oauth.db",
                admin_passcode="test_pass",
            )
            # Spoofed leftmost X-Forwarded-For behind trusted loopback proxy (Caddy appends real IP on right)
            req_proxy = SimpleNamespace(
                client=SimpleNamespace(host="127.0.0.1"),
                headers={"x-forwarded-for": "1.2.3.4, 203.0.113.99"},
            )
            self.assertEqual(prov._client_ip(req_proxy), "203.0.113.99")

            # Direct non-loopback peer must ignore X-Forwarded-For completely
            req_direct = SimpleNamespace(
                client=SimpleNamespace(host="198.51.100.7"),
                headers={"x-forwarded-for": "1.2.3.4"},
            )
            self.assertEqual(prov._client_ip(req_direct), "198.51.100.7")

    def test_xlsx_range_write_and_read_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lzx_v8_xlsx_") as td:
            xp = Path(td) / "demo.xlsx"
            res = _write_xlsx_range(
                xp,
                json.dumps([["Metric", "Value"], ["Latency", 42]]),
                sheet_spec="Bench!B2:C3",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["cells_written"], 4)
            rd = _read_rich_document(xp, 4000, sheet_spec="Bench!B2:C3")
            self.assertTrue(rd["ok"], rd)
            self.assertIn("Latency | 42", rd["content"])

    async def test_ps1_ast_quick_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lzx_v8_ps1_") as td:
            good = Path(td) / "good.ps1"
            good.write_text("function Test-Ok { Write-Output 'hi' }\n", encoding="utf-8")
            r_good = await _run_quick_verify(good)
            self.assertEqual(r_good.get("syntax"), "powershell AST OK")

            bad = Path(td) / "bad.ps1"
            bad.write_text("function Test-Bad { if ($true { }\n", encoding="utf-8")
            r_bad = await _run_quick_verify(bad)
            self.assertIn("syntax_error", r_bad)

    def test_shell_dual_buffer_clean_offset_trim(self) -> None:
        class DummyProc:
            def isalive(self) -> bool:
                return True

            def terminate(self, force: bool = True) -> None:
                pass

        sess = PersistentConPTYSession(name="trim_test", cwd=".", proc=DummyProc())  # type: ignore[arg-type]
        sess.active_start_marker = "__START__"
        sess.append_active_captured("\x1b[32mnoise\x1b[0m\n__START__\nhello ")
        self.assertTrue(sess.active_start_found)
        self.assertEqual(sess.get_active_after_start(), "hello ")
        # Split ANSI sequence across two chunks
        sess.append_active_captured("\x1b[31")
        sess.append_active_captured("mworld\x1b[0m")
        self.assertEqual(sess.get_active_after_start(), "hello world")

    async def test_concurrent_interrupt_exits_immediately(self) -> None:
        pool = ConPTYShellPool()
        try:
            async def run_long():
                return await pool.run("Start-Sleep -Seconds 20", session="ut_v8_int", timeout_sec=15.0)

            task = asyncio.create_task(run_long())
            await asyncio.sleep(1.2)
            r_int = await pool.run("", session="ut_v8_int", interrupt=True)
            self.assertTrue(r_int["ok"])
            res = await asyncio.wait_for(task, timeout=4.0)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("interrupted") is True)
            self.assertFalse(res.get("timed_out", False))
        finally:
            await pool.run("", session="ut_v8_int", close=True)
            pool.close_all()

    async def test_interrupt_strips_internal_sentinels_and_silences_progress(self) -> None:
        from gateway.shell_pool import _strip_internal_sentinels

        sample = (
            "__LZX_START_deadbeef__\n"
            "after_sleep\n"
            "__LZX_END_92a567834084__:0:30032:D:\\projects\\lzx-remote-mcp:__LZX_EOL_92a567834084__\n"
        )
        cleaned, parsed_cwd = _strip_internal_sentinels(sample)
        self.assertEqual(cleaned, "after_sleep")
        self.assertEqual(parsed_cwd, r"D:\projects\lzx-remote-mcp")

        pool = ConPTYShellPool()
        try:
            r_pref = await pool.run("Write-Output $ProgressPreference", session="ut_v8_sent", timeout_sec=10.0)
            self.assertTrue(r_pref["ok"])
            self.assertEqual(r_pref["output"].strip(), "SilentlyContinue")

            r_to = await pool.run("Start-Sleep -Seconds 2; Write-Output 'done_before_int'", session="ut_v8_sent", timeout_sec=1.0)
            self.assertTrue(r_to.get("timed_out"))
            await asyncio.sleep(1.5)
            r_int = await pool.run("", session="ut_v8_sent", interrupt=True)
            self.assertTrue(r_int["ok"])
            self.assertNotIn("__LZX_END_", r_int.get("output", ""))
            self.assertNotIn("__LZX_EOL_", r_int.get("output", ""))
        finally:
            await pool.run("", session="ut_v8_sent", close=True)
            pool.close_all()

    def test_server_keepalive_and_no_import_time_file_handler(self) -> None:
        import logging
        from logging.handlers import RotatingFileHandler
        import gateway.server as srv

        self.assertGreaterEqual(srv.UVICORN_KEEP_ALIVE_SEC, 120)
        root_handlers = logging.getLogger().handlers
        gw_log_handlers = [
            h for h in root_handlers
            if isinstance(h, RotatingFileHandler) and str(getattr(h, "baseFilename", "")).endswith("gateway.log")
        ]
        self.assertEqual(gw_log_handlers, [], "Importing gateway.server must not attach RotatingFileHandler to gateway.log")

    async def test_audit_polish_five_fixes(self) -> None:
        import inspect
        import json
        from fastmcp import FastMCP
        import gateway.server as srv
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline

        # 1. call_subtool docstring documents sleep_ms and .re(pattern)
        src = inspect.getsource(srv.build_gateway)
        self.assertIn('{"sleep_ms": N}', src)
        self.assertIn("$steps[i].re(pattern)", src)

        # 2 & 4 & 5. Timeout hint, polling completion incremental=False + delta_output, raw_stdin elapsed_ms split
        pool = ConPTYShellPool()
        try:
            r_to = await pool.run(
                "Write-Output 'part_a'; Start-Sleep -Milliseconds 2200; Write-Output 'part_b'",
                session="ut_v8_polish",
                timeout_sec=1.0,
            )
            self.assertTrue(r_to.get("timed_out"))
            self.assertIn("interrupt=True", r_to.get("hint", ""))
            self.assertIn("raw_stdin=True", r_to.get("hint", ""))

            await asyncio.sleep(2.5)
            r_done = await pool.run("", session="ut_v8_polish", timeout_sec=5.0)
            self.assertTrue(r_done["ok"])
            self.assertFalse(r_done["running"])
            self.assertIs(r_done.get("incremental"), False)
            self.assertIn("part_a", r_done["output"])
            self.assertIn("part_b", r_done["output"])
            self.assertIn("part_b", r_done.get("delta_output", ""))
            self.assertNotIn("part_a", r_done.get("delta_output", ""))

            # 5. raw_stdin exit() elapsed_ms reflects step latency, command_elapsed_ms reflects total process duration
            r_repl_start = await pool.run("python -i -q", session="ut_v8_polish_repl", timeout_sec=1.5)
            self.assertTrue(r_repl_start.get("timed_out"))
            await asyncio.sleep(1.5)
            r_repl_exit = await pool.run("exit()", session="ut_v8_polish_repl", raw_stdin=True, timeout_sec=5.0)
            self.assertTrue(r_repl_exit["ok"])
            self.assertFalse(r_repl_exit["running"])
            self.assertIn("command_elapsed_ms", r_repl_exit)
            self.assertGreaterEqual(float(r_repl_exit["command_elapsed_ms"]), 2500.0)
            self.assertLess(float(r_repl_exit["elapsed_ms"]), float(r_repl_exit["command_elapsed_ms"]))
        finally:
            await pool.run("", session="ut_v8_polish", close=True)
            await pool.run("", session="ut_v8_polish_repl", close=True)
            pool.close_all()

        # 3. Newly created text & xlsx files support mode='undo' (deletes newly created file cleanly)
        mcp = FastMCP("ut_polish_undo")
        dummy_pool = ConPTYShellPool()
        dummy_pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="")
        register_core_tools(mcp, shell_pool=dummy_pool, image_pipeline=dummy_pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_undo_new_") as td:
                f_txt = Path(td) / "brand_new.txt"
                r_w = await mcp.call_tool("write_or_edit_file", {"path": str(f_txt), "mode": "write", "content": "hello\n", "verify": False})
                self.assertTrue(json.loads(r_w.content[0].text)["ok"])
                self.assertTrue(f_txt.exists())

                r_u = await mcp.call_tool("write_or_edit_file", {"path": str(f_txt), "mode": "undo", "verify": False})
                d_u = json.loads(r_u.content[0].text)
                self.assertTrue(d_u["ok"])
                self.assertTrue(d_u.get("deleted_new_file"))
                self.assertFalse(f_txt.exists())

                f_xlsx = Path(td) / "brand_new.xlsx"
                r_xw = await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": f"{f_xlsx}#S1!A1:B1", "mode": "write", "content": '[["A", 1]]', "verify": False},
                )
                self.assertTrue(json.loads(r_xw.content[0].text)["ok"])
                self.assertTrue(f_xlsx.exists())

                r_xu = await mcp.call_tool("write_or_edit_file", {"path": str(f_xlsx), "mode": "undo", "verify": False})
                d_xu = json.loads(r_xu.content[0].text)
                self.assertTrue(d_xu["ok"])
                self.assertTrue(d_xu.get("deleted_new_file"))
                self.assertFalse(f_xlsx.exists())
        finally:
            await dummy_pipe.aclose()
            dummy_pool.close_all()

    async def test_audit_search_and_move_fixes(self) -> None:
        from fastmcp import FastMCP
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        mcp = FastMCP("ut_search_move_fixes")
        dummy_pool = ConPTYShellPool()
        dummy_pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="")
        register_core_tools(mcp, shell_pool=dummy_pool, image_pipeline=dummy_pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_search_move_") as td:
                root = Path(td)
                (root / "a.py").write_text("line1\n--max-count=10\nline3\n", encoding="utf-8")
                (root / "b.py").write_text("alpha\nbeta\n", encoding="utf-8")

                # 1. rg handles leading-dash pattern with '--' separator
                r_dash = await mcp.call_tool(
                    "search_files",
                    {"root": str(root), "pattern": "--max-count", "mode": "content", "literal": True},
                )
                d_dash = json.loads(r_dash.content[0].text)
                self.assertTrue(d_dash["ok"], d_dash)
                self.assertEqual(d_dash["count"], 1)

                # 2. rg context_lines counts true match lines separately from line_count
                r_ctx = await mcp.call_tool(
                    "search_files",
                    {"root": str(root), "pattern": "--max-count", "mode": "content", "literal": True, "context_lines": 1},
                )
                d_ctx = json.loads(r_ctx.content[0].text)
                self.assertTrue(d_ctx["ok"], d_ctx)
                self.assertEqual(d_ctx["count"], 1)
                self.assertEqual(d_ctx["line_count"], 3)

                # 3. fd auto-globs leading '*' pattern and does not falsely mark truncated when count == max_results
                r_glob = await mcp.call_tool(
                    "search_files",
                    {"root": str(root), "pattern": "*.py", "mode": "files", "max_results": 2},
                )
                d_glob = json.loads(r_glob.content[0].text)
                self.assertTrue(d_glob["ok"], d_glob)
                self.assertEqual(d_glob["count"], 2)
                self.assertFalse(d_glob["truncated"], d_glob)

                # 4. fd invalid regex returns ok=False (rc != 0)
                r_bad_fd = await mcp.call_tool(
                    "search_files",
                    {"root": str(root), "pattern": "[unclosed", "mode": "files"},
                )
                d_bad_fd = json.loads(r_bad_fd.content[0].text)
                self.assertFalse(d_bad_fd["ok"], d_bad_fd)

                # 5. move migrates observed/undo state and clears old key
                src_f = root / "orig.txt"
                dst_f = root / "moved.txt"
                await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "write", "content": "v1\n", "verify": False})
                await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "edit", "old_text": "v1", "new_text": "v2", "verify": False})
                r_mv = await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "move", "destination": str(dst_f), "verify": False})
                self.assertTrue(json.loads(r_mv.content[0].text)["ok"])
                # Undo on old path must fail (no stale undo), undo on moved path must restore v1
                r_old_undo = await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "undo", "verify": False})
                self.assertFalse(json.loads(r_old_undo.content[0].text)["ok"])
                r_new_undo = await mcp.call_tool("write_or_edit_file", {"path": str(dst_f), "mode": "undo", "verify": False})
                self.assertTrue(json.loads(r_new_undo.content[0].text)["ok"])
                self.assertEqual(dst_f.read_text(encoding="utf-8"), "v1\n")
        finally:
            await dummy_pipe.aclose()
            dummy_pool.close_all()

    async def test_audit_six_fixes(self) -> None:
        import base64
        import io
        import re
        from types import SimpleNamespace
        from fastmcp import FastMCP
        from fastmcp.tools import ToolResult
        from mcp.types import ImageContent, TextContent
        from PIL import Image
        from gateway.core_tools import _apply_crop, register_core_tools
        from gateway.image_middleware import ImageOptimizationMiddleware, ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        # 1. ImageOptimizationMiddleware merges multiple TextContent blocks after ImageContent
        img = Image.new("RGB", (64, 64), color=(10, 20, 30))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64_png = base64.b64encode(buf.getvalue()).decode("ascii")
        pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="")

        async def _fake_upload(_webp: bytes):
            return "https://example.invalid/i/test.webp", 1.0

        pipe.upload_webp = _fake_upload  # type: ignore[method-assign]
        mw = ImageOptimizationMiddleware(pipe)
        fake_ctx = SimpleNamespace(message=SimpleNamespace(name="call_subtool"))

        async def _fake_next(_ctx):
            return ToolResult(
                content=[
                    TextContent(type="text", text='{"ok": true, "mode": "pipeline", "steps_executed": 4}'),
                    ImageContent(type="image", data=b64_png, mimeType="image/png"),
                ]
            )

        res_mw = await mw.on_call_tool(fake_ctx, _fake_next)
        self.assertEqual(len(res_mw.content), 2)
        self.assertIsInstance(res_mw.content[0], ImageContent)
        self.assertIsInstance(res_mw.content[1], TextContent)
        self.assertIn('"mode": "pipeline"', res_mw.content[1].text)
        self.assertIn("https://example.invalid/i/test.webp", res_mw.content[1].text)

        # 2. _apply_crop rejects completely out-of-bounds regions instead of clamping to 1x1
        cropped, err = _apply_crop(img, [999, 999, 10, 10])
        self.assertIsNone(cropped)
        self.assertIsNotNone(err)
        self.assertIn("outside image bounds", err)
        cropped2, err2 = _apply_crop(img, [-50, -50, 20, 20])
        self.assertIsNone(cropped2)
        self.assertIn("outside image bounds", err2 or "")

        # 3 & 4 & 5. move into existing dir migrates undo/destination; streaming UTF-16 >1MB; idle raw_stdin & dead poll
        mcp = FastMCP("ut_six_fixes")
        pool = ConPTYShellPool()
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_six_") as td:
                root = Path(td)
                sub = root / "target_dir"
                sub.mkdir()
                src_f = root / "note.txt"
                await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "write", "content": "v1\n", "verify": False})
                await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "edit", "old_text": "v1", "new_text": "v2", "verify": False})
                r_mv = await mcp.call_tool("write_or_edit_file", {"path": str(src_f), "mode": "move", "destination": str(sub), "verify": False})
                d_mv = json.loads(r_mv.content[0].text)
                self.assertTrue(d_mv["ok"], d_mv)
                expected_dst = sub / "note.txt"
                self.assertEqual(Path(d_mv["destination"]).resolve(), expected_dst.resolve())
                r_undo = await mcp.call_tool("write_or_edit_file", {"path": str(expected_dst), "mode": "undo", "verify": False})
                self.assertTrue(json.loads(r_undo.content[0].text)["ok"])
                self.assertEqual(expected_dst.read_text(encoding="utf-8"), "v1\n")

                # Streaming UTF-16 LE BOM >1MB
                big_u16 = root / "big_utf16.txt"
                chunk_line = "中文行-0123456789\n"
                big_u16.write_bytes(b"\xff\xfe" + (chunk_line * 40000).encode("utf-16-le"))
                r_big = await mcp.call_tool("read_file", {"path": str(big_u16), "start_line": 1, "max_lines": 3})
                d_big = json.loads(r_big.content[0].text)
                self.assertTrue(d_big["ok"], d_big)
                self.assertTrue(d_big.get("streaming"))
                self.assertIn("1: 中文行-0123456789", d_big["content"])

            # Idle raw_stdin must be rejected cleanly
            r_idle_raw = await pool.run("hello", session="ut_six_idle_raw", raw_stdin=True, timeout_sec=3.0)
            self.assertFalse(r_idle_raw["ok"], r_idle_raw)
            self.assertFalse(r_idle_raw.get("running", True))
            self.assertIn("No active foreground command", r_idle_raw.get("error", ""))

            # Poll when underlying shell process exits mid-poll returns ok=False, exited=True and clears active_token
            sess = await pool.get_or_create("ut_six_dead_poll")
            sess.active_token = "deadtok"
            sess.active_start_marker = "__LZX_START_deadtok__"
            sess.active_end_re = re.compile(r"__LZX_END_deadtok__:(-?\d*):(\d+):(.*?):__LZX_EOL_deadtok__", re.DOTALL)

            async def _kill_soon() -> None:
                await asyncio.sleep(0.15)
                sess.proc.close(force=True)

            killer = asyncio.create_task(_kill_soon())
            try:
                r_dead = await pool.run("", session="ut_six_dead_poll", timeout_sec=2.0)
            finally:
                await killer
            self.assertFalse(r_dead["ok"], r_dead)
            self.assertTrue(r_dead.get("exited"))
            self.assertIsNone(sess.active_token)
        finally:
            await pipe.aclose()
            pool.close_all()

    async def test_audit_five_utf16_raw_stdin_search_fixes(self) -> None:
        import re

        from fastmcp import FastMCP

        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        mcp = FastMCP("ut_five_utf16_fixes")
        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_five2_") as td:
                root = Path(td)
                # 1. Small & >512KB UTF-16 LE BOM reverse tail
                small_u16 = root / "small_u16.txt"
                small_u16.write_bytes(b"\xff\xfe" + "第一行\r\n第二行\r\n第三行\r\n".encode("utf-16-le"))
                r_stail = await mcp.call_tool("read_file", {"path": str(small_u16), "start_line": -2})
                d_stail = json.loads(r_stail.content[0].text)
                self.assertTrue(d_stail["ok"], d_stail)
                self.assertEqual(d_stail["total_lines"], 3)
                self.assertIn("2: 第二行", d_stail["content"])
                self.assertIn("3: 第三行", d_stail["content"])
                self.assertNotIn("\x00", d_stail["content"])

                big_u16 = root / "big_u16.txt"
                lines = [f"line {i}: 你好世界 UTF16\r\n" for i in range(18000)]
                big_u16.write_bytes(b"\xff\xfe" + "".join(lines).encode("utf-16-le"))
                self.assertGreater(big_u16.stat().st_size, 512 * 1024)
                r_btail = await mcp.call_tool("read_file", {"path": str(big_u16), "start_line": -3})
                d_btail = json.loads(r_btail.content[0].text)
                self.assertTrue(d_btail["ok"], d_btail)
                self.assertIn("line 17999: 你好世界 UTF16", d_btail["content"])
                self.assertNotIn("\x00", d_btail["content"])

                # 2. UTF-16 LE BOM outline=True
                ps_u16 = root / "utf16_script.ps1"
                ps_u16.write_bytes(
                    b"\xff\xfe" + "function Test-Utf16 {\r\n    Write-Output 1\r\n}\r\n".encode("utf-16-le")
                )
                r_out = await mcp.call_tool("read_file", {"path": str(ps_u16), "outline": True})
                d_out = json.loads(r_out.content[0].text)
                self.assertTrue(d_out["ok"], d_out)
                self.assertEqual(d_out["symbol_count"], 1, d_out)
                self.assertIn("Test-Utf16", d_out["outline"])

                # 3. UTF-16 LE BOM JSON edit + verify
                js_u16 = root / "utf16_cfg.json"
                js_u16.write_bytes(b"\xff\xfe" + '{"a": 1}\r\n'.encode("utf-16-le"))
                r_ed = await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(js_u16), "mode": "edit", "old_text": '{"a": 1}', "new_text": '{"a": 2}', "verify": True},
                )
                d_ed = json.loads(r_ed.content[0].text)
                self.assertTrue(d_ed["ok"], d_ed)
                self.assertEqual(d_ed.get("verify", {}).get("syntax"), "json OK", d_ed)
                self.assertNotIn("syntax_error", d_ed.get("verify", {}))

                # 5. search_files(mode='files') single file root & case-sensitive post_glob
                f_upper = root / "Report_A.txt"
                f_lower = root / "report_b.txt"
                f_upper.write_text("hi\n", encoding="utf-8")
                f_lower.write_text("hi\n", encoding="utf-8")

                r_single = await mcp.call_tool(
                    "search_files", {"root": str(f_upper), "mode": "files", "pattern": "Report"}
                )
                d_single = json.loads(r_single.content[0].text)
                self.assertTrue(d_single["ok"], d_single)
                self.assertEqual(d_single["engine"], "direct")
                self.assertEqual(d_single["count"], 1)

                r_cs = await mcp.call_tool(
                    "search_files",
                    {"root": str(root), "mode": "files", "pattern": "Report|report", "glob": "Report*", "ignore_case": False},
                )
                d_cs = json.loads(r_cs.content[0].text)
                self.assertTrue(d_cs["ok"], d_cs)
                self.assertEqual(d_cs["count"], 1, d_cs)
                self.assertTrue(d_cs["matches"][0].endswith("Report_A.txt"))

            # 4a. raw_stdin when process dies mid-wait returns ok=False, exited=True & clears active_token
            sess_dead = await pool.get_or_create("ut_five_raw_dead")
            sess_dead.active_token = "rawdead"
            sess_dead.active_start_marker = "__LZX_START_rawdead__"
            sess_dead.active_end_re = re.compile(r"__LZX_END_rawdead__:(-?\d*):(\d+):(.*?):__LZX_EOL_rawdead__", re.DOTALL)

            async def _kill_dead() -> None:
                await asyncio.sleep(0.12)
                sess_dead.proc.close(force=True)

            t_kill = asyncio.create_task(_kill_dead())
            try:
                r_raw_dead = await pool.run("ping", session="ut_five_raw_dead", raw_stdin=True, timeout_sec=2.0)
            finally:
                await t_kill
            self.assertFalse(r_raw_dead["ok"], r_raw_dead)
            self.assertTrue(r_raw_dead.get("exited"))
            self.assertFalse(r_raw_dead.get("running", True))
            self.assertIsNone(sess_dead.active_token)

            # 4b. raw_stdin when interrupted mid-wait returns ok=False, interrupted=True & clears active_token
            sess_int = await pool.get_or_create("ut_five_raw_int")
            sess_int.active_token = "rawint"
            sess_int.active_start_marker = "__LZX_START_rawint__"
            sess_int.active_end_re = re.compile(r"__LZX_END_rawint__:(-?\d*):(\d+):(.*?):__LZX_EOL_rawint__", re.DOTALL)

            async def _set_int() -> None:
                await asyncio.sleep(0.12)
                sess_int._interrupted_event.set()

            t_int = asyncio.create_task(_set_int())
            try:
                r_raw_int = await pool.run("ping", session="ut_five_raw_int", raw_stdin=True, timeout_sec=2.0)
            finally:
                await t_int
            self.assertFalse(r_raw_int["ok"], r_raw_int)
            self.assertTrue(r_raw_int.get("interrupted"))
            self.assertFalse(r_raw_int.get("running", True))
            self.assertIsNone(sess_int.active_token)
        finally:
            await pipe.aclose()
            pool.close_all()

    async def test_audit_three_edge_fixes(self) -> None:
        import re
        from fastmcp import FastMCP
        from gateway import core_tools
        from gateway.core_tools import get_core_tools_stats, register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.server import build_gateway
        from gateway.shell_pool import ConPTYShellPool

        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        mcp = FastMCP(name="ut-three-edge-fixes")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_three_") as td:
                root = Path(td)
                # 1a. mode='move' overwriting dst with existing undo reclaims _UNDO_TOTAL_BYTES and clears stale undo
                dst_f = root / "dst.txt"
                dst_f.write_text("original_dst_payload_1234567890\n", encoding="utf-8")
                await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(dst_f), "mode": "edit", "old_text": "original_dst_payload_1234567890", "new_text": "edited_dst"},
                )
                before_bytes = get_core_tools_stats()["undo_buffer_bytes"]
                self.assertGreater(before_bytes, 0)

                src_f = root / "src_untracked.txt"
                src_f.write_text("brand_new_src\n", encoding="utf-8")
                r_mv = await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(src_f), "mode": "move", "destination": str(dst_f)},
                )
                d_mv = json.loads(r_mv.content[0].text)
                self.assertTrue(d_mv["ok"], d_mv)
                after_bytes = get_core_tools_stats()["undo_buffer_bytes"]
                self.assertLess(after_bytes, before_bytes)

                # Undo on dst_f should fail cleanly (stale undo from old dst_f was cleared)
                r_undo = await mcp.call_tool("write_or_edit_file", {"path": str(dst_f), "mode": "undo"})
                d_undo = json.loads(r_undo.content[0].text)
                self.assertFalse(d_undo["ok"], d_undo)

                # 1b. mode='move' with undo on both src and dst reclaims overwritten dst bytes
                dst2 = root / "dst2.txt"
                dst2.write_text("B" * 200 + "\n", encoding="utf-8")
                await mcp.call_tool("write_or_edit_file", {"path": str(dst2), "mode": "write", "content": "dst2_v2\n"})
                src2 = root / "src2.txt"
                src2.write_text("A" * 50 + "\n", encoding="utf-8")
                await mcp.call_tool("write_or_edit_file", {"path": str(src2), "mode": "write", "content": "src2_v2\n"})
                bytes_before_mv2 = get_core_tools_stats()["undo_buffer_bytes"]
                await mcp.call_tool("write_or_edit_file", {"path": str(src2), "mode": "move", "destination": str(dst2)})
                bytes_after_mv2 = get_core_tools_stats()["undo_buffer_bytes"]
                self.assertLess(bytes_after_mv2, bytes_before_mv2)
                # Verify exact accounting matches actual _UNDO_HISTORY contents
                with core_tools._STATE_LOCK:
                    actual_total = sum(
                        len(b) for dq in core_tools._UNDO_HISTORY.values() for b in dq if b is not None
                    )
                    self.assertEqual(core_tools._UNDO_TOTAL_BYTES, actual_total)

            # 2. call_subtool(steps=...) with non-dict element returns structured error instead of AttributeError
            gw = build_gateway()
            call_subtool_obj = await gw.get_tool("call_subtool")
            r_bad_step = await call_subtool_obj.fn(
                steps=["not_a_dict"], stop_on_error=True
            )
            self.assertTrue(r_bad_step.is_error)
            d_bad_step = json.loads(r_bad_step.content[0].text)
            self.assertFalse(d_bad_step["ok"])
            self.assertIn("JSON object", d_bad_step["results"][0]["error"])

            # 3. command='' poll interrupted mid-wait drains trailing output and clears active_token
            sess_pi = await pool.get_or_create("ut_poll_int_drain")
            sess_pi.active_token = "pollint"
            sess_pi.active_start_marker = "__LZX_START_pollint__"
            sess_pi.active_end_re = re.compile(r"__LZX_END_pollint__:(-?\d*):(\d+):(.*?):__LZX_EOL_pollint__", re.DOTALL)
            sess_pi.append_active_captured("__LZX_START_pollint__\nbefore_interrupt_line\n")

            async def _int_soon() -> None:
                await asyncio.sleep(0.08)
                sess_pi._interrupted_event.set()

            t_pi = asyncio.create_task(_int_soon())
            try:
                r_pi = await pool.run("", session="ut_poll_int_drain", timeout_sec=2.0)
            finally:
                await t_pi
            self.assertFalse(r_pi["ok"], r_pi)
            self.assertTrue(r_pi.get("interrupted"))
            self.assertIn("before_interrupt_line", r_pi.get("output", ""))
            self.assertIsNone(sess_pi.active_token)
        finally:
            await pipe.aclose()
            pool.close_all()

    async def test_loop1_five_audit_fixes(self) -> None:
        import openpyxl
        from fastmcp import FastMCP
        from gateway.core_tools import _apply_edit_waterfall, register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        # 1. Single-line mid-indentation exact match falls through to whitespace_tolerant + reindent
        src_py = 'def hello(name: str) -> str:\n    return f"hi {name}"\n'
        updated, cnt, strat, err = _apply_edit_waterfall(
            src_py,
            '  return f"hi {name}"',
            'return f"hello {name}"',
        )
        self.assertIsNone(err)
        self.assertEqual(cnt, 1)
        self.assertEqual(strat, "whitespace_tolerant")
        self.assertIn('    return f"hello {name}"', updated or "")

        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        mcp = FastMCP(name="ut-loop1-fixes")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_loop1_") as td:
                root = Path(td)
                xlsx_p = root / "book.xlsx"
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.title = "Data"
                ws.append(["A", "B"])
                ws.append([1, 2])
                wb.save(str(xlsx_p))
                wb.close()

                # 2. read_file on .xlsx registers CAS fingerprint -> external edit triggers strict_cas
                r_rd = await mcp.call_tool("read_file", {"path": f"{xlsx_p}#Data!A1:B2"})
                self.assertTrue(json.loads(r_rd.content[0].text)["ok"])
                wb2 = openpyxl.load_workbook(str(xlsx_p))
                wb2["Data"]["B2"] = 99
                wb2.save(str(xlsx_p))
                wb2.close()
                r_cas = await mcp.call_tool(
                    "write_or_edit_file",
                    {
                        "path": f"{xlsx_p}#Data!A1:B2",
                        "mode": "write",
                        "content": json.dumps([["A", "B"], [1, 3]]),
                        "strict_cas": True,
                    },
                )
                d_cas = json.loads(r_cas.content[0].text)
                self.assertFalse(d_cas["ok"], d_cas)
                self.assertTrue(d_cas.get("cas_conflict"), d_cas)

                # 3. Explicit range A1:B2 rejects oversized 3x3 matrix instead of silent overwrite
                r_oob = await mcp.call_tool(
                    "write_or_edit_file",
                    {
                        "path": f"{xlsx_p}#Data!A1:B2",
                        "mode": "write",
                        "content": json.dumps([[1, 2, 3], [4, 5, 6], [7, 8, 9]]),
                    },
                )
                d_oob = json.loads(r_oob.content[0].text)
                self.assertFalse(d_oob["ok"], d_oob)
                self.assertIn("exceeding explicit range", d_oob.get("error", ""))

                # Single-cell anchor A1 allows arbitrary matrix growth
                r_anchor = await mcp.call_tool(
                    "write_or_edit_file",
                    {
                        "path": f"{xlsx_p}#Data!A1",
                        "mode": "write",
                        "content": json.dumps([[1, 2, 3], [4, 5, 6]]),
                    },
                )
                self.assertTrue(json.loads(r_anchor.content[0].text)["ok"])

            # 4. raw_stdin interrupted drains trailing output & strips internal sentinel
            import re as _re
            sess_ri = await pool.get_or_create("ut_raw_int_drain")
            sess_ri.active_token = "rawint"
            sess_ri.active_start_marker = "__LZX_START_rawint__"
            sess_ri.active_end_re = _re.compile(r"__LZX_END_rawint__:(-?\d*):(\d+):(.*?):__LZX_EOL_rawint__", _re.DOTALL)

            async def _fake_interrupt() -> None:
                await asyncio.sleep(0.05)
                sess_ri._chunks.put("partial_ok\n__LZX_END_rawint__:1:10:C:\\Temp:__LZX_EOL_rawint__\n")
                sess_ri._interrupted_event.set()

            t_ri = asyncio.create_task(_fake_interrupt())
            try:
                r_ri = await pool.run("x", session="ut_raw_int_drain", raw_stdin=True, timeout_sec=2.0)
            finally:
                await t_ri
            self.assertFalse(r_ri["ok"], r_ri)
            self.assertTrue(r_ri.get("interrupted"))
            self.assertNotIn("__LZX_END_rawint__", r_ri.get("output", ""))
            self.assertIsNone(sess_ri.active_token)
        finally:
            await pipe.aclose()
            pool.close_all()

    async def test_loop2_four_audit_fixes(self) -> None:
        from PIL import Image
        from fastmcp import FastMCP
        from gateway.core_tools import _apply_crop, register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        # 1. _apply_crop rejects boolean coordinates
        im = Image.new("RGB", (100, 100), color="white")
        cropped, crop_err = _apply_crop(im, [True, 0, 50, 50])
        self.assertIsNone(cropped)
        self.assertIn("not booleans", crop_err or "")

        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        mcp = FastMCP(name="ut-loop2-fixes")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_loop2_") as td:
                root = Path(td)
                # 2. Empty dict rejected for XLSX write
                r_empty = await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(root / "empty.xlsx"), "mode": "write", "content": "{}"},
                )
                d_empty = json.loads(r_empty.content[0].text)
                self.assertFalse(d_empty["ok"], d_empty)
                self.assertIn("at least one sheet", d_empty.get("error", ""))

                # 3. mode='move' on a directory migrates child files' CAS & undo history
                src_dir = root / "dir_a"
                src_dir.mkdir()
                child_f = src_dir / "note.txt"
                child_f.write_text("v1\n", encoding="utf-8")
                await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(child_f), "mode": "edit", "old_text": "v1", "new_text": "v2"},
                )
                dst_dir = root / "dir_b"
                r_mv = await mcp.call_tool(
                    "write_or_edit_file",
                    {"path": str(src_dir), "mode": "move", "destination": str(dst_dir)},
                )
                self.assertTrue(json.loads(r_mv.content[0].text)["ok"])
                moved_child = dst_dir / "note.txt"
                r_undo = await mcp.call_tool("write_or_edit_file", {"path": str(moved_child), "mode": "undo"})
                d_undo = json.loads(r_undo.content[0].text)
                self.assertTrue(d_undo["ok"], d_undo)
                self.assertEqual(moved_child.read_text(encoding="utf-8"), "v1\n")
        finally:
            await pipe.aclose()
            pool.close_all()

    async def test_loop3_four_audit_fixes(self) -> None:
        from unittest.mock import patch
        from fastmcp import FastMCP
        from fastmcp.tools import ToolResult
        from mcp.types import ImageContent, TextContent
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.server import _result_is_logical_error
        from gateway.shell_pool import ConPTYShellPool

        # 1. _result_is_logical_error detects ok=false even after ImageOptimizationMiddleware reorders blocks
        img_first = ToolResult(
            content=[
                ImageContent(type="image", data="AAAA", mimeType="image/webp"),
                TextContent(type="text", text='{"ok": false, "mode": "pipeline", "steps_succeeded": 1}'),
            ],
            is_error=False,
        )
        self.assertTrue(_result_is_logical_error(img_first))

        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        mcp = FastMCP(name="ut-loop3-fixes")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        try:
            with tempfile.TemporaryDirectory(prefix="lzx_ut_loop3_") as td:
                root = Path(td)
                # 2 & 3. Python fallback search supports UTF-16 BOM & exact max_results without false truncated=True
                f1 = root / "u16.txt"
                f1.write_bytes(b"\xff\xfe" + "alpha_token\nbeta_line\n".encode("utf-16-le"))
                f2 = root / "u8.txt"
                f2.write_text("alpha_token\n", encoding="utf-8")

                with patch("gateway.core_tools.shutil.which", return_value=None):
                    r_c = await mcp.call_tool(
                        "search_files",
                        {"root": str(root), "pattern": "alpha_token", "mode": "content", "max_results": 2},
                    )
                    d_c = json.loads(r_c.content[0].text)
                    self.assertTrue(d_c["ok"], d_c)
                    self.assertEqual(d_c["engine"], "python")
                    self.assertEqual(d_c["count"], 2)
                    self.assertFalse(d_c["truncated"], d_c)

                    r_f = await mcp.call_tool(
                        "search_files",
                        {"root": str(root), "pattern": "", "mode": "files", "max_results": 2},
                    )
                    d_f = json.loads(r_f.content[0].text)
                    self.assertTrue(d_f["ok"], d_f)
                    self.assertEqual(d_f["count"], 2)
                    self.assertFalse(d_f["truncated"], d_f)

                # 4. shell_run with a file path as cwd does not crash ConPTY spawn, fails cleanly via Set-Location
                r_sh = await pool.run("Write-Output NOPE", session="ut_file_cwd", cwd=str(f2), timeout_sec=5.0)
                self.assertFalse(r_sh["ok"], r_sh)
                self.assertNotIn("NOPE", r_sh.get("output", ""))
        finally:
            await pipe.aclose()
            pool.close_all()

    def test_loop4_logical_error_after_image_merge(self) -> None:
        from fastmcp.tools import ToolResult
        from mcp.types import ImageContent, TextContent
        from gateway.server import _result_is_logical_error

        # ImageOptimizationMiddleware merges JSON TextContent with trailing [Image WebP ...] summary
        merged = ToolResult(
            content=[
                ImageContent(type="image", data="AAAA", mimeType="image/webp"),
                TextContent(
                    type="text",
                    text=(
                        '{"ok": false, "mode": "pipeline", "steps_succeeded": 5}\n'
                        "[Image WebP 1280x720 | 100.0KB -> 25.0KB | encode 12.0ms]\n"
                        "Image URL (10m TTL): https://example.test/i/abc.webp"
                    ),
                ),
            ],
            is_error=False,
        )
        self.assertTrue(_result_is_logical_error(merged))

        # Non-JSON text block followed by JSON error block must not be skipped
        multi_text = ToolResult(
            content=[
                TextContent(type="text", text="[Image WebP 1280x720]"),
                TextContent(type="text", text='{"ok": false, "error": "boom"}'),
            ],
            is_error=False,
        )
        self.assertTrue(_result_is_logical_error(multi_text))

        # Healthy merged result must still return False
        merged_ok = ToolResult(
            content=[
                ImageContent(type="image", data="AAAA", mimeType="image/webp"),
                TextContent(
                    type="text",
                    text='{"ok": true, "mode": "pipeline"}\n[Image WebP 1280x720]',
                ),
            ],
            is_error=False,
        )
        self.assertFalse(_result_is_logical_error(merged_ok))

    def test_v11_tunnel_watchdog_default_timeout_and_unittest_compact(self) -> None:
        import importlib.machinery
        import importlib.util
        import inspect
        import threading
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool, compact_command_output

        # 1. Default shell_run / ConPTYShellPool.run timeout_sec is 15.0s (< Gemini 20s MCP deadline)
        sig_pool = inspect.signature(ConPTYShellPool.run)
        self.assertEqual(sig_pool.parameters["timeout_sec"].default, 15.0)
        from fastmcp import FastMCP

        mcp = FastMCP("ut-timeout-check")
        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        try:
            register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
            tool_obj = asyncio.run(mcp.get_tool("shell_run"))
            self.assertEqual(tool_obj.parameters["properties"]["timeout_sec"]["default"], 15.0)
        finally:
            asyncio.run(pipe.aclose())
            pool.close_all()

        # 2. compact_command_output folds unittest '... ok' & asyncio slow-task noise while preserving failures
        lines = [f"test_case_{i:02d} (test_mod.TestCls.test_case_{i:02d}) ... ok" for i in range(30)]
        lines.insert(5, "Executing <Task finished name='Task-9' coro=<foo()> result=None> took 0.204 seconds")
        lines.append("FAILED: AssertionError: expected 1 != 2")
        lines.append("Ran 30 tests in 1.234s")
        compacted_text, truncated, compacted = compact_command_output(
            "python -m unittest discover -s tests -v", "\n".join(lines), max_chars=16000
        )
        self.assertTrue(compacted)
        self.assertFalse(truncated)
        self.assertIn("folded", compacted_text)
        self.assertIn("FAILED: AssertionError: expected 1 != 2", compacted_text)
        self.assertIn("Ran 30 tests in 1.234s", compacted_text)

        # 3. tunnel_supervisor._run_tunnel_watchdog kills stalled ssh.exe only when local gateway is healthy
        ts_path = ROOT / "scripts" / "tunnel_supervisor.pyw"
        loader = importlib.machinery.SourceFileLoader("tunnel_supervisor_ut", str(ts_path))
        spec = importlib.util.spec_from_loader("tunnel_supervisor_ut", loader)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 99999
                self.killed = False

            def poll(self):
                return 1 if self.killed else None

            def kill(self) -> None:
                self.killed = True

        # 3a. Local healthy + public stalled -> killed after 2 consecutive fails
        p_stalled = _FakeProc()
        stop_a = threading.Event()
        mod._run_tunnel_watchdog(
            p_stalled,
            stop_a,
            local_probe=lambda: True,
            public_probe=lambda: False,
            grace_sec=0.01,
            interval_sec=0.02,
            fail_threshold=2,
        )
        self.assertTrue(p_stalled.killed)

        # 3b. Local gateway restarting (local_probe=False) -> must NOT kill tunnel
        p_local_down = _FakeProc()
        stop_b = threading.Event()
        t_stop = threading.Timer(0.08, stop_b.set)
        t_stop.start()
        try:
            mod._run_tunnel_watchdog(
                p_local_down,
                stop_b,
                local_probe=lambda: False,
                public_probe=lambda: False,
                grace_sec=0.01,
                interval_sec=0.02,
                fail_threshold=2,
            )
        finally:
            t_stop.cancel()
        self.assertFalse(p_local_down.killed)

    def test_v12_watchdog_traffic_guard_compact_inline_and_fd_files_only(self) -> None:
        import importlib.machinery
        import importlib.util
        import threading
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool, compact_command_output

        # 1. Watchdog must NOT kill tunnel when local gateway tool_calls_total is actively increasing
        ts_path = ROOT / "scripts" / "tunnel_supervisor.pyw"
        loader = importlib.machinery.SourceFileLoader("tunnel_supervisor_v12_ut", str(ts_path))
        spec = importlib.util.spec_from_loader("tunnel_supervisor_v12_ut", loader)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 88888
                self.killed = False

            def poll(self):
                return 1 if self.killed else None

            def kill(self) -> None:
                self.killed = True

        # 1a. Active traffic incrementing -> never kill even if public probe fails repeatedly
        p_busy = _FakeProc()
        stop_busy = threading.Event()
        call_counter = {"n": 10}

        def _busy_local():
            call_counter["n"] += 1
            return True, call_counter["n"]

        t_busy = threading.Timer(0.10, stop_busy.set)
        t_busy.start()
        try:
            mod._run_tunnel_watchdog(
                p_busy,
                stop_busy,
                local_activity_probe=_busy_local,
                public_detail_probe=lambda: (False, None, "TimeoutError: timed out"),
                grace_sec=0.01,
                interval_sec=0.02,
                fail_threshold=3,
            )
        finally:
            t_busy.cancel()
        self.assertFalse(p_busy.killed)

        # 1b. HTTP 502 from Caddy triggers fast kill at min(2, fail_threshold) even when fail_threshold=3
        p_502 = _FakeProc()
        stop_502 = threading.Event()
        pub_calls = {"n": 0}

        def _pub_502():
            pub_calls["n"] += 1
            return False, 502, "HTTP 502"

        mod._run_tunnel_watchdog(
            p_502,
            stop_502,
            local_activity_probe=lambda: (True, 100),
            public_detail_probe=_pub_502,
            grace_sec=0.01,
            interval_sec=0.01,
            fail_threshold=3,
        )
        self.assertTrue(p_502.killed)
        self.assertEqual(pub_calls["n"], 2)

        # 2. PASSED_NOISE_RE folds inline 'test_foo (...) ... Executing <Task ...> took 0.xxx seconds'
        inline_lines = [
            f"test_async_{i:02d} (test_mod.TestCls.test_async_{i:02d}) ... Executing <Task finished name='Task-{i}' coro=<foo()> result=None> took 0.204 seconds"
            for i in range(30)
        ]
        inline_lines.append("Ran 30 tests in 2.345s")
        comp_txt, trunc, comp = compact_command_output(
            "python -m unittest discover -s tests -v", "\n".join(inline_lines), max_chars=16000
        )
        self.assertTrue(comp)
        self.assertFalse(trunc)
        self.assertIn("folded", comp_txt)

        # 3. search_files(mode='files') returns files only (no directories even under fd)
        from fastmcp import FastMCP

        with tempfile.TemporaryDirectory(prefix="lzx_v12_fd_") as td:
            sub = Path(td) / "subdir_only"
            sub.mkdir()
            f1 = sub / "hello.txt"
            f1.write_text("hi", encoding="utf-8")
            mcp = FastMCP("ut-v12-search")
            pool = ConPTYShellPool()
            pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
            try:
                register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
                tool_obj = asyncio.run(mcp.get_tool("search_files"))
                res = asyncio.run(tool_obj.fn(root=td, mode="files"))
                self.assertTrue(res["ok"])
                self.assertEqual(res["count"], 1)
                self.assertTrue(res["matches"][0].endswith("hello.txt"))
            finally:
                asyncio.run(pipe.aclose())
                pool.close_all()

    def test_v13_default_shell_session_auto_isolation(self) -> None:
        from fastmcp import FastMCP
        from gateway.core_tools import _resolve_shell_session_key, register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool

        class _FakeReq:
            def __init__(self, headers: dict[str, str]) -> None:
                self.headers = headers

        class _FakeReqCtx:
            def __init__(self, headers: dict[str, str]) -> None:
                self.request = _FakeReq(headers)
                self.session = None

        class _FakeCtx:
            def __init__(self, sid: str | None) -> None:
                hdrs = {"mcp-session-id": sid} if sid is not None else {}
                self.request_context = _FakeReqCtx(hdrs)
                # Simulate FastMCP's per-request uuid4 fallback when header is absent
                self.session_id = sid or "ephemeral-uuid4-should-not-be-used"

            async def report_progress(self, *args, **kwargs) -> None:
                return None

        class _BrokenCtx:
            @property
            def request_context(self):
                raise RuntimeError("outside request context")

        ctx_a = _FakeCtx("aaaa1111bbbb2222cccc")
        ctx_b = _FakeCtx("dddd3333eeee4444ffff")
        ctx_stateless = _FakeCtx(None)

        # 1. Pure key resolution semantics
        self.assertEqual(_resolve_shell_session_key("default", None), "default")
        self.assertEqual(_resolve_shell_session_key("default", _BrokenCtx()), "default")
        # Stateless / headerless clients MUST fall back to 'default' (never leak per-request uuid4 sessions)
        self.assertEqual(_resolve_shell_session_key("default", ctx_stateless), "default")
        self.assertEqual(_resolve_shell_session_key("default", ctx_a), "default__aaaa1111bbbb")
        self.assertEqual(_resolve_shell_session_key("default", ctx_b), "default__dddd3333eeee")
        # Explicit non-default session names remain shared across conversations
        self.assertEqual(_resolve_shell_session_key("shared_dev", ctx_a), "shared_dev")
        self.assertEqual(_resolve_shell_session_key("shared_dev", ctx_b), "shared_dev")

        # 2. Live ConPTY isolation: two conversations both using session='default' get distinct PIDs,
        # isolated env/cwd, transparent response session='default', clean hint/error rewriting, and isolated close=True.
        mcp = FastMCP("ut-v13-default-iso")
        pool = ConPTYShellPool()
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")

        async def _run_iso_flow() -> None:
            register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
            shell_tool = await mcp.get_tool("shell_run")
            fn = shell_tool.fn

            r_a1 = await fn(command="$env:LZX_ISO='VAL_A'; Write-Output $PID", session="default", ctx=ctx_a)
            r_b1 = await fn(command="$env:LZX_ISO='VAL_B'; Write-Output $PID", session="default", ctx=ctx_b)
            self.assertTrue(r_a1["ok"] and r_b1["ok"])
            self.assertEqual(r_a1["session"], "default")
            self.assertEqual(r_b1["session"], "default")
            self.assertNotEqual(r_a1["output"].strip(), r_b1["output"].strip())

            # Pool tracks both isolated sessions separately
            names = set(pool.status()["session_names"])
            self.assertIn("default__aaaa1111bbbb", names)
            self.assertIn("default__dddd3333eeee", names)

            # Each conversation preserves its own env var without cross-talk
            r_a2 = await fn(command="Write-Output $env:LZX_ISO", session="default", ctx=ctx_a)
            r_b2 = await fn(command="Write-Output $env:LZX_ISO", session="default", ctx=ctx_b)
            self.assertEqual(r_a2["output"].strip(), "VAL_A")
            self.assertEqual(r_b2["output"].strip(), "VAL_B")

            # Timeout hint rewrites internal key back to 'default'
            r_to = await fn(command="Start-Sleep -Seconds 3; Write-Output done", session="default", timeout_sec=1.0, ctx=ctx_a)
            self.assertTrue(r_to.get("timed_out"))
            self.assertEqual(r_to["session"], "default")
            self.assertIn("session='default'", r_to.get("hint", ""))
            self.assertNotIn("default__aaaa1111bbbb", r_to.get("hint", ""))

            # Closing ctx_a's default session does NOT affect ctx_b's default session
            r_cls_a = await fn(command="", session="default", close=True, ctx=ctx_a)
            self.assertTrue(r_cls_a["ok"] and r_cls_a["closed"] and r_cls_a["session"] == "default")
            r_b3 = await fn(command="Write-Output $env:LZX_ISO", session="default", ctx=ctx_b)
            self.assertTrue(r_b3["ok"] and r_b3["output"].strip() == "VAL_B")
            await fn(command="", session="default", close=True, ctx=ctx_b)

        try:
            asyncio.run(_run_iso_flow())
        finally:
            asyncio.run(pipe.aclose())
            pool.close_all()

    def test_v14_long_running_session_protection_and_detach(self) -> None:
        import sys
        import time

        from fastmcp import FastMCP
        from gateway.config import MCP_SESSION_IDLE_TIMEOUT_SEC
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool, PersistentConPTYSession
        from gateway.win_job import create_kill_on_close_job

        # 1. Default MCP Streamable HTTP session idle timeout must be >= 8h (28800s)
        self.assertGreaterEqual(MCP_SESSION_IDLE_TIMEOUT_SEC, 28800.0)

        # 2. Active foreground command in ConPTY MUST NOT be reclaimed by idle reaper
        class _FakeProc:
            def __init__(self, alive: bool = True) -> None:
                self._alive = alive
                self.closed = False

            def isalive(self) -> bool:
                return self._alive

            def close(self, force: bool = True) -> None:
                self.closed = True
                self._alive = False

        pool = ConPTYShellPool(idle_timeout_sec=60.0)
        busy_proc = _FakeProc(alive=True)
        idle_proc = _FakeProc(alive=True)
        busy_sess = PersistentConPTYSession(
            name="colab",
            cwd=".",
            proc=busy_proc,
            last_used=time.time() - 3600.0,
            active_token="tok_running",
        )
        idle_sess = PersistentConPTYSession(
            name="old_idle",
            cwd=".",
            proc=idle_proc,
            last_used=time.time() - 3600.0,
            active_token=None,
        )
        pool._sessions["colab"] = busy_sess
        pool._sessions["old_idle"] = idle_sess

        st_before = pool.status()
        self.assertEqual(st_before["busy_sessions"], ["colab"])
        reclaimed = pool.reclaim_idle_sessions()
        self.assertEqual(reclaimed, 1)
        self.assertIn("colab", pool._sessions)
        self.assertFalse(busy_proc.closed)
        self.assertNotIn("old_idle", pool._sessions)
        self.assertTrue(idle_proc.closed)

        # Once active command finishes, stale idle session IS reclaimed
        busy_sess.clear_active()
        reclaimed2 = pool.reclaim_idle_sessions()
        self.assertEqual(reclaimed2, 1)
        self.assertNotIn("colab", pool._sessions)
        self.assertTrue(busy_proc.closed)

        # 3. Job Object with BREAKAWAY_OK creates cleanly on Windows
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            job_h = create_kill_on_close_job(allow_breakaway=True)
            self.assertIsNotNone(job_h)
            ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(job_h))

        # 4. shell_run(detach=True) spawns independent process, writes log, and validates errors
        mcp = FastMCP("ut-v14-detach")
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")

        async def _run_detach() -> None:
            register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
            shell_tool = await mcp.get_tool("shell_run")
            fn = shell_tool.fn

            r_empty = await fn(command="   ", detach=True)
            self.assertFalse(r_empty["ok"])
            self.assertTrue(r_empty["detached"])

            r_bad_cwd = await fn(command="Write-Output hi", cwd=str(Path(tempfile.gettempdir()) / "lzx_nonexistent_dir_xyz"), detach=True)
            self.assertFalse(r_bad_cwd["ok"])

            with tempfile.TemporaryDirectory() as td:
                log_file = Path(td) / "detached_test.log"
                r_ok = await fn(
                    command="Write-Output 'DETACHED_OK_V14'",
                    cwd=td,
                    detach=True,
                    log_path=str(log_file),
                )
                self.assertTrue(r_ok["ok"], r_ok)
                self.assertTrue(r_ok["detached"])
                self.assertIsInstance(r_ok["pid"], int)
                self.assertEqual(Path(r_ok["log_path"]), log_file)

                deadline = time.perf_counter() + 8.0
                content = ""
                while time.perf_counter() < deadline:
                    if log_file.exists():
                        content = log_file.read_text(encoding="utf-8", errors="replace")
                        if "DETACHED_OK_V14" in content:
                            break
                    await asyncio.sleep(0.1)
                self.assertIn("DETACHED_OK_V14", content)
                # Wait briefly for detached pwsh to exit and release log_file handle on Windows
                end_wait = time.perf_counter() + 5.0
                while time.perf_counter() < end_wait:
                    try:
                        log_file.unlink()
                        break
                    except PermissionError:
                        await asyncio.sleep(0.1)

        try:
            asyncio.run(_run_detach())
        finally:
            asyncio.run(pipe.aclose())
            pool.close_all()

    def test_v15_concurrent_busy_fastfail_tail_scan_and_timeout_cap(self) -> None:
        import re
        import time
        from gateway.config import SHELL_MAX_TIMEOUT_SEC
        from gateway.shell_pool import ConPTYShellPool, PersistentConPTYSession, _search_end_marker

        # 1. Default max timeout cap is <= 18s (safe margin under Gemini 20s hard timeout)
        self.assertLessEqual(SHELL_MAX_TIMEOUT_SEC, 18.0)
        self.assertGreaterEqual(SHELL_MAX_TIMEOUT_SEC, 15.0)

        # 2. Tail-window end marker search matches accurately on >1MB output with exact index
        token = "abcdef123456"
        end_re = re.compile(
            rf"{re.escape(f'__LZX_END_{token}__')}:(-?\d*):(\d+):(.*?):{re.escape(f'__LZX_EOL_{token}__')}",
            re.DOTALL,
        )
        prefix = "X" * (1024 * 1024)
        sentinel = f"__LZX_END_{token}__:0:42:D:\\projects\\lzx-remote-mcp:__LZX_EOL_{token}__\n"
        big_text = prefix + sentinel
        t_scan = time.perf_counter()
        m = _search_end_marker(big_text, end_re)
        scan_ms = (time.perf_counter() - t_scan) * 1000
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.start(), len(prefix))
        self.assertEqual(m.group(1), "0")
        self.assertEqual(m.group(3), "D:\\projects\\lzx-remote-mcp")
        self.assertLess(scan_ms, 50.0)

        # 3. Cross-session get_or_create initializes in parallel (per-session init lock)
        class _DummyProc:
            def isalive(self) -> bool:
                return True
            def close(self, force: bool = False) -> None:
                return None

        async def _test_parallel_init() -> None:
            pool_init = ConPTYShellPool(idle_timeout_sec=60.0)
            async def _fake_spawn(name: str, cwd: str | None = None) -> PersistentConPTYSession:
                await asyncio.sleep(0.35)
                s = PersistentConPTYSession(name=name, cwd=cwd or ".", proc=_DummyProc())  # type: ignore[arg-type]
                pool_init._sessions[name] = s
                return s
            pool_init._spawn_async = _fake_spawn  # type: ignore[method-assign]
            t0 = time.perf_counter()
            s1, s2 = await asyncio.gather(
                pool_init.get_or_create("par_a"),
                pool_init.get_or_create("par_b"),
            )
            elapsed = time.perf_counter() - t0
            self.assertIsNot(s1, s2)
            self.assertLess(elapsed, 0.62, f"Expected parallel spawn <0.62s, got {elapsed:.2f}s")
            pool_init.close_all()

        asyncio.run(_test_parallel_init())

        # 4. Concurrent shell_run on same busy session fails fast with busy=True instead of blocking
        pool = ConPTYShellPool(idle_timeout_sec=60.0, max_timeout_sec=5.0)
        async def _test_busy_and_cap() -> None:
            # Pre-warm session so lock contention happens on actual command execution
            r0 = await pool.run("Write-Output 'warm'", session="ut_v15_busy", timeout_sec=10.0)
            self.assertTrue(r0["ok"], r0)

            t1 = asyncio.create_task(
                pool.run("Start-Sleep -Seconds 3; Write-Output 'first_done'", session="ut_v15_busy", timeout_sec=10.0)
            )
            await asyncio.sleep(0.15)
            t_busy_start = time.perf_counter()
            r_busy = await pool.run("Write-Output 'second_blocked'", session="ut_v15_busy", timeout_sec=10.0)
            busy_elapsed = time.perf_counter() - t_busy_start

            self.assertFalse(r_busy["ok"], r_busy)
            self.assertTrue(r_busy.get("busy"), r_busy)
            self.assertTrue(r_busy.get("still_running"), r_busy)
            self.assertLess(busy_elapsed, 1.2, f"Concurrent busy fast-fail took too long: {busy_elapsed:.2f}s")

            r_first = await t1
            self.assertTrue(r_first["ok"], r_first)
            self.assertIn("first_done", r_first["output"])

            # Verify total wall-clock max_timeout_sec cap (including cold ConPTY spawn):
            # requesting 60s on a pool capped at 5s must stay bounded around 5s total, not spawn + 5s.
            t_cap = time.perf_counter()
            r_cap = await pool.run("Start-Sleep -Seconds 10", session="ut_v15_cap", timeout_sec=60.0)
            cap_elapsed = time.perf_counter() - t_cap
            self.assertFalse(r_cap["ok"], r_cap)
            self.assertTrue(r_cap.get("timed_out"), r_cap)
            self.assertLess(cap_elapsed, 6.2, f"Expected total wall-clock cap around 5s (incl. cold spawn), got {cap_elapsed:.2f}s")
            await pool.run("", session="ut_v15_cap", close=True)
            await pool.run("", session="ut_v15_busy", close=True)

        try:
            asyncio.run(_test_busy_and_cap())
        finally:
            pool.close_all()

    def test_v16_error_telemetry_asgi_tool_errors_and_report(self) -> None:
        from collections import deque
        import importlib.util
        import time
        from types import SimpleNamespace
        from fastmcp.tools import ToolResult
        from mcp.types import TextContent
        from gateway.server import (
            _ErrorTelemetryASGI,
            _GatewayActivityMiddleware,
            _classify_request_source,
            _extract_tool_error,
        )

        # 1. Source classification
        self.assertEqual(_classify_request_source({"user-agent": "Google"}, "127.0.0.1"), "gemini-web")
        self.assertEqual(_classify_request_source({"user-agent": "curl/8.0", "x-forwarded-for": "1.2.3.4"}, "127.0.0.1"), "web-other")
        self.assertEqual(_classify_request_source({"user-agent": "python-httpx/0.28"}, "127.0.0.1"), "local")
        self.assertEqual(_classify_request_source({"x-lzx-client": "e2e"}, "127.0.0.1"), "e2e")

        # 2. _extract_tool_error classifies busy / timed_out / redacts tokens
        r_busy = ToolResult(
            content=[TextContent(type="text", text=json.dumps({"ok": False, "busy": True, "error": "Session busy ghp_1234567890abcdef1234567890abcdef1234"}))]
        )
        is_err, kind, msg = _extract_tool_error(r_busy)
        self.assertTrue(is_err)
        self.assertEqual(kind, "busy")
        self.assertNotIn("ghp_1234567890", msg)

        # 3. _ErrorTelemetryASGI captures 404, POST cancel (not GET cancel), and propagates context to tool middleware
        captured: list[dict] = []

        async def _run_asgi() -> None:
            async def _app_404(scope, receive, send):
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b"Session not found"})

            wrapped_404 = _ErrorTelemetryASGI(_app_404, on_error=captured.append)
            sent_msgs: list[dict] = []
            async def _send(m):
                sent_msgs.append(m)
            async def _recv():
                return {"type": "http.request", "body": b""}

            await wrapped_404(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/mcp",
                    "client": ("127.0.0.1", 12345),
                    "headers": [
                        (b"user-agent", b"Google"),
                        (b"mcp-session-id", b"abcd1234efgh5678"),
                    ],
                },
                _recv,
                _send,
            )

            # POST /mcp CancelledError -> recorded
            async def _app_cancel(scope, receive, send):
                raise asyncio.CancelledError()

            wrapped_cancel = _ErrorTelemetryASGI(_app_cancel, on_error=captured.append)
            with self.assertRaises(asyncio.CancelledError):
                await wrapped_cancel(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/mcp",
                        "client": ("127.0.0.1", 12345),
                        "headers": [(b"user-agent", b"Google"), (b"mcp-session-id", b"deadbeef0000")],
                    },
                    _recv,
                    _send,
                )
            # GET /mcp CancelledError -> ignored (routine SSE rotation)
            with self.assertRaises(asyncio.CancelledError):
                await wrapped_cancel(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": "/mcp",
                        "client": ("127.0.0.1", 12345),
                        "headers": [(b"user-agent", b"Google"), (b"mcp-session-id", b"deadbeef0000")],
                    },
                    _recv,
                    _send,
                )

            # Tool middleware inside ASGI inherits source='gemini-web' & sid='11223344'
            mw = _GatewayActivityMiddleware(
                on_activity=lambda: None,
                tool_counts={},
                tool_error_counts={},
                tool_latency={},
                error_counter=[0],
                recent_calls=deque(maxlen=10),
                audit_logger=None,
                on_error=captured.append,
            )
            async def _app_tool(scope, receive, send):
                ctx = SimpleNamespace(
                    message=SimpleNamespace(name="shell_run", arguments={"command": "rg foo", "session": "default"})
                )
                async def _next(_c):
                    return r_busy
                await mw.on_call_tool(ctx, _next)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})

            wrapped_tool = _ErrorTelemetryASGI(_app_tool, on_error=captured.append)
            await wrapped_tool(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/mcp",
                    "client": ("127.0.0.1", 12345),
                    "headers": [(b"user-agent", b"Google"), (b"mcp-session-id", b"112233445566")],
                },
                _recv,
                _send,
            )

        asyncio.run(_run_asgi())
        self.assertEqual(len(captured), 3, captured)
        self.assertEqual(captured[0]["layer"], "http")
        self.assertEqual(captured[0]["error_kind"], "session_not_found")
        self.assertEqual(captured[0]["source"], "gemini-web")
        self.assertEqual(captured[0]["sid"], "abcd1234")
        self.assertEqual(captured[1]["layer"], "cancel")
        self.assertEqual(captured[1]["error_kind"], "client_cancelled")
        self.assertEqual(captured[2]["layer"], "tool")
        self.assertEqual(captured[2]["error_kind"], "busy")
        self.assertEqual(captured[2]["source"], "gemini-web")
        self.assertEqual(captured[2]["sid"], "11223344")

        # 4. scripts/error_report.py filters web-only vs all and summarizes accurately
        spec = importlib.util.spec_from_file_location(
            "error_report_mod",
            Path(__file__).resolve().parent.parent / "scripts" / "error_report.py",
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            err_file = Path(td) / "errors.jsonl"
            now = time.time()
            local_noise = {
                "ts": now,
                "ts_iso": "2026-12-13T04:00:00Z",
                "layer": "tool",
                "source": "local",
                "sid": "e2e00001",
                "tool": "read_file",
                "error_kind": "logical_error",
                "error": "binary file",
                "elapsed_ms": 5.0,
            }
            lines = [json.dumps(e, ensure_ascii=False) for e in [*captured, local_noise]]
            err_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            web_events = mod.load_error_events(err_file, hours=24.0, web_only=True, now_ts=now + 10)
            self.assertEqual(len(web_events), 3)
            summary = mod.build_summary(web_events, recent=5)
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["session_not_found_total"], 1)
            self.assertEqual(summary["client_cancelled_total"], 1)
            report_txt = mod.format_report(summary, hours=24.0, web_only=True)
            self.assertIn("session_not_found", report_txt)
            self.assertIn("busy @ shell_run", report_txt)

    def test_v17_concurrent_conpty_encoded_init_and_fail_clean(self) -> None:
        from gateway.shell_pool import ConPTYShellPool, _strip_internal_sentinels

        # 1. _strip_internal_sentinels also strips any leaked __LZX_INIT_* markers
        cleaned, _ = _strip_internal_sentinels("__LZX_INIT_deadbeef__\nhello\n__LZX_INIT_1234abcd__\n")
        self.assertEqual(cleaned, "hello")

        # 2. Concurrent cold spawns of multiple distinct sessions (s1..s4) succeed cleanly
        #    with PSReadLine disabled and zero __LZX_INIT_* leakage.
        pool = ConPTYShellPool(idle_timeout_sec=60.0)

        async def _run_concurrent() -> None:
            results = await asyncio.gather(
                *[
                    pool.run(
                        f"Write-Output ('OK_{i}_PSR=' + [bool](Get-Module PSReadLine))",
                        session=f"ut_v17_c{i}",
                        timeout_sec=15.0,
                    )
                    for i in range(4)
                ]
            )
            for i, r in enumerate(results):
                self.assertTrue(r.get("ok"), f"session ut_v17_c{i} failed: {r}")
                out = r.get("output", "")
                self.assertIn(f"OK_{i}_PSR=False", out, r)
                self.assertNotIn("__LZX_INIT_", out, r)
            for i in range(4):
                await pool.run("", session=f"ut_v17_c{i}", close=True)

            # 3. Failed _spawn_async returns structured ok=False error and never caches a broken session
            async def _failing_spawn(name: str, cwd: str | None = None):
                raise RuntimeError(f"simulated init timeout for {name}")

            pool._spawn_async = _failing_spawn  # type: ignore[method-assign]
            r_fail = await pool.run("Write-Output 'hi'", session="ut_v17_bad", timeout_sec=5.0)
            self.assertFalse(r_fail.get("ok"), r_fail)
            self.assertIn("simulated init timeout", r_fail.get("error", ""))
            self.assertNotIn("ut_v17_bad", pool._sessions)

        try:
            asyncio.run(_run_concurrent())
        finally:
            pool.close_all()

    def test_v18_cross_sid_default_interrupt_clears_timed_out_session(self) -> None:
        from fastmcp import FastMCP
        from gateway.core_tools import register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.shell_pool import ConPTYShellPool, PersistentConPTYSession

        class _FakeReq:
            def __init__(self, headers: dict[str, str]) -> None:
                self.headers = headers

        class _FakeReqCtx:
            def __init__(self, headers: dict[str, str]) -> None:
                self.request = _FakeReq(headers)
                self.session = None

        class _FakeCtx:
            def __init__(self, sid: str) -> None:
                self.request_context = _FakeReqCtx({"mcp-session-id": sid})
                self.session_id = sid

            async def report_progress(self, *args, **kwargs) -> None:
                return None

        class _FakeProc:
            def __init__(self) -> None:
                self.writes: list[str] = []

            def isalive(self) -> bool:
                return True

            def write(self, data: str) -> None:
                self.writes.append(data)

            def read(self, size: int = 4096) -> str:
                return ""

            def close(self, force: bool = False) -> None:
                return None

        # 1. Pure resolution guard: single busy other default__* redirects; two busy others do NOT hijack
        unit_pool = ConPTYShellPool(idle_timeout_sec=60.0)
        s_a = PersistentConPTYSession(name="default__sidA11111111", cwd="C:\\", proc=_FakeProc())
        s_b = PersistentConPTYSession(name="default__sidB22222222", cwd="C:\\", proc=_FakeProc())
        s_a.active_token = "tok_a"
        unit_pool._sessions[s_a.name] = s_a
        self.assertEqual(
            unit_pool.resolve_default_interrupt_target("default__sidC33333333"),
            s_a.name,
        )
        s_b.active_token = "tok_b"
        unit_pool._sessions[s_b.name] = s_b
        self.assertEqual(
            unit_pool.resolve_default_interrupt_target("default__sidC33333333"),
            "default__sidC33333333",
        )
        unit_pool.close_all()

        # 2. Live ConPTY regression: ctx_a times out on session='default',
        #    ctx_b calls interrupt=True on session='default' (rotated Mcp-Session-Id),
        #    and ctx_a's next command succeeds without busy=True.
        mcp = FastMCP("ut-v18-cross-sid-int")
        pool = ConPTYShellPool(idle_timeout_sec=60.0)
        pipe = ImagePipeline(public_base_url="https://example.test", upload_token="tok")
        ctx_a = _FakeCtx("aaaa1111bbbb2222")
        ctx_b = _FakeCtx("cccc3333dddd4444")

        async def _run_regression() -> None:
            register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
            shell_tool = await mcp.get_tool("shell_run")
            fn = shell_tool.fn

            r_to = await fn(
                command="Start-Sleep -Seconds 30",
                session="default",
                timeout_sec=1.0,
                ctx=ctx_a,
            )
            self.assertFalse(r_to.get("ok"), r_to)
            self.assertTrue(r_to.get("timed_out"), r_to)
            self.assertIn("default__aaaa1111bbbb", pool.status()["busy_sessions"])

            r_int = await fn(
                command="",
                session="default",
                interrupt=True,
                ctx=ctx_b,
            )
            self.assertTrue(r_int.get("ok"), r_int)
            self.assertTrue(r_int.get("interrupted"), r_int)
            self.assertEqual(r_int.get("session"), "default")
            self.assertNotIn("default__aaaa1111bbbb", pool.status()["busy_sessions"])
            self.assertNotIn("default__cccc3333dddd", pool.status()["session_names"])

            r_after = await fn(
                command="Write-Output 'recovered_ok'",
                session="default",
                timeout_sec=10.0,
                ctx=ctx_a,
            )
            self.assertTrue(r_after.get("ok"), r_after)
            self.assertFalse(r_after.get("busy", False), r_after)
            self.assertIn("recovered_ok", r_after.get("output", ""), r_after)

        try:
            asyncio.run(_run_regression())
        finally:
            asyncio.run(pipe.aclose())
            pool.close_all()

    def test_v19_conpty_disables_pagers_for_git_log(self) -> None:
        from gateway.config import PROJECT_ROOT
        from gateway.shell_pool import ConPTYShellPool

        pool = ConPTYShellPool(idle_timeout_sec=60.0)

        async def _run_check() -> None:
            r_env = await pool.run(
                "Write-Output \"GIT_PAGER=$env:GIT_PAGER|PAGER=$env:PAGER|SYSTEMD_PAGER=$env:SYSTEMD_PAGER|LESS=$env:LESS\"",
                session="ut_v19_pager",
                timeout_sec=10.0,
            )
            self.assertTrue(r_env.get("ok"), r_env)
            self.assertEqual(
                r_env.get("output", "").strip(),
                "GIT_PAGER=cat|PAGER=cat|SYSTEMD_PAGER=cat|LESS=-FRX",
            )

            # Plain `git log` without --no-pager must return immediately without hanging in `less`.
            r_log = await pool.run(
                "git log -n 5 --oneline",
                session="ut_v19_pager",
                cwd=str(PROJECT_ROOT),
                timeout_sec=10.0,
            )
            self.assertTrue(r_log.get("ok"), r_log)
            self.assertFalse(r_log.get("timed_out", False), r_log)
            self.assertEqual(r_log.get("exit_code"), 0, r_log)
            self.assertTrue(r_log.get("output", "").strip(), r_log)

            # Interactive REPL (python -i + raw_stdin) must still work cleanly.
            r_repl = await pool.run(
                "python -i -q",
                session="ut_v19_pager",
                timeout_sec=2.0,
            )
            self.assertTrue(r_repl.get("timed_out"), r_repl)
            r_expr = await pool.run(
                "print(40 + 2)",
                session="ut_v19_pager",
                raw_stdin=True,
                timeout_sec=5.0,
            )
            self.assertTrue(r_expr.get("ok"), r_expr)
            self.assertIn("42", r_expr.get("output", ""), r_expr)
            r_exit = await pool.run(
                "exit()",
                session="ut_v19_pager",
                raw_stdin=True,
                timeout_sec=5.0,
            )
            self.assertTrue(r_exit.get("ok"), r_exit)
            self.assertFalse(r_exit.get("running", True), r_exit)

        try:
            asyncio.run(_run_check())
        finally:
            pool.close_all()

    def test_v20_error_kinds_pyw_outline_and_rotated_poll(self) -> None:
        import importlib.util
        import json
        import tempfile
        import time
        from collections import deque
        from pathlib import Path
        from types import SimpleNamespace

        from fastmcp import FastMCP
        from fastmcp.tools import ToolResult
        from mcp.types import TextContent

        from gateway.core_tools import _extract_code_outline, register_core_tools
        from gateway.image_middleware import ImagePipeline
        from gateway.server import _GatewayActivityMiddleware, _classify_tool_error_kind
        from gateway.shell_pool import ConPTYShellPool

        # 1. tool_error_kinds classification + middleware aggregation
        self.assertEqual(_classify_tool_error_kind("exit_1"), "caller_exit")
        self.assertEqual(_classify_tool_error_kind("exit_128"), "caller_exit")
        self.assertEqual(_classify_tool_error_kind("timed_out"), "timed_out")
        self.assertEqual(_classify_tool_error_kind("busy"), "busy")
        self.assertEqual(_classify_tool_error_kind("exception:RuntimeError"), "gateway_exception")

        err_counts: dict[str, int] = {}
        err_kinds: dict[str, dict[str, int]] = {}
        mw = _GatewayActivityMiddleware(
            on_activity=lambda: None,
            tool_counts={},
            tool_error_counts=err_counts,
            tool_latency={},
            error_counter=[0],
            recent_calls=deque(maxlen=10),
            tool_error_kinds=err_kinds,
        )

        async def _run_mw() -> None:
            for payload in (
                {"ok": False, "exit_code": 2},
                {"ok": False, "timed_out": True},
                {"ok": False, "busy": True},
            ):
                ctx = SimpleNamespace(message=SimpleNamespace(name="shell_run", arguments={"command": "x"}))
                res = ToolResult(content=[TextContent(type="text", text=json.dumps(payload))], is_error=True)

                async def _next(_c, r=res):
                    return r

                await mw.on_call_tool(ctx, _next)

            ctx_exc = SimpleNamespace(message=SimpleNamespace(name="read_file", arguments={"path": "x"}))

            async def _boom(_c):
                raise RuntimeError("boom")

            with self.assertRaises(RuntimeError):
                await mw.on_call_tool(ctx_exc, _boom)

        asyncio.run(_run_mw())
        self.assertEqual(err_counts, {"shell_run": 3, "read_file": 1})
        self.assertEqual(
            err_kinds,
            {
                "shell_run": {"caller_exit": 1, "timed_out": 1, "busy": 1},
                "read_file": {"gateway_exception": 1},
            },
        )

        # 2. error_report.py filters web-other HTTP 404 scan noise by default
        spec = importlib.util.spec_from_file_location(
            "error_report_v20",
            Path(__file__).resolve().parent.parent / "scripts" / "error_report.py",
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            err_file = Path(td) / "errors.jsonl"
            now = time.time()
            rows = [
                {"ts": now, "layer": "http", "source": "web-other", "status": 404, "error_kind": "http_404", "path": "/.git/config"},
                {"ts": now, "layer": "http", "source": "web-other", "status": 500, "error_kind": "http_500", "path": "/mcp"},
                {"ts": now, "layer": "tool", "source": "gemini-web", "tool": "shell_run", "error_kind": "timed_out"},
            ]
            err_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            default_evs = mod.load_error_events(err_file, hours=24.0, web_only=True, now_ts=now + 5)
            self.assertEqual(len(default_evs), 2)
            all_web_evs = mod.load_error_events(
                err_file, hours=24.0, web_only=True, include_scan_404=True, now_ts=now + 5
            )
            self.assertEqual(len(all_web_evs), 3)

        # 3. read_file(outline=True) parses .pyw via Python AST
        pyw_path = Path(__file__).resolve().parent.parent / "scripts" / "tunnel_supervisor.pyw"
        outline_res = _extract_code_outline(pyw_path, max_chars=8000)
        self.assertTrue(outline_res.get("ok"), outline_res)
        self.assertEqual(outline_res.get("mode"), "outline")
        self.assertGreater(outline_res.get("symbol_count", 0), 0)

        # 4. shell_run(command="", session="default") polls sole busy session across rotated Mcp-Session-Id
        pool = ConPTYShellPool(idle_timeout_sec=60.0)
        pipe = ImagePipeline(public_base_url="https://example.com", upload_base_url="", upload_token="t")
        mcp = FastMCP(name="ut-v20-poll")
        register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
        def _fake_ctx(sid: str):
            req = SimpleNamespace(headers={"mcp-session-id": sid})
            return SimpleNamespace(request_context=SimpleNamespace(request=req), report_progress=None)

        async def _run_poll_rotation() -> None:
            shell_tool = await mcp.get_tool("shell_run")
            fn = shell_tool.fn
            ctx_a = _fake_ctx("1111aaaa2222bbbb")
            ctx_b = _fake_ctx("3333cccc4444dddd")
            r_to = await fn(
                command="Start-Sleep -Milliseconds 1200; Write-Output 'poll_rotated_done'",
                session="default",
                timeout_sec=0.5,
                ctx=ctx_a,
            )
            self.assertFalse(r_to.get("ok"), r_to)
            self.assertTrue(r_to.get("timed_out"), r_to)
            r_poll = await fn(command="", session="default", ctx=ctx_b)
            self.assertTrue(r_poll.get("ok"), r_poll)
            self.assertEqual(r_poll.get("session"), "default")
            self.assertIn("poll_rotated_done", r_poll.get("output", ""), r_poll)
            self.assertNotIn("default__3333cccc4444", pool.status()["session_names"])

        try:
            asyncio.run(_run_poll_rotation())
        finally:
            asyncio.run(pipe.aclose())
            pool.close_all()


if __name__ == "__main__":
    unittest.main()
