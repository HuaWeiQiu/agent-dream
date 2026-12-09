#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified SQLite WAL runtime store (.dream/runtime.db) with seamless legacy JSON auto-migration (stdlib-only)."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import json
import os
from pathlib import Path
import random
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from dream_config import resolve_kb_dir  # noqa: E402
from dream_io import (  # noqa: E402
    atomic_write_text, load_json, now_iso, parse_iso_dt,
    safe_float, safe_int, save_json, sqlite_ro_uri,
)

SCHEMA_VERSION, DB_FILENAME, DEFAULT_MAX_RUNS = "1", "runtime.db", 200
_STATE_KV_SCALAR = ("last_run", "min_deferred_mtime")
_STATE_KV_JSON = ("deferred_keys", "deferred_paths")
_STATE_KV_ALL = (*_STATE_KV_SCALAR, *_STATE_KV_JSON, "state_extra", "state_has_sessions")

_SCHEMA_DDL = (
    "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);",
    "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);",
    "CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, data_json TEXT);",
    "CREATE TABLE IF NOT EXISTS pending (seq INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT UNIQUE);",
    "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, timestamp TEXT, data_json TEXT);",
    "CREATE TABLE IF NOT EXISTS activity_nodes (slug TEXT PRIMARY KEY, count INTEGER, strength REAL, last_accessed TEXT);",
    "CREATE TABLE IF NOT EXISTS activity_coacts (pair TEXT PRIMARY KEY, count INTEGER, strength REAL, last_coactivated TEXT);",
    "CREATE TABLE IF NOT EXISTS mined_transcripts (name TEXT PRIMARY KEY);",
    "CREATE TABLE IF NOT EXISTS session_reads (session_id TEXT, slug TEXT, seen_at TEXT, PRIMARY KEY(session_id, slug));",
    "CREATE TABLE IF NOT EXISTS salvage (id TEXT PRIMARY KEY, data_json TEXT);",
    "CREATE TABLE IF NOT EXISTS snapshots (run_id TEXT PRIMARY KEY, created_at TEXT, state TEXT, data_json TEXT);",
    """CREATE TABLE IF NOT EXISTS recall_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        source TEXT NOT NULL,
        query_preview TEXT NOT NULL,
        cwd_branch TEXT NOT NULL,
        hybrid_mode TEXT NOT NULL,
        recalled_slugs_json TEXT NOT NULL,
        read_slug TEXT NOT NULL DEFAULT '',
        top1_score REAL NOT NULL DEFAULT 0.0,
        elapsed_ms REAL NOT NULL DEFAULT 0.0
    );""",
    "CREATE INDEX IF NOT EXISTS idx_recall_events_ts ON recall_events(ts);",
)
_TABLES = (
    "meta", "kv", "sessions", "pending", "runs", "activity_nodes",
    "activity_coacts", "mined_transcripts", "session_reads", "salvage", "snapshots",
    "recall_events",
)
_LEGACY_RELS: Dict[str, Tuple[str, ...]] = {
    "state": ("state.json",),
    "pending": ("pending.json",),
    "status": ("last-auto-run.json",),
    "runs": ("runs.jsonl",),
    "activity": ("brain_activity.json",),
    "salvage": ("salvage.json",),
    "snapshots": ("history", "index.json"),
}


def db_path(kb_dir: Path) -> Path:
    return Path(kb_dir) / ".dream" / DB_FILENAME


def _legacy_path(kb_dir: Path, section: str) -> Path:
    return Path(kb_dir).joinpath(".dream", *_LEGACY_RELS[section])


def _mirror_enabled() -> bool:
    return os.environ.get("DREAM_LEGACY_JSON_MIRROR", "1").strip() != "0"


def _file_sig(path: Path) -> Optional[str]:
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return None


