#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Always-On 运行状态与结构化运行账本（.dream/last-auto-run.json + .dream/runs.jsonl）。

职责：
1. 原子更新 .dream/last-auto-run.json（含连续失败熔断器计数），并在任何 idle / 失败 /
   breaker_reset 写入时**保留 last_success**，避免 03:30 的 idle_interval 覆盖掉上次成功记录。
2. 每次真实运行（成功、部分成功或任意失败路径）向 .dream/runs.jsonl 追加一行结构化记录
   （run_id / status / 各阶段耗时 / runner & model / usage & cost / 是否回滚 / sim_open），
   默认滚动保留最近 200 条，供 --status 与 dream_dashboard.py 做趋势与排障观测。
3. 汇总一次运行中多个 analyzer + organizer 产出的 usage JSON 文件。

纯 Python 3.9+ 标准库，零兄弟依赖。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

STATUS_FILENAME = "last-auto-run.json"
LEDGER_FILENAME = "runs.jsonl"
DEFAULT_MAX_LEDGER_ENTRIES = 200

SUCCESS_STATUSES = {"success", "partial_success", "breaker_reset"}
PRODUCTIVE_STATUSES = {"success", "partial_success"}
IDLE_STATUSES = {"idle_interval", "idle_below_threshold", "idle_empty_export"}
FAIL_STATUSES = {
    "error_no_runner",
    "model_unavailable",
    "analyzer_failed",
    "organizer_failed",
    "validation_failed",
    "governance_failed",
}


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _load_status_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def write_status(
    status_path: Path,
    status: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
    max_failures: int = 5,
    now_iso: Optional[str] = None,
) -> bool:
    """更新 last-auto-run.json；返回 True 表示本次调用刚触发熔断打开。"""
    prev = _load_status_file(status_path)
    prev_failures = _safe_int(prev.get("consecutive_failures", 0), 0)
    prev_open = bool(prev.get("circuit_open", False))
    prev_opened_at = prev.get("circuit_opened_at") or None
    prev_last_success = prev.get("last_success") if isinstance(prev.get("last_success"), dict) else None

    ts = now_iso or _now_iso()
    newly_opened = False

    if status in SUCCESS_STATUSES:
        consecutive_failures = 0
        circuit_open = False
        circuit_opened_at = None
    elif status in IDLE_STATUSES:
        consecutive_failures = prev_failures
        circuit_open = prev_open
        circuit_opened_at = prev_opened_at if prev_open else None
    elif status in FAIL_STATUSES:
        consecutive_failures = prev_failures + 1
        if max_failures > 0 and consecutive_failures >= max_failures:
            circuit_open = True
            if not prev_open:
                newly_opened = True
                circuit_opened_at = ts
            else:
                circuit_opened_at = prev_opened_at or ts
        else:
            circuit_open = prev_open
            circuit_opened_at = prev_opened_at if prev_open else None
    else:
        consecutive_failures = prev_failures
        circuit_open = prev_open
        circuit_opened_at = prev_opened_at if prev_open else None

    payload: Dict[str, Any] = {
        "timestamp": ts,
        "status": status,
        "message": message,
    }
    if isinstance(extra, dict):
        payload.update(extra)

    payload["consecutive_failures"] = consecutive_failures
    payload["circuit_open"] = circuit_open
    if circuit_open and circuit_opened_at:
        payload["circuit_opened_at"] = circuit_opened_at
    else:
        payload.pop("circuit_opened_at", None)

    if status in PRODUCTIVE_STATUSES:
        last_ok: Dict[str, Any] = {
            "timestamp": ts,
            "status": status,
            "message": message,
        }
        for key in (
            "run_id",
            "analyzed_ok",
            "analyzed_fail",
            "validated_files",
            "duration_sec",
            "usage",
            "recall_eval",
            "sim_open",
            "log_file",
        ):
            if key in payload and payload[key] is not None:
                last_ok[key] = payload[key]
        payload["last_success"] = last_ok
    elif prev_last_success is not None:
        payload["last_success"] = prev_last_success

    _atomic_write_text(status_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return newly_opened


def aggregate_usage_files(paths: Sequence[Path]) -> Dict[str, Any]:
    """合并多个 usage JSON 文件（http runner 或其他执行器产出）的 token 与费用统计。"""
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    cost_usd = 0.0
    turns = 0
    calls = 0
    has_cost = False
    for p in paths:
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        calls += 1
        pt = _safe_int(d.get("prompt_tokens"), 0)
        ct = _safe_int(d.get("completion_tokens"), 0)
        tt = _safe_int(d.get("total_tokens"), pt + ct)
        prompt_tokens += pt
        completion_tokens += ct
        total_tokens += tt
        turns += _safe_int(d.get("turns"), 0)
        if d.get("cost_usd") is not None:
            try:
                cost_usd += float(d["cost_usd"])
                has_cost = True
            except (TypeError, ValueError):
                pass
    if calls == 0:
        return {}
    out: Dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "turns": turns,
        "calls": calls,
    }
    if has_cost:
        out["cost_usd"] = round(cost_usd, 6)
    return out


