#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多源 Agent 会话导出器（纯标准库，零外部依赖）。"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from dream_config import default_int, resolve_kb_dir  # noqa: E402
import dream_store  # noqa: E402
from dream_io import (  # noqa: E402
    REDACT_PATTERNS, atomic_write_text as atomic_write, collect_md_files,
    infer_project_and_target, load_json as load_json_file, load_project_map,
    now_iso, parse_iso_dt, redact_secrets, safe_slug,
    save_json as save_json_file, sqlite_ro_uri, truncate_text as truncate,
)

SUPPORTED_SOURCES = ("alma", "claude", "codex", "antigravity", "kimi", "dsh", "zcode", "cursor")
DEFAULT_MAX_TOOL_CHARS, DEFAULT_MIN_TURNS, DEFAULT_MIN_CHARS, DEFAULT_CONTEXT_OVERLAP = 1200, 2, 300, 1
DEFAULT_MAX_BYTES = default_int("MAX_BYTES")
DEFAULT_MIN_IDLE_MINUTES = default_int("MIN_IDLE_MINUTES")
DEFAULT_MAX_LOOKBACK_DAYS = default_int("MAX_LOOKBACK_DAYS")
DEFAULT_MAX_SESSIONS = default_int("MAX_SESSIONS")
DEFAULT_MAX_EST_TOKENS = default_int("MAX_EST_TOKENS")
DEFAULT_MAX_SINGLE_SESSION_TOKENS = default_int("MAX_SINGLE_SESSION_TOKENS")
default_kb_dir = resolve_kb_dir

SELF_DISTILL_MARKERS = (
    "你是记忆维护与组织代理", "你是记忆目录收尾员", "你是**无状态、只读**的记忆提取器",
    "prompts/extractor_ir.zh.md", "prompts/analyzer.zh.md", "prompts/organizer.zh.md",
    "analyzer_system.md", "organizer_system.md",
)
API_ERROR_PATTERNS = (
    re.compile(r"API Error:\s*Request rejected", re.IGNORECASE),
    re.compile(r"\b(429|502|503|504)\b.*(rate limit|quota|timeout|限额|上限|rejected)", re.IGNORECASE),
    re.compile(r"您已达到每周/每月使用上限"),
)
CODEX_BOILERPLATE_PREFIXES = (
    "<environment_context>", "<skills_instructions>",
    "<permissions instructions>", "# AGENTS.md instructions",
)
_SOURCE_ROOT_SPEC: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "claude": ("CLAUDE_PROJECTS_DIR", (".claude", "projects")),
    "codex": ("CODEX_SESSIONS_DIR", (".codex", "sessions")),
    "antigravity": ("ANTIGRAVITY_BRAIN_DIR", (".gemini", "antigravity", "brain")),
    "kimi": ("KIMI_SESSIONS_DIR", (".kimi-code", "sessions")),
    "dsh": ("DSH_SESSIONS_DIR", (".dsh", "sessions")),
    "zcode": ("ZCODE_DB_PATH", (".zcode", "cli", "db", "db.sqlite")),
    "cursor": ("CURSOR_PROJECTS_DIR", (".cursor", "projects")),
}
_SOURCE_GLOBS: Dict[str, Tuple[Tuple[str, bool], ...]] = {
    "claude": (("*/*.jsonl", False),),
    "codex": (("*.jsonl", True),),
    "antigravity": (("*/.system_generated/logs/transcript.jsonl", False),),
    "kimi": (("*/*/agents/main/wire.jsonl", False),),
    "dsh": (("*/*/session.v4.jsonl.zstd", False), ("*/*/session.v4.jsonl", False)),
    "cursor": (("*/agent-transcripts/*/*.jsonl", False),),
}

CURSOR_TS_RE = re.compile(r"<timestamp>(.*?)</timestamp>", re.DOTALL)
CURSOR_USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
CURSOR_IMAGE_FILES_RE = re.compile(r"\[Image\]\s*<image_files>.*?</image_files>\s*", re.DOTALL)
_ALMA_HEARTBEAT_RE = re.compile(r"[\W_]*heartbeat[\W_]*", re.IGNORECASE)
_MD_QUOTE_LINE_RE = re.compile(r"(?m)^\s*>")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_TOOL_BLOCK_LINE_RE = re.compile(r"^\[tool(?:_use|_call)?:\s*[^\]]+\]")
_USER_TOOL_BLOCK_RE = re.compile(r"^\[(?:tool_result\]|tool(?:_use|_call)?:\s*[^\]]+\])")
_PARAGRAPH_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n+")
_TOOL_CONTINUATION_RE = re.compile(r"^\.\.\.\s*\[(?:truncated \d+ chars|previous line repeated \d+ more time\(s\))\]$")
_TURN_HEADER_SPOOF_RE = re.compile(r"(?im)^(\[[^\]]+\][ \t]+(?:user|human|assistant|system|tool_call|tool_result|tool)\b)")
_EXTERNAL_PASTE_MARKERS = ("Traceback (most recent call last):", "HTTP/1.")


@dataclass
class Turn:
    role: str
    sent_at: str
    text: str
    trust_override: str = ""


@dataclass
class SessionRecord:
    source: str
    session_id: str
    path: Path
    mtime: datetime.datetime
    cwd: str
    turns: List[Turn]
    forked_from_id: str = ""


@dataclass
class ExportItem:
    source: str
    session_id: str
    project_hint: str
    target_dir: str
    files: List[Path]
    total_bytes: int
    est_tokens: int
    turn_range: str


@dataclass
class ExportReport:
    exported: List[ExportItem]
    skipped: List[Tuple[str, str, str]]
    deferred: List[Tuple[str, str, str]]
    effective_since: Optional[datetime.datetime]


# --- Paths, formatting & filtering helpers ---

def default_source_roots() -> Dict[str, Path]:
    home = Path.home()
    return {s: Path(os.environ.get(ek) or home.joinpath(*rel)).expanduser() for s, (ek, rel) in _SOURCE_ROOT_SPEC.items()}

def file_mtime(path: Path) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone()

def estimate_tokens(text: str) -> int:
    return max(1, len(text.encode("utf-8")) // 3)

def _to_str(val: Any) -> str:
    return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)