def _dumps_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _retry_locked(fn: Callable[[], Any], retries: int = 16) -> Any:
    for attempt in range(retries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or attempt == retries - 1:
                raise
            time.sleep(min(0.12, 0.004 * (1.5 ** attempt)) * (0.75 + 0.5 * random.random()))
    raise RuntimeError("unreachable")


def _connect_rw(kb_dir: Path) -> sqlite3.Connection:
    p = db_path(kb_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        _retry_locked(lambda: conn.execute("PRAGMA journal_mode=WAL"))
        try:
            row = conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
            needs_init = row is None or row[0] != SCHEMA_VERSION
        except sqlite3.OperationalError:
            needs_init = True
        if needs_init:
            def _init_schema() -> None:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in _SCHEMA_DDL:
                        conn.execute(stmt)
                    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            _retry_locked(_init_schema)
        return conn
    except Exception:
        conn.close()
        raise


def _connect_ro(kb_dir: Path) -> Optional[sqlite3.Connection]:
    p = db_path(kb_dir)
    if not p.is_file():
        return None
    uri = sqlite_ro_uri(p)
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.execute("PRAGMA busy_timeout=2000")
        return conn
    except sqlite3.Error:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            conn = None
        if not Path(f"{p}-wal").exists() and not Path(f"{p}-shm").exists():
            try:
                conn = sqlite3.connect(f"{uri}&immutable=1", uri=True, timeout=2.0)
                conn.execute("PRAGMA busy_timeout=2000")
                return conn
            except sqlite3.Error:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
        return None


@contextmanager
def _write_tx(kb_dir: Path) -> Iterator[sqlite3.Connection]:
    conn = _connect_rw(kb_dir)
    try:
        _retry_locked(lambda: conn.execute("BEGIN IMMEDIATE"))
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    try:
        row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return str(row[0]) if row and row[0] is not None else None
    except sqlite3.OperationalError:
        return None


def _set_meta(conn: sqlite3.Connection, key: str, val: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, val))


def _sync_legacy_if_newer(
    conn: sqlite3.Connection, kb_dir: Path, section: str, legacy_path: Path,
    import_fn: Callable[[sqlite3.Connection, Path], bool], *, in_tx: bool = False,
) -> bool:
    sig, mkey = _file_sig(legacy_path), f"legacy_sig_{section}"
    if sig is None or _get_meta(conn, mkey) == sig:
        return False
    if in_tx:
        if not import_fn(conn, legacy_path):
            return False
        _set_meta(conn, mkey, sig)
        return True

    def _do_import() -> bool:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur_sig = _file_sig(legacy_path)
            if cur_sig is None or _get_meta(conn, mkey) == cur_sig:
                conn.execute("COMMIT")
                return False
            if not import_fn(conn, legacy_path):
                conn.execute("ROLLBACK")
                return False
            _set_meta(conn, mkey, cur_sig)
            conn.execute("COMMIT")
            return True
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return bool(_retry_locked(_do_import))


def _after_write_mirror(conn: sqlite3.Connection, section: str, legacy_path: Path, write_fn: Callable[[Path], None]) -> None:
    if _mirror_enabled():
        write_fn(legacy_path)
    if (sig := _file_sig(legacy_path)) is not None:
        _set_meta(conn, f"legacy_sig_{section}", sig)


def _load_section(
    kb_dir: Path, section: str, read_db_fn: Callable[[sqlite3.Connection], Any],
    import_fn: Callable[[sqlite3.Connection, Path], bool], legacy_strict_fn: Callable[[Path], Optional[Any]],
    empty_factory: Callable[[], Any], *, readonly: bool = False,
) -> Any:
    legacy = _legacy_path(kb_dir, section)
    if readonly:
        conn = _connect_ro(kb_dir)
        if conn is None:
            parsed = legacy_strict_fn(legacy) if legacy.is_file() else None
            return empty_factory() if parsed is None else parsed
        try:
            sig = _file_sig(legacy)
            if sig is not None and _get_meta(conn, f"legacy_sig_{section}") != sig:
                parsed = legacy_strict_fn(legacy)
                if parsed is not None:
                    return parsed
            return read_db_fn(conn)
        except sqlite3.Error:
            parsed = legacy_strict_fn(legacy) if legacy.is_file() else None
            return empty_factory() if parsed is None else parsed
        finally:
            conn.close()
    if not db_path(kb_dir).is_file() and not legacy.is_file():
        return empty_factory()
    conn = _connect_rw(kb_dir)
    try:
        _sync_legacy_if_newer(conn, kb_dir, section, legacy, import_fn, in_tx=False)
        return read_db_fn(conn)
    finally:
        conn.close()


# --- Section Codecs ---

def _read_strict_json(path: Path) -> Tuple[bool, Any]:
    if not path.is_file():
        return False, None
    try:
        return True, json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False, None


def _parse_dict_strict(path: Path) -> Optional[Dict[str, Any]]:
    ok, raw = _read_strict_json(path)
    return raw if ok and isinstance(raw, dict) else None


def _parse_pending_strict(path: Path) -> Optional[List[str]]:
    ok, raw = _read_strict_json(path)
    return _clean_pending(raw) if ok and isinstance(raw, list) else None


def _import_state_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (data := _parse_dict_strict(path)) is None:
        return False
    _write_state_db(conn, data)
    return True


def _import_pending_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (items := _parse_pending_strict(path)) is None:
        return False
    _write_pending_db(conn, items)
    return True


def _import_status_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (data := _parse_dict_strict(path)) is None:
        return False
    _write_status_db(conn, data)
    return True


def _write_state_db(conn: sqlite3.Connection, state: Dict[str, Any]) -> None:
    conn.executemany("DELETE FROM kv WHERE k=?", [(k,) for k in _STATE_KV_ALL])
    conn.execute("DELETE FROM sessions")
    for k in _STATE_KV_SCALAR:
        if state.get(k) is not None:
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (k, str(state[k])))
    for k in _STATE_KV_JSON:
        if state.get(k) is not None:
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (k, json.dumps(state[k], ensure_ascii=False)))
    if isinstance(sessions := state.get("sessions"), dict):
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('state_has_sessions', '1')")
        if sessions:
            conn.executemany("INSERT OR REPLACE INTO sessions(key, data_json) VALUES (?, ?)", [(str(k), _dumps_compact(v)) for k, v in sessions.items()])
    extra = {k: v for k, v in state.items() if k not in (*_STATE_KV_SCALAR, *_STATE_KV_JSON, "sessions")}
    if extra:
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('state_extra', ?)", (json.dumps(extra, ensure_ascii=False),))


