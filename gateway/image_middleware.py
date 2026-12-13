from __future__ import annotations

import asyncio
import base64
import io
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent
from PIL import Image, ImageOps

STRIP_STRUCTURED_KEYS = {"imageData", "image_data", "screenshot", "base64", "imageBase64"}


class ImagePipeline:
    """Compresses images to WebP (with EXIF orientation fix) and uploads them to the
    zgo-hk ephemeral /i/ image host for dual-mode delivery."""

    def __init__(
        self,
        *,
        public_base_url: str,
        upload_token: str,
        upload_base_url: str | None = None,
    ) -> None:
        self.public_base_url = public_base_url.rstrip("/")
        self.upload_base_url = (upload_base_url or public_base_url).rstrip("/")
        self.upload_token = upload_token
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=4.0),
            limits=httpx.Limits(
                max_keepalive_connections=8,
                max_connections=16,
                keepalive_expiry=180.0,
            ),
            http2=True,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def compress_pil_to_webp(
        self,
        img: Image.Image,
        *,
        max_edge: int = 1280,
        quality: int = 78,
        orig_bytes: int | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        t0 = time.perf_counter()
        work = img
        try:
            if img.getexif().get(274, 1) != 1:
                work = ImageOps.exif_transpose(img)
        except Exception:
            pass
        orig_w, orig_h = work.size
        if work.mode not in ("RGB", "RGBA"):
            work = work.convert("RGB")
        if max(orig_w, orig_h) > max_edge:
            work.thumbnail((max_edge, max_edge), Image.Resampling.BILINEAR)
        out_w, out_h = work.size
        buf = io.BytesIO()
        work.save(buf, format="WEBP", quality=quality, method=1)
        webp_bytes = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        est_orig = orig_bytes if orig_bytes is not None else (orig_w * orig_h * (4 if work.mode == "RGBA" else 3))
        meta = {
            "orig_bytes": est_orig,
            "webp_bytes": len(webp_bytes),
            "orig_size": f"{orig_w}x{orig_h}",
            "webp_size": f"{out_w}x{out_h}",
            "encode_ms": elapsed_ms,
        }
        return webp_bytes, meta

    def compress_bytes_to_webp(
        self, raw_bytes: bytes, *, max_edge: int = 1280, quality: int = 78
    ) -> tuple[bytes, dict[str, Any]]:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            return self.compress_pil_to_webp(
                img,
                max_edge=max_edge,
                quality=quality,
                orig_bytes=len(raw_bytes),
            )

    async def upload_webp(self, webp_bytes: bytes) -> tuple[str | None, float]:
        name = f"{secrets.token_urlsafe(12).replace('-', '_').replace('~', '_')}.webp"
        url = f"{self.upload_base_url}/_img_upload/{name}"
        t0 = time.perf_counter()
        try:
            resp = await self._client.put(
                url,
                content=webp_bytes,
                headers={
                    "Authorization": f"Bearer {self.upload_token}",
                    "Content-Type": "image/webp",
                },
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code == 200:
                data = resp.json()
                return data.get("url") or f"{self.public_base_url}/i/{name}", elapsed_ms
            return None, elapsed_ms
        except Exception:
            return None, round((time.perf_counter() - t0) * 1000, 1)

    async def upload_media_file(
        self,
        file_path: Path | str,
        ext: str,
        content_type: str,
    ) -> tuple[str | None, float, str | None]:
        p = Path(file_path)
        size = p.stat().st_size
        norm_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        name = f"{secrets.token_urlsafe(12).replace('-', '_').replace('~', '_')}{norm_ext}"
        url = f"{self.upload_base_url}/_img_upload/{name}"
        timeout_sec = max(30.0, min(120.0, 15.0 + (size / (1024 * 1024)) * 4.0))

        async def _iter_file(chunk_size: int = 65536):
            with p.open("rb") as fh:
                while True:
                    chunk = await asyncio.to_thread(fh.read, chunk_size)
                    if not chunk:
                        break
                    yield chunk

        t0 = time.perf_counter()
        try:
            resp = await self._client.put(
                url,
                content=_iter_file(),
                headers={
                    "Authorization": f"Bearer {self.upload_token}",
                    "Content-Type": content_type,
                    "Content-Length": str(size),
                },
                timeout=httpx.Timeout(timeout_sec, connect=8.0),
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code == 200:
                data = resp.json()
                return data.get("url") or f"{self.public_base_url}/i/{name}", elapsed_ms, None
            return None, elapsed_ms, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return None, round((time.perf_counter() - t0) * 1000, 1), str(exc)

    async def _finalize_webp(
        self,
        webp_bytes: bytes,
        meta: dict[str, Any],
        *,
        upload_url: bool = True,
    ) -> tuple[ImageContent, str, dict[str, Any]]:
        short_url = None
        upload_ms = 0.0
        if upload_url:
            short_url, upload_ms = await self.upload_webp(webp_bytes)
        meta["upload_ms"] = upload_ms
        meta["url"] = short_url

        b64 = base64.b64encode(webp_bytes).decode("ascii")
        img_block = ImageContent(type="image", data=b64, mimeType="image/webp")
        summary = (
            f"[Image WebP {meta['webp_size']} | {meta['orig_bytes']/1024:.1f}KB -> "
            f"{meta['webp_bytes']/1024:.1f}KB | encode {meta['encode_ms']}ms"
        )
        if short_url:
            summary += f" | upload {upload_ms}ms]\nImage URL (10m TTL): {short_url}"
        else:
            summary += "]"
        return img_block, summary, meta

    async def process_pil_image(
        self,
        img: Image.Image,
        *,
        max_edge: int = 1280,
        quality: int = 78,
        upload_url: bool = True,
        orig_bytes: int | None = None,
    ) -> tuple[ImageContent, str, dict[str, Any]]:
        webp_bytes, meta = await asyncio.to_thread(
            self.compress_pil_to_webp,
            img,
            max_edge=max_edge,
            quality=quality,
            orig_bytes=orig_bytes,
        )
        return await self._finalize_webp(webp_bytes, meta, upload_url=upload_url)

    async def process_image_bytes(
        self,
        raw_bytes: bytes,
        *,
        max_edge: int = 1280,
        quality: int = 78,
        upload_url: bool = True,
    ) -> tuple[ImageContent, str, dict[str, Any]]:
        webp_bytes, meta = await asyncio.to_thread(
            self.compress_bytes_to_webp,
            raw_bytes,
            max_edge=max_edge,
            quality=quality,
        )
        return await self._finalize_webp(webp_bytes, meta, upload_url=upload_url)


def _strip_large_base64(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if k in STRIP_STRUCTURED_KEYS and isinstance(v, str) and len(v) > 256:
                cleaned[k] = f"<stripped {len(v)} chars by LZX image middleware>"
            else:
                cleaned[k] = _strip_large_base64(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_large_base64(x) for x in obj]
    return obj


class ImageOptimizationMiddleware(Middleware):
    """Intercepts all tool results (direct + CodeMode), strips duplicate structuredContent
    Base64, compresses any non-WebP or oversized ImageContent to WebP, and attaches
    the 10-minute ephemeral HTTPS short URL."""

    def __init__(self, pipeline: ImagePipeline, *, default_max_edge: int = 1280, default_quality: int = 78) -> None:
        self.pipeline = pipeline
        self.default_max_edge = default_max_edge
        self.default_quality = default_quality

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        result = await call_next(context)
        if not isinstance(result, ToolResult):
            return result

        # Skip re-processing read_image_fast which already ran through the pipeline.
        if getattr(context.message, "name", "") == "read_image_fast":
            return result

        if result.structured_content:
            result.structured_content = _strip_large_base64(result.structured_content)

        if not result.content:
            return result

        new_blocks = []
        changed = False
        for block in result.content:
            if isinstance(block, ImageContent) and block.data:
                try:
                    raw = base64.b64decode(block.data)
                    img_block, summary, _ = await self.pipeline.process_image_bytes(
                        raw,
                        max_edge=self.default_max_edge,
                        quality=self.default_quality,
                        upload_url=True,
                    )
                    new_blocks.append(img_block)
                    new_blocks.append(TextContent(type="text", text=summary))
                    changed = True
                    continue
                except Exception:
                    pass
            new_blocks.append(block)

        if changed:
            # Merge all TextContent blocks into a single block after non-text blocks
            # so MCP clients (such as Gemini Web) never drop earlier pipeline/a11y text.
            non_text_blocks = [b for b in new_blocks if not isinstance(b, TextContent)]
            text_parts = [b.text for b in new_blocks if isinstance(b, TextContent) and b.text]
            if text_parts:
                non_text_blocks.append(TextContent(type="text", text="\n".join(text_parts)))
            result.content = non_text_blocks
        return result