def _ms_to_iso(ms_val: Any) -> str:
    try:
        v = float(ms_val)
        return datetime.datetime.fromtimestamp(v / 1000.0 if v > 1e12 else v, tz=datetime.timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return ""

def compress_tool_text(text: str, limit: int) -> str:
    folded: List[str] = []
    for line, grp in itertools.groupby(text.strip().splitlines()):
        folded.append(line)
        if (rep := sum(1 for _ in grp) - 1) > 0:
            folded.append(f"... [previous line repeated {rep} more time(s)]")
    return truncate("\n".join(folded), limit)

def load_ignore_patterns(kb_dir: Path) -> List[str]:
    p = kb_dir / ".dream" / "ignore"
    return [s for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if (s := ln.strip()) and not s.startswith("#")] if p.is_file() else []

def is_ignored(session: SessionRecord, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    hs = [h for h in (session.session_id, session.cwd, str(session.path), f"{session.source}://{session.session_id}") if h]
    return any(pat in h or fnmatch.fnmatch(h, pat) for pat in patterns for h in hs)


# --- Unified JSONL / turn helpers & session parsers ---

def _tool_call_turn(name: str, args: Any, ts: str, trust: str = "") -> Turn:
    return Turn("tool_call", ts, f"[{name}] {truncate(_to_str(args), 360)}", trust_override=trust)

def _tool_result_turn(text: str, ts: str, max_tool_chars: int, trust: str = "") -> Turn:
    return Turn("tool_result", ts, compress_tool_text(text, max_tool_chars), trust_override=trust)

def _make_record(
    source: str, sid: str, path: Path, cwd: str, turns: List[Turn],
    forked_from_id: str = "", mtime: Optional[datetime.datetime] = None,
) -> Optional[SessionRecord]:
    return SessionRecord(source, sid, path, mtime or file_mtime(path), cwd, turns, forked_from_id) if turns else None

def _iter_jsonl_lines(path: Path) -> Iterable[str]:
    if path.suffix == ".zstd" or path.name.endswith(".jsonl.zstd"):
        if not (zstd_bin := shutil.which("zstd")):
            return
        proc = subprocess.Popen(
            [zstd_bin, "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
        )
        assert proc.stdout is not None
        try:
            yield from proc.stdout
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            else:
                proc.wait()
        return
    with path.open(encoding="utf-8", errors="replace") as fh:
        yield from fh

def _iter_jsonl_dicts(path: Path) -> Iterable[dict]:
    for raw in _iter_jsonl_lines(path):
        if not (line := raw.strip()):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            yield rec

def _extract_typed_blocks(content: Any, max_tool_chars: int, skip_sys: bool = False) -> List[Tuple[str, str]]:
    if isinstance(content, str):
        t = content.strip()
        return [("text", t)] if t and not (skip_sys and t.startswith("<system-reminder>")) else []
    if not isinstance(content, list):
        return []
    blocks: List[Tuple[str, str]] = []
    for blk in content:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("type")
        if btype in ("text", "input_text", "output_text"):
            t = str(blk.get("text", "")).strip()
            if t and not (skip_sys and t.startswith("<system-reminder>")):
                blocks.append(("text", t))
        elif btype == "tool_use":
            blocks.append(("tool", f"[tool_use: {blk.get('name', 'tool')}] {truncate(_to_str(blk.get('input', {})), 360)}"))
        elif btype == "tool_result":
            rc = blk.get("content", "")
            if isinstance(rc, list):
                rc = "\n".join(str(x.get("text", "")) for x in rc if isinstance(x, dict))
            if rc_str := str(rc).strip():
                blocks.append(("tool", f"[tool_result]\n{compress_tool_text(rc_str, max_tool_chars)}"))
    return blocks

def _clean_cursor_user_text(raw: str) -> Tuple[str, str]:
    ts = ""
    if m_ts := CURSOR_TS_RE.search(raw):
        ts, raw = m_ts.group(1).strip(), CURSOR_TS_RE.sub("", raw)
    raw = CURSOR_IMAGE_FILES_RE.sub("", raw)
    m_q = CURSOR_USER_QUERY_RE.search(raw)
    return ts, (m_q.group(1).strip() if m_q else raw.strip())

def _emit_role_turns(turns: List[Turn], role: str, sent_at: str, blocks: List[Tuple[str, str]], clean_cursor: bool = False) -> None:
    if not blocks:
        return
    if role.strip().lower() != "user":
        if text := "\n".join(txt for _, txt in blocks):
            turns.append(Turn(role, sent_at, text))
        return
    for kind, grp in itertools.groupby(blocks, key=lambda b: b[0]):
        joined, ts = "\n".join(txt for _, txt in grp), sent_at
        if kind == "tool":
            turns.append(Turn("tool_result", ts, joined, trust_override="tool"))
        else:
            if clean_cursor:
                ext_ts, joined = _clean_cursor_user_text(joined)
                ts = ts or ext_ts
            if joined:
                turns.append(Turn("user", ts, joined))

def parse_claude_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS, include_sidechain: bool = False) -> Optional[SessionRecord]:
    turns, cwd, sid = [], path.parent.name, path.stem
    for rec in _iter_jsonl_dicts(path):
        if rec.get("isMeta") or (not include_sidechain and rec.get("isSidechain")):
            continue
        sid = str(rec["sessionId"]) if rec.get("sessionId") else sid
        cwd = str(rec["cwd"]) if rec.get("cwd") else cwd
        rtype, msg = rec.get("type"), rec.get("message")
        if rtype in ("user", "assistant") and isinstance(msg, dict):
            _emit_role_turns(turns, str(msg.get("role") or rtype), str(rec.get("timestamp", "")), _extract_typed_blocks(msg.get("content"), max_tool_chars))
    return _make_record("claude", sid, path, cwd, turns)

def _extract_codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        t for it in content
        if isinstance(it, dict) and it.get("type") in ("input_text", "output_text", "text")
        if (t := str(it.get("text", "")).strip()) and not t.startswith(CODEX_BOILERPLATE_PREFIXES)
    ).strip()

def parse_codex_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns, cwd, sid, forked = [], "", path.stem, ""
    for rec in _iter_jsonl_dicts(path):
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        rtype, ts = rec.get("type"), str(rec.get("timestamp", ""))
        if rtype == "session_meta":
            sid = str(payload.get("session_id") or payload.get("id") or sid)
            cwd = str(payload["cwd"]) if payload.get("cwd") else cwd
            forked = str(payload["forked_from_id"]) if payload.get("forked_from_id") else forked
        elif rtype == "turn_context" and payload.get("cwd") and not cwd:
            cwd = str(payload["cwd"])
        elif rtype == "response_item":
            ptype = payload.get("type")
            if ptype == "message" and (role := str(payload.get("role", ""))) in ("user", "assistant"):
                if text := _extract_codex_text(payload.get("content")):
                    turns.append(Turn(role, ts, text))
            elif ptype == "function_call":
                turns.append(_tool_call_turn(str(payload.get("name", "tool")), str(payload.get("arguments", "")), ts))
            elif ptype == "function_call_output" and (out := str(payload.get("output", "")).strip()):
                turns.append(_tool_result_turn(out, ts, max_tool_chars))
    return _make_record("codex", sid, path, cwd, turns, forked_from_id=forked)

def parse_antigravity_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    conv_id = path.parent.parent.parent.name if len(path.parents) >= 3 else path.stem
    for rec in _iter_jsonl_dicts(path):
        rtype, src, ts = rec.get("type"), rec.get("source"), str(rec.get("created_at", ""))
        if rtype == "USER_INPUT" and src == "USER_EXPLICIT" and (text := str(rec.get("content", "")).strip()):
            turns.append(Turn("user", ts, text))
        elif rtype == "PLANNER_RESPONSE":
            parts = [v for k in ("response", "content") if (v := str(rec.get(k, "")).strip())]
            for tc in (rec.get("tool_calls") if isinstance(rec.get("tool_calls"), list) else ()):
                if isinstance(tc, dict):
                    parts.append(f"[tool_call: {tc.get('name') or tc.get('tool') or 'tool'}] {truncate(_to_str(tc.get('arguments') or tc.get('args') or ''), 360)}")
            if parts:
                turns.append(Turn("assistant", ts, "\n".join(parts)))
        elif rtype == "GENERIC" and src == "MODEL" and (text := str(rec.get("content", "")).strip()):
            turns.append(_tool_result_turn(text, ts, max_tool_chars))
    return _make_record("antigravity", conv_id, path, "", turns)

def parse_kimi_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    sid = path.parent.parent.parent.name if len(path.parents) >= 4 else path.stem
    cwd = path.parent.parent.parent.parent.name if len(path.parents) >= 5 else ""
    last_sig: Optional[Tuple[str, str]] = None
    for rec in _iter_jsonl_dicts(path):
        rtype = rec.get("type")
        if rtype == "runtime.set_binding" and rec.get("workspaceId"):
            cwd = str(rec["workspaceId"])
            continue
        if rtype not in ("agent.message.appended", "context.append_message"):
            continue
        msg = rec.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("message"), dict):
            msg = msg["message"]
        if not isinstance(msg, dict) or (role := str(msg.get("role", ""))) not in ("user", "assistant", "tool"):
            continue
        if not (blocks := _extract_typed_blocks(msg.get("content"), max_tool_chars, True)):
            continue
        preview = "\n".join(txt for _, txt in blocks)
        sig = ("tool_result" if role == "tool" else role, preview[:120])
        if sig == last_sig:
            continue
        last_sig, ts = sig, _ms_to_iso(rec.get("time"))
        if role == "tool":
            turns.append(_tool_result_turn(preview, ts, max_tool_chars, trust="tool"))
        else:
            _emit_role_turns(turns, role, ts, blocks)
    return _make_record("kimi", sid, path, cwd, turns)

def parse_dsh_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS, include_sidechain: bool = False) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    sid = path.parent.name if path.name.startswith("session.") else path.stem
    cwd = path.parent.parent.name if len(path.parents) >= 3 else ""
    for rec in _iter_jsonl_dicts(path):
        rtype = rec.get("type")
        if rtype == "session":
            sid = str(rec["id"]) if rec.get("id") else sid
            cwd = str(rec["cwd"]) if rec.get("cwd") else cwd
            if not include_sidechain and int(rec.get("delegationDepth") or 0) > 0:
                return None
            continue
        data = rec.get("data")
        if not isinstance(data, dict):
            continue
        ts = _ms_to_iso(rec.get("time"))
        if rtype == "user/message":
            _emit_role_turns(turns, "user", ts, _extract_typed_blocks(data.get("content"), max_tool_chars, True))
        elif rtype in ("assistant/message", "tool/result"):
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            if parts := [txt for _, txt in _extract_typed_blocks(msg.get("content"), max_tool_chars, True)]:
                joined = "\n".join(parts)
                turns.append(Turn("assistant", ts, joined) if rtype == "assistant/message" else _tool_result_turn(joined, ts, max_tool_chars))
        elif rtype == "tool/call":
            turns.append(_tool_call_turn(str(data.get("name", "tool")), str(data.get("arguments", "")), ts))
    return _make_record("dsh", sid, path, cwd, turns)