def _read_state_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    ph = ",".join("?" for _ in _STATE_KV_ALL)
    kv = {k: v for k, v in conn.execute(f"SELECT k, v FROM kv WHERE k IN ({ph})", _STATE_KV_ALL)}
    out: Dict[str, Any] = {}
    if "state_extra" in kv:
        try:
            if isinstance(ex := json.loads(kv["state_extra"]), dict):
                out.update(ex)
        except ValueError:
            pass
    for k in _STATE_KV_SCALAR:
        if k in kv:
            out[k] = kv[k]
    for k in _STATE_KV_JSON:
        if k in kv:
            try:
                out[k] = json.loads(kv[k])
            except ValueError:
                pass
    s_rows = conn.execute("SELECT key, data_json FROM sessions ORDER BY rowid ASC").fetchall()
    if s_rows or kv.get("state_has_sessions") == "1":
        sess: Dict[str, Any] = {}
        for sk, sv in s_rows:
            try:
                sess[sk] = json.loads(sv)
            except ValueError:
                continue
        out["sessions"] = sess
    return out


def _clean_pending(items: Any) -> List[str]:
    return list(dict.fromkeys(str(x) for x in items if str(x).strip())) if isinstance(items, (list, tuple)) else []


def _write_pending_db(conn: sqlite3.Connection, items: Sequence[str]) -> List[str]:
    clean = _clean_pending(list(items))
    conn.execute("DELETE FROM pending")
    if clean:
        conn.executemany("INSERT INTO pending(filename) VALUES (?)", [(fn,) for fn in clean])
    return clean


def _read_pending_db(conn: sqlite3.Connection) -> List[str]:
    return [r[0] for r in conn.execute("SELECT filename FROM pending ORDER BY seq ASC").fetchall()]


def _write_status_db(conn: sqlite3.Connection, payload: Dict[str, Any]) -> None:
    conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('last_auto_run', ?)", (json.dumps(payload, ensure_ascii=False),))


def _read_status_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    row = conn.execute("SELECT v FROM kv WHERE k='last_auto_run'").fetchone()
    try:
        parsed = json.loads(row[0]) if (row and row[0]) else {}
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _parse_runs_jsonl_strict(path: Path) -> Optional[List[Dict[str, Any]]]:
    if not path.is_file():
        return None
    out: List[Dict[str, Any]] = []
    non_empty = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for ln in lines:
        if not ln.strip():
            continue
        non_empty += 1
        try:
            if isinstance(obj := json.loads(ln), dict):
                out.append(obj)
        except ValueError:
            continue
    return None if (non_empty > 0 and not out) else out


def _import_runs_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    rows = _parse_runs_jsonl_strict(path)
    if rows is None:
        return False
    conn.execute("DELETE FROM runs")
    if rows:
        conn.executemany(
            "INSERT INTO runs(run_id, timestamp, data_json) VALUES (?, ?, ?)",
            [(str(r.get("run_id") or ""), str(r.get("timestamp") or ""), _dumps_compact(r)) for r in rows],
        )
    return True


