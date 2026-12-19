#!/usr/bin/env python3
"""Summarize structured real-world errors from logs/errors.jsonl for fast triage & optimization."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG_PATH = PROJECT_ROOT / "logs" / "errors.jsonl"
WEB_SOURCES = {"gemini-web", "web-other"}


def load_error_events(
    log_path: Path = DEFAULT_LOG_PATH,
    *,
    hours: float = 24.0,
    web_only: bool = True,
    include_scan_404: bool = False,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    cutoff = (time.time() if now_ts is None else now_ts) - max(0.0, float(hours)) * 3600.0
    candidates = [log_path]
    for idx in (1, 2, 3):
        rotated = log_path.with_name(f"{log_path.name}.{idx}")
        if rotated.exists():
            candidates.append(rotated)

    events: list[dict[str, Any]] = []
    for fp in candidates:
        if not fp.exists():
            continue
        try:
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ts = float(rec.get("ts") or 0.0)
                    if hours > 0 and ts < cutoff:
                        continue
                    if web_only and rec.get("source") not in WEB_SOURCES:
                        continue
                    if (
                        web_only
                        and not include_scan_404
                        and rec.get("source") == "web-other"
                        and rec.get("layer") == "http"
                        and (rec.get("status") == 404 or rec.get("error_kind") == "http_404")
                    ):
                        continue
                    events.append(rec)
        except OSError:
            continue
    events.sort(key=lambda r: float(r.get("ts") or 0.0))
    return events


def build_summary(events: list[dict[str, Any]], *, recent: int = 10) -> dict[str, Any]:
    total = len(events)
    by_source = Counter(str(e.get("source") or "unknown") for e in events)
    by_layer = Counter(str(e.get("layer") or "unknown") for e in events)

    bucket_counts: Counter[tuple[str, str, str]] = Counter()
    bucket_latencies: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    session_terminated_sids: Counter[str] = Counter()
    cancelled_sids: Counter[str] = Counter()

    for e in events:
        layer = str(e.get("layer") or "unknown")
        kind = str(e.get("error_kind") or "unknown")
        if layer == "tool":
            target = str(e.get("tool") or "unknown")
            if e.get("subtool"):
                target = f"{target}:{e['subtool']}"
        else:
            target = f"{e.get('method', '')} {e.get('path', '')}".strip() or "http"
        key = (layer, kind, target)
        bucket_counts[key] += 1
        if isinstance(e.get("elapsed_ms"), (int, float)):
            bucket_latencies[key].append(float(e["elapsed_ms"]))
        sid = str(e.get("sid") or "-")
        if kind == "session_not_found":
            session_terminated_sids[sid] += 1
        elif kind == "client_cancelled":
            cancelled_sids[sid] += 1

    top_errors: list[dict[str, Any]] = []
    for (layer, kind, target), cnt in bucket_counts.most_common(15):
        lats = bucket_latencies[(layer, kind, target)]
        avg_ms = round(sum(lats) / len(lats), 1) if lats else 0.0
        max_ms = round(max(lats), 1) if lats else 0.0
        top_errors.append(
            {
                "layer": layer,
                "error_kind": kind,
                "target": target,
                "count": cnt,
                "share_pct": round((cnt / total) * 100.0, 1) if total else 0.0,
                "avg_ms": avg_ms,
                "max_ms": max_ms,
            }
        )

    return {
        "total": total,
        "by_source": dict(by_source),
        "by_layer": dict(by_layer),
        "session_not_found_total": sum(session_terminated_sids.values()),
        "client_cancelled_total": sum(cancelled_sids.values()),
        "top_errors": top_errors,
        "recent": events[-max(0, int(recent)) :] if recent > 0 else [],
    }


def format_report(
    summary: dict[str, Any],
    *,
    hours: float,
    web_only: bool,
    include_scan_404: bool = False,
) -> str:
    if not web_only:
        scope_label = "all sources (web + local + e2e)"
    elif include_scan_404:
        scope_label = "gemini-web / web-other (incl. 404 scans)"
    else:
        scope_label = "gemini-web / web-other (excl. web-other 404 scans)"
    lines = [
        f"=== LZX Remote MCP Error Report (last {hours:g}h | {scope_label}) ===",
        f"Total errors: {summary['total']} | by_source={summary['by_source']} | by_layer={summary['by_layer']}",
        f"Session/Transport hotspots: 404 session_not_found={summary['session_not_found_total']}, client_cancelled={summary['client_cancelled_total']}",
    ]
    if not summary["total"]:
        lines.append("No matching errors in window.")
        return "\n".join(lines)

    lines.append("\nTop Error Buckets:")
    for idx, item in enumerate(summary["top_errors"], 1):
        lines.append(
            f"  {idx:2d}. [{item['layer']}] {item['error_kind']} @ {item['target']} "
            f"-> {item['count']} ({item['share_pct']}%) | avg={item['avg_ms']}ms, max={item['max_ms']}ms"
        )

    recent_list = summary.get("recent") or []
    if recent_list:
        lines.append(f"\nRecent {len(recent_list)} Errors:")
        for e in recent_list:
            ts_str = e.get("ts_iso") or datetime.fromtimestamp(float(e.get("ts") or 0), tz=timezone.utc).isoformat()
            target = e.get("tool") or f"{e.get('method', '')} {e.get('path', '')}".strip()
            if e.get("subtool"):
                target = f"{target}:{e['subtool']}"
            sid = e.get("sid") or "-"
            err_txt = str(e.get("error") or "")[:160]
            lines.append(
                f"  - {ts_str} [{e.get('source', '?')}|sid={sid}] {e.get('layer')}/{e.get('error_kind')} "
                f"{target} ({e.get('elapsed_ms', 0)}ms): {err_txt}"
            )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze LZX Remote MCP structured error logs (logs/errors.jsonl).")
    parser.add_argument("--hours", type=float, default=24.0, help="Lookback window in hours (0 = all time, default 24).")
    parser.add_argument("--all", action="store_true", help="Include local/e2e traffic in addition to real web traffic.")
    parser.add_argument(
        "--include-scan-404",
        action="store_true",
        help="Include public scanner web-other HTTP 404 noise when filtering web traffic.",
    )
    parser.add_argument("--recent", type=int, default=10, help="Number of recent errors to display (default 10).")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_PATH, help="Path to errors.jsonl.")
    parser.add_argument("--json", action="store_true", help="Output raw JSON summary.")
    args = parser.parse_args()

    events = load_error_events(
        args.log,
        hours=args.hours,
        web_only=not args.all,
        include_scan_404=args.include_scan_404,
    )
    summary = build_summary(events, recent=args.recent)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            format_report(
                summary,
                hours=args.hours,
                web_only=not args.all,
                include_scan_404=args.include_scan_404,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
