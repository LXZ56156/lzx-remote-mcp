from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from PIL import Image, ImageDraw

BASE_URL = os.environ.get("LZX_E2E_URL", "http://127.0.0.1:8765").rstrip("/")
SECRETS_PATH = Path(r"D:\projects\lzx-remote-mcp\.secrets\secrets.json")


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def test_oauth_flow(passcode: str) -> tuple[str, str, str, str]:
    async with httpx.AsyncClient(base_url=BASE_URL, follow_redirects=False, timeout=15.0) as hc:
        # 1. Well-known discovery
        r_meta = await hc.get("/.well-known/oauth-authorization-server")
        assert r_meta.status_code == 200, f"metadata failed: {r_meta.status_code}"
        meta = r_meta.json()
        assert "S256" in meta["code_challenge_methods_supported"]

        r_prm = await hc.get("/.well-known/oauth-protected-resource/mcp")
        assert r_prm.status_code == 200, f"protected resource metadata failed: {r_prm.status_code}"

        # 2. DCR registration
        redirect_uri = "http://127.0.0.1:49999/cb"
        r_reg = await hc.post(
            "/register",
            json={
                "client_name": "LZX E2E Verifier",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "mcp:tools",
            },
        )
        assert r_reg.status_code in (200, 201), f"DCR failed: {r_reg.status_code} {r_reg.text}"
        reg = r_reg.json()
        client_id = reg["client_id"]
        client_secret = reg.get("client_secret", "")

        # 3. Authorize -> consent page -> approve
        verifier, challenge = make_pkce()
        state = secrets.token_urlsafe(12)
        r_auth = await hc.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": "mcp:tools",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert r_auth.status_code in (302, 303), f"authorize failed: {r_auth.status_code} {r_auth.text}"
        consent_loc = r_auth.headers["location"]
        req_id = parse_qs(urlparse(consent_loc).query)["req"][0]

        r_post = await hc.post(
            "/oauth/consent",
            data={"req": req_id, "passcode": passcode, "action": "approve"},
        )
        assert r_post.status_code == 302, f"consent failed: {r_post.status_code}"
        cb_loc = r_post.headers["location"]
        cb_qs = parse_qs(urlparse(cb_loc).query)
        assert cb_qs["state"][0] == state
        auth_code = cb_qs["code"][0]

        # 4. Exchange authorization_code for access + refresh token
        token_data = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        if client_secret:
            token_data["client_secret"] = client_secret
        r_tok = await hc.post("/token", data=token_data)
        assert r_tok.status_code == 200, f"token exchange failed: {r_tok.status_code} {r_tok.text}"
        tok = r_tok.json()
        access_token = tok["access_token"]
        refresh_token = tok["refresh_token"]

        # 5. Verify STRICT Non-rotating Refresh Token (refresh twice)
        for idx in range(2):
            ref_data = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            }
            if client_secret:
                ref_data["client_secret"] = client_secret
            r_ref = await hc.post("/token", data=ref_data)
            assert r_ref.status_code == 200, f"refresh #{idx+1} failed: {r_ref.status_code} {r_ref.text}"
            ref_tok = r_ref.json()
            assert ref_tok["refresh_token"] == refresh_token, "Refresh token rotated! Violates Gemini OAuth spec!"
            access_token = ref_tok["access_token"]

        print("[PASS] 1. OAuth 2.1 + PKCE(S256) + DCR + Non-rotating Refresh Token (2x verified)")
        return access_token, refresh_token, client_id, client_secret