def _read_runs_db(conn: sqlite3.Connection, limit: int = 20) -> List[Dict[str, Any]]:
    sql = "SELECT data_json FROM runs ORDER BY id DESC" + (" LIMIT ?" if limit > 0 else "")
    rows = conn.execute(sql, (limit,)).fetchall() if limit > 0 else conn.execute(sql).fetchall()
    out: List[Dict[str, Any]] = []
    for (raw,) in rows:
        try:
            if isinstance(obj := json.loads(raw), dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _empty_activity() -> Dict[str, Any]:
    return {"nodes": {}, "coactivations": {}, "mined_transcripts": []}


def _parse_activity_strict(path: Path) -> Optional[Dict[str, Any]]:
    raw = _parse_dict_strict(path)
    if raw is None:
        return None
    out: Dict[str, Any] = {
        "nodes": raw["nodes"] if isinstance(raw.get("nodes"), dict) else {},
        "coactivations": raw["coactivations"] if isinstance(raw.get("coactivations"), dict) else {},
        "mined_transcripts": raw["mined_transcripts"] if isinstance(raw.get("mined_transcripts"), list) else [],
    }
    if isinstance(raw.get("last_pruned"), str) and raw["last_pruned"]:
        out["last_pruned"] = raw["last_pruned"]
    return out


def _import_activity_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (data := _parse_activity_strict(path)) is None:
        return False
    _write_activity_db(conn, data)
    return True


def _write_activity_db(conn: sqlite3.Connection, activity: Dict[str, Any]) -> None:
    for tbl in ("activity_nodes", "activity_coacts", "mined_transcripts"):
        conn.execute(f"DELETE FROM {tbl}")
    conn.execute("DELETE FROM kv WHERE k='last_pruned'")
    if isinstance(nodes := activity.get("nodes"), dict) and nodes:
        conn.executemany(
            "INSERT OR REPLACE INTO activity_nodes(slug, count, strength, last_accessed) VALUES (?, ?, ?, ?)",
            [(str(s), safe_int(i.get("count"), 0), safe_float(i.get("strength"), 0.0), str(i.get("last_accessed") or "")) for s, i in nodes.items() if isinstance(i, dict)],
        )
    if isinstance(coacts := activity.get("coactivations"), dict) and coacts:
        conn.executemany(
            "INSERT OR REPLACE INTO activity_coacts(pair, count, strength, last_coactivated) VALUES (?, ?, ?, ?)",
            [(str(p), safe_int(i.get("count"), 0), safe_float(i.get("strength"), 0.0), str(i.get("last_coactivated") or "")) for p, i in coacts.items() if isinstance(i, dict)],
        )
    if isinstance(mined := activity.get("mined_transcripts"), list):
        clean_m = list(dict.fromkeys(str(m) for m in mined if isinstance(m, str) and m))
        if clean_m:
            conn.executemany("INSERT OR REPLACE INTO mined_transcripts(name) VALUES (?)", [(m,) for m in clean_m])
    if isinstance(activity.get("last_pruned"), str) and activity["last_pruned"]:
        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('last_pruned', ?)", (activity["last_pruned"],))


def _read_activity_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "nodes": {s: {"count": int(c), "strength": float(st), "last_accessed": ts} for s, c, st, ts in conn.execute("SELECT slug, count, strength, last_accessed FROM activity_nodes")},
        "coactivations": {p: {"count": int(c), "strength": float(st), "last_coactivated": ts} for p, c, st, ts in conn.execute("SELECT pair, count, strength, last_coactivated FROM activity_coacts")},
        "mined_transcripts": [r[0] for r in conn.execute("SELECT name FROM mined_transcripts ORDER BY rowid ASC")],
    }
    if (lp := conn.execute("SELECT v FROM kv WHERE k='last_pruned'").fetchone()) and lp[0]:
        out["last_pruned"] = str(lp[0])
    return out


def _parse_salvage_strict(path: Path) -> Optional[Dict[str, Any]]:
    raw = _parse_dict_strict(path)
    return raw if raw is not None and isinstance(raw.get("entries"), dict) else None


def _import_salvage_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (data := _parse_salvage_strict(path)) is None:
        return False
    _write_salvage_db(conn, data)
    return True


def _write_salvage_db(conn: sqlite3.Connection, data: Dict[str, Any]) -> None:
    entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), dict) else {}
    conn.execute("DELETE FROM salvage")
    rows = [(str(k), _dumps_compact(v)) for k, v in entries.items() if isinstance(v, dict)]
    if rows:
        conn.executemany("INSERT OR REPLACE INTO salvage(id, data_json) VALUES (?, ?)", rows)


def _read_salvage_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    entries: Dict[str, Any] = {}
    for k, raw in conn.execute("SELECT id, data_json FROM salvage ORDER BY rowid ASC"):
        try:
            if isinstance(obj := json.loads(raw), dict):
                entries[k] = obj
        except ValueError:
            continue
    return {"version": 1, "entries": entries}


def _parse_snapshots_strict(path: Path) -> Optional[Dict[str, Any]]:
    raw = _parse_dict_strict(path)
    return raw if raw is not None and isinstance(raw.get("runs"), list) else None


def _import_snapshots_legacy(conn: sqlite3.Connection, path: Path) -> bool:
    if (data := _parse_snapshots_strict(path)) is None:
        return False
    _write_snapshots_db(conn, data)
    return True


def _write_snapshots_db(conn: sqlite3.Connection, data: Dict[str, Any]) -> None:
    runs = data.get("runs") if isinstance(data, dict) and isinstance(data.get("runs"), list) else []
    conn.execute("DELETE FROM snapshots")
    rows = [(str(r["run_id"]), str(r.get("created_at") or ""), str(r.get("state") or ""), _dumps_compact(r)) for r in runs if isinstance(r, dict) and r.get("run_id")]
    if rows:
        conn.executemany("INSERT OR REPLACE INTO snapshots(run_id, created_at, state, data_json) VALUES (?, ?, ?, ?)", rows)


