from __future__ import annotations

import ast
import asyncio
from collections import OrderedDict, deque
import difflib
import fnmatch
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations
from PIL import Image, ImageGrab, ImageOps

from .config import PUBLIC_BASE_URL, SECRETS_DIR, find_pwsh
from .image_middleware import ImagePipeline
from .media_pipeline import MEDIA_REGISTRY, is_media_file, prepare_media_for_upload
from .shell_pool import ConPTYShellPool, spawn_detached_command, truncate_output

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif"}
RICH_DOC_EXTENSIONS = {".pdf", ".docx", ".xlsx"}
TREE_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".secrets"}

_MAX_OBSERVED_FILES = 2000
_MAX_UNDO_PER_FILE = 20
_MAX_UNDO_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MB
_STREAMING_FILE_THRESHOLD = 1024 * 1024  # 1 MB

# Observed-file CAS snapshot table (LRU bounded): resolved_path -> (mtime_ns, sha256[:8])
_OBSERVED_FILES: OrderedDict[str, tuple[int, str]] = OrderedDict()
# Ring-buffer undo snapshots (LRU & total-bytes bounded): resolved_path -> deque[raw_bytes | None]
# None represents a file that did not exist before the write (mode='undo' removes the newly created file).
_UNDO_HISTORY: OrderedDict[str, deque[bytes | None]] = OrderedDict()
_UNDO_TOTAL_BYTES = 0
_STATE_LOCK = threading.Lock()
_SECRETS_ROOT_RESOLVED = SECRETS_DIR.resolve(strict=False)

_SECRET_REDACT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PRIVATE_KEY",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{16,}\b")),
    ("OPENAI_OR_ANTHROPIC_KEY", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{24,}\b")),
    ("BEARER_TOKEN", re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]{28,}=*")),
    (
        "ENV_SECRET",
        re.compile(
            r"(?im)^(\s*(?:export\s+)?(?:ADMIN_PASSCODE|IMG_UPLOAD_TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY|"
            r"GEMINI_API_KEY|GOOGLE_API_KEY|AWS_SECRET_ACCESS_KEY|GITHUB_TOKEN|STRIPE_SECRET_KEY|"
            r"DATABASE_PASSWORD|JWT_SECRET|OAUTH_CLIENT_SECRET)\s*[:=]\s*['\"]?)([^\s'\"#]{8,})(['\"]?)"
        ),
    ),
)

_PROTECTED_READ_DIRS: tuple[Path, ...] = ((Path.home() / ".ssh").resolve(strict=False),)

_PROTECTED_WRITE_DIRS: tuple[Path, ...] = tuple(
    p.resolve(strict=False)
    for p in (
        Path.home() / ".ssh",
        *(
            (
                Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32",
                Path(os.environ.get("SystemRoot", r"C:\Windows")) / "SysWOW64",
            )
            if os.name == "nt"
            else ()
        ),
    )
)


def redact_secrets_text(text: str) -> tuple[str, int]:
    """Redact high-confidence credentials/private keys from tool outputs before sending to cloud LLM."""
    if not text:
        return text, 0
    total = 0
    out = text
    for label, rx in _SECRET_REDACT_PATTERNS:
        if label == "BEARER_TOKEN":
            out, n = rx.subn(r"\1[REDACTED:BEARER_TOKEN]", out)
        elif label == "ENV_SECRET":
            out, n = rx.subn(r"\1[REDACTED:ENV_SECRET]\3", out)
        else:
            out, n = rx.subn(f"[REDACTED:{label}]", out)
        total += n
    return out, total


def _is_protected_read_path(path: Path) -> str | None:
    # Disabled per user preference for uninterrupted local execution efficiency.
    return None


def _is_protected_write_path(path: Path) -> str | None:
    # Disabled per user preference for uninterrupted local execution efficiency.
    return None


def get_core_tools_stats() -> dict[str, Any]:
    with _STATE_LOCK:
        return {
            "observed_files": len(_OBSERVED_FILES),
            "undo_files": len(_UNDO_HISTORY),
            "undo_buffer_bytes": _UNDO_TOTAL_BYTES,
        }


def _strip_win_extended_prefix(path_str: str) -> str:
    s = path_str.replace("/", "\\") if os.name == "nt" else path_str
    if os.name == "nt":
        low = s.lower()
        if low.startswith("\\\\?\\unc\\"):
            return "\\\\" + s[8:]
        if low.startswith("\\\\?\\"):
            return s[4:]
    return path_str


def _is_blocked_secret_path(path: Path) -> bool:
    # Disabled per user preference for uninterrupted local execution efficiency.
    return False


def _is_probably_binary(path: Path, sample_size: int = 8192) -> bool:
    try:
        with path.open("rb") as f:
            sample = f.read(sample_size)
    except OSError:
        return False
    if not sample:
        return False
    # Allow UTF-16 BOM text files
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    if b"\x00" in sample:
        return True
    ctrl_count = sum(1 for b in sample if (b < 0x20 and b not in (9, 10, 12, 13, 27)) or b == 0x7F)
    return (ctrl_count / len(sample)) > 0.10


def _get_observed(key: str) -> tuple[int, str] | None:
    with _STATE_LOCK:
        return _OBSERVED_FILES.get(key)


def _record_observed(key: str, fp: tuple[int, str]) -> None:
    with _STATE_LOCK:
        _OBSERVED_FILES[key] = fp
        _OBSERVED_FILES.move_to_end(key)
        while len(_OBSERVED_FILES) > _MAX_OBSERVED_FILES:
            _OBSERVED_FILES.popitem(last=False)


def _push_undo(key: str, raw_bytes: bytes | None) -> None:
    global _UNDO_TOTAL_BYTES
    size = len(raw_bytes) if raw_bytes is not None else 0
    if size > _MAX_UNDO_TOTAL_BYTES:
        return

    with _STATE_LOCK:
        dq = _UNDO_HISTORY.get(key)
        if dq is None:
            dq = deque()
            _UNDO_HISTORY[key] = dq
        else:
            _UNDO_HISTORY.move_to_end(key)

        while len(dq) >= _MAX_UNDO_PER_FILE:
            old = dq.popleft()
            if old is not None:
                _UNDO_TOTAL_BYTES -= len(old)

        dq.append(raw_bytes)
        _UNDO_TOTAL_BYTES += size

        # Evict oldest snapshots globally until under budget
        while _UNDO_TOTAL_BYTES > _MAX_UNDO_TOTAL_BYTES and _UNDO_HISTORY:
            oldest_key, oldest_dq = next(iter(_UNDO_HISTORY.items()))
            if oldest_dq:
                evicted = oldest_dq.popleft()
                if evicted is not None:
                    _UNDO_TOTAL_BYTES -= len(evicted)
            if not oldest_dq:
                _UNDO_HISTORY.pop(oldest_key, None)


def _pop_undo(key: str) -> tuple[bool, bytes | None, int]:
    global _UNDO_TOTAL_BYTES
    with _STATE_LOCK:
        dq = _UNDO_HISTORY.get(key)
        if not dq:
            return False, None, 0
        data = dq.pop()
        if data is not None:
            _UNDO_TOTAL_BYTES = max(0, _UNDO_TOTAL_BYTES - len(data))
        remaining = len(dq)
        if not dq:
            _UNDO_HISTORY.pop(key, None)
        else:
            _UNDO_HISTORY.move_to_end(key)
        return True, data, remaining


def _migrate_undo_key_locked(src_key: str, dst_key: str) -> None:
    """Move undo history from src_key to dst_key while keeping _UNDO_TOTAL_BYTES accurate.
    Caller must hold _STATE_LOCK."""
    global _UNDO_TOTAL_BYTES
    if src_key == dst_key:
        return
    old_src = _UNDO_HISTORY.pop(src_key, None)
    evicted_dst = _UNDO_HISTORY.pop(dst_key, None)
    if evicted_dst is not None:
        evicted_bytes = sum(len(b) for b in evicted_dst if b is not None)
        _UNDO_TOTAL_BYTES = max(0, _UNDO_TOTAL_BYTES - evicted_bytes)
    if old_src is not None:
        _UNDO_HISTORY[dst_key] = old_src
        _UNDO_HISTORY.move_to_end(dst_key)


def _file_fingerprint(path: Path, raw_bytes: bytes | None = None) -> tuple[int, str]:
    st = path.stat()
    data = raw_bytes if raw_bytes is not None else path.read_bytes()
    return st.st_mtime_ns, hashlib.sha256(data).hexdigest()[:8]


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.025 * (2**attempt))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _detect_text_encoding(raw_bytes: bytes) -> tuple[str, bytes]:
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return "utf-8", b"\xef\xbb\xbf"
    if raw_bytes.startswith(b"\xff\xfe"):
        return "utf-16-le", b"\xff\xfe"
    if raw_bytes.startswith(b"\xfe\xff"):
        return "utf-16-be", b"\xfe\xff"
    return "utf-8", b""


def _read_text_auto_encoding(path: Path, *, errors: str = "replace") -> str:
    raw_bytes = path.read_bytes()
    enc, bom = _detect_text_encoding(raw_bytes)
    payload = raw_bytes[len(bom) :] if bom else raw_bytes
    return payload.decode(enc, errors=errors)


def _match_glob_pattern(name: str, rel_posix: str, glob_pat: str, *, ignore_case: bool) -> bool:
    if ignore_case:
        g = glob_pat.lower()
        return fnmatch.fnmatchcase(name.lower(), g) or fnmatch.fnmatchcase(rel_posix.lower(), g)
    return fnmatch.fnmatchcase(name, glob_pat) or fnmatch.fnmatchcase(rel_posix, glob_pat)


def _read_text_with_format(path: Path) -> tuple[str, str, bytes, bytes, str]:
    raw_bytes = path.read_bytes()
    enc, bom = _detect_text_encoding(raw_bytes)
    payload = raw_bytes[len(bom) :] if bom else raw_bytes
    text = payload.decode(enc, errors="replace")
    crlf_count = text.count("\r\n")
    lf_count = text.count("\n") - crlf_count
    eol = "\r\n" if crlf_count > lf_count else "\n"
    return text.replace("\r\n", "\n"), eol, bom, raw_bytes, enc


def _write_text_with_format(
    path: Path, normalized_text: str, eol: str, bom: bytes | bool, encoding: str = "utf-8"
) -> bytes:
    out_text = normalized_text.replace("\r\n", "\n")
    if eol == "\r\n":
        out_text = out_text.replace("\n", "\r\n")
    bom_bytes = b"\xef\xbb\xbf" if bom is True else (b"" if bom is False else bom)
    encoded = bom_bytes + out_text.encode(encoding)
    _atomic_write_bytes(path, encoded)
    return encoded


def _make_unified_diff(old_text: str, new_text: str, label: str, max_lines: int = 80, max_line_chars: int = 300) -> str:
    diff_lines = [
        (line[:max_line_chars] + "... [line truncated]" if len(line) > max_line_chars else line)
        for line in difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            lineterm="",
            n=3,
        )
    ]
    if len(diff_lines) > max_lines:
        omitted = len(diff_lines) - max_lines
        diff_lines = diff_lines[:max_lines] + [f"... ({omitted} more diff lines omitted)"]
    return "\n".join(diff_lines)