def parse_cursor_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    cwd = next((path.parts[i - 1] for i, p in enumerate(path.parts) if p == "agent-transcripts" and i > 0), "")
    for rec in _iter_jsonl_dicts(path):
        role, msg = str(rec.get("role") or ""), rec.get("message")
        if role in ("user", "assistant") and isinstance(msg, dict):
            _emit_role_turns(turns, role, str(rec.get("timestamp") or ""), _extract_typed_blocks(msg.get("content"), max_tool_chars, True), clean_cursor=(role == "user"))
    return _make_record("cursor", path.stem, path, cwd, turns)


# --- Lazy ZCode SQLite adapter ---

def _open_zcode_meta(db_path: Path, include_sidechain: bool = False) -> Tuple[Any, List[Tuple[datetime.datetime, str, str]]]:
    import sqlite3
    if not db_path.is_file():
        return None, []
    try:
        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True)
        rows = conn.execute("SELECT id, directory, parent_id, time_updated, time_deleted FROM session ORDER BY time_updated DESC").fetchall()
    except sqlite3.Error:
        return None, []
    out: List[Tuple[datetime.datetime, str, str]] = []
    for sid, directory, parent_id, time_updated, time_deleted in rows:
        if time_deleted is not None or (not include_sidechain and parent_id) or not time_updated:
            continue
        try:
            out.append((datetime.datetime.fromtimestamp(float(time_updated) / 1000.0).astimezone(), str(sid), str(directory or "")))
        except Exception:
            continue
    return conn, out

def _load_zcode_session(
    conn: Any, db_path: Path, sid: str, directory: str, mt: datetime.datetime, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
) -> Optional[SessionRecord]:
    import sqlite3
    try:
        rows = conn.execute(
            "SELECT m.time_created, m.data, p.data FROM message m JOIN part p ON p.message_id = m.id "
            "WHERE m.session_id = ? ORDER BY m.time_created, m.sequence, p.time_created, p.sequence", (sid,),
        ).fetchall()
    except sqlite3.Error:
        return None
    turns: List[Turn] = []
    for m_ts, m_raw, p_raw in rows:
        try:
            md, pd = json.loads(m_raw), json.loads(p_raw)
        except Exception:
            continue
        if not isinstance(md, dict) or not isinstance(pd, dict) or pd.get("synthetic"):
            continue
        if isinstance(md.get("metadata"), dict) and md["metadata"].get("visibility") == "model-only":
            continue
        if (role := str(md.get("role", ""))) not in ("user", "assistant"):
            continue
        ptype, ts = pd.get("type"), _ms_to_iso(m_ts)
        if ptype == "text" and (t := str(pd.get("text", "")).strip()):
            turns.append(Turn(role, ts, t))
        elif ptype == "tool":
            state = pd.get("state") if isinstance(pd.get("state"), dict) else {}
            if state.get("input") is not None:
                turns.append(_tool_call_turn(str(pd.get("tool", "tool")), state["input"], ts))
            if tout := (state.get("output") or state.get("error")):
                turns.append(_tool_result_turn(_to_str(tout), ts, max_tool_chars))
    return _make_record("zcode", sid, db_path, directory, turns, mtime=mt)

def discover_zcode_sessions(
    db_path: Path, effective_since: Optional[datetime.datetime],
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS, include_sidechain: bool = False,
) -> List[Tuple[datetime.datetime, Optional[SessionRecord], str]]:
    conn, meta = _open_zcode_meta(db_path, include_sidechain)
    if conn is None:
        return []
    try:
        return [
            (mt, _load_zcode_session(conn, db_path, sid, d, mt, max_tool_chars), sid)
            for mt, sid, d in meta if effective_since is None or mt > effective_since
        ]
    finally:
        conn.close()


# --- Alma CLI adapter ---

def _alma_thread_mtime(meta: dict) -> Optional[datetime.datetime]:
    for key in ("updatedAt", "createdAt"):
        raw = meta.get(key)
        if isinstance(raw, str) and (s := raw.strip()) and (dt := parse_iso_dt(s)) is not None:
            return dt
        if isinstance(raw, (int, float)) and raw > 0:
            try:
                v = float(raw)
                return datetime.datetime.fromtimestamp(v / 1000.0 if v > 1e12 else v).astimezone()
            except Exception:
                continue
    return None

def _is_alma_heartbeat_title(title: str) -> bool:
    s = (title or "").strip()
    return bool(s and _ALMA_HEARTBEAT_RE.fullmatch(s))

def _alma_msg_ts(item: dict) -> str:
    msg = item.get("message") if isinstance(item.get("message"), dict) else None
    for src in ((item, msg) if msg is not None else (item,)):
        for key in ("createdAt", "updatedAt", "timestamp"):
            raw = src.get(key)
            if isinstance(raw, (int, float)) and raw > 0:
                return _ms_to_iso(raw)
            if isinstance(raw, str) and (s := raw.strip()) and (key == "timestamp" or parse_iso_dt(s) is not None):
                return s
    return ""

def _resolve_alma_bin() -> Optional[str]:
    env_bin = os.environ.get("ALMA_BIN")
    return (env_bin.strip() or None) if env_bin is not None else shutil.which("alma")

def _run_alma_json(args: Sequence[str], timeout: float) -> Any:
    if not (alma_bin := _resolve_alma_bin()):
        return None
    try:
        proc = subprocess.run([alma_bin, *args], capture_output=True, text=True, timeout=timeout, check=False)
        return json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None

def list_alma_threads(timeout: float = 15.0) -> List[dict]:
    data = _run_alma_json(["threads", "--json"], timeout)
    if isinstance(data, dict) and isinstance(data.get("threads"), list):
        data = data["threads"]
    return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []

def fetch_alma_messages(thread_id: str, page_size: int = 100, max_pages: int = 50, timeout: float = 20.0) -> List[dict]:
    if not thread_id or not _resolve_alma_bin():
        return []
    out, offset = [], 0
    for _ in range(max_pages):
        data = _run_alma_json(["thread", "messages", thread_id, str(page_size), "--full", "--offset", str(offset), "--json"], timeout)
        if isinstance(data, list):
            out.extend(m for m in data if isinstance(m, dict))
            break
        if not isinstance(data, dict):
            return []
        if not isinstance(batch := data.get("messages"), list) or not batch:
            break
        out.extend(m for m in batch if isinstance(m, dict))
        if not data.get("hasMore"):
            break
        next_off = data.get("nextOffset")
        offset = next_off if isinstance(next_off, int) and next_off > offset else offset + len(batch)
    return out

def _append_alma_tool_part(turns: List[Turn], part: dict, ptype: str, ts: str, max_tool_chars: int) -> None:
    tname = ptype[5:] if (ptype.startswith("tool-") and ptype != "tool-invocation") else str(part.get("toolName") or part.get("name") or "tool")
    inp = part.get("input") if part.get("input") is not None else (part.get("rawInput") if part.get("rawInput") is not None else part.get("args"))
    if inp is not None:
        turns.append(_tool_call_turn(tname, inp, ts, trust="tool"))
    out_pieces: List[str] = []
    out_val = part.get("output") if part.get("output") is not None else part.get("result")
    if out_val is not None and out_val != "" and (os_s := _to_str(out_val).strip()):
        out_pieces.append(os_s)
    if (err_val := part.get("errorText") or part.get("error")) is not None and (es_s := _to_str(err_val).strip()):
        out_pieces.append(f"[error] {es_s}")
    if out_pieces:
        turns.append(_tool_result_turn("\n".join(out_pieces), ts, max_tool_chars, trust="tool"))

