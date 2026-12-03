#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Always-On status (.dream/last-auto-run.json) and structured run ledger (.dream/runs.jsonl)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from dream_io import atomic_write_text, file_lock, load_json, now_iso as _now_iso, safe_int  # noqa: E402

STATUS_FILENAME = "last-auto-run.json"
LEDGER_FILENAME = "runs.jsonl"
DEFAULT_MAX_LEDGER_ENTRIES = 200

SUCCESS_STATUSES = {"success", "partial_success", "breaker_reset"}
PRODUCTIVE_STATUSES = {"success", "partial_success"}
IDLE_STATUSES = {"idle_interval", "idle_below_threshold", "idle_empty_export"}
FAIL_STATUSES = {
    "error_no_runner", "model_unavailable", "analyzer_failed",
    "organizer_failed", "validation_failed", "governance_failed",
}
_LAST_SUCCESS_KEYS = (
    "run_id", "analyzed_ok", "analyzed_fail", "validated_files",
    "duration_sec", "usage", "recall_eval", "sim_open", "log_file",
)


def write_status(
    status_path: Path,
    status: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
    max_failures: int = 5,
    now_iso: Optional[str] = None,
) -> bool:
    """Atomically update last-auto-run.json preserving last_success; returns True if breaker just opened."""
    sp = Path(status_path)
    with file_lock(sp.with_name(f".{sp.name}.lock")):
        prev = load_json(sp, {})
        if not isinstance(prev, dict):
            prev = {}
        prev_failures = safe_int(prev.get("consecutive_failures", 0), 0)
        prev_open = bool(prev.get("circuit_open", False))
        prev_opened_at = prev.get("circuit_opened_at") or None
        prev_last_success = prev.get("last_success") if isinstance(prev.get("last_success"), dict) else None

        ts, newly_opened = now_iso or _now_iso(), False
        if status in SUCCESS_STATUSES:
            consecutive_failures, circuit_open, circuit_opened_at = 0, False, None
        elif status in FAIL_STATUSES:
            consecutive_failures = prev_failures + 1
            if max_failures > 0 and consecutive_failures >= max_failures:
                circuit_open = True
                newly_opened = not prev_open
                circuit_opened_at = ts if newly_opened else (prev_opened_at or ts)
            else:
                circuit_open, circuit_opened_at = prev_open, (prev_opened_at if prev_open else None)
        else:
            consecutive_failures, circuit_open = prev_failures, prev_open
            circuit_opened_at = prev_opened_at if prev_open else None

        payload: Dict[str, Any] = {"timestamp": ts, "status": status, "message": message}
        if isinstance(extra, dict):
            payload.update(extra)
        payload["consecutive_failures"] = consecutive_failures
        payload["circuit_open"] = circuit_open
        if circuit_open and circuit_opened_at:
            payload["circuit_opened_at"] = circuit_opened_at
        else:
            payload.pop("circuit_opened_at", None)

        if status in PRODUCTIVE_STATUSES:
            last_ok: Dict[str, Any] = {"timestamp": ts, "status": status, "message": message}
            for key in _LAST_SUCCESS_KEYS:
                if payload.get(key) is not None:
                    last_ok[key] = payload[key]
            payload["last_success"] = last_ok
        elif prev_last_success is not None:
            payload["last_success"] = prev_last_success

        atomic_write_text(sp, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return newly_opened


def aggregate_usage_files(paths: Sequence[Path]) -> Dict[str, Any]:
    prompt_tokens = completion_tokens = total_tokens = turns = calls = 0
    cost_usd, has_cost = 0.0, False
    for p in paths:
        d = load_json(p)
        if not isinstance(d, dict):
            continue
        calls += 1
        pt, ct = safe_int(d.get("prompt_tokens"), 0), safe_int(d.get("completion_tokens"), 0)
        prompt_tokens += pt
        completion_tokens += ct
        total_tokens += safe_int(d.get("total_tokens"), pt + ct)
        turns += safe_int(d.get("turns"), 0)
        if d.get("cost_usd") is not None:
            try:
                cost_usd += float(d["cost_usd"])
                has_cost = True
            except (TypeError, ValueError):
                pass
    if calls == 0:
        return {}
    out: Dict[str, Any] = {
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "total_tokens": total_tokens, "turns": turns, "calls": calls,
    }
    if has_cost:
        out["cost_usd"] = round(cost_usd, 6)
    return out


def append_run(kb_dir: Path, record: Dict[str, Any], max_entries: int = DEFAULT_MAX_LEDGER_ENTRIES) -> Path:
    """Append a structured run record to .dream/runs.jsonl under advisory lock with rolling cap."""
    dream_dir = Path(kb_dir) / ".dream"
    ledger = dream_dir / LEDGER_FILENAME
    entry = dict(record)
    entry.setdefault("timestamp", _now_iso())
    with file_lock(dream_dir / f".{LEDGER_FILENAME}.lock"):
        lines: List[str] = []
        if ledger.is_file():
            try:
                lines = [ln for ln in ledger.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            except OSError:
                lines = []
        lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        if max_entries > 0 and len(lines) > max_entries:
            lines = lines[-max_entries:]
        atomic_write_text(ledger, "\n".join(lines) + "\n")
    return ledger


def read_runs(kb_dir: Path, limit: int = 20) -> List[Dict[str, Any]]:
    ledger = Path(kb_dir) / ".dream" / LEDGER_FILENAME
    if not ledger.is_file():
        return []
    try:
        lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for ln in reversed(lines):
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
            if limit > 0 and len(out) >= limit:
                break
    return out


def _usage_files(directory: str) -> List[Path]:
    d = Path(directory)
    return sorted(d.glob("usage-*.json")) if d.is_dir() else []


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Always-On 运行状态与结构化账本工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_ws = sub.add_parser("write-status", help="原子更新 last-auto-run.json，保留 last_success")
    for flag, kw in (("--status-file", {"required": True}), ("--status", {"required": True}),
                     ("--message", {"required": True}), ("--extra-json", {"default": "{}"}), ("--max-failures", {"default": "5"})):
        p_ws.add_argument(flag, **kw)
    p_ar = sub.add_parser("append-run", help="向 .dream/runs.jsonl 追加一条运行记录")
    p_ar.add_argument("--kb-dir", required=True)
    p_ar.add_argument("--record-json", required=True)
    p_ar.add_argument("--usage-glob", default="")
    p_ar.add_argument("--max-entries", type=int, default=DEFAULT_MAX_LEDGER_ENTRIES)
    sub.add_parser("sum-usage", help="聚合目录下所有 usage-*.json").add_argument("--dir", required=True)
    p_rr = sub.add_parser("list-runs", help="查看最近运行账本（JSON 数组）")
    p_rr.add_argument("--kb-dir", required=True)
    p_rr.add_argument("--limit", type=int, default=10)

    a = ap.parse_args(argv)
    if a.cmd == "write-status":
        try:
            extra = json.loads(a.extra_json) if a.extra_json else {}
            if not isinstance(extra, dict):
                extra = {}
        except Exception:
            extra = {}
        newly = write_status(Path(a.status_file), a.status, a.message, extra=extra, max_failures=safe_int(a.max_failures, 5))
        print("1" if newly else "0")
        return 0
    if a.cmd == "sum-usage":
        print(json.dumps(aggregate_usage_files(_usage_files(a.dir)), ensure_ascii=False))
        return 0
    if a.cmd == "append-run":
        try:
            rec = json.loads(a.record_json)
            if not isinstance(rec, dict):
                print("record-json must be an object", file=sys.stderr)
                return 2
        except Exception as exc:
            print(f"invalid record-json: {exc}", file=sys.stderr)
            return 2
        if a.usage_glob:
            usage = aggregate_usage_files(_usage_files(a.usage_glob))
            if usage:
                rec["usage"] = usage
        append_run(Path(a.kb_dir), rec, max_entries=a.max_entries)
        return 0
    if a.cmd == "list-runs":
        print(json.dumps(read_runs(Path(a.kb_dir), limit=a.limit), ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
