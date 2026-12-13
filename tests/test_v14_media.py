from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastmcp import FastMCP

from gateway.core_tools import register_core_tools
from gateway.image_middleware import ImagePipeline
from gateway.media_pipeline import prepare_media_for_upload
from gateway.shell_pool import ConPTYShellPool

ROOT = Path(__file__).resolve().parent.parent


def _make_sample_mp4(dst: Path, duration_sec: float = 3.0) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s=640x360:r=24:d={duration_sec}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        str(dst),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=30)
    return res.returncode == 0 and dst.exists() and dst.stat().st_size > 0


class TestV14MediaPipeline(unittest.TestCase):
    def test_media_passthrough_proxy_audio_and_tool_integration(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="lzx_v14_media_") as td:
                td_path = Path(td)
                mp4_path = td_path / "sample.mp4"
                created = _make_sample_mp4(mp4_path, duration_sec=3.0)
                if not created:
                    self.skipTest("ffmpeg not available")

                # 1. Small H.264+AAC MP4 -> lossless passthrough
                out_p, cleanup, ext, mime, meta = await prepare_media_for_upload(
                    mp4_path, media_preset="balanced"
                )
                self.assertEqual(out_p, mp4_path)
                self.assertFalse(cleanup)
                self.assertEqual(ext, ".mp4")
                self.assertEqual(mime, "video/mp4")
                self.assertEqual(meta["mode"], "passthrough")
                self.assertEqual(meta["encoder"], "copy")

                # 2. Trimmed fast proxy -> transcoded temp MP4
                out_p2, cleanup2, ext2, mime2, meta2 = await prepare_media_for_upload(
                    mp4_path, media_preset="fast", start_sec=0.5, end_sec=2.0
                )
                try:
                    self.assertTrue(cleanup2)
                    self.assertTrue(out_p2.exists() and out_p2.stat().st_size > 0)
                    self.assertEqual(ext2, ".mp4")
                    self.assertEqual(mime2, "video/mp4")
                    self.assertEqual(meta2["mode"], "video_proxy")
                    self.assertIn(meta2["encoder"], ("h264_nvenc", "libx264"))
                finally:
                    out_p2.unlink(missing_ok=True)

                # 3. Audio-only extraction -> .m4a
                out_a, cleanup_a, ext_a, mime_a, meta_a = await prepare_media_for_upload(
                    mp4_path, media_preset="balanced", start_sec=0.0, end_sec=1.5, audio_only=True
                )
                try:
                    self.assertTrue(cleanup_a)
                    self.assertTrue(out_a.exists() and out_a.stat().st_size > 0)
                    self.assertEqual(ext_a, ".m4a")
                    self.assertEqual(mime_a, "audio/mp4")
                    self.assertEqual(meta_a["media_kind"], "audio")
                finally:
                    out_a.unlink(missing_ok=True)

                # 4. Validation errors
                with self.assertRaises(ValueError):
                    await prepare_media_for_upload(mp4_path, media_preset="ultra_invalid")
                with self.assertRaises(ValueError):
                    await prepare_media_for_upload(mp4_path, start_sec=2.0, end_sec=1.0)

                # 5. Tool integration: read_file hint + read_image_fast media upload + .secrets block
                mcp = FastMCP("test-v14-media")
                pool = ConPTYShellPool()
                pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="tok")

                async def _fake_upload_media(fp: Path | str, ext_arg: str, _ct: str):
                    self.assertTrue(Path(fp).exists())
                    return f"https://example.invalid/i/demo12345{ext_arg}", 12.3, None

                pipe.upload_media_file = _fake_upload_media  # type: ignore[method-assign]
                register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)

                try:
                    r_rf = await mcp.call_tool("read_file", {"path": str(mp4_path)})
                    rf_txt = "\n".join(b.text for b in r_rf.content if getattr(b, "type", "") == "text")
                    self.assertIn("read_image_fast", rf_txt)

                    r_vid = await mcp.call_tool(
                        "read_image_fast",
                        {"path": str(mp4_path), "media_preset": "balanced"},
                    )
                    self.assertFalse(getattr(r_vid, "is_error", False))
                    vid_txt = "\n".join(b.text for b in r_vid.content if getattr(b, "type", "") == "text")
                    self.assertIn("Media URL (10m TTL): https://example.invalid/i/demo12345.mp4", vid_txt)
                    self.assertIn("Metadata: ", vid_txt)
                    meta_line = [ln for ln in vid_txt.splitlines() if ln.startswith("Metadata: ")][0]
                    parsed_meta = json.loads(meta_line[len("Metadata: ") :])
                    self.assertEqual(parsed_meta["mode"], "passthrough")

                    r_miss = await mcp.call_tool(
                        "read_image_fast",
                        {"path": str(td_path / "does_not_exist.mp4")},
                    )
                    miss_txt = "\n".join(b.text for b in r_miss.content if getattr(b, "type", "") == "text")
                    self.assertIn("Media file not found", miss_txt)
                finally:
                    await pipe.aclose()
                    pool.close_all()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
