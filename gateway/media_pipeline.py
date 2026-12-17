from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".mts", ".m2ts"}
AMBIGUOUS_VIDEO_EXTENSIONS = {".ts"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".opus"}
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS


def is_mpeg_ts_file(path: Path) -> bool:
    """Detect MPEG-TS binary stream (.ts) without false-positiving on TypeScript source files."""
    try:
        with path.open("rb") as f:
            head = f.read(564)
    except OSError:
        return False
    if len(head) < 188 or head[0] != 0x47:
        return False
    if len(head) >= 376 and head[188] != 0x47:
        return False
    if len(head) >= 564 and head[376] != 0x47:
        return False
    return b"\x00" in head


def is_media_file(path: Path) -> bool:
    """Return True if path is a supported audio/video file (disambiguating .ts)."""
    ext = path.suffix.lower()
    if ext in MEDIA_EXTENSIONS:
        return True
    if ext in AMBIGUOUS_VIDEO_EXTENSIONS:
        return is_mpeg_ts_file(path)
    return False

DIRECT_UPLOAD_EXTS = {".mp4", ".m4a", ".mp3", ".wav", ".webm"}
PASSTHROUGH_MAX_BYTES = 12 * 1024 * 1024  # 12 MB
UPLOAD_MAX_BYTES = 100 * 1024 * 1024  # 100 MB (zero-disk streaming cap matching cloud VM view_file)
MEDIA_STREAM_TTL_SEC = 600.0
_MEDIA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}\.(mp4|m4a|mp3|wav|webm)$")


@dataclass
class EphemeralMediaEntry:
    name: str
    path: Path
    content_type: str
    size_bytes: int
    cleanup_temp: bool
    expires_at: float


class EphemeralMediaRegistry:
    """In-memory 10-minute TTL token registry for zero-disk /m/<token> media streaming."""

    def __init__(self, *, max_entries: int = 64) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, EphemeralMediaEntry] = {}
        self._max_entries = max_entries

    def _delete_entry_file(self, entry: EphemeralMediaEntry) -> None:
        if entry.cleanup_temp:
            try:
                entry.path.unlink(missing_ok=True)
            except OSError:
                pass

    def cleanup_expired(self) -> int:
        now = time.monotonic()
        expired: list[EphemeralMediaEntry] = []
        with self._lock:
            for k in [k for k, v in self._entries.items() if v.expires_at <= now or not v.path.exists()]:
                expired.append(self._entries.pop(k))
        for e in expired:
            self._delete_entry_file(e)
        return len(expired)

    def cleanup_all(self) -> int:
        with self._lock:
            items = list(self._entries.values())
            self._entries.clear()
        for e in items:
            self._delete_entry_file(e)
        return len(items)

    def register(
        self,
        path: Path,
        ext: str,
        content_type: str,
        *,
        cleanup_temp: bool,
        ttl_sec: float = MEDIA_STREAM_TTL_SEC,
    ) -> EphemeralMediaEntry:
        self.cleanup_expired()
        norm_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        token = secrets.token_urlsafe(16).replace("-", "_").replace("~", "_")
        name = f"{token}{norm_ext}"
        entry = EphemeralMediaEntry(
            name=name,
            path=path,
            content_type=content_type,
            size_bytes=path.stat().st_size,
            cleanup_temp=cleanup_temp,
            expires_at=time.monotonic() + ttl_sec,
        )
        evicted: list[EphemeralMediaEntry] = []
        with self._lock:
            while len(self._entries) >= self._max_entries:
                oldest_k = min(self._entries, key=lambda k: self._entries[k].expires_at)
                evicted.append(self._entries.pop(oldest_k))
            self._entries[name] = entry
        for e in evicted:
            self._delete_entry_file(e)
        return entry

    def get(self, name: str) -> EphemeralMediaEntry | None:
        if not _MEDIA_NAME_RE.match(name):
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(name)
            if entry is None:
                return None
            if entry.expires_at <= now or not entry.path.exists():
                self._entries.pop(name, None)
                expired = entry
            else:
                return entry
        self._delete_entry_file(expired)
        return None


MEDIA_REGISTRY = EphemeralMediaRegistry()

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}


@dataclass(frozen=True)
class MediaPreset:
    name: str
    max_short_edge: int
    fps: int
    crf: int
    audio_bitrate: str