def _read_snapshots_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    runs: List[Dict[str, Any]] = []
    for (raw,) in conn.execute("SELECT data_json FROM snapshots ORDER BY rowid ASC"):
        try:
            if isinstance(obj := json.loads(raw), dict):
                runs.append(obj)
        except ValueError:
            continue
    return {"version": 1, "runs": runs}


# --- High-Level ACID Public APIs ---

def load_state(kb_dir: Path, *, readonly: bool = False) -> Dict[str, Any]:
    return _load_section(kb_dir, "state", _read_state_db, _import_state_legacy, _parse_dict_strict, dict, readonly=readonly)


def save_state(kb_dir: Path, state: Dict[str, Any]) -> None:
    clean = state if isinstance(state, dict) else {}
    with _write_tx(kb_dir) as conn:
        _write_state_db(conn, clean)
        _after_write_mirror(conn, "state", _legacy_path(kb_dir, "state"), lambda p: save_json(p, clean))


def load_pending(kb_dir: Path, *, readonly: bool = False) -> List[str]:
    return _load_section(kb_dir, "pending", _read_pending_db, _import_pending_legacy, _parse_pending_strict, list, readonly=readonly)


def save_pending(kb_dir: Path, items: Sequence[str]) -> List[str]:
    with _write_tx(kb_dir) as conn:
        clean = _write_pending_db(conn, items)
        _after_write_mirror(conn, "pending", _legacy_path(kb_dir, "pending"), lambda p: save_json(p, clean))
    return clean


def load_status(kb_dir: Path, *, readonly: bool = False) -> Dict[str, Any]:
    return _load_section(kb_dir, "status", _read_status_db, _import_status_legacy, _parse_dict_strict, dict, readonly=readonly)


def save_status(kb_dir: Path, payload: Dict[str, Any]) -> None:
    clean = payload if isinstance(payload, dict) else {}
    with _write_tx(kb_dir) as conn:
        _write_status_db(conn, clean)
        _after_write_mirror(conn, "status", _legacy_path(kb_dir, "status"), lambda p: save_json(p, clean))


def update_status_atomic(kb_dir: Path, updater: Callable[[Dict[str, Any]], Tuple[Dict[str, Any], Any]]) -> Any:
    legacy = _legacy_path(kb_dir, "status")
    with _write_tx(kb_dir) as conn:
        _sync_legacy_if_newer(conn, kb_dir, "status", legacy, _import_status_legacy, in_tx=True)
        new_payload, result = updater(_read_status_db(conn))
        _write_status_db(conn, new_payload)
        _after_write_mirror(conn, "status", legacy, lambda p: save_json(p, new_payload))
    return result


def append_run(kb_dir: Path, entry: Dict[str, Any], max_entries: int = DEFAULT_MAX_RUNS) -> Path:
    legacy = _legacy_path(kb_dir, "runs")
    rec = dict(entry)
    rec.setdefault("timestamp", now_iso())
    with _write_tx(kb_dir) as conn:
        _sync_legacy_if_newer(conn, kb_dir, "runs", legacy, _import_runs_legacy, in_tx=True)
        conn.execute("INSERT INTO runs(run_id, timestamp, data_json) VALUES (?, ?, ?)", (str(rec.get("run_id") or ""), str(rec.get("timestamp") or ""), _dumps_compact(rec)))
        if max_entries > 0:
            conn.execute("DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)", (max_entries,))
        if _mirror_enabled():
            lines = [r[0] for r in conn.execute("SELECT data_json FROM runs ORDER BY id ASC")]
            _after_write_mirror(conn, "runs", legacy, lambda p: atomic_write_text(p, "\n".join(lines) + "\n"))
        else:
            _after_write_mirror(conn, "runs", legacy, lambda _p: None)
    return legacy


def read_runs(kb_dir: Path, limit: int = 20, *, readonly: bool = False) -> List[Dict[str, Any]]:
    def _legacy_recent(p: Path) -> Optional[List[Dict[str, Any]]]:
        parsed = _parse_runs_jsonl_strict(p)
        if parsed is None:
            return None
        rows = list(reversed(parsed))
        return rows[:limit] if limit > 0 else rows
    return _load_section(kb_dir, "runs", lambda c: _read_runs_db(c, limit), _import_runs_legacy, _legacy_recent, list, readonly=readonly)


def load_activity(kb_dir: Path, *, readonly: bool = False) -> Dict[str, Any]:
    return _load_section(kb_dir, "activity", _read_activity_db, _import_activity_legacy, _parse_activity_strict, _empty_activity, readonly=readonly)