def parse_alma_messages(thread_meta: dict, raw_messages: Sequence[dict], max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    if not (tid := str(thread_meta.get("id") or "").strip()):
        return None
    mt = _alma_thread_mtime(thread_meta) or datetime.datetime.now().astimezone()
    cwd = str(thread_meta.get("cwd") or thread_meta.get("workspacePath") or "").strip()
    forked = str(thread_meta.get("parentThreadId") or "").strip()
    turns: List[Turn] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        msg = item.get("message") if isinstance(item.get("message"), dict) else item
        if (role := str(msg.get("role") or "").strip().lower()) not in ("user", "assistant"):
            continue
        ts, parts = _alma_msg_ts(item), msg.get("parts")
        if isinstance(parts, list) and parts:
            text_buf: List[str] = []
            def _flush() -> None:
                if text_buf:
                    if joined := "\n".join(text_buf).strip():
                        turns.append(Turn(role, ts, joined))
                    text_buf.clear()
            for part in parts:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").strip()
                if ptype in ("reasoning", "step-start", "step-finish"):
                    continue
                if ptype in ("text", "input_text", "output_text"):
                    if t := str(part.get("text") or "").strip():
                        text_buf.append(t)
                elif ptype.startswith("tool-") or ptype in ("tool-invocation", "dynamic-tool", "tool_use"):
                    _flush()
                    _append_alma_tool_part(turns, part, ptype, ts, max_tool_chars)
            _flush()
        else:
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                turns.append(Turn(role, ts, content.strip()))
            elif isinstance(content, list):
                _emit_role_turns(turns, role, ts, _extract_typed_blocks(content, max_tool_chars, True))
    return _make_record("alma", tid, Path(f"alma://{tid}"), cwd, turns, forked_from_id=forked, mtime=mt)

def fetch_alma_session(thread_meta: dict, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    tid = str(thread_meta.get("id") or "").strip()
    raw = fetch_alma_messages(tid) if tid else []
    return parse_alma_messages(thread_meta, raw, max_tool_chars=max_tool_chars) if raw else None


# --- Table-driven discovery & parser dispatch ---

_FILE_PARSERS: Dict[str, Tuple[Callable[..., Optional[SessionRecord]], bool]] = {
    "claude": (parse_claude_session, True), "codex": (parse_codex_session, False),
    "antigravity": (parse_antigravity_session, False), "kimi": (parse_kimi_session, False),
    "dsh": (parse_dsh_session, True), "cursor": (parse_cursor_session, False),
}

def discover_source_files(source: str, roots: Dict[str, Path], include_sidechain: bool = False) -> List[Path]:
    root = roots.get(source)
    if not root or not root.is_dir() or source not in _SOURCE_GLOBS:
        return []
    files: List[Path] = []
    for pat, rec in _SOURCE_GLOBS[source]:
        files.extend(root.rglob(pat) if rec else root.glob(pat))
    if source == "cursor" and include_sidechain:
        files.extend(root.glob("*/agent-transcripts/*/subagents/*.jsonl"))
    return sorted(files)

def parse_session(source: str, path: Path, max_tool_chars: int, include_sidechain: bool = False) -> Optional[SessionRecord]:
    if not (entry := _FILE_PARSERS.get(source)):
        return None
    fn, sc = entry
    return fn(path, max_tool_chars=max_tool_chars, include_sidechain=include_sidechain) if sc else fn(path, max_tool_chars=max_tool_chars)


# --- Quality, dedup, trust classification, slicing & cached rendering ---

def turns_fingerprint(turns: Sequence[Turn]) -> str:
    h = hashlib.sha256()
    for t in turns:
        h.update(f"{t.role}|{t.sent_at}|{t.text}\n".encode("utf-8"))
    return h.hexdigest()

def is_self_distillation(turns: Sequence[Turn]) -> bool:
    user_turns = (t for t in turns if t.role == "user")
    return any(any(m in t.text for m in SELF_DISTILL_MARKERS) for t in itertools.islice(user_turns, 3))

def is_error_only_session(turns: Sequence[Turn]) -> bool:
    aturns = [t for t in turns if t.role == "assistant"]
    return bool(aturns) and all(any(p.search(t.text) for p in API_ERROR_PATTERNS) for t in aturns)

def low_value_reason(turns: Sequence[Turn], min_turns: int, min_chars: int, is_delta: bool = False) -> Optional[str]:
    dialogue = [t for t in turns if t.role in ("user", "assistant")]
    if not dialogue or (not is_delta and not any(t.role == "user" for t in dialogue)):
        return "no-user-dialogue"
    if is_error_only_session(dialogue):
        return "api-error-only"
    eff_turns, eff_chars = (1, min(150, min_chars)) if is_delta else (min_turns, min_chars)
    if len(dialogue) < eff_turns:
        return f"too-few-turns ({len(dialogue)}<{eff_turns})"
    total_chars = sum(len(t.text) for t in dialogue)
    return f"too-short ({total_chars}<{eff_chars} chars)" if total_chars < eff_chars else None

def select_turn_slice(
    session: SessionRecord, prev_cursor: Optional[dict], parent_cursor: Optional[dict],
    effective_since: Optional[datetime.datetime], context_overlap: int = DEFAULT_CONTEXT_OVERLAP,
) -> Tuple[int, int, int]:
    total, prev_count = len(session.turns), 0
    for cur in (prev_cursor, parent_cursor):
        if isinstance(cur, dict) and isinstance(cur.get("turn_count"), int):
            prev_count = min(cur["turn_count"], total)
            break
    if prev_count > 0:
        return max(0, prev_count - context_overlap), prev_count, total
    if effective_since is not None:
        for idx, t in enumerate(session.turns):
            if (dt := parse_iso_dt(t.sent_at)) is not None and dt > effective_since:
                return (max(0, idx - max(2, context_overlap)), idx, total) if idx > 2 else (0, 0, total)
    return 0, 0, total

def _has_large_code_fence(text: str, min_lines: int = 6) -> bool:
    fc, flen, body = "", 0, 0
    for line in text.splitlines():
        if not fc:
            if m := _FENCE_OPEN_RE.match(line):
                fc, flen, body = m.group(1)[0], len(m.group(1)), 0
        elif len(s := line.strip()) >= flen and set(s) == {fc}:
            if body >= min_lines:
                return True
            fc, flen, body = "", 0, 0
        else:
            body += 1
    return bool(fc) and body >= min_lines

def classify_turn_trust(role: str, text: str) -> str:
    norm_role = (role or "").strip().lower()
    if norm_role in ("tool", "tool_call", "tool_result"):
        return "tool"
    if norm_role == "user":
        if paragraphs := [p.strip() for p in _PARAGRAPH_SPLIT_RE.split(text) if p.strip()]:
            flags = [bool(_USER_TOOL_BLOCK_RE.match(p)) for p in paragraphs]
            if all(flags):
                return "tool"
            if any(flags) or any(_USER_TOOL_BLOCK_RE.match(ln.strip()) for ln in text.splitlines() if ln.strip()):
                return "owner+quoted"
        if (
            "<pasted_content" in text.lower() or _MD_QUOTE_LINE_RE.search(text) is not None
            or any(m in text for m in _EXTERNAL_PASTE_MARKERS) or _has_large_code_fence(text, 6)
        ):
            return "owner+quoted"
        return "owner"
    if norm_role == "assistant":
        saw_tool = False
        for ln in (s for raw in text.splitlines() if (s := raw.strip())):
            if _TOOL_BLOCK_LINE_RE.match(ln):
                saw_tool = True
            elif not (saw_tool and _TOOL_CONTINUATION_RE.match(ln)):
                return "assistant"
        return "tool" if saw_tool else "assistant"
    return "external"

def _render_turn_block(
    session: SessionRecord, idx: int, new_start: int, redact: bool, cache: Optional[Dict[int, str]] = None,
) -> str:
    if cache is not None and idx in cache:
        return cache[idx]
    t = session.turns[idx]
    text = redact_secrets(t.text) if redact else t.text
    trust = t.trust_override or classify_turn_trust(t.role, text)
    safe_body = _TURN_HEADER_SPOOF_RE.sub(r"| \1", text) if "[" in text else text
    anchor = " [context-anchor]" if idx < new_start else ""
    ts_part = f" — sent-at: {t.sent_at}" if t.sent_at else ""
    block = f"[{session.source}-{idx + 1}] {t.role} [trust={trust}]{anchor}{ts_part}\n{safe_body}\n\n"
    if cache is not None:
        cache[idx] = block
    return block

def find_budget_end_turn(
    session: SessionRecord, render_start: int, new_start: int, max_tokens: int, redact: bool,
    _cache: Optional[Dict[int, str]] = None, header_tokens: int = 150,
) -> int:
    total = len(session.turns)
    if max_tokens <= 0:
        return total
    used = header_tokens + sum(estimate_tokens(_render_turn_block(session, i, new_start, redact, _cache)) for i in range(render_start, new_start))
    end_idx = new_start
    for idx in range(new_start, total):
        t_tok = estimate_tokens(_render_turn_block(session, idx, new_start, redact, _cache))
        if used + t_tok > max_tokens:
            break
        used, end_idx = used + t_tok, idx + 1
    return end_idx

def _build_base_header(session: SessionRecord, new_start: int, eff_end: int, project_hint: str, target_dir: str) -> str:
    total = len(session.turns)
    rem = f", remaining={total - eff_end}" if eff_end < total else ""
    lines = [
        f"SOURCE: {session.source}", f"SESSION_ID: {session.session_id}",
        f"PROJECT_HINT: {project_hint}", f"TARGET_DIR: {target_dir}", f"ORIGIN_FILE: {session.path}",
    ]
    if session.cwd:
        lines.append(f"CWD: {session.cwd}")
    lines.extend([f"TURNS: {new_start + 1}-{eff_end} (total={total}{rem})", f"UPDATED_AT: {session.mtime.isoformat(timespec='seconds')}", f"EXPORTED_AT: {now_iso()}"])
    return "\n".join(lines) + "\n\n"

def render_chunks(
    session: SessionRecord, render_start: int, new_start: int, project_hint: str, target_dir: str,
    max_bytes: int, redact: bool, end_turn: Optional[int] = None, _cache: Optional[Dict[int, str]] = None,
) -> List[str]:
    total = len(session.turns)
    eff_end = total if end_turn is None else min(total, max(new_start, end_turn))
    base_header = _build_base_header(session, new_start, eff_end, project_hint, target_dir)
    blocks = [_render_turn_block(session, i, new_start, redact, _cache) for i in range(render_start, eff_end)]
    if max_bytes <= 0:
        return [(base_header + "".join(blocks)).rstrip() + "\n"]
    hdr_bytes = len(base_header.encode("utf-8"))
    chunks: List[List[str]] = []
    cur, cur_bytes = [], hdr_bytes
    for block in blocks:
        b_len = len(block.encode("utf-8"))
        if cur and cur_bytes + b_len > max_bytes:
            chunks.append(cur)
            cur, cur_bytes = [block], hdr_bytes + b_len
        else:
            cur.append(block)
            cur_bytes += b_len
    if cur:
        chunks.append(cur)
    n = len(chunks)
    return [((f"PART: {i}/{n}\n" if n > 1 else "") + base_header + "".join(pb)).rstrip() + "\n" for i, pb in enumerate(chunks, 1)]

def _session_filename_slug(raw_sid: str) -> str:
    cleaned = safe_slug(raw_sid, max_len=256)
    return cleaned if len(cleaned) <= 16 else f"{safe_slug(raw_sid, max_len=10)}-{hashlib.sha256(raw_sid.encode('utf-8')).hexdigest()[:6]}"

def build_output_paths(
    out_dir: Path, session: SessionRecord, new_start: int, total_turns: int, num_parts: int, end_turn: Optional[int] = None,
) -> List[Path]:
    eff_end = total_turns if end_turn is None else end_turn
    delta = f".turns{new_start + 1}-{eff_end}" if (new_start > 0 or eff_end < total_turns) else ""
    stem = f"{session.mtime.strftime('%Y-%m-%d')}-{session.source}-{_session_filename_slug(session.session_id)}{delta}"
    return [out_dir / f"{stem}.txt"] if num_parts == 1 else [out_dir / f"{stem}.part{i}of{num_parts}.txt" for i in range(1, num_parts + 1)]


# --- Pending queue & State management ---

def pending_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "pending.json"

def state_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "state.json"

def load_pending(kb_dir: Path) -> List[str]:
    return dream_store.load_pending(kb_dir)

def add_pending(kb_dir: Path, filenames: Sequence[str]) -> List[str]:
    cur = load_pending(kb_dir)
    for fn in filenames:
        if fn and fn not in cur:
            cur.append(fn)
    dream_store.save_pending(kb_dir, cur)
    return cur

def complete_pending(kb_dir: Path, targets: Sequence[str], advance_when_empty: bool = True) -> Tuple[List[str], bool]:
    cur = load_pending(kb_dir)
    done_set = {Path(t).name for t in targets}
    remaining = [] if not targets else [f for f in cur if Path(f).name not in done_set and f not in done_set]
    dream_store.save_pending(kb_dir, remaining)
    if advance_when_empty and not remaining:
        st = dream_store.load_state(kb_dir)
        st = st if isinstance(st, dict) else {}
        st["last_run"] = now_iso()
        dream_store.save_state(kb_dir, st)
        return remaining, True
    return remaining, False


# --- Main export orchestration ---

def compute_effective_since(since_arg: Optional[str], state: dict, max_lookback_days: int, now: datetime.datetime) -> Optional[datetime.datetime]:
    if since_arg:
        if since_arg.lower() == "all":
            return None
        if (parsed := parse_iso_dt(since_arg)) is None:
            raise ValueError(f"invalid --since ISO timestamp: {since_arg!r}")
        return parsed
    last_run = parse_iso_dt(str(state.get("last_run", "")))
    if max_lookback_days > 0:
        floor = now - datetime.timedelta(days=max_lookback_days)
        if last_run is None or last_run < floor:
            return floor
    return last_run

def _collect_carryover_sets(state: dict, sessions_cursor: Dict[str, Any]) -> Tuple[Set[str], Set[str], Dict[str, datetime.datetime]]:
    keys: Set[str] = {str(k) for k in (state.get("deferred_keys") or ()) if k}
    raw_dp = state.get("deferred_paths")
    paths: Set[str] = {str(v) for v in (raw_dp.values() if isinstance(raw_dp, dict) else (raw_dp or ())) if v}
    incomp: Dict[str, datetime.datetime] = {}
    for k, v in sessions_cursor.items():
        if not isinstance(v, dict) or v.get("sha256") != "":
            continue
        keys.add(str(k))
        if v.get("path"):
            paths.add(str(v["path"]))
        elif ":" in str(k) and (dt := parse_iso_dt(str(v.get("updated_at") or ""))) is not None:
            src = str(k).split(":", 1)[0]
            if src not in incomp or dt < incomp[src]:
                incomp[src] = dt
    return keys, paths, incomp

def export_sessions(
    kb_dir: Path, sources: Sequence[str], since_arg: Optional[str] = None,
    roots: Optional[Dict[str, Path]] = None, dry_run: bool = False,
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS, max_bytes: int = DEFAULT_MAX_BYTES,
    min_idle_minutes: int = DEFAULT_MIN_IDLE_MINUTES, max_lookback_days: int = DEFAULT_MAX_LOOKBACK_DAYS,
    max_sessions: int = DEFAULT_MAX_SESSIONS, max_est_tokens: int = DEFAULT_MAX_EST_TOKENS,
    max_single_session_tokens: int = DEFAULT_MAX_SINGLE_SESSION_TOKENS,
    min_turns: int = DEFAULT_MIN_TURNS, min_chars: int = DEFAULT_MIN_CHARS,
    include_sidechain: bool = False, redact: bool = True,
    exclude_ids: Optional[Sequence[str]] = None, now: Optional[datetime.datetime] = None,
) -> ExportReport:
    now, roots = now or datetime.datetime.now().astimezone(), roots or default_source_roots()
    out_dir = kb_dir / ".dream" / "transcripts"
    raw_state = dream_store.load_state(kb_dir)
    state: Dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
    sessions_cursor: Dict[str, Any] = state.get("sessions") if isinstance(state.get("sessions"), dict) else {}

    effective_since = compute_effective_since(since_arg, state, max_lookback_days, now)
    ignore_patterns, project_map = load_ignore_patterns(kb_dir), load_project_map(kb_dir)
    excluded = set(exclude_ids or ())
    if env_hb := (os.environ.get("HEARTBEAT_THREAD") or "").strip():
        excluded.add(env_hb)

    carry_keys, carry_paths, incomp = _collect_carryover_sets(state, sessions_cursor)
    active_sources = [s for s in sources if s in SUPPORTED_SOURCES]
    active_set = set(active_sources)
    exported: List[ExportItem] = []
    skipped: List[Tuple[str, str, str]] = []
    deferred: List[Tuple[str, str, str]] = []
    candidates: List[Tuple[datetime.datetime, str, Optional[Path], str, Any, bool]] = []
    zcode_conn = None

    def _keep(src: str, fid: str, path: Optional[Path], mt: datetime.datetime) -> Tuple[bool, bool]:
        is_carry = f"{src}:{fid}" in carry_keys or (path is not None and str(path) in carry_paths)
        if not is_carry and src in incomp and mt >= incomp[src] - datetime.timedelta(seconds=1):
            is_carry = True
        return (False, False) if (effective_since is not None and mt <= effective_since and not is_carry) else (True, is_carry)

    def _discover_local() -> List[Tuple[datetime.datetime, str, Optional[Path], str, Any, bool]]:
        nonlocal zcode_conn
        found: List[Tuple[datetime.datetime, str, Optional[Path], str, Any, bool]] = []
        for src in active_sources:
            if src == "alma":
                continue
            if src == "zcode":
                zdb = roots["zcode"]
                zcode_conn, zmeta = _open_zcode_meta(zdb, include_sidechain)
                for mt, sid, directory in zmeta:
                    keep, ic = _keep("zcode", sid, zdb, mt)
                    if keep:
                        found.append((mt, "zcode", zdb, sid, directory, ic))
                continue
            for path in discover_source_files(src, roots, include_sidechain):
                try:
                    mt = file_mtime(path)
                except OSError:
                    continue
                keep, ic = _keep(src, path.stem, path, mt)
                if keep:
                    found.append((mt, src, path, path.stem, None, ic))
        return found

    try:
        alma_threads: List[dict] = []
        if "alma" in active_set and len(active_set) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut = pool.submit(list_alma_threads)
                candidates.extend(_discover_local())
                alma_threads = fut.result()
        else:
            candidates.extend(_discover_local())
            if "alma" in active_set:
                alma_threads = list_alma_threads()

        for meta in alma_threads:
            tid = str(meta.get("id") or "").strip()
            if not tid or (mt := _alma_thread_mtime(meta)) is None:
                continue
            keep, ic = _keep("alma", tid, None, mt)
            if not keep:
                continue
            if tid in excluded:
                skipped.append(("alma", tid, "excluded"))
            elif _is_alma_heartbeat_title(str(meta.get("title") or "")):
                skipped.append(("alma", tid, "heartbeat-thread"))
            else:
                candidates.append((mt, "alma", None, tid, meta, ic))

        candidates.sort(key=lambda x: x[0], reverse=True)

        used_tokens, new_pending_files = 0, []
        next_def_keys: Set[str] = {k for k in (state.get("deferred_keys") or ()) if k.split(":", 1)[0] not in active_set}
        prev_dp = state.get("deferred_paths")
        next_def_paths: Dict[str, str] = {k: str(v) for k, v in prev_dp.items() if k.split(":", 1)[0] not in active_set} if isinstance(prev_dp, dict) else {}
        min_def_mt: Optional[datetime.datetime] = None

        def _mark_carry(src: str, sid: str, path: Optional[Path], mt: datetime.datetime) -> None:
            nonlocal min_def_mt
            k = f"{src}:{sid}"
            next_def_keys.add(k)
            if path is not None and src not in ("alma", "zcode"):
                next_def_paths[k] = str(path)
            if min_def_mt is None or mt < min_def_mt:
                min_def_mt = mt

        def _defer(src: str, sid: str, path: Optional[Path], mt: datetime.datetime, reason: str) -> None:
            deferred.append((src, sid, reason))
            _mark_carry(src, sid, path, mt)

        single_cap = max_single_session_tokens if max_single_session_tokens > 0 else max_est_tokens
        min_floor = min(1000, max_est_tokens, single_cap or max_est_tokens) if max_est_tokens > 0 else 0

        for mt, src, path, fid, payload, is_carry in candidates:
            if min_idle_minutes > 0 and (idle_sec := (now - mt).total_seconds()) < min_idle_minutes * 60:
                skipped.append((src, fid, f"active-cooldown ({int(idle_sec // 60)}m<{min_idle_minutes}m)"))
                _mark_carry(src, fid, path, mt)
                continue

            if src in ("alma", "zcode"):
                if fid in excluded:
                    skipped.append((src, fid, "excluded"))
                    continue
                if max_sessions > 0 and len(exported) >= max_sessions:
                    _defer(src, fid, path, mt, f"max-sessions ({max_sessions})")
                    continue
                if max_est_tokens > 0 and used_tokens > 0 and (max_est_tokens - used_tokens) < min_floor:
                    _defer(src, fid, path, mt, f"token-budget ({used_tokens}/{max_est_tokens})")
                    continue
                session = fetch_alma_session(payload, max_tool_chars) if src == "alma" else _load_zcode_session(zcode_conn, path, fid, str(payload), mt, max_tool_chars)
            else:
                assert path is not None
                session = parse_session(src, path, max_tool_chars, include_sidechain)

            if session is None:
                skipped.append((src, fid, "empty"))
                continue
            skip_reason = (
                "excluded" if session.session_id in excluded else
                "ignored-by-.dream/ignore" if is_ignored(session, ignore_patterns) else
                "self-distillation" if is_self_distillation(session.turns) else None
            )
            if skip_reason:
                skipped.append((src, session.session_id, skip_reason))
                continue

            key, fp = f"{src}:{session.session_id}", turns_fingerprint(session.turns)
            prev_cursor = sessions_cursor.get(key)
            if isinstance(prev_cursor, dict) and prev_cursor.get("sha256") == fp:
                skipped.append((src, session.session_id, "unchanged-fingerprint"))
                continue

            parent_cursor = sessions_cursor.get(f"{src}:{session.forked_from_id}") if session.forked_from_id else None
            slice_since = None if (is_carry and not isinstance(prev_cursor, dict)) else effective_since
            render_start, new_start, total_turns = select_turn_slice(session, prev_cursor, parent_cursor, slice_since)
            if not (new_turns := session.turns[new_start:]):
                skipped.append((src, session.session_id, "no-new-turns"))
                continue
            if reason := low_value_reason(new_turns, min_turns, min_chars, is_delta=(new_start > 0)):
                skipped.append((src, session.session_id, reason))
                if not dry_run and isinstance(prev_cursor, dict) and prev_cursor.get("sha256") == "":
                    prev_cursor["sha256"], prev_cursor["turn_count"] = fp, total_turns
                continue
            if max_sessions > 0 and len(exported) >= max_sessions:
                _defer(src, session.session_id, path, mt, f"max-sessions ({max_sessions})")
                continue

            project_hint, target_dir = infer_project_and_target(session.cwd, kb_dir, project_map)
            rem_budget = (max_est_tokens - used_tokens) if max_est_tokens > 0 else 0
            effective_cap = min(single_cap, rem_budget) if (single_cap > 0 and rem_budget > 0) else (single_cap or rem_budget)

            block_cache: Dict[int, str] = {}
            end_turn = total_turns
            if effective_cap > 0:
                hdr_est = max(80, estimate_tokens(_build_base_header(session, new_start, total_turns, project_hint, target_dir)))
                sliced_end = find_budget_end_turn(session, render_start, new_start, effective_cap, redact, _cache=block_cache, header_tokens=hdr_est)
                if sliced_end < total_turns:
                    if max_est_tokens > 0 and rem_budget < min(1000, single_cap or 1000) and used_tokens > 0:
                        _defer(src, session.session_id, path, mt, f"token-budget ({used_tokens}/{max_est_tokens})")
                        continue
                    if sliced_end <= new_start:
                        if used_tokens == 0:
                            sliced_end = new_start + 1  # M10: emit 1 oversized turn to avoid deadlock
                        else:
                            _defer(src, session.session_id, path, mt, f"single-session-over-budget (cap={effective_cap})")
                            continue
                    end_turn = sliced_end
                    if end_turn < total_turns:
                        _defer(src, session.session_id, path, mt, f"partial-slice-remaining ({end_turn}/{total_turns}, {total_turns - end_turn} turns left)")

            chunks = render_chunks(session, render_start, new_start, project_hint, target_dir, max_bytes, redact, end_turn=end_turn, _cache=block_cache)
            chunk_tokens = sum(estimate_tokens(c) for c in chunks)
            chunk_bytes = sum(len(c.encode("utf-8")) for c in chunks)
            dests = build_output_paths(out_dir, session, new_start, total_turns, len(chunks), end_turn=end_turn)

            if not dry_run:
                for dest, content in zip(dests, chunks):
                    atomic_write(dest, content)
                    new_pending_files.append(dest.name)
                sessions_cursor[key] = {
                    "turn_count": end_turn, "sha256": fp if end_turn >= total_turns else "",
                    "project_hint": project_hint, "last_files": [d.name for d in dests],
                    "updated_at": session.mtime.isoformat(timespec="seconds"), "path": str(session.path),
                }

            used_tokens += chunk_tokens
            exported.append(ExportItem(src, session.session_id, project_hint, target_dir, dests, chunk_bytes, chunk_tokens, f"{new_start + 1}-{end_turn}/{total_turns}"))

        for k, v in sessions_cursor.items():
            if isinstance(v, dict) and v.get("sha256") == "":
                next_def_keys.add(str(k))
                if v.get("path") and not str(k).startswith(("alma:", "zcode:")):
                    next_def_paths[str(k)] = str(v["path"])

        if not dry_run:
            updates = {
                "deferred_keys": sorted(next_def_keys) or None,
                "deferred_paths": next_def_paths or None,
                "min_deferred_mtime": min_def_mt.isoformat(timespec="seconds") if min_def_mt else None,
            }
            if exported or any(state.get(k) != v for k, v in updates.items()):
                state["sessions"] = sessions_cursor
                for k, v in updates.items():
                    if v:
                        state[k] = v
                    else:
                        state.pop(k, None)
                dream_store.save_state(kb_dir, state)
            if new_pending_files:
                add_pending(kb_dir, new_pending_files)
    finally:
        if zcode_conn is not None:
            zcode_conn.close()

    return ExportReport(exported, skipped, deferred, effective_since)


# --- Transcript retention / GC ---

def _read_frontmatter_head(path: Path, dream_yaml_mod) -> Optional[str]:
    try:
        with path.open("rb") as fh:
            head_bytes = fh.read(4096)
    except OSError:
        return None
    head = head_bytes.decode("utf-8", errors="replace")
    if not (head[1:] if head.startswith("\ufeff") else head).startswith("---"):
        return None
    fm_text, _ = dream_yaml_mod.split_frontmatter(head)
    if fm_text is not None or len(head_bytes) < 4096:
        return fm_text
    try:
        return dream_yaml_mod.split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))[0]
    except OSError:
        return None

