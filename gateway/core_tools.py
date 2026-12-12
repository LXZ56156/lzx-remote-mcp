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
import tomllib
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations
from PIL import Image, ImageGrab, ImageOps

from .image_middleware import ImagePipeline
from .shell_pool import ConPTYShellPool, truncate_output

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif"}
RICH_DOC_EXTENSIONS = {".pdf", ".docx", ".xlsx"}
TREE_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__"}

_MAX_OBSERVED_FILES = 2000
_MAX_UNDO_PER_FILE = 20
_MAX_UNDO_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MB
_STREAMING_FILE_THRESHOLD = 1024 * 1024  # 1 MB

# Observed-file CAS snapshot table (LRU bounded): resolved_path -> (mtime_ns, sha256[:8])
_OBSERVED_FILES: OrderedDict[str, tuple[int, str]] = OrderedDict()
# Ring-buffer undo snapshots (LRU & total-bytes bounded): resolved_path -> deque[raw_bytes]
_UNDO_HISTORY: OrderedDict[str, deque[bytes]] = OrderedDict()
_UNDO_TOTAL_BYTES = 0


def _record_observed(key: str, fp: tuple[int, str]) -> None:
    _OBSERVED_FILES[key] = fp
    _OBSERVED_FILES.move_to_end(key)
    while len(_OBSERVED_FILES) > _MAX_OBSERVED_FILES:
        _OBSERVED_FILES.popitem(last=False)


def _push_undo(key: str, raw_bytes: bytes) -> None:
    global _UNDO_TOTAL_BYTES
    size = len(raw_bytes)
    if size > _MAX_UNDO_TOTAL_BYTES:
        return

    dq = _UNDO_HISTORY.get(key)
    if dq is None:
        dq = deque()
        _UNDO_HISTORY[key] = dq
    else:
        _UNDO_HISTORY.move_to_end(key)

    while len(dq) >= _MAX_UNDO_PER_FILE:
        old = dq.popleft()
        _UNDO_TOTAL_BYTES -= len(old)

    dq.append(raw_bytes)
    _UNDO_TOTAL_BYTES += size

    # Evict oldest snapshots globally until under budget
    while _UNDO_TOTAL_BYTES > _MAX_UNDO_TOTAL_BYTES and _UNDO_HISTORY:
        oldest_key, oldest_dq = next(iter(_UNDO_HISTORY.items()))
        if oldest_dq:
            evicted = oldest_dq.popleft()
            _UNDO_TOTAL_BYTES -= len(evicted)
        if not oldest_dq:
            _UNDO_HISTORY.pop(oldest_key, None)


def _pop_undo(key: str) -> tuple[bytes | None, int]:
    global _UNDO_TOTAL_BYTES
    dq = _UNDO_HISTORY.get(key)
    if not dq:
        return None, 0
    data = dq.pop()
    _UNDO_TOTAL_BYTES = max(0, _UNDO_TOTAL_BYTES - len(data))
    remaining = len(dq)
    if not dq:
        _UNDO_HISTORY.pop(key, None)
    else:
        _UNDO_HISTORY.move_to_end(key)
    return data, remaining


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
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_text_with_format(path: Path) -> tuple[str, str, bool, bytes]:
    raw_bytes = path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    payload = raw_bytes[3:] if has_bom else raw_bytes
    text = payload.decode("utf-8", errors="replace")
    crlf_count = text.count("\r\n")
    lf_count = text.count("\n") - crlf_count
    eol = "\r\n" if crlf_count > lf_count else "\n"
    return text.replace("\r\n", "\n"), eol, has_bom, raw_bytes


def _write_text_with_format(path: Path, normalized_text: str, eol: str, has_bom: bool) -> bytes:
    out_text = normalized_text.replace("\r\n", "\n")
    if eol == "\r\n":
        out_text = out_text.replace("\n", "\r\n")
    encoded = (b"\xef\xbb\xbf" if has_bom else b"") + out_text.encode("utf-8")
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
    if file_indent == src_indent:
        return dst_lines
    adjusted: list[str] = []
    for line in dst_lines:
        if not line.strip():
            adjusted.append("")
        elif src_indent and line.startswith(src_indent):
            adjusted.append(file_indent + line[len(src_indent) :])
        elif not src_indent:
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

    cnt = normalized_text.count(src)
    if cnt == 1 or (cnt > 1 and replace_all):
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
    """Read last `count` lines efficiently from end of file."""
    size = path.stat().st_size
    if size <= 512 * 1024:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        all_lines = text.splitlines()
        return all_lines[-count:], len(all_lines)

    chunk_size = 65536
    buf = b""
    with path.open("rb") as f:
        pos = size
        while pos > 0 and buf.count(b"\n") <= count + 1:
            read_len = min(chunk_size, pos)
            pos -= read_len
            f.seek(pos)
            buf = f.read(read_len) + buf
    text = buf.decode("utf-8", errors="replace")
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
    is_git = (root / ".git").exists()
    markers = ["AGENTS.md", "README.md", "CLAUDE.md", "pyproject.toml", "package.json"]
    docs_present = [m for m in markers if (root / m).exists()]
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
}
for _alias in (".tsx", ".js", ".jsx", ".mjs", ".cjs"):
    _OUTLINE_REGEX_MAP[_alias] = _OUTLINE_REGEX_MAP[".ts"]