def _find_closest_snippet(text: str, needle: str) -> dict[str, Any]:
    lines = text.splitlines()
    needle_lines = needle.splitlines() or [needle]
    win = max(1, len(needle_lines))
    best_ratio = 0.0
    best_start = 0
    if not lines:
        return {"best_ratio": 0.0, "hint": "File is empty."}
    for i in range(0, max(1, len(lines) - win + 1)):
        candidate = "\n".join(lines[i : i + win])
        ratio = difflib.SequenceMatcher(None, needle, candidate).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = i
    closest = "\n".join(lines[best_start : best_start + win])
    char_diff = list(
        difflib.unified_diff(
            needle_lines,
            closest.splitlines(),
            fromfile="expected_old_text",
            tofile=f"file_lines_{best_start + 1}_{best_start + win}",
            lineterm="",
            n=2,
        )
    )
    return {
        "closest_lines": f"{best_start + 1}-{min(len(lines), best_start + win)}",
        "similarity": round(best_ratio, 3),
        "diff": "\n".join(char_diff[:40]),
    }


def _common_leading_indent(lines: list[str]) -> str:
    indents = [line[: len(line) - len(line.lstrip(" \t"))] for line in lines if line.strip()]
    if not indents:
        return ""
    return min(indents, key=len)


def _reindent_replacement(matched_lines: list[str], src_lines: list[str], dst_lines: list[str]) -> list[str]:
    file_indent = _common_leading_indent(matched_lines)
    src_indent = _common_leading_indent(src_lines)
    dst_indent = _common_leading_indent(dst_lines)
    if file_indent == dst_indent:
        return dst_lines
    if file_indent == src_indent and dst_indent == src_indent:
        return dst_lines
    adjusted: list[str] = []
    for line in dst_lines:
        if not line.strip():
            adjusted.append("")
        elif dst_indent and line.startswith(dst_indent):
            adjusted.append(file_indent + line[len(dst_indent) :])
        elif not dst_indent:
            adjusted.append(file_indent + line)
        else:
            adjusted.append(file_indent + line.lstrip(" \t"))
    return adjusted


def _apply_edit_waterfall(
    normalized_text: str,
    old_text: str,
    new_text: str,
    *,
    replace_all: bool = False,
) -> tuple[str | None, int, str, dict[str, Any] | None]:
    """Aider/Claude Code hybrid matching waterfall:
    1. Exact match (strict multi-match rejection unless replace_all=True)
    2. Unique line-strip whitespace-tolerant fallback with automatic indent alignment
    3. On failure, return closest line range + difflib diff.
    """
    src = old_text.replace("\r\n", "\n")
    dst = new_text.replace("\r\n", "\n")
    if src == "":
        return None, 0, "invalid", {"error": "old_text must be non-empty."}

    cnt = normalized_text.count(src)
    if cnt == 1 or (cnt > 1 and replace_all):
        # Guard: if caller passed leading whitespace (e.g. '  return x') and exact match lands
        # mid-indentation (preceded by another space/tab instead of line start), fall through to
        # line-level whitespace_tolerant + _reindent_replacement so indentation isn't silently corrupted.
        mid_indent_hit = False
        if cnt == 1 and not replace_all and src[0] in (" ", "\t"):
            pos = normalized_text.find(src)
            if pos > 0 and normalized_text[pos - 1] in (" ", "\t"):
                mid_indent_hit = True
        if not mid_indent_hit:
            updated = normalized_text.replace(src, dst) if replace_all else normalized_text.replace(src, dst, 1)
            return updated, (cnt if replace_all else 1), "exact", None
    if cnt > 1:
        return None, 0, "ambiguous", {"error": f"old_text matched {cnt} times; provide more context or set replace_all=True."}

    # Fallback: line-level strip whitespace-tolerant match
    file_lines = normalized_text.split("\n")
    src_lines = src.split("\n")
    src_stripped = [l.strip() for l in src_lines]
    win = len(src_lines)
    hits: list[int] = []
    if win > 0 and len(file_lines) >= win:
        for i in range(0, len(file_lines) - win + 1):
            if [l.strip() for l in file_lines[i : i + win]] == src_stripped:
                hits.append(i)

    if len(hits) == 1:
        idx = hits[0]
        matched_lines = file_lines[idx : idx + win]
        dst_lines = _reindent_replacement(matched_lines, src_lines, dst.split("\n"))
        new_lines = file_lines[:idx] + dst_lines + file_lines[idx + win :]
        return "\n".join(new_lines), 1, "whitespace_tolerant", None
    if len(hits) > 1:
        return (
            None,
            0,
            "ambiguous_ws",
            {"error": f"old_text matched {len(hits)} times (whitespace-tolerant); provide more context."},
        )

    diag = _find_closest_snippet(normalized_text, src)
    return None, 0, "not_found", {"error": "old_text not found in file.", "closest_match": diag}


def _tail_lines_from_file(path: Path, count: int) -> tuple[list[str], int | None]:
    """Read last `count` lines efficiently from end of file (UTF-8 & UTF-16 BOM aware)."""
    size = path.stat().st_size
    with path.open("rb") as f_head:
        head = f_head.read(4)
    enc, bom = _detect_text_encoding(head)

    if size <= 512 * 1024:
        raw = path.read_bytes()
        payload = raw[len(bom) :] if bom else raw
        text = payload.decode(enc, errors="replace")
        all_lines = text.splitlines()
        return all_lines[-count:], len(all_lines)

    chunk_size = 65536
    buf = b""
    is_utf16 = enc in ("utf-16-le", "utf-16-be")
    nl_bytes = b"\n\x00" if enc == "utf-16-le" else (b"\x00\n" if enc == "utf-16-be" else b"\n")
    min_pos = len(bom) if bom else 0
    with path.open("rb") as f:
        pos = size
        while pos > min_pos and buf.count(nl_bytes) <= count + 1:
            remaining = pos - min_pos
            read_len = min(chunk_size, remaining)
            if is_utf16 and read_len < remaining and (read_len % 2 != 0):
                read_len -= 1
            pos -= read_len
            f.seek(pos)
            buf = f.read(read_len) + buf
    text = buf.decode(enc, errors="replace")
    lines = text.splitlines()
    return lines[-count:], None