def append_run(
    kb_dir: Path,
    record: Dict[str, Any],
    max_entries: int = DEFAULT_MAX_LEDGER_ENTRIES,
) -> Path:
    """向 .dream/runs.jsonl 追加一条结构化运行记录，超限时滚动截断最旧记录。"""
    ledger = Path(kb_dir) / ".dream" / LEDGER_FILENAME
    entry = dict(record)
    entry.setdefault("timestamp", _now_iso())

    existing_lines: List[str] = []
    if ledger.is_file():
        try:
            existing_lines = [
                ln for ln in ledger.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
            ]
        except OSError:
            existing_lines = []

    existing_lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
    if max_entries > 0 and len(existing_lines) > max_entries:
        existing_lines = existing_lines[-max_entries:]
    _atomic_write_text(ledger, "\n".join(existing_lines) + "\n")
    return ledger


def read_runs(kb_dir: Path, limit: int = 20) -> List[Dict[str, Any]]:
    """读取 .dream/runs.jsonl 最近 limit 条（最新在前），跳过损坏行。"""
    ledger = Path(kb_dir) / ".dream" / LEDGER_FILENAME
    if not ledger.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for ln in reversed(lines):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
            if limit > 0 and len(out) >= limit:
                break
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Always-On 运行状态与结构化账本工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ws = sub.add_parser("write-status", help="原子更新 last-auto-run.json，保留 last_success；stdout 输出 1/0 表示是否新触发熔断")
    p_ws.add_argument("--status-file", required=True)
    p_ws.add_argument("--status", required=True)
    p_ws.add_argument("--message", required=True)
    p_ws.add_argument("--extra-json", default="{}")
    p_ws.add_argument("--max-failures", default="5")

    p_ar = sub.add_parser("append-run", help="向 .dream/runs.jsonl 追加一条运行记录")
    p_ar.add_argument("--kb-dir", required=True)
    p_ar.add_argument("--record-json", required=True)
    p_ar.add_argument("--usage-glob", default="", help="可选：聚合该目录下的 usage-*.json 文件并写入 usage 字段")
    p_ar.add_argument("--max-entries", type=int, default=DEFAULT_MAX_LEDGER_ENTRIES)

    p_au = sub.add_parser("sum-usage", help="聚合目录下所有 usage-*.json，stdout 输出 JSON")
    p_au.add_argument("--dir", required=True)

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
        max_f = _safe_int(a.max_failures, 5)
        newly = write_status(Path(a.status_file), a.status, a.message, extra=extra, max_failures=max_f)
        print("1" if newly else "0")
        return 0

    if a.cmd == "sum-usage":
        d = Path(a.dir)
        files = sorted(d.glob("usage-*.json")) if d.is_dir() else []
        print(json.dumps(aggregate_usage_files(files), ensure_ascii=False))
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
            u_dir = Path(a.usage_glob)
            files = sorted(u_dir.glob("usage-*.json")) if u_dir.is_dir() else []
            usage = aggregate_usage_files(files)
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