_OUTLINE_REGEX_MAP[".psm1"] = _OUTLINE_REGEX_MAP[".ps1"]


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
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []
    formatted_lines: list[str] = []

    if ext == ".py":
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
            "error": f"Outline mode supports .py/.ts/.tsx/.js/.jsx/.mjs/.go/.rs/.ps1 (got '{ext}'). Read with start_line/max_lines instead.",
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


def _read_rich_document(
    path: Path,
    max_chars: int,
    *,
    start_line: int = 1,
    max_lines: int = 250,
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
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for t_idx, table in enumerate(doc.tables, 1):
            rows = [" | ".join(cell.text.strip().replace("\n", " ") for cell in row.cells) for row in table.rows]
            if rows:
                parts.append(f"\n[Table {t_idx}]\n" + "\n".join(rows))
        joined, truncated = truncate_output("\n".join(parts), max_chars)
        return {
            "ok": True,
            "type": "docx",
            "path": str(path),
            "paragraphs": len(doc.paragraphs),
            "tables": len(doc.tables),
            "truncated": truncated,
            "content": joined,
        }

    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore[import-not-found]
        except ImportError:
            return {
                "ok": False,
                "error": "XLSX extraction requires 'openpyxl' (not installed in gateway venv). Install via 'uv add openpyxl' in gateway/.",
            }
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            start_row = max(1, start_line)
            row_limit = max(1, min(max_lines, 500))
            end_row_target = start_row + row_limit - 1
            parts = []
            any_more = False
            for name in wb.sheetnames:
                ws = wb[name]
                rows_out: list[str] = []
                for r_idx, row in enumerate(ws.iter_rows(min_row=start_row, values_only=True), start_row):
                    if r_idx > end_row_target:
                        rows_out.append(f"... (sheet rows paused at row {end_row_target}; pass start_line={end_row_target + 1} for next page)")
                        any_more = True
                        break
                    if any(v is not None for v in row):
                        rows_out.append(f"R{r_idx}: " + " | ".join("" if v is None else str(v) for v in row))
                parts.append(f"=== Sheet: {name} (rows {start_row}..{end_row_target}) ===\n" + "\n".join(rows_out))
            joined, char_truncated = truncate_output("\n\n".join(parts), max_chars)
            return {
                "ok": True,
                "type": "xlsx",
                "path": str(path),
                "sheets": list(wb.sheetnames),
                "start_row": start_row,
                "end_row": end_row_target,
                "has_more": any_more,
                "truncated": char_truncated or any_more,
                "content": joined,
            }
        finally:
            wb.close()

    return {"ok": False, "error": f"Unsupported rich document format: {ext}"}


async def _run_quick_verify(path: Path) -> dict[str, Any]:
    report: dict[str, Any] = {}
    ext = path.suffix.lower()
    try:
        if ext == ".py":
            src = path.read_text(encoding="utf-8-sig")
            compile(src, str(path), "exec")
            report["syntax"] = "python syntax OK"
        elif ext == ".json":
            json.loads(path.read_text(encoding="utf-8-sig"))
            report["syntax"] = "json OK"
        elif ext == ".toml":
            tomllib.loads(path.read_text(encoding="utf-8-sig"))
            report["syntax"] = "toml OK"
        elif ext in (".yaml", ".yml"):
            try:
                import yaml  # type: ignore[import-untyped]
                yaml.safe_load(path.read_text(encoding="utf-8-sig"))
                report["syntax"] = "yaml OK"
            except ImportError:
                pass
        elif ext in (".js", ".mjs"):
            node = shutil.which("node")
            if node:
                rc, out, err = await _run_subprocess_async([node, "--check", str(path)], timeout=5.0)
                if rc == 0:
                    report["syntax"] = "node --check OK"
                else:
                    report["syntax_error"] = (err or out).strip()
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
    try:
        x, y, w, h = (int(v) for v in crop)
    except (TypeError, ValueError):
        return None, "crop values must be integers [x, y, w, h]."
    if w <= 0 or h <= 0:
        return None, "crop width and height must be positive."
    img_w, img_h = img.size
    left = max(0, min(x, img_w - 1))
    top = max(0, min(y, img_h - 1))
    right = max(left + 1, min(x + w, img_w))
    bottom = max(top + 1, min(y + h, img_h))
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
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


def register_core_tools(mcp: FastMCP, *, shell_pool: ConPTYShellPool, image_pipeline: ImagePipeline) -> None:
    @mcp.tool(annotations=LOCAL_EXEC_ANNOTATIONS)
    async def shell_run(
        command: str,
        session: str = "default",
        cwd: str | None = None,
        timeout_sec: float = 35.0,
        reset: bool = False,
        interrupt: bool = False,
        max_output_chars: int = 16000,
        compact: bool = True,
    ) -> dict[str, Any]:
        """Run a PowerShell command in a persistent stateful Windows ConPTY session.
        Working directory, env vars, local variables, and venv persist across calls with the same session name.
        Supports multi-line scripts, quotes, and here-strings cleanly.
        Pass command='' to poll output/completion of a still-running command, interrupt=True to send Ctrl+C
        without losing cwd/venv, reset=True to restart the session, or compact=False for verbatim raw output."""
        return await shell_pool.run(
            command=command,
            session=session,
            cwd=cwd,
            timeout_sec=timeout_sec,
            reset=reset,
            interrupt=interrupt,
            max_output_chars=max_output_chars,
            compact=compact,
        )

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
        p = Path(target).expanduser()
        if not p.exists():
            return {"ok": False, "path": str(p), "error": f"File not found: {p}"}
        if p.is_dir():
            tree_lines, shown = _build_dir_tree(p, max_depth=depth)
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
            return {
                "ok": False,
                "path": str(p),
                "error": f"'{p.name}' is an image ({p.stat().st_size/1024:.1f} KB). Call read_image_fast(path='{p}') for 100x faster WebP + short-URL viewing.",
            }
        if ext in RICH_DOC_EXTENSIONS:
            return await asyncio.to_thread(
                _read_rich_document, p, max_chars, start_line=start_line, max_lines=max_lines
            )
        if outline:
            return await asyncio.to_thread(_extract_code_outline, p, max_chars)

        max_lines = max(1, min(max_lines, 1000))
        file_size = p.stat().st_size
        resolved_key = str(p.resolve())
        if file_size <= _STREAMING_FILE_THRESHOLD:
            try:
                _record_observed(resolved_key, _file_fingerprint(p))
            except Exception:
                pass

        if start_line < 0:
            tail_count = min(abs(start_line), 1000)
            chunk, total = await asyncio.to_thread(_tail_lines_from_file, p, tail_count)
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
            def _stream_slice() -> tuple[list[str], bool]:
                with p.open("r", encoding="utf-8-sig", errors="replace") as f:
                    raw_slice = list(itertools.islice(f, start_line - 1, start_line - 1 + max_lines + 1))
                has_more = len(raw_slice) > max_lines
                return [ln.rstrip("\r\n") for ln in raw_slice[:max_lines]], has_more

            chunk, has_more = await asyncio.to_thread(_stream_slice)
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

        text = p.read_text(encoding="utf-8-sig", errors="replace")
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
    ) -> dict[str, Any]:
        """All-in-one local reader: text files (line numbers, pagination, streaming for >1MB files,
        start_line < 0 reverse tail), outline=True lightweight AST/regex code skeleton (<5ms without LSP),
        multi-file batch reading via paths=[...], recursive directory trees (pass a directory path with depth=1..6;
        auto-skips .git/node_modules/.venv/__pycache__ and includes git status + recent commits for git roots),
        and paginated rich document extraction (.pdf pages via start_line/max_lines, .docx, .xlsx rows).
        For images (.png/.jpg/.webp), call read_image_fast instead."""
        if paths:
            per_budget = max(1000, int(max_chars) // max(1, len(paths)))
            results = [
                await _read_single_path(
                    item,
                    start_line=start_line,
                    max_lines=max_lines,
                    max_chars=per_budget,
                    depth=depth,
                    project_context=project_context,
                    outline=outline,
                )
                for item in paths[:20]
            ]
            return {
                "ok": True,
                "mode": "batch",
                "count": len(results),
                "truncated_paths": len(paths) > 20,
                "files": results,
            }
        if not path:
            return {"ok": False, "error": "Provide either 'path' or 'paths=[...]'."}
        return await _read_single_path(
            path,
            start_line=start_line,
            max_lines=max_lines,
            max_chars=max_chars,
            depth=depth,
            project_context=project_context,
            outline=outline,
        )

    @mcp.tool(annotations=LOCAL_WRITE_ANNOTATIONS)
    async def write_or_edit_file(
        path: str,
        mode: Literal["edit", "write", "append", "undo"] = "edit",
        content: str | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: list[dict[str, str]] | None = None,
        replace_all: bool = False,
        verify: bool = True,
        strict_cas: bool = False,
    ) -> dict[str, Any]:
        """Create, append, undo (mode='undo'), or surgically edit a local file (supports single old_text/new_text
        or atomic multi-edit list via edits=[{old_text, new_text}]). Uses atomic os.replace writes, preserves
        original LF/CRLF & UTF-8 BOM, applies exact-first + indent-adaptive whitespace-tolerant fallback,
        detects concurrent edits (CAS warning, or hard reject with strict_cas=True), keeps a bounded 20-step
        undo buffer, and returns a compact 3-line unified diff plus zero-disk-footprint syntax verification."""
        p = Path(path).expanduser()
        resolved_key = str(p.resolve()) if p.exists() else str(p)

        if mode == "undo":
            prev_bytes, remaining = _pop_undo(resolved_key)
            if prev_bytes is None:
                return {"ok": False, "error": f"No undo snapshot available for: {p}"}
            _atomic_write_bytes(p, prev_bytes)
            _record_observed(resolved_key, _file_fingerprint(p, prev_bytes))
            res: dict[str, Any] = {
                "ok": True,
                "path": str(p),
                "mode": "undo",
                "bytes_restored": len(prev_bytes),
                "remaining_undo": remaining,
            }
            if verify:
                res["verify"] = await _run_quick_verify(p)
            return res

        cas_warning: str | None = None
        orig_bytes: bytes | None = None
        if p.exists() and p.is_file():
            orig_bytes = p.read_bytes()
            cur_fp = _file_fingerprint(p, orig_bytes)
            obs = _OBSERVED_FILES.get(resolved_key)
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
                    }

        diff_text: str | None = None
        if mode == "edit":
            if not p.exists():
                return {"ok": False, "error": f"File not found for edit: {p}"}
            norm_raw, eol, has_bom, raw_bytes = _read_text_with_format(p)
            if edits:
                updated = norm_raw
                applied = 0
                strategies: list[str] = []
                for idx, item in enumerate(edits):
                    src = item.get("old_text")
                    dst = item.get("new_text")
                    if src is None or dst is None:
                        return {"ok": False, "error": f"edits[{idx}] requires both old_text and new_text."}
                    next_text, count_done, strategy, err_info = _apply_edit_waterfall(
                        updated, src, dst, replace_all=replace_all
                    )
                    if next_text is None:
                        return {"ok": False, "error": f"edits[{idx}]: {(err_info or {}).get('error', 'edit failed')}", **(err_info or {})}
                    updated = next_text
                    applied += count_done
                    strategies.append(strategy)
                _push_undo(resolved_key, raw_bytes)
                written = _write_text_with_format(p, updated, eol, has_bom)
                _record_observed(resolved_key, _file_fingerprint(p, written))
                diff_text = _make_unified_diff(norm_raw, updated, p.name)
                res = {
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
                    return {"ok": False, "error": "mode='edit' requires old_text/new_text or edits=[...]."}
                updated, count_done, strategy, err_info = _apply_edit_waterfall(
                    norm_raw, old_text, new_text, replace_all=replace_all
                )
                if updated is None:
                    return {"ok": False, **(err_info or {"error": "edit failed"})}
                _push_undo(resolved_key, raw_bytes)
                written = _write_text_with_format(p, updated, eol, has_bom)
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
                return {"ok": False, "error": "mode='write' requires content."}
            p.parent.mkdir(parents=True, exist_ok=True)
            eol = "\n"
            has_bom = False
            old_norm: str | None = None
            if orig_bytes is not None:
                old_norm, eol, has_bom, _ = _read_text_with_format(p)
                _push_undo(resolved_key, orig_bytes)
            elif "\r\n" in content:
                eol = "\r\n"
            written = _write_text_with_format(p, content, eol, has_bom)
            resolved_key = str(p.resolve())
            _record_observed(resolved_key, _file_fingerprint(p, written))
            if old_norm is not None:
                diff_text = _make_unified_diff(old_norm, content.replace("\r\n", "\n"), p.name)
            res = {"ok": True, "path": str(p), "mode": "write", "bytes": len(written), "eol": "CRLF" if eol == "\r\n" else "LF"}
        else:
            if content is None:
                return {"ok": False, "error": "mode='append' requires content."}
            p.parent.mkdir(parents=True, exist_ok=True)
            if orig_bytes is not None:
                _push_undo(resolved_key, orig_bytes)
            with p.open("ab") as f:
                encoded = content.encode("utf-8")
                f.write(encoded)
            resolved_key = str(p.resolve())
            _record_observed(resolved_key, _file_fingerprint(p))
            res = {"ok": True, "path": str(p), "mode": "append", "bytes_appended": len(encoded)}

        if cas_warning:
            res["cas_warning"] = cas_warning
        if diff_text:
            res["diff"] = diff_text
        if verify:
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
        max_results: int = 60,
    ) -> dict[str, Any]:
        """Fast file/content search powered by ripgrep (rg) / fd with automatic Python fallback.
        Supports glob filtering in both 'content' and 'files' modes, include_hidden=True for dotfiles
        (auto-excluding .git/__pycache__/node_modules/.venv), and literal=True for fixed-string matching."""
        root_path = Path(root).expanduser()
        if not root_path.exists():
            return {"ok": False, "error": f"Root path not found: {root_path}"}
        max_results = max(1, min(max_results, 300))

        rg = shutil.which("rg")
        fd = shutil.which("fd")

        if mode == "content" and rg:
            if not pattern:
                return {"ok": False, "error": "pattern is required when mode='content'."}
            cmd = [rg, "--line-number", "--no-heading", "--color", "never", "--max-count", "10"]
            if include_hidden:
                cmd.append("--hidden")
            for skip_d in sorted(TREE_SKIP_DIRS):
                cmd.extend(["--glob", f"!{skip_d}"])
            if literal:
                cmd.append("--fixed-strings")
            if glob:
                cmd.extend(["--glob", glob])
            cmd.extend([pattern, str(root_path)])
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
            lines = stdout.decode("utf-8", errors="replace").splitlines()
            return {
                "ok": proc.returncode in (0, 1),
                "engine": "rg",
                "count": min(len(lines), max_results),
                "truncated": len(lines) > max_results,
                "matches": lines[:max_results],
                "stderr": stderr.decode("utf-8", errors="replace").strip() or None,
            }

        if mode == "files" and fd:
            extra: list[str] = []
            if include_hidden:
                extra.append("--hidden")
            for skip_d in sorted(TREE_SKIP_DIRS):
                extra.extend(["--exclude", skip_d])
            if glob and pattern.strip() in ("", "*", ".*"):
                cmd = [fd, "--glob", *extra, "--max-results", str(max_results), glob, str(root_path)]
                post_glob = False
            else:
                cmd = [fd, *extra]
                if not glob:
                    cmd.extend(["--max-results", str(max_results)])
                if literal and pattern:
                    cmd.append("--fixed-strings")
                cmd.extend([pattern or ".", str(root_path)])
                post_glob = bool(glob)
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            lines = stdout.decode("utf-8", errors="replace").splitlines()
            if post_glob and glob:
                filtered: list[str] = []
                for line in lines:
                    p_line = Path(line)
                    try:
                        rel_posix = p_line.relative_to(root_path).as_posix()
                    except Exception:
                        rel_posix = p_line.name
                    if fnmatch.fnmatch(p_line.name, glob) or fnmatch.fnmatch(rel_posix, glob):
                        filtered.append(line)
                truncated = len(filtered) > max_results
                lines = filtered[:max_results]
            else:
                truncated = len(lines) >= max_results
            return {
                "ok": proc.returncode in (0, 1),
                "engine": "fd",
                "count": len(lines),
                "truncated": truncated,
                "matches": lines,
                "stderr": stderr.decode("utf-8", errors="replace").strip() or None,
            }

        # Fast Python fallback
        matches: list[str] = []
        if mode == "content" and not pattern:
            return {"ok": False, "error": "pattern is required when mode='content'."}
        effective_pat = re.escape(pattern) if literal else (pattern or ".*")
        try:
            rx = re.compile(effective_pat, re.IGNORECASE)
        except re.error as exc:
            return {"ok": False, "error": f"Invalid regex pattern: {exc}"}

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
                if glob and not (fnmatch.fnmatch(fname, glob) or fnmatch.fnmatch(rel_posix, glob)):
                    continue
                if mode == "files":
                    if not pattern or rx.search(fname) or rx.search(rel_posix):
                        matches.append(str(fpath))
                        if len(matches) >= max_results:
                            return {"ok": True, "engine": "python", "count": len(matches), "truncated": True, "matches": matches}
                else:
                    try:
                        if fpath.stat().st_size > 2 * 1024 * 1024:
                            continue
                        for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                            if rx.search(line):
                                matches.append(f"{fpath}:{lineno}:{line[:200]}")
                                if len(matches) >= max_results:
                                    return {"ok": True, "engine": "python", "count": len(matches), "truncated": True, "matches": matches}
                    except Exception:
                        continue
        return {"ok": True, "engine": "python", "count": len(matches), "truncated": False, "matches": matches}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def read_image_fast(
        path: str,
        max_edge: int = 1280,
        quality: int = 78,
        upload_url: bool = True,
        crop: list[int] | None = None,
        all_screens: bool = False,
    ) -> ToolResult:
        """Ultra-fast dual-mode image reader: EXIF-fixes and compresses any local image to WebP
        (reducing 8MB PNG to ~80-130KB) AND uploads a 10-minute ephemeral HTTPS short URL.
        Special path values:
        - 'clipboard': capture the current Windows clipboard image directly (e.g. after Win+Shift+S).
        - 'screen': capture a fresh desktop screenshot directly (skip PNG round-trip; set all_screens=True for multi-monitor).
        Optional crop=[x, y, w, h] zooms into a specific screen or image region."""
        max_edge = max(320, min(max_edge, 2560))
        quality = max(40, min(quality, 95))
        key = path.strip().lower()

        if key == "clipboard":
            clip = await asyncio.to_thread(ImageGrab.grabclipboard)
            if isinstance(clip, Image.Image):
                cropped, err = _apply_crop(clip, crop)
                if err or cropped is None:
                    return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
                img_block, summary, meta = await image_pipeline.process_pil_image(
                    cropped, max_edge=max_edge, quality=quality, upload_url=upload_url
                )
                label = "clipboard"
            elif isinstance(clip, list) and clip and Path(clip[0]).is_file():
                p_clip = Path(clip[0])
                raw = p_clip.read_bytes()
                if crop is not None:
                    with Image.open(io.BytesIO(raw)) as im:
                        im = ImageOps.exif_transpose(im)
                        cropped, err = _apply_crop(im, crop)
                        if err or cropped is None:
                            return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
                        img_block, summary, meta = await image_pipeline.process_pil_image(
                            cropped, max_edge=max_edge, quality=quality, upload_url=upload_url, orig_bytes=len(raw)
                        )
                else:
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
            shot = await asyncio.to_thread(ImageGrab.grab, all_screens=all_screens)
            cropped, err = _apply_crop(shot, crop)
            if err or cropped is None:
                return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
            img_block, summary, meta = await image_pipeline.process_pil_image(
                cropped, max_edge=max_edge, quality=quality, upload_url=upload_url
            )
            label = "screen(all)" if all_screens else "screen"
        else:
            p = Path(path).expanduser()
            if not p.exists() or not p.is_file():
                return ToolResult(content=[TextContent(type="text", text=f"Image not found: {p}")], is_error=True)
            raw = p.read_bytes()
            if crop is not None:
                with Image.open(io.BytesIO(raw)) as im:
                    im = ImageOps.exif_transpose(im)
                    cropped, err = _apply_crop(im, crop)
                    if err or cropped is None:
                        return ToolResult(content=[TextContent(type="text", text=err or "Invalid crop.")], is_error=True)
                    img_block, summary, meta = await image_pipeline.process_pil_image(
                        cropped, max_edge=max_edge, quality=quality, upload_url=upload_url, orig_bytes=len(raw)
                    )
            else:
                img_block, summary, meta = await image_pipeline.process_image_bytes(
                    raw, max_edge=max_edge, quality=quality, upload_url=upload_url
                )
            label = p.name

        return ToolResult(
            content=[
                img_block,
                TextContent(type="text", text=f"Source: {label}\n{summary}"),
            ],
            meta=meta,
        )