def collect_referenced_transcripts(kb_dir: Path, transcript_names: Sequence[str]) -> Set[str]:
    if not transcript_names:
        return set()
    import dream_yaml  # noqa: E402
    base_to_actual: Dict[str, List[str]] = {}
    for name in transcript_names:
        base_to_actual.setdefault(name, []).append(name)
        if alias := (name[:-3] if name.endswith(".gz") else (name + ".gz")):
            base_to_actual.setdefault(alias, []).append(name)
    unique_cands, referenced, src_key = sorted(base_to_actual), set(), dream_yaml.norm_key("source_document")

    def _add(name: str) -> None:
        for actual in base_to_actual.get(name, (name,)):
            referenced.update((actual, actual[:-3] if actual.endswith(".gz") else (actual + ".gz")))

    for p in collect_md_files(kb_dir, include_index=True):
        fm_text = _read_frontmatter_head(p, dream_yaml)
        if not fm_text or "source" not in fm_text.lower():
            continue
        top, meta = dream_yaml.parse_frontmatter(fm_text)
        for src_val in (top.get(src_key), meta.get(src_key)):
            if not src_val or dream_yaml.is_empty_value(str(src_val)):
                continue
            raw_s = str(src_val)
            if (direct := dream_yaml.clean_scalar(raw_s).strip("`'\"")) in base_to_actual:
                _add(direct)
            else:
                for m in dream_yaml.resolve_source_documents(raw_s, unique_cands)[0]:
                    _add(m)
    return referenced

