from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastmcp import FastMCP
from gateway import core_tools
from gateway.lazy_serena import LazySerenaManager
from gateway.oauth_provider import PersistentNonRotatingOAuthProvider
from gateway.server import _GatewayActivityMiddleware, _OriginGuardASGI, _resolve_step_templates
from gateway.shell_pool import ConPTYShellPool


class _DummyImagePipeline:
    async def process_image_bytes(self, raw_bytes: bytes, **_kwargs):
        from PIL import Image
        import io

        with Image.open(io.BytesIO(raw_bytes)) as im:
            im.verify()
        return MagicMock(type="image"), "ok", {}

    async def process_pil_image(self, im, **_kwargs):
        return MagicMock(type="image"), "ok", {}


async def _build_core_tools_map() -> dict[str, object]:
    mcp = FastMCP("test-v9-core")
    pool = ConPTYShellPool()
    core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
    tools = await mcp.list_tools()
    return {t.name: t for t in tools}, mcp, pool


class TestV9SecurityAndBoundaries(unittest.TestCase):
    def test_p0_2_extended_length_secret_path_blocked(self) -> None:
        secrets_file = ROOT / ".secrets" / "secrets.json"
        ext_backslash = Path(f"\\\\?\\{secrets_file}")
        ext_slash = Path(f"//?/{secrets_file.as_posix()}")
        self.assertTrue(core_tools._is_blocked_secret_path(secrets_file))
        self.assertTrue(core_tools._is_blocked_secret_path(ext_backslash))
        self.assertTrue(core_tools._is_blocked_secret_path(ext_slash))

    def test_p0_1_search_files_blocks_secrets_and_glob_override(self) -> None:
        async def _run() -> None:
            mcp = FastMCP("test-v9-search")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                # 1. Direct root pointing into .secrets
                r1 = await mcp.call_tool(
                    "search_files",
                    {
                        "root": str(ROOT / ".secrets" / "secrets.json"),
                        "pattern": "admin_passcode",
                        "mode": "content",
                    },
                )
                d1 = json.loads(r1.content[0].text)
                self.assertFalse(d1["ok"])
                self.assertIn(".secrets", d1.get("error", ""))

                # 2. Root = project dir with glob trying to override !.secrets
                r2 = await mcp.call_tool(
                    "search_files",
                    {
                        "root": str(ROOT),
                        "pattern": "admin_passcode",
                        "mode": "content",
                        "include_hidden": True,
                        "glob": ".secrets/**",
                    },
                )
                d2 = json.loads(r2.content[0].text)
                for m in d2.get("matches", []):
                    self.assertNotIn("secrets.json", m.lower())
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_p0_2_and_p2_5_read_image_fast_blocks_secrets_and_corrupt_image(self) -> None:
        async def _run() -> None:
            mcp = FastMCP("test-v9-img")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                r_sec = await mcp.call_tool(
                    "read_image_fast",
                    {"path": str(ROOT / ".secrets" / "secrets.json")},
                )
                self.assertTrue(r_sec.is_error)
                self.assertIn(".secrets", r_sec.content[0].text)

                r_bad = await mcp.call_tool(
                    "read_image_fast",
                    {"path": str(ROOT / "README.md")},
                )
                self.assertTrue(r_bad.is_error)
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_p1_4_step_templates_charclass_whitespace_and_no_double_eval(self) -> None:
        # 1. Character class containing ')'
        out1 = _resolve_step_templates(
            "$prev.re([^)]+)",
            [{"text": "abc)def", "json": None}],
        )
        self.assertEqual(out1, "abc")

        # 2. Quoted regex with leading spaces
        out2 = _resolve_step_templates(
            r'$prev.re( "a\)b" )',
            [{"text": "xxa)byy", "json": None}],
        )
        self.assertEqual(out2, "a)b")

        # 3. No double evaluation when previous output contains template-like syntax
        out3 = _resolve_step_templates(
            "$prev.re((.*))",
            [{"text": "literal $prev.int value", "json": None}],
        )
        self.assertEqual(out3, "literal $prev.int value")

        # 4. Mixed .re() and .json in same string
        out4 = _resolve_step_templates(
            "id=$prev.re(id=([^,]+)),n=$steps[0].json.count",
            [{"text": "id=foo,bar", "json": {"count": 42}}],
        )
        self.assertEqual(out4, "id=foo,n=42")

    def test_p1_6_write_or_edit_edge_cases(self) -> None:
        # 1. Reject empty old_text
        upd, cnt, strat, err = core_tools._apply_edit_waterfall("abc", "", "X", replace_all=True)
        self.assertIsNone(upd)
        self.assertEqual(cnt, 0)
        self.assertIsNotNone(err)

        async def _run() -> None:
            mcp = FastMCP("test-v9-write")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                with tempfile.TemporaryDirectory() as td:
                    td_path = Path(td)
                    # 2. Relative path write -> delete -> undo restores file
                    f_rel = td_path / "undo_deleted.txt"
                    orig_cwd = os.getcwd()
                    try:
                        os.chdir(td_path)
                        r_w1 = await mcp.call_tool(
                            "write_or_edit_file",
                            {"path": "undo_deleted.txt", "mode": "write", "content": "v1\n", "verify": False},
                        )
                        self.assertTrue(json.loads(r_w1.content[0].text)["ok"])
                        r_w2 = await mcp.call_tool(
                            "write_or_edit_file",
                            {"path": "undo_deleted.txt", "mode": "write", "content": "v2\n", "verify": False},
                        )
                        self.assertTrue(json.loads(r_w2.content[0].text)["ok"])
                        f_rel.unlink()
                        r_undo = await mcp.call_tool(
                            "write_or_edit_file",
                            {"path": "undo_deleted.txt", "mode": "undo", "verify": False},
                        )
                        d_undo = json.loads(r_undo.content[0].text)
                        self.assertTrue(d_undo["ok"], f"undo failed after delete: {d_undo}")
                        self.assertEqual(f_rel.read_text(encoding="utf-8"), "v1\n")
                    finally:
                        os.chdir(orig_cwd)

                    # 3. Directory target in write mode & file target in mkdir mode -> graceful error
                    sub_dir = td_path / "adir"
                    sub_dir.mkdir()
                    r_dir_w = await mcp.call_tool(
                        "write_or_edit_file",
                        {"path": str(sub_dir), "mode": "write", "content": "x", "verify": False},
                    )
                    self.assertFalse(json.loads(r_dir_w.content[0].text)["ok"])

                    a_file = td_path / "afile.txt"
                    a_file.write_text("hi", encoding="utf-8")
                    r_file_mk = await mcp.call_tool(
                        "write_or_edit_file",
                        {"path": str(a_file), "mode": "mkdir", "verify": False},
                    )
                    self.assertFalse(json.loads(r_file_mk.content[0].text)["ok"])

                    # 4. XLSX: new custom sheet should not leave orphan default "Sheet"; invalid range should not pollute undo
                    xlsx_p = td_path / "custom.xlsx"
                    r_x1 = await mcp.call_tool(
                        "write_or_edit_file",
                        {
                            "path": f"{xlsx_p}#Sales!A1:B2",
                            "mode": "write",
                            "content": json.dumps([["Item", "Qty"], ["Apple", 5]]),
                            "verify": False,
                        },
                    )
                    self.assertTrue(json.loads(r_x1.content[0].text)["ok"])
                    r_xr = await mcp.call_tool("read_file", {"path": str(xlsx_p)})
                    d_xr = json.loads(r_xr.content[0].text)
                    self.assertEqual(d_xr["sheets"], ["Sales"])

                    undo_before = len(core_tools._UNDO_HISTORY.get(str(xlsx_p.resolve()), []))
                    r_xbad = await mcp.call_tool(
                        "write_or_edit_file",
                        {
                            "path": f"{xlsx_p}#Sales!BADRANGE",
                            "mode": "write",
                            "content": json.dumps([[1, 2]]),
                            "verify": False,
                        },
                    )
                    self.assertFalse(json.loads(r_xbad.content[0].text)["ok"])
                    undo_after = len(core_tools._UNDO_HISTORY.get(str(xlsx_p.resolve()), []))
                    self.assertEqual(undo_before, undo_after)
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_p1_7_batch_read_isolates_corrupt_file(self) -> None:
        async def _run() -> None:
            mcp = FastMCP("test-v9-batch")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                with tempfile.TemporaryDirectory() as td:
                    td_path = Path(td)
                    good = td_path / "good.py"
                    good.write_text("x = 1\n", encoding="utf-8")
                    bad_pdf = td_path / "corrupt.pdf"
                    bad_pdf.write_bytes(b"not a real pdf binary garbage %%%%")

                    r = await mcp.call_tool("read_file", {"paths": [str(good), str(bad_pdf)]})
                    d = json.loads(r.content[0].text)
                    self.assertTrue(d["ok"])
                    self.assertEqual(d["count"], 2)
                    self.assertTrue(d["files"][0]["ok"])
                    self.assertFalse(d["files"][1]["ok"])
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_p2_1_xlsx_range_pagination_hint(self) -> None:
        async def _run() -> None:
            mcp = FastMCP("test-v9-xlsx-page")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                with tempfile.TemporaryDirectory() as td:
                    xlsx_p = Path(td) / "paged.xlsx"
                    rows = [[f"r{i}", i] for i in range(1, 31)]
                    await mcp.call_tool(
                        "write_or_edit_file",
                        {"path": f"{xlsx_p}#Data!A1", "mode": "write", "content": json.dumps(rows), "verify": False},
                    )
                    # Read range A10:B30 with max_lines=5 -> rows 10..14
                    r1 = await mcp.call_tool(
                        "read_file",
                        {"path": f"{xlsx_p}#Data!A10:B30", "start_line": 1, "max_lines": 5},
                    )
                    d1 = json.loads(r1.content[0].text)
                    self.assertTrue(d1["ok"])
                    self.assertIn("start_line=6", d1["content"])
                    # Next page with start_line=6 -> must start at R15
                    r2 = await mcp.call_tool(
                        "read_file",
                        {"path": f"{xlsx_p}#Data!A10:B30", "start_line": 6, "max_lines": 5},
                    )
                    d2 = json.loads(r2.content[0].text)
                    self.assertIn("R15: r15 | 15", d2["content"])
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_p2_2_utf16_bom_read_and_edit_roundtrip(self) -> None:
        async def _run() -> None:
            mcp = FastMCP("test-v9-utf16")
            pool = ConPTYShellPool()
            core_tools.register_core_tools(mcp, shell_pool=pool, image_pipeline=_DummyImagePipeline())
            try:
                with tempfile.TemporaryDirectory() as td:
                    f = Path(td) / "utf16le.txt"
                    f.write_bytes("hello 世界\r\nline2\r\n".encode("utf-16"))
                    r = await mcp.call_tool("read_file", {"path": str(f)})
                    d = json.loads(r.content[0].text)
                    self.assertTrue(d["ok"])
                    self.assertIn("hello 世界", d["content"])
                    self.assertNotIn("\x00", d["content"])

                    r_ed = await mcp.call_tool(
                        "write_or_edit_file",
                        {"path": str(f), "mode": "edit", "old_text": "世界", "new_text": "World", "verify": False},
                    )
                    self.assertTrue(json.loads(r_ed.content[0].text)["ok"])
                    raw = f.read_bytes()
                    self.assertTrue(raw.startswith(b"\xff\xfe"))
                    self.assertEqual(raw.decode("utf-16"), "hello World\r\nline2\r\n")
            finally:
                pool.close_all()

        asyncio.run(_run())