def _build_dir_tree(root: Path, *, max_depth: int = 2, max_per_dir: int = 100) -> tuple[list[str], int]:
    max_depth = max(1, min(int(max_depth), 6))
    tree_lines: list[str] = []
    total_shown = 0

    def _walk(cur: Path, depth: int, prefix: str) -> None:
        nonlocal total_shown
        try:
            items = sorted(cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except PermissionError:
            tree_lines.append(f"{prefix}[PERMISSION DENIED]")
            return
        filtered = [x for x in items if not (x.is_dir() and x.name in TREE_SKIP_DIRS)]
        omitted = max(0, len(filtered) - max_per_dir)
        for item in filtered[:max_per_dir]:
            total_shown += 1
            if item.is_dir():
                tree_lines.append(f"{prefix}[DIR] {item.name}/")
                if depth < max_depth:
                    _walk(item, depth + 1, prefix + "  ")
            else:
                tree_lines.append(f"{prefix}[FILE] {item.name}")
        if omitted > 0:
            tree_lines.append(f"{prefix}... (+{omitted} more items)")

    _walk(root, 1, "")
    return tree_lines, total_shown


async def _run_subprocess_async(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise
    return (
        int(proc.returncode or 0),
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


async def _gather_project_context(root: Path) -> dict[str, Any] | None:
    markers = [
        "AGENTS.md",
        "README.md",
        "CLAUDE.md",
        "GEMINI.md",
        "docs/PROGRESS.md",
        ".agent/rules",
        "pyproject.toml",
        "package.json",
    ]
    is_git, docs_present = await asyncio.to_thread(
        lambda: ((root / ".git").exists(), [m for m in markers if (root / m).exists()])
    )
    if not is_git and not docs_present:
        return None
    ctx: dict[str, Any] = {"is_git_repo": is_git, "docs_present": docs_present}
    git = shutil.which("git")
    if is_git and git:
        try:
            rc, out, _ = await _run_subprocess_async([git, "status", "-sb"], cwd=str(root), timeout=3.0)
            if rc == 0:
                ctx["git_status"] = out.strip().splitlines()[:30]
        except Exception:
            pass
        try:
            rc, out, _ = await _run_subprocess_async([git, "log", "-n", "3", "--oneline"], cwd=str(root), timeout=3.0)
            if rc == 0:
                ctx["recent_commits"] = out.strip().splitlines()
        except Exception:
            pass
    return ctx


_OUTLINE_REGEX_MAP: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    ".ts": [
        ("class", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
        ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")),
        ("type", re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*=")),
        ("function", re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(")),
        ("const_fn", re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>")),
    ],
    ".go": [
        ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")),
        ("func", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(")),
    ],
    ".rs": [
        ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_]\w*)")),
        ("enum", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_]\w*)")),
        ("trait", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_]\w*)")),
        ("impl", re.compile(r"^\s*impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<>,\s]*)")),
        ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]")),
    ],
    ".ps1": [
        ("class", re.compile(r"^\s*class\s+([A-Za-z_]\w*)", re.IGNORECASE)),
        ("function", re.compile(r"^\s*(?:function|filter)\s+([A-Za-z_][\w-]*)", re.IGNORECASE)),
    ],
    ".c": [
        ("struct", re.compile(r"^\s*(?:typedef\s+)?(?:struct|union|enum)\s+([A-Za-z_]\w*)")),
        ("class", re.compile(r"^\s*(?:template\s*<[^>]*>\s*)?(?:class|namespace)\s+([A-Za-z_][\w:]*)")),
        (
            "function",
            re.compile(
                r"^(?!\s*(?:if|for|while|switch|catch|return|else|do|sizeof|typedef|#|//|/\*)\b)"
                r"\s*(?:[A-Za-z_][\w:*&<>\s]*?\s+)?([A-Za-z_~][\w:~]*)\s*\([^;]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?(?:\{|$)"
            ),
        ),
    ],
}
for _alias in (".tsx", ".js", ".jsx", ".mjs", ".cjs"):
    _OUTLINE_REGEX_MAP[_alias] = _OUTLINE_REGEX_MAP[".ts"]
_OUTLINE_REGEX_MAP[".psm1"] = _OUTLINE_REGEX_MAP[".ps1"]
for _c_alias in (".h", ".cpp", ".hpp", ".cc", ".hh"):
    _OUTLINE_REGEX_MAP[_c_alias] = _OUTLINE_REGEX_MAP[".c"]

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_MD_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _estimate_brace_end(lines: list[str], start_idx: int) -> int:
    depth = 0
    seen_open = False
    for i in range(start_idx, len(lines)):
        line = lines[i]
        for ch in line:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return i + 1
    return start_idx + 1


def _extract_code_outline(path: Path, max_chars: int) -> dict[str, Any]:
    ext = path.suffix.lower()
    text = _read_text_auto_encoding(path, errors="replace")
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []
    formatted_lines: list[str] = []

    if ext in (".py", ".pyw"):
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            return {"ok": False, "path": str(path), "error": f"Python syntax error while building outline: {exc}"}

        def _visit(body: list[ast.stmt], depth: int) -> None:
            indent = "  " * depth
            for node in body:
                if isinstance(node, ast.ClassDef):
                    end = getattr(node, "end_lineno", node.lineno) or node.lineno
                    bases = ", ".join(ast.unparse(b) for b in node.bases) if node.bases else ""
                    sig = f"class {node.name}({bases})" if bases else f"class {node.name}"
                    symbols.append({"kind": "class", "name": node.name, "start_line": node.lineno, "end_line": end, "depth": depth})
                    formatted_lines.append(f"L{node.lineno}-L{end} {indent}{sig}")
                    _visit(node.body, depth + 1)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno) or node.lineno
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    try:
                        args_s = ast.unparse(node.args)
                    except Exception:
                        args_s = "..."
                    if len(args_s) > 90:
                        args_s = args_s[:87] + "..."
                    sig = f"{prefix} {node.name}({args_s})"
                    symbols.append({"kind": prefix, "name": node.name, "start_line": node.lineno, "end_line": end, "depth": depth})
                    formatted_lines.append(f"L{node.lineno}-L{end} {indent}{sig}")
                    # Include nested functions/classes one level deeper
                    nested = [n for n in node.body if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
                    if nested:
                        _visit(nested, depth + 1)

        _visit(tree.body, 0)
    elif ext in (".md", ".markdown"):
        in_fence = False
        fence_marker = ""
        raw_headings: list[tuple[int, int, str]] = []
        for idx, line in enumerate(lines):
            fm = _MD_FENCE_RE.match(line)
            if fm:
                if not in_fence:
                    in_fence = True
                    fence_marker = fm.group(1)
                elif line.strip().startswith(fence_marker):
                    in_fence = False
                    fence_marker = ""
                continue
            if in_fence:
                continue
            hm = _MD_HEADING_RE.match(line)
            if hm:
                level = len(hm.group(1))
                title = hm.group(2).strip()
                raw_headings.append((idx + 1, level, title))
        total_lines = len(lines)
        for h_i, (start_ln, level, title) in enumerate(raw_headings):
            end_ln = total_lines
            for next_start, next_level, _ in raw_headings[h_i + 1 :]:
                if next_level <= level:
                    end_ln = next_start - 1
                    break
            indent = "  " * (level - 1)
            hashes = "#" * level
            symbols.append({"kind": f"h{level}", "name": title, "start_line": start_ln, "end_line": end_ln, "depth": level - 1})
            formatted_lines.append(f"L{start_ln}-L{end_ln} {indent}{hashes} {title}")
    elif ext in _OUTLINE_REGEX_MAP:
        patterns = _OUTLINE_REGEX_MAP[ext]
        for idx, line in enumerate(lines):
            for kind, rx in patterns:
                m = rx.match(line)
                if m:
                    name = m.group(1).strip()
                    end_line = _estimate_brace_end(lines, idx) if "{" in line or (idx + 1 < len(lines) and "{" in lines[idx + 1]) else (idx + 1)
                    symbols.append({"kind": kind, "name": name, "start_line": idx + 1, "end_line": end_line})
                    formatted_lines.append(f"L{idx + 1}-L{end_line} {line.strip()[:120]}")
                    break
    else:
        return {
            "ok": False,
            "path": str(path),
            "error": f"Outline mode supports .py/.pyw/.ts/.tsx/.js/.jsx/.mjs/.go/.rs/.ps1/.c/.h/.cpp/.hpp/.md (got '{ext}'). Read with start_line/max_lines instead.",
        }

    outline_text, truncated = truncate_output("\n".join(formatted_lines), max_chars)
    return {
        "ok": True,
        "path": str(path),
        "mode": "outline",
        "total_lines": len(lines),
        "symbol_count": len(symbols),
        "truncated": truncated,
        "outline": outline_text,
        "symbols": symbols[:200],
    }


def _parse_xlsx_anchor(target: str) -> tuple[str, str | None]:
    """Split 'path/to/file.xlsx#Sheet1!A1:D50' into ('path/to/file.xlsx', 'Sheet1!A1:D50')."""
    if "#" not in target:
        return target, None
    file_part, anchor = target.split("#", 1)
    if file_part.lower().endswith(".xlsx") and anchor.strip():
        return file_part, anchor.strip()
    return target, None


def _read_rich_document(
    path: Path,
    max_chars: int,
    *,
    start_line: int = 1,
    max_lines: int = 250,
    sheet_spec: str | None = None,
) -> dict[str, Any]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]
        except ImportError:
            return {
                "ok": False,
                "error": "PDF extraction requires 'pypdf' (not installed in gateway venv). Install via 'uv add pypdf' in gateway/ or inspect with shell_run.",
            }
        reader = PdfReader(str(path))
        total_pages = len(reader.pages)
        start_page = max(1, start_line)
        page_limit = max(1, min(max_lines, 500))
        end_page = min(total_pages, start_page + page_limit - 1)
        parts: list[str] = []
        for idx in range(start_page, end_page + 1):
            page = reader.pages[idx - 1]
            parts.append(f"--- Page {idx}/{total_pages} ---\n{(page.extract_text() or '').strip()}")
        joined, char_truncated = truncate_output("\n\n".join(parts), max_chars)
        return {
            "ok": True,
            "type": "pdf",
            "path": str(path),
            "pages": total_pages,
            "start_page": start_page,
            "end_page": end_page if parts else start_page - 1,
            "has_more": end_page < total_pages,
            "truncated": char_truncated or (end_page < total_pages),
            "content": joined,
        }

    if ext == ".docx":
        try:
            import docx  # type: ignore[import-not-found]
        except ImportError:
            return {
                "ok": False,
                "error": "DOCX extraction requires 'python-docx' (not installed in gateway venv). Install via 'uv add python-docx' in gateway/.",
            }
        doc = docx.Document(str(path))
        blocks: list[str] = [p.text for p in doc.paragraphs if p.text.strip()]
        for t_idx, table in enumerate(doc.tables, 1):
            rows = [" | ".join(cell.text.strip().replace("\n", " ") for cell in row.cells) for row in table.rows]
            if rows:
                blocks.append(f"[Table {t_idx}]\n" + "\n".join(rows))
        total_blocks = len(blocks)
        start_block = max(1, start_line)
        block_limit = max(1, min(max_lines, 500))
        end_block = min(total_blocks, start_block + block_limit - 1)
        sliced = blocks[start_block - 1 : end_block] if total_blocks > 0 and start_block <= total_blocks else []
        joined, char_truncated = truncate_output("\n\n".join(sliced), max_chars)
        return {
            "ok": True,
            "type": "docx",
            "path": str(path),
            "paragraphs": len(doc.paragraphs),
            "tables": len(doc.tables),
            "total_blocks": total_blocks,
            "start_block": start_block,
            "end_block": end_block if sliced else start_block - 1,
            "has_more": end_block < total_blocks,
            "truncated": char_truncated or (end_block < total_blocks),
            "content": joined,
        }

    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore[import-not-found]
            from openpyxl.utils.cell import range_boundaries  # type: ignore[import-not-found]
        except ImportError:
            return {
                "ok": False,
                "error": "XLSX extraction requires 'openpyxl' (not installed in gateway venv). Install via 'uv add openpyxl' in gateway/.",
            }
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            all_sheets = list(wb.sheetnames)
            selected_sheet: str | None = None
            cell_range: str | None = None
            min_col: int | None = None
            max_col: int | None = None
            range_min_row: int | None = None
            range_max_row: int | None = None

            if sheet_spec:
                if "!" in sheet_spec:
                    s_part, r_part = sheet_spec.split("!", 1)
                    selected_sheet = s_part.strip().strip("'\"")
                    cell_range = r_part.strip()
                else:
                    selected_sheet = sheet_spec.strip().strip("'\"")
                if selected_sheet not in wb.sheetnames:
                    return {
                        "ok": False,
                        "type": "xlsx",
                        "path": str(path),
                        "sheets": all_sheets,
                        "error": f"Sheet '{selected_sheet}' not found. Available sheets: {all_sheets}",
                    }
                if cell_range:
                    try:
                        min_col, range_min_row, max_col, range_max_row = range_boundaries(cell_range)
                    except Exception as exc:
                        return {
                            "ok": False,
                            "type": "xlsx",
                            "path": str(path),
                            "error": f"Invalid cell range '{cell_range}': {exc}",
                        }
                target_sheets = [selected_sheet]
            else:
                target_sheets = all_sheets

            row_limit = max(1, min(max_lines, 500))
            if range_min_row is not None and range_max_row is not None:
                start_row = range_min_row + max(0, start_line - 1)
                end_row_target = min(range_max_row, start_row + row_limit - 1)
                hard_max_row = range_max_row
            else:
                start_row = max(1, start_line)
                end_row_target = start_row + row_limit - 1
                hard_max_row = None

            parts = []
            any_more = False
            for name in target_sheets:
                ws = wb[name]
                rows_out: list[str] = []
                iter_kwargs: dict[str, Any] = {"min_row": start_row, "values_only": True}
                if min_col is not None:
                    iter_kwargs["min_col"] = min_col
                if max_col is not None:
                    iter_kwargs["max_col"] = max_col
                if hard_max_row is not None:
                    iter_kwargs["max_row"] = hard_max_row

                for r_idx, row in enumerate(ws.iter_rows(**iter_kwargs), start_row):
                    if r_idx > end_row_target:
                        next_start = (start_line + row_limit) if (range_min_row is not None) else (end_row_target + 1)
                        rows_out.append(
                            f"... (sheet rows paused at row {end_row_target}; pass start_line={next_start} for next page)"
                        )
                        any_more = True
                        break
                    if any(v is not None for v in row):
                        rows_out.append(f"R{r_idx}: " + " | ".join("" if v is None else str(v) for v in row))
                header_range = f" {cell_range}" if cell_range else f" (rows {start_row}..{end_row_target})"
                parts.append(f"=== Sheet: {name}{header_range} ===\n" + "\n".join(rows_out))
            joined, char_truncated = truncate_output("\n\n".join(parts), max_chars)
            res_xlsx: dict[str, Any] = {
                "ok": True,
                "type": "xlsx",
                "path": str(path),
                "sheets": all_sheets,
                "start_row": start_row,
                "end_row": end_row_target,
                "has_more": any_more,
                "truncated": char_truncated or any_more,
                "content": joined,
            }
            if selected_sheet:
                res_xlsx["selected_sheet"] = selected_sheet
            if cell_range:
                res_xlsx["range"] = cell_range
            try:
                _record_observed(str(path.resolve(strict=False)), _file_fingerprint(path))
            except Exception:
                pass
            return res_xlsx
        finally:
            wb.close()

    return {"ok": False, "error": f"Unsupported rich document format: {ext}"}


def _write_xlsx_range(
    path: Path,
    content: str,
    sheet_spec: str | None = None,
) -> dict[str, Any]:
    try:
        import openpyxl  # type: ignore[import-not-found]
        from openpyxl.utils.cell import range_boundaries  # type: ignore[import-not-found]
    except ImportError:
        return {
            "ok": False,
            "error": "XLSX writing requires 'openpyxl' (not installed in gateway venv).",
        }
    try:
        parsed = json.loads(content)
    except Exception as exc:
        return {"ok": False, "error": f"XLSX write requires JSON 2D array or {{sheet: [[...]]}} content: {exc}"}

    selected_sheet: str | None = None
    cell_range: str | None = None
    start_col, start_row = 1, 1
    max_col_bound: int | None = None
    max_row_bound: int | None = None
    if isinstance(parsed, dict):
        if not parsed:
            return {"ok": False, "error": "XLSX write object must contain at least one sheet."}
        for s_name, grid in parsed.items():
            if not isinstance(grid, list):
                return {"ok": False, "error": f"Sheet '{s_name}' value must be a 2D list."}
    elif isinstance(parsed, list):
        if sheet_spec:
            if "!" in sheet_spec:
                s_part, r_part = sheet_spec.split("!", 1)
                selected_sheet = s_part.strip().strip("'\"")
                cell_range = r_part.strip()
            else:
                selected_sheet = sheet_spec.strip().strip("'\"")
        if cell_range:
            try:
                min_c, min_r, _max_c, _max_r = range_boundaries(cell_range)
                start_col = int(min_c or 1)
                start_row = int(min_r or 1)
                if ":" in cell_range:
                    max_col_bound = int(_max_c) if _max_c is not None else None
                    max_row_bound = int(_max_r) if _max_r is not None else None
            except Exception as exc:
                return {"ok": False, "error": f"Invalid cell range '{cell_range}': {exc}"}
            if max_row_bound is not None and len(parsed) > (max_row_bound - start_row + 1):
                return {
                    "ok": False,
                    "error": (
                        f"Data has {len(parsed)} rows, exceeding explicit range '{cell_range}' "
                        f"capacity ({max_row_bound - start_row + 1} rows)."
                    ),
                }
            if max_col_bound is not None:
                allowed_cols = max_col_bound - start_col + 1
                max_data_cols = max((len(r) if isinstance(r, list) else 1 for r in parsed), default=0)
                if max_data_cols > allowed_cols:
                    return {
                        "ok": False,
                        "error": (
                            f"Data has {max_data_cols} columns, exceeding explicit range '{cell_range}' "
                            f"capacity ({allowed_cols} columns)."
                        ),
                    }
    else:
        return {"ok": False, "error": "XLSX write content must be a JSON 2D array or {sheet: [[...]]} object."}

    resolved_key = str(path.resolve(strict=False))
    is_new_wb = not (path.exists() and path.is_file())
    orig_xlsx_bytes: bytes | None = None
    if not is_new_wb:
        orig_xlsx_bytes = path.read_bytes()
        wb = openpyxl.load_workbook(str(path))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()

    try:
        sheets_written: list[str] = []
        total_cells = 0
        total_rows = 0

        if isinstance(parsed, dict):
            first_new_sheet_used = False
            for s_name, grid in parsed.items():
                if s_name in wb.sheetnames:
                    ws = wb[s_name]
                elif is_new_wb and not first_new_sheet_used and wb.sheetnames == ["Sheet"]:
                    ws = wb.active
                    ws.title = str(s_name)
                    first_new_sheet_used = True
                else:
                    ws = wb.create_sheet(title=str(s_name))
                for r_off, row in enumerate(grid, 1):
                    if not isinstance(row, list):
                        row = [row]
                    for c_off, val in enumerate(row, 1):
                        ws.cell(row=r_off, column=c_off, value=val)
                        total_cells += 1
                    total_rows += 1
                sheets_written.append(str(s_name))
            range_used = None
        else:
            if selected_sheet:
                if selected_sheet in wb.sheetnames:
                    ws = wb[selected_sheet]
                elif is_new_wb and wb.sheetnames == ["Sheet"]:
                    ws = wb.active
                    ws.title = selected_sheet
                else:
                    ws = wb.create_sheet(title=selected_sheet)
            else:
                ws = wb.active
                selected_sheet = ws.title

            for r_off, row in enumerate(parsed):
                if not isinstance(row, list):
                    row = [row]
                for c_off, val in enumerate(row):
                    ws.cell(row=start_row + r_off, column=start_col + c_off, value=val)
                    total_cells += 1
                total_rows += 1
            sheets_written.append(selected_sheet)
            range_used = cell_range

        buf = io.BytesIO()
        wb.save(buf)
        data = buf.getvalue()
        _push_undo(resolved_key, orig_xlsx_bytes)
        _atomic_write_bytes(path, data)
        resolved_key = str(path.resolve())
        _record_observed(resolved_key, _file_fingerprint(path, data))
        out: dict[str, Any] = {
            "ok": True,
            "path": str(path),
            "mode": "xlsx_write",
            "sheets_written": sheets_written,
            "rows_written": total_rows,
            "cells_written": total_cells,
            "bytes": len(data),
        }
        if range_used:
            out["range"] = range_used
        return out
    finally:
        wb.close()


def _redistribute_batch_budget(results: list[dict[str, Any]], total_budget: int) -> None:
    """Water-filling budget allocator for read_file(paths=[...]):
    short files keep 100% of their text and donate unused budget to larger files."""
    total_budget = max(1000, int(total_budget))
    entries: list[tuple[int, str, str]] = []
    for idx, item in enumerate(results):
        if not isinstance(item, dict) or not item.get("ok"):
            continue
        for key in ("content", "tree", "outline"):
            val = item.get(key)
            if isinstance(val, str):
                entries.append((idx, key, val))
                break
    if not entries:
        return
    total_len = sum(len(t) for _, _, t in entries)
    if total_len <= total_budget:
        return

    # Sort ascending by text length so small files are satisfied first
    entries_sorted = sorted(entries, key=lambda x: len(x[2]))
    rem_budget = total_budget
    rem_count = len(entries_sorted)
    for idx, key, text in entries_sorted:
        fair = max(500, rem_budget // max(1, rem_count))
        if len(text) <= fair:
            rem_budget = max(0, rem_budget - len(text))
        else:
            trimmed, was_trunc = truncate_output(text, fair)
            results[idx][key] = trimmed
            if was_trunc:
                results[idx]["truncated"] = True
            rem_budget = max(0, rem_budget - len(trimmed))
        rem_count -= 1


def _sync_syntax_verify(path: Path) -> dict[str, Any]:
    report: dict[str, Any] = {}
    ext = path.suffix.lower()
    try:
        if ext == ".py":
            src = _read_text_auto_encoding(path, errors="strict")
            compile(src, str(path), "exec")
            report["syntax"] = "python syntax OK"
        elif ext == ".json":
            json.loads(_read_text_auto_encoding(path, errors="strict"))
            report["syntax"] = "json OK"
        elif ext == ".toml":
            tomllib.loads(_read_text_auto_encoding(path, errors="strict"))
            report["syntax"] = "toml OK"
        elif ext in (".yaml", ".yml"):
            try:
                import yaml  # type: ignore[import-untyped]
                yaml.safe_load(_read_text_auto_encoding(path, errors="strict"))
                report["syntax"] = "yaml OK"
            except ImportError:
                pass
    except Exception as exc:
        report["syntax_error"] = str(exc)
    return report


async def _run_quick_verify(path: Path) -> dict[str, Any]:
    ext = path.suffix.lower()
    if ext in (".py", ".json", ".toml", ".yaml", ".yml"):
        report = await asyncio.to_thread(_sync_syntax_verify, path)
    else:
        report = {}
        if ext in (".js", ".mjs"):
            node = shutil.which("node")
            if node:
                try:
                    rc, out, err = await _run_subprocess_async([node, "--check", str(path)], timeout=5.0)
                    if rc == 0:
                        report["syntax"] = "node --check OK"
                    else:
                        report["syntax_error"] = (err or out).strip()
                except Exception as exc:
                    report["syntax_error"] = str(exc)
        elif ext in (".ps1", ".psm1"):
            pwsh = find_pwsh()
            if pwsh:
                try:
                    escaped = str(path).replace("'", "''")
                    ps_cmd = (
                        f"[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                        f"$OutputEncoding = [Console]::OutputEncoding; "
                        f"$errs = $null; "
                        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{escaped}', [ref]$null, [ref]$errs); "
                        f"if ($errs -and $errs.Count -gt 0) {{ $errs | ForEach-Object {{ [Console]::Out.WriteLine($_.ToString()) }}; exit 1 }}"
                    )
                    rc, out, err = await _run_subprocess_async(
                        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                        timeout=5.0,
                    )
                    if rc == 0:
                        report["syntax"] = "powershell AST OK"
                    else:
                        report["syntax_error"] = (err or out).strip()[:400]
                except Exception as exc:
                    report["syntax_error"] = str(exc)

    git = shutil.which("git")
    if git:
        try:
            rc, out, _ = await _run_subprocess_async(
                [git, "diff", "--stat", "--", str(path)],
                cwd=str(path.parent),
                timeout=3.0,
            )
            if rc == 0 and out.strip():
                report["git_diff_stat"] = out.strip()
        except Exception:
            pass
    return report


def _apply_crop(img: Image.Image, crop: list[int] | None) -> tuple[Image.Image | None, str | None]:
    if crop is None:
        return img, None
    if not isinstance(crop, list) or len(crop) != 4:
        return None, "crop must be a 4-integer list [x, y, w, h]."
    if any(isinstance(v, bool) for v in crop):
        return None, "crop values must be integers [x, y, w, h], not booleans."
    try:
        x, y, w, h = (int(v) for v in crop)
    except (TypeError, ValueError):
        return None, "crop values must be integers [x, y, w, h]."
    if w <= 0 or h <= 0:
        return None, "crop width and height must be positive."
    img_w, img_h = img.size
    if x >= img_w or y >= img_h or (x + w) <= 0 or (y + h) <= 0:
        return None, f"crop [{x}, {y}, {w}, {h}] is outside image bounds ({img_w}x{img_h})."
    left = max(0, x)
    top = max(0, y)
    right = min(x + w, img_w)
    bottom = min(y + h, img_h)
    return img.crop((left, top, right, bottom)), None


READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
LOCAL_WRITE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
LOCAL_EXEC_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)


def _resolve_shell_session_key(session: str, ctx: Context | None) -> str:
    """Isolate the default ConPTY session per negotiated HTTP mcp-session-id so
    concurrent stateful conversations (e.g. Gemini Web) never contend on or
    pollute a shared 'default' shell. Stateless / headerless clients fall back
    to 'default' rather than spawning a fresh ConPTY per request; explicit
    non-'default' session names remain shared across conversations."""
    if session != "default" or ctx is None:
        return session
    sid: str | None = None
    try:
        request_ctx = getattr(ctx, "request_context", None)
        if request_ctx is not None:
            req = getattr(request_ctx, "request", None)
            headers = getattr(req, "headers", None) if req is not None else None
            if headers is not None:
                raw_hdr = headers.get("mcp-session-id")
                if isinstance(raw_hdr, str) and raw_hdr.strip():
                    sid = raw_hdr.strip()
            if not sid:
                sess_obj = getattr(request_ctx, "session", None)
                conn = getattr(sess_obj, "_connection", None) if sess_obj is not None else None
                conn_sid = getattr(conn, "session_id", None) if conn is not None else None
                if isinstance(conn_sid, str) and conn_sid.strip():
                    sid = conn_sid.strip()
    except Exception:
        sid = None
    if not sid:
        return session
    safe_sid = re.sub(r"[^A-Za-z0-9_-]", "", sid)[:12]
    if not safe_sid:
        return session
    return f"default__{safe_sid}"


def register_core_tools(mcp: FastMCP, *, shell_pool: ConPTYShellPool, image_pipeline: ImagePipeline) -> None:
    @mcp.tool(annotations=LOCAL_EXEC_ANNOTATIONS)
    async def shell_run(
        command: str,
        session: str = "default",
        cwd: str | None = None,
        timeout_sec: float = 15.0,
        reset: bool = False,
        interrupt: bool = False,
        close: bool = False,
        raw_stdin: bool = False,
        max_output_chars: int = 16000,
        compact: bool = True,
        redact_secrets: bool = False,
        detach: bool = False,
        log_path: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Run a PowerShell command in a persistent stateful Windows ConPTY session.
        Working directory, env vars, local variables, and venv persist across calls with the same session name.
        The 'default' session is automatically isolated per conversation; pass a custom session name to share across conversations.
        For concurrent commands in the same conversation, pass distinct session names (e.g. session='s2')—concurrent calls to the same busy session fail fast with busy=True instead of hanging.
        For large directory file/content searches, prefer search_files (built-in ignore rules and result caps) over running raw rg/Get-ChildItem here.
        Single-call wait timeout defaults to 15s and is capped at 18s total wall-clock including cold start (longer commands return timed_out=True, still_running=True for polling).
        Supports multi-line scripts, quotes, and here-strings cleanly.
        Pass command='' to poll output/completion of a still-running command (waits up to 5s per poll), raw_stdin=True to feed raw input
        to an interactive REPL/prompt (e.g. python -i, gdb, ssh, y/n), interrupt=True to send Ctrl+C
        without losing cwd/venv, close=True to terminate and free the session without respawning,
        reset=True to restart the session, or compact=False for verbatim raw output.
        Pass detach=True (with optional log_path) to launch a long-running background job/tunnel as an independent OS process
        that breaks away from the gateway Job Object and survives MCP session resets and gateway restarts.
        Pass redact_secrets=True to redact high-confidence secrets/tokens in output (default False)."""
        if detach:
            return await asyncio.to_thread(
                spawn_detached_command,
                command,
                cwd=cwd,
                log_path=log_path,
            )

        pool_session = _resolve_shell_session_key(session, ctx)
        if (
            pool_session.startswith("default__")
            and (interrupt or (not command.strip() and not reset and not close and not raw_stdin))
        ):
            pool_session = shell_pool.resolve_default_interrupt_target(pool_session)

        async def _on_progress(progress: float, total: float, message: str) -> None:
            if ctx is not None:
                try:
                    display_msg = message.replace(pool_session, session) if pool_session != session else message
                    await ctx.report_progress(progress=progress, total=total, message=display_msg)
                except Exception:
                    pass

        res = await shell_pool.run(
            command=command,
            session=pool_session,
            cwd=cwd,
            timeout_sec=timeout_sec,
            reset=reset,
            interrupt=interrupt,
            close=close,
            raw_stdin=raw_stdin,
            max_output_chars=max_output_chars,
            compact=compact,
            on_progress=_on_progress if ctx is not None else None,
        )
        if pool_session != session:
            res["session"] = session
            for field_name in ("hint", "error"):
                val = res.get(field_name)
                if isinstance(val, str) and pool_session in val:
                    res[field_name] = val.replace(pool_session, session)
        if redact_secrets and isinstance(res.get("output"), str) and res["output"]:
            redacted, n_red = redact_secrets_text(res["output"])
            if n_red > 0:
                res["output"] = redacted
                res["redacted_secrets"] = n_red
        return res

    def _sync_read_text_file(
        p: Path,
        *,
        start_line: int,
        max_lines: int,
        max_chars: int,
    ) -> dict[str, Any]:
        file_size = p.stat().st_size
        resolved_key = str(p.resolve())
        if file_size <= _STREAMING_FILE_THRESHOLD:
            try:
                raw_bytes = p.read_bytes()
                _record_observed(resolved_key, _file_fingerprint(p, raw_bytes))
            except Exception:
                raw_bytes = None
        else:
            raw_bytes = None

        if start_line < 0:
            tail_count = min(abs(start_line), 1000)
            chunk, total = _tail_lines_from_file(p, tail_count)
            if total is not None:
                actual_start = max(1, total - len(chunk) + 1)
                numbered = "\n".join(f"{actual_start + i}: {line}" for i, line in enumerate(chunk))
            else:
                actual_start = -len(chunk)
                numbered = "\n".join(f"(-{len(chunk) - i}): {line}" for i, line in enumerate(chunk))
            numbered, char_truncated = truncate_output(numbered, max_chars)
            return {
                "ok": True,
                "path": str(p),
                "mode": "tail",
                "total_lines": total,
                "start_line": actual_start,
                "end_line": total if total is not None else -1,
                "truncated": char_truncated,
                "content": numbered,
            }

        start_line = max(1, start_line)
        if file_size > _STREAMING_FILE_THRESHOLD:
            with p.open("rb") as f_head:
                head = f_head.read(4)
            enc, _bom = _detect_text_encoding(head)
            stream_enc = "utf-8-sig" if enc == "utf-8" else ("utf-16" if enc in ("utf-16-le", "utf-16-be") else enc)
            with p.open("r", encoding=stream_enc, errors="replace") as f:
                raw_slice = list(itertools.islice(f, start_line - 1, start_line - 1 + max_lines + 1))
            has_more = len(raw_slice) > max_lines
            chunk = [ln.rstrip("\r\n") for ln in raw_slice[:max_lines]]
            numbered = "\n".join(f"{start_line + i}: {line}" for i, line in enumerate(chunk))
            numbered, char_truncated = truncate_output(numbered, max_chars)
            return {
                "ok": True,
                "path": str(p),
                "streaming": True,
                "file_bytes": file_size,
                "total_lines": None,
                "start_line": start_line,
                "end_line": start_line + len(chunk) - 1 if chunk else start_line - 1,
                "truncated": has_more or char_truncated,
                "content": numbered,
            }

        if raw_bytes is not None:
            enc, bom = _detect_text_encoding(raw_bytes)
            payload = raw_bytes[len(bom) :] if bom else raw_bytes
            text = payload.decode(enc, errors="replace")
        else:
            with p.open("rb") as f_head:
                head = f_head.read(4)
            enc, bom = _detect_text_encoding(head)
            if enc == "utf-8":
                text = p.read_text(encoding="utf-8-sig", errors="replace")
            else:
                raw_all = p.read_bytes()
                text = raw_all[len(bom) :].decode(enc, errors="replace")
        lines = text.splitlines()
        total = len(lines)
        chunk = lines[start_line - 1 : start_line - 1 + max_lines]
        numbered = "\n".join(f"{start_line + i}: {line}" for i, line in enumerate(chunk))
        numbered, char_truncated = truncate_output(numbered, max_chars)
        return {
            "ok": True,
            "path": str(p),
            "total_lines": total,
            "start_line": start_line,
            "end_line": start_line + len(chunk) - 1 if chunk else start_line - 1,
            "truncated": ((start_line - 1 + len(chunk)) < total) or char_truncated,
            "content": numbered,
        }

    async def _read_single_path(
        target: str,
        *,
        start_line: int,
        max_lines: int,
        max_chars: int,
        depth: int,
        project_context: bool,
        outline: bool,
    ) -> dict[str, Any]:
        clean_target, xlsx_anchor = _parse_xlsx_anchor(target)
        p = Path(clean_target).expanduser()
        if _is_blocked_secret_path(p):
            return {
                "ok": False,
                "path": str(p),
                "error": "Access denied: .secrets directory is protected by LZX security policy.",
            }
        prot_err = _is_protected_read_path(p)
        if prot_err:
            return {"ok": False, "path": str(p), "error": prot_err}
        exists, is_dir = await asyncio.to_thread(lambda: (p.exists(), p.is_dir()))
        if not exists:
            return {"ok": False, "path": str(p), "error": f"File not found: {p}"}
        if is_dir:
            tree_lines, shown = await asyncio.to_thread(_build_dir_tree, p, max_depth=depth)
            tree_text, truncated = truncate_output("\n".join(tree_lines), max_chars)
            out: dict[str, Any] = {
                "ok": True,
                "type": "directory",
                "path": str(p),
                "depth": max(1, min(int(depth), 6)),
                "count": shown,
                "truncated": truncated,
                "tree": tree_text,
            }
            if project_context:
                pctx = await _gather_project_context(p)
                if pctx is not None:
                    out["project_context"] = pctx
            return out
        ext = p.suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            fsize = await asyncio.to_thread(lambda: p.stat().st_size)
            return {
                "ok": False,
                "path": str(p),
                "error": f"'{p.name}' is an image ({fsize/1024:.1f} KB). Call read_image_fast(path='{p}') for 100x faster WebP + short-URL viewing.",
            }
        if await asyncio.to_thread(is_media_file, p):
            fsize = await asyncio.to_thread(lambda: p.stat().st_size)
            return {
                "ok": False,
                "path": str(p),
                "error": f"'{p.name}' is a video/audio media file ({fsize/1024/1024:.2f} MB). Call read_image_fast(path='{p}') for native multimodal proxy + 10-min HTTPS short-URL delivery.",
            }
        try:
            if ext in RICH_DOC_EXTENSIONS:
                return await asyncio.to_thread(
                    _read_rich_document,
                    p,
                    max_chars,
                    start_line=start_line,
                    max_lines=max_lines,
                    sheet_spec=xlsx_anchor,
                )
            if await asyncio.to_thread(_is_probably_binary, p):
                fsize = await asyncio.to_thread(lambda: p.stat().st_size)
                return {
                    "ok": False,
                    "type": "binary",
                    "path": str(p),
                    "file_bytes": fsize,
                    "error": f"'{p.name}' appears to be a binary file ({fsize/1024:.1f} KB). Use shell_run to inspect binary files.",
                }
            if outline:
                return await asyncio.to_thread(_extract_code_outline, p, max_chars)

            max_lines = max(1, min(max_lines, 1000))
            return await asyncio.to_thread(
                _sync_read_text_file, p, start_line=start_line, max_lines=max_lines, max_chars=max_chars
            )
        except Exception as exc:
            return {"ok": False, "path": str(p), "error": f"Failed to read '{p.name}': {exc}"}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def read_file(
        path: str = "",
        start_line: int = 1,
        max_lines: int = 250,
        max_chars: int = 24000,
        paths: list[str] | None = None,
        depth: int = 2,
        project_context: bool = True,
        outline: bool = False,
        redact_secrets: bool = False,
    ) -> dict[str, Any]:
        """All-in-one local reader: text files (line numbers, pagination, streaming for >1MB files,
        start_line < 0 reverse tail), outline=True lightweight AST/regex code skeleton (<5ms without LSP,
        supports .py/.pyw/.ts/.js/.go/.rs/.ps1/.c/.h/.cpp/.hpp/.md), multi-file batch reading via paths=[...],
        recursive directory trees (pass a directory path with depth=1..6; auto-skips
        .git/node_modules/.venv/__pycache__/.secrets and includes git status + recent commits + docs_present),
        and paginated rich document extraction (.pdf pages, .docx blocks, .xlsx rows or '#Sheet!A1:D50' ranges).
        For images (.png/.jpg/.webp), call read_image_fast instead.
        Pass redact_secrets=True to redact high-confidence secrets/private keys in output (default False)."""
        def _maybe_redact_item(item_res: dict[str, Any]) -> dict[str, Any]:
            if redact_secrets and isinstance(item_res.get("content"), str) and item_res["content"]:
                redacted, n_red = redact_secrets_text(item_res["content"])
                if n_red > 0:
                    item_res["content"] = redacted
                    item_res["redacted_secrets"] = n_red
            return item_res

        if paths:
            capped_paths = paths[:20]
            raw_results = await asyncio.gather(
                *(
                    _read_single_path(
                        item,
                        start_line=start_line,
                        max_lines=max_lines,
                        max_chars=max_chars,
                        depth=depth,
                        project_context=project_context,
                        outline=outline,
                    )
                    for item in capped_paths
                ),
                return_exceptions=True,
            )
            results: list[dict[str, Any]] = []
            for item, res_item in zip(capped_paths, raw_results):
                if isinstance(res_item, Exception):
                    results.append({"ok": False, "path": str(item), "error": str(res_item)})
                else:
                    results.append(_maybe_redact_item(res_item))
            _redistribute_batch_budget(results, max_chars)
            return {
                "ok": True,
                "mode": "batch",
                "count": len(results),
                "truncated_paths": len(paths) > 20,
                "files": results,
            }
        if not path:
            return {"ok": False, "error": "Provide either 'path' or 'paths=[...]'."}
        single_res = await _read_single_path(
            path,
            start_line=start_line,
            max_lines=max_lines,
            max_chars=max_chars,
            depth=depth,
            project_context=project_context,
            outline=outline,
        )
        return _maybe_redact_item(single_res)

    @mcp.tool(annotations=LOCAL_WRITE_ANNOTATIONS)
    async def write_or_edit_file(
        path: str,
        mode: Literal["edit", "write", "append", "undo", "mkdir", "move"] = "edit",
        content: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: list[dict[str, str]] | None = None,
        destination: str | None = None,
        replace_all: bool = False,
        verify: bool = True,
        strict_cas: bool = False,
    ) -> dict[str, Any]:
        """Create, append, undo (mode='undo'), mkdir (mode='mkdir'), move/rename (mode='move' with destination),
        write .xlsx ranges ('file.xlsx#Sheet1!A1:C5' with JSON 2D array content), or surgically edit a local file
        (single old_text/new_text or atomic multi-edit list via edits=[{old_text, new_text}]). Uses atomic os.replace
        writes, preserves LF/CRLF & UTF-8 BOM, applies exact-first + indent-adaptive whitespace-tolerant fallback,
        detects concurrent edits (CAS warning / strict_cas=True), keeps a bounded 20-step undo buffer, and returns
        a compact 3-line unified diff plus zero-disk-footprint syntax verification (.py/.json/.toml/.yaml/.js/.ps1)."""
        clean_path, xlsx_anchor = _parse_xlsx_anchor(path)
        p = Path(clean_path).expanduser()
        if _is_blocked_secret_path(p):
            return {
                "ok": False,
                "path": str(p),
                "error": "Access denied: .secrets directory is protected by LZX security policy.",
            }
        prot_err = _is_protected_write_path(p)
        if prot_err:
            return {"ok": False, "path": str(p), "error": prot_err}

        def _sync_write_or_edit() -> tuple[dict[str, Any], bool]:
            try:
                return _sync_write_or_edit_inner()
            except OSError as exc:
                return {"ok": False, "path": str(p), "error": f"Filesystem error: {exc}"}, False

        def _sync_write_or_edit_inner() -> tuple[dict[str, Any], bool]:
            resolved_key = str(p.resolve(strict=False))

            if mode == "mkdir":
                if p.exists() and p.is_file():
                    return {"ok": False, "path": str(p), "error": f"Cannot mkdir; path is an existing file: {p}"}, False
                existed = p.exists()
                p.mkdir(parents=True, exist_ok=True)
                return {"ok": True, "path": str(p), "mode": "mkdir", "existed": existed}, False

            if mode == "move":
                dst_str = destination or new_text or content
                if not dst_str:
                    return {"ok": False, "error": "mode='move' requires destination (target path)."}, False
                if not p.exists():
                    return {"ok": False, "error": f"Source path not found for move: {p}"}, False
                dst_path = Path(dst_str).expanduser()
                if _is_blocked_secret_path(dst_path):
                    return {
                        "ok": False,
                        "path": str(dst_path),
                        "error": "Access denied: .secrets directory is protected by LZX security policy.",
                    }, False
                dst_prot_err = _is_protected_write_path(dst_path)
                if dst_prot_err:
                    return {"ok": False, "path": str(dst_path), "error": dst_prot_err}, False
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                actual_dst = Path(shutil.move(str(p), str(dst_path)))
                dst_key = str(actual_dst.resolve(strict=False))
                with _STATE_LOCK:
                    old_obs = _OBSERVED_FILES.pop(resolved_key, None)
                    if old_obs is not None:
                        _OBSERVED_FILES[dst_key] = old_obs
                    else:
                        _OBSERVED_FILES.pop(dst_key, None)
                    _migrate_undo_key_locked(resolved_key, dst_key)
                    if actual_dst.is_dir():
                        src_prefix = resolved_key.rstrip("\\/") + os.sep
                        dst_prefix = dst_key.rstrip("\\/") + os.sep
                        obs_children = [k for k in list(_OBSERVED_FILES.keys()) if k.startswith(src_prefix)]
                        for child_src in obs_children:
                            child_dst = dst_prefix + child_src[len(src_prefix):]
                            val_obs = _OBSERVED_FILES.pop(child_src, None)
                            if val_obs is not None:
                                _OBSERVED_FILES[child_dst] = val_obs
                        undo_children = [k for k in list(_UNDO_HISTORY.keys()) if k.startswith(src_prefix)]
                        for child_src in undo_children:
                            child_dst = dst_prefix + child_src[len(src_prefix):]
                            _migrate_undo_key_locked(child_src, child_dst)
                return {"ok": True, "mode": "move", "source": str(p), "destination": str(actual_dst)}, False

            if mode == "undo":
                has_undo, prev_bytes, remaining = _pop_undo(resolved_key)
                if not has_undo:
                    return {"ok": False, "error": f"No undo snapshot available for: {p}"}, False
                if prev_bytes is None:
                    existed_before_unlink = p.exists()
                    p.unlink(missing_ok=True)
                    with _STATE_LOCK:
                        _OBSERVED_FILES.pop(resolved_key, None)
                    return {
                        "ok": True,
                        "path": str(p),
                        "mode": "undo",
                        "deleted_new_file": True,
                        "existed": existed_before_unlink,
                        "remaining_undo": remaining,
                    }, False
                p.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(p, prev_bytes)
                _record_observed(resolved_key, _file_fingerprint(p, prev_bytes))
                return {
                    "ok": True,
                    "path": str(p),
                    "mode": "undo",
                    "bytes_restored": len(prev_bytes),
                    "remaining_undo": remaining,
                }, True

            if p.exists() and p.is_dir():
                return {"ok": False, "path": str(p), "error": f"Target path is a directory, not a file: {p}"}, False

            cas_warning: str | None = None
            orig_bytes: bytes | None = None
            orig_size = 0
            if p.exists() and p.is_file():
                orig_size = p.stat().st_size
                if mode == "append" and orig_size > _STREAMING_FILE_THRESHOLD:
                    cur_fp = _file_fingerprint(p)
                else:
                    orig_bytes = p.read_bytes()
                    cur_fp = _file_fingerprint(p, orig_bytes)
                obs = _get_observed(resolved_key)
                if obs is not None and obs != cur_fp:
                    cas_warning = (
                        f"File changed externally since last read_file (observed mtime/sha={obs}, current={cur_fp})."
                    )
                    if strict_cas:
                        return {
                            "ok": False,
                            "path": str(p),
                            "cas_conflict": True,
                            "error": cas_warning,
                        }, False

            if mode in ("write", "edit") and (xlsx_anchor is not None or p.suffix.lower() == ".xlsx"):
                if content is None:
                    return {"ok": False, "error": "XLSX write requires JSON 2D array or {sheet: [[...]]} in content."}, False
                res_x = _write_xlsx_range(p, content, sheet_spec=xlsx_anchor)
                if cas_warning and res_x.get("ok"):
                    res_x["cas_warning"] = cas_warning
                return res_x, False

            diff_text: str | None = None
            if mode == "edit":
                if not p.exists():
                    return {"ok": False, "error": f"File not found for edit: {p}"}, False
                norm_raw, eol, bom, raw_bytes, enc = _read_text_with_format(p)
                if edits:
                    updated = norm_raw
                    applied = 0
                    strategies: list[str] = []
                    for idx, item in enumerate(edits):
                        src = item.get("old_text")
                        dst = item.get("new_text")
                        if src is None or dst is None:
                            return {"ok": False, "error": f"edits[{idx}] requires both old_text and new_text."}, False
                        next_text, count_done, strategy, err_info = _apply_edit_waterfall(
                            updated, src, dst, replace_all=replace_all
                        )
                        if next_text is None:
                            return {
                                "ok": False,
                                "error": f"edits[{idx}]: {(err_info or {}).get('error', 'edit failed')}",
                                **(err_info or {}),
                            }, False
                        updated = next_text
                        applied += count_done
                        strategies.append(strategy)
                    _push_undo(resolved_key, raw_bytes)
                    written = _write_text_with_format(p, updated, eol, bom, enc)
                    _record_observed(resolved_key, _file_fingerprint(p, written))
                    diff_text = _make_unified_diff(norm_raw, updated, p.name)
                    res: dict[str, Any] = {
                        "ok": True,
                        "path": str(p),
                        "mode": "edit_batch",
                        "edits_applied": len(edits),
                        "replacements": applied,
                        "match_strategies": strategies,
                        "eol": "CRLF" if eol == "\r\n" else "LF",
                    }
                else:
                    if old_text is None or new_text is None:
                        return {"ok": False, "error": "mode='edit' requires old_text/new_text or edits=[...]."}, False
                    updated, count_done, strategy, err_info = _apply_edit_waterfall(
                        norm_raw, old_text, new_text, replace_all=replace_all
                    )
                    if updated is None:
                        return {"ok": False, **(err_info or {"error": "edit failed"})}, False
                    _push_undo(resolved_key, raw_bytes)
                    written = _write_text_with_format(p, updated, eol, bom, enc)
                    _record_observed(resolved_key, _file_fingerprint(p, written))
                    diff_text = _make_unified_diff(norm_raw, updated, p.name)
                    res = {
                        "ok": True,
                        "path": str(p),
                        "mode": "edit",
                        "replacements": count_done,
                        "match_strategy": strategy,
                        "eol": "CRLF" if eol == "\r\n" else "LF",
                    }
            elif mode == "write":
                if content is None:
                    return {"ok": False, "error": "mode='write' requires content."}, False
                p.parent.mkdir(parents=True, exist_ok=True)
                eol = "\n"
                bom_w: bytes = b""
                enc_w = "utf-8"
                old_norm: str | None = None
                if orig_bytes is not None:
                    old_norm, eol, bom_w, _, enc_w = _read_text_with_format(p)
                    _push_undo(resolved_key, orig_bytes)
                else:
                    if "\r\n" in content:
                        eol = "\r\n"
                    _push_undo(resolved_key, None)
                written = _write_text_with_format(p, content, eol, bom_w, enc_w)
                resolved_key = str(p.resolve(strict=False))
                _record_observed(resolved_key, _file_fingerprint(p, written))
                if old_norm is not None:
                    diff_text = _make_unified_diff(old_norm, content.replace("\r\n", "\n"), p.name)
                res = {
                    "ok": True,
                    "path": str(p),
                    "mode": "write",
                    "bytes": len(written),
                    "eol": "CRLF" if eol == "\r\n" else "LF",
                }
            else:
                if content is None:
                    return {"ok": False, "error": "mode='append' requires content."}, False
                p.parent.mkdir(parents=True, exist_ok=True)
                eol = "\r\n" if "\r\n" in content else "\n"
                enc_a = "utf-8"
                if orig_bytes is not None:
                    enc_a, bom_a = _detect_text_encoding(orig_bytes)
                    payload = orig_bytes[len(bom_a) :] if bom_a else orig_bytes
                    orig_text = payload.decode(enc_a, errors="replace")
                    crlf_count = orig_text.count("\r\n")
                    lf_count = orig_text.count("\n") - crlf_count
                    eol = "\r\n" if crlf_count > lf_count else "\n"
                    _push_undo(resolved_key, orig_bytes)
                elif orig_size > _STREAMING_FILE_THRESHOLD and p.exists():
                    with p.open("rb") as f_sample:
                        sample = f_sample.read(8192)
                    enc_a, bom_a = _detect_text_encoding(sample)
                    sample_text = (sample[len(bom_a) :] if bom_a else sample).decode(enc_a, errors="replace")
                    crlf_count = sample_text.count("\r\n")
                    lf_count = sample_text.count("\n") - crlf_count
                    eol = "\r\n" if crlf_count > lf_count else "\n"

                norm_add = content.replace("\r\n", "\n")
                out_add = norm_add.replace("\n", "\r\n") if eol == "\r\n" else norm_add
                encoded = out_add.encode(enc_a)

                if orig_bytes is None and orig_size == 0:
                    if not p.exists():
                        _push_undo(resolved_key, None)
                    _atomic_write_bytes(p, encoded)
                    resolved_key = str(p.resolve(strict=False))
                    _record_observed(resolved_key, _file_fingerprint(p, encoded))
                elif orig_bytes is not None and len(orig_bytes) <= _STREAMING_FILE_THRESHOLD:
                    merged = orig_bytes + encoded
                    _atomic_write_bytes(p, merged)
                    resolved_key = str(p.resolve(strict=False))
                    _record_observed(resolved_key, _file_fingerprint(p, merged))
                else:
                    with p.open("ab") as f:
                        f.write(encoded)
                    resolved_key = str(p.resolve(strict=False))
                    _record_observed(resolved_key, _file_fingerprint(p))

                res = {
                    "ok": True,
                    "path": str(p),
                    "mode": "append",
                    "bytes_appended": len(encoded),
                    "eol": "CRLF" if eol == "\r\n" else "LF",
                }

            if cas_warning:
                res["cas_warning"] = cas_warning
            if diff_text:
                res["diff"] = diff_text
            return res, True

        res, should_verify = await asyncio.to_thread(_sync_write_or_edit)
        if should_verify and verify:
            res["verify"] = await _run_quick_verify(p)
        return res

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def search_files(
        root: str,
        pattern: str = "",
        mode: Literal["content", "files"] = "content",
        glob: str | None = None,
        include_hidden: bool = False,
        literal: bool = False,
        ignore_case: bool = True,
        context_lines: int = 0,
        max_results: int = 60,
    ) -> dict[str, Any]:
        """Fast file/content search powered by ripgrep (rg) / fd with automatic Python fallback.
        Supports glob filtering in both 'content' and 'files' modes, ignore_case (default True),
        context_lines=0..10 (rg -C equivalent), include_hidden=True for dotfiles
        (auto-excluding .git/__pycache__/node_modules/.venv/.secrets), and literal=True for fixed-string matching."""
        root_path = Path(root).expanduser()
        if _is_blocked_secret_path(root_path):
            return {
                "ok": False,
                "path": str(root_path),
                "error": "Access denied: .secrets directory is protected by LZX security policy.",
            }
        if not await asyncio.to_thread(root_path.exists):
            return {"ok": False, "error": f"Root path not found: {root_path}"}
        max_results = max(1, min(max_results, 300))
        context_lines = max(0, min(int(context_lines), 10))

        rg = shutil.which("rg")
        fd = shutil.which("fd")

        if mode == "content" and rg:
            if not pattern:
                return {"ok": False, "error": "pattern is required when mode='content'."}
            per_file_max = max(1, min(max_results, 100))
            cmd = [
                rg,
                "--line-number",
                "--no-heading",
                "--color",
                "never",
                "--max-count",
                str(per_file_max),
                "--ignore-case" if ignore_case else "--case-sensitive",
            ]
            if context_lines > 0:
                cmd.extend(["-C", str(context_lines)])
            if include_hidden:
                cmd.append("--hidden")
            if literal:
                cmd.append("--fixed-strings")
            if glob:
                cmd.extend(["--glob", glob])
            # Place security/noise exclusions AFTER user --glob (ripgrep last-match-wins)
            for skip_d in sorted(TREE_SKIP_DIRS):
                cmd.extend(["--glob", f"!{skip_d}", "--glob", f"!**/{skip_d}/**"])
            cmd.extend(["--", pattern, str(root_path)])
            rc, out_txt, err_txt = await _run_subprocess_async(cmd, timeout=20.0)
            lines = out_txt.splitlines()
            line_cap = max_results * (1 + 2 * context_lines) if context_lines > 0 else max_results
            line_cap = min(line_cap, 1500)
            out_lines = lines[:line_cap]
            res_rg: dict[str, Any] = {
                "ok": rc in (0, 1),
                "engine": "rg",
                "count": (
                    sum(1 for ln in out_lines if re.match(r"^(?:(?:[A-Za-z]:)?[^:\n]+:)?\d+:", ln))
                    if context_lines > 0
                    else len(out_lines)
                ),
                "truncated": len(lines) > line_cap,
                "matches": out_lines,
                "stderr": err_txt.strip() or None,
            }
            if context_lines > 0:
                res_rg["line_count"] = len(out_lines)
            return res_rg

        if mode == "files" and await asyncio.to_thread(root_path.is_file):
            fname = root_path.name
            pat_s = pattern.strip()
            matched = True
            if glob and not _match_glob_pattern(fname, fname, glob, ignore_case=ignore_case):
                matched = False
            if matched and pat_s:
                if not literal and pat_s.startswith("*"):
                    matched = _match_glob_pattern(fname, fname, pat_s, ignore_case=ignore_case)
                else:
                    eff = re.escape(pat_s) if literal else pat_s
                    try:
                        rx_single = re.compile(eff, re.IGNORECASE if ignore_case else 0)
                    except re.error as exc:
                        return {"ok": False, "error": f"Invalid regex pattern: {exc}"}
                    matched = bool(rx_single.search(fname))
            found = [str(root_path)] if matched else []
            return {
                "ok": True,
                "engine": "direct",
                "count": len(found),
                "truncated": False,
                "matches": found,
                "stderr": None,
            }

        if mode == "files" and fd:
            extra: list[str] = ["--type", "f", "--ignore-case" if ignore_case else "--case-sensitive"]
            if include_hidden:
                extra.append("--hidden")
            for skip_d in sorted(TREE_SKIP_DIRS):
                extra.extend(["--exclude", skip_d])
            auto_glob = (
                pattern.strip()
                if (not glob and not literal and pattern.strip().startswith("*"))
                else None
            )
            if (glob and pattern.strip() in ("", "*", ".*")) or auto_glob:
                effective_glob = glob or auto_glob
                cmd = [
                    fd,
                    "--glob",
                    *extra,
                    "--max-results",
                    str(max_results + 1),
                    "--",
                    str(effective_glob),
                    str(root_path),
                ]
                post_glob = False
            else:
                cmd = [fd, *extra]
                if not glob:
                    cmd.extend(["--max-results", str(max_results + 1)])
                if literal and pattern:
                    cmd.append("--fixed-strings")
                cmd.extend(["--", pattern or ".", str(root_path)])
                post_glob = bool(glob)
            rc, out_txt, err_txt = await _run_subprocess_async(cmd, timeout=15.0)
            lines = out_txt.splitlines()
            if post_glob and glob:
                filtered: list[str] = []
                for line in lines:
                    p_line = Path(line)
                    try:
                        rel_posix = p_line.relative_to(root_path).as_posix()
                    except Exception:
                        rel_posix = p_line.name
                    if _match_glob_pattern(p_line.name, rel_posix, glob, ignore_case=ignore_case):
                        filtered.append(line)
                truncated = len(filtered) > max_results
                lines = filtered[:max_results]
            else:
                truncated = len(lines) > max_results
                lines = lines[:max_results]
            return {
                "ok": rc == 0,
                "engine": "fd",
                "count": len(lines),
                "truncated": truncated,
                "matches": lines,
                "stderr": err_txt.strip() or None,
            }

        # Fast Python fallback (offloaded to worker thread)
        if mode == "content" and not pattern:
            return {"ok": False, "error": "pattern is required when mode='content'."}
        effective_pat = re.escape(pattern) if literal else (pattern or ".*")
        try:
            rx = re.compile(effective_pat, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            return {"ok": False, "error": f"Invalid regex pattern: {exc}"}

        def _sync_python_search() -> dict[str, Any]:
            matches: list[str] = []
            hit_count = 0
            for dirpath, dirnames, filenames in os.walk(root_path):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in TREE_SKIP_DIRS and (include_hidden or not d.startswith("."))
                ]
                for fname in filenames:
                    if not include_hidden and fname.startswith("."):
                        continue
                    fpath = Path(dirpath) / fname
                    try:
                        rel_posix = fpath.relative_to(root_path).as_posix()
                    except Exception:
                        rel_posix = fname
                    if glob and not _match_glob_pattern(fname, rel_posix, glob, ignore_case=ignore_case):
                        continue
                    if mode == "files":
                        if not pattern or rx.search(fname) or rx.search(rel_posix):
                            if len(matches) >= max_results:
                                return {"ok": True, "engine": "python", "count": len(matches), "truncated": True, "matches": matches}
                            matches.append(str(fpath))
                    else:
                        try:
                            if fpath.stat().st_size > 2 * 1024 * 1024:
                                continue
                            file_lines = _read_text_auto_encoding(fpath, errors="ignore").splitlines()
                            if context_lines == 0:
                                for lineno, line in enumerate(file_lines, 1):
                                    if rx.search(line):
                                        if hit_count >= max_results:
                                            return {"ok": True, "engine": "python", "count": len(matches), "truncated": True, "matches": matches}
                                        matches.append(f"{fpath}:{lineno}:{line[:200]}")
                                        hit_count += 1
                            else:
                                matched_indices = [i for i, ln in enumerate(file_lines) if rx.search(ln)]
                                if not matched_indices:
                                    continue
                                if hit_count >= max_results:
                                    return {"ok": True, "engine": "python", "count": hit_count, "line_count": len(matches), "truncated": True, "matches": matches}
                                matched_set = set(matched_indices)
                                emit_indices: set[int] = set()
                                truncated_here = False
                                for idx in matched_indices:
                                    if hit_count >= max_results:
                                        truncated_here = True
                                        break
                                    hit_count += 1
                                    for j in range(max(0, idx - context_lines), min(len(file_lines), idx + context_lines + 1)):
                                        emit_indices.add(j)
                                prev_i = -1
                                for idx in sorted(emit_indices):
                                    if prev_i != -1 and idx > prev_i + 1:
                                        matches.append("--")
                                    sep = ":" if idx in matched_set else "-"
                                    matches.append(f"{fpath}{sep}{idx + 1}{sep}{file_lines[idx][:200]}")
                                    prev_i = idx
                                if truncated_here:
                                    return {"ok": True, "engine": "python", "count": hit_count, "line_count": len(matches), "truncated": True, "matches": matches}
                        except Exception:
                            continue
            if mode == "content" and context_lines > 0:
                return {"ok": True, "engine": "python", "count": hit_count, "line_count": len(matches), "truncated": False, "matches": matches}
            return {"ok": True, "engine": "python", "count": len(matches), "truncated": False, "matches": matches}

        return await asyncio.to_thread(_sync_python_search)

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def read_image_fast(
        path: str,
        max_edge: int = 1280,
        quality: int = 78,
        upload_url: bool = True,
        crop: list[int] | None = None,
        all_screens: bool = False,
        media_preset: str = "balanced",
        start_sec: float | None = None,
        end_sec: float | None = None,
        audio_only: bool = False,
    ) -> ToolResult:
        """Ultra-fast dual-mode image & native video/audio reader:
        - Images (.png/.jpg/.webp/etc.): EXIF-fixes and compresses to WebP + uploads a 10-minute ephemeral HTTPS short URL.
        - Video/Audio (.mp4/.mov/.mkv/.webm/.mp3/.m4a/.wav/etc.): probes via ffprobe, passes small H.264+AAC MP4/audio (<12MB) through losslessly or transcodes larger clips with NVENC/x264 adaptive presets (media_preset='balanced'|'fast'|'high'|'source', optional start_sec/end_sec trim or audio_only=True), and serves a 10-minute ephemeral zero-disk HTTPS stream URL (/m/, up to 100MB, isolated on dedicated media tunnel) for native cloud multimodal viewing.
        Special path values:
        - 'clipboard': capture the current Windows clipboard image directly (e.g. after Win+Shift+S).
        - 'screen': capture a fresh desktop screenshot directly (skip PNG round-trip; set all_screens=True for multi-monitor).
        Optional crop=[x, y, w, h] zooms into a specific screen or image region."""
        max_edge = max(320, min(max_edge, 2560))
        quality = max(40, min(quality, 95))
        key = path.strip().lower()

        def _sync_load_and_crop_file(file_path: Path) -> tuple[bytes | None, Image.Image | None, int, str | None]:
            if _is_blocked_secret_path(file_path):
                return None, None, 0, "Access denied: .secrets directory is protected by LZX security policy."
            if not file_path.exists() or not file_path.is_file():
                return None, None, 0, f"Image not found: {file_path}"
            try:
                raw_bytes = file_path.read_bytes()
            except OSError as exc:
                return None, None, 0, f"Failed to read image file '{file_path}': {exc}"
            if crop is None:
                return raw_bytes, None, len(raw_bytes), None
            try:
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    im = ImageOps.exif_transpose(im)
                    cropped_im, crop_err = _apply_crop(im, crop)
                    if crop_err or cropped_im is None:
                        return None, None, len(raw_bytes), crop_err or "Invalid crop."
                    return None, cropped_im.copy(), len(raw_bytes), None
            except Exception as exc:
                return None, None, len(raw_bytes), f"Invalid or corrupted image '{file_path.name}': {exc}"

        try:
            if key == "clipboard":
                clip = await asyncio.to_thread(ImageGrab.grabclipboard)
                if isinstance(clip, Image.Image):
                    cropped, err = await asyncio.to_thread(_apply_crop, clip, crop)
                    if err or cropped is None:
                        return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
                    img_block, summary, meta = await image_pipeline.process_pil_image(
                        cropped, max_edge=max_edge, quality=quality, upload_url=upload_url
                    )
                    label = "clipboard"
                elif isinstance(clip, list) and clip:
                    p_clip = Path(clip[0])
                    raw, cropped_im, orig_len, load_err = await asyncio.to_thread(_sync_load_and_crop_file, p_clip)
                    if load_err:
                        return ToolResult(content=[TextContent(type="text", text=load_err)], is_error=True)
                    if cropped_im is not None:
                        img_block, summary, meta = await image_pipeline.process_pil_image(
                            cropped_im, max_edge=max_edge, quality=quality, upload_url=upload_url, orig_bytes=orig_len
                        )
                    else:
                        assert raw is not None
                        img_block, summary, meta = await image_pipeline.process_image_bytes(
                            raw, max_edge=max_edge, quality=quality, upload_url=upload_url
                        )
                    label = f"clipboard:{p_clip.name}"
                else:
                    return ToolResult(
                        content=[TextContent(type="text", text="Clipboard does not currently contain an image.")],
                        is_error=True,
                    )
            elif key == "screen":
                def _grab_and_crop_screen() -> tuple[Image.Image | None, str | None]:
                    shot = ImageGrab.grab(all_screens=all_screens)
                    return _apply_crop(shot, crop)

                cropped, err = await asyncio.to_thread(_grab_and_crop_screen)
                if err or cropped is None:
                    return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
                img_block, summary, meta = await image_pipeline.process_pil_image(
                    cropped, max_edge=max_edge, quality=quality, upload_url=upload_url
                )
                label = "screen(all)" if all_screens else "screen"
            else:
                p = Path(path).expanduser()
                if await asyncio.to_thread(is_media_file, p):
                    if _is_blocked_secret_path(p):
                        return ToolResult(
                            content=[TextContent(type="text", text="Access denied: .secrets directory is protected by LZX security policy.")],
                            is_error=True,
                        )
                    if not p.exists() or not p.is_file():
                        return ToolResult(
                            content=[TextContent(type="text", text=f"Media file not found: {p}")],
                            is_error=True,
                        )
                    out_path, cleanup_temp, out_ext, content_type, media_meta = await prepare_media_for_upload(
                        p,
                        media_preset=media_preset,
                        start_sec=start_sec,
                        end_sec=end_sec,
                        audio_only=audio_only,
                    )
                    try:
                        entry = MEDIA_REGISTRY.register(
                            out_path,
                            out_ext,
                            content_type,
                            cleanup_temp=cleanup_temp,
                        )
                    except Exception:
                        if cleanup_temp:
                            out_path.unlink(missing_ok=True)
                        raise
                    base_url = (getattr(image_pipeline, "public_base_url", "") or PUBLIC_BASE_URL).rstrip("/")
                    media_url = f"{base_url}/m/{entry.name}"
                    media_meta["upload_ms"] = 0.0
                    media_meta["delivery"] = "direct_media_stream"
                    media_meta["url"] = media_url
                    dim_str = (
                        f"{media_meta['width']}x{media_meta['height']} "
                        if media_meta.get("width") and media_meta.get("height")
                        else ""
                    )
                    dur_str = f"{media_meta['duration_sec']}s" if media_meta.get("duration_sec") is not None else "?s"
                    orig_mb = media_meta["orig_bytes"] / (1024 * 1024)
                    out_mb = media_meta["out_bytes"] / (1024 * 1024)
                    header = (
                        f"Source: {p.name}\n"
                        f"[Media {media_meta['media_kind'].upper()} {media_meta['mode']} ({media_meta['encoder']}, preset={media_meta['preset']}) | "
                        f"{dim_str}{dur_str} | {orig_mb:.2f}MB -> {out_mb:.2f}MB | "
                        f"transcode {media_meta['transcode_ms']}ms | stream 0ms (zero-disk /m/)]\n"
                        f"Media URL (10m TTL): {media_url}\n"
                        f"Metadata: {json.dumps(media_meta, ensure_ascii=False)}"
                    )
                    return ToolResult(
                        content=[TextContent(type="text", text=header)],
                        meta=media_meta,
                    )
                raw, cropped_im, orig_len, load_err = await asyncio.to_thread(_sync_load_and_crop_file, p)
                if load_err:
                    return ToolResult(content=[TextContent(type="text", text=load_err)], is_error=True)
                if cropped_im is not None:
                    img_block, summary, meta = await image_pipeline.process_pil_image(
                        cropped_im, max_edge=max_edge, quality=quality, upload_url=upload_url, orig_bytes=orig_len
                    )
                else:
                    assert raw is not None
                    img_block, summary, meta = await image_pipeline.process_image_bytes(
                        raw, max_edge=max_edge, quality=quality, upload_url=upload_url
                    )
                label = p.name
        except Exception as exc:
            return ToolResult(
                content=[TextContent(type="text", text=f"Failed to process image '{path}': {exc}")],
                is_error=True,
            )

        return ToolResult(
            content=[
                img_block,
                TextContent(type="text", text=f"Source: {label}\n{summary}"),
            ],
            meta=meta,
        )