def save_activity(kb_dir: Path, activity: Dict[str, Any]) -> None:
    clean = activity if isinstance(activity, dict) else _empty_activity()
    with _write_tx(kb_dir) as conn:
        _write_activity_db(conn, clean)
        _after_write_mirror(conn, "activity", _legacy_path(kb_dir, "activity"), lambda p: save_json(p, _read_activity_db(conn)))


def reinforce_activity_atomic(kb_dir: Path, slugs: Sequence[str], now_iso_str: Optional[str] = None) -> Dict[str, Any]:
    clean = list(dict.fromkeys(str(s).strip() for s in slugs if s and str(s).strip()))
    ts = now_iso_str or now_iso()
    pairs = [f"{a}|{b}" for i in range(len(clean)) for j in range(i + 1, len(clean)) for a, b in (sorted((clean[i], clean[j])),)]
    legacy = _legacy_path(kb_dir, "activity")
    with _write_tx(kb_dir) as conn:
        _sync_legacy_if_newer(conn, kb_dir, "activity", legacy, _import_activity_legacy, in_tx=True)
        for slug in clean:
            conn.execute(
                "INSERT INTO activity_nodes(slug, count, strength, last_accessed) VALUES (?, 1, 1.0, ?) "
                "ON CONFLICT(slug) DO UPDATE SET count = activity_nodes.count + 1, strength = ROUND(activity_nodes.strength + 1.0, 4), last_accessed = excluded.last_accessed",
                (slug, ts),
            )
        for pair in pairs:
            conn.execute(
                "INSERT INTO activity_coacts(pair, count, strength, last_coactivated) VALUES (?, 1, 1.0, ?) "
                "ON CONFLICT(pair) DO UPDATE SET count = activity_coacts.count + 1, strength = ROUND(activity_coacts.strength + 1.0, 4), last_coactivated = excluded.last_coactivated",
                (pair, ts),
            )
        _after_write_mirror(conn, "activity", legacy, lambda p: save_json(p, _read_activity_db(conn)))
    return {"reinforced_nodes": clean, "reinforced_pairs": pairs, "timestamp": ts}


def record_session_read(
    kb_dir: Path, session_id: str, slug: str, now_iso_str: Optional[str] = None,
    *, max_age_days: int = 7, max_window: int = 20,
) -> List[str]:
    sid, ts = str(session_id or "default").strip() or "default", now_iso_str or now_iso()
    cutoff = (parse_iso_dt(ts, utc=True) or datetime.datetime.now(datetime.timezone.utc)) - datetime.timedelta(days=max_age_days)
    with _write_tx(kb_dir) as conn:
        stale = [(rs, rg) for rs, rg, rts in conn.execute("SELECT session_id, slug, seen_at FROM session_reads") if (dt := parse_iso_dt(rts, utc=True)) is not None and dt < cutoff]
        if stale:
            conn.executemany("DELETE FROM session_reads WHERE session_id=? AND slug=?", stale)
        conn.execute("INSERT INTO session_reads(session_id, slug, seen_at) VALUES (?, ?, ?) ON CONFLICT(session_id, slug) DO UPDATE SET seen_at = excluded.seen_at", (sid, slug, ts))
        rows = [r[0] for r in conn.execute("SELECT slug FROM session_reads WHERE session_id=? ORDER BY seen_at ASC, rowid ASC", (sid,))]
        if max_window > 0 and len(rows) > max_window:
            conn.executemany("DELETE FROM session_reads WHERE session_id=? AND slug=?", [(sid, s) for s in rows[:-max_window]])
            rows = rows[-max_window:]
    return rows


def load_salvage(kb_dir: Path, *, readonly: bool = False) -> Dict[str, Any]:
    return _load_section(kb_dir, "salvage", _read_salvage_db, _import_salvage_legacy, _parse_salvage_strict, lambda: {"version": 1, "entries": {}}, readonly=readonly)


def save_salvage(kb_dir: Path, data: Dict[str, Any]) -> None:
    clean = data if isinstance(data, dict) and isinstance(data.get("entries"), dict) else {"version": 1, "entries": {}}
    with _write_tx(kb_dir) as conn:
        _write_salvage_db(conn, clean)
        _after_write_mirror(conn, "salvage", _legacy_path(kb_dir, "salvage"), lambda p: save_json(p, clean))


def load_history_index(kb_dir: Path, *, readonly: bool = False) -> Dict[str, Any]:
    return _load_section(kb_dir, "snapshots", _read_snapshots_db, _import_snapshots_legacy, _parse_snapshots_strict, lambda: {"version": 1, "runs": []}, readonly=readonly)


def save_history_index(kb_dir: Path, data: Dict[str, Any]) -> None:
    clean = data if isinstance(data, dict) and isinstance(data.get("runs"), list) else {"version": 1, "runs": []}
    with _write_tx(kb_dir) as conn:
        _write_snapshots_db(conn, clean)
        _after_write_mirror(conn, "snapshots", _legacy_path(kb_dir, "snapshots"), lambda p: save_json(p, clean))