class TestV9ConcurrencyAndOAuth(unittest.TestCase):
    def test_p1_1_and_p2_3_oauth_consent_toctou_and_rate_limit_cleanup(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "oauth.sqlite3"
                prov = PersistentNonRotatingOAuthProvider(
                    db_path=db_path,
                    base_url="https://example.test",
                    admin_passcode="secret-pass",
                )
                # P2-3: _is_rate_limited must not grow dict for clean IPs
                now = time.time()
                for i in range(100):
                    self.assertFalse(prov._is_rate_limited(f"10.0.0.{i}", now))
                self.assertEqual(len(prov._failed_consent_attempts), 0)

                # P1-1: concurrent consent POST for same req_id -> only 1 succeeds
                req_id = "req_concurrent_1"
                params_json = json.dumps(
                    {
                        "redirect_uri": "http://127.0.0.1:49999/cb",
                        "state": "st1",
                        "scopes": ["mcp:tools"],
                        "code_challenge": "abc",
                        "redirect_uri_provided_explicitly": True,
                        "resource": "https://example.test/mcp",
                    }
                )
                with prov._conn() as conn:
                    conn.execute(
                        "INSERT INTO oauth_pending (req_id, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                        (req_id, "cid_1", params_json, time.time() + 300),
                    )

                class _FakeReq:
                    method = "POST"
                    headers = {}
                    client = SimpleNamespace(host="127.0.0.1")

                    async def form(self):
                        return {"req": req_id, "passcode": "secret-pass", "action": "approve"}

                r1, r2 = await asyncio.gather(
                    prov._handle_consent(_FakeReq()),
                    prov._handle_consent(_FakeReq()),
                )
                statuses = sorted([r1.status_code, r2.status_code])
                self.assertEqual(statuses, [302, 400])

        asyncio.run(_run())

    def test_p1_5_serena_concurrent_retry_no_cascade_restart(self) -> None:
        async def _run() -> None:
            mgr = LazySerenaManager(
                command="uv",
                args=[],
                env={},
                cache_path=ROOT / "configs" / "lzx" / "serena-tools-cache.json",
                idle_timeout_sec=900.0,
            )
            start_calls = 0

            class _FakeClient:
                def __init__(self, cid: int) -> None:
                    self.cid = cid
                    self.closed = False

                async def call_tool(self, name: str, args: dict, raise_on_error: bool = False):
                    if self.cid == 1:
                        await asyncio.sleep(0.05)
                        raise RuntimeError("simulated pipe break")
                    return SimpleNamespace(content=[], structured_content=None, is_error=False)

                async def __aexit__(self, *args):
                    self.closed = True

            async def _fake_ensure_started():
                nonlocal start_calls
                if mgr._client is None:
                    start_calls += 1
                    mgr._client = _FakeClient(start_calls)
                return mgr._client

            async def _fake_shutdown(reclaimed: bool = False):
                if mgr._client is not None:
                    await mgr._client.__aexit__(None, None, None)
                    mgr._client = None

            mgr._ensure_started_locked = _fake_ensure_started  # type: ignore[method-assign]
            mgr._shutdown_locked = _fake_shutdown  # type: ignore[method-assign]

            r1, r2 = await asyncio.gather(
                mgr.call_tool("find_symbol", {}),
                mgr.call_tool("find_symbol", {}),
            )
            self.assertFalse(r1.is_error)
            self.assertFalse(r2.is_error)
            # Initial start (1) + single recovery restart (2) = 2 total starts, NOT 3+
            self.assertEqual(start_calls, 2)

        asyncio.run(_run())

    def test_p1_2_and_p1_3_shell_bad_cwd_and_exit_not_timed_out(self) -> None:
        async def _run() -> None:
            pool = ConPTYShellPool()
            try:
                # P1-2: nonexistent cwd must fail, not silently run in old cwd
                r_bad = await pool.run(
                    command="Write-Output SHOULD_NOT_RUN",
                    session="v9_cwd",
                    cwd=r"D:\nonexistent_dir_v9_99999",
                    timeout_sec=10.0,
                )
                self.assertFalse(r_bad["ok"], f"Expected failure for invalid cwd: {r_bad}")
                self.assertNotIn("SHOULD_NOT_RUN", r_bad.get("output", ""))

                # P1-3: `exit 0` must NOT report timed_out=True
                r_exit = await pool.run(
                    command="exit 0",
                    session="v9_exit",
                    timeout_sec=5.0,
                )
                self.assertFalse(r_exit.get("timed_out", False), f"exit 0 misreported as timed_out: {r_exit}")
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_v10_secret_redactor_and_protected_write_dirs(self) -> None:
        sample = (
            "normal_code = 'hello_world_12345'\n"
            "gh = 'ghp_1234567890abcdefghij1234567890abcd'\n"
            "openai = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'\n"
            "aws = 'AKIAIOSFODNN7EXAMPLE'\n"
            "auth = 'Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0'\n"
            "OPENAI_API_KEY=my_super_secret_env_value_99\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
        )
        redacted, count = core_tools.redact_secrets_text(sample)
        self.assertGreaterEqual(count, 6)
        self.assertIn("normal_code = 'hello_world_12345'", redacted)
        self.assertNotIn("ghp_1234567890", redacted)
        self.assertNotIn("sk-proj-abcdef", redacted)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", redacted)
        self.assertNotIn("my_super_secret_env_value_99", redacted)
        self.assertNotIn("MIIEpAIBAAKCAQEA", redacted)
        self.assertIn("[REDACTED:GITHUB_TOKEN]", redacted)
        self.assertIn("[REDACTED:PRIVATE_KEY]", redacted)

        # Protected write directories
        ssh_target = Path.home() / ".ssh" / "authorized_keys"
        self.assertIsNotNone(core_tools._is_protected_write_path(ssh_target))
        if os.name == "nt":
            sys32_target = Path(r"C:\Windows\System32\drivers\etc\hosts")
            self.assertIsNotNone(core_tools._is_protected_write_path(sys32_target))

    def test_v10_origin_guard_and_audit_jsonl(self) -> None:
        async def _run() -> None:
            called = 0

            async def _dummy_app(scope, receive, send):
                nonlocal called
                called += 1
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})

            guard = _OriginGuardASGI(
                _dummy_app,
                allowed_origins={"https://lzx-mcp-hk.duckdns.org", "https://gemini.google.com"},
            )

            async def _invoke(origin: str | None) -> int:
                status_box: list[int] = []
                hdrs = [(b"origin", origin.encode())] if origin is not None else []

                async def _send(msg):
                    if msg["type"] == "http.response.start":
                        status_box.append(msg["status"])

                await guard({"type": "http", "headers": hdrs}, AsyncMock(), _send)
                return status_box[0]

            self.assertEqual(await _invoke(None), 200)
            self.assertEqual(await _invoke("https://gemini.google.com"), 200)
            self.assertEqual(await _invoke("http://127.0.0.1:8765"), 200)
            self.assertEqual(await _invoke("https://evil.example.com"), 403)
            self.assertEqual(called, 3)

            # Audit logger JSONL capture
            from collections import deque
            import logging

            records: list[str] = []

            class _ListHandler(logging.Handler):
                def emit(self, record):
                    records.append(self.format(record))

            alog = logging.getLogger("test.v10.audit")
            alog.handlers.clear()
            alog.setLevel(logging.INFO)
            alog.propagate = False
            alog.addHandler(_ListHandler())

            mw = _GatewayActivityMiddleware(
                lambda: None,
                {},
                {},
                {},
                [0],
                deque(maxlen=10),
                audit_logger=alog,
            )
            ctx = SimpleNamespace(message=SimpleNamespace(name="read_file", arguments={"path": "a.py", "token": "xyz"}))
            await mw.on_call_tool(ctx, AsyncMock(return_value="ok"))
            self.assertEqual(len(records), 1)
            parsed = json.loads(records[0])
            self.assertEqual(parsed["tool"], "read_file")
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["args"]["token"], "***")
            self.assertIn("ts_iso", parsed)

        asyncio.run(_run())

    def test_v10_shell_progress_callback(self) -> None:
        async def _run() -> None:
            pool = ConPTYShellPool()
            ticks: list[tuple[float, float, str]] = []

            async def _on_prog(p: float, total: float, msg: str) -> None:
                ticks.append((p, total, msg))

            try:
                res = await pool.run(
                    command="Start-Sleep -Seconds 4; Write-Output DONE_PROG",
                    session="v10_prog",
                    timeout_sec=12.0,
                    on_progress=_on_prog,
                )
                self.assertTrue(res["ok"], f"progress shell_run failed: {res}")
                self.assertIn("DONE_PROG", res["output"])
                self.assertGreaterEqual(len(ticks), 1, "Expected at least 1 progress heartbeat after 3s")
            finally:
                pool.close_all()

        asyncio.run(_run())

    def test_v10_audit_fixes_regression(self) -> None:
        from gateway.server import _summarize_args
        from gateway.shell_pool import strip_ansi

        # 1. Read vs Write directory protection separation
        ssh_target = Path.home() / ".ssh" / "id_rsa"
        self.assertIn("Read access denied", core_tools._is_protected_read_path(ssh_target) or "")
        self.assertIn("Write access denied", core_tools._is_protected_write_path(ssh_target) or "")
        if os.name == "nt":
            sys32_hosts = Path(r"C:\Windows\System32\drivers\etc\hosts")
            self.assertIsNone(core_tools._is_protected_read_path(sys32_hosts))
            self.assertIn("Write access denied", core_tools._is_protected_write_path(sys32_hosts) or "")

        # 2. _summarize_args redacts secrets inside command/content strings before truncation
        summarized = _summarize_args(
            {
                "command": "echo sk-proj-1234567890abcdef1234567890abcdef1234567890abcdef",
                "content": "ghp_1234567890abcdefghijklmnop",
            }
        )
        self.assertNotIn("sk-proj-", summarized["command"])
        self.assertIn("[REDACTED:OPENAI_OR_ANTHROPIC_KEY]", summarized["command"])
        self.assertNotIn("ghp_1234", summarized["content"])
        self.assertIn("[REDACTED:GITHUB_TOKEN]", summarized["content"])

        # 3. ANSI_ESCAPE_RE strips DECSC/DECRC and DECKPAM/DECKPNM (\x1B7 \x1B8 \x1B= \x1B>)
        cleaned = strip_ansi("\x1b=\nhello\n\x1b>\x1b7\x1b8")
        self.assertEqual(cleaned, "\nhello\n")

        # 4. PowerShell AST syntax error emits valid UTF-8 (no mojibake replacement char)
        async def _verify_ps1() -> None:
            with tempfile.TemporaryDirectory(prefix="lzx_v10_ps1_") as td:
                bad_ps1 = Path(td) / "bad.ps1"
                bad_ps1.write_text("function Broken {\n  if ($true) {\n    Write-Output 'x'\n}\n", encoding="utf-8")
                report = await core_tools._run_quick_verify(bad_ps1)
                self.assertIn("syntax_error", report)
                self.assertNotIn("\ufffd", report["syntax_error"])

        asyncio.run(_verify_ps1())


if __name__ == "__main__":
    unittest.main()