def gc_transcripts(
    kb_dir: Path, compress_days: int = 30, delete_days: int = 90,
    dry_run: bool = False, now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    import gzip
    now_dt = now or datetime.datetime.now().astimezone()
    if now_dt.tzinfo is None:
        now_dt = now_dt.astimezone()
    tr_dir = kb_dir / ".dream" / "transcripts"
    if not tr_dir.is_dir():
        return {"dry_run": dry_run, "total_scanned": 0, "protected": 0, "compressed": [], "deleted": [], "bytes_saved": 0, "bytes_freed": 0, "errors": []}

    entries = [
        p for p in sorted(tr_dir.iterdir())
        if not p.is_symlink() and p.is_file() and not p.name.startswith(".") and not p.name.endswith(".md") and ".tmp." not in p.name
    ]
    protected = collect_referenced_transcripts(kb_dir, [p.name for p in entries])
    for pf in load_pending(kb_dir):
        for cand in (pf, Path(pf).name):
            if cand:
                protected.update((cand, cand[:-3] if cand.endswith(".gz") else cand + ".gz"))

    compressed, deleted, errors, just_gz = [], [], [], set()
    protected_cnt = bytes_saved = bytes_freed = 0
    for p in entries:
        if p.name in protected:
            protected_cnt += 1
            continue
        if p.name in just_gz:
            continue
        try:
            st = p.stat()
        except OSError as exc:
            errors.append(f"{p.name}: {exc}")
            continue
        age_days = (now_dt - datetime.datetime.fromtimestamp(st.st_mtime).astimezone()).total_seconds() / 86400.0
        if p.name.endswith(".gz"):
            if delete_days > 0 and age_days >= delete_days:
                if not dry_run:
                    try:
                        p.unlink()
                    except OSError as exc:
                        errors.append(f"delete {p.name}: {exc}")
                        continue
                deleted.append(p.name)
                bytes_freed += st.st_size
        elif compress_days > 0 and age_days >= compress_days:
            gz_path = p.with_name(p.name + ".gz")
            if gz_path.exists() or gz_path.is_symlink():
                errors.append(f"compress collision {p.name}: {gz_path.name} already exists")
                continue
            if dry_run:
                compressed.append(p.name)
                just_gz.add(gz_path.name)
                continue
            tmp_gz = p.with_name(f".{p.name}.gz.tmp.{os.getpid()}")
            try:
                with p.open("rb") as src_f, tmp_gz.open("wb") as raw_out:
                    with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw_out, mtime=st.st_mtime) as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                os.utime(tmp_gz, (st.st_atime, st.st_mtime))
                gz_size = tmp_gz.stat().st_size
                os.replace(tmp_gz, gz_path)
                p.unlink()
                compressed.append(p.name)
                just_gz.add(gz_path.name)
                bytes_saved += max(0, st.st_size - gz_size)
            except OSError as exc:
                errors.append(f"compress {p.name}: {exc}")
                try:
                    tmp_gz.unlink()
                except OSError:
                    pass
    return {
        "dry_run": dry_run, "total_scanned": len(entries), "protected": protected_cnt,
        "compressed": compressed, "deleted": deleted, "bytes_saved": bytes_saved, "bytes_freed": bytes_freed, "errors": errors,
    }


