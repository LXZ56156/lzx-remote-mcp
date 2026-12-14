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

        # P0-3 (V4) & V5 P1-2: Timeout polling state machine + accurate Stopwatch elapsed_ms + close=True
        r_to = await client.call_tool(
            "shell_run",
            {
                "command": "Write-Output 'poll_part_1'; Start-Sleep -Milliseconds 2500; Write-Output 'poll_part_2'",
                "session": "e2e_poll",
                "timeout_sec": 1.2,
            },
        )
        d_to = json.loads(r_to.content[0].text)
        assert not d_to["ok"] and d_to.get("timed_out") is True and d_to.get("still_running") is True, f"Expected timeout: {d_to}"
        # Wait 4s before polling to verify elapsed_ms does NOT include idle wait time!
        await asyncio.sleep(4.0)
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
            and 2200.0 <= float(d_poll["elapsed_ms"]) <= 3800.0
        ), f"V5 P1-2 poll state machine / elapsed_ms failed: {d_poll}"

        r_close = await client.call_tool("shell_run", {"command": "", "session": "e2e_poll", "close": True})
        d_close = json.loads(r_close.content[0].text)
        assert d_close["ok"] and d_close.get("closed") is True and d_close.get("was_active") is True, f"V5 P1-2 close failed: {d_close}"
        print(f"[PASS] 3f. V5 P1-2 poll accurate elapsed_ms={d_poll['elapsed_ms']}ms (after 4s idle) + close=True OK")

        # V5 P3-1: raw_stdin interactive REPL (python -i)
        r_repl0 = await client.call_tool(
            "shell_run",
            {"command": "python -i -q", "session": "e2e_repl", "timeout_sec": 1.2},
        )
        d_repl0 = json.loads(r_repl0.content[0].text)
        assert d_repl0.get("timed_out") is True and d_repl0.get("still_running") is True, f"REPL start failed: {d_repl0}"
        r_repl1 = await client.call_tool(
            "shell_run",
            {"command": "print('REPL_SUM=' + str(19 + 23))", "session": "e2e_repl", "raw_stdin": True, "timeout_sec": 3.0},
        )
        d_repl1 = json.loads(r_repl1.content[0].text)
        assert d_repl1["ok"] and d_repl1.get("raw_stdin") is True and "REPL_SUM=42" in d_repl1["output"], f"V5 P3-1 raw_stdin failed: {d_repl1}"
        r_repl2 = await client.call_tool(
            "shell_run",
            {"command": "exit()", "session": "e2e_repl", "raw_stdin": True, "timeout_sec": 3.0},
        )
        d_repl2 = json.loads(r_repl2.content[0].text)
        assert d_repl2["ok"] and d_repl2.get("running") is False and d_repl2.get("exit_code") == 0, f"V5 P3-1 REPL exit failed: {d_repl2}"
        await client.call_tool("shell_run", {"command": "", "session": "e2e_repl", "close": True})
        print("[PASS] 3g. V5 P3-1 shell_run(raw_stdin=True) interactive python -i REPL + clean exit()")

        # V5 P3-2: RTK package install compaction
        r_pkg = await client.call_tool(
            "shell_run",
            {
                "command": "# uv pip install simulated\n1..25 | ForEach-Object { Write-Output \"Downloading pkg_$_.whl\" }; Write-Output 'Installed 25 packages in 0.8s'",
                "session": "e2e",
                "compact": True,
            },
        )
        d_pkg = json.loads(r_pkg.content[0].text)
        assert d_pkg.get("compacted") is True and "package progress lines folded" in d_pkg["output"] and "Installed 25 packages" in d_pkg["output"], f"V5 P3-2 pkg compact failed: {d_pkg}"
        print("[PASS] 3h. V5 P3-2 RTK package-install noise folding OK")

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
            ddoc.add_paragraph("Hello V4 DOCX paragraph 1")
            ddoc.add_paragraph("Hello V5 DOCX paragraph 2")
            ddoc.add_paragraph("Hello V5 DOCX paragraph 3")
            tbl = ddoc.add_table(rows=1, cols=2)
            tbl.cell(0, 0).text = "ColA"
            tbl.cell(0, 1).text = "ColB"
            ddoc.save(docx_path)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Metrics"
            for r_i in range(1, 16):
                ws.append([f"row_{r_i}", r_i * 10])
            ws2 = wb.create_sheet("Summary")
            ws2.append(["Key", "Val", "Note"])
            ws2.append(["CPU", 42, "ok"])
            ws2.append(["MEM", 88, "warn"])
            ws2.append(["NET", 12, "good"])
            wb.save(xlsx_path)

            c_path = str(tmp_dir / "driver.c")
            Path(c_path).write_text(
                "struct SensorCfg {\n    int id;\n};\n\nstatic int init_sensor(int bus) {\n    if (bus < 0) {\n        return -1;\n    }\n    return 0;\n}\n",
                encoding="utf-8",
            )
            md_path = str(tmp_dir / "guide.md")
            Path(md_path).write_text(
                "# Top Title\nIntro\n```bash\n# not a heading\n```\n## Section One\nText\n### Sub A\nMore\n",
                encoding="utf-8",
            )
            multi_hit_path = str(tmp_dir / "many_hits.txt")
            Path(multi_hit_path).write_text(
                "\n".join(f"item_{i} CaseToken_{i}" if i % 2 == 0 else f"item_{i} casetoken_{i}" for i in range(1, 16)) + "\n",
                encoding="utf-8",
            )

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

            # V4 P2-2 & V5 P3-2: outline=True for Python, PowerShell, C, and Markdown
            r_out_py = await client.call_tool("read_file", {"path": edit_path, "outline": True})
            d_out_py = json.loads(r_out_py.content[0].text)
            assert d_out_py["ok"] and d_out_py["mode"] == "outline" and "def demo(x)" in d_out_py["outline"], f"V4 P2-2 py outline failed: {d_out_py}"
            r_out_ps = await client.call_tool("read_file", {"path": r"D:\projects\lzx-remote-mcp\scripts\status.ps1", "outline": True})
            d_out_ps = json.loads(r_out_ps.content[0].text)
            assert d_out_ps["ok"] and d_out_ps["symbol_count"] >= 2, f"V4 P2-2 ps1 outline failed: {d_out_ps}"
            r_out_c = await client.call_tool("read_file", {"path": c_path, "outline": True})
            d_out_c = json.loads(r_out_c.content[0].text)
            c_names = [s["name"] for s in d_out_c.get("symbols", [])]
            assert d_out_c["ok"] and "SensorCfg" in c_names and "init_sensor" in c_names and "if" not in c_names, f"V5 P3-2 C outline failed: {d_out_c}"
            r_out_md = await client.call_tool("read_file", {"path": md_path, "outline": True})
            d_out_md = json.loads(r_out_md.content[0].text)
            md_names = [s["name"] for s in d_out_md.get("symbols", [])]
            assert d_out_md["ok"] and md_names == ["Top Title", "Section One", "Sub A"], f"V5 P3-2 MD outline failed: {d_out_md}"

            # V4 P1-2: streaming read for >1MB file
            r_big = await client.call_tool("read_file", {"path": big_path, "start_line": 5, "max_lines": 10})
            d_big = json.loads(r_big.content[0].text)
            assert d_big["ok"] and d_big.get("streaming") is True and d_big["start_line"] == 5 and d_big["end_line"] == 14, f"V4 P1-2 streaming failed: {d_big}"

            # V4 P0-2 & P2-3 & V5 P2-3: rich document extraction + docx pagination + xlsx#Sheet!Range
            r_pdf = await client.call_tool("read_file", {"path": pdf_path, "start_line": 1, "max_lines": 1})
            d_pdf = json.loads(r_pdf.content[0].text)
            assert d_pdf["ok"] and d_pdf["type"] == "pdf" and d_pdf["pages"] == 2 and d_pdf["end_page"] == 1 and d_pdf["has_more"] is True, f"V4 PDF failed: {d_pdf}"

            r_docx = await client.call_tool("read_file", {"path": docx_path, "start_line": 1, "max_lines": 2})
            d_docx = json.loads(r_docx.content[0].text)
            assert d_docx["ok"] and d_docx["type"] == "docx" and d_docx["total_blocks"] == 4 and d_docx["has_more"] is True and "paragraph 2" in d_docx["content"], f"V5 DOCX page 1 failed: {d_docx}"
            r_docx2 = await client.call_tool("read_file", {"path": docx_path, "start_line": 3, "max_lines": 5})
            d_docx2 = json.loads(r_docx2.content[0].text)
            assert d_docx2["ok"] and d_docx2["has_more"] is False and "ColA | ColB" in d_docx2["content"], f"V5 DOCX page 2 failed: {d_docx2}"

            r_xlsx = await client.call_tool("read_file", {"path": xlsx_path, "start_line": 6, "max_lines": 5})
            d_xlsx = json.loads(r_xlsx.content[0].text)
            assert d_xlsx["ok"] and d_xlsx["type"] == "xlsx" and "row_6" in d_xlsx["content"] and "row_10" in d_xlsx["content"] and d_xlsx["has_more"] is True, f"V4 XLSX failed: {d_xlsx}"

            r_xlsx_rng = await client.call_tool("read_file", {"path": f"{xlsx_path}#Summary!A1:C3"})
            d_xlsx_rng = json.loads(r_xlsx_rng.content[0].text)
            assert (
                d_xlsx_rng["ok"]
                and d_xlsx_rng.get("selected_sheet") == "Summary"
                and d_xlsx_rng.get("range") == "A1:C3"
                and "CPU | 42 | ok" in d_xlsx_rng["content"]
                and "NET" not in d_xlsx_rng["content"]
                and "Metrics" not in d_xlsx_rng["content"]
            ), f"V5 P2-3 xlsx#Sheet!Range failed: {d_xlsx_rng}"

            # CRLF preservation + V5 P1-3 append CRLF/atomic/undo + reverse tail + batch read
            r_crlf = await client.call_tool(
                "write_or_edit_file",
                {"path": crlf_path, "mode": "edit", "old_text": "line2", "new_text": "line2_edited"},
            )
            d_crlf = json.loads(r_crlf.content[0].text)
            assert d_crlf["ok"] and d_crlf["eol"] == "CRLF"
            assert b"\r\n" in Path(crlf_path).read_bytes(), "CRLF was not preserved!"

            r_app = await client.call_tool(
                "write_or_edit_file",
                {"path": crlf_path, "mode": "append", "content": "line6\nline7\n"},
            )
            d_app = json.loads(r_app.content[0].text)
            raw_after_app = Path(crlf_path).read_bytes()
            assert d_app["ok"] and d_app.get("eol") == "CRLF" and b"\n" not in raw_after_app.replace(b"\r\n", b""), f"V5 P1-3 append CRLF polluted: {d_app}"
            r_app_undo = await client.call_tool("write_or_edit_file", {"path": crlf_path, "mode": "undo"})
            assert json.loads(r_app_undo.content[0].text)["ok"] and b"line6" not in Path(crlf_path).read_bytes(), "V5 P1-3 append undo failed"

            # V5 P2-1: search_files ignore_case + context_lines + >10 hits in single file
            r_sf_ci = await client.call_tool(
                "search_files",
                {"root": str(tmp_dir), "pattern": "CaseToken", "ignore_case": True, "max_results": 30},
            )
            d_sf_ci = json.loads(r_sf_ci.content[0].text)
            assert d_sf_ci["ok"] and d_sf_ci["count"] == 15, f"V5 P2-1 >10 hits / ignore_case=True failed: {d_sf_ci}"

            r_sf_cs = await client.call_tool(
                "search_files",
                {"root": str(tmp_dir), "pattern": "CaseToken", "ignore_case": False, "context_lines": 1, "max_results": 30},
            )
            d_sf_cs = json.loads(r_sf_cs.content[0].text)
            assert d_sf_cs["ok"] and any("CaseToken_2" in m for m in d_sf_cs["matches"]) and any("-" in m for m in d_sf_cs["matches"]), f"V5 P2-1 case-sensitive/context failed: {d_sf_cs}"

            r_tail = await client.call_tool("read_file", {"path": crlf_path, "start_line": -2})
            d_tail = json.loads(r_tail.content[0].text)
            assert d_tail["ok"] and d_tail["mode"] == "tail" and "line4" in d_tail["content"] and "line5" in d_tail["content"]

            r_multi = await client.call_tool("read_file", {"paths": [edit_path, crlf_path], "max_chars": 2000})
            d_multi = json.loads(r_multi.content[0].text)
            assert d_multi["ok"] and d_multi["mode"] == "batch" and d_multi["count"] == 2

            # V5 P2-2: .secrets skipped in tree + docs_present includes docs/PROGRESS.md
            r_tree = await client.call_tool("read_file", {"path": r"D:\projects\lzx-remote-mcp", "depth": 2})
            d_tree = json.loads(r_tree.content[0].text)
            assert (
                d_tree["ok"]
                and d_tree["type"] == "directory"
                and "[DIR]" in d_tree["tree"]
                and ".secrets" not in d_tree["tree"]
                and "docs/PROGRESS.md" in d_tree.get("project_context", {}).get("docs_present", [])
            ), f"V5 P2-2 tree/.secrets/docs_present failed: {d_tree}"

            print("[PASS] 3c. V5 file/search engine: CRLF append+undo, >10 hits+ignore_case+context, .secrets skip, .c/.md outline, DOCX/XLSX#Sheet!Range")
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

        r_sf_sec = await client.call_tool(
            "search_files",
            {"root": r"D:\projects\lzx-remote-mcp", "pattern": "secrets", "mode": "files", "include_hidden": True},
        )
        d_sf_sec = json.loads(r_sf_sec.content[0].text)
        assert not any(".secrets" in m for m in d_sf_sec.get("matches", [])), f"V5 P2-2 .secrets leaked in search_files: {d_sf_sec}"
        print(f"[PASS] 3e. V5 P2-2 search_files(glob='*.py' -> {d_sf_py['count']} .py, include_hidden excludes __pycache__ & .secrets)")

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
            assert img_blocks and getattr(img_blocks[0], "mime_type", None) == "image/webp", "Missing WebP ImageContent"
            webp_kb = len(base64.b64decode(img_blocks[0].data)) / 1024
            assert webp_kb < 150, f"WebP too large: {webp_kb:.1f}KB"
            m_url = re.search(r"https://lzx-mcp-hk\.duckdns\.org/i/([A-Za-z0-9_.-]+\.webp)", "\n".join(txt_blocks))
            assert m_url, f"Missing short URL in text blocks: {txt_blocks}"
            # Verify ephemeral /i/ short URL via public HTTPS (uses system proxy if configured)
            async with httpx.AsyncClient(timeout=15.0) as hc:
                g = await hc.get(m_url.group(0))
                assert g.status_code == 200 and len(g.content) > 100
            print(f"[PASS] 4. Dual-mode read_image_fast: {webp_kb:.1f}KB WebP in {img_ms:.0f}ms + HTTP 200 short URL ({m_url.group(0)})")
        finally:
            os.unlink(img_path)

        # 5. Declarative subsystem discovery (P0-3 cache + V5 P0-1 browser_codex_user_tabs & codex_finalize), dispatch, P1-3 Serena auto-session, P2-1 pipeline
        r_search = await client.call_tool("search", {"query": "user_tabs"})
        search_txt = r_search.content[0].text
        assert "browser_codex_user_tabs" in search_txt, f"V5 P0-1 browser_codex_user_tabs missing: {search_txt[:300]}"
        r_search_fin = await client.call_tool("search", {"query": "finalize"})
        assert "browser_codex_finalize" in r_search_fin.content[0].text, "browser_codex_finalize missing!"

        t_cached = time.perf_counter()
        r_schema = await client.call_tool("get_schema", {"tool_name": "desktop_list_windows"})
        cached_ms = (time.perf_counter() - t_cached) * 1000
        assert '"ok":true' in r_schema.content[0].text.replace(" ", "")
        print(f"[PASS] 5. V5 P0-1 browser_codex_user_tabs discovered + subtool cache get_schema in {cached_ms:.1f}ms")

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

        # V4 P2-1: variable passing ($prev.json.windows[0].id -> desktop_get_window with native int preservation)
        r_var = await client.call_tool(
            "call_subtool",
            {
                "steps": [
                    {"tool_name": "desktop_list_windows", "arguments": {}},
                    {"tool_name": "desktop_get_window", "arguments": {"id": "$prev.json.windows[0].id"}},
                ]
            },
        )
        d_var = json.loads(r_var.content[0].text)
        assert d_var["ok"] and d_var["steps_executed"] == 2 and d_var["results"][1]["ok"], f"V4 P2-1 var pipeline failed: {d_var}"
        print(f"[PASS] 5a-v4. V4 P2-1 variable passing ($prev.json.windows[0].id -> desktop_get_window int) OK in {d_var['elapsed_ms']}ms")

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

        # V6 regression: P0-1 indent preservation, P1-1 clean Python REPL, P2-1 raw_stdin safety + close e2e session
        v6_tmp = Path(tempfile.mkdtemp(prefix="lzx_v6_e2e_"))
        try:
            v6_py = str(v6_tmp / "indent_test.py")
            await client.call_tool(
                "write_or_edit_file",
                {"path": v6_py, "mode": "write", "content": 'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n'},
            )
            r_v6_ed = await client.call_tool(
                "write_or_edit_file",
                {
                    "path": v6_py,
                    "mode": "edit",
                    "old_text": '  def greet(name: str) -> str:\n      return f"Hello, {name}!"',
                    "new_text": 'def greet(name: str) -> str:\n    return f"Hi, {name}!"',
                },
            )
            d_v6_ed = json.loads(r_v6_ed.content[0].text)
            assert d_v6_ed["ok"] and d_v6_ed.get("match_strategy") == "whitespace_tolerant"
            assert '    return f"Hi, {name}!"' in Path(v6_py).read_text(encoding="utf-8"), "V6 P0-1 indent corrupted!"
        finally:
            import shutil as _shutil_v6
            _shutil_v6.rmtree(v6_tmp, ignore_errors=True)

        # V6 P1-1: clean Python 3.13 REPL without PyREPL echo spam
        await client.call_tool("shell_run", {"command": "python -i -q", "session": "e2e_v6_repl", "timeout_sec": 2})
        r_v6_repl = await client.call_tool("shell_run", {"command": "print(6 * 7)", "session": "e2e_v6_repl", "raw_stdin": True})
        d_v6_repl = json.loads(r_v6_repl.content[0].text)
        assert d_v6_repl["ok"] and "42" in d_v6_repl["output"] and ">>> p>>>" not in d_v6_repl["output"], f"V6 P1-1 PyREPL spam: {d_v6_repl}"
        await client.call_tool("shell_run", {"command": "", "session": "e2e_v6_repl", "close": True})

        # V6 P2-1: close e2e session cleanly so no ConPTY session leaks after test
        r_v6_cls = await client.call_tool("shell_run", {"command": "", "session": "e2e", "close": True})
        d_v6_cls = json.loads(r_v6_cls.content[0].text)
        assert d_v6_cls["ok"] and d_v6_cls.get("closed") is True
        print("[PASS] 5c. V6 regression: P0-1 indent preservation, P1-1 clean PyREPL, P2-1 raw_stdin safety & session cleanup")

        # V7 regression: P0-2 $LASTEXITCODE=$null, P1-4 binary guard, P1-5 .secrets guard
        t_v7_null = time.perf_counter()
        r_v7_null = await client.call_tool(
            "shell_run",
            {"command": "$LASTEXITCODE = $null; Write-Output 'v7_null_rc_ok'", "session": "e2e_v7", "timeout_sec": 5},
        )
        dt_v7_null = (time.perf_counter() - t_v7_null) * 1000
        d_v7_null = json.loads(r_v7_null.content[0].text)
        assert (
            d_v7_null["ok"]
            and d_v7_null.get("exit_code") == 0
            and d_v7_null.get("output") == "v7_null_rc_ok"
            and dt_v7_null < 3500
        ), f"V7 P0-2 $LASTEXITCODE=$null failed: {d_v7_null} ({dt_v7_null:.1f}ms)"
        await client.call_tool("shell_run", {"command": "", "session": "e2e_v7", "close": True})

        v7_bin_dir = Path(tempfile.mkdtemp(prefix="lzx_v7_e2e_"))
        try:
            v7_bin = v7_bin_dir / "sample.bin"
            v7_bin.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff\x00\x00BINARY_PAYLOAD")
            r_v7_bin = await client.call_tool("read_file", {"path": str(v7_bin)})
            d_v7_bin = json.loads(r_v7_bin.content[0].text)
            assert not d_v7_bin["ok"] and d_v7_bin.get("type") == "binary", f"V7 P1-4 binary guard failed: {d_v7_bin}"
        finally:
            import shutil as _shutil_v7
            _shutil_v7.rmtree(v7_bin_dir, ignore_errors=True)
        print(f"[PASS] 5d. V7 regression: $LASTEXITCODE=$null ({dt_v7_null:.0f}ms), binary guard & .secrets guard OK")

        # V8 regression: mkdir/move, native .xlsx range write/read, .ps1 AST verify, sleep_ms + $prev.re(...) pipeline
        v8_dir = Path(tempfile.mkdtemp(prefix="lzx_v8_e2e_"))
        try:
            sub_dir = v8_dir / "nested" / "sub"
            r_mk = await client.call_tool("write_or_edit_file", {"path": str(sub_dir), "mode": "mkdir"})
            d_mk = json.loads(r_mk.content[0].text)
            assert d_mk["ok"] and sub_dir.is_dir(), f"V8 mkdir failed: {d_mk}"

            ps1_src = sub_dir / "check.ps1"
            r_ps1 = await client.call_tool(
                "write_or_edit_file",
                {"path": str(ps1_src), "mode": "write", "content": "function Test-V8 { Write-Output 'ok' }\n"},
            )
            d_ps1 = json.loads(r_ps1.content[0].text)
            assert d_ps1["ok"] and d_ps1.get("verify", {}).get("syntax") == "powershell AST OK", f"V8 ps1 verify failed: {d_ps1}"

            ps1_dst = v8_dir / "moved.ps1"
            r_mv = await client.call_tool(
                "write_or_edit_file",
                {"path": str(ps1_src), "mode": "move", "destination": str(ps1_dst)},
            )
            d_mv = json.loads(r_mv.content[0].text)
            assert d_mv["ok"] and ps1_dst.is_file() and not ps1_src.exists(), f"V8 move failed: {d_mv}"

            xlsx_path = f"{v8_dir / 'sheet.xlsx'}#Metrics!A1:B2"
            r_xw = await client.call_tool(
                "write_or_edit_file",
                {"path": xlsx_path, "mode": "write", "content": json.dumps([["Key", "Val"], ["V8", 200]])},
            )
            d_xw = json.loads(r_xw.content[0].text)
            assert d_xw["ok"] and d_xw.get("cells_written") == 4, f"V8 xlsx write failed: {d_xw}"
            r_xr = await client.call_tool("read_file", {"path": xlsx_path})
            d_xr = json.loads(r_xr.content[0].text)
            assert d_xr["ok"] and "V8 | 200" in d_xr.get("content", ""), f"V8 xlsx read failed: {d_xr}"

            r_pipe_v8 = await client.call_tool(
                "call_subtool",
                {
                    "steps": [
                        {"tool_name": "desktop_list_windows", "arguments": {}},
                        {"sleep_ms": 80},
                        {"tool_name": "browser_codex_doctor", "arguments": {}},
                    ]
                },
            )
            d_pipe_v8 = json.loads(r_pipe_v8.content[0].text)
            assert d_pipe_v8["ok"] and d_pipe_v8.get("steps_executed") == 3, f"V8 sleep_ms pipeline failed: {d_pipe_v8}"
        finally:
            import shutil as _shutil_v8
            _shutil_v8.rmtree(v8_dir, ignore_errors=True)
        print("[PASS] 5e. V8 regression: mkdir/move, .xlsx range write/read, .ps1 AST verify & sleep_ms pipeline OK")

        # V9 regression: bad cwd rejection, invalid sleep_ms handling, corrupt image guard
        r_bad_cwd = await client.call_tool(
            "shell_run",
            {"command": "Write-Output SHOULD_NOT_RUN", "session": "e2e_v9", "cwd": r"D:\nonexistent_v9_e2e_dir"},
        )
        d_bad_cwd = json.loads(r_bad_cwd.content[0].text)
        assert not d_bad_cwd["ok"] and "SHOULD_NOT_RUN" not in d_bad_cwd.get("output", ""), f"V9 bad cwd not rejected: {d_bad_cwd}"
        await client.call_tool("shell_run", {"command": "", "session": "e2e_v9", "close": True})

        r_bad_sleep = await client.call_tool(
            "call_subtool",
            {"steps": [{"sleep_ms": "not_an_int"}], "stop_on_error": True},
            raise_on_error=False,
        )
        d_bad_sleep = json.loads(r_bad_sleep.content[0].text)
        assert not d_bad_sleep["ok"] and d_bad_sleep["results"][0]["ok"] is False, f"V9 bad sleep_ms failed: {d_bad_sleep}"

        r_bad_img = await client.call_tool(
            "read_image_fast",
            {"path": r"D:\projects\lzx-remote-mcp\README.md"},
            raise_on_error=False,
        )
        assert r_bad_img.is_error, f"V9 corrupt/non-image guard failed: {r_bad_img}"
        print("[PASS] 5f. V9 regression: bad cwd, invalid sleep_ms & corrupt image OK")

        # V13 regression: concurrent 'default' shell_run auto-isolation across two stateful Streamable-HTTP sessions
        async def _stateful_init(hc_s: httpx.AsyncClient) -> str:
            r_init = await hc_s.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "e2e-v13-iso", "version": "1.0"},
                    },
                },
            )
            assert r_init.status_code == 200, f"V13 stateful init failed: {r_init.status_code} {r_init.text}"
            sid = r_init.headers.get("mcp-session-id")
            assert sid, "V13 stateful init did not return mcp-session-id"
            await hc_s.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "mcp-session-id": sid,
                },
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            return sid

        async def _stateful_call(hc_s: httpx.AsyncClient, sid: str, req_id: int, arguments: dict) -> dict:
            r_c = await hc_s.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "mcp-session-id": sid,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "shell_run", "arguments": arguments},
                },
            )
            assert r_c.status_code == 200, f"V13 stateful call failed: {r_c.status_code} {r_c.text}"
            raw_txt = r_c.text
            if r_c.headers.get("content-type", "").startswith("text/event-stream"):
                data_lines = [ln[5:].strip() for ln in raw_txt.splitlines() if ln.startswith("data:") and ln[5:].strip()]
                msg = json.loads(data_lines[-1])
            else:
                msg = r_c.json()
            return json.loads(msg["result"]["content"][0]["text"])

        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as hc_iso:
            sid_a, sid_b = await asyncio.gather(_stateful_init(hc_iso), _stateful_init(hc_iso))
            assert sid_a != sid_b
            t_iso = time.perf_counter()
            d_iso_a, d_iso_b = await asyncio.gather(
                _stateful_call(
                    hc_iso,
                    sid_a,
                    2,
                    {
                        "command": "$env:LZX_ISO_E2E='FROM_A'; Start-Sleep -Milliseconds 1500; Write-Output ($PID.ToString() + '|' + (Get-Location).Path + '|' + $env:LZX_ISO_E2E)",
                        "cwd": r"D:\projects\lzx-remote-mcp",
                    },
                ),
                _stateful_call(
                    hc_iso,
                    sid_b,
                    2,
                    {
                        "command": "$env:LZX_ISO_E2E='FROM_B'; Start-Sleep -Milliseconds 1500; Write-Output ($PID.ToString() + '|' + (Get-Location).Path + '|' + $env:LZX_ISO_E2E)",
                        "cwd": r"D:\projects\lzx-remote-mcp\gateway",
                    },
                ),
            )
            dt_iso = time.perf_counter() - t_iso
            assert d_iso_a["ok"] and d_iso_b["ok"], f"V13 default isolation failed: A={d_iso_a}, B={d_iso_b}"
            assert d_iso_a["session"] == "default" and d_iso_b["session"] == "default"
            pid_a, cwd_a, val_a = d_iso_a["output"].strip().split("|")
            pid_b, cwd_b, val_b = d_iso_b["output"].strip().split("|")
            assert pid_a != pid_b, f"V13 default sessions shared same PID: {pid_a}"
            assert val_a == "FROM_A" and val_b == "FROM_B", f"V13 env cross-talk: {val_a} vs {val_b}"
            assert cwd_a.lower().endswith("lzx-remote-mcp") and cwd_b.lower().endswith("gateway")
            # Second round without cwd to confirm independent state persistence per conversation
            d_chk_a, d_chk_b = await asyncio.gather(
                _stateful_call(hc_iso, sid_a, 3, {"command": "Write-Output ((Get-Location).Path + '|' + $env:LZX_ISO_E2E)"}),
                _stateful_call(hc_iso, sid_b, 3, {"command": "Write-Output ((Get-Location).Path + '|' + $env:LZX_ISO_E2E)"}),
            )
            assert d_chk_a["output"].strip().endswith("lzx-remote-mcp|FROM_A"), f"V13 A state lost: {d_chk_a}"
            assert d_chk_b["output"].strip().endswith("gateway|FROM_B"), f"V13 B state lost: {d_chk_b}"
            # Clean up both isolated default sessions
            await asyncio.gather(
                _stateful_call(hc_iso, sid_a, 4, {"command": "", "close": True}),
                _stateful_call(hc_iso, sid_b, 4, {"command": "", "close": True}),
            )
            print(f"[PASS] 5g. V13 concurrent default session auto-isolation: PIDs {pid_a}!={pid_b}, parallel {dt_iso:.2f}s, cwd/env isolated & closed OK")

    # P3-1 / V5 P3-3 / V6 P1-2 / V7 P2-3 / V8: Verify enhanced /healthz & /healthz?detail=1 fields
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as hc:
        rh = await hc.get("/healthz")
        assert rh.status_code == 200
        hz = rh.json()
        assert (
            hz["ok"]
            and "conpty" in hz
            and "e2e_poll" not in hz["conpty"]["session_names"]
            and "e2e" not in hz["conpty"]["session_names"]
            and "e2e_v6_repl" not in hz["conpty"]["session_names"]
            and "e2e_v7" not in hz["conpty"]["session_names"]
            and hz["cached_subtools"] >= 52
            and "cua_warmed" in hz
            and "browser_warmed" in hz
            and "cua_last_active_sec" in hz
            and "uptime_sec" in hz
            and "process_rss_mb" in hz
            and hz.get("tool_calls_total", 0) > 0
            and hz.get("tool_errors_total", 0) > 0
            and "tool_error_counts" in hz
            and "tool_latency_ms" in hz
            and "core_tools" in hz
            and hz["serena"]["session_ready"] is True
        ), f"V8 /healthz incomplete: {hz}"
        # Verify /healthz?detail=1 privacy boundary (P0-3)
        rh_anon = await hc.get("/healthz?detail=1", headers={"X-Forwarded-For": "203.0.113.9"})
        assert rh_anon.status_code == 200
        hz_anon = rh_anon.json()
        assert hz_anon.get("detail_restricted") is True and "recent_calls" not in hz_anon, (
            f"V9 /healthz?detail=1 leaked recent_calls to anonymous forwarded caller: {hz_anon}"
        )
        rh_det = await hc.get("/healthz?detail=1", headers={"Authorization": f"Bearer {access_token}"})
        assert rh_det.status_code == 200
        hz_det = rh_det.json()
        assert isinstance(hz_det.get("recent_calls"), list) and len(hz_det["recent_calls"]) > 0, (
            f"V9 authenticated /healthz?detail=1 missing recent_calls: {hz_det}"
        )
        audit_file = Path(r"D:\projects\lzx-remote-mcp\logs\audit.jsonl")
        assert audit_file.exists() and audit_file.stat().st_size > 0, "V10 logs/audit.jsonl was not written"
        last_audit_line = audit_file.read_text(encoding="utf-8").strip().splitlines()[-1]
        last_audit = json.loads(last_audit_line)
        assert "ts_iso" in last_audit and "tool" in last_audit, f"Invalid audit.jsonl entry: {last_audit}"
        print(
            f"[PASS] 6. V9 /healthz & ?detail=1 enhanced (privacy-guarded): uptime={hz['uptime_sec']}s, rss={hz['process_rss_mb']}MB, "
            f"tool_calls={hz['tool_calls_total']}, logical_errors={hz['tool_errors_total']}, "
            f"cached_subtools={hz['cached_subtools']}, cua_warmed={hz['cua_warmed']} ({hz.get('cua_warmup_ms')}ms), "
            f"browser_warmed={hz['browser_warmed']} ({hz.get('browser_warmup_ms')}ms), "
            f"recent_calls={len(hz_det['recent_calls'])}, conpty_active={hz['conpty']['active_sessions']}"
        )

        # M14: Verify dedicated media tunnel /m/_ping & /m/ 404 guard
        rm_ping = await hc.get("/m/_ping")
        assert rm_ping.status_code == 200 and rm_ping.json() == {"ok": True, "channel": "media"}, (
            f"M14 /m/_ping failed: {rm_ping.status_code} {rm_ping.text}"
        )
        rm_404 = await hc.get("/m/nonexistent_e2e_token.mp4")
        assert rm_404.status_code == 404, f"M14 /m/ missing token expected 404, got {rm_404.status_code}"
        print("[PASS] 6b. M14 dedicated media tunnel /m/_ping (HTTP 200) & /m/ 404 guard OK")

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
