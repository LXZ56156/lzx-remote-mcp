from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway.config import SECRETS_DIR
from gateway.core_tools import (
    _atomic_write_bytes,
    _is_blocked_secret_path,
    _is_probably_binary,
    _reindent_replacement,
)
from gateway.shell_pool import ConPTYShellPool, _strip_raw_stdin_echo


class TestV7CoreTools(unittest.TestCase):
    def test_atomic_write_bytes_retries_permission_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lzx_v7_ut_") as td:
            target = Path(td) / "retry.txt"
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError("simulated transient Windows lock")
                real_replace(src, dst)

            with patch("gateway.core_tools.os.replace", side_effect=flaky_replace), patch(
                "gateway.core_tools.time.sleep"
            ) as mock_sleep:
                _atomic_write_bytes(target, b"hello v7")

            self.assertEqual(calls["n"], 3)
            self.assertEqual(mock_sleep.call_count, 2)
            self.assertEqual(target.read_bytes(), b"hello v7")

    def test_is_probably_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lzx_v7_bin_") as td:
            txt = Path(td) / "zh.txt"
            txt.write_text("你好世界，这是中文 UTF-8 文本。\nline 2\n", encoding="utf-8")
            self.assertFalse(_is_probably_binary(txt))

            pe = Path(td) / "app.exe"
            pe.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00")
            self.assertTrue(_is_probably_binary(pe))

            utf16 = Path(td) / "u16.txt"
            utf16.write_bytes("hello".encode("utf-16"))
            self.assertFalse(_is_probably_binary(utf16))

    def test_is_blocked_secret_path(self) -> None:
        # Path guards disabled per user preference for uninterrupted local execution.
        self.assertFalse(_is_blocked_secret_path(SECRETS_DIR / "secrets.json"))
        self.assertFalse(_is_blocked_secret_path(SECRETS_DIR))
        self.assertFalse(_is_blocked_secret_path(ROOT / "README.md"))

    def test_reindent_replacement(self) -> None:
        matched = ["def greet(name):", "    return name"]
        src = ["  def greet(name):", "      return name"]
        dst = ["def greet(name):", "    return name.upper()"]
        self.assertEqual(_reindent_replacement(matched, src, dst), dst)

    def test_strip_raw_stdin_echo(self) -> None:
        self.assertEqual(_strip_raw_stdin_echo(">>> p>>> pr>>> print(1)\n1", "print(1)"), "1")
        self.assertEqual(_strip_raw_stdin_echo("exit()\nbye", "exit()"), "bye")

    def test_get_process_rss_mb(self) -> None:
        from gateway.server import _get_process_rss_mb

        rss = _get_process_rss_mb()
        self.assertIsInstance(rss, float)
        self.assertGreater(rss, 0.0)


class TestV7ShellPool(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_get_or_create_single_spawn(self) -> None:
        pool = ConPTYShellPool()
        spawn_count = 0

        class FakeProc:
            def isalive(self) -> bool:
                return True

            def terminate(self, force: bool = True) -> None:
                pass

        async def fake_spawn(name: str, cwd: str | None = None):
            nonlocal spawn_count
            spawn_count += 1
            await asyncio.sleep(0.05)
            from gateway.shell_pool import PersistentConPTYSession

            sess = PersistentConPTYSession(name=name, cwd=cwd or ".", proc=FakeProc())  # type: ignore[arg-type]
            pool._sessions[name] = sess
            return sess

        pool._spawn_async = fake_spawn  # type: ignore[method-assign]
        s1, s2 = await asyncio.gather(pool.get_or_create("race"), pool.get_or_create("race"))
        self.assertIs(s1, s2)
        self.assertEqual(spawn_count, 1)

    async def test_null_lastexitcode_completes_fast(self) -> None:
        pool = ConPTYShellPool()
        try:
            res = await pool.run(
                "$LASTEXITCODE = $null; Write-Output 'ut_null_ok'",
                session="ut_v7",
                timeout_sec=5.0,
            )
            self.assertTrue(res["ok"], f"Expected ok=True, got {res}")
            self.assertEqual(res.get("exit_code"), 0)
            self.assertEqual(res.get("output"), "ut_null_ok")
        finally:
            await pool.run("", session="ut_v7", close=True)
            pool.close_all()


if __name__ == "__main__":
    unittest.main()