# --- Migration, Stats & CLI ---

_IMPORTERS: Dict[str, Callable[[sqlite3.Connection, Path], bool]] = {
    "state": _import_state_legacy,
    "pending": _import_pending_legacy,
    "status": _import_status_legacy,
    "runs": _import_runs_legacy,
    "activity": _import_activity_legacy,
    "salvage": _import_salvage_legacy,
    "snapshots": _import_snapshots_legacy,
}


def migrate_all(kb_dir: Path) -> Dict[str, Any]:
    kb, migrated = Path(kb_dir), []
    conn = _connect_rw(kb)
    try:
        for sec, imp in _IMPORTERS.items():
            if _sync_legacy_if_newer(conn, kb, sec, _legacy_path(kb, sec), imp, in_tx=False):
                migrated.append(sec)
        sess_dir = kb / ".dream" / "session_activations"
        if sess_dir.is_dir():
            imported = 0
            _retry_locked(lambda: conn.execute("BEGIN IMMEDIATE"))
            try:
                for p in sorted(sess_dir.glob("*.json")):
                    if not isinstance(sd := load_json(p, None), dict):
                        continue
                    sid, ts = str(sd.get("session_id") or p.stem).strip() or p.stem, str(sd.get("updated_at") or now_iso())
                    for slug in (sd.get("slugs") or []):
                        if isinstance(slug, str) and slug.strip():
                            conn.execute("INSERT OR IGNORE INTO session_reads(session_id, slug, seen_at) VALUES (?, ?, ?)", (sid, slug.strip(), ts))
                            imported += 1
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            if imported:
                migrated.append(f"session_activations({imported})")
    finally:
        conn.close()
    info = store_stats(kb, readonly=True)
    info["migrated"] = migrated
    return info


_RECALL_EVENTS_DDL = (
    """CREATE TABLE IF NOT EXISTS recall_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        source TEXT NOT NULL,
        query_preview TEXT NOT NULL,
        cwd_branch TEXT NOT NULL,
        hybrid_mode TEXT NOT NULL,
        recalled_slugs_json TEXT NOT NULL,
        read_slug TEXT NOT NULL DEFAULT '',
        top1_score REAL NOT NULL DEFAULT 0.0,
        elapsed_ms REAL NOT NULL DEFAULT 0.0
    );""",
    "CREATE INDEX IF NOT EXISTS idx_recall_events_ts ON recall_events(ts);",
)


def _ensure_recall_events_table(conn: sqlite3.Connection) -> None:
    for stmt in _RECALL_EVENTS_DDL:
        conn.execute(stmt)


def record_recall_event(
    kb_dir: Path,
    *,
    source: str,
    query_preview: str,
    cwd_branch: str = "",
    hybrid_mode: str = "bm25",
    recalled_slugs: Optional[Sequence[str]] = None,
    top1_score: float = 0.0,
    elapsed_ms: float = 0.0,
) -> Optional[int]:
    """Record an online brain recall invocation into runtime.db for hit/conversion telemetry."""
    kb = Path(kb_dir)
    slugs = [str(s).strip() for s in (recalled_slugs or []) if str(s).strip()]
    conn = _connect_rw(kb)
    try:
        def _write() -> int:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_recall_events_table(conn)
                cur = conn.execute(
                    "INSERT INTO recall_events(ts, source, query_preview, cwd_branch, hybrid_mode, recalled_slugs_json, read_slug, top1_score, elapsed_ms) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?)",
                    (
                        now_iso(utc=True),
                        str(source or "mcp")[:32],
                        str(query_preview or "")[:200],
                        str(cwd_branch or "")[:120],
                        str(hybrid_mode or "bm25")[:32],
                        _dumps_compact(slugs),
                        float(top1_score or 0.0),
                        float(elapsed_ms or 0.0),
                    ),
                )
                rowid = int(cur.lastrowid or 0)
                conn.execute("COMMIT")
                return rowid
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return _retry_locked(_write)
    finally:
        conn.close()


def mark_recall_read(kb_dir: Path, slug: str) -> bool:
    """Attribute a brain_read(slug) call back to the most recent matching recall event."""
    kb, s = Path(kb_dir), str(slug or "").strip()
    if not s or not db_path(kb).is_file():
        return False
    conn = _connect_rw(kb)
    try:
        def _write() -> bool:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_recall_events_table(conn)
                rows = conn.execute(
                    "SELECT id, recalled_slugs_json FROM recall_events WHERE read_slug = '' ORDER BY id DESC LIMIT 25"
                ).fetchall()
                target_id: Optional[int] = None
                for rid, rjson in rows:
                    try:
                        slugs = json.loads(rjson)
                    except (ValueError, TypeError):
                        slugs = []
                    if isinstance(slugs, list) and s in slugs:
                        target_id = int(rid)
                        break
                if target_id is not None:
                    conn.execute("UPDATE recall_events SET read_slug = ? WHERE id = ?", (s, target_id))
                conn.execute("COMMIT")
                return target_id is not None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return bool(_retry_locked(_write))
    finally:
        conn.close()


