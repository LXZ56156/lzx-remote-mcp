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
from gateway.media_pipeline import (
    MEDIA_REGISTRY,
    UPLOAD_MAX_BYTES,
    EphemeralMediaRegistry,
    is_media_file,
    prepare_media_for_upload,
)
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

                # 5. Tool integration: read_file hint + read_image_fast zero-disk /m/ stream + missing file
                mcp = FastMCP("test-v14-media")
                pool = ConPTYShellPool()
                pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="tok")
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
                    self.assertIn("Media URL (10m TTL): https://example.invalid/m/", vid_txt)
                    self.assertIn("Metadata: ", vid_txt)
                    meta_line = [ln for ln in vid_txt.splitlines() if ln.startswith("Metadata: ")][0]
                    parsed_meta = json.loads(meta_line[len("Metadata: ") :])
                    self.assertEqual(parsed_meta["mode"], "passthrough")
                    self.assertEqual(parsed_meta["delivery"], "direct_media_stream")
                    self.assertEqual(parsed_meta["upload_ms"], 0.0)
                    token_name = parsed_meta["url"].rsplit("/m/", 1)[1]
                    reg_entry = MEDIA_REGISTRY.get(token_name)
                    self.assertIsNotNone(reg_entry)
                    assert reg_entry is not None
                    self.assertEqual(reg_entry.path, mp4_path)
                    self.assertEqual(reg_entry.content_type, "video/mp4")

                    r_miss = await mcp.call_tool(
                        "read_image_fast",
                        {"path": str(td_path / "does_not_exist.mp4")},
                    )
                    miss_txt = "\n".join(b.text for b in r_miss.content if getattr(b, "type", "") == "text")
                    self.assertIn("Media file not found", miss_txt)
                finally:
                    MEDIA_REGISTRY.cleanup_all()
                    await pipe.aclose()
                    pool.close_all()

        asyncio.run(_run())

    def test_ephemeral_media_registry_lifecycle(self) -> None:
        self.assertEqual(UPLOAD_MAX_BYTES, 100 * 1024 * 1024)
        reg = EphemeralMediaRegistry(max_entries=2)
        with tempfile.TemporaryDirectory(prefix="lzx_v14_reg_") as td:
            td_path = Path(td)
            orig = td_path / "orig.mp4"
            tmp1 = td_path / "tmp1.mp4"
            tmp2 = td_path / "tmp2.m4a"
            orig.write_bytes(b"orig-bytes")
            tmp1.write_bytes(b"tmp1-bytes")
            tmp2.write_bytes(b"tmp2-bytes")

            # Invalid token names are rejected
            self.assertIsNone(reg.get("../secret.mp4"))
            self.assertIsNone(reg.get("bad.exe"))

            # Register original (cleanup_temp=False) with tiny TTL -> expires without deleting orig
            e_orig = reg.register(orig, ".mp4", "video/mp4", cleanup_temp=False, ttl_sec=0.0)
            self.assertIsNone(reg.get(e_orig.name))
            self.assertTrue(orig.exists())

            # Register two temp files, then a 3rd to trigger LRU eviction of oldest temp file
            e1 = reg.register(tmp1, ".mp4", "video/mp4", cleanup_temp=True, ttl_sec=60.0)
            e2 = reg.register(tmp2, ".m4a", "audio/mp4", cleanup_temp=True, ttl_sec=120.0)
            self.assertIsNotNone(reg.get(e1.name))
            self.assertIsNotNone(reg.get(e2.name))
            e3 = reg.register(orig, ".mp4", "video/mp4", cleanup_temp=False, ttl_sec=180.0)
            self.assertIsNone(reg.get(e1.name))
            self.assertFalse(tmp1.exists())
            self.assertTrue(tmp2.exists())
            self.assertIsNotNone(reg.get(e3.name))

            # cleanup_all deletes remaining temp files but keeps original
            reg.cleanup_all()
            self.assertFalse(tmp2.exists())
            self.assertTrue(orig.exists())

    def test_ts_extension_disambiguation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(prefix="lzx_v14_ts_") as td:
                td_path = Path(td)
                ts_code = td_path / "index.ts"
                ts_code.write_text("export const config = { port: 3000 };\n", encoding="utf-8")

                mpeg_ts = td_path / "stream.ts"
                packet = bytes([0x47, 0x40, 0x00, 0x10]) + bytes(184)
                mpeg_ts.write_bytes(packet * 3)

                self.assertFalse(is_media_file(ts_code))
                self.assertTrue(is_media_file(mpeg_ts))

                mcp = FastMCP("test-ts-disambiguation")
                pool = ConPTYShellPool()
                pipe = ImagePipeline(public_base_url="https://example.invalid", upload_token="tok")
                register_core_tools(mcp, shell_pool=pool, image_pipeline=pipe)
                try:
                    res_code = await mcp.call_tool("read_file", {"path": str(ts_code)})
                    payload_code = json.loads(res_code.content[0].text)
                    self.assertTrue(payload_code["ok"])
                    self.assertIn("export const config", payload_code["content"])

                    res_video = await mcp.call_tool("read_file", {"path": str(mpeg_ts)})
                    payload_video = json.loads(res_video.content[0].text)
                    self.assertFalse(payload_video["ok"])
                    self.assertIn("read_image_fast", payload_video["error"])
                finally:
                    await pipe.aclose()
                    pool.close_all()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