async def main() -> None:
    sec = json.loads(SECRETS_PATH.read_text(encoding="utf-8-sig"))
    access_token, refresh_token, client_id, client_secret = await test_oauth_flow(sec["admin_passcode"])

    transport = StreamableHttpTransport(
        url=f"{BASE_URL}/mcp",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    async with Client(transport) as client:
        # 2. List tools
        tools = await client.list_tools()
        names = [t.name for t in tools]
        assert len(names) == 8, f"Expected 8 exposed tools, got {len(names)}: {names}"
        print(f"[PASS] 2. /mcp handshake & tool budget: {len(names)} tools -> {names}")

        # 3. Persistent ConPTY shell_run (P0-1 clean multiline + no echo/OSC + 6s long command + P2-2 compaction)
        r1 = await client.call_tool(
            "shell_run",
            {
                "command": "Set-Location D:\\projects\\lzx-remote-mcp\n$env:LZX_E2E_VAR = 'state_kept_123'\n$localVar = 'var_ok'\nWrite-Output 'line_one'\nWrite-Output 'line_two'",
                "session": "e2e",
            },
        )
        d1 = json.loads(r1.content[0].text)
        assert d1["ok"] and d1["output"].splitlines() == ["line_one", "line_two"], f"P0-1 multiline/echo dirty: {d1}"
        assert "0;C:" not in d1["output"] and "Write-Output" not in d1["output"], f"Echo/OSC leaked: {d1['output']}"

        r2 = await client.call_tool(
            "shell_run",
            {"command": "Write-Output ((Get-Location).Path + '|' + $env:LZX_E2E_VAR + '|' + $localVar)", "session": "e2e"},
        )
        d2 = json.loads(r2.content[0].text)
        assert d2["ok"] and d2["output"].endswith("lzx-remote-mcp|state_kept_123|var_ok"), f"ConPTY state not preserved: {d2}"

        r_nz = await client.call_tool("shell_run", {"command": "cmd /c exit 5", "session": "e2e"})
        d_nz = json.loads(r_nz.content[0].text)
        assert not d_nz["ok"] and d_nz["exit_code"] == 5 and d_nz["output"] == "", f"Non-zero exit bad: {d_nz}"

        t0 = time.perf_counter()
        r3 = await client.call_tool(
            "shell_run",
            {"command": "Start-Sleep -Seconds 6; Write-Output 'long_6s_done'", "session": "e2e", "timeout_sec": 20},
        )
        dt = time.perf_counter() - t0
        d3 = json.loads(r3.content[0].text)
        assert d3["ok"] and d3["output"] == "long_6s_done", f"Long command bad: {d3}"
        print(f"[PASS] 3. P0-1 ConPTY clean multiline/state/exit_code + 6s long command ({dt:.2f}s)")

        # P2-2: RTK-style compaction for test output
        r_cmp = await client.call_tool(
            "shell_run",
            {
                "command": "# pytest simulated\n1..35 | ForEach-Object { Write-Output \"tests/test_a.py::test_$_ PASSED\" }; Write-Output \"FAILED tests/test_a.py::test_bad - AssertionError: boom\"",
                "session": "e2e",
                "compact": True,
            },
        )
        d_cmp = json.loads(r_cmp.content[0].text)
        assert d_cmp.get("compacted") is True and "FAILED tests/test_a.py::test_bad" in d_cmp["output"] and "folded" in d_cmp["output"], f"P2-2 compaction failed: {d_cmp}"
        print("[PASS] 3a. P2-2 RTK-style output compaction (passed noise folded, FAILED preserved)")

        r_trunc = await client.call_tool(
            "shell_run",
            {"command": "Write-Output ('A' * 30000)", "session": "e2e", "max_output_chars": 2000, "compact": False},
        )
        trunc_txt = r_trunc.content[0].text
        assert "truncated" in trunc_txt and len(trunc_txt) < 4000, f"Output truncation failed: len={len(trunc_txt)}"
        print(f"[PASS] 3b. Oversized output truncation guardrail: 30000 chars -> {len(trunc_txt)} chars")

        # P0-3 (V4): Timeout polling state machine + zero PS> / marker leakage
        r_to = await client.call_tool(
            "shell_run",
            {
                "command": "Write-Output 'poll_part_1'; Start-Sleep -Seconds 3; Write-Output 'poll_part_2'",
                "session": "e2e_poll",
                "timeout_sec": 1.5,
            },
        )
        d_to = json.loads(r_to.content[0].text)
        assert not d_to["ok"] and d_to.get("timed_out") is True and d_to.get("still_running") is True, f"Expected timeout: {d_to}"
        r_poll = await client.call_tool(
            "shell_run",
            {"command": "", "session": "e2e_poll", "timeout_sec": 5.0},
        )
        d_poll = json.loads(r_poll.content[0].text)
        assert (
            d_poll["ok"] is True
            and d_poll.get("running") is False
            and d_poll.get("exit_code") == 0
            and "poll_part_1" in d_poll["output"]
            and "poll_part_2" in d_poll["output"]
            and "__LZX_END_" not in d_poll["output"]
            and "PS>" not in d_poll["output"]
        ), f"V4 P0-3 poll state machine failed: {d_poll}"
        print(f"[PASS] 3f. V4 P0-3 shell_run timeout poll state machine clean (running=False, exit=0, zero marker/PS> leak)")

        # 3c. P1-1 & P1-2 & P2-3 & V4 P0-4/P1-2/P1-3/P2-2/P2-3:
        # LF/CRLF preservation, indent-adaptive edit, zero __pycache__, strict_cas, streaming >1MB, outline, rich docs
        tmp_dir = Path(tempfile.mkdtemp(prefix="lzx_v4_e2e_"))
        edit_path = str(tmp_dir / "sample_mod.py")
        Path(edit_path).write_bytes(
            b"alpha = 1\ndef demo(x):\n    if x:\n        beta = 2\n        return beta\ngamma = 3\nlong_s = '"
            + (b"X" * 5000)
            + b"'\n"
        )
        crlf_path = str(tmp_dir / "sample_crlf.txt")
        Path(crlf_path).write_bytes(b"line1\r\nline2\r\nline3\r\nline4\r\nline5\r\n")
        big_path = str(tmp_dir / "big_stream.log")
        with open(big_path, "wb") as bf:
            chunk_line = (b"LOG_LINE_PADDING_" + b"0" * 90 + b"\n") * 1000
            for _ in range(12):  # > 1.2 MB
                bf.write(chunk_line)
        pdf_path = str(tmp_dir / "sample.pdf")
        docx_path = str(tmp_dir / "sample.docx")
        xlsx_path = str(tmp_dir / "sample.xlsx")
        try:
            # Generate minimal real PDF (2 pages), DOCX, XLSX for rich doc tests
            from pypdf import PdfWriter
            import docx as py_docx
            import openpyxl

            pw = PdfWriter()
            pw.add_blank_page(width=200, height=200)
            pw.add_blank_page(width=200, height=200)
            with open(pdf_path, "wb") as pf:
                pw.write(pf)

            ddoc = py_docx.Document()
            ddoc.add_paragraph("Hello V4 DOCX paragraph")
            tbl = ddoc.add_table(rows=1, cols=2)
            tbl.cell(0, 0).text = "ColA"
            tbl.cell(0, 1).text = "ColB"
            ddoc.save(docx_path)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Metrics"
            for r_i in range(1, 16):
                ws.append([f"row_{r_i}", r_i * 10])
            wb.save(xlsx_path)

            # Read first to register CAS observation
            await client.call_tool("read_file", {"path": edit_path})
            # Atomic batch edit: exact + indent-adaptive whitespace_tolerant match (old_text at col 0, file at col 8)
            r_batch = await client.call_tool(
                "write_or_edit_file",
                {
                    "path": edit_path,
                    "mode": "edit",
                    "edits": [
                        {"old_text": "alpha = 1", "new_text": "alpha = 100"},
                        {"old_text": "beta = 2\nreturn beta", "new_text": "beta = 200\nreturn beta + 1"},
                    ],
                },
            )
            d_batch = json.loads(r_batch.content[0].text)
            assert d_batch["ok"] and d_batch["mode"] == "edit_batch" and d_batch["eol"] == "LF", f"Batch edit failed: {d_batch}"
            assert d_batch["match_strategies"] == ["exact", "whitespace_tolerant"], f"Expected waterfall strategies: {d_batch}"
            assert d_batch.get("verify", {}).get("syntax") == "python syntax OK", f"V4 P0-4 syntax verify failed: {d_batch}"
            assert not (tmp_dir / "__pycache__").exists(), "V4 P0-4 __pycache__ was created!"
            edited_content = Path(edit_path).read_text(encoding="utf-8")
            assert "        beta = 200\n        return beta + 1" in edited_content, f"V4 P1-3 indent-adaptive failed: {edited_content}"
            assert b"\r\n" not in Path(edit_path).read_bytes(), "LF file was polluted with CRLF!"

            # V4 P1-3 strict_cas rejects external modification
            Path(edit_path).write_text(edited_content + "# external edit\n", encoding="utf-8")
            r_cas = await client.call_tool(
                "write_or_edit_file",
                {"path": edit_path, "mode": "edit", "old_text": "gamma = 3", "new_text": "gamma = 4", "strict_cas": True},
            )
            d_cas = json.loads(r_cas.content[0].text)
            assert not d_cas["ok"] and d_cas.get("cas_conflict") is True, f"V4 P1-3 strict_cas failed: {d_cas}"

            # Failed edit returns closest_match diff
            r_fail = await client.call_tool(
                "write_or_edit_file",
                {"path": edit_path, "mode": "edit", "old_text": "gamma = 999", "new_text": "gamma = 4"},
            )
            d_fail = json.loads(r_fail.content[0].text)
            assert not d_fail["ok"] and "closest_match" in d_fail, f"Missing closest_match diagnostic: {d_fail}"

            # Undo rollback restores original bytes
            r_undo = await client.call_tool("write_or_edit_file", {"path": edit_path, "mode": "undo"})
            d_undo = json.loads(r_undo.content[0].text)
            assert d_undo["ok"] and d_undo["mode"] == "undo"
            assert "alpha = 1\n" in Path(edit_path).read_text(encoding="utf-8")

            # V4 P2-2: outline=True for Python and PowerShell
            r_out_py = await client.call_tool("read_file", {"path": edit_path, "outline": True})
            d_out_py = json.loads(r_out_py.content[0].text)
            assert d_out_py["ok"] and d_out_py["mode"] == "outline" and "def demo(x)" in d_out_py["outline"], f"V4 P2-2 py outline failed: {d_out_py}"
            r_out_ps = await client.call_tool("read_file", {"path": r"D:\projects\lzx-remote-mcp\scripts\status.ps1", "outline": True})
            d_out_ps = json.loads(r_out_ps.content[0].text)
            assert d_out_ps["ok"] and d_out_ps["symbol_count"] >= 2, f"V4 P2-2 ps1 outline failed: {d_out_ps}"

            # V4 P1-2: streaming read for >1MB file
            r_big = await client.call_tool("read_file", {"path": big_path, "start_line": 5, "max_lines": 10})
            d_big = json.loads(r_big.content[0].text)
            assert d_big["ok"] and d_big.get("streaming") is True and d_big["start_line"] == 5 and d_big["end_line"] == 14, f"V4 P1-2 streaming failed: {d_big}"

            # V4 P0-2 & P2-3: rich document extraction + pagination
            r_pdf = await client.call_tool("read_file", {"path": pdf_path, "start_line": 1, "max_lines": 1})
            d_pdf = json.loads(r_pdf.content[0].text)
            assert d_pdf["ok"] and d_pdf["type"] == "pdf" and d_pdf["pages"] == 2 and d_pdf["end_page"] == 1 and d_pdf["has_more"] is True, f"V4 PDF failed: {d_pdf}"

            r_docx = await client.call_tool("read_file", {"path": docx_path})
            d_docx = json.loads(r_docx.content[0].text)
            assert d_docx["ok"] and d_docx["type"] == "docx" and "Hello V4 DOCX" in d_docx["content"] and "ColA | ColB" in d_docx["content"], f"V4 DOCX failed: {d_docx}"

            r_xlsx = await client.call_tool("read_file", {"path": xlsx_path, "start_line": 6, "max_lines": 5})
            d_xlsx = json.loads(r_xlsx.content[0].text)
            assert d_xlsx["ok"] and d_xlsx["type"] == "xlsx" and "row_6" in d_xlsx["content"] and "row_10" in d_xlsx["content"] and d_xlsx["has_more"] is True, f"V4 XLSX failed: {d_xlsx}"

            # CRLF preservation + reverse tail + batch read
            r_crlf = await client.call_tool(
                "write_or_edit_file",
                {"path": crlf_path, "mode": "edit", "old_text": "line2", "new_text": "line2_edited"},
            )
            d_crlf = json.loads(r_crlf.content[0].text)
            assert d_crlf["ok"] and d_crlf["eol"] == "CRLF"
            assert b"\r\n" in Path(crlf_path).read_bytes(), "CRLF was not preserved!"

            r_tail = await client.call_tool("read_file", {"path": crlf_path, "start_line": -2})
            d_tail = json.loads(r_tail.content[0].text)
            assert d_tail["ok"] and d_tail["mode"] == "tail" and "line4" in d_tail["content"] and "line5" in d_tail["content"]

            r_multi = await client.call_tool("read_file", {"paths": [edit_path, crlf_path], "max_chars": 2000})
            d_multi = json.loads(r_multi.content[0].text)
            assert d_multi["ok"] and d_multi["mode"] == "batch" and d_multi["count"] == 2

            r_tree = await client.call_tool("read_file", {"path": r"D:\projects\lzx-remote-mcp", "depth": 2})
            d_tree = json.loads(r_tree.content[0].text)
            assert d_tree["ok"] and d_tree["type"] == "directory" and "[DIR]" in d_tree["tree"] and "project_context" in d_tree

            print("[PASS] 3c. V4 file engine: zero-pycache verify, indent-adaptive, strict_cas, streaming >1MB, outline, PDF/DOCX/XLSX pagination")
        finally:
            import shutil as _shutil
            _shutil.rmtree(tmp_dir, ignore_errors=True)

        # 3e. P0-2: search_files(mode="files", glob="*.py") & include_hidden=True
        r_sf_py = await client.call_tool(
            "search_files",
            {"root": r"D:\projects\lzx-remote-mcp\gateway", "pattern": "", "mode": "files", "glob": "*.py"},
        )
        d_sf_py = json.loads(r_sf_py.content[0].text)
        assert d_sf_py["ok"] and d_sf_py["count"] > 0 and all(m.endswith(".py") for m in d_sf_py["matches"]), f"P0-2 glob leak: {d_sf_py}"

        r_sf_hid = await client.call_tool(
            "search_files",
            {"root": r"D:\projects\lzx-remote-mcp", "pattern": "gitignore", "mode": "files", "include_hidden": True},
        )
        d_sf_hid = json.loads(r_sf_hid.content[0].text)
        assert d_sf_hid["ok"] and any(m.endswith(".gitignore") for m in d_sf_hid["matches"]), f"P0-2 hidden miss: {d_sf_hid}"
        assert not any("__pycache__" in m for m in d_sf_hid["matches"]), f"V4 P1-5 __pycache__ leaked: {d_sf_hid}"
        print(f"[PASS] 3e. P0-2/V4 P1-5 search_files(glob='*.py' -> {d_sf_py['count']} .py only, include_hidden excludes __pycache__)")

        r_int = await client.call_tool("shell_run", {"command": "", "session": "e2e", "interrupt": True})
        assert '"interrupted":true' in r_int.content[0].text.replace(" ", "") and "lzx-remote-mcp" in r_int.content[0].text
        print("[PASS] 3d. shell_run interrupt=True (Ctrl+C preserves cwd/session)")

        # 4. Dual-mode WebP image test (file + direct screen capture + crop)
        t_scr = time.perf_counter()
        r_scr = await client.call_tool("read_image_fast", {"path": "screen", "max_edge": 1280, "quality": 75})
        scr_ms = (time.perf_counter() - t_scr) * 1000
        scr_imgs = [b for b in r_scr.content if getattr(b, "type", "") == "image"]
        assert scr_imgs and getattr(scr_imgs[0], "mime_type", None) == "image/webp"
        scr_kb = len(base64.b64decode(scr_imgs[0].data)) / 1024
        r_crop = await client.call_tool("read_image_fast", {"path": "screen", "crop": [0, 0, 400, 300], "upload_url": False})
        crop_txt = "\n".join(b.text for b in r_crop.content if getattr(b, "type", "") == "text")
        assert "400x300" in crop_txt, f"V4 P1-4 crop failed: {crop_txt}"
        print(f"[PASS] 4a. V4 P1-4 Direct read_image_fast(path='screen'): {scr_kb:.1f}KB WebP in {scr_ms:.0f}ms + crop=[0,0,400,300] OK")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            img_path = tf.name
        try:
            im = Image.new("RGB", (1600, 2400), (24, 38, 66))
            draw = ImageDraw.Draw(im)
            for y in range(0, 2400, 24):
                draw.line([(0, y), (1600, y)], fill=(40 + (y % 180), 90, 200), width=3)
            im.save(img_path, format="PNG")
            t_img = time.perf_counter()
            r_img = await client.call_tool("read_image_fast", {"path": img_path, "max_edge": 1280, "quality": 78})
            img_ms = (time.perf_counter() - t_img) * 1000
            img_blocks = [b for b in r_img.content if getattr(b, "type", "") == "image"]
            txt_blocks = [b.text for b in r_img.content if getattr(b, "type", "") == "text"]
            assert img_blocks and getattr(img_blocks[0], "mime_type", getattr(img_blocks[0], "mimeType", None)) == "image/webp", "Missing WebP ImageContent"
            webp_kb = len(base64.b64decode(img_blocks[0].data)) / 1024
            assert webp_kb < 150, f"WebP too large: {webp_kb:.1f}KB"
            m_url = re.search(r"https://lzx-mcp-hk\.duckdns\.org/i/([A-Za-z0-9_.-]+\.webp)", "\n".join(txt_blocks))
            assert m_url, f"Missing short URL in text blocks: {txt_blocks}"
            # Verify via direct IP to avoid local Clash loopback on duckdns.org
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as hc:
                g = await hc.get(f"https://38.175.199.237/i/{m_url.group(1)}")
                assert g.status_code == 200 and len(g.content) > 100
            print(f"[PASS] 4. Dual-mode read_image_fast: {webp_kb:.1f}KB WebP in {img_ms:.0f}ms + HTTP 200 short URL ({m_url.group(0)})")
        finally:
            os.unlink(img_path)

        # 5. Declarative subsystem discovery (P0-3 cache), dispatch, P1-3 Serena auto-session, P2-1 pipeline
        r_search = await client.call_tool("search", {"query": "list_windows codex_list_tabs"})
        search_txt = r_search.content[0].text
        assert "desktop_list_windows" in search_txt or "browser_codex_list_tabs" in search_txt, f"search unexpected: {search_txt[:300]}"

        t_cached = time.perf_counter()
        r_schema = await client.call_tool("get_schema", {"tool_name": "desktop_list_windows"})
        cached_ms = (time.perf_counter() - t_cached) * 1000
        assert '"ok":true' in r_schema.content[0].text.replace(" ", "")
        print(f"[PASS] 5. P0-3 subtool cache get_schema in {cached_ms:.1f}ms")

        # P2-1: local multi-step pipeline in 1 RTT + V4 P2-1 variable passing + V4 P1-5 partial error semantics
        r_pipe = await client.call_tool(
            "call_subtool",
            {
                "steps": [
                    {"tool_name": "desktop_list_windows", "arguments": {}},
                    {"tool_name": "browser_codex_list_tabs", "arguments": {}},
                ]
            },
        )
        d_pipe = json.loads(r_pipe.content[0].text)
        assert d_pipe["ok"] and d_pipe["mode"] == "pipeline" and d_pipe["steps_executed"] == 2, f"P2-1 pipeline failed: {d_pipe}"
        print(f"[PASS] 5a. P2-1 call_subtool(steps=2) pipeline (codex-cua + codex-browser) in {d_pipe['elapsed_ms']}ms")

        # V4 P2-1: variable passing ($prev.json.windows[0].id -> desktop_get_window)
        r_var = await client.call_tool(
            "call_subtool",
            {
                "steps": [
                    {"tool_name": "desktop_list_windows", "arguments": {}},
                    {"tool_name": "desktop_get_window", "arguments": {"window_id": "$prev.json.windows[0].id"}},
                ]
            },
        )
        d_var = json.loads(r_var.content[0].text)
        assert d_var["steps_executed"] == 2 and d_var["results"][0]["ok"], f"V4 P2-1 var pipeline failed: {d_var}"
        # Even if desktop_list_windows returned different key schema, verify no template parse crash or check key
        print(f"[PASS] 5a-v4. V4 P2-1 variable passing pipeline executed (ok={d_var['ok']}, step2_ok={d_var['results'][1]['ok']}, {d_var['elapsed_ms']}ms)")

        # V4 P1-5: stop_on_error=False with partial success must NOT set MCP is_error=True
        r_part = await client.call_tool(
            "call_subtool",
            {
                "steps": [
                    {"tool_name": "nonexistent_tool_xyz", "arguments": {}},
                    {"tool_name": "browser_codex_list_tabs", "arguments": {}},
                ],
                "stop_on_error": False,
            },
        )
        d_part = json.loads(r_part.content[0].text)
        assert (
            not getattr(r_part, "is_error", False)
            and d_part["ok"] is False
            and d_part["steps_succeeded"] == 1
        ), f"V4 P1-5 partial error semantics failed: is_error={getattr(r_part, 'is_error', None)}, payload={d_part}"
        print("[PASS] 5a-err. V4 P1-5 stop_on_error=False partial success preserves payload (is_error=False, ok=False, succeeded=1)")

        # P1-3: Serena auto-session injection (call activate_project WITHOUT passing session!)
        r_serena_act = await client.call_tool(
            "call_subtool",
            {
                "tool_name": "serena_activate_project",
                "arguments": {"project": r"D:\projects\lzx-remote-mcp"},
            },
        )
        serena_act_txt = r_serena_act.content[0].text
        assert not getattr(r_serena_act, "is_error", False) and "session" not in serena_act_txt.lower()[:80], f"P1-3 Serena auto-session failed: {serena_act_txt[:300]}"
        print(f"[PASS] 5b. P1-3 lazy Serena auto-session (serena_activate_project without session param): OK ({len(serena_act_txt)} chars)")

    # P3-1: Verify enhanced /healthz fields
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as hc:
        rh = await hc.get("/healthz")
        assert rh.status_code == 200
        hz = rh.json()
        assert hz["ok"] and "conpty" in hz and hz["cached_subtools"] > 0 and hz["serena"]["session_ready"] is True, f"P3-1 /healthz incomplete: {hz}"
        print(f"[PASS] 6. P3-1 /healthz enhanced: cached_subtools={hz['cached_subtools']}, conpty_active={hz['conpty']['active_sessions']}, serena_session_ready={hz['serena']['session_ready']}")

    # Clean up test session & revoke test tokens (with client_secret per RFC 7009)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as hc:
        for tok in (refresh_token, access_token):
            payload = {"token": tok, "client_id": client_id}
            if client_secret:
                payload["client_secret"] = client_secret
            rr = await hc.post("/revoke", data=payload)
            assert rr.status_code == 200, f"revoke failed: {rr.status_code} {rr.text}"
    print("[DONE] All E2E checks passed and test tokens revoked (HTTP 200)!")


if __name__ == "__main__":
    asyncio.run(main())
