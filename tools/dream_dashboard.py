#!/usr/bin/env python3
"""dream_dashboard.py — agent-dream 通用只读状态层（--json / --serve / MCP collect()）。"""

from __future__ import annotations

import argparse
from array import array
import datetime as _dt
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.parse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_config import parse_env_file, resolve_kb_dir  # noqa: E402
from dream_io import atomic_write_text, collect_md_files, is_within, iter_non_fence_lines, load_json, now_iso, parse_iso_dt, pid_alive  # noqa: E402
import dream_store  # noqa: E402

_CSP_HEADER = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
)
_LAUNCHD_CACHE: Dict[str, Any] = {"ts": 0.0, "val": None}
_LAUNCHD_TTL_SEC = 30.0
_FAIL_STATUSES = frozenset({
    "analyzer_failed", "organizer_failed", "validation_failed",
    "governance_failed", "model_unavailable", "error_no_runner", "mark_done_failed",
})
CONFIG_EDITABLE = {
    "DREAM_DISTILL_MODE", "DREAM_RUNNER", "ANALYZER_RUNNER", "ORGANIZER_RUNNER", "ANALYZER_MODEL", "ORGANIZER_MODEL",
    "DREAM_HTTP_URL", "DREAM_HTTP_KEY", "DREAM_HTTP_MAX_TURNS", "ANALYZER_CONCURRENCY",
    "ANALYZER_MAX_BUDGET_USD", "ORGANIZER_MAX_BUDGET_USD", "MIN_HOURS", "MIN_IDLE_MINUTES",
    "MAX_SESSIONS", "MAX_EST_TOKENS",
}
_VALID_RUNNER = {"auto", "claude", "codex", "kimi", "http"}
_VALID_DISTILL_MODE = {"legacy", "compiler"}
_INT_KEYS = {"ANALYZER_CONCURRENCY", "MIN_HOURS", "MIN_IDLE_MINUTES", "MAX_SESSIONS", "MAX_EST_TOKENS", "DREAM_HTTP_MAX_TURNS"}
_FLOAT_KEYS = {"ANALYZER_MAX_BUDGET_USD", "ORGANIZER_MAX_BUDGET_USD"}
_FORBIDDEN_ENV_CHARS = set('"$`\\}<>\n\r\t\x00\u0085\u2028\u2029')


def _iso_age_minutes(iso: Optional[str]) -> Optional[float]:
    dt = parse_iso_dt(iso, utc=True)
    return None if dt is None else round((_dt.datetime.now(_dt.timezone.utc) - dt).total_seconds() / 60, 1)