_RECENT_SYS_PREFIXES = (
    "<system-reminder>", "<environment_context>", "<skills_instructions>",
    "<permissions instructions>", "# AGENTS.md instructions",
    "The user changed the approval policy", "Time sampled while preparing",
    "<SYSTEM_MESSAGE>", "<CONTEXT_SUMMARY>",
)
_USER_REQ_TAG_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)
_ADD_META_RE = re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?(?:</ADDITIONAL_METADATA>|$)", re.IGNORECASE)
_WS_COLLAPSE_RE = re.compile(r"\s+")


def _clean_recent_snippet(raw: str, max_len: int = 110) -> str:
    txt = _ADD_META_RE.sub(" ", raw or "")
    txt = _USER_REQ_TAG_RE.sub(" ", txt)
    txt = _WS_COLLAPSE_RE.sub(" ", txt).strip()
    if not txt:
        return ""
    safe = redact_secrets(txt)
    return (safe[: max_len - 1].rstrip() + "…") if len(safe) > max_len else safe


def _is_meaningful_recent_user_turn(text: str) -> bool:
    s = (text or "").strip()
    if not s or len(s) < 2:
        return False
    return not any(s.startswith(p) for p in _RECENT_SYS_PREFIXES)


def _summarize_alma_transcript(path: Path, cutoff_ts: float) -> Optional[Tuple[float, Dict[str, Any]]]:
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_mtime < cutoff_ts:
        return None
    try:
        if path.suffix == ".gz":
            import gzip
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                raw = fh.read(131072)
        else:
            raw = path.read_text(encoding="utf-8", errors="replace")[:131072]
    except OSError:
        return None
    proj = "通用"
    sid = path.stem
    u_msgs: List[str] = []
    cur_role = ""
    cur_buf: List[str] = []
    for ln in raw.splitlines():
        if ln.startswith("PROJECT_HINT:"):
            proj = ln.split(":", 1)[1].strip() or proj
        elif ln.startswith("SESSION_ID:"):
            sid = ln.split(":", 1)[1].strip() or sid
        elif ln.startswith("[") and "] user" in ln[:48]:
            if cur_role == "user" and cur_buf:
                u_msgs.append("\n".join(cur_buf))
            cur_role, cur_buf = "user", []
        elif ln.startswith("[") and ("] assistant" in ln[:56] or "] tool" in ln[:56]):
            if cur_role == "user" and cur_buf:
                u_msgs.append("\n".join(cur_buf))
            cur_role, cur_buf = "other", []
        elif cur_role == "user":
            cur_buf.append(ln)
    if cur_role == "user" and cur_buf:
        u_msgs.append("\n".join(cur_buf))
    clean_u = [_clean_recent_snippet(m) for m in u_msgs if _is_meaningful_recent_user_turn(m)]
    clean_u = [m for m in clean_u if m]
    if not clean_u:
        return None
    dt = datetime.datetime.fromtimestamp(st.st_mtime).astimezone()
    return st.st_mtime, {
        "source": "alma",
        "session_id": sid,
        "updated_at": dt.strftime("%Y-%m-%d %H:%M"),
        "project": proj,
        "turns": len(u_msgs),
        "user_turns": len(clean_u),
        "first_user": clean_u[0],
        "last_user": clean_u[-1] if len(clean_u) > 1 and clean_u[-1] != clean_u[0] else "",
    }