MEDIA_PRESETS: dict[str, MediaPreset] = {
    "fast": MediaPreset("fast", max_short_edge=480, fps=15, crf=28, audio_bitrate="64k"),
    "balanced": MediaPreset("balanced", max_short_edge=720, fps=24, crf=26, audio_bitrate="96k"),
    "high": MediaPreset("high", max_short_edge=1080, fps=30, crf=22, audio_bitrate="128k"),
}


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or rate_str == "0/0":
        return None
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 2) if d > 0 else None
        except ValueError:
            return None
    try:
        return round(float(rate_str), 2)
    except ValueError:
        return None


async def _run_proc(args: list[str], *, timeout_sec: float = 120.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        return proc.returncode or 0, stdout, stderr
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise TimeoutError(f"Command timed out after {timeout_sec:.0f}s: {args[0]}")


async def probe_media(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    rc, stdout, _ = await _run_proc(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout_sec=20.0,
    )
    if rc != 0 or not stdout:
        return {}
    try:
        raw = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}

    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration_sec: float | None = None
    try:
        if fmt.get("duration") is not None:
            duration_sec = round(float(fmt["duration"]), 2)
    except (TypeError, ValueError):
        pass

    return {
        "duration_sec": duration_sec,
        "width": v_stream.get("width") if v_stream else None,
        "height": v_stream.get("height") if v_stream else None,
        "fps": _parse_fps(v_stream.get("r_frame_rate")) if v_stream else None,
        "video_codec": (v_stream.get("codec_name") or "").lower() if v_stream else None,
        "audio_codec": (a_stream.get("codec_name") or "").lower() if a_stream else None,
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
    }


def _can_passthrough(
    path: Path,
    orig_bytes: int,
    probe: dict[str, Any],
    *,
    preset_name: str,
    start_sec: float | None,
    end_sec: float | None,
    audio_only: bool,
) -> bool:
    if start_sec is not None or end_sec is not None:
        return False
    ext = path.suffix.lower()
    if ext not in DIRECT_UPLOAD_EXTS:
        return False
    max_allowed = UPLOAD_MAX_BYTES if preset_name == "source" else PASSTHROUGH_MAX_BYTES
    if orig_bytes > max_allowed:
        return False
    is_audio_file = ext in AUDIO_EXTENSIONS
    if audio_only and not is_audio_file:
        return False
    if is_audio_file:
        return True
    if ext == ".mp4":
        vcodec = probe.get("video_codec")
        acodec = probe.get("audio_codec")
        if vcodec in ("h264", None) and acodec in ("aac", "mp3", None):
            return True
    if ext == ".webm" and preset_name == "source":
        return True
    return False


def _build_trim_args(start_sec: float | None, end_sec: float | None) -> list[str]:
    args: list[str] = []
    if start_sec is not None:
        args.extend(["-ss", f"{max(0.0, float(start_sec)):.3f}"])
    if end_sec is not None:
        if start_sec is not None:
            dur = float(end_sec) - max(0.0, float(start_sec))
            if dur <= 0:
                raise ValueError(f"end_sec ({end_sec}) must be greater than start_sec ({start_sec}).")
            args.extend(["-t", f"{dur:.3f}"])
        else:
            if float(end_sec) <= 0:
                raise ValueError(f"end_sec ({end_sec}) must be positive.")
            args.extend(["-t", f"{float(end_sec):.3f}"])
    return args


async def prepare_media_for_upload(
    path: Path,
    *,
    media_preset: str = "balanced",
    start_sec: float | None = None,
    end_sec: float | None = None,
    audio_only: bool = False,
) -> tuple[Path, bool, str, str, dict[str, Any]]:
    """Probe and optionally transcode a local video/audio file into an upload-ready proxy.

    Returns (output_path, cleanup_temp, out_ext, content_type, meta).
    """
    preset_key = (media_preset or "balanced").strip().lower()
    if preset_key not in ("fast", "balanced", "high", "source"):
        raise ValueError("media_preset must be one of: 'balanced', 'fast', 'high', 'source'.")

    orig_bytes = path.stat().st_size
    probe = await probe_media(path)
    is_audio_file = path.suffix.lower() in AUDIO_EXTENSIONS or (probe.get("has_audio") and not probe.get("has_video"))
    trim_args = _build_trim_args(start_sec, end_sec)

    base_meta: dict[str, Any] = {
        "orig_bytes": orig_bytes,
        "media_kind": "audio" if (audio_only or is_audio_file) else "video",
        "preset": preset_key,
        **probe,
    }
    if start_sec is not None:
        base_meta["start_sec"] = start_sec
    if end_sec is not None:
        base_meta["end_sec"] = end_sec

    if _can_passthrough(
        path,
        orig_bytes,
        probe,
        preset_name=preset_key,
        start_sec=start_sec,
        end_sec=end_sec,
        audio_only=audio_only,
    ):
        ext = path.suffix.lower()
        base_meta.update(
            {
                "mode": "passthrough",
                "encoder": "copy",
                "transcode_ms": 0.0,
                "out_bytes": orig_bytes,
            }
        )
        return path, False, ext, MIME_BY_EXT.get(ext, "application/octet-stream"), base_meta

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if orig_bytes <= UPLOAD_MAX_BYTES and path.suffix.lower() in DIRECT_UPLOAD_EXTS and not trim_args and not audio_only:
            ext = path.suffix.lower()
            base_meta.update({"mode": "passthrough_no_ffmpeg", "encoder": "copy", "transcode_ms": 0.0, "out_bytes": orig_bytes})
            return path, False, ext, MIME_BY_EXT.get(ext, "application/octet-stream"), base_meta
        raise RuntimeError("ffmpeg is not installed or not on PATH; cannot transcode or trim media.")

    preset = MEDIA_PRESETS.get(preset_key, MEDIA_PRESETS["balanced"])
    t0 = time.perf_counter()

    if audio_only or is_audio_file:
        fd, tmp_name = tempfile.mkstemp(prefix="lzx_mcp_audio_", suffix=".m4a")
        os.close(fd)
        out_path = Path(tmp_name)
        cmd = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            *trim_args,
            "-i",
            str(path),
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            preset.audio_bitrate,
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        try:
            rc, _, stderr = await _run_proc(cmd, timeout_sec=120.0)
            if rc != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                err_msg = stderr.decode("utf-8", errors="replace").strip()[:300]
                raise RuntimeError(f"ffmpeg audio transcode failed (rc={rc}): {err_msg}")
            out_bytes = out_path.stat().st_size
            if out_bytes > UPLOAD_MAX_BYTES:
                raise ValueError(
                    f"Transcoded audio ({out_bytes/1024/1024:.1f} MB) exceeds 100 MB limit. "
                    "Pass start_sec/end_sec to trim a shorter segment."
                )
            base_meta.update(
                {
                    "mode": "audio_proxy",
                    "encoder": "aac",
                    "transcode_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "out_bytes": out_bytes,
                }
            )
            return out_path, True, ".m4a", "audio/mp4", base_meta
        except Exception:
            out_path.unlink(missing_ok=True)
            raise

    fd, tmp_name = tempfile.mkstemp(prefix="lzx_mcp_video_", suffix=".mp4")
    os.close(fd)
    out_path = Path(tmp_name)

    s = preset.max_short_edge
    vf = f"scale='if(gte(iw,ih),-2,min(iw,{s}))':'if(gte(iw,ih),min(ih,{s}),-2)',fps=fps={preset.fps}"

    def _video_cmd(use_nvenc: bool) -> list[str]:
        if use_nvenc:
            v_args = [
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p4",
                "-rc",
                "vbr",
                "-cq",
                str(preset.crf),
                "-pix_fmt",
                "yuv420p",
            ]
        else:
            v_args = [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                str(preset.crf),
                "-pix_fmt",
                "yuv420p",
            ]
        return [
            ffmpeg,
            "-y",
            "-v",
            "error",
            *trim_args,
            "-i",
            str(path),
            "-vf",
            vf,
            *v_args,
            "-c:a",
            "aac",
            "-b:a",
            preset.audio_bitrate,
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(out_path),
        ]

    try:
        encoder_used = "h264_nvenc"
        rc, _, stderr = await _run_proc(_video_cmd(use_nvenc=True), timeout_sec=180.0)
        if rc != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            encoder_used = "libx264"
            rc, _, stderr = await _run_proc(_video_cmd(use_nvenc=False), timeout_sec=180.0)
            if rc != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                err_msg = stderr.decode("utf-8", errors="replace").strip()[:300]
                raise RuntimeError(f"ffmpeg video proxy failed (rc={rc}): {err_msg}")

        out_bytes = out_path.stat().st_size
        if out_bytes > UPLOAD_MAX_BYTES:
            raise ValueError(
                f"Proxy video ({out_bytes/1024/1024:.1f} MB) exceeds 100 MB streaming limit. "
                "Use media_preset='fast', audio_only=True, or trim with start_sec/end_sec."
            )
        base_meta.update(
            {
                "mode": "video_proxy",
                "encoder": encoder_used,
                "transcode_ms": round((time.perf_counter() - t0) * 1000, 1),
                "out_bytes": out_bytes,
            }
        )
        return out_path, True, ".mp4", "video/mp4", base_meta
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