def _count_md_dir(path: Path) -> int:
    if not path.is_dir():
        return 0
    total, stack = 0, [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(Path(e.path))
                    elif e.name.endswith(".md") and e.is_file(follow_symlinks=False):
                        total += 1
        except OSError:
            pass
    return total


def _scan_kb_notes(root: Path) -> Tuple[int, List[Dict[str, Any]]]:
    projects: List[Dict[str, Any]] = []
    total = _count_md_dir(root / "lessons") + _count_md_dir(root / "meta")
    pdir = root / "projects"
    if pdir.is_dir():
        try:
            with os.scandir(pdir) as it:
                for e in sorted(it, key=lambda x: x.name):
                    if e.name.startswith("."):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        cnt = _count_md_dir(Path(e.path))
                        projects.append({"project": e.name, "notes": cnt})
                        total += cnt
                    elif e.name.endswith(".md") and e.is_file(follow_symlinks=False):
                        total += 1
        except OSError:
            pass
    projects.sort(key=lambda x: -x["notes"])
    return total, projects


def _sim_open(root: Path) -> Dict[str, Any]:
    if not (root / "meta" / "sim-proposals.md").is_file():
        return {
            "exists": False, "open_count": 0, "titles": [],
            "all_proposals": [], "negative_entries": [],
            "audit": {"items": [], "summary": {}},
        }
    try:
        from dream_sim import audit_open_proposals, open_sim_proposals, parse_negative_ledger, parse_sim_proposals

        open_p = open_sim_proposals(root)
        all_p = parse_sim_proposals(root)
        neg_p = parse_negative_ledger(root)
        try:
            audit_res = audit_open_proposals(root)
        except Exception:
            audit_res = {"items": [], "summary": {}}
        return {
            "exists": True,
            "open_count": len(open_p),
            "titles": [f"{p['id']}: {p['title']}"[:80] for p in open_p[:5]],
            "all_proposals": [
                {
                    "id": str(p.get("id") or ""),
                    "title": str(p.get("title") or "")[:100],
                    "status": str(p.get("status") or ""),
                    "date": str(p.get("date") or ""),
                    "target_harness": str(p.get("target_harness") or "")[:80],
                    "actual_outcome": str(p.get("actual_outcome") or "")[:120],
                }
                for p in all_p[:30]
            ],
            "negative_entries": [
                {
                    "date": str(n.get("date") or ""),
                    "id": str(n.get("id") or ""),
                    "status": str(n.get("status") or ""),
                    "target_harness": str(n.get("target_harness") or "")[:80],
                    "reason": str(n.get("reason") or "")[:160],
                }
                for n in neg_p[:20]
            ],
            "audit": audit_res,
        }
    except Exception as e:
        return {
            "exists": True, "open_count": None, "titles": [],
            "all_proposals": [], "negative_entries": [],
            "audit": {"items": [], "summary": {}}, "error": str(e)[:80],
        }


def _run_history(kb: Path, limit: int = 10) -> List[Dict[str, Any]]:
    idx = dream_store.load_history_index(kb, readonly=True)
    runs = idx.get("runs", []) if isinstance(idx, dict) else []
    ledger_by_id: Dict[str, Dict[str, Any]] = {}
    ledger_list: List[Dict[str, Any]] = []
    try:
        ledger_list = dream_store.read_runs(kb, limit=max(limit * 2, 20), readonly=True)
        for lr in ledger_list:
            rid = lr.get("run_id")
            if isinstance(rid, str) and rid and rid not in ledger_by_id:
                ledger_by_id[rid] = lr
    except Exception:
        pass
    out: List[Dict[str, Any]] = []
    seen_ids = {str(r.get("run_id")) for r in runs if isinstance(r, dict) and isinstance(r.get("run_id"), str) and r.get("run_id")}
    led_keys = ("status", "duration_sec", "stage_sec", "usage", "rolled_back", "analyzer", "organizer", "compiler")
    for r in runs[-limit:][::-1]:
        rid = r.get("run_id")
        led = ledger_by_id.get(rid) if isinstance(rid, str) else None
        added, mod, deleted, viol = (r.get(k) or [] for k in ("added", "modified", "deleted", "violations"))
        entry: Dict[str, Any] = {
            "run_id": rid, "created_at": r.get("created_at"), "undone": r.get("undone"),
            "added": len(added), "modified": len(mod), "deleted": len(deleted), "violations": len(viol), "salvaged": r.get("salvaged_count"),
            "files": {"added": [str(x) for x in added][:30], "modified": [str(x) for x in mod][:30], "deleted": [str(x) for x in deleted][:30], "violations": [str(x) for x in viol][:10]},
        }
        if led:
            entry.update({k: led[k] for k in led_keys if k in led})
        out.append(entry)
    for lr in ledger_list:
        rid = lr.get("run_id")
        if isinstance(rid, str) and rid:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
        row: Dict[str, Any] = {
            "run_id": rid, "created_at": lr.get("timestamp"), "undone": bool(lr.get("rolled_back")),
            "status": lr.get("status"), "duration_sec": lr.get("duration_sec"), "stage_sec": lr.get("stage_sec"),
            "usage": lr.get("usage"), "rolled_back": bool(lr.get("rolled_back")),
            "added": 0, "modified": 0, "deleted": 0, "violations": 0, "salvaged": 0,
            "files": {"added": [], "modified": [], "deleted": [], "violations": []},
        }
        row.update({k: lr[k] for k in ("analyzer", "organizer", "compiler") if k in lr})
        out.append(row)
    out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return out[:limit]


def _index_entry_lengths(kb: Path) -> Dict[str, Any]:
    idx = kb / "_index.md"
    if not idx.is_file():
        return {"exists": False}
    total = over = longest = 0
    for _, line in iter_non_fence_lines(idx.read_text(encoding="utf-8", errors="replace")):
        s = line.lstrip()
        if s.startswith("- [["):
            total += 1
            n = len(s[2:].encode("utf-8"))
            longest = max(longest, n)
            over += n > 200
    return {"exists": True, "entries": total, "over_200_bytes": over, "longest_bytes": longest, "bytes": idx.stat().st_size}


_GRAPH_HEALTH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _graph_health(root: Path, *, use_cache: bool = False) -> Dict[str, Any]:
    key = str(root.resolve()) if root.exists() else str(root)
    now_m = time.monotonic()
    if use_cache and key in _GRAPH_HEALTH_CACHE and (now_m - _GRAPH_HEALTH_CACHE[key][0]) < 30.0:
        return _GRAPH_HEALTH_CACHE[key][1]
    empty = {
        "stale_syntheses_count": 0, "stale_verifications_count": 0,
        "stale_after_count": 0, "unlinked_mentions_count": 0,
        "stale_syntheses": [], "stale_verifications": [], "stale_after_hits": [], "unlinked_mentions": [],
    }
    try:
        from validate import graph_health_summary
        res = graph_health_summary(root, include_mentions=True, drift_days=7)
    except Exception:
        res = empty
    _GRAPH_HEALTH_CACHE[key] = (now_m, res)
    return res


def _unpack_norm_vec(blob: bytes, dim: int) -> Optional[Tuple[float, ...]]:
    if not blob or dim <= 0 or len(blob) != dim * 4:
        return None
    if sys.byteorder == "little":
        arr = array("f")
        arr.frombytes(blob)
        return tuple(arr)
    return struct.unpack(f"<{dim}f", blob)


def _hygiene_summary(root: Path, *, max_age_days: int = 30, sim_threshold: float = 0.88) -> Dict[str, Any]:
    """Read-only scan for cold orphan notes and high-similarity vector pairs."""
    empty: Dict[str, Any] = {
        "cold_orphans": [], "cold_orphans_count": 0,
        "similar_pairs": [], "similar_pairs_count": 0,
    }
    db_file = root / ".dream" / "brain.db"
    if not db_file.is_file():
        return empty

    act = dream_store.load_activity(root, readonly=True) or {}
    act_nodes = act.get("nodes") if isinstance(act, dict) and isinstance(act.get("nodes"), dict) else {}

    uri = f"file:{urllib.parse.quote(str(db_file.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return empty

    cold_orphans: List[Dict[str, Any]] = []
    similar_pairs: List[Dict[str, Any]] = []
    try:
        in_deg: Dict[int, int] = {
            int(dst_id): int(cnt)
            for dst_id, cnt in conn.execute(
                "SELECT dst_id, COUNT(*) FROM edges WHERE kind NOT IN ('backlink', 'moved_to') GROUP BY dst_id"
            ).fetchall()
        }
        now_ns = time.time_ns()
        cutoff_ns = max_age_days * 86400 * 1_000_000_000
        node_rows = conn.execute(
            "SELECT id, slug, rel, mtime_ns FROM nodes WHERE is_stub = 0 AND tree_branch != 'meta' ORDER BY mtime_ns ASC"
        ).fetchall()
        for nid, slug, rel, mtime_ns in node_rows:
            mns = int(mtime_ns or 0)
            if mns <= 0 or (now_ns - mns) < cutoff_ns:
                continue
            if in_deg.get(int(nid), 0) > 0:
                continue
            act_entry = act_nodes.get(str(slug))
            if isinstance(act_entry, dict) and float(act_entry.get("score") or act_entry.get("count") or 0) > 0:
                continue
            if act_entry and not isinstance(act_entry, dict):
                continue
            cold_orphans.append({
                "slug": str(slug),
                "rel": str(rel),
                "age_days": int((now_ns - mns) // (86400 * 1_000_000_000)),
            })

        sup_pairs: Set[Tuple[int, int]] = set()
        for src_id, dst_id in conn.execute(
            "SELECT src_id, dst_id FROM edges WHERE kind IN ('supersedes', 'superseded_by')"
        ).fetchall():
            sup_pairs.add((int(src_id), int(dst_id)))
            sup_pairs.add((int(dst_id), int(src_id)))

        try:
            vec_rows = conn.execute(
                "SELECT n.id, n.slug, v.dim, v.vec FROM node_vectors v "
                "JOIN nodes n ON n.id = v.node_id WHERE n.is_stub = 0 ORDER BY n.id LIMIT 401"
            ).fetchall()
        except sqlite3.Error:
            vec_rows = []

        if 2 <= len(vec_rows) <= 400:
            items_v: List[Tuple[int, str, Any]] = []
            dim0: Optional[int] = None
            for nid, slug, dim, blob in vec_rows:
                d_i = int(dim or 0)
                if dim0 is None and d_i > 0:
                    dim0 = d_i
                if d_i <= 0 or d_i != dim0:
                    continue
                vec = _unpack_norm_vec(bytes(blob), d_i)
                if vec is not None:
                    items_v.append((int(nid), str(slug), vec))
            n_v = len(items_v)
            if n_v >= 2:
                try:
                    import numpy as np  # type: ignore

                    mat = np.asarray([it[2] for it in items_v], dtype=np.float32)
                    sim_m = mat @ mat.T
                    for i in range(n_v):
                        nid_i, slug_i, _ = items_v[i]
                        for j in range(i + 1, n_v):
                            nid_j, slug_j, _ = items_v[j]
                            if (nid_i, nid_j) in sup_pairs:
                                continue
                            cos = float(sim_m[i, j])
                            if cos >= sim_threshold:
                                similar_pairs.append({"slug_a": slug_i, "slug_b": slug_j, "similarity": round(cos, 4)})
                except ImportError:
                    for i in range(n_v):
                        nid_i, slug_i, vi = items_v[i]
                        for j in range(i + 1, n_v):
                            nid_j, slug_j, vj = items_v[j]
                            if (nid_i, nid_j) in sup_pairs:
                                continue
                            cos = sum(a * b for a, b in zip(vi, vj))
                            if cos >= sim_threshold:
                                similar_pairs.append({"slug_a": slug_i, "slug_b": slug_j, "similarity": round(cos, 4)})
                similar_pairs.sort(key=lambda x: -x["similarity"])
    except sqlite3.Error:
        pass
    finally:
        conn.close()

    return {
        "cold_orphans": cold_orphans[:20],
        "cold_orphans_count": len(cold_orphans),
        "similar_pairs": similar_pairs[:15],
        "similar_pairs_count": len(similar_pairs),
    }


def _parse_launchd_output(out: str) -> Dict[str, Any]:
    if not out:
        return {"loaded": False}
    if out.startswith("{") and ('" = "' in out or '" = ' in out[:200]):
        m_pid = re.search(r'"PID"\s*=\s*(\d+)', out)
        m_exit = re.search(r'"LastExitStatus"\s*=\s*(-?\d+)', out)
        return {"loaded": True, "pid": int(m_pid.group(1)) if m_pid else None, "last_exit": int(m_exit.group(1)) if m_exit else None}
    try:
        d = json.loads(out)
        if isinstance(d, dict):
            return {"loaded": True, "pid": d.get("PID"), "last_exit": d.get("LastExitStatus")}
    except Exception:
        pass
    parts = out.splitlines()[0].split("\t")
    return {"loaded": True, "pid": parts[0] if parts and parts[0] != "-" else None, "last_exit": parts[1] if len(parts) > 1 else None}


def _launchd_state(use_cache: bool = False) -> Dict[str, Any]:
    now = time.monotonic()
    if use_cache and _LAUNCHD_CACHE["val"] is not None and (now - _LAUNCHD_CACHE["ts"]) < _LAUNCHD_TTL_SEC:
        return dict(_LAUNCHD_CACHE["val"])
    try:
        r = subprocess.run(["launchctl", "list", "com.agent-dream.always-on"], capture_output=True, text=True, timeout=5)
        res = {"loaded": False} if r.returncode != 0 else _parse_launchd_output(r.stdout.strip())
    except Exception as e:
        res = {"loaded": None, "error": str(e)[:60]}
    if use_cache:
        _LAUNCHD_CACHE["ts"], _LAUNCHD_CACHE["val"] = now, dict(res)
    return res


def _next_run_minutes() -> int:
    now = _dt.datetime.now()
    nxt = now.replace(hour=3, minute=30, second=0, microsecond=0)
    if nxt <= now:
        nxt += _dt.timedelta(days=1)
    return round((nxt - now).total_seconds() / 60)


def _lock_held(kb: Path) -> bool:
    for name in (".run.lock", ".lock", "lock"):
        ldir = kb / ".dream" / name
        if not ldir.is_dir():
            continue
        pid_file = ldir / "pid"
        if not pid_file.is_file():
            return True
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return True
        if pid_alive(pid):
            return True
    return False


def _last_productive(kb: Path, last: Optional[Dict[str, Any]] = None, runs: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    cur = (dream_store.load_status(kb, readonly=True) if last is None else last) or {}
    if (cur.get("analyzed_ok") or 0) > 0:
        return None
    hist = _run_history(kb, limit=20) if runs is None else runs
    ls = cur.get("last_success")
    if isinstance(ls, dict) and ls.get("timestamp"):
        out = {
            "run_id": ls.get("run_id"), "created_at": ls.get("timestamp"), "status": ls.get("status"),
            "message": ls.get("message"), "analyzed_ok": ls.get("analyzed_ok"), "validated_files": ls.get("validated_files"),
            "duration_sec": ls.get("duration_sec"), "usage": ls.get("usage"), "source": "last_success",
        }
        rid = ls.get("run_id")
        if rid:
            for r in hist:
                if r.get("run_id") == rid and not r.get("undone"):
                    out["added"], out["modified"] = r.get("added"), r.get("modified")
                    break
        return out
    for r in hist:
        if not r.get("undone") and (r.get("added") or r.get("modified")):
            return {"run_id": r.get("run_id"), "created_at": r.get("created_at"), "added": r.get("added"), "modified": r.get("modified"), "source": "history"}
    return None


def _distill_config(kb: Path) -> Dict[str, Any]:
    g = parse_env_file(kb / ".dream" / "always-on.env", env={}).get
    dr = g("DREAM_RUNNER") or "auto"
    ar, orr = g("ANALYZER_RUNNER") or dr, g("ORGANIZER_RUNNER") or dr
    dm = (g("DREAM_DISTILL_MODE") or "compiler").strip().lower()
    return {
        "distill_mode": dm if dm in _VALID_DISTILL_MODE else "legacy",
        "default_runner": dr,
        "analyzer": {"runner": ar, "model": g("ANALYZER_MODEL") or "", "explicit": g("ANALYZER_RUNNER") or ""},
        "organizer": {"runner": orr, "model": g("ORGANIZER_MODEL") or "", "explicit": g("ORGANIZER_RUNNER") or ""},
        "http_url": g("DREAM_HTTP_URL") if (ar == "http" or orr == "http") else None,
        "raw_http_url": g("DREAM_HTTP_URL") or "",
        "concurrency": g("ANALYZER_CONCURRENCY") or "1",
        "budget_usd": {"analyzer": g("ANALYZER_MAX_BUDGET_USD") or "0", "organizer": g("ORGANIZER_MAX_BUDGET_USD") or "0"},
        "min_hours": g("MIN_HOURS") or "20",
        "min_idle": g("MIN_IDLE_MINUTES") or "30",
    }


def _compiler_summary(kb: Path, cfg: Dict[str, Any], last: Dict[str, Any], runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    import dream_compiler

    qinv = dream_compiler.list_quarantine(kb, limit=20)
    recent_applied, recent_quarantined, seen_any = 0, 0, False
    for r in runs:
        cs = r.get("compiler")
        if isinstance(cs, dict):
            seen_any = True
            recent_applied += int(cs.get("applied") or 0)
            recent_quarantined += int(cs.get("quarantined") or 0)
    last_cs = last.get("compiler") if isinstance(last.get("compiler"), dict) else None
    if not seen_any and last_cs is not None:
        recent_applied = int(last_cs.get("applied") or 0)
        recent_quarantined = int(last_cs.get("quarantined") or 0)
    total_recent = recent_applied + recent_quarantined
    return {
        "mode": cfg.get("distill_mode") or "legacy",
        "quarantine": qinv,
        "reason_labels": dream_compiler.REASON_LABELS,
        "recent_applied": recent_applied,
        "recent_quarantined": recent_quarantined,
        "pass_rate": round(recent_applied * 100.0 / total_recent, 1) if total_recent > 0 else None,
        "last_compiler": last_cs,
        "last_compiler_detail": last.get("compiler_detail") if isinstance(last.get("compiler_detail"), dict) else None,
    }


def _is_safe_env_value(val: str) -> bool:
    return val == val.strip() and all(
        c not in _FORBIDDEN_ENV_CHARS and ord(c) >= 32 and not (0x7F <= ord(c) <= 0x9F) and (not c.isspace() or c == " ")
        for c in val
    )


def write_config(kb: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """白名单写回 always-on.env 的 := 默认值（0o600 原子写 + 0o600 备份留 5 份）。"""
    env = kb / ".dream" / "always-on.env"
    if not env.is_file():
        return {"changed": [], "skipped": list(patch), "error": "env file missing"}
    raw_text = env.read_text(encoding="utf-8")
    lines = [ln.rstrip("\r") for ln in raw_text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    changed: List[str] = []
    skipped: List[str] = []
    for key, val in patch.items():
        if (
            key not in CONFIG_EDITABLE
            or not isinstance(val, str)
            or not _is_safe_env_value(val)
            or (key == "DREAM_DISTILL_MODE" and val not in _VALID_DISTILL_MODE)
            or (key.endswith("_RUNNER") and val != "" and val not in _VALID_RUNNER)
            or (key in _INT_KEYS and not re.fullmatch(r"[0-9]+", val))
            or (key in _FLOAT_KEYS and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", val))
            or (key == "DREAM_HTTP_URL" and val != "" and not re.fullmatch(r"https?://[^\s]+", val))
            or (key == "DREAM_HTTP_KEY" and any(c.isspace() for c in val))
        ):
            skipped.append(key)
            continue
        pat = re.compile(r'^(\s*:\s*"\$\{' + re.escape(key) + r':=)(\$\{\w+\}|[^}]*)(\}")')
        for i, ln in enumerate(lines):
            m = pat.match(ln)
            if m:
                lines[i] = m.group(1) + val + m.group(3)
                break
        else:
            lines.append(f': "${{{key}:={val}}}"')
        changed.append(key)
    if not changed:
        return {"changed": [], "skipped": skipped, "backup": None}
    bak = env.with_name(f"always-on.env.bak-{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}")
    atomic_write_text(bak, raw_text, mode=0o600)
    for old in sorted(env.parent.glob("always-on.env.bak-*"))[:-5]:
        try:
            old.unlink()
        except OSError:
            pass
    atomic_write_text(env, "\n".join(lines) + "\n", mode=0o600)
    return {"changed": changed, "skipped": skipped, "backup": str(bak)}


def gateway_models(url: str, timeout: float = 3.0) -> List[str]:
    base = url.rsplit("/v1/", 1)[0] if "/v1/" in url else url.rstrip("/")
    try:
        import urllib.request

        with urllib.request.urlopen(base + "/v1/models", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", errors="replace"))
        return sorted(m.get("id") for m in d.get("data", []) if m.get("id"))
    except Exception:
        return []


def notes_of(kb: Path, project: str, limit: int = 200) -> List[Dict[str, str]]:
    idx = kb / "_index.md"
    if not project or "/" in project or project.startswith(".") or not idx.is_file():
        return []
    out: List[Dict[str, str]] = []
    in_sec = False
    for _, line in iter_non_fence_lines(idx.read_text(encoding="utf-8", errors="replace")):
        if line.startswith("## "):
            core = re.sub(r"[（(].*$", "", line[3:].strip()).strip().rstrip("/")
            parts = re.split(r"[:：]", core, maxsplit=1)
            name = parts[1].strip() if len(parts) == 2 else core
            in_sec = name == project or core == project
        elif in_sec and line.lstrip().startswith("- [["):
            m = re.match(r"-\s*\[\[([^\]]+)\]\]\s*(?:—|-|–)?\s*(.*)", line.lstrip())
            if m:
                out.append({"slug": m.group(1).strip(), "one_liner": m.group(2).strip()[:160]})
            if len(out) >= limit:
                break
    return out


def graph_data(kb: Path) -> Dict[str, Any]:
    """Read-only 2D brain graph payload from brain.db (never mutates KB if DB missing)."""
    kb_root = Path(kb).expanduser()
    empty = {"nodes": [], "edges": [], "branches": [], "stats": {"living": 0, "edges": 0, "hebbian_nodes": 0, "drift_nodes": 0}}
    try:
        import dream_brain
        g = dream_brain.load_graph_from_sqlite(kb_root, include_postings=False)
        if not isinstance(g, dict) or not g.get("nodes"):
            return empty
        act = dream_brain.load_activity(kb_root, readonly=True)
        act_nodes = act.get("nodes") if isinstance(act, dict) and isinstance(act.get("nodes"), dict) else {}
    except Exception:
        return empty

    gh = _graph_health(kb_root, use_cache=True)
    drift_rels = {str(x.get("rel") or "") for x in (gh.get("stale_syntheses") or [])}
    sup_set = set(g.get("superseded") or [])

    raw_nodes: Dict[str, Dict[str, Any]] = g.get("nodes") or {}
    living_slugs = {s for s, nd in raw_nodes.items() if isinstance(nd, dict) and not nd.get("is_stub")}
    adj: Dict[str, List[Dict[str, Any]]] = g.get("adj") or {}

    edge_map: Dict[Tuple[str, str, str], float] = {}
    deg_cnt: Dict[str, int] = {s: 0 for s in living_slugs}
    for src, outs in adj.items():
        if src not in living_slugs or not isinstance(outs, list):
            continue
        for e in outs:
            if not isinstance(e, dict):
                continue
            dst = str(e.get("to") or "")
            if dst not in living_slugs or dst == src:
                continue
            raw_k = str(e.get("kind") or "")
            if raw_k == "backlink" or raw_k == "moved_to":
                continue
            if raw_k.startswith("wikilink"):
                kind = "wikilink"
            elif raw_k == "hebbian":
                kind = "hebbian"
            elif raw_k == "co_source":
                kind = "co_source"
            elif raw_k in ("supersedes", "superseded_by"):
                kind = "supersedes"
            else:
                continue
            a, b = (src, dst) if src < dst else (dst, src)
            w = float(e.get("w") or 0.3)
            key = (a, b, kind)
            if w > edge_map.get(key, -1.0):
                edge_map[key] = w

    edges: List[Dict[str, Any]] = []
    for (a, b, kind), w in sorted(edge_map.items(), key=lambda kv: (-kv[1], kv[0])):
        edges.append({"src": a, "dst": b, "kind": kind, "w": round(w, 3)})
        if kind in ("wikilink", "hebbian", "supersedes"):
            deg_cnt[a] = deg_cnt.get(a, 0) + 1
            deg_cnt[b] = deg_cnt.get(b, 0) + 1

    nodes: List[Dict[str, Any]] = []
    branches_set: set = set()
    hebbian_n = 0
    drift_n = 0
    for s in sorted(living_slugs):
        nd = raw_nodes[s]
        rel = str(nd.get("rel") or "")
        br = str(nd.get("tree_branch") or "other")
        branches_set.add(br)
        hb_info = act_nodes.get(s) if isinstance(act_nodes.get(s), dict) else {}
        hb = int(hb_info.get("count") or 0)
        if hb > 0:
            hebbian_n += 1
        is_drift = rel in drift_rels
        if is_drift:
            drift_n += 1
        nodes.append({
            "id": s,
            "rel": rel,
            "branch": br,
            "type": str(nd.get("type") or "note"),
            "confidence": str(nd.get("confidence") or "medium"),
            "valid_from": str(nd.get("valid_from") or ""),
            "desc": str(nd.get("description") or "")[:140],
            "deg": deg_cnt.get(s, 0),
            "hebbian": hb,
            "drift": is_drift,
            "superseded": s in sup_set,
        })
    nodes.sort(key=lambda x: (-x["deg"], -x["hebbian"], x["id"]))
    return {
        "nodes": nodes,
        "edges": edges,
        "branches": sorted(branches_set),
        "stats": {"living": len(nodes), "edges": len(edges), "hebbian_nodes": hebbian_n, "drift_nodes": drift_n},
    }


def note_content(kb: Path, slug_or_rel: str, max_chars: int = 65536) -> Optional[Dict[str, Any]]:
    """Read-only sandboxed Markdown note loader for the dashboard graph reader drawer."""
    raw = (slug_or_rel or "").strip()
    if not raw or len(raw) > 240 or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return None
    if any(p in ("..", ".") or p.startswith(".") or p.lower() == ".dream" for p in Path(raw).parts):
        return None
    kb_root = Path(kb).expanduser().resolve()
    if not kb_root.is_dir():
        return None

    target: Optional[Path] = None
    cand = (kb_root / raw).resolve()
    if cand.is_file() and cand.suffix.lower() == ".md" and is_within(cand, kb_root):
        target = cand
    else:
        want = raw[:-3] if raw.endswith(".md") else raw
        for p in collect_md_files(kb_root, include_index=False):
            if p.stem == want or p.relative_to(kb_root).as_posix() == raw:
                rp = p.resolve()
                if is_within(rp, kb_root):
                    target = rp
                    break
    if target is None:
        return None
    rel = target.relative_to(kb_root).as_posix()
    if any(seg.startswith(".") or seg.lower() == ".dream" for seg in Path(rel).parts):
        return None
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return {
        "slug": target.stem,
        "rel": rel,
        "size": len(text.encode("utf-8")),
        "truncated": len(text) > max_chars,
        "content": text[:max_chars],
    }


def collect(kb_dir: Optional[Path] = None, *, _cache_launchd: bool = False) -> Dict[str, Any]:
    kb = Path(kb_dir).expanduser() if kb_dir else resolve_kb_dir()
    last = dream_store.load_status(kb, readonly=True) or {}
    pending = dream_store.load_pending(kb, readonly=True) or []
    state = dream_store.load_state(kb, readonly=True) or {}

    status = str(last.get("status") or "")
    breaker_open = bool(last.get("circuit_open"))
    consecutive = int(last.get("consecutive_failures") or 0)
    last_age = _iso_age_minutes(last.get("timestamp"))

    if breaker_open:
        light, label = "red", "熔断"
    elif status in ("success", "partial_success") or status.startswith("idle_"):
        light, label = ("yellow", "超 36h 未运行") if (last_age is not None and last_age > 2160) else ("green", "健康")
    elif status in _FAIL_STATUSES:
        light, label = ("yellow" if consecutive < 3 else "red"), f"最近失败({status})"
    else:
        light, label = "gray", "无记录"

    notes_total, projects = _scan_kb_notes(kb)
    all_runs = _run_history(kb, limit=20)
    cfg = _distill_config(kb)
    return {
        "generated_at": now_iso(),
        "kb_dir": str(kb),
        "health": {
            "light": light, "label": label, "status": status, "last_run": last.get("timestamp"),
            "last_run_age_min": last_age, "consecutive_failures": consecutive, "circuit_open": breaker_open,
        },
        "last_run": {k: last.get(k) for k in ("status", "message", "analyzed_ok", "analyzed_fail", "validated_files", "sim_open", "log_file", "duration_sec", "usage", "compiler", "compiler_detail")},
        "last_success": last.get("last_success") if isinstance(last.get("last_success"), dict) else None,
        "last_productive": _last_productive(kb, last=last, runs=all_runs),
        "queue": {"pending": len(pending) if isinstance(pending, list) else None, "lock_held": _lock_held(kb)},
        "scheduler": {**_launchd_state(use_cache=_cache_launchd), "next_run_in_min": _next_run_minutes(), "trigger": "daily 03:30"},
        "kb": {
            "notes_total": notes_total, "projects": projects, "index": _index_entry_lengths(kb),
            "sessions_tracked": len(state.get("sessions", {})) if isinstance(state, dict) else None,
            "graph_health": _graph_health(kb, use_cache=_cache_launchd),
            "hygiene": _hygiene_summary(kb),
        },
        "recall_telemetry": dream_store.summarize_recall_telemetry(kb, days=7, readonly=True),
        "sim": _sim_open(kb),
        "compiler": _compiler_summary(kb, cfg, last, all_runs),
        "config": cfg,
        "runs": all_runs[:10],
    }


def emit_json(kb: Optional[Path]) -> int:
    print(json.dumps(collect(kb), ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# 出口 2：HTTP
# ---------------------------------------------------------------------------

HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>dream</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark;--bg:#1b1b1d;--panel:#242427;--panel-2:#2c2c30;--panel-3:#333338;--fg:#f2f2f4;--fg-2:#c8c8cc;--muted:#8a8a92;--line:#2e2e33;--line-2:#404046;--accent:#5bb8a0;--accent-2:#3d8f7a;--green:#4cc38a;--green-soft:rgba(76,195,138,.14);--yellow:#e0a72e;--yellow-soft:rgba(224,167,46,.14);--red:#e5635a;--red-soft:rgba(229,99,90,.14);--gray:#6e6e76;--gray-soft:rgba(110,110,118,.18);--blue:#7c9cf5}
*{box-sizing:border-box;-webkit-font-smoothing:antialiased}html,body{height:100%;margin:0}body{background:var(--bg);color:var(--fg);font:13px/1.5 -apple-system,"PingFang SC","Helvetica Neue",sans-serif;user-select:none;display:flex;flex-direction:column}::selection{background:var(--accent-2);color:#fff}.mono,kbd{font-family:ui-monospace,Menlo,monospace;font-size:12px;user-select:text}kbd{background:var(--panel-3);border-radius:5px;padding:1px 6px}
header{height:52px;display:flex;align-items:center;padding:0 16px;gap:10px;border-bottom:1px solid var(--line);background:var(--bg);position:sticky;top:0;z-index:5}.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:15px;white-space:nowrap;flex-shrink:0}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--gray);box-shadow:0 0 0 3px var(--gray-soft)}.dot.green{background:var(--green);box-shadow:0 0 0 3px var(--green-soft)}.dot.yellow{background:var(--yellow);box-shadow:0 0 0 3px var(--yellow-soft)}.dot.red{background:var(--red);box-shadow:0 0 0 3px var(--red-soft)}
nav{display:flex;gap:3px;margin-left:6px;overflow-x:auto;scrollbar-width:none;min-width:0}nav::-webkit-scrollbar{display:none}.nav{padding:6px 10px;border-radius:8px;cursor:pointer;color:var(--muted);font-size:13px;font-weight:500;display:flex;align-items:center;gap:6px;white-space:nowrap;flex-shrink:0}.nav:hover{color:var(--fg-2);background:var(--panel)}.nav.on{color:var(--fg);background:var(--panel-3)}.nav svg,.tools .ic svg{width:14px;height:14px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex-shrink:0}.tools .ic svg{width:15px;height:15px}.nav .badge{font-size:10px;font-weight:700;padding:1px 6px;border-radius:10px;background:var(--yellow-soft);color:var(--yellow)}.nav .badge.zero{background:var(--green-soft);color:var(--green)}.tools{margin-left:auto;display:flex;gap:6px;align-items:center;color:var(--muted);font-size:12px;white-space:nowrap;flex-shrink:0}.tools .ic{width:28px;height:28px;border-radius:7px;display:flex;align-items:center;justify-content:center;cursor:pointer}.tools .ic:hover{background:var(--panel-2);color:var(--fg)}@media(max-width:980px){#sub{display:none}}
main{flex:1;overflow:auto;padding:18px 18px 40px}h2{font-size:12px;font-weight:600;color:var(--muted);margin:22px 0 10px 2px;display:flex;align-items:center;gap:8px}h2 .r{margin-left:auto;font-weight:400;font-size:11px}.section{display:none}.section.on{display:block}.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:inset 0 1px 0 rgba(255,255,255,.025)}.card .hd{display:flex;align-items:center;gap:10px;padding:13px 16px 0}.card .hd .t{font-weight:600;font-size:13px}.card .hd .sub{color:var(--muted);font-size:11px}.card .hd .r{margin-left:auto;display:flex;gap:8px;align-items:center;color:var(--muted);font-size:11px}.card .bd{padding:12px 16px 14px}.card .ft{border-top:1px solid var(--line);padding:9px 16px;display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:11px}
.big{font-size:34px;font-weight:800;letter-spacing:-.035em;line-height:1;font-variant-numeric:tabular-nums}.big small{font-size:13px;font-weight:500;color:var(--muted);margin-left:4px;letter-spacing:0}.lbl{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;font-weight:600}.bar{height:5px;background:var(--panel-3);border-radius:3px;overflow:hidden}.bar>i{display:block;height:100%;background:var(--accent);border-radius:3px}.pill{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:20px;font-size:11px;font-weight:600;background:var(--gray-soft);color:var(--muted)}.pill.green{background:var(--green-soft);color:var(--green)}.pill.red{background:var(--red-soft);color:var(--red)}.pill.yellow{background:var(--yellow-soft);color:var(--yellow)}.pill.blue{background:rgba(124,156,245,.14);color:var(--blue)}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.kpi{padding:14px 16px 13px;transition:background .12s,transform .12s}.kpi:hover{background:var(--panel-2);transform:translateY(-1px)}.kpi .lbl{display:flex;align-items:center;gap:7px;margin-bottom:9px}.kpi .big{margin-bottom:7px;font-size:36px}.kpi .s{color:var(--muted);font-size:12px}.kpi.dim .big{color:var(--muted)}.run .bd{display:grid;grid-template-columns:1fr auto;gap:16px;align-items:center}.run .st{font-weight:600;font-size:14px;display:flex;align-items:center;gap:8px;margin-bottom:4px}.run .msg{color:var(--muted);font-size:12px}.run .m{display:flex;gap:22px}.run .m .n{font-size:26px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1}.run .m .l{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;margin-top:4px;font-weight:600}
.grid3{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px;align-items:start}.proj{padding:14px 16px;cursor:pointer;transition:border-color .12s,transform .12s}.proj:hover{border-color:var(--line-2);transform:translateY(-1px);background:var(--panel-2)}.proj.on{border-color:var(--accent-2)}.proj .chev{margin-left:auto;color:var(--muted);font-size:11px;transition:transform .15s;flex-shrink:0}.proj.open .chev{transform:rotate(90deg)}.proj .body{display:none;margin-top:12px;padding-top:10px;border-top:1px solid var(--line);max-height:240px;overflow:auto}.proj.open .body{display:block}.proj .name{display:flex;align-items:center;gap:9px;font-weight:600;font-size:13px;margin-bottom:11px;min-width:0}.proj .name .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}.proj .name .ic{width:26px;height:26px;border-radius:7px;background:var(--panel-3);display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:800;color:var(--accent)}.proj .name .r{flex-shrink:0;margin-left:auto;color:var(--muted);font-weight:400;font-size:11px}.proj .big{font-size:30px}.proj .bar{margin-top:10px}
.seg{display:inline-flex;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:2px;gap:2px}.seg span{padding:4px 11px;border-radius:6px;font-size:12px;color:var(--muted);cursor:pointer;font-weight:500}.seg span.on{background:var(--panel-3);color:var(--fg)}.seg span:hover:not(.on){color:var(--fg-2)}.runrow{cursor:pointer}.runrow .chev{display:inline-block;color:var(--muted);font-size:10px;transition:transform .15s;margin-right:6px}.runrow.open .chev{transform:rotate(90deg)}.rundetail td{background:var(--bg);padding:10px 15px 12px 38px;font-size:12px;color:var(--muted)}.rundetail .f,.proj .body .f{display:inline-block;margin:2px 8px 2px 0;font-family:ui-monospace,Menlo,monospace;font-size:11px;color:var(--fg-2);line-height:1.6}.proj .body .f{display:block;margin:1px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.rundetail .f.add{color:var(--green)}.rundetail .f.del{color:var(--red)}.rundetail .f.mod{color:var(--yellow)}
table{width:100%;border-collapse:separate;border-spacing:0;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}th,td{text-align:left;padding:10px 15px;border-bottom:1px solid var(--line);font-size:13px}th{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.07em}tr:last-child td{border-bottom:0}tr:hover td{background:var(--panel-2)}.num{font-variant-numeric:tabular-nums;text-align:right}.rowlist{display:flex;flex-direction:column;gap:8px}.rowitem{display:grid;grid-template-columns:auto 1fr auto;gap:14px;align-items:center;padding:11px 15px}.rowitem:hover{border-color:var(--line-2)}.rowitem .ic{width:32px;height:32px;border-radius:8px;background:var(--panel-3);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:12px;color:var(--accent)}.rowitem .t{font-weight:600;font-size:13px}.rowitem .s{color:var(--muted);font-size:11px;margin-top:2px}.rowitem .r{display:flex;gap:14px;align-items:center;color:var(--muted);font-size:12px}
.empty{color:var(--muted);padding:18px;text-align:center;font-size:12px}.note{padding:8px 4px;border-bottom:1px solid var(--line);font-size:12px;user-select:text;display:flex;gap:8px}.note:last-child{border-bottom:0}.note b{font-weight:600;color:var(--fg-2)}.note span{color:var(--muted);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cfg-sec{padding:14px 0;border-bottom:1px solid var(--line)}.cfg-sec:first-child{padding-top:4px}.cfg-sec:last-of-type{border-bottom:0;padding-bottom:6px}.cfg-sec.dim{opacity:.58;transition:opacity .18s}.cfg-sec-hd{font-size:11px;font-weight:600;color:var(--muted);letter-spacing:.04em;margin:0 0 11px;display:flex;align-items:center;gap:8px}.field{display:grid;grid-template-columns:112px 1fr;gap:12px;align-items:start;margin-bottom:10px}.field:last-child{margin-bottom:0}.field label{color:var(--fg-2);font-size:12px;font-weight:500;padding-top:8px;white-space:nowrap}.field-col{min-width:0}.ctrl-in{font:inherit;font-size:13px;height:36px;padding:0 12px;border:1px solid rgba(255,255,255,.10);border-radius:8px;background:#17171a;color:var(--fg);width:100%;user-select:text;transition:border-color .15s,background .15s,box-shadow .15s}.ctrl-in::placeholder{color:rgba(200,200,204,.32)}.ctrl-in:hover{border-color:rgba(255,255,255,.20);background:#1c1c20}.ctrl-in:focus{outline:none;border-color:var(--accent);background:#17171a;box-shadow:0 0 0 3px rgba(91,184,160,.18)}.input-row{display:flex;gap:8px;align-items:center}.input-row .btn{height:36px;padding:0 13px;font-size:12px;display:inline-flex;align-items:center;gap:5px;border-color:rgba(255,255,255,.10);background:var(--panel-2)}.input-row .btn:hover{border-color:rgba(255,255,255,.20);background:var(--panel-3)}
.num-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 16px}@media(max-width:600px){.num-grid{grid-template-columns:1fr}.field{grid-template-columns:1fr;gap:5px}.field label{padding-top:0}}.num-field{display:flex;flex-direction:column;gap:5px}.num-field label{color:var(--fg-2);font-size:12px;font-weight:500}.num-wrap{display:flex;align-items:center;height:36px;border:1px solid rgba(255,255,255,.10);border-radius:8px;background:#17171a;padding:0 10px 0 12px;transition:border-color .15s,background .15s,box-shadow .15s}.num-wrap:hover{border-color:rgba(255,255,255,.20);background:#1c1c20}.num-wrap:focus-within{border-color:var(--accent);background:#17171a;box-shadow:0 0 0 3px rgba(91,184,160,.18)}.num-wrap input{border:0;background:transparent;color:var(--fg);font:inherit;font-size:13px;font-variant-numeric:tabular-nums;width:100%;min-width:0;outline:none;user-select:text;-moz-appearance:textfield}.num-wrap input::-webkit-outer-spin-button,.num-wrap input::-webkit-inner-spin-button{-webkit-appearance:none;margin:0}.num-unit{color:var(--muted);font-size:11px;white-space:nowrap;flex-shrink:0;padding-left:8px;border-left:1px solid rgba(255,255,255,.07);margin-left:8px}
.csel{position:relative;width:100%}.csel select{display:none}.csel-btn{width:100%;height:36px;padding:0 34px 0 12px;border:1px solid rgba(255,255,255,.10);border-radius:8px;background:#17171a;color:var(--fg);font:inherit;font-size:13px;text-align:left;cursor:pointer;display:flex;align-items:center;justify-content:space-between;transition:border-color .15s,background .15s,box-shadow .15s;position:relative}.csel-btn:hover{border-color:rgba(255,255,255,.20);background:#1c1c20}.csel.open .csel-btn,.csel-btn:focus{outline:none;border-color:var(--accent);background:#17171a;box-shadow:0 0 0 3px rgba(91,184,160,.18)}.csel-val{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.csel-chev{position:absolute;right:11px;top:50%;transform:translateY(-50%);width:14px;height:14px;stroke:var(--muted);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;transition:transform .16s,stroke .16s;pointer-events:none}.csel.open .csel-chev{transform:translateY(-50%) rotate(180deg);stroke:var(--accent)}.csel-menu{display:none;position:absolute;left:0;right:0;top:calc(100% + 5px);z-index:40;background:#232328;border:1px solid rgba(255,255,255,.13);border-radius:10px;padding:4px;box-shadow:0 14px 36px rgba(0,0,0,.62),0 0 0 1px rgba(0,0,0,.35);max-height:240px;overflow:auto}.csel.open .csel-menu{display:block}.csel.up .csel-menu{top:auto;bottom:calc(100% + 5px)}.csel-opt{padding:7px 10px;border-radius:6px;cursor:pointer;font-size:13px;color:var(--fg-2);display:flex;align-items:center;justify-content:space-between;gap:10px;transition:background .1s,color .1s}.csel-opt:hover,.csel-opt.hi{background:rgba(255,255,255,.07);color:var(--fg)}.csel-opt.sel{background:rgba(91,184,160,.13);color:var(--fg);font-weight:500}.csel-opt .chk{color:var(--accent);font-size:12px;font-weight:700;opacity:0;flex-shrink:0}.csel-opt.sel .chk{opacity:1}
.btn{font:inherit;font-size:13px;padding:7px 15px;white-space:nowrap;flex-shrink:0;border-radius:8px;border:1px solid rgba(255,255,255,.10);background:var(--panel-2);cursor:pointer;color:var(--fg);font-weight:500;transition:background .12s,border-color .12s,opacity .12s}.btn:hover{background:var(--panel-3);border-color:rgba(255,255,255,.18)}.btn.primary{background:var(--accent);color:#0e1a16;border-color:var(--accent);font-weight:600}.btn.primary:hover{background:#69c4ac;border-color:#69c4ac}.btn.sm{font-size:11px;padding:4px 10px;border-radius:6px}.btn.danger{color:var(--red);border-color:rgba(229,99,90,.35)}.btn:disabled{opacity:.5;cursor:default}.hint{font-size:11px;color:var(--muted);margin-top:6px;line-height:1.5}.cfg-actions{display:flex;gap:10px;align-items:center;padding-top:14px;margin-top:6px;border-top:1px solid var(--line)}.toast{position:fixed;bottom:24px;right:24px;background:var(--panel-3);color:var(--fg);padding:10px 18px;border-radius:10px;font-size:12px;font-weight:500;opacity:0;transition:opacity .2s;pointer-events:none;border:1px solid var(--line-2);box-shadow:0 10px 30px rgba(0,0,0,.4)}.toast.on{opacity:1}
.qitem{padding:12px 14px;border-bottom:1px solid var(--line);user-select:text}.qitem:last-child{border-bottom:0}.qhead{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.qmeta{color:var(--muted);font-size:11px;margin-top:5px;line-height:1.6}.qreasons{margin:6px 0 0;padding-left:18px;color:var(--yellow);font-size:12px}.qactions{margin-left:auto;display:flex;gap:6px}.qdiff{margin-top:8px;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px 12px;font-family:ui-monospace,Menlo,monospace;font-size:11px;line-height:1.55;overflow:auto;max-height:260px;white-space:pre}.qdiff .add{color:var(--green)}.qdiff .del{color:var(--red)}.qdiff .hunk{color:var(--blue)}
.g-bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px}.g-bar .ctrl-in{width:210px;height:32px;font-size:12px}.g-bar select{height:32px;padding:0 10px;border:1px solid rgba(255,255,255,.10);border-radius:8px;background:#17171a;color:var(--fg);font:inherit;font-size:12px}.g-chip{padding:4px 10px;border-radius:7px;border:1px solid var(--line-2);background:var(--panel);color:var(--muted);font-size:11px;cursor:pointer;display:inline-flex;align-items:center;gap:5px;transition:all .12s}.g-chip.on{background:rgba(91,184,160,.15);border-color:var(--accent-2);color:var(--fg)}.g-chip:hover{color:var(--fg-2)}.g-wrap{display:grid;grid-template-columns:1fr 340px;gap:12px;height:calc(100vh - 168px);min-height:480px}@media(max-width:980px){.g-wrap{grid-template-columns:1fr;height:auto}.g-stage{height:460px}}.g-stage{position:relative;background:#141417;border:1px solid var(--line);border-radius:12px;overflow:hidden}.g-stage canvas{display:block;width:100%;height:100%;cursor:grab}.g-stage canvas.drag{cursor:grabbing}.g-hud{position:absolute;left:12px;bottom:10px;display:flex;gap:10px;flex-wrap:wrap;background:rgba(20,20,23,.84);backdrop-filter:blur(6px);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:11px;color:var(--muted);pointer-events:none}.g-leg{display:inline-flex;align-items:center;gap:5px}.g-leg i{display:inline-block;width:8px;height:8px;border-radius:50%}.g-drawer{background:var(--panel);border:1px solid var(--line);border-radius:12px;display:flex;flex-direction:column;overflow:hidden}.g-drawer .hd{padding:12px 14px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px}.g-drawer .bd{padding:12px 14px;overflow:auto;flex:1;user-select:text}.g-nbrs{display:flex;flex-wrap:wrap;gap:5px;margin:8px 0 12px}.g-nbr{padding:2px 8px;border-radius:6px;background:var(--panel-2);border:1px solid var(--line);font-size:11px;color:var(--fg-2);cursor:pointer;font-family:ui-monospace,Menlo,monospace}.g-nbr:hover{border-color:var(--accent-2);color:var(--fg)}.g-pre{margin:0;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,Menlo,monospace;font-size:11.5px;line-height:1.6;color:var(--fg-2);background:#17171a;border:1px solid var(--line);border-radius:8px;padding:10px 12px}
</style></head><body>
<header>
  <div class="brand"><span class="dot" id="light"></span>dream <span id="modePill" class="pill" style="font-size:10px"></span></div>
  <nav>
    <div class="nav on" data-s="overview"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>总览</div>
    <div class="nav" data-s="kb"><svg viewBox="0 0 24 24"><path d="M4 4h7v16H4zM13 4h7v7h-7zM13 13h7v7h-7z"/></svg>知识库</div>
    <div class="nav" data-s="graph"><svg viewBox="0 0 24 24"><circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="7" r="2.5"/><circle cx="12" cy="18" r="2.5"/><path d="M8.2 7.2l7.4-.4M7.4 8.1l3.4 7.7M16.7 9.1l-3.4 6.8"/></svg>脑图</div>
    <div class="nav" data-s="runs"><svg viewBox="0 0 24 24"><path d="M3 12h4l3-8 4 16 3-8h4"/></svg>运行历史</div>
    <div class="nav" data-s="compiler"><svg viewBox="0 0 24 24"><path d="M8 6l-6 6 6 6M16 6l6 6-6 6M14 4l-4 16"/></svg>编译器 <span id="qBadge" class="badge"></span></div>
    <div class="nav" data-s="sim"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>SIM 提案 <span id="simBadge" class="badge"></span></div>
    <div class="nav" data-s="config"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1"/></svg>蒸馏配置</div>
  </nav>
  <div class="tools"><span id="sub"></span><div class="ic" id="refresh" title="刷新"><svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.6-6.4M21 3v6h-6"/></svg></div></div>
</header>
<main>
  <div class="section on" id="s-overview"><div class="kpis" id="kpis"></div><h2>最近一次运行 <span class="r" id="runAge"></span></h2><div class="card run"><div class="bd" id="lastRun"></div></div><h2>知识库 <span class="r" id="kbTotal"></span></h2><div class="grid3" id="projects"></div></div>
  <div class="section" id="s-kb"><div class="kpis" id="kbCards"></div><h2>图谱质检健康度 <span class="r" id="kbLintSub"></span></h2><div class="card"><div class="bd" id="kbLintCard"></div><div class="ft"><span>深度扫描 <kbd>validate.py --audit --mode deep --mentions</kbd></span><span>严格漂移门禁 <kbd>--strict-drift</kbd></span></div></div><h2>在线召回遥测 (7d) <span class="r" id="kbTelSub"></span></h2><div class="card"><div class="bd" id="kbTelCard"></div></div><h2>知识库卫生（冷门孤立 &amp; 相似合并候选） <span class="r" id="kbHygSub"></span></h2><div class="card"><div class="bd" id="kbHygCard"></div></div><h2>项目</h2><div class="grid3" id="kbProjects"></div></div>
  <div class="section" id="s-graph">
    <div class="g-bar">
      <input class="ctrl-in" id="gSearch" placeholder="搜索节点 slug / 摘要…">
      <select id="gBranch"><option value="">全部分支</option></select>
      <span class="g-chip on" data-gk="wikilink">[[wikilink]]</span>
      <span class="g-chip on" data-gk="hebbian">赫布共激活</span>
      <span class="g-chip" data-gk="co_source">同源共现</span>
      <span class="g-chip" id="gOnlyFlag">仅漂移/军规</span>
      <button type="button" class="btn sm" id="gReset">重置视图</button>
      <span id="gStat" style="margin-left:auto;color:var(--muted);font-size:11px"></span>
    </div>
    <div class="g-wrap">
      <div class="g-stage"><canvas id="gCanvas"></canvas><div class="g-hud" id="gLegend"></div></div>
      <div class="g-drawer"><div class="hd"><span style="font-weight:600;font-size:13px" id="gTitle">节点详情</span><span class="r" style="margin-left:auto;font-size:11px;color:var(--muted)" id="gMeta">点击图谱节点阅读</span></div><div class="bd" id="gBody"><div class="empty">点击左侧任意节点查看关联与原文<br>滚轮缩放 · 拖拽画布或节点 · 悬停高亮邻居</div></div></div>
    </div>
  </div>
  <div class="section" id="s-runs">
    <h2 style="margin-top:0">运行历史 <span class="r">来自 history/index.json,违规自动回滚</span><span class="seg" style="margin-left:12px"><span class="on" data-v="table">表格</span><span data-v="cards">卡片</span></span></h2>
    <div id="runsTable"><table><thead><tr><th>run_id</th><th>状态</th><th class="num">+增</th><th class="num">~改</th><th class="num">−删</th><th class="num">违规</th><th class="num">打捞</th></tr></thead><tbody id="runs"></tbody></table></div>
    <div id="runsCards" class="grid3" style="display:none"></div>
  </div>
  <div class="section" id="s-compiler">
    <div class="kpis" id="compKpis"></div>
    <h2>隔离区待处理补丁 <span class="r" id="qSummary"></span></h2>
    <div class="card"><div class="hd"><div class="t">Compiler Quarantine</div><div class="sub">.dream/quarantine/*.json（已脱敏 · 0600）</div><div class="r" id="qHeadActions"></div></div>
      <div class="bd" id="qList" style="padding:0"></div>
      <div class="ft"><span>CLI 排查 <kbd>dream_gate.sh quarantine list</kbd></span><span>影子试跑 <kbd>dream_always_on.sh --preview-compiler</kbd></span><span>试放行不写盘,重放成功后自动移除隔离</span></div>
    </div>
  </div>
  <div class="section" id="s-sim">
    <div class="card"><div class="hd"><div class="t">SIM 提案账本</div><div class="sub">meta/sim-proposals.md</div><div class="r" id="simR"></div></div><div class="bd" id="simCard"></div>
      <div class="ft"><span>CLI 审批 <kbd>dream_gate.sh sim decide &lt;ID&gt; --status rejected --lesson "..."</kbd></span><span>非对称回滚：否决/回滚教训永久保留</span></div></div>
    <h2>负知识账本（不可回滚） <span class="r" id="simNegR"></span></h2>
    <div class="card"><div class="bd" id="simNegCard"></div>
      <div class="ft"><span>自动注入 Extractor/Analyzer Prompt</span><span>编译器拦截同根因重复提案 (duplicate_negative_sim)</span></div></div>
  </div>
  <div class="section" id="s-config">
    <div class="card" style="max-width:680px"><div class="hd"><div class="t">蒸馏配置</div><div class="sub">写回 always-on.env,自动备份 5 份</div></div>
      <div class="bd" id="cfgForm"></div>
      <div class="ft"><span>下班 launchd 自动用新值</span><span>立即生效 <kbd>dream_always_on.sh --force</kbd></span><span>影子预览 <kbd>dream_always_on.sh --preview-compiler</kbd></span></div>
    </div>
  </div>
</main>
<script>
const D = __DATA__, $ = id => document.getElementById(id);
const escHtml = s => String(s==null?'':s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ago = m => m==null ? '—' : m>=60 ? (m/60).toFixed(1)+'h 前' : Math.round(m)+'m 前';
const fmt = t => String(t||'').replace('T',' ').slice(5,16);
const safeLight = l => ['green','yellow','red','gray'].includes(l) ? l : 'gray';
const H=D.health, L=D.last_run, Q=D.queue, K=D.kb, I=K.index, LP=D.last_productive;
let COMP = D.compiler || {mode:'legacy', quarantine:{runs_count:0,total_items:0,reason_counts:{},runs:[]}, reason_labels:{}};
$('light').className = 'dot ' + safeLight(H.light);
const switchTab = name => {
  document.querySelectorAll('.nav,.section').forEach(x=>x.classList.remove('on'));
  const navEl = document.querySelector(`.nav[data-s="${name}"]`);
  if (navEl) navEl.classList.add('on');
  const secEl = $('s-'+name);
  if (secEl) secEl.classList.add('on');
  if (typeof onTabSwitch === 'function') onTabSwitch(name);
};
$('sub').textContent = '生成于 ' + fmt(D.generated_at) + ' · 下次 03:30 还有 ' + D.scheduler.next_run_in_min + ' 分钟';
$('refresh').onclick = () => location.reload();
document.querySelectorAll('.nav').forEach(n => n.onclick = () => switchTab(n.dataset.s));
const statusPill = st => {
  const m = {success:'green',partial_success:'yellow',idle_interval:'blue',idle_below_threshold:'blue',idle_empty_export:'blue',analyzer_failed:'red',organizer_failed:'red',validation_failed:'red',governance_failed:'red',model_unavailable:'red',error_no_runner:'red'};
  return `<span class="pill ${m[st]||''}">${escHtml(st||'—')}</span>`;
};
const kpiCard = (label, big, sub, dim) => `<div class="card kpi${dim?' dim':''}"><div class="lbl">${label}</div><div class="big">${big}</div><div class="s">${sub}</div></div>`;
const prodBig = (L.analyzed_ok||0) ? `${Number(L.analyzed_ok)}<small>份</small>` : (LP ? (LP.added!=null ? `+${Number(LP.added)}<small>笔记</small>` : `${Number(LP.analyzed_ok||0)}<small>份</small>`) : '0<small>份</small>');
const prodSub = (L.analyzed_ok||0) ? `${Number(L.validated_files||0)} 文件过闸${L.analyzed_fail?` · <span style="color:var(--red)">${Number(L.analyzed_fail)} 失败</span>`:''}` : (LP ? `上次产出 ${escHtml(fmt(LP.created_at))}${LP.modified!=null ? ` · ~${Number(LP.modified)}` : (LP.validated_files!=null ? ` · ${Number(LP.validated_files)} 过闸` : '')}` : '暂无产出');
$('kpis').innerHTML = [
  `<div class="card kpi" style="display:flex;flex-direction:column;justify-content:space-between"><div class="lbl"><span class="dot ${safeLight(H.light)}"></span>健康</div><div class="big" style="font-size:24px">${escHtml(H.label)}</div><div class="s">${escHtml(ago(H.last_run_age_min))}</div></div>`,
  kpiCard('待处理', `${Q.pending==null?'—':Number(Q.pending)}<small>份</small>`, Q.lock_held?'有进程在跑':'空闲', Q.pending===0),
  kpiCard('本轮产出', prodBig, prodSub, !(L.analyzed_ok||0) && !LP),
  kpiCard('笔记总数', `${Number(K.notes_total)||0}`, `${K.projects.length} 个项目`),
].join('');
$('runAge').textContent = H.last_run ? fmt(H.last_run) : '';
const qAlertPill = (COMP.quarantine&&COMP.quarantine.total_items>0) ? ` <span class="pill yellow" id="ovJumpQ" style="cursor:pointer">隔离区 ${Number(COMP.quarantine.total_items)} 条 ›</span>` : '';
$('lastRun').innerHTML = `<div><div class="st">${statusPill(L.status)}${qAlertPill} <span style="color:var(--muted);font-weight:400;font-size:12px">${escHtml(L.message||'')}</span></div><div class="msg">${escHtml(String(L.log_file||'').replace(/^\\/Users\\/[^/]+/,'~'))}</div></div>
  <div class="m"><div><div class="n">${Number(L.analyzed_ok||0)}</div><div class="l">分析</div></div><div><div class="n">${Number(L.validated_files||0)}</div><div class="l">过闸</div></div><div><div class="n">${Number(L.analyzed_fail||0)}</div><div class="l">失败</div></div><div><div class="n">${L.sim_open!=null?escHtml(L.sim_open):'—'}</div><div class="l">SIM 待闭环</div></div></div>`;
if ($('ovJumpQ')) $('ovJumpQ').onclick = () => switchTab('compiler');
$('kbTotal').textContent = `${K.notes_total} 篇 · ${I.entries||0} 条索引`;
const maxN = Math.max(1, ...K.projects.map(p=>Number(p.notes)||0)), noteCache = {};
function toggleProj(el, listSel) {
  const wasOpen = el.classList.contains('open');
  document.querySelectorAll(listSel+' .proj').forEach(x=>x.classList.remove('open','on'));
  if (wasOpen) return;
  el.classList.add('open','on');
  const body = el.querySelector('.body'), key = el.dataset.p;
  if (noteCache[key]) { body.innerHTML = noteCache[key]; return; }
  body.innerHTML = '<div class="empty">加载中…</div>';
  fetch('/api/notes?project='+encodeURIComponent(key)).then(r=>r.json()).then(n=>{
    const html = n.length ? n.map(x=>`<div class="note"><b>${escHtml(x.slug)}</b><span>${escHtml(x.one_liner)}</span></div>`).join('') : '<div class="empty">该项目在 _index.md 里没有条目</div>';
    noteCache[key] = html; body.innerHTML = html;
  });
}
function renderProjects(id, showPct) {
  const el = $(id);
  el.innerHTML = K.projects.map(p=>{
    const cnt = Number(p.notes)||0, pct = K.notes_total > 0 ? Math.round(cnt/K.notes_total*100)+'%' : '0%';
    return `<div class="card proj" data-p="${escHtml(p.project)}"><div class="name"><span class="ic">${escHtml(String(p.project).slice(0,2).toUpperCase())}</span><span class="nm">${escHtml(p.project)}</span>${showPct?`<span class="r">${pct}</span>`:''}<span class="chev">›</span></div><div class="big">${cnt}<small>篇</small></div><div class="bar"><i style="width:${Math.min(100,cnt/maxN*100)}%"></i></div><div class="body"></div></div>`;
  }).join('');
  el.querySelectorAll('.proj').forEach(c => c.onclick = () => toggleProj(c, '#'+id));
}
renderProjects('projects', true);
$('kbCards').innerHTML = [
  kpiCard('笔记', Number(K.notes_total)||0, 'projects + lessons + meta'),
  kpiCard('_index 条目', I.entries?Number(I.entries):'—', `${(Number(I.bytes)||0).toLocaleString()} 字节`),
  kpiCard('索引纪律', I.exists?(I.over_200_bytes?`<span style="color:var(--red)">${Number(I.over_200_bytes)}</span>`:'<span style="color:var(--green)">全合规</span>'):'—', '≤200 字节/条', false),
  kpiCard('追踪会话', K.sessions_tracked==null?'—':Number(K.sessions_tracked), 'runtime.db 游标'),
].join('');
const GH = K.graph_health || {stale_syntheses_count:0,stale_verifications_count:0,stale_after_count:0,unlinked_mentions_count:0,stale_syntheses:[],stale_verifications:[],stale_after_hits:[],unlinked_mentions:[]};
const ghIssues = (Number(GH.stale_syntheses_count)||0) + (Number(GH.stale_verifications_count)||0) + (Number(GH.stale_after_count)||0);
$('kbLintSub').textContent = `漂移 ${Number(GH.stale_syntheses_count)||0} · 核验过期 ${Number(GH.stale_verifications_count)||0} · stale_after ${Number(GH.stale_after_count)||0} · 未链接提及 ${Number(GH.unlinked_mentions_count)||0}`;
const ghRows = [];
(GH.stale_syntheses||[]).slice(0,4).forEach(x => ghRows.push(`<div class="note"><b style="color:var(--yellow)">[漂移]</b><span>${escHtml(x.rel)} (${escHtml(x.note_date)}) ← ${escHtml(x.dep_rel)} (${escHtml(x.dep_date)})</span></div>`));
(GH.stale_verifications||[]).slice(0,3).forEach(x => ghRows.push(`<div class="note"><b style="color:var(--yellow)">[核验过期]</b><span>${escHtml(x.rel)} (verified_at=${escHtml(x.verified_at)} &lt; ${escHtml(x.reference_date)})</span></div>`));
(GH.stale_after_hits||[]).slice(0,3).forEach(x => ghRows.push(`<div class="note"><b style="color:var(--red)">[过期]</b><span>${escHtml(x.rel)} (${escHtml(x.stale_after)}: ${escHtml(x.reason)})</span></div>`));
(GH.unlinked_mentions||[]).slice(0,4).forEach(x => ghRows.push(`<div class="note"><b style="color:var(--blue)">[未链提及]</b><span>${escHtml(x.rel)}:${Number(x.line)||0} "${escHtml(x.term)}" → [[${escHtml(x.target_slug)}]]</span></div>`));
$('kbLintCard').innerHTML = ghRows.length ? ghRows.join('') : `<div class="empty">${ghIssues===0 ? '图谱无漂移、无过期核验、无待补链接提及' : '无明细'}</div>`;
const TEL = D.recall_telemetry || {total_recalls:0,zero_hit_rate:0,conversion_rate:0,avg_elapsed_ms:0,zero_hit_queries:[]};
$('kbTelSub').textContent = `召回 ${Number(TEL.total_recalls)||0} 次 · 零命中 ${(Number(TEL.zero_hit_rate||0)*100).toFixed(1)}% · 阅读转化 ${(Number(TEL.conversion_rate||0)*100).toFixed(1)}% · 均耗时 ${Number(TEL.avg_elapsed_ms||0).toFixed(1)}ms`;
const telRows = (TEL.zero_hit_queries||[]).slice(0,5).map(q => `<div class="note"><b style="color:var(--yellow)">[零命中]</b><span>${escHtml(q.query)}</span><b>${Number(q.count)||0}次</b></div>`);
$('kbTelCard').innerHTML = telRows.length ? telRows.join('') : `<div class="empty">${Number(TEL.total_recalls)>0 ? '近 7 天暂无零命中查询' : '暂无在线 MCP 召回遥测记录'}</div>`;
const HYG = K.hygiene || {cold_orphans_count:0,similar_pairs_count:0,cold_orphans:[],similar_pairs:[]};
$('kbHygSub').textContent = `冷门孤立 ${Number(HYG.cold_orphans_count)||0} · 相似候选 ${Number(HYG.similar_pairs_count)||0}`;
const hygRows = [];
(HYG.similar_pairs||[]).slice(0,5).forEach(p => hygRows.push(`<div class="note"><b style="color:var(--yellow)">[高相似 ${Number(p.similarity||0).toFixed(2)}]</b><span>[[${escHtml(p.slug_a)}]] ↔ [[${escHtml(p.slug_b)}]]</span></div>`));
(HYG.cold_orphans||[]).slice(0,5).forEach(o => hygRows.push(`<div class="note"><b style="color:var(--muted)">[冷门 ${Number(o.age_days)||0}d]</b><span>${escHtml(o.rel||o.slug)}</span></div>`));
$('kbHygCard').innerHTML = hygRows.length ? hygRows.join('') : '<div class="empty">无冷门孤立笔记或高相似合并候选</div>';
renderProjects('kbProjects', false);
const FAIL_RUN_ST = new Set(['analyzer_failed','organizer_failed','validation_failed','governance_failed','model_unavailable','error_no_runner']);
const runStatus = r => r.undone ? '<span class="pill red">已回滚</span>' : (FAIL_RUN_ST.has(r.status) ? `<span class="pill red">${escHtml(r.status)}</span>` : (r.status==='partial_success' ? '<span class="pill yellow">部分成功</span>' : '<span class="pill green">生效</span>'));
const fileTags = r => {
  const f = r.files||{}, parts = [];
  const push = (arr, cls, pfx, strip) => { if (arr?.length) parts.push(arr.map(x=>`<span class="f ${cls}">${pfx} ${escHtml(strip?String(x).replace(/^projects\\//,''):x)}</span>`).join('')); };
  push(f.added,'add','+',true); push(f.modified,'mod','~',true); push(f.deleted,'del','−',true); push(f.violations,'del','!',false);
  return parts.length ? parts.join('') : '<span style="color:var(--muted)">本轮无文件改动</span>';
};
$('runs').innerHTML = D.runs.map((r,i)=>`<tr class="runrow" data-i="${i}"><td class="mono"><span class="chev">›</span>${escHtml(r.run_id||'')}</td><td>${runStatus(r)}</td><td class="num">${Number(r.added)||0}</td><td class="num">${Number(r.modified)||0}</td><td class="num">${Number(r.deleted)||0}</td><td class="num">${r.violations?`<span style="color:var(--red)">${Number(r.violations)}</span>`:0}</td><td class="num">${Number(r.salvaged)||0}</td></tr><tr class="rundetail" data-d="${i}" style="display:none"><td colspan="7">${fileTags(r)}</td></tr>`).join('') || '<tr><td colspan="7" class="empty">暂无</td></tr>';
document.querySelectorAll('.runrow').forEach(tr => tr.onclick = () => {
  const d = document.querySelector(`.rundetail[data-d="${tr.dataset.i}"]`), open = d.style.display !== 'none';
  document.querySelectorAll('.rundetail').forEach(x=>x.style.display='none');
  document.querySelectorAll('.runrow').forEach(x=>x.classList.remove('open'));
  if (!open) { d.style.display=''; tr.classList.add('open'); }
});
$('runsCards').innerHTML = D.runs.map(r=>{
  const rid = String(r.run_id||'');
  return `<div class="card proj" style="cursor:default"><div class="name"><span class="ic">${escHtml(rid.slice(11,15))}</span><span class="nm mono">${escHtml(rid.slice(0,10)+' '+rid.slice(11,13)+':'+rid.slice(13,15))}</span>${runStatus(r)}</div><div class="big" style="font-size:20px">+${Number(r.added)||0} <small>~${Number(r.modified)||0} −${Number(r.deleted)||0}</small></div><div class="body" style="display:block;max-height:none;border-top:none;padding-top:6px;margin-top:6px">${fileTags(r)}</div></div>`;
}).join('') || '<div class="empty">暂无</div>';
document.querySelectorAll('#s-runs .seg span').forEach(sp => sp.onclick = () => {
  document.querySelectorAll('#s-runs .seg span').forEach(x=>x.classList.remove('on')); sp.classList.add('on');
  $('runsTable').style.display = sp.dataset.v==='table' ? '' : 'none';
  $('runsCards').style.display = sp.dataset.v==='cards' ? 'grid' : 'none';
});
const catTone = c => ({credential:'red',sandbox:'red',provenance:'yellow',governance:'yellow',broken_link:'yellow',duplicate_negative_sim:'yellow',schema:'blue'}[c]||'');
const fmtDiffHtml = txt => String(txt||'').split('\\n').map(ln => {
  const cls = (ln.startsWith('+') && !ln.startsWith('+++')) ? 'add' : ((ln.startsWith('-') && !ln.startsWith('---')) ? 'del' : (ln.startsWith('@@') ? 'hunk' : ''));
  return cls ? `<span class="${cls}">${escHtml(ln)}</span>` : escHtml(ln);
}).join('\\n');
function renderCompiler() {
  const m = COMP.mode || 'legacy', q = COMP.quarantine || {runs_count:0,total_items:0,reason_counts:{},runs:[]}, lbls = COMP.reason_labels || {};
  $('modePill').textContent = m;
  $('modePill').className = 'pill ' + (m==='compiler' ? 'green' : '');
  const qt = Number(q.total_items)||0;
  $('qBadge').textContent = qt; $('qBadge').className = 'badge' + (qt ? '' : ' zero');
  const rcEntries = Object.entries(q.reason_counts||{});
  const topR = rcEntries.length ? `${escHtml(lbls[rcEntries[0][0]]||rcEntries[0][0])} (${Number(rcEntries[0][1])})` : '零拦截';
  const pr = COMP.pass_rate==null ? '—' : `${Number(COMP.pass_rate)}<small>%</small>`;
  $('compKpis').innerHTML = [
    `<div class="card kpi" style="cursor:pointer" id="compModeCard"><div class="lbl">蒸馏模式</div><div class="big" style="font-size:24px">${escHtml(m)}</div><div class="s">${m==='compiler'?'只读提取 + 确定性编译':'经典模式 · 点击去切换 ›'}</div></div>`,
    kpiCard('隔离区待处理', `${qt}<small>条</small>`, qt?`分布于 ${Number(q.runs_count)||0} 轮`:'全部干净', qt===0),
    kpiCard('近期通过率', pr, `+${Number(COMP.recent_applied)||0} 通过 · ${Number(COMP.recent_quarantined)||0} 隔离`, COMP.pass_rate==null),
    kpiCard('主要拦截原因', `<span style="font-size:18px">${topR}</span>`, rcEntries.length>1 ? rcEntries.slice(1,3).map(([k,v])=>`${escHtml(lbls[k]||k)} ${Number(v)}`).join(' · ') : '凭证/引文/沙箱/治理四重门禁', !rcEntries.length),
  ].join('');
  $('compModeCard').onclick = () => switchTab('config');
  $('qSummary').textContent = qt ? `${qt} 条待处理 · ${Number(q.runs_count)||0} 轮` : '0 条';
  $('qHeadActions').innerHTML = qt ? `<button class="btn sm danger" id="qDismissAll">清空全部隔离</button>` : '<span class="pill green">隔离区清空</span>';
  if ($('qDismissAll')) $('qDismissAll').onclick = async () => {
    const r = await (await fetch('/api/quarantine/dismiss', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({all:true})})).json();
    if (r.error) { toast('失败: '+r.error); return; }
    COMP = r.compiler || COMP; renderCompiler(); toast(`已清空 ${r.result.dismissed_items} 条隔离补丁`);
  };
  if (!qt) {
    $('qList').innerHTML = `<div class="empty">当前没有被隔离的补丁。${m==='legacy'?'（提示：可在「蒸馏配置」切换为 compiler 模式，或终端运行 dream_always_on.sh --preview-compiler 预览）':''}</div>`;
    return;
  }
  $('qList').innerHTML = (q.runs||[]).map(run => {
    const rid = String(run.run_id||'');
    const itemsHtml = (run.items||[]).map(it => {
      const idx = Number(it.index)||0;
      const pills = (it.categories||['other']).map(c=>`<span class="pill ${catTone(c)}">${escHtml(lbls[c]||c)}</span>`).join(' ');
      const reasons = (it.reasons||[]).map(r=>`<li>${escHtml(r)}</li>`).join('');
      const metaParts = [];
      if (it.source_document) metaParts.push('来源: '+escHtml(it.source_document));
      if (it.source_quote) metaParts.push('引文: '+escHtml(it.source_quote));
      return `<div class="qitem" data-rid="${escHtml(rid)}" data-idx="${idx}">
        <div class="qhead"><span class="mono" style="color:var(--yellow)">[#${idx}]</span><b>${escHtml(it.op||'?')}</b><span class="mono">${escHtml(it.target||'(no target)')}</span>${pills}
          <div class="qactions">
            <button class="btn sm" data-qact="dry" data-rid="${escHtml(rid)}" data-idx="${idx}">试放行 Diff</button>
            <button class="btn sm primary" data-qact="replay" data-rid="${escHtml(rid)}" data-idx="${idx}">重放</button>
            <button class="btn sm danger" data-qact="dismiss" data-rid="${escHtml(rid)}" data-idx="${idx}">忽略</button>
          </div>
        </div>
        ${metaParts.length?`<div class="qmeta">${metaParts.join(' · ')}</div>`:''}
        <ul class="qreasons">${reasons}</ul>
        <div class="qdiff" style="display:none"></div>
      </div>`;
    }).join('');
    return `<div style="border-bottom:1px solid var(--line-2)"><div style="display:flex;align-items:center;gap:10px;padding:10px 14px;background:var(--panel-2)"><span class="mono" style="font-weight:700">${escHtml(rid)}</span><span style="color:var(--muted);font-size:11px">${escHtml(fmt(run.updated_at))} · ${Number(run.count)||0} 条</span><button class="btn sm danger" style="margin-left:auto" data-qact="dismiss-run" data-rid="${escHtml(rid)}">忽略本轮</button></div>${itemsHtml}</div>`;
  }).join('');
  $('qList').querySelectorAll('[data-qact]').forEach(btn => btn.onclick = async () => {
    const act = btn.dataset.qact, rid = btn.dataset.rid, idx = btn.dataset.idx!=null ? Number(btn.dataset.idx) : null;
    btn.disabled = true;
    try {
      if (act === 'dry' || act === 'replay') {
        const r = await (await fetch('/api/quarantine/replay', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({run_id:rid, index:idx, dry_run: act==='dry'})})).json();
        if (r.error) { toast('失败: '+r.error); return; }
        const res = r.result || {};
        if (act === 'dry') {
          const box = btn.closest('.qitem').querySelector('.qdiff');
          if (res.applied > 0 && res.diffs && res.diffs.length) {
            box.innerHTML = `<div style="color:var(--green);margin-bottom:4px">✓ 试放行通过（将改动 ${res.diffs.length} 个文件）</div>` + res.diffs.map(d=>fmtDiffHtml(d.diff)).join('\\n\\n');
          } else {
            const errs = ((res.quarantined_items||[])[0]?.reasons||['仍未通过校验']).map(x=>'- '+escHtml(x)).join('\\n');
            box.innerHTML = `<div style="color:var(--yellow);margin-bottom:4px">✗ 仍被拦截</div>` + errs;
          }
          box.style.display = 'block';
        } else {
          COMP = r.compiler || COMP; renderCompiler();
          toast(res.applied > 0 ? `重放成功，已写入 ${res.applied_files.join(', ')}` : '重放仍被拦截，保留在隔离区');
        }
      } else {
        const body = act === 'dismiss-run' ? {run_id:rid} : {run_id:rid, index:idx};
        const r = await (await fetch('/api/quarantine/dismiss', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json();
        if (r.error) { toast('失败: '+r.error); return; }
        COMP = r.compiler || COMP; renderCompiler(); toast(`已忽略 ${r.result.dismissed_items} 条隔离补丁`);
      }
    } finally { btn.disabled = false; }
  });
}
renderCompiler();
let SIM = D.sim || {exists:false, open_count:0, titles:[], all_proposals:[], negative_entries:[]};
const simTone = st => ({verified:'green',accepted:'blue',proposed:'yellow',pending_review:'yellow',rejected:'red',rolled_back:'red'}[st]||'');
function renderSim() {
  const so = Number(SIM.open_count)||0;
  const negs = SIM.negative_entries || [];
  const props = SIM.all_proposals || [];
  $('simBadge').textContent = so; $('simBadge').className = 'badge'+(so?'':' zero');
  $('simR').innerHTML = `<span class="pill ${so?'yellow':'green'}">${so?so+' 条待闭环':'全部已闭环'}</span>`;
  $('simNegR').textContent = `${negs.length} 条永久记录`;
  if (!SIM.exists) {
    $('simCard').innerHTML = '<div class="empty">meta/sim-proposals.md 不存在</div>';
    $('simNegCard').innerHTML = '<div class="empty">暂无负知识记录</div>';
    return;
  }
  const rows = props.length ? props : (SIM.titles||[]).map(t => {
    const s = String(t), i = s.indexOf(': ');
    return {id: i>=0?s.slice(0,i):s, title: i>=0?s.slice(i+2):'', status:'accepted', actual_outcome:''};
  });
  const auditMap = {};
  ((SIM.audit && SIM.audit.items) || []).forEach(it => { if (it && it.id) auditMap[it.id] = it; });
  $('simCard').innerHTML = rows.length ? `<div class="rowlist">${rows.map(p => {
    const sid = String(p.id||'');
    const st = String(p.status||'pending_review');
    const au = auditMap[sid];
    const auBadge = au ? (au.audit_status==='recurrence_detected' ? `<span class="pill red" title="${escHtml(au.observe_days)}d · 命中 ${Number(au.recurrence_hits)}">复发(${Number(au.recurrence_hits)})</span>` : (au.audit_status==='recommend_verify' ? `<span class="pill green" title="${escHtml(au.observe_days)}d · 扫 ${Number(au.scanned_transcripts)} 篇无复发">建议验证(${Number(au.observe_days)}d)</span>` : `<span class="pill" title="已扫 ${Number(au.scanned_transcripts)} 篇">观察中(${Number(au.observe_days)}d)</span>`)) : '';
    const canDecide = !['rejected','rolled_back','verified'].includes(st);
    const btns = canDecide ? `<button class="btn sm" data-sact="verified" data-sid="${escHtml(sid)}">标记验证</button><button class="btn sm danger" data-sact="rejected" data-sid="${escHtml(sid)}">否决</button><button class="btn sm danger" data-sact="rolled_back" data-sid="${escHtml(sid)}">回滚</button>` : '';
    return `<div class="card rowitem"><div class="ic">◈</div><div><div class="t">${escHtml(sid)} <span style="font-weight:400;color:var(--fg-2)">${escHtml(p.title||'')}</span></div><div class="s">${p.target_harness?'target: '+escHtml(p.target_harness)+' · ':''}${escHtml(p.actual_outcome||'(待回填 actual_outcome)')}</div></div><div class="r">${auBadge}<span class="pill ${simTone(st)}">${escHtml(st)}</span>${btns}</div></div>`;
  }).join('')}</div>` : '<div class="empty">暂无 SIM 提案</div>';
  $('simNegCard').innerHTML = negs.length ? `<div class="rowlist">${negs.map(n => `<div class="card rowitem"><div class="ic" style="color:var(--red)">✕</div><div><div class="t">${escHtml(n.id)} <span class="pill red">${escHtml(n.status)}</span> <span style="color:var(--muted);font-weight:400;font-size:11px">${escHtml(n.date)} · ${escHtml(n.target_harness||'-')}</span></div><div class="s">${escHtml(n.reason)}</div></div><div class="r"><span class="pill">不可回滚</span></div></div>`).join('')}</div>` : '<div class="empty">当前没有已否决或已回滚的负知识记录</div>';
  $('simCard').querySelectorAll('[data-sact]').forEach(btn => btn.onclick = async () => {
    const act = btn.dataset.sact, sid = btn.dataset.sid;
    let lesson = '', outcome = '';
    if (act === 'rejected' || act === 'rolled_back') {
      lesson = (window.prompt(`请输入 ${sid} 的负知识教训（永久写入账本，防止后续重复提出）：`) || '').trim();
      if (!lesson) return;
      outcome = `[${act}] ${lesson}`;
    } else {
      outcome = (window.prompt(`请输入 ${sid} 的实测结果 (actual_outcome)：`, '已实测验证有效') || '').trim();
      if (!outcome) return;
    }
    btn.disabled = true;
    try {
      const r = await (await fetch('/api/sim/decide', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id:sid, status:act, outcome, lesson})})).json();
      if (r.error) { toast('失败: '+r.error); return; }
      SIM = r.sim || SIM; renderSim(); toast(`已更新 ${sid} -> ${act}`);
    } finally { btn.disabled = false; }
  });
}
renderSim();

const C0 = D.config || {}, rOpts = (def) => `<option value="${def?'auto':''}">${def?'auto（claude &gt; codex &gt; kimi）':'（同默认）'}</option><option value="claude">claude</option><option value="codex">codex</option><option value="kimi">kimi</option><option value="http">http（沙箱工具循环）</option>`;
const selRow = (k, lbl, def, tip='') => `<div class="field"><label title="${escHtml(tip||k)}">${lbl}</label><div class="field-col"><select id="f_${k}">${rOpts(def)}</select></div></div>`;
const modRow = (k, ph, tip='') => `<div class="field"><label title="${escHtml(tip||k)}">模型</label><div class="field-col"><div class="input-row"><input class="ctrl-in" id="f_${k}" list="modelList" placeholder="${ph}"><button type="button" class="btn" data-pick="f_${k}">↻ 拉取</button></div></div></div>`;
const numCard = (k, lbl, attrs, unit='', tip='') => `<div class="num-field"><label title="${escHtml(tip||k)}">${lbl}</label><div class="num-wrap"><input id="f_${k}" type="number" ${attrs}>${unit?`<span class="num-unit">${unit}</span>`:''}</div></div>`;
$('cfgForm').innerHTML = ''
  + '<div class="cfg-sec"><div class="cfg-sec-hd">模式与默认引擎</div>'
  + '<div class="field"><label title="DREAM_DISTILL_MODE">蒸馏模式</label><div class="field-col"><select id="f_DREAM_DISTILL_MODE"><option value="legacy">legacy（经典自由编辑：Analyzer + Organizer）</option><option value="compiler">compiler（Patch IR：只读提取 + 确定性编译器）</option></select><div class="hint" id="modeHint"></div></div></div>'
  + selRow('DREAM_RUNNER','默认引擎',true,'DREAM_RUNNER')
  + '</div>'
  + '<div class="cfg-sec"><div class="cfg-sec-hd">Analyzer · 抽取阶段</div>'
  + selRow('ANALYZER_RUNNER','执行引擎',false,'ANALYZER_RUNNER') + modRow('ANALYZER_MODEL','留空沿用 CLI 默认；http 必填','ANALYZER_MODEL')
  + '</div>'
  + '<div class="cfg-sec" id="orgSec"><div class="cfg-sec-hd">Organizer · 整理阶段 <span id="orgSkipHint" class="pill blue" style="display:none;font-size:10px">compiler 模式下由确定性编译器替代</span></div>'
  + selRow('ORGANIZER_RUNNER','执行引擎',false,'ORGANIZER_RUNNER') + modRow('ORGANIZER_MODEL','留空沿用 CLI 默认；http 必填','ORGANIZER_MODEL') + '<datalist id="modelList"></datalist>'
  + '</div>'
  + '<div class="cfg-sec"><div class="cfg-sec-hd">预算与节奏</div><div class="num-grid">'
  + numCard('ANALYZER_CONCURRENCY','并发路数','min="1" max="8"','路','ANALYZER_CONCURRENCY')
  + numCard('MIN_HOURS','唤醒间隔','min="1" max="168"','小时','MIN_HOURS')
  + numCard('ANALYZER_MAX_BUDGET_USD','Analyzer 预算','min="0" step="0.5"','USD / 阶段','ANALYZER_MAX_BUDGET_USD')
  + numCard('ORGANIZER_MAX_BUDGET_USD','Organizer 预算','min="0" step="0.5"','USD / 阶段','ORGANIZER_MAX_BUDGET_USD')
  + numCard('MIN_IDLE_MINUTES','会话冷静期','min="0" max="240"','分钟','MIN_IDLE_MINUTES')
  + '</div></div>'
  + '<div class="cfg-actions"><button type="button" class="btn primary" id="saveCfg">保存配置</button><button type="button" class="btn" id="resetCfg">撤销修改</button><span class="hint" id="cfgStatus" style="margin:0"></span></div>';
const CFG_FIELDS = [
  ['DREAM_DISTILL_MODE', C0.distill_mode||'legacy', false],
  ['DREAM_RUNNER', C0.default_runner||'auto', false], ['ANALYZER_RUNNER', (C0.analyzer||{}).explicit||'', true],
  ['ANALYZER_MODEL', (C0.analyzer||{}).model, true], ['ORGANIZER_RUNNER', (C0.organizer||{}).explicit||'', true],
  ['ORGANIZER_MODEL', (C0.organizer||{}).model, true], ['ANALYZER_CONCURRENCY', C0.concurrency, false],
  ['ANALYZER_MAX_BUDGET_USD', (C0.budget_usd||{}).analyzer, false], ['ORGANIZER_MAX_BUDGET_USD', (C0.budget_usd||{}).organizer, false],
  ['MIN_HOURS', C0.min_hours, false], ['MIN_IDLE_MINUTES', C0.min_idle, false],
];
for (const [k, v] of CFG_FIELDS) { const el = $('f_'+k); if (el) el.value = v==null ? '' : String(v); }
function enhanceSelects() {
  const closeAll = except => document.querySelectorAll('.csel.open').forEach(x => { if (x !== except) x.classList.remove('open','up'); });
  document.addEventListener('click', e => { if (!e.target.closest('.csel')) closeAll(null); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeAll(null); });
  document.querySelectorAll('#cfgForm select').forEach(sel => {
    const wrap = document.createElement('div'); wrap.className = 'csel';
    sel.parentNode.insertBefore(wrap, sel); wrap.appendChild(sel);
    const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'csel-btn';
    btn.innerHTML = '<span class="csel-val"></span><svg class="csel-chev" viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg>';
    const menu = document.createElement('div'); menu.className = 'csel-menu';
    wrap.appendChild(btn); wrap.appendChild(menu);
    const sync = () => {
      const cur = sel.options[sel.selectedIndex] || sel.options[0];
      btn.querySelector('.csel-val').textContent = cur ? cur.textContent : '';
      menu.innerHTML = Array.from(sel.options).map((o, i) => `<div class="csel-opt${i===sel.selectedIndex?' sel':''}" data-i="${i}"><span>${escHtml(o.textContent)}</span><span class="chk">✓</span></div>`).join('');
      menu.querySelectorAll('.csel-opt').forEach(opt => opt.onclick = () => {
        sel.selectedIndex = Number(opt.dataset.i);
        sel.dispatchEvent(new Event('change', {bubbles:true}));
        sync(); closeAll(null); btn.focus();
      });
    };
    sync();
    btn.onclick = () => {
      const was = wrap.classList.contains('open'); closeAll(wrap);
      if (was) { wrap.classList.remove('open','up'); return; }
      const rect = btn.getBoundingClientRect();
      wrap.classList.toggle('up', window.innerHeight - rect.bottom < 220 && rect.top > 240);
      wrap.classList.add('open');
    };
    btn.onkeydown = e => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const next = Math.max(0, Math.min(sel.options.length - 1, sel.selectedIndex + (e.key === 'ArrowDown' ? 1 : -1)));
        if (next !== sel.selectedIndex) { sel.selectedIndex = next; sel.dispatchEvent(new Event('change', {bubbles:true})); sync(); }
      }
    };
  });
}
enhanceSelects();
const syncModeHint = () => {
  const isC = $('f_DREAM_DISTILL_MODE').value === 'compiler';
  $('modeHint').textContent = isC ? '只读 Extractor 输出 JSON 补丁，确定性编译器逐条验源/验密并维护 _index.md，坏补丁入隔离区，省去 Organizer 阶段。' : '经典模式：Analyzer 与 Organizer 均直接读写知识库，过 validate + governance 闸门。';
  $('orgSkipHint').style.display = isC ? 'inline-flex' : 'none';
  if ($('orgSec')) $('orgSec').classList.toggle('dim', isC);
};
$('f_DREAM_DISTILL_MODE').onchange = syncModeHint; syncModeHint();
let modelCache = null;
document.querySelectorAll('[data-pick]').forEach(b => b.onclick = async () => {
  if (!modelCache) {
    $('cfgStatus').textContent = '拉取模型列表…';
    modelCache = await (await fetch('/api/models')).json();
    const dl = $('modelList'); dl.textContent = '';
    for (const m of modelCache) { const opt = document.createElement('option'); opt.value = m; dl.appendChild(opt); }
  }
  const inp = $(b.dataset.pick); inp.focus();
  if (!inp.value && modelCache.length) inp.value = modelCache[0];
  $('cfgStatus').textContent = modelCache.length ? modelCache.length+' 个模型,可下拉/手输' : '网关不可达,手输模型 id';
});
$('saveCfg').onclick = async () => {
  const patch = {};
  for (const [k, , clearable] of CFG_FIELDS) { const v = $('f_'+k).value.trim(); if (v || clearable) patch[k] = v; }
  $('saveCfg').disabled = true; $('cfgStatus').textContent = '保存中…';
  const r = await (await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(patch)})).json();
  $('saveCfg').disabled = false;
  $('cfgStatus').textContent = r.error ? '失败:'+r.error : `已保存 ${r.changed.length} 项${r.skipped.length?`,跳过 ${r.skipped.join(',')}`:''}`;
  if (!r.error && r.config) { COMP.mode = r.config.distill_mode || COMP.mode; renderCompiler(); }
  toast(r.error ? '保存失败' : '配置已写入 always-on.env');
};
$('resetCfg').onclick = () => location.reload();
function toast(msg){ const t=document.createElement('div'); t.className='toast on'; t.textContent=msg; document.body.appendChild(t); setTimeout(()=>{t.classList.remove('on'); setTimeout(()=>t.remove(),300)},1800); }

// --- 2D Force-Directed Brain Graph (zero-dependency Canvas) ---
const G_COLORS = ['#5bb8a0','#7c9cf5','#e0a72e','#e5635a','#b084f5','#58b8e8','#e68a5c','#6fd08c'];
const G = {loaded:false, active:false, raf:0, nodes:[], edges:[], byId:{}, adj:{}, branchColor:{}, kinds:new Set(['wikilink','hebbian']), onlyFlag:false, query:'', branch:'', cam:{x:0,y:0,k:1}, hover:null, selected:null, dragNode:null, panning:false, pan0:null, energy:1, noteCache:{}};
function onTabSwitch(name) {
  G.active = (name === 'graph');
  if (!G.active) { if (G.raf) { cancelAnimationFrame(G.raf); G.raf = 0; } return; }
  if (!G.loaded) { initBrainGraph(); } else { resizeGraphCanvas(); wakeGraph(0.25); }
}
function resizeGraphCanvas() {
  const cv = $('gCanvas'); if (!cv) return;
  const r = cv.parentElement.getBoundingClientRect(), dpr = Math.min(2, window.devicePixelRatio || 1);
  cv.width = Math.max(300, Math.round(r.width * dpr));
  cv.height = Math.max(300, Math.round(r.height * dpr));
}
function wakeGraph(e) {
  G.energy = Math.max(G.energy, e || 0.6);
  if (G.active && !G.raf) G.raf = requestAnimationFrame(stepGraph);
}
function graphVisibleSet() {
  const q = G.query.trim().toLowerCase(), vis = new Set();
  for (const n of G.nodes) {
    if (G.branch && n.branch !== G.branch) continue;
    if (G.onlyFlag && !(n.drift || n.type === 'military-rule')) continue;
    if (q && !(n.id.toLowerCase().includes(q) || n.desc.toLowerCase().includes(q) || n.branch.toLowerCase().includes(q))) continue;
    vis.add(n.id);
  }
  return vis;
}
async function openGraphNode(node) {
  G.selected = node; wakeGraph(0.05);
  $('gTitle').textContent = node.id;
  $('gMeta').textContent = node.rel;
  const nbrs = Array.from(G.adj[node.id] || []).slice(0, 18);
  const pills = [
    `<span class="pill blue">${escHtml(node.branch)}</span>`,
    `<span class="pill ${node.type==='military-rule'?'green':''}">${escHtml(node.type)}</span>`,
    node.hebbian ? `<span class="pill green">赫布 ×${Number(node.hebbian)}</span>` : '',
    node.drift ? '<span class="pill yellow">综合漂移</span>' : '',
    node.superseded ? '<span class="pill red">superseded</span>' : '',
  ].filter(Boolean).join(' ');
  const nbrHtml = nbrs.length ? `<div class="g-nbrs">${nbrs.map(id=>`<span class="g-nbr" data-gid="${escHtml(id)}">[[${escHtml(id)}]]</span>`).join('')}</div>` : '';
  $('gBody').innerHTML = `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">${pills}</div><div style="color:var(--muted);font-size:12px;margin-bottom:8px">${escHtml(node.desc||'')}</div>${nbrHtml}<div id="gNotePre" class="g-pre">加载原文中…</div>`;
  $('gBody').querySelectorAll('[data-gid]').forEach(el => el.onclick = () => { const t = G.byId[el.dataset.gid]; if (t) { G.cam.x = -t.x * G.cam.k; G.cam.y = -t.y * G.cam.k; openGraphNode(t); } });
  let txt = G.noteCache[node.id];
  if (txt == null) {
    try {
      const r = await (await fetch('/api/note?slug=' + encodeURIComponent(node.rel || node.id))).json();
      txt = r.error ? ('读取失败: ' + r.error) : (r.content || '(空)');
      G.noteCache[node.id] = txt;
    } catch (e) { txt = '加载失败: ' + e; }
  }
  if (G.selected && G.selected.id === node.id && $('gNotePre')) $('gNotePre').textContent = txt;
}
async function initBrainGraph() {
  G.loaded = true; resizeGraphCanvas();
  $('gStat').textContent = '加载脑图中…';
  let data;
  try { data = await (await fetch('/api/graph')).json(); } catch (e) { $('gStat').textContent = '加载失败'; return; }
  const brs = data.branches || [];
  brs.forEach((b, i) => { G.branchColor[b] = G_COLORS[i % G_COLORS.length]; });
  $('gBranch').innerHTML = '<option value="">全部分支 (' + brs.length + ')</option>' + brs.map(b=>`<option value="${escHtml(b)}">${escHtml(b.replace(/^projects\\//,''))}</option>`).join('');
  const brAngle = {}; brs.forEach((b, i) => { brAngle[b] = (i / Math.max(1, brs.length)) * Math.PI * 2; });
  G.nodes = (data.nodes || []).map((n, i) => {
    const a = (brAngle[n.branch] || 0) + ((i * 1.61803) % 1 - 0.5) * 0.9;
    const rad = 70 + ((i * 37) % 110);
    return { ...n, x: Math.cos(a) * rad, y: Math.sin(a) * rad, vx: 0, vy: 0, r: 4.5 + Math.min(8.5, Math.sqrt(n.deg || 0) * 1.55 + Math.sqrt(n.hebbian || 0) * 1.15) };
  });
  G.byId = {}; G.adj = {};
  for (const n of G.nodes) { G.byId[n.id] = n; G.adj[n.id] = new Set(); }
  G.edges = (data.edges || []).filter(e => G.byId[e.src] && G.byId[e.dst]);
  for (const e of G.edges) { if (e.kind !== 'co_source') { G.adj[e.src].add(e.dst); G.adj[e.dst].add(e.src); } }
  const st = data.stats || {};
  $('gStat').textContent = `${Number(st.living)||0} 节点 · ${Number(st.edges)||0} 边 · 赫布活跃 ${Number(st.hebbian_nodes)||0} · 漂移 ${Number(st.drift_nodes)||0}`;
  $('gLegend').innerHTML = brs.slice(0, 6).map(b=>`<span class="g-leg"><i style="background:${G.branchColor[b]}"></i>${escHtml(b.replace(/^projects\\//,''))}</span>`).join('')
    + '<span class="g-leg"><i style="border:1.5px solid #fff;background:transparent"></i>军规</span>'
    + '<span class="g-leg"><i style="border:1.5px dashed var(--yellow);background:transparent"></i>漂移</span>';
  bindGraphEvents();
  wakeGraph(1.0);
}
function screenToWorld(cv, sx, sy) {
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  return { x: (sx * dpr - cv.width / 2 - G.cam.x * dpr) / (G.cam.k * dpr), y: (sy * dpr - cv.height / 2 - G.cam.y * dpr) / (G.cam.k * dpr) };
}
function pickGraphNode(wx, wy, vis) {
  let best = null, bestD = 1e9;
  for (const n of G.nodes) {
    if (vis && !vis.has(n.id)) continue;
    const dx = n.x - wx, dy = n.y - wy, d = Math.hypot(dx, dy);
    if (d <= n.r + 6 / Math.max(0.4, G.cam.k) && d < bestD) { best = n; bestD = d; }
  }
  return best;
}
function bindGraphEvents() {
  const cv = $('gCanvas');
  $('gSearch').oninput = e => { G.query = e.target.value; wakeGraph(0.08); };
  $('gBranch').onchange = e => { G.branch = e.target.value; wakeGraph(0.15); };
  document.querySelectorAll('[data-gk]').forEach(ch => ch.onclick = () => {
    const k = ch.dataset.gk;
    if (G.kinds.has(k)) { G.kinds.delete(k); ch.classList.remove('on'); } else { G.kinds.add(k); ch.classList.add('on'); }
    wakeGraph(0.2);
  });
  $('gOnlyFlag').onclick = () => { G.onlyFlag = !G.onlyFlag; $('gOnlyFlag').classList.toggle('on', G.onlyFlag); wakeGraph(0.12); };
  $('gReset').onclick = () => { G.cam = {x:0,y:0,k:1}; G.selected = null; G.query = ''; G.branch = ''; G.onlyFlag = false; $('gSearch').value=''; $('gBranch').value=''; $('gOnlyFlag').classList.remove('on'); wakeGraph(0.5); };
  window.addEventListener('resize', () => { if (G.active) { resizeGraphCanvas(); wakeGraph(0.05); } });
  let moved = false;
  cv.onmousedown = e => {
    const r = cv.getBoundingClientRect(), w = screenToWorld(cv, e.clientX - r.left, e.clientY - r.top);
    const hit = pickGraphNode(w.x, w.y, graphVisibleSet());
    moved = false;
    if (hit) { G.dragNode = hit; cv.classList.add('drag'); }
    else { G.panning = true; G.pan0 = {x: e.clientX - G.cam.x, y: e.clientY - G.cam.y}; cv.classList.add('drag'); }
  };
  window.addEventListener('mousemove', e => {
    if (!G.active) return;
    const r = cv.getBoundingClientRect(), sx = e.clientX - r.left, sy = e.clientY - r.top;
    if (G.dragNode) {
      const w = screenToWorld(cv, sx, sy); G.dragNode.x = w.x; G.dragNode.y = w.y; G.dragNode.vx = 0; G.dragNode.vy = 0; moved = true; wakeGraph(0.25); return;
    }
    if (G.panning && G.pan0) { G.cam.x = e.clientX - G.pan0.x; G.cam.y = e.clientY - G.pan0.y; moved = true; wakeGraph(0.05); return; }
    if (sx >= 0 && sy >= 0 && sx <= r.width && sy <= r.height) {
      const w = screenToWorld(cv, sx, sy), h = pickGraphNode(w.x, w.y, graphVisibleSet());
      if (h !== G.hover) { G.hover = h; cv.style.cursor = h ? 'pointer' : 'grab'; wakeGraph(0.03); }
    }
  });
  window.addEventListener('mouseup', e => {
    if (G.dragNode && !moved) openGraphNode(G.dragNode);
    G.dragNode = null; G.panning = false; cv.classList.remove('drag');
  });
  cv.addEventListener('wheel', e => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    G.cam.k = Math.max(0.25, Math.min(4.0, G.cam.k * factor));
    wakeGraph(0.04);
  }, {passive: false});
}
function stepGraph() {
  G.raf = 0;
  if (!G.active) return;
  const cv = $('gCanvas'), ctx = cv.getContext('2d'), vis = graphVisibleSet();
  const nodes = G.nodes, nLen = nodes.length;
  if (G.energy > 0.015 && nLen > 0) {
    const rep = 1250;
    for (let i = 0; i < nLen; i++) {
      const a = nodes[i];
      a.vx += -a.x * 0.0022; a.vy += -a.y * 0.0022;
      for (let j = i + 1; j < nLen; j++) {
        const b = nodes[j];
        const dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy + 25;
        if (d2 > 64000) continue;
        const f = rep / d2, d = Math.sqrt(d2), fx = (dx / d) * f, fy = (dy / d) * f;
        a.vx += fx; a.vy += fy; b.vx -= fx; b.vy -= fy;
      }
    }
    for (const e of G.edges) {
      if (!G.kinds.has(e.kind) && e.kind !== 'supersedes') continue;
      const a = G.byId[e.src], b = G.byId[e.dst];
      const dx = b.x - a.x, dy = b.y - a.y, d = Math.hypot(dx, dy) || 1;
      const ideal = e.kind === 'wikilink' ? 58 : (e.kind === 'hebbian' ? 72 : 110);
      const k = e.kind === 'wikilink' ? 0.014 : (e.kind === 'hebbian' ? 0.009 : 0.0025);
      const f = (d - ideal) * k, fx = (dx / d) * f, fy = (dy / d) * f;
      a.vx += fx; a.vy += fy; b.vx -= fx; b.vy -= fy;
    }
    for (const n of nodes) {
      if (n === G.dragNode) continue;
      n.vx *= 0.84; n.vy *= 0.84;
      n.x += Math.max(-14, Math.min(14, n.vx)) * G.energy;
      n.y += Math.max(-14, Math.min(14, n.vy)) * G.energy;
    }
    G.energy *= 0.985;
  } else {
    G.energy = 0;
  }
  const dpr = cv.width / Math.max(1, cv.clientWidth);
  ctx.save(); ctx.setTransform(1,0,0,1,0,0); ctx.clearRect(0,0,cv.width,cv.height);
  ctx.translate(cv.width / 2 + G.cam.x * dpr, cv.height / 2 + G.cam.y * dpr);
  ctx.scale(G.cam.k * dpr, G.cam.k * dpr);
  const focus = G.hover || G.selected;
  const focusSet = focus ? new Set([focus.id, ...(G.adj[focus.id] || [])]) : null;
  for (const e of G.edges) {
    if (!G.kinds.has(e.kind) && e.kind !== 'supersedes') continue;
    if (!vis.has(e.src) || !vis.has(e.dst)) continue;
    const a = G.byId[e.src], b = G.byId[e.dst];
    const lit = !focusSet || (focusSet.has(e.src) && focusSet.has(e.dst));
    ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
    ctx.lineWidth = (e.kind === 'hebbian' ? 1.4 : 0.9) / Math.max(0.5, G.cam.k);
    if (e.kind === 'hebbian') ctx.strokeStyle = lit ? 'rgba(91,184,160,0.52)' : 'rgba(91,184,160,0.06)';
    else if (e.kind === 'supersedes') ctx.strokeStyle = lit ? 'rgba(229,99,90,0.55)' : 'rgba(229,99,90,0.06)';
    else if (e.kind === 'co_source') ctx.strokeStyle = lit ? 'rgba(138,138,146,0.22)' : 'rgba(138,138,146,0.04)';
    else ctx.strokeStyle = lit ? 'rgba(195,200,215,0.28)' : 'rgba(195,200,215,0.05)';
    ctx.stroke();
  }
  for (const n of nodes) {
    if (!vis.has(n.id)) continue;
    const lit = !focusSet || focusSet.has(n.id);
    ctx.globalAlpha = lit ? (n.superseded ? 0.45 : 1) : 0.14;
    if (n.hebbian >= 2 && lit) {
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 4.5, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(91,184,160,0.16)'; ctx.fill();
    }
    ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fillStyle = G.branchColor[n.branch] || '#8a8a92'; ctx.fill();
    if (n.type === 'military-rule') {
      ctx.lineWidth = 1.6 / Math.max(0.5, G.cam.k); ctx.strokeStyle = '#f2f2f4'; ctx.stroke();
    }
    if (n.drift) {
      ctx.save(); ctx.setLineDash([3, 2]); ctx.lineWidth = 1.5 / Math.max(0.5, G.cam.k);
      ctx.strokeStyle = '#e0a72e'; ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 3, 0, Math.PI * 2); ctx.stroke(); ctx.restore();
    }
    if (n === G.selected || n === G.hover) {
      ctx.lineWidth = 2.2 / Math.max(0.5, G.cam.k); ctx.strokeStyle = '#5bb8a0';
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 2.5, 0, Math.PI * 2); ctx.stroke();
    }
    if ((lit && (n === focus || n.deg >= 8 || G.cam.k >= 1.35)) || (focusSet && focusSet.has(n.id) && G.cam.k >= 0.85)) {
      ctx.font = `${Math.max(9, Math.round(11 / Math.max(0.8, Math.sqrt(G.cam.k))))}px -apple-system,sans-serif`;
      ctx.fillStyle = n === focus ? '#ffffff' : 'rgba(235,235,240,0.86)';
      ctx.fillText(n.id, n.x + n.r + 4, n.y + 3.5);
    }
  }
  ctx.restore();
  if (G.energy > 0.015) G.raf = requestAnimationFrame(stepGraph);
}
</script></body></html>"""


def _serve(kb: Optional[Path], port: int, open_browser: bool) -> int:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    kb_path = Path(kb).expanduser() if kb else resolve_kb_dir()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            for k, v in (
                ("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                ("Content-Security-Policy", _CSP_HEADER), ("X-Content-Type-Options", "nosniff"),
            ):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: Any, indent: Optional[int] = None) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False, indent=indent).encode("utf-8"), "application/json; charset=utf-8")

        def _host_allowed(self) -> bool:
            p = self.server.server_port
            return (self.headers.get("Host") or "").strip().lower() in {f"127.0.0.1:{p}", f"localhost:{p}"}

        def _post_guard_error(self) -> Optional[Tuple[int, str]]:
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in {"same-origin", "none"}:
                return 403, "forbidden sec-fetch-site"
            p = self.server.server_port
            allowed = {f"http://127.0.0.1:{p}", f"http://localhost:{p}"}
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if origin and origin not in allowed:
                return 403, "forbidden origin"
            referer = (self.headers.get("Referer") or "").strip()
            if not origin and referer and not any(referer.startswith(o + "/") or referer == o for o in allowed):
                return 403, "forbidden referer"
            if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                return 415, "content-type must be application/json"
            return None

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_allowed():
                return self._send(403, b"forbidden host", "text/plain")
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                data = json.dumps(collect(kb_path, _cache_launchd=True), ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
                self._send(200, HTML.replace("__DATA__", data).encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/status.json":
                self._json(200, collect(kb_path, _cache_launchd=True), indent=2)
            elif path == "/api/models":
                cfg = _distill_config(kb_path)
                self._json(200, gateway_models(cfg.get("raw_http_url") or cfg.get("http_url") or "http://127.0.0.1:3425/v1/chat/completions"))
            elif path == "/api/notes":
                self._json(200, notes_of(kb_path, (parse_qs(urlparse(self.path).query).get("project") or [""])[0]))
            elif path == "/api/graph":
                self._json(200, graph_data(kb_path))
            elif path == "/api/note":
                slug_q = (parse_qs(urlparse(self.path).query).get("slug") or [""])[0]
                item = note_content(kb_path, slug_q)
                if item is None:
                    self._json(404, {"error": "note not found"})
                else:
                    self._json(200, item)
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_allowed():
                return self._json(403, {"error": "forbidden host"})
            route = self.path.split("?", 1)[0]
            if route not in ("/api/config", "/api/quarantine/replay", "/api/quarantine/dismiss", "/api/sim/decide"):
                return self._send(404, b"not found", "text/plain")
            err = self._post_guard_error()
            if err:
                return self._json(err[0], {"error": err[1]})
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json(400, {"error": "bad content-length"})
            if not (0 <= n <= 65536):
                return self._json(413, {"error": "payload too large"})
            try:
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return self._json(400, {"error": "bad json"})
            if not isinstance(payload, dict):
                return self._json(400, {"error": "expected object"})
            if route == "/api/config":
                res = write_config(kb_path, payload)
                res["config"] = _distill_config(kb_path)
                return self._json(200, res)
            if route == "/api/sim/decide":
                import dream_sim
                try:
                    sres = dream_sim.decide_sim_proposal(
                        kb_path,
                        str(payload.get("id") or ""),
                        status=str(payload.get("status") or ""),
                        outcome=str(payload.get("outcome") or ""),
                        lesson=str(payload.get("lesson") or ""),
                    )
                except (FileNotFoundError, KeyError) as exc:
                    return self._json(404, {"error": str(exc)})
                except (ValueError, RuntimeError, OSError) as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, "result": sres, "sim": _sim_open(kb_path)})
            import dream_compiler
            try:
                idx_raw = payload.get("index")
                indices = None if idx_raw is None else [int(idx_raw)]
                if route == "/api/quarantine/replay":
                    rid = str(payload.get("run_id") or "")
                    dry = bool(payload.get("dry_run", True))
                    qres = dream_compiler.replay_quarantine(kb_path, rid, indices=indices, dry_run=dry, include_diff=dry)
                else:
                    all_runs = bool(payload.get("all", False))
                    rid = str(payload.get("run_id") or "")
                    qres = dream_compiler.dismiss_quarantine(kb_path, rid, indices=indices, all_runs=all_runs)
            except FileNotFoundError as exc:
                return self._json(404, {"error": str(exc)})
            except (ValueError, TypeError, OSError) as exc:
                return self._json(400, {"error": str(exc)})
            snap = collect(kb_path, _cache_launchd=True)
            self._json(200, {"ok": True, "result": qres, "compiler": snap["compiler"]})

    srv = HTTPServer(("127.0.0.1", port), H)
    url = f"http://127.0.0.1:{srv.server_port}/"
    print(f"agent-dream dashboard → {url}   (Ctrl-C 停)", flush=True)
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="agent-dream 状态层（只读）")
    ap.add_argument("--kb-dir", default=str(resolve_kb_dir()))
    ap.add_argument("--json", action="store_true", help="输出状态快照 JSON")
    ap.add_argument("--serve", nargs="?", const=8765, type=int, default=None, metavar="PORT", help="本地 HTTP 服务（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="--serve 时不自动开浏览器")
    a = ap.parse_args(argv)
    return _serve(Path(a.kb_dir), a.serve, not a.no_browser) if a.serve is not None else emit_json(Path(a.kb_dir))


if __name__ == "__main__":
    sys.exit(main())