def collect_recent_sessions(
    kb_dir: Path,
    *,
    days: int = 2,
    limit: int = 10,
    project: str = "",
    source: str = "",
    roots: Optional[Dict[str, Path]] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Fast read-only hot-context index across local agent sessions (mtime-pruned, redacted)."""
    import time

    t0 = time.perf_counter()
    kb_root = Path(kb_dir).expanduser().resolve()
    eff_days = max(1, min(14, int(days)))
    eff_limit = max(1, min(25, int(limit)))
    now_dt = now or datetime.datetime.now().astimezone()
    cutoff_ts = now_dt.timestamp() - eff_days * 86400.0
    want_src = (source or "").strip().lower()
    want_proj = (project or "").strip().lower()
    src_roots = roots if roots is not None else default_source_roots()
    proj_map = load_project_map(kb_root)
    ignore_pats = load_ignore_patterns(kb_root)

    # 1) Cheap stat-only mtime pruning across local file sources
    candidates: List[Tuple[float, str, Optional[Path], str, str]] = []
    file_sources = [s for s in _FILE_PARSERS if not want_src or s == want_src]
    for src in file_sources:
        for p in discover_source_files(src, src_roots, include_sidechain=False):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt >= cutoff_ts:
                candidates.append((mt, src, p, "", ""))

    # 2) ZCode SQLite (read-only metadata query filtered by mtime)
    zconn = None
    zdb = src_roots.get("zcode")
    if (not want_src or want_src == "zcode") and zdb:
        zconn, zrows = _open_zcode_meta(zdb, include_sidechain=False)
        for zdt, zsid, zcwd in zrows:
            mt = zdt.timestamp()
            if mt >= cutoff_ts:
                candidates.append((mt, "zcode", zdb, zsid, zcwd))

    # 3) Recently exported Alma transcripts (zero subprocess latency)
    alma_items: List[Tuple[float, Dict[str, Any]]] = []
    if not want_src or want_src == "alma":
        tdir = kb_root / ".dream" / "transcripts"
        if tdir.is_dir():
            for tp in tdir.glob("*-alma-*.txt*"):
                res = _summarize_alma_transcript(tp, cutoff_ts)
                if res is not None:
                    alma_items.append(res)

    candidates.sort(key=lambda x: x[0], reverse=True)
    max_parse = max(eff_limit * 3, 24)
    collected: List[Tuple[float, Dict[str, Any]]] = []
    try:
        for mt, src, path, zsid, zcwd in candidates[:max_parse]:
            rec: Optional[SessionRecord] = None
            if src == "zcode" and zconn is not None and path is not None:
                rec = _load_zcode_session(zconn, path, zsid, zcwd, datetime.datetime.fromtimestamp(mt).astimezone(), max_tool_chars=160)
            elif path is not None:
                rec = parse_session(src, path, max_tool_chars=160, include_sidechain=False)
            if rec is None or not rec.turns or is_self_distillation(rec.turns) or is_ignored(rec, ignore_pats):
                continue
            proj, _ = infer_project_and_target(rec.cwd, kb_root, proj_map)
            if want_proj and want_proj not in proj.lower() and want_proj not in (rec.cwd or "").lower():
                continue
            u_turns = [_clean_recent_snippet(t.text) for t in rec.turns if t.role == "user" and _is_meaningful_recent_user_turn(t.text)]
            u_turns = [u for u in u_turns if u]
            if not u_turns:
                continue
            dt_str = datetime.datetime.fromtimestamp(mt).astimezone().strftime("%Y-%m-%d %H:%M")
            collected.append((mt, {
                "source": src,
                "session_id": rec.session_id,
                "updated_at": dt_str,
                "project": proj,
                "turns": len(rec.turns),
                "user_turns": len(u_turns),
                "first_user": u_turns[0],
                "last_user": u_turns[-1] if len(u_turns) > 1 and u_turns[-1] != u_turns[0] else "",
            }))
    finally:
        if zconn is not None:
            try:
                zconn.close()
            except Exception:
                pass

    for mt, it in alma_items:
        if want_proj and want_proj not in it["project"].lower():
            continue
        collected.append((mt, it))

    collected.sort(key=lambda x: x[0], reverse=True)
    seen_ids: set = set()
    items: List[Dict[str, Any]] = []
    for _, it in collected:
        key = (it["source"], it["session_id"])
        if key in seen_ids:
            continue
        seen_ids.add(key)
        items.append(it)
        if len(items) >= eff_limit:
            break

    return {
        "days": eff_days,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "count": len(items),
        "items": items,
    }


# --- CLI ---

def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="多源 Agent 会话导出器（防重/增量游标/冷静期/Token 预算/自动分片/脱敏/分类路由）。")
    for flag, default in (("--kb-dir", None), ("--sources", ",".join(SUPPORTED_SOURCES)), ("--since", None)):
        p.add_argument(flag, default=default)
    for flag, default in (
        ("--max-tool-chars", DEFAULT_MAX_TOOL_CHARS), ("--max-bytes", DEFAULT_MAX_BYTES),
        ("--min-idle-minutes", DEFAULT_MIN_IDLE_MINUTES), ("--max-lookback-days", DEFAULT_MAX_LOOKBACK_DAYS),
        ("--max-sessions", DEFAULT_MAX_SESSIONS), ("--max-est-tokens", DEFAULT_MAX_EST_TOKENS),
        ("--max-single-session-tokens", DEFAULT_MAX_SINGLE_SESSION_TOKENS), ("--min-turns", DEFAULT_MIN_TURNS),
        ("--min-chars", DEFAULT_MIN_CHARS), ("--compress-days", 30), ("--delete-days", 90),
    ):
        p.add_argument(flag, type=int, default=default)
    for flag in ("--dry-run", "--json-summary", "--include-sidechain", "--no-redact", "--list-pending", "--gc-transcripts", "--verbose"):
        p.add_argument(flag, action="store_true")
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument("--add-pending", nargs="+", metavar="FILE")
    p.add_argument("--complete", nargs="*", metavar="FILE")
    return p.parse_args(argv)

def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    kb_dir = Path(args.kb_dir).expanduser().resolve() if args.kb_dir else default_kb_dir()
    if args.list_pending:
        items = load_pending(kb_dir)
        for fn in items:
            print(fn)
        print(f"pending: {len(items)} file(s)")
        return 0
    if args.add_pending:
        print(f"pending: {len(add_pending(kb_dir, [Path(x).name for x in args.add_pending]))} file(s)")
        return 0
    if args.complete is not None:
        rem, adv = complete_pending(kb_dir, args.complete)
        print(f"remaining pending: {len(rem)} file(s); window_advanced={adv}")
        return 0
    if args.gc_transcripts:
        gc_res = gc_transcripts(kb_dir, max(0, args.compress_days), max(0, args.delete_days), args.dry_run)
        if args.json_summary:
            print(json.dumps(gc_res, ensure_ascii=False))
        else:
            m = "would " if args.dry_run else ""
            print(f"transcript-gc: scanned={gc_res['total_scanned']} protected={gc_res['protected']} {m}compressed={len(gc_res['compressed'])} {m}deleted={len(gc_res['deleted'])} saved={gc_res['bytes_saved']}B freed={gc_res['bytes_freed']}B")
        return 0 if not gc_res["errors"] else 1

    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    report = export_sessions(
        kb_dir=kb_dir, sources=sources, since_arg=args.since, dry_run=args.dry_run,
        max_tool_chars=args.max_tool_chars, max_bytes=args.max_bytes,
        min_idle_minutes=args.min_idle_minutes, max_lookback_days=args.max_lookback_days,
        max_sessions=args.max_sessions, max_est_tokens=args.max_est_tokens,
        max_single_session_tokens=args.max_single_session_tokens,
        min_turns=args.min_turns, min_chars=args.min_chars,
        include_sidechain=args.include_sidechain, redact=not args.no_redact, exclude_ids=args.exclude,
    )
    if args.json_summary:
        print(json.dumps({
            "dry_run": bool(args.dry_run),
            "effective_since": report.effective_since.isoformat(timespec="seconds") if report.effective_since else None,
            "sessions": len(report.exported), "files": sum(len(i.files) for i in report.exported),
            "est_tokens": sum(i.est_tokens for i in report.exported), "total_bytes": sum(i.total_bytes for i in report.exported),
            "skipped": len(report.skipped), "deferred": len(report.deferred),
            "exported_items": [
                {"source": i.source, "session_id": i.session_id, "project_hint": i.project_hint, "target_dir": i.target_dir, "files": [f.name for f in i.files], "est_tokens": i.est_tokens, "turn_range": i.turn_range}
                for i in report.exported
            ],
            "deferred_items": [{"source": s, "session_id": sid, "reason": r} for s, sid, r in report.deferred],
        }, ensure_ascii=False))
        return 0

    verb = "would export" if args.dry_run else "exported"
    for item in report.exported:
        fdesc = item.files[0].name if len(item.files) == 1 else f"{item.files[0].name} .. ({len(item.files)} parts)"
        print(f"{verb} [{item.source}] turns={item.turn_range} -> {item.target_dir} | {fdesc} ({item.total_bytes}B, ~{item.est_tokens} tok)")
    if report.deferred:
        print(f"deferred ({len(report.deferred)} over budget, will pick up next run):")
        for src, sid, reason in report.deferred:
            print(f"  - [{src}] {sid}: {reason}")
    if args.verbose and report.skipped:
        print(f"skipped ({len(report.skipped)}):")
        for src, sid, reason in report.skipped:
            print(f"  - [{src}] {sid}: {reason}")
    since_s = report.effective_since.isoformat(timespec="seconds") if report.effective_since else "all"
    print(f"total: {len(report.exported)} session(s), {sum(len(i.files) for i in report.exported)} file(s), ~{sum(i.est_tokens for i in report.exported)} est_tokens, skipped={len(report.skipped)}, deferred={len(report.deferred)} (since={since_s})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