def summarize_recall_telemetry(
    kb_dir: Path, *, days: int = 7, readonly: bool = True
) -> Dict[str, Any]:
    """Summarize recent recall telemetry (hit rate, read conversion, latency, top zero-hit queries)."""
    from collections import Counter

    win_days = max(1, int(days))
    empty: Dict[str, Any] = {
        "days": win_days,
        "total_recalls": 0,
        "hit_recalls": 0,
        "zero_hit_count": 0,
        "zero_hit_rate": 0.0,
        "read_count": 0,
        "conversion_rate": 0.0,
        "avg_elapsed_ms": 0.0,
        "by_mode": {},
        "zero_hit_queries": [],
    }
    kb = Path(kb_dir)
    if not db_path(kb).is_file():
        return empty
    conn = _connect_ro(kb) if readonly else _connect_rw(kb)
    if conn is None:
        return empty
    try:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=win_days)
        rows = conn.execute(
            "SELECT ts, query_preview, hybrid_mode, recalled_slugs_json, read_slug, elapsed_ms "
            "FROM recall_events ORDER BY id DESC LIMIT 5000"
        ).fetchall()
    except sqlite3.Error:
        return empty
    finally:
        conn.close()

    total = hits = zero_hits = reads = 0
    sum_ms = 0.0
    by_mode: Dict[str, int] = {}
    q_counts: "Counter[str]" = Counter()
    for ts, qprev, hmode, rjson, rslug, ems in rows:
        dt = parse_iso_dt(str(ts or ""), utc=True)
        if dt is not None and dt < cutoff:
            continue
        total += 1
        sum_ms += float(ems or 0.0)
        mode_k = str(hmode or "bm25")
        by_mode[mode_k] = by_mode.get(mode_k, 0) + 1
        try:
            slugs = json.loads(rjson) if rjson else []
        except (ValueError, TypeError):
            slugs = []
        if isinstance(slugs, list) and slugs:
            hits += 1
            if str(rslug or "").strip():
                reads += 1
        else:
            zero_hits += 1
            qtxt = str(qprev or "").strip()
            if qtxt:
                q_counts[qtxt] += 1

    return {
        "days": win_days,
        "total_recalls": total,
        "hit_recalls": hits,
        "zero_hit_count": zero_hits,
        "zero_hit_rate": round(zero_hits / total, 4) if total else 0.0,
        "read_count": reads,
        "conversion_rate": round(reads / hits, 4) if hits else 0.0,
        "avg_elapsed_ms": round(sum_ms / total, 1) if total else 0.0,
        "by_mode": by_mode,
        "zero_hit_queries": [{"query": q, "count": c} for q, c in q_counts.most_common(5)],
    }


def store_stats(kb_dir: Path, *, readonly: bool = True) -> Dict[str, Any]:
    kb, p = Path(kb_dir), db_path(kb_dir)
    legacy_present = [sec for sec in _LEGACY_RELS if _legacy_path(kb, sec).is_file()]
    counts: Dict[str, int] = {}
    schema_ver, journal_mode = None, None
    if p.is_file():
        try:
            with p.open("rb") as fh:
                hdr = fh.read(20)
            if len(hdr) >= 20 and hdr[18] == 2 and hdr[19] == 2:
                journal_mode = "wal"
        except OSError:
            pass
    conn = _connect_ro(kb) if readonly else _connect_rw(kb)
    if conn is not None:
        try:
            schema_ver = _get_meta(conn, "schema_version")
            if journal_mode is None and (jm := conn.execute("PRAGMA journal_mode").fetchone()):
                journal_mode = str(jm[0])
            for tbl in _TABLES:
                try:
                    row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                    counts[tbl] = int(row[0]) if row else 0
                except sqlite3.Error:
                    counts[tbl] = 0
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return {
        "db_path": str(p), "db_exists": p.is_file(), "db_bytes": p.stat().st_size if p.is_file() else 0,
        "schema_version": schema_ver, "journal_mode": journal_mode,
        "mirror_enabled": _mirror_enabled(), "legacy_files_present": legacy_present, "counts": counts,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="agent-dream SQLite WAL 运行态存储管理工具 (.dream/runtime.db)")
    ap.add_argument("--kb-dir", default="", help="知识库目录（默认自动解析）")
    ap.add_argument("cmd", nargs="?", default="status", choices=("status", "migrate", "stats"), help="子命令")
    a = ap.parse_args(argv)
    kb = Path(a.kb_dir).expanduser() if a.kb_dir else resolve_kb_dir()
    out = migrate_all(kb) if a.cmd == "migrate" else store_stats(kb, readonly=True)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
