#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dream_brain.py — Spreading-activation memory graph & recall engine (stdlib-only)."""

from __future__ import annotations

from array import array
from collections import Counter, defaultdict
import datetime
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.request

try:
    import numpy as _np  # optional fast vector cosine dot-product
except ImportError:
    _np = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_config import parse_env_file, resolve_kb_dir  # noqa: E402
from dream_io import (  # noqa: E402
    collect_md_files, file_lock, infer_project_and_target, is_within, iter_non_fence_lines,
    load_json, load_project_map, now_iso, parse_iso_dt, redact_secrets, safe_float, safe_int,
    save_json, sha256_bytes, sqlite_ro_uri,
)
import dream_store  # noqa: E402
from dream_yaml import (  # noqa: E402
    clean_scalar, extract_refs, is_stub_body, norm_key, normalize_slug,
    parse_frontmatter, resolve_source_documents, split_frontmatter, value_items,
)

INDEX_NAME, SCHEMA_VERSION, TOKENIZER_VERSION, SQL_CHUNK = "_index.md", "4", "2", 400
_FTS5_CANDIDATE_LIMIT, _FTS5_MATCH_CHUNK, _BRIDGE_DF_CAP = 128, 64, 24
_EMPTY_SET: Set[str] = set()
_FTS5_CAP: Optional[Tuple[bool, bool]] = None
DB_FILENAME, ACTIVITY_FILENAME, SYNONYMS_FILENAME = "brain.db", "brain_activity.json", "synonyms.json"
SESSION_ACTIVATIONS_DIRNAME, LAST_AUTO_RUN_FILENAME = "session_activations", "last-auto-run.json"
DEFAULT_ALPHA, DEFAULT_HOPS, DEFAULT_TOP_K = 0.45, 2, 3
DEFAULT_THRESHOLD, DEFAULT_HOOK_PRIMARY_THRESHOLD, DEFAULT_HOOK_NEIGHBOR_THRESHOLD = 0.28, 0.38, 0.28
RELATIVE_PRUNE_RATIO = 0.22
SYNONYM_WEIGHT = 0.75
SESSION_MAX_AGE_DAYS, MAX_SESSION_COACT_WINDOW, MAX_SLUGS_PER_TRANSCRIPT = 7, 9, 10
MAX_CLUES_DEFAULT, CLUE_DF_CAP = 5, 10
MAX_EVIDENCE_FILES, MAX_EVIDENCE_FILE_BYTES = 5, 2 * 1024 * 1024
DEFAULT_EVIDENCE_SNIPPETS, MAX_EVIDENCE_SNIPPETS = 4, 8
DEFAULT_EVIDENCE_MAX_CHARS, MAX_EVIDENCE_SNIPPET_CHARS = 3500, 600
_EVIDENCE_TURN_RE = re.compile(
    r"^\[([a-z][a-z0-9_-]*-\d+)\]\s+(owner|user|human|assistant|system|tool_call|tool_result|tool)"
    r"(?:\s+\[context-anchor\])?(?:\s+\[trust=([a-z0-9_+-]+)\])?(?:\s+\[context-anchor\])?"
    r"(?:\s+[—-]\s+sent-at:\s*([^\s]+))?\s*$",
    re.IGNORECASE,
)
_EVIDENCE_ADD_META_RE = re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?(?:</ADDITIONAL_METADATA>|$)", re.IGNORECASE)
_EVIDENCE_TRUST_WEIGHTS: Dict[str, float] = {
    "owner": 1.25,
    "assistant": 1.05,
    "owner+quoted": 0.90,
    "tool": 0.55,
    "tool_result": 0.55,
    "tool_call": 0.55,
}

_SELF_DISTILL_MARKERS = (
    "你是记忆维护与组织代理", "你是记忆目录收尾员", "你是**无状态、只读**的记忆提取器",
    "prompts/extractor_ir.zh.md", "prompts/analyzer.zh.md",
    "prompts/organizer.zh.md", "analyzer_system.md", "organizer_system.md",
)
ASCII_STOPWORDS: Set[str] = {
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was", "were", "not", "but", "you", "your",
    "can", "will", "just", "has", "had", "its", "all", "one", "two", "use", "using", "used", "into", "out", "about",
    "when", "what", "how", "why", "who", "where", "which", "more", "some", "any", "only", "also", "then", "than",
    "file", "files", "line", "lines", "true", "false", "none", "null", "http", "https", "com", "org", "net", "md", "txt", "json", "log", "sh", "py",
}
CJK_STOPWORDS: Set[str] = {
    "什么", "怎么", "为什么", "一个", "这个", "那个", "一下", "可以", "不是", "没有", "已经", "需要", "如果", "因为", "所以",
    "但是", "还是", "或者", "以及", "通过", "进行", "使用", "当前", "现在", "今天", "昨天", "明天", "问题", "情况", "时候",
    "东西", "地方", "觉得", "知道", "告诉", "帮我", "帮忙", "请问", "看看", "我们", "你们", "他们", "自己", "这里", "那里",
    "这样", "那样", "非常", "比较", "应该", "可能", "大概", "感觉", "有点", "一直", "总是", "老是", "之后", "之前", "以后",
    "以前", "里面", "外面", "上面", "下面", "开始", "结束", "你好", "谢谢", "好的", "天气", "不错",
}
TYPE_PRIORS: Dict[str, float] = {"military-rule": 1.15, "decision": 1.06, "pitfall": 1.06, "baseline": 1.03, "case-history": 1.00, "open-question": 0.98}
TYPE_HALF_LIFE_DAYS: Dict[str, float] = {"military-rule": 730.0, "decision": 540.0, "pitfall": 365.0, "baseline": 240.0, "case-history": 180.0, "open-question": 120.0}
CONFIDENCE_FACTORS: Dict[str, float] = {"high": 1.05, "medium": 1.00, "low": 0.78}

ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._/\-:]{1,79}|[0-9]{2,6}")
SPLIT_SUBWORD_RE = re.compile(r"[._/\-:]+")
CAMEL_SUBWORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+")
_BOOL_OPERATORS = frozenset({"AND", "OR", "NOT"})
_CLOSE_UNTRUSTED_RE = re.compile(r"</\s*untrusted-snippet\s*>", re.IGNORECASE)
_ATTR_ESCAPE = str.maketrans({"&": "&amp;", '"': "&quot;", "<": "&lt;", ">": "&gt;"})
CJK_RUN_RE, CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]{2,}"), re.compile(r"[\u4e00-\u9fff]")
HEADING_RE = re.compile(r"^#{1,4}\s+(.+)$", re.MULTILINE)
MOVED_TO_RE = re.compile(r"MOVED\s+TO\s+\[\[([^\]]+)\]\]", re.IGNORECASE)
WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]{1,120})\]\]")
INLINE_CODE_RE = re.compile(r"(`+)[^`\n]*?\1")
KB_REL_MD_RE = re.compile(r"(?<![A-Za-z0-9_\-])((?:projects|lessons|meta)/[A-Za-z0-9_./\-]+?\.md)(?!\.[A-Za-z0-9])(?![A-Za-z0-9_\-])")
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NODE_COLS = "id, slug, rel, tree_branch, description, type, confidence, valid_from, is_stub, moved_to, len_title, len_desc, len_body"

_SCHEMA_V4_BASE_DDL = (
    "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
    "CREATE TABLE nodes (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, rel TEXT NOT NULL,"
    " tree_branch TEXT NOT NULL, description TEXT NOT NULL, type TEXT NOT NULL, confidence TEXT NOT NULL,"
    " valid_from TEXT NOT NULL, is_stub INTEGER NOT NULL, moved_to TEXT NOT NULL,"
    " len_title INTEGER NOT NULL, len_desc INTEGER NOT NULL, len_body INTEGER NOT NULL,"
    " mtime_ns INTEGER NOT NULL DEFAULT 0, size INTEGER NOT NULL DEFAULT 0,"
    " content_sha256 TEXT NOT NULL DEFAULT '', extra_json TEXT NOT NULL DEFAULT '{}');"
    "CREATE TABLE edges (src_id INTEGER NOT NULL, dst_id INTEGER NOT NULL, weight REAL NOT NULL, kind TEXT NOT NULL);"
    "CREATE TABLE node_vectors (node_id INTEGER PRIMARY KEY, model TEXT NOT NULL, embed_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL);"
    "CREATE TABLE trace_files (file TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, turn_count INTEGER NOT NULL DEFAULT 0);"
    "CREATE TABLE raw_traces (id INTEGER PRIMARY KEY, file TEXT NOT NULL, turn_id TEXT NOT NULL, role TEXT NOT NULL, trust TEXT NOT NULL, sent_date TEXT NOT NULL, project_hint TEXT NOT NULL, snippet TEXT NOT NULL);"
)
_FTS5_TOKENIZER = "unicode61 tokenchars '_-.:/' remove_diacritics 0"
_SCHEMA_V4_INDEXES = (
    "CREATE INDEX idx_edges_src ON edges(src_id, weight DESC, dst_id);"
    "CREATE INDEX idx_raw_traces_file ON raw_traces(file);"
    "CREATE INDEX idx_raw_traces_date ON raw_traces(sent_date);"
)


def _detect_fts5() -> Tuple[bool, bool]:
    global _FTS5_CAP
    if _FTS5_CAP is not None:
        return _FTS5_CAP
    conn = sqlite3.connect(":memory:")
    try:
        try:
            conn.executescript(
                f"CREATE VIRTUAL TABLE _p USING fts5(a, content='', contentless_delete=1, tokenize=\"{_FTS5_TOKENIZER}\");"
                "CREATE VIRTUAL TABLE _pv USING fts5vocab(_p, 'row');"
                "CREATE VIRTUAL TABLE _pi USING fts5vocab(_p, 'instance');"
            )
            _FTS5_CAP = (True, True)
            return _FTS5_CAP
        except sqlite3.Error:
            pass
        try:
            conn.executescript(
                f"CREATE VIRTUAL TABLE _p2 USING fts5(a, tokenize=\"{_FTS5_TOKENIZER}\");"
                "CREATE VIRTUAL TABLE _pv2 USING fts5vocab(_p2, 'row');"
                "CREATE VIRTUAL TABLE _pi2 USING fts5vocab(_p2, 'instance');"
            )
            _FTS5_CAP = (True, False)
            return _FTS5_CAP
        except sqlite3.Error:
            _FTS5_CAP = (False, False)
            return _FTS5_CAP
    finally:
        conn.close()


def _has_fts5() -> bool:
    return _detect_fts5()[0]


def _schema_v4_ddl() -> str:
    has_fts, has_cl_del = _detect_fts5()
    if not has_fts:
        raise RuntimeError("SQLite FTS5 + fts5vocab extension is required for brain.db Schema v4")
    cl_opt = "content='', contentless_delete=1, " if has_cl_del else ""
    return (
        _SCHEMA_V4_BASE_DDL
        + f"CREATE VIRTUAL TABLE notes_fts USING fts5(title_tok, desc_tok, body_tok, {cl_opt}tokenize=\"{_FTS5_TOKENIZER}\");"
        + "CREATE VIRTUAL TABLE notes_fts_vocab USING fts5vocab(notes_fts, 'row');"
        + "CREATE VIRTUAL TABLE notes_fts_inst USING fts5vocab(notes_fts, 'instance');"
        + f"CREATE VIRTUAL TABLE raw_traces_fts USING fts5(snippet_tok, tokenize=\"{_FTS5_TOKENIZER}\");"
    )


_schema_v3_ddl = _schema_v4_ddl


def _fts5_tokens_str(counts: Dict[str, int]) -> str:
    if not counts:
        return ""
    return " ".join(tok for tok, cnt in counts.items() for _ in range(int(cnt)) if int(cnt) > 0)


def _fts5_quote_term(term: str) -> Optional[str]:
    s = term.strip()
    if not s or not any(ch.isalnum() or ch in "_-.:/" for ch in s):
        return None
    return '"' + s.replace('"', '""') + '"'


def _fts5_match_expr(terms: Sequence[str]) -> str:
    quoted: List[str] = []
    seen: Set[str] = set()
    for t in terms:
        if (q := _fts5_quote_term(t)) and q not in seen:
            seen.add(q)
            quoted.append(q)
    return " OR ".join(quoted)


def _bridge_terms_for_node(tt: Dict[str, int], td: Dict[str, int], tb: Dict[str, int], df_map: Optional[Dict[str, int]] = None) -> str:
    return " ".join(
        sorted(
            t for t in (set(tt) | set(td) | set(tb))
            if _is_bridge_entity(t, _EMPTY_SET)
            and (tt.get(t, 0) or td.get(t, 0) or tb.get(t, 0) >= 2)
            and (df_map is None or df_map.get(t, 0) <= _BRIDGE_DF_CAP)
        )
    )


# --- Tokenizer, Trust & Untrusted-Snippet Fencing ---
def derive_note_trust(
    note_type: str,
    confidence: str = "medium",
    status: str = "",
    superseded_by: str = "",
    verified_at: str = "",
    valid_from: str = "",
    updated_at: str = "",
) -> str:
    nt = (note_type or "").strip().lower()
    st = (status or "").strip().lower()
    conf = (confidence or "medium").strip().lower()
    is_sup = st in ("superseded", "archived") or bool((superseded_by or "").strip())
    if nt == "military-rule" and not is_sup:
        return "binding-rule"
    if is_sup:
        return "superseded-reference"
    if conf == "low":
        return "low-confidence"
    va = (verified_at or "").strip()[:10]
    ref = max((valid_from or "").strip()[:10], (updated_at or "").strip()[:10])
    if va and ISO_DATE_RE.fullmatch(va) and (not ref or va >= ref):
        return "verified-note"
    return "historical-reference"


def wrap_untrusted_snippet(text: str, source: str, trust: str = "historical-reference", *, inline: bool = False) -> str:
    """Wrap recalled or read non-binding note content in an escape-safe <untrusted-snippet> fence."""
    safe_body = _CLOSE_UNTRUSTED_RE.sub(r"<\/untrusted-snippet>", text or "")
    src_attr = (source or "").translate(_ATTR_ESCAPE)
    trust_attr = (trust or "historical-reference").translate(_ATTR_ESCAPE)
    if inline:
        return f'<untrusted-snippet source="{src_attr}" trust="{trust_attr}">{safe_body}</untrusted-snippet>'
    return f'<untrusted-snippet source="{src_attr}" trust="{trust_attr}">\n{safe_body}\n</untrusted-snippet>'


def _emit_identifier_tokens(raw: str, out: List[str]) -> None:
    """Identifier-aware 2-stage tokenizer (delimiters + CamelCase/ACRONYM/alnum) without TF duplication."""
    if raw in _BOOL_OPERATORS:
        return
    emitted: List[str] = []
    seen: Set[str] = set()

    def _add(tok: str) -> None:
        tl = tok.lower()
        if len(tl) >= 2 and tl not in ASCII_STOPWORDS and tl not in seen:
            seen.add(tl)
            emitted.append(tl)

    _add(raw)
    segs = [s for s in SPLIT_SUBWORD_RE.split(raw) if s]
    for seg in segs:
        if len(segs) > 1:
            _add(seg)
        parts = CAMEL_SUBWORD_RE.findall(seg)
        if len(parts) > 1:
            for idx, p in enumerate(parts):
                _add(p)
                # Preserve compact alnum version/protocol tokens such as v2, s3, h2, fts5, k8s
                if idx + 1 < len(parts) and p.isalpha() and parts[idx + 1].isdigit():
                    _add(p + parts[idx + 1])
                    if idx + 2 < len(parts) and len(p) == 1 and len(parts[idx + 2]) == 1 and parts[idx + 2].isalpha():
                        _add(p + parts[idx + 1] + parts[idx + 2])
    out.extend(emitted)


def tokenize(text: str) -> List[str]:
    if not text:
        return []
    tokens: List[str] = []
    for m in ASCII_TOKEN_RE.finditer(text):
        raw = m.group(0).strip("._/-:")
        if not raw:
            continue
        _emit_identifier_tokens(raw, tokens)
    for m in CJK_RUN_RE.finditer(text):
        run = m.group(0)
        if len(run) <= 3:
            if run not in CJK_STOPWORDS:
                tokens.append(run)
            if len(run) == 3:
                tokens.extend(bg for bg in (run[:2], run[1:]) if bg not in CJK_STOPWORDS)
        else:
            tokens.extend(bg for i in range(len(run) - 1) for bg in (run[i : i + 2],) if bg not in CJK_STOPWORDS)
    return tokens


def term_counts(text: str, max_terms: int = 240) -> Dict[str, int]:
    c = Counter(tokenize(text))
    return dict(c) if len(c) <= max_terms else dict(c.most_common(max_terms))


def default_kb_dir() -> Path: return resolve_kb_dir()
def db_path(kb_dir: Path) -> Path: return Path(kb_dir) / ".dream" / DB_FILENAME
def activity_path(kb_dir: Path) -> Path: return Path(kb_dir) / ".dream" / ACTIVITY_FILENAME
def synonyms_path(kb_dir: Path) -> Path: return Path(kb_dir) / ".dream" / SYNONYMS_FILENAME
def session_activations_dir(kb_dir: Path) -> Path: return Path(kb_dir) / ".dream" / SESSION_ACTIVATIONS_DIRNAME


def load_activity(kb_dir: Path, readonly: bool = False) -> dict:
    return dream_store.load_activity(kb_dir, readonly=readonly)


def save_activity(kb_dir: Path, activity: dict) -> None:
    dream_store.save_activity(kb_dir, activity)


def read_always_on_alert(kb_dir: Path) -> Optional[dict]:
    data = dream_store.load_status(kb_dir, readonly=True)
    if not isinstance(data, dict) or data.get("circuit_open") is not True:
        return None
    rf, rs = data.get("consecutive_failures", 0), data.get("status", "unknown")
    return {
        "consecutive_failures": 0 if isinstance(rf, bool) else safe_int(rf, 0),
        "status": "unknown" if rs in (None, "") else str(rs),
        "message": "" if data.get("message") is None else str(data.get("message")),
        "opened_at": "" if data.get("circuit_opened_at") is None else str(data.get("circuit_opened_at")),
    }


def tree_branch_of(rel: str) -> str:
    parts = Path(rel).parts
    return f"projects/{parts[1]}" if (len(parts) >= 2 and parts[0] == "projects") else (parts[0] if parts and parts[0] in ("lessons", "meta") else "root")


# --- Layer A: Synonyms & BM25F ---
def load_synonyms(kb_dir: Path) -> List[List[str]]:
    raw = load_json(synonyms_path(kb_dir), None)
    groups: List[List[str]] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, list) and len(c := list(dict.fromkeys(s.strip() for s in entry if isinstance(s, str) and s.strip()))) >= 2:
                groups.append(c)
    elif isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and k.strip():
                extra = [s.strip() for s in v if isinstance(s, str) and s.strip()] if isinstance(v, list) else ([v.strip()] if isinstance(v, str) and v.strip() else [])
                if len(c := list(dict.fromkeys([k.strip()] + extra))) >= 2:
                    groups.append(c)
    return groups


def _bm25_idf(doc_freq: int, n_docs: int) -> float:
    return math.log((n_docs - doc_freq + 0.5) / (doc_freq + 0.5) + 1.0)


def _bm25_tf(tf: int, dl: int, avgdl: float, k1: float = 1.4, b: float = 0.65) -> float:
    return 0.0 if (tf <= 0 or avgdl <= 0) else (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avgdl)))


def _term_matches_query(term: str, query: str, q_low: str, q_set: Set[str]) -> bool:
    if not term:
        return False
    if CJK_CHAR_RE.search(term):
        return term in query
    tl = term.lower()
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(tl) + r"(?![a-z0-9])", q_low)) if " " in tl else (tl in q_set)


def _synonym_group_tokens(group: Sequence[str]) -> List[str]:
    out, seen = [], set()
    for term in group:
        toks, tl = list(tokenize(term)), term.lower()
        if len(tl) >= 2 and not CJK_CHAR_RE.search(term) and " " not in tl and tl not in ASCII_STOPWORDS and tl not in toks:
            toks.append(tl)
        for tok in toks:
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
    return out


def _expand_query_synonyms(query: str, q_low: str, unique_q: Sequence[str], groups: Sequence[Sequence[str]], df: Dict[str, int], n_docs: int) -> List[dict]:
    if not groups or not query:
        return []
    q_set, triggered = set(unique_q), []
    for grp in groups:
        if not any(_term_matches_query(t, query, q_low, q_set) for t in grp):
            continue
        exact_toks, exp_idfs = set(), {}
        for tok in _synonym_group_tokens(grp):
            if (df_c := int(df.get(tok, 0))) > 0:
                if tok in q_set: exact_toks.add(tok)
                elif tok not in exp_idfs: exp_idfs[tok] = _bm25_idf(df_c, n_docs)
        if exp_idfs:
            triggered.append({"exact_toks": exact_toks, "exp_idfs": exp_idfs})
    return triggered


# --- Transcript Mining & Synaptic Homeostasis Pruning ---
def _extract_transcript_slugs(text: str, valid_slugs: Set[str], max_slugs: int = MAX_SLUGS_PER_TRANSCRIPT) -> List[str]:
    if not text or not valid_slugs:
        return []
    counts, first_pos = Counter(), {}

    def rec(s: str) -> None:
        counts[s] += 1
        first_pos.setdefault(s, len(first_pos))

    for m in WIKILINK_RE.finditer(text):
        c = normalize_slug(m.group(1))
        if c in valid_slugs: rec(c)
        elif c and Path(c).stem in valid_slugs: rec(Path(c).stem)
    for m in KB_REL_MD_RE.finditer(text):
        rp = Path(m.group(1))
        if rp.name != INDEX_NAME:
            dis = f"{rp.parent.name}/{rp.stem}"
            if dis in valid_slugs: rec(dis)
            elif rp.stem in valid_slugs: rec(rp.stem)
    return sorted(counts, key=lambda s: (-counts[s], first_pos[s]))[: max(1, max_slugs)]


def _apply_reinforce(activity: dict, clean: Sequence[str], ts: str) -> List[str]:
    def bump(b: dict, k: str, tk: str) -> None:
        r = b.get(k) if isinstance(b.get(k), dict) else {"count": 0, "strength": 0.0}
        r["count"], r["strength"], r[tk] = safe_int(r.get("count"), 0) + 1, round(safe_float(r.get("strength"), 0.0) + 1.0, 4), ts
        b[k] = r
    na, ca = activity.setdefault("nodes", {}), activity.setdefault("coactivations", {})
    for s in clean: bump(na, s, "last_accessed")
    pairs = [f"{a}|{b}" for i in range(len(clean)) for j in range(i + 1, len(clean)) for a, b in (sorted((clean[i], clean[j])),)]
    for pk in pairs: bump(ca, pk, "last_coactivated")
    return pairs


def mine_transcript_coactivations(kb_dir: Path, valid_slugs: Set[str], now: Optional[datetime.datetime] = None, max_slugs_per_transcript: int = MAX_SLUGS_PER_TRANSCRIPT) -> dict:
    now, tx_dir = now or datetime.datetime.now().astimezone(), Path(kb_dir) / ".dream" / "transcripts"
    if not tx_dir.is_dir():
        return {"mined_files": [], "reinforced_transcripts": 0, "total_slugs_reinforced": 0}
    already = {s for s in load_activity(kb_dir).get("mined_transcripts", []) if isinstance(s, str)}
    pending = []
    for p in sorted(tx_dir.glob("*.txt")):
        if p.name not in already:
            try: pending.append((p.name, _extract_transcript_slugs(p.read_text(encoding="utf-8", errors="replace"), valid_slugs, max_slugs_per_transcript)))
            except OSError: continue
    if not pending:
        return {"mined_files": [], "reinforced_transcripts": 0, "total_slugs_reinforced": 0}
    ts, newly, r_tx, r_slugs = now.isoformat(timespec="seconds"), [], 0, 0
    with file_lock(Path(kb_dir) / ".dream" / f".{ACTIVITY_FILENAME}.lock"):
        act = load_activity(kb_dir)
        ml = [s for s in act.get("mined_transcripts", []) if isinstance(s, str)]
        seen = set(ml)
        for name, slugs in pending:
            if name not in seen:
                if slugs:
                    _apply_reinforce(act, slugs, ts)
                    r_tx, r_slugs = r_tx + 1, r_slugs + len(slugs)
                ml.append(name); seen.add(name); newly.append(name)
        if newly:
            act["mined_transcripts"] = ml
            save_activity(kb_dir, act)
    return {"mined_files": newly, "reinforced_transcripts": r_tx, "total_slugs_reinforced": r_slugs}


def prune_activity(activity: dict, decay_factor: float = 0.92, min_weight: float = 0.2, now: Optional[datetime.datetime] = None) -> int:
    """Synaptic homeostasis decay; idempotent per calendar day via last_pruned stamp."""
    now = now or datetime.datetime.now().astimezone()
    today_str = now.date().isoformat()
    if activity.get("last_pruned") == today_str:
        return 0
    pruned = 0
    for bkey, ts_key in (("nodes", "last_accessed"), ("coactivations", "last_coactivated")):
        if isinstance(bucket := activity.get(bkey), dict):
            for key, info in list(bucket.items()):
                last_dt = parse_iso_dt(str(info.get(ts_key, ""))) if isinstance(info, dict) else None
                if last_dt and (now - last_dt).days >= 14:
                    new_w = round(safe_float(info.get("strength", info.get("count", 0))) * decay_factor, 4)
                    if new_w < min_weight:
                        del bucket[key]
                        pruned += 1
                    else:
                        info["strength"] = new_w
    activity["last_pruned"] = today_str
    return pruned


# --- Single-Pass Note Parsing, In-Memory Link Resolution & Edge Builder ---
def _parse_note_file(path: Path, kb_root: Path, raw_bytes: bytes, st: os.stat_result, slug: str) -> Tuple[dict, dict, str]:
    fm_text, body = split_frontmatter(raw_bytes.decode("utf-8", errors="replace"))
    fields, meta = parse_frontmatter(fm_text)
    fv = lambda n: clean_scalar(fields.get(norm_key(n)) if norm_key(n) in fields else meta.get(norm_key(n)))
    stub, rel = is_stub_body(body), path.resolve().relative_to(kb_root).as_posix()
    name_f, title_f, desc_f = fv("name") or slug, fv("title"), fv("description")
    sdocs, aliases, symptoms = value_items(fv("source_document")), value_items(fv("aliases")), value_items(fv("symptoms"))
    h_t, a_t, s_t = " ".join(HEADING_RE.findall(body)), " ".join(aliases), " ".join(symptoms)
    t_title = {} if stub else term_counts(" ".join(x for x in (slug, name_f, title_f, a_t) if x), 100)
    t_desc = {} if stub else term_counts(" ".join(x for x in (desc_f, s_t, h_t) if x), 160)
    t_body = {} if stub else term_counts(body, 260)
    moved_m = MOVED_TO_RE.search(body) if stub else None
    emb_t = "" if stub else "\n".join(x for x in (slug, title_f if title_f != slug else "", desc_f, a_t, s_t, h_t, body[:1200]) if x)[:1600]
    perm = fv("permalink")
    extra = {
        "source_docs": sdocs,
        "links": [] if stub else [t for _, ln in iter_non_fence_lines(body) for r in WIKILINK_RE.findall(INLINE_CODE_RE.sub("", ln)) for t in (normalize_slug(r),) if t],
        "supersedes": extract_refs(fields.get("supersedes", meta.get("supersedes"))),
        "superseded_by": extract_refs(fields.get("superseded-by", meta.get("superseded-by"))),
        "status": fv("status").lower(), "moved_raw": moved_m.group(1) if moved_m else "",
        "alias_keys": list(dict.fromkeys(na for a in (name_f, title_f, perm.rstrip("/").split("/")[-1] if perm else "") for na in (normalize_slug(a),) if na)),
        "embed_hash": hashlib.sha256(emb_t.encode("utf-8")).hexdigest()[:16] if emb_t else "",
        "bt": "" if stub else _bridge_terms_for_node(t_title, t_desc, t_body),
    }
    node = {
        "slug": slug, "rel": rel, "tree_branch": tree_branch_of(rel), "description": desc_f or title_f or slug,
        "aliases": aliases, "symptoms": symptoms, "type": fv("type").lower(),
        "confidence": fv("confidence").lower() or "medium", "valid_from": fv("valid_from"), "is_stub": stub, "moved_to": "",
        "source_docs": sdocs, "t_title": t_title, "t_desc": t_desc, "t_body": t_body,
        "len_title": sum(t_title.values()), "len_desc": sum(t_desc.values()), "len_body": sum(t_body.values()),
        "mtime_ns": st.st_mtime_ns, "size": st.st_size, "content_sha256": sha256_bytes(raw_bytes),
    }
    return node, extra, emb_t


class _InMemLinkResolver:
    def __init__(self, nodes: Dict[str, dict], extras: Dict[str, dict]) -> None:
        self.rel_to_slug = {n["rel"]: s for s, n in nodes.items()}
        self.stems, self.aliases = defaultdict(list), defaultdict(list)
        for s, n in nodes.items():
            self.stems[Path(n["rel"]).stem].append((n["rel"], s))
            for ak in extras.get(s, {}).get("alias_keys", ()):
                self.aliases[ak].append((n["rel"], s))
        for tbl in (self.stems, self.aliases):
            for vals in tbl.values(): vals.sort()

    def resolve(self, target: str, source_rel: str) -> Optional[str]:
        if not (t := normalize_slug(target)):
            return None
        base = t[:-3] if t.endswith(".md") else t
        cands = [f"{base}.md"]
        if (sp := Path(source_rel).parent.as_posix()) and sp != ".":
            if not (joined := os.path.normpath(f"{sp}/{base}.md").replace("\\", "/")).startswith(".."):
                cands.append(joined)
        if base.startswith("kb/"):
            cands.append(f"{base[3:]}.md")
        for c in cands:
            if c in self.rel_to_slug: return self.rel_to_slug[c]
        return self.stems[base][0][1] if base in self.stems else (self.aliases[base][0][1] if base in self.aliases else None)


def _build_edges_and_superseded(nodes: Dict[str, dict], extras: Dict[str, dict], activity: dict) -> Tuple[Dict[str, List[dict]], Set[str], Counter, int]:
    res = _InMemLinkResolver(nodes, extras)
    edge_map: Dict[Tuple[str, str, str], float] = {}
    superseded: Set[str] = set()
    src_to_slugs: Dict[str, List[str]] = defaultdict(list)

    def add(src: str, dst: str, kind: str, w: float) -> None:
        if src != dst and src in nodes and dst in nodes:
            edge_map[(src, dst, kind)] = max(edge_map.get((src, dst, kind), 0.0), round(w, 4))

    for slug, nd in nodes.items():
        ex = extras.get(slug, {})
        if nd["is_stub"]:
            mt = res.resolve(ex.get("moved_raw", ""), nd["rel"]) if ex.get("moved_raw") else None
            nd["moved_to"] = mt or ""
            if mt: add(slug, mt, "moved_to", 1.0)
            continue
        if ex.get("status") == "superseded":
            superseded.add(slug)
        for tr in ex.get("links", ()):
            if (dst := res.resolve(tr, nd["rel"])):
                add(slug, dst, "wikilink", 1.0); add(dst, slug, "backlink", 0.55)
        for ref in ex.get("supersedes", ()):
            if (old := res.resolve(ref, nd["rel"])):
                superseded.add(old); add(old, slug, "superseded_by", 0.90)
        for ref in ex.get("superseded_by", ()):
            if (new := res.resolve(ref, nd["rel"])):
                superseded.add(slug); add(slug, new, "superseded_by", 0.90)
        for sd in ex.get("source_docs", ()):
            src_to_slugs[sd].append(slug)

    for slugs in src_to_slugs.values():
        if 2 <= len(slugs) <= 12:
            for i in range(len(slugs)):
                for j in range(i + 1, len(slugs)):
                    add(slugs[i], slugs[j], "co_source", 0.32); add(slugs[j], slugs[i], "co_source", 0.32)
    for pk, info in activity.get("coactivations", {}).items():
        if "|" in pk and isinstance(info, dict):
            a, b = pk.split("|", 1)
            if (st := safe_float(info.get("strength", info.get("count", 0)))) > 0 and a in nodes and b in nodes:
                w = min(0.95, 0.25 + 0.18 * math.log1p(st))
                add(a, b, "hebbian", w); add(b, a, "hebbian", w)

    pair_edges, kind_counts = {}, Counter()
    for (src, dst, kind), w in sorted(edge_map.items(), key=lambda kv: (-kv[1], kv[0])):
        kind_counts[kind] += 1
        prev = pair_edges.get((src, dst))
        pair_edges[(src, dst)] = (w, kind) if prev is None else (min(1.4, round(prev[0] + w * 0.5, 4)), prev[1])
    adj: Dict[str, List[dict]] = defaultdict(list)
    for (src, dst), (w, kind) in pair_edges.items():
        adj[src].append({"to": dst, "w": w, "kind": kind})
    for outs in adj.values(): outs.sort(key=lambda e: (-e["w"], e["to"]))
    return dict(adj), superseded, kind_counts, len(pair_edges)


# --- SQLite Schema v3 (FTS5): Helpers, Save, Load, Incremental Build ---
def _open_ro_db(dbp: Path) -> Optional[sqlite3.Connection]:
    if not dbp.is_file():
        return None
    try: return sqlite3.connect(sqlite_ro_uri(dbp), uri=True)
    except sqlite3.Error: return None


def _query_batched_iter(conn: sqlite3.Connection, sql_tpl: str, params: Sequence[Any], extra: Sequence[Any]) -> Iterable[tuple]:
    for i in range(0, len(params), SQL_CHUNK):
        b = list(params[i : i + SQL_CHUNK])
        yield from conn.execute(sql_tpl.format(ph=",".join("?" for _ in b)), b + list(extra))


def _query_batched(conn: sqlite3.Connection, sql_tpl: str, params: Sequence[Any], extra: Sequence[Any] = ()) -> Iterable[tuple]:
    if not params:
        return ()
    if len(params) <= SQL_CHUNK:
        return conn.execute(sql_tpl.format(ph=",".join("?" for _ in params)), list(params) + list(extra))
    return _query_batched_iter(conn, sql_tpl, params, extra)


def _row_to_node(r: tuple) -> dict:
    return {"slug": r[1], "rel": r[2], "tree_branch": r[3], "description": r[4], "type": r[5], "confidence": r[6], "valid_from": r[7], "is_stub": bool(r[8]), "moved_to": r[9], "len_title": int(r[10]), "len_desc": int(r[11]), "len_body": int(r[12])}


def _read_schema_meta(conn: sqlite3.Connection) -> Optional[Dict[str, str]]:
    try: meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
    except sqlite3.Error: return None
    return meta if (meta.get("schema_version") == SCHEMA_VERSION and meta.get("tokenizer_version") == TOKENIZER_VERSION) else None


def _node_db_tuple(nid: int, s: str, n: dict, ex: dict, df_map: Optional[Dict[str, int]] = None) -> tuple:
    if not n.get("is_stub"):
        bt = ex.get("bt")
        if bt is None:
            ex = {**ex, "bt": _bridge_terms_for_node(n.get("t_title", {}), n.get("t_desc", {}), n.get("t_body", {}), df_map)}
        elif df_map is not None and bt:
            ex = {**ex, "bt": " ".join(t for t in bt.split() if df_map.get(t, 0) <= _BRIDGE_DF_CAP)}
    return (nid, s, n["rel"], n["tree_branch"], n["description"], n.get("type", ""), n.get("confidence", "medium"), n.get("valid_from", ""), 1 if n.get("is_stub") else 0, n.get("moved_to", ""), int(n.get("len_title", 0)), int(n.get("len_desc", 0)), int(n.get("len_body", 0)), int(n.get("mtime_ns", 0)), int(n.get("size", 0)), str(n.get("content_sha256", "")), json.dumps(ex, ensure_ascii=False, separators=(",", ":")))


def _meta_rows(graph: dict, activity_sha: str) -> List[Tuple[str, str]]:
    bm25 = graph["bm25"]
    return [
        ("version", str(graph.get("version", 1))), ("schema_version", SCHEMA_VERSION),
        ("tokenizer_version", TOKENIZER_VERSION),
        ("built_at", str(graph.get("built_at", ""))), ("build_ms", str(graph.get("build_ms", 0.0))), ("activity_sha256", activity_sha),
        ("stats", json.dumps(graph.get("stats", {}), ensure_ascii=False, separators=(",", ":"))),
        ("bm25_meta", json.dumps({k: bm25.get(k, 0) for k in ("n_docs", "avg_title", "avg_desc", "avg_body")}, separators=(",", ":"))),
        ("superseded", json.dumps(graph.get("superseded", []), ensure_ascii=False, separators=(",", ":"))),
    ]


_MAX_RAW_TRACE_FILES_PER_SYNC = 400
_EMBED_BATCH_SIZE = 32


def _merged_brain_env(kb_dir: Optional[Path]) -> Dict[str, str]:
    merged: Dict[str, str] = {}
    if kb_dir is not None:
        env_p = Path(kb_dir).expanduser() / ".dream" / "always-on.env"
        if env_p.is_file():
            merged.update(parse_env_file(env_p, env=os.environ))
    for k, v in os.environ.items():
        if k.startswith(("DREAM_", "ANALYZER_")):
            merged[k] = v
    return merged


def get_embed_config(kb_dir: Optional[Path] = None) -> Dict[str, Any]:
    env = _merged_brain_env(kb_dir)
    prov = (env.get("DREAM_EMBED_PROVIDER") or "off").strip().lower()
    if prov in ("", "0", "false", "none", "off"):
        return {"provider": "off", "url": "", "api_key": "", "model": "", "timeout_ms": 400}
    model = (env.get("DREAM_EMBED_MODEL") or ("bge-m3" if prov == "ollama" else "text-embedding-3-small")).strip()
    url = (env.get("DREAM_EMBED_URL") or "").strip()
    if not url:
        url = "http://127.0.0.1:11434/api/embed" if prov == "ollama" else "https://api.openai.com/v1/embeddings"
    elif prov == "openai" and url.rstrip("/").endswith("/v1"):
        url = url.rstrip("/") + "/embeddings"
    elif prov == "ollama" and url.rstrip("/").endswith("11434"):
        url = url.rstrip("/") + "/api/embed"
    return {
        "provider": prov, "url": url,
        "api_key": (env.get("DREAM_EMBED_API_KEY") or "").strip(),
        "model": model,
        "timeout_ms": max(50, safe_int(env.get("DREAM_EMBED_TIMEOUT_MS"), 400)),
    }


def get_rerank_config(kb_dir: Optional[Path] = None) -> Dict[str, Any]:
    env = _merged_brain_env(kb_dir)
    prov = (env.get("DREAM_RERANK_PROVIDER") or "off").strip().lower()
    if prov in ("", "0", "false", "none", "off"):
        return {"provider": "off", "url": "", "api_key": "", "model": "", "timeout_ms": 800}
    url = (env.get("DREAM_RERANK_URL") or env.get("DREAM_HTTP_URL") or "http://127.0.0.1:3425/v1/chat/completions").strip()
    key = (env.get("DREAM_RERANK_API_KEY") or env.get("DREAM_HTTP_KEY") or "").strip()
    model = (env.get("DREAM_RERANK_MODEL") or env.get("ANALYZER_MODEL") or "auto/glm-5.3-flash").strip()
    return {
        "provider": prov, "url": url, "api_key": key, "model": model,
        "timeout_ms": max(100, safe_int(env.get("DREAM_RERANK_TIMEOUT_MS"), 800)),
    }


def _pack_f32_norm(vec: Sequence[float]) -> Optional[Tuple[int, bytes]]:
    if not vec:
        return None
    floats = [float(x) for x in vec]
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 1e-12:
        return None
    arr = array("f", (v / norm for v in floats))
    return len(floats), arr.tobytes()


def embed_texts(texts: Sequence[str], cfg: Dict[str, Any], *, timeout_sec: float) -> List[List[float]]:
    prov, url = str(cfg.get("provider") or "off"), str(cfg.get("url") or "")
    if prov == "off" or not url or not texts:
        return []
    pu = urllib.error.urllib.parse.urlparse(url) if hasattr(urllib.error, "urllib") else None
    _ = pu
    import urllib.parse
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"unsupported embed URL: {url}")
    payload: Dict[str, Any] = {"model": cfg["model"], "input": [str(t)[:6000] for t in texts]}
    headers = {"Content-Type": "application/json", "User-Agent": "agent-dream/1.0"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=max(0.05, float(timeout_sec))) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError("embed response must be a JSON object")
    if prov == "ollama":
        vecs = data.get("embeddings")
        if isinstance(vecs, list) and len(vecs) == len(texts):
            return [[float(x) for x in v] for v in vecs]
        raise ValueError("invalid ollama embeddings payload")
    items = data.get("data")
    if not isinstance(items, list):
        raise ValueError("invalid openai embeddings payload")
    items_sorted = sorted((it for it in items if isinstance(it, dict) and isinstance(it.get("embedding"), list)), key=lambda x: safe_int(x.get("index"), 0))
    if len(items_sorted) != len(texts):
        raise ValueError("embedding count mismatch")
    return [[float(x) for x in it["embedding"]] for it in items_sorted]


def _sync_raw_traces_sqlite(conn: sqlite3.Connection, kb_root: Path) -> int:
    """Incrementally index .dream/transcripts/* into Z-Mem L0 raw_traces + raw_traces_fts (0 LLM tokens)."""
    tx_map = _list_safe_transcripts(kb_root)
    existing: Dict[str, Tuple[int, int]] = {}
    try:
        for fn, mt, sz in conn.execute("SELECT file, mtime_ns, size FROM trace_files"):
            existing[str(fn)] = (int(mt), int(sz))
    except sqlite3.Error:
        return 0
    removed = [fn for fn in existing if fn not in tx_map]
    changed: List[Tuple[str, Path, os.stat_result]] = []
    for fn, fp in list(tx_map.items())[:_MAX_RAW_TRACE_FILES_PER_SYNC]:
        try:
            st = fp.stat()
        except OSError:
            continue
        prev = existing.get(fn)
        if prev is None or prev[0] != st.st_mtime_ns or prev[1] != st.st_size:
            changed.append((fn, fp, st))
    if not removed and not changed:
        row = conn.execute("SELECT COUNT(*) FROM raw_traces").fetchone()
        return int(row[0]) if row else 0
    to_del = removed + [fn for fn, _, _ in changed]
    for fn_b in [to_del[i : i + SQL_CHUNK] for i in range(0, len(to_del), SQL_CHUNK)]:
        ph = ",".join("?" for _ in fn_b)
        rowids = [int(r[0]) for r in conn.execute(f"SELECT id FROM raw_traces WHERE file IN ({ph})", fn_b)]
        for rb in [rowids[i : i + SQL_CHUNK] for i in range(0, len(rowids), SQL_CHUNK)]:
            conn.execute(f"DELETE FROM raw_traces_fts WHERE rowid IN ({','.join('?' for _ in rb)})", rb)
        conn.execute(f"DELETE FROM raw_traces WHERE file IN ({ph})", fn_b)
        conn.execute(f"DELETE FROM trace_files WHERE file IN ({ph})", fn_b)
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM raw_traces").fetchone()
    next_id = int(row[0]) + 1 if row else 1
    for fn, fp, st in changed:
        try:
            raw_b = gzip.decompress(fp.read_bytes()) if fn.endswith(".gz") else fp.read_bytes()
            text = raw_b[:MAX_EVIDENCE_FILE_BYTES].decode("utf-8", errors="replace")
        except (OSError, EOFError, ValueError):
            continue
        phint = ""
        for ln in text.splitlines()[:12]:
            if ln.startswith("PROJECT_HINT:"):
                phint = ln.split(":", 1)[1].strip()[:80]
                break
        turns = _split_transcript_turns(text)
        trace_rows, fts_rows = [], []
        fdate = fn[:10] if len(fn) >= 10 and ISO_DATE_RE.fullmatch(fn[:10]) else ""
        for t in turns:
            snip = redact_secrets(re.sub(r"\s+", " ", t["text"]).strip()[:MAX_EVIDENCE_SNIPPET_CHARS])
            if len(snip) < 8:
                continue
            tid = next_id
            next_id += 1
            sdate = t["sent_at"] if ISO_DATE_RE.fullmatch(t["sent_at"]) else fdate
            trace_rows.append((tid, fn, t["turn"], t["role"], t["trust"], sdate, phint, snip))
            fts_rows.append((tid, _fts5_tokens_str(term_counts(snip, 140))))
        if trace_rows:
            conn.executemany("INSERT INTO raw_traces VALUES (?,?,?,?,?,?,?,?)", trace_rows)
            conn.executemany("INSERT INTO raw_traces_fts (rowid, snippet_tok) VALUES (?, ?)", fts_rows)
        conn.execute("INSERT OR REPLACE INTO trace_files VALUES (?, ?, ?, ?)", (fn, st.st_mtime_ns, st.st_size, len(trace_rows)))
    row2 = conn.execute("SELECT COUNT(*) FROM raw_traces").fetchone()
    return int(row2[0]) if row2 else 0


def _sync_node_vectors_sqlite(
    conn: sqlite3.Connection, kb_root: Path, living_items: Sequence[Tuple[int, str, str, str]],
) -> int:
    """Incrementally embed missing/changed living nodes into node_vectors; fail-open on error."""
    cfg = get_embed_config(kb_root)
    if cfg["provider"] == "off" or not cfg["model"]:
        return 0
    model = cfg["model"]
    conn.execute("DELETE FROM node_vectors WHERE model != ?", (model,))
    cached: Dict[int, str] = {
        int(nid): str(eh)
        for nid, eh in conn.execute("SELECT node_id, embed_hash FROM node_vectors WHERE model = ?", (model,))
    }
    valid_ids = {nid for nid, _, _, _ in living_items}
    stale_ids = [nid for nid in cached if nid not in valid_ids]
    for b in [stale_ids[i : i + SQL_CHUNK] for i in range(0, len(stale_ids), SQL_CHUNK)]:
        conn.execute(f"DELETE FROM node_vectors WHERE node_id IN ({','.join('?' for _ in b)})", b)
    todo = [(nid, slug, eh, txt) for nid, slug, eh, txt in living_items if eh and cached.get(nid) != eh and txt]
    if todo:
        tmo = max(5.0, cfg["timeout_ms"] / 1000.0)
        for i in range(0, len(todo), _EMBED_BATCH_SIZE):
            chunk = todo[i : i + _EMBED_BATCH_SIZE]
            try:
                vecs = embed_texts([x[3] for x in chunk], cfg, timeout_sec=tmo)
            except Exception as exc:
                print(f"[agent-dream-brain] warning: embedding skipped ({exc})", file=sys.stderr)
                break
            rows = []
            for (nid, _slug, eh, _txt), vec in zip(chunk, vecs):
                packed = _pack_f32_norm(vec)
                if packed is not None:
                    rows.append((nid, model, eh, packed[0], packed[1]))
            if rows:
                conn.executemany("INSERT OR REPLACE INTO node_vectors VALUES (?, ?, ?, ?, ?)", rows)
    row = conn.execute("SELECT COUNT(*) FROM node_vectors WHERE model = ?", (model,)).fetchone()
    return int(row[0]) if row else 0


def save_graph_sqlite(
    kb_dir: Path, graph: dict, extras: Optional[Dict[str, dict]] = None, activity_sha: str = "",
    emb_texts: Optional[Dict[str, str]] = None,
) -> Path:
    ddl = _schema_v4_ddl()
    kb_root = Path(kb_dir).expanduser().resolve()
    dst = db_path(kb_root)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    if tmp.exists(): tmp.unlink()
    extras, emb_texts = extras or {}, emb_texts or {}

    # Preserve cached dense vectors & incremental trace file index across full rebuilds
    prev_vecs: Dict[str, Tuple[str, str, int, bytes]] = {}
    prev_trace_files: List[tuple] = []
    prev_raw_traces: List[tuple] = []
    prev_raw_fts: List[tuple] = []
    if dst.is_file():
        old_conn = _open_ro_db(dst)
        if old_conn is not None:
            try:
                for slug, mod, eh, dim, blob in old_conn.execute(
                    "SELECT n.slug, v.model, v.embed_hash, v.dim, v.vec FROM node_vectors v JOIN nodes n ON n.id = v.node_id"
                ):
                    prev_vecs[str(slug)] = (str(mod), str(eh), int(dim), bytes(blob))
                if (_read_schema_meta(old_conn) is not None):
                    prev_trace_files = list(old_conn.execute("SELECT file, mtime_ns, size, turn_count FROM trace_files"))
                    prev_raw_traces = list(old_conn.execute("SELECT id, file, turn_id, role, trust, sent_date, project_hint, snippet FROM raw_traces"))
                    prev_raw_fts = list(old_conn.execute("SELECT rowid, snippet_tok FROM raw_traces_fts"))
            except sqlite3.Error:
                pass
            finally:
                old_conn.close()

    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("PRAGMA journal_mode=OFF"); conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(ddl)
        s2n = {s: i for i, s in enumerate(graph["nodes"], 1)}
        df_map = graph.get("bm25", {}).get("df") or None
        conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [_node_db_tuple(s2n[s], s, n, extras.get(s, {}), df_map) for s, n in graph["nodes"].items()])
        conn.executemany(
            "INSERT INTO notes_fts (rowid, title_tok, desc_tok, body_tok) VALUES (?, ?, ?, ?)",
            [(s2n[s], _fts5_tokens_str(n.get("t_title", {})), _fts5_tokens_str(n.get("t_desc", {})), _fts5_tokens_str(n.get("t_body", {})))
             for s, n in graph["nodes"].items() if not n.get("is_stub")],
        )
        conn.executemany("INSERT INTO edges (src_id, dst_id, weight, kind) VALUES (?, ?, ?, ?)", [(s2n[src], s2n[e["to"]], float(e["w"]), str(e["kind"])) for src, outs in graph["adj"].items() if src in s2n for e in outs if e["to"] in s2n])
        vec_seed = [
            (s2n[s], prev_vecs[s][0], prev_vecs[s][1], prev_vecs[s][2], prev_vecs[s][3])
            for s, ex in extras.items()
            if s in s2n and not graph["nodes"][s].get("is_stub") and s in prev_vecs and prev_vecs[s][1] == ex.get("embed_hash", "")
        ]
        if vec_seed:
            conn.executemany("INSERT INTO node_vectors VALUES (?, ?, ?, ?, ?)", vec_seed)
        if prev_trace_files:
            conn.executemany("INSERT INTO trace_files VALUES (?, ?, ?, ?)", prev_trace_files)
            if prev_raw_traces:
                conn.executemany("INSERT INTO raw_traces VALUES (?,?,?,?,?,?,?,?)", prev_raw_traces)
            if prev_raw_fts:
                conn.executemany("INSERT INTO raw_traces_fts (rowid, snippet_tok) VALUES (?, ?)", prev_raw_fts)
        living_info = [
            (s2n[s], s, str(extras.get(s, {}).get("embed_hash", "")), emb_texts.get(s, ""))
            for s, n in graph["nodes"].items() if not n.get("is_stub") and s in s2n
        ]
        vec_cnt = _sync_node_vectors_sqlite(conn, kb_root, living_info)
        raw_cnt = _sync_raw_traces_sqlite(conn, kb_root)
        graph["stats"]["vectors_cached"] = vec_cnt
        graph["stats"]["raw_traces_count"] = raw_cnt
        conn.executemany("INSERT INTO meta (k, v) VALUES (?, ?)", _meta_rows(graph, activity_sha))
        conn.executescript(_SCHEMA_V4_INDEXES); conn.commit()
    except Exception:
        conn.close()
        try: tmp.unlink()
        except OSError: pass
        raise
    conn.close()
    os.replace(tmp, dst)
    return dst


def load_graph_from_sqlite(kb_dir: Path, include_postings: bool = False, conn: Optional[sqlite3.Connection] = None) -> Optional[dict]:
    own, conn = conn is None, conn if conn is not None else _open_ro_db(db_path(kb_dir))
    if conn is None:
        return None
    try:
        if (meta := _read_schema_meta(conn)) is None:
            return None
        bm25_meta, nodes, n2s = json.loads(meta.get("bm25_meta", "{}")), {}, {}
        for r in conn.execute(f"SELECT {_NODE_COLS} FROM nodes"):
            nd = _row_to_node(r)
            if include_postings: nd["t_title"], nd["t_desc"], nd["t_body"] = {}, {}, {}
            nodes[nd["slug"]], n2s[int(r[0])] = nd, nd["slug"]
        adj: Dict[str, List[dict]] = defaultdict(list)
        for si, di, w, k in conn.execute("SELECT src_id, dst_id, weight, kind FROM edges ORDER BY src_id, weight DESC, dst_id"):
            if int(si) in n2s and int(di) in n2s:
                adj[n2s[int(si)]].append({"to": n2s[int(di)], "w": float(w), "kind": k})
        df_map: Dict[str, int] = {}
        if include_postings:
            for term, doc_cnt in conn.execute("SELECT term, doc FROM notes_fts_vocab"):
                df_map[term] = int(doc_cnt)
            col_key = {"title_tok": "t_title", "desc_tok": "t_desc", "body_tok": "t_body"}
            for term, nid, col, cnt in conn.execute("SELECT term, doc, col, COUNT(*) FROM notes_fts_inst GROUP BY term, doc, col"):
                if (s := n2s.get(int(nid))) and (ck := col_key.get(col)):
                    nodes[s][ck][term] = int(cnt)
        return {
            "version": 1, "built_at": meta.get("built_at", ""), "build_ms": safe_float(meta.get("build_ms"), 0.0),
            "stats": json.loads(meta.get("stats", "{}")),
            "bm25": {"n_docs": safe_int(bm25_meta.get("n_docs"), 0), "avg_title": safe_float(bm25_meta.get("avg_title"), 5.0), "avg_desc": safe_float(bm25_meta.get("avg_desc"), 20.0), "avg_body": safe_float(bm25_meta.get("avg_body"), 100.0), "df": df_map},
            "superseded": json.loads(meta.get("superseded", "[]")), "nodes": nodes, "adj": dict(adj),
        }
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return None
    finally:
        if own: conn.close()


def _apply_sqlite_delta(
    conn: sqlite3.Connection, removed_nids: List[int], replaced_nids: List[int],
    parsed_changed: List[Tuple[int, dict, dict, str]], unchanged_stubs: List[Tuple[str, int]],
    s2n: Dict[str, int], graph: dict, activity_sha: str, kb_root: Path,
    living_items: Sequence[Tuple[int, str, str, str]],
) -> None:
    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA journal_mode=DELETE"); conn.execute("PRAGMA synchronous=NORMAL")
    with conn:
        old_nids = removed_nids + replaced_nids
        for i in range(0, len(old_nids), SQL_CHUNK):
            b = old_nids[i : i + SQL_CHUNK]; conn.execute(f"DELETE FROM notes_fts WHERE rowid IN ({','.join('?' for _ in b)})", b)
        for i in range(0, len(removed_nids), SQL_CHUNK):
            b = removed_nids[i : i + SQL_CHUNK]
            conn.execute(f"DELETE FROM nodes WHERE id IN ({','.join('?' for _ in b)})", b)
            conn.execute(f"DELETE FROM node_vectors WHERE node_id IN ({','.join('?' for _ in b)})", b)
        if parsed_changed:
            fts_rows = [
                (nid, _fts5_tokens_str(n["t_title"]), _fts5_tokens_str(n["t_desc"]), _fts5_tokens_str(n["t_body"]))
                for nid, n, _, _ in parsed_changed if not n["is_stub"]
            ]
            if fts_rows:
                conn.executemany("INSERT INTO notes_fts (rowid, title_tok, desc_tok, body_tok) VALUES (?, ?, ?, ?)", fts_rows)
            bt_terms = {t for _, n, ex, _ in parsed_changed if not n["is_stub"] for t in ex.get("bt", "").split()}
            df_sub = {term: int(dc) for term, dc in _query_batched(conn, "SELECT term, doc FROM notes_fts_vocab WHERE term IN ({ph})", list(bt_terms))} if bt_terms else None
            conn.executemany("INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [_node_db_tuple(nid, n["slug"], n, ex, df_sub) for nid, n, ex, _ in parsed_changed])
        if unchanged_stubs: conn.executemany("UPDATE nodes SET moved_to = ? WHERE id = ?", unchanged_stubs)
        conn.execute("DELETE FROM edges")
        conn.executemany("INSERT INTO edges (src_id, dst_id, weight, kind) VALUES (?, ?, ?, ?)", [(s2n[s], s2n[e["to"]], float(e["w"]), str(e["kind"])) for s, outs in graph["adj"].items() if s in s2n for e in outs if e["to"] in s2n])
        vec_cnt = _sync_node_vectors_sqlite(conn, kb_root, living_items)
        raw_cnt = _sync_raw_traces_sqlite(conn, kb_root)
        graph["stats"]["vectors_cached"] = vec_cnt
        graph["stats"]["raw_traces_count"] = raw_cnt
        conn.executemany("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", _meta_rows(graph, activity_sha))


def _assemble_graph(nodes: Dict[str, dict], adj: Dict[str, List[dict]], superseded: Set[str], kind_counts: Counter, edges_total: int, df_map: Dict[str, int], pruned: int, mined: int, t0: float) -> dict:
    living = [n for n in nodes.values() if not n["is_stub"]]
    n_liv = max(1, len(living))
    return {
        "version": 1, "built_at": now_iso(), "build_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stats": {"living_nodes": len(living), "stub_nodes": len(nodes) - len(living), "superseded_nodes": len(superseded), "edges_total": edges_total, "edges_by_kind": dict(kind_counts), "tree_branches": dict(Counter(n["tree_branch"] for n in living)), "pruned_activity_entries": pruned, "mined_transcripts_now": mined, "vectors_cached": 0, "raw_traces_count": 0},
        "bm25": {"n_docs": len(living), "avg_title": round(sum(n["len_title"] for n in living) / n_liv, 2), "avg_desc": round(sum(n["len_desc"] for n in living) / n_liv, 2), "avg_body": round(sum(n["len_body"] for n in living) / n_liv, 2), "df": df_map},
        "superseded": sorted(superseded), "nodes": nodes, "adj": adj,
    }


def _open_existing_v4(dbp: Path) -> Tuple[Optional[sqlite3.Connection], Optional[Dict[str, str]], Dict[str, Tuple[int, dict, dict]], int]:
    if not dbp.is_file():
        return None, None, {}, 0
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(dbp))
        if (meta := _read_schema_meta(conn)) is None:
            conn.close(); return None, None, {}, 0
        db_map, max_nid = {}, 0
        for r in conn.execute(f"SELECT {_NODE_COLS}, mtime_ns, size, content_sha256, extra_json FROM nodes"):
            nid, nd = int(r[0]), _row_to_node(r)
            max_nid = max(max_nid, nid)
            nd["mtime_ns"], nd["size"], nd["content_sha256"] = int(r[13]), int(r[14]), str(r[15])
            ex = json.loads(r[16]) if r[16] else {}
            nd["source_docs"] = ex.get("source_docs", [])
            db_map[nd["slug"]] = (nid, nd, ex)
        return conn, meta, db_map, max_nid
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        if conn is not None: conn.close()
        return None, None, {}, 0


_open_existing_v3 = _open_existing_v4


def _collect_emb_texts_for_slugs(
    kb_root: Path, paths_by_slug: Dict[str, Path], nodes: Dict[str, dict], extras: Dict[str, dict],
    seed_texts: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    out = dict(seed_texts or {})
    for slug, nd in nodes.items():
        if nd.get("is_stub") or slug in out:
            continue
        p = paths_by_slug.get(slug) or (kb_root / nd["rel"])
        try:
            _, _, emb_t = _parse_note_file(p, kb_root, p.read_bytes(), p.stat(), slug)
            out[slug] = emb_t
        except OSError:
            continue
    return out


def build_brain_graph(kb_dir: Path, prune: bool = False, mine_transcripts: Optional[bool] = None) -> dict:
    """Build or incrementally update .dream/brain.db (Schema v4 FTS5 + vectors + L0 raw_traces) from $KB_DIR."""
    t0, kb_dir = time.perf_counter(), Path(kb_dir)
    kb_root = kb_dir.expanduser().resolve()
    seen_slugs, slug_paths = set(), []
    for p in collect_md_files(kb_root, include_index=False):
        s = p.stem if p.stem not in seen_slugs else f"{p.parent.name}/{p.stem}"
        seen_slugs.add(s); slug_paths.append((p, s))

    pruned_count = 0
    if prune:
        with file_lock(kb_dir / ".dream" / f".{ACTIVITY_FILENAME}.lock"):
            act = load_activity(kb_dir)
            pruned_count = prune_activity(act)
            save_activity(kb_dir, act)

    mined_now = 0
    if bool(mine_transcripts) if mine_transcripts is not None else bool(prune):
        living_slugs = set()
        for p, s in slug_paths:
            try:
                if p.stat().st_size > 400 or not is_stub_body(split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))[1]):
                    living_slugs.add(s)
            except OSError: continue
        mined_now = len(mine_transcript_coactivations(kb_dir, living_slugs).get("mined_files", []))

    activity = load_activity(kb_dir)
    has_act = bool(activity.get("nodes") or activity.get("coactivations") or activity.get("mined_transcripts") or activity.get("last_pruned"))
    activity_sha = sha256_bytes(json.dumps(activity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) if has_act else ""
    dbp = db_path(kb_dir)

    with file_lock(dbp.with_name(f".{DB_FILENAME}.lock")):
        conn, meta, db_by_slug, max_nid = _open_existing_v4(dbp)
        try:
            verify_sha, unchanged, changed_specs, cur_slugs = len(slug_paths) <= 200, [], [], set()
            paths_by_slug = {slug: p for p, slug in slug_paths}
            if conn is not None:
                for p, slug in slug_paths:
                    cur_slugs.add(slug)
                    try: st = p.stat()
                    except OSError: continue
                    rel, prev = p.resolve().relative_to(kb_root).as_posix(), db_by_slug.get(slug)
                    if prev and prev[1]["rel"] == rel:
                        if not verify_sha and prev[1]["mtime_ns"] == st.st_mtime_ns and prev[1]["size"] == st.st_size:
                            unchanged.append(slug); continue
                        try: raw_b = p.read_bytes()
                        except OSError: continue
                        if sha256_bytes(raw_b) == prev[1]["content_sha256"]:
                            if prev[1]["mtime_ns"] != st.st_mtime_ns or prev[1]["size"] != st.st_size:
                                conn.execute("UPDATE nodes SET mtime_ns=?, size=? WHERE id=?", (st.st_mtime_ns, st.st_size, prev[0]))
                            unchanged.append(slug); continue
                        changed_specs.append((p, slug, raw_b, st))
                    else:
                        try: changed_specs.append((p, slug, p.read_bytes(), st))
                        except OSError: continue
            removed = [s for s in db_by_slug if s not in cur_slugs] if conn is not None else []
            use_inc = conn is not None and meta is not None and (len(changed_specs) + len(removed)) <= max(15, len(slug_paths) // 4)

            if use_inc and conn is not None and meta is not None:
                emb_cfg = get_embed_config(kb_root)
                need_vec = False
                if emb_cfg["provider"] != "off":
                    living_unchanged = [db_by_slug[s][0] for s in unchanged if not db_by_slug[s][1].get("is_stub")]
                    try:
                        cached_cnt = conn.execute("SELECT COUNT(*) FROM node_vectors WHERE model = ?", (emb_cfg["model"],)).fetchone()[0]
                        need_vec = cached_cnt < len(living_unchanged)
                    except sqlite3.Error:
                        need_vec = True
                if not changed_specs and not removed and meta.get("activity_sha256", "") == activity_sha and not need_vec:
                    if conn.in_transaction:
                        conn.commit()
                    raw_cnt = _sync_raw_traces_sqlite(conn, kb_root)
                    if conn.in_transaction:
                        conn.commit()
                    hydrate = len(slug_paths) <= 200
                    if (g := load_graph_from_sqlite(kb_dir, include_postings=hydrate, conn=conn)) is not None:
                        g["build_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                        g["stats"].update({"pruned_activity_entries": pruned_count, "mined_transcripts_now": mined_now, "raw_traces_count": raw_cnt})
                        return g
                nodes = {s: db_by_slug[s][1] for s in unchanged}
                extras = {s: db_by_slug[s][2] for s in unchanged}
                s2n = {s: db_by_slug[s][0] for s in unchanged}
                parsed_changed, emb_seed = [], {}
                for p, slug, raw_b, st in changed_specs:
                    nd, ex, emb_t = _parse_note_file(p, kb_root, raw_b, st, slug)
                    nid = db_by_slug[slug][0] if slug in db_by_slug else (max_nid := max_nid + 1)
                    nodes[slug], extras[slug], s2n[slug], emb_seed[slug] = nd, ex, nid, emb_t
                    parsed_changed.append((nid, nd, ex, emb_t))
                adj, superseded, kind_counts, edges_total = _build_edges_and_superseded(nodes, extras, activity)
                graph = _assemble_graph(nodes, adj, superseded, kind_counts, edges_total, {}, pruned_count, mined_now, t0)
                all_emb = _collect_emb_texts_for_slugs(kb_root, paths_by_slug, nodes, extras, emb_seed) if emb_cfg["provider"] != "off" else emb_seed
                living_items = [(s2n[s], s, str(extras[s].get("embed_hash", "")), all_emb.get(s, "")) for s, n in nodes.items() if not n.get("is_stub") and s in s2n]
                _apply_sqlite_delta(conn, [db_by_slug[s][0] for s in removed], [db_by_slug[s][0] for _, s, _, _ in changed_specs if s in db_by_slug], parsed_changed, [(nodes[s]["moved_to"], s2n[s]) for s in unchanged if nodes[s]["is_stub"]], s2n, graph, activity_sha, kb_root, living_items)
                if len(slug_paths) <= 200 and (hyd := load_graph_from_sqlite(kb_dir, include_postings=True, conn=conn)) is not None:
                    hyd["build_ms"] = graph["build_ms"]
                    return hyd
                return graph
        finally:
            if conn is not None: conn.close()

        nodes, extras, emb_texts = {}, {}, {}
        for p, slug in slug_paths:
            try: nd, ex, emb_t = _parse_note_file(p, kb_root, p.read_bytes(), p.stat(), slug)
            except OSError: continue
            nodes[slug], extras[slug], emb_texts[slug] = nd, ex, emb_t
        adj, superseded, kind_counts, edges_total = _build_edges_and_superseded(nodes, extras, activity)
        df = Counter(t for n in nodes.values() if not n["is_stub"] for t in (set(n["t_title"]) | set(n["t_desc"]) | set(n["t_body"])))
        graph = _assemble_graph(nodes, adj, superseded, kind_counts, edges_total, dict(df), pruned_count, mined_now, t0)
        save_graph_sqlite(kb_dir, graph, extras=extras, activity_sha=activity_sha, emb_texts=emb_texts)
        legacy_gp = kb_dir / ".dream" / "brain_graph.json"
        if legacy_gp.is_file():
            try:
                legacy_gp.unlink()
            except OSError:
                pass
        return graph


def load_or_build_graph(kb_dir: Path, conn: Optional[sqlite3.Connection] = None) -> dict:
    if (loaded := load_graph_from_sqlite(kb_dir, include_postings=False, conn=conn)) is not None:
        return loaded
    return build_brain_graph(kb_dir)


# --- SAG 2.0 Dynamic Hyperedges ---
def _is_bridge_entity(term: str, query_terms: Set[str]) -> bool:
    if not term or term in query_terms or term in ASCII_STOPWORDS or term in CJK_STOPWORDS:
        return False
    return (len(term) >= 3 and not term.isdigit()) if all(ord(c) < 128 for c in term) else (len(term) >= 2)


def _finalize_hyperedges(pair_entities: Dict[Tuple[str, str], List[Tuple[float, str]]]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = defaultdict(list)
    for (src, dst), ents in pair_entities.items():
        ents.sort(key=lambda x: (-x[0], x[1]))
        out[src].append({"to": dst, "w": min(0.72, round(ents[0][0] + sum(w * 0.28 for w, _ in ents[1:3]), 4)), "kind": "hyperedge:" + "+".join(t for _, t in ents[:2])})
    return dict(out)


def _build_dynamic_hyperedges_sqlite(conn: sqlite3.Connection, seed_nids: List[int], n2s: Dict[int, str], q_terms: Set[str], n_docs: int, reached: Set[int]) -> Dict[str, List[dict]]:
    if not seed_nids or n_docs < 2:
        return {}
    max_df, max_idf = min(8, max(2, int(n_docs * 0.08))), _bm25_idf(2, max(2, n_docs))
    try:
        seed_cands: Dict[int, Tuple[str, List[str]]] = {}
        all_cands: Set[str] = set()
        for nid, ex_raw in _query_batched(conn, "SELECT id, extra_json FROM nodes WHERE id IN ({ph}) AND is_stub = 0", seed_nids):
            ni = int(nid)
            src = n2s.get(ni)
            if not src or not ex_raw:
                continue
            bt = json.loads(ex_raw).get("bt", "")
            cands = [t for t in bt.split() if t not in q_terms] if bt else []
            if cands:
                seed_cands[ni] = (src, cands)
                all_cands.update(cands)
        if not all_cands:
            return {}
        rare_df = {
            term: int(doc_cnt)
            for term, doc_cnt in _query_batched(conn, "SELECT term, doc FROM notes_fts_vocab WHERE term IN ({ph}) AND doc BETWEEN 2 AND ?", list(all_cands), extra=(max_df,))
        }
        if not rare_df:
            return {}
        seed_terms: Dict[int, Tuple[str, List[Tuple[int, str]]]] = {}
        needed: Set[str] = set()
        for ni, (src, cands) in seed_cands.items():
            picked = sorted((rare_df[t], t) for t in cands if t in rare_df)[:24]
            if picked:
                seed_terms[ni] = (src, picked)
                needed.update(t for _, t in picked)
        if not needed:
            return {}
        t2dst_nids: Dict[str, Set[int]] = defaultdict(set)
        unknown_nids: Set[int] = set()
        for term, doc, col, cnt in _query_batched(
            conn,
            "SELECT term, doc, col, COUNT(*) FROM notes_fts_inst WHERE term IN ({ph}) GROUP BY term, doc, col",
            list(needed),
        ):
            if col != "body_tok" or int(cnt) >= 2:
                di = int(doc)
                t2dst_nids[term].add(di)
                if di not in n2s:
                    unknown_nids.add(di)
        if unknown_nids:
            for nid, slug in _query_batched(conn, "SELECT id, slug FROM nodes WHERE id IN ({ph}) AND is_stub = 0", list(unknown_nids)):
                n2s[int(nid)] = slug
        pair_ents: Dict[Tuple[str, str], List[Tuple[float, str]]] = defaultdict(list)
        for ni, (src, picked) in seed_terms.items():
            used = 0
            for df_c, t in picked:
                partners = [di for di in t2dst_nids.get(t, ()) if di != ni and di in n2s]
                if not partners:
                    continue
                w = 0.24 + 0.30 * min(1.0, _bm25_idf(df_c, n_docs) / max(1e-6, max_idf))
                for di in partners:
                    reached.add(di)
                    pair_ents[(src, n2s[di])].append((w, t))
                used += 1
                if used >= 10:
                    break
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return {}
    return _finalize_hyperedges(pair_ents)


# --- Recall Engine (Seed-First 1-Conn SQLite + Relative Top-Gap Dynamic Pruning) ---
def _recency_factor(valid_from: str, note_type: str, today: datetime.date) -> float:
    if not valid_from or not ISO_DATE_RE.fullmatch(valid_from):
        return 0.92
    try: age = max(0, (today - datetime.date.fromisoformat(valid_from)).days)
    except ValueError: return 0.92
    return 0.72 + 0.28 * math.exp(-math.log(2) * (age / TYPE_HALF_LIFE_DAYS.get(note_type, 240.0)))


def _hebbian_node_boost(slug: str, activity: dict, now: datetime.datetime) -> float:
    info = activity.get("nodes", {}).get(slug)
    if not isinstance(info, dict) or (st := safe_float(info.get("strength", info.get("count", 0)))) <= 0:
        return 1.0
    last_dt = parse_iso_dt(str(info.get("last_accessed", "")))
    rec = (0.5 + 0.5 * math.exp(-max(0.0, (now - last_dt).total_seconds() / 86400.0) / 45.0)) if last_dt else 1.0
    return min(1.35, 1.0 + 0.12 * math.log1p(st) * rec)


def _score_seeds(query: str, q_low: str, unique_q: List[str], nodes: Dict[str, dict], bm25: dict, synonym_groups: Sequence[Sequence[str]], scope_branch: Optional[str]) -> Tuple[List[Tuple[str, float]], Dict[str, List[str]], List[dict]]:
    n_docs, df = max(1, safe_int(bm25.get("n_docs"), 1)), bm25.get("df", {})
    avg_t, avg_d, avg_b = max(1.0, safe_float(bm25.get("avg_title"), 5.0)), max(1.0, safe_float(bm25.get("avg_desc"), 20.0)), max(1.0, safe_float(bm25.get("avg_body"), 100.0))
    idf_map = {t: _bm25_idf(int(df[t]), n_docs) for t in unique_q if int(df.get(t, 0)) > 0}
    triggered_syn = _expand_query_synonyms(query, q_low, unique_q, synonym_groups, df, n_docs)
    raw_seeds, matched_terms = {}, {}

    if idf_map or triggered_syn:
        total_q_idf = sum(idf_map.values()) + sum(max(g["exp_idfs"].values()) for g in triggered_syn if not g["exact_toks"] and g["exp_idfs"])
        for slug, nd in nodes.items():
            if nd.get("is_stub"): continue
            tt, td, tb = nd.get("t_title", {}), nd.get("t_desc", {}), nd.get("t_body", {})
            lt, ld, lb = int(nd.get("len_title", 0)), int(nd.get("len_desc", 0)), int(nd.get("len_body", 0))
            fs = lambda tok: 3.2 * _bm25_tf(int(tt.get(tok, 0)), lt, avg_t) + 2.0 * _bm25_tf(int(td.get(tok, 0)), ld, avg_d) + _bm25_tf(int(tb.get(tok, 0)), lb, avg_b)
            score, matched_idf, matched, exact_s = 0.0, 0.0, [], {}
            for tok, idf in idf_map.items():
                if tt.get(tok) or td.get(tok) or tb.get(tok):
                    matched.append(tok); matched_idf += idf; exact_s[tok] = idf * fs(tok); score += exact_s[tok]
            for grp in triggered_syn:
                ex_hits = [t for t in grp["exact_toks"] if t in exact_s]
                ex_sc = sum(exact_s[t] for t in ex_hits)
                g_hits = sorted(((idf * fs(tok), idf, tok) for tok, idf in grp["exp_idfs"].items() if tt.get(tok) or td.get(tok) or tb.get(tok)), key=lambda x: -x[0])
                if g_hits and (syn_s := SYNONYM_WEIGHT * (g_hits[0][0] + (0.25 * g_hits[1][0] if len(g_hits) > 1 else 0.0))) > ex_sc:
                    score += syn_s - ex_sc
                    if not ex_hits: matched_idf += SYNONYM_WEIGHT * g_hits[0][1]
                    matched.append(f"~{g_hits[0][2]}")
            if score > 0:
                if slug.lower() in q_low: score *= 1.6
                energy = (score / (3.2 * max(total_q_idf, 3.5))) * (0.45 + 0.55 * min(1.0, matched_idf / max(1e-6, total_q_idf)))
                if scope_branch:
                    br = nd.get("tree_branch", "")
                    energy *= 1.22 if br == scope_branch else (1.04 if br in ("lessons", "meta") else (0.72 if br.startswith("projects/") else 1.0))
                if energy >= 0.06:
                    raw_seeds[slug], matched_terms[slug] = energy, matched
    return sorted(raw_seeds.items(), key=lambda x: -x[1])[:12], matched_terms, triggered_syn


def _merge_hyperedges(adj: Dict[str, List[dict]], dyn: Dict[str, List[dict]]) -> Dict[str, List[dict]]:
    if not dyn: return adj
    merged = {k: list(v) for k, v in adj.items()}
    for src, h_list in dyn.items():
        seen, added = {e["to"] for e in merged.get(src, [])}, 0
        for he in sorted(h_list, key=lambda e: (-e["w"], e["to"])):
            if he["to"] not in seen:
                merged.setdefault(src, []).append(he); seen.add(he["to"]); added += 1
                if added >= 4: break
    return merged


def _spread_and_score(top_seeds: List[Tuple[str, float]], nodes: Dict[str, dict], adj: Dict[str, List[dict]], superseded_set: Set[str], activity: dict, matched_terms: Dict[str, List[str]], sem_scores: Dict[str, float], q_low: str, alpha: float, hops: int, now: datetime.datetime) -> List[dict]:
    seed_energy, frontier = dict(top_seeds), dict(top_seeds)
    spread_accum, prop_traces = defaultdict(float), defaultdict(list)
    for hop in range(1, max(0, hops) + 1):
        next_f, hop_scale = defaultdict(float), (alpha if hop == 1 else alpha * 0.75)
        for src, energy in frontier.items():
            if energy < 0.08 or not adj.get(src): continue
            outs = adj[src]
            s_outs = [e for e in outs if not str(e["kind"]).startswith("hyperedge:")]
            h_outs = [e for e in outs if str(e["kind"]).startswith("hyperedge:")]
            channels = ([(s_outs, sum(e["w"] for e in s_outs) ** 0.62, 1.0)] if s_outs else []) + ([(h_outs, sum(e["w"] for e in h_outs) ** 0.62, 0.78)] if (h_outs and hop == 1) else [])
            for ch_edges, deg_norm, ch_scale in channels:
                if deg_norm <= 0: continue
                for e in ch_edges:
                    dst, w, kind = e["to"], float(e["w"]), str(e["kind"])
                    if nodes.get(dst, {}).get("is_stub") and (mt := nodes[dst].get("moved_to", "")) in nodes:
                        dst, kind = mt, f"{kind}→moved_to"
                    if dst != src and (delta := hop_scale * ch_scale * energy * (w / deg_norm)) >= 0.025:
                        next_f[dst] += delta; spread_accum[dst] += delta; prop_traces[dst].append((delta, src, kind, hop))
        frontier = dict(next_f)

    today, scored = now.date(), []
    for slug in set(seed_energy) | set(spread_accum):
        if not (nd := nodes.get(slug)) or nd.get("is_stub"): continue
        sv, spv = seed_energy.get(slug, 0.0), spread_accum.get(slug, 0.0)
        combined = sv + min(0.85, spv)
        inhibited = slug in superseded_set and slug.lower() not in q_low
        if inhibited: combined *= 0.35
        tm, cm = TYPE_PRIORS.get(nd.get("type", ""), 1.0), CONFIDENCE_FACTORS.get(nd.get("confidence", "medium"), 1.0)
        rm, hm = _recency_factor(nd.get("valid_from", ""), nd.get("type", ""), today), _hebbian_node_boost(slug, activity, now)
        via, seen_v = [], set()
        for delta, src, kind, hop in sorted(prop_traces.get(slug, []), key=lambda x: -x[0]):
            if src not in seen_v:
                seen_v.add(src); via.append({"from": src, "kind": kind, "hop": hop, "delta": round(delta, 3)})
                if len(via) >= 3: break
        trust = derive_note_trust(
            nd.get("type") or "",
            nd.get("confidence") or "medium",
            superseded_by=("superseded" if slug in superseded_set else ""),
            valid_from=nd.get("valid_from") or "",
        )
        scored.append({
            "slug": slug, "rel": nd["rel"], "tree_branch": nd["tree_branch"], "type": nd.get("type") or "note",
            "confidence": nd.get("confidence") or "medium", "valid_from": nd.get("valid_from") or "", "description": nd.get("description") or "",
            "trust": trust,
            "score": round(combined * tm * cm * rm * hm, 3), "seed_score": round(sv, 3), "semantic_score": round(sem_scores.get(slug, 0.0), 3),
            "spread_score": round(spv, 3), "matched_terms": matched_terms.get(slug, [])[:8], "via": via, "inhibited": inhibited,
            "multipliers": {"type": round(tm, 2), "confidence": round(cm, 2), "recency": round(rm, 2), "hebbian": round(hm, 2)},
        })
    scored.sort(key=lambda x: (-x["score"], -x["seed_score"], x["slug"]))
    return scored


def _search_dense_vectors_sqlite(
    conn: sqlite3.Connection, kb_dir: Path, query: str, scope_branch: Optional[str], *, top_k: int = 12,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Query cached float32 vectors in brain.db; strict timeout & fail-open to empty dicts."""
    cfg = get_embed_config(kb_dir)
    if cfg["provider"] == "off" or not cfg["model"]:
        return {}, {}
    try:
        rows = conn.execute(
            "SELECT n.slug, n.tree_branch, v.dim, v.vec FROM node_vectors v "
            "JOIN nodes n ON n.id = v.node_id WHERE n.is_stub = 0 AND v.model = ?",
            (cfg["model"],),
        ).fetchall()
    except sqlite3.Error:
        return {}, {}
    if not rows:
        return {}, {}
    try:
        qvecs = embed_texts([query], cfg, timeout_sec=max(0.10, cfg["timeout_ms"] / 1000.0))
        packed = _pack_f32_norm(qvecs[0]) if qvecs else None
    except Exception as exc:
        print(f"[agent-dream-brain] warning: dense query skipped ({exc})", file=sys.stderr)
        return {}, {}
    if packed is None:
        return {}, {}
    q_dim, q_bytes = packed
    scored: List[Tuple[float, str, float]] = []
    if _np is not None:
        valid = [(str(sl), str(br), bytes(vb)) for sl, br, dm, vb in rows if int(dm) == q_dim]
        if valid:
            q_arr = _np.frombuffer(q_bytes, dtype="<f4")
            mat = _np.vstack([_np.frombuffer(vb, dtype="<f4") for _, _, vb in valid])
            sims = mat @ q_arr
            for (sl, br, _), cos_raw in zip(valid, sims.tolist()):
                cos = float(cos_raw)
                if cos < 0.45:
                    continue
                eff = max(0.0, (cos - 0.35) / 0.65) * 1.8
                if scope_branch:
                    eff *= 1.08 if br == scope_branch else (0.90 if br.startswith("projects/") else 1.0)
                scored.append((eff, sl, round(cos, 3)))
    else:
        q_arr = array("f")
        q_arr.frombytes(q_bytes)
        for sl, br, dm, vb in rows:
            if int(dm) != q_dim:
                continue
            v_arr = array("f")
            v_arr.frombytes(vb)
            cos = sum(a * b for a, b in zip(v_arr, q_arr))
            if cos < 0.45:
                continue
            eff = max(0.0, (cos - 0.35) / 0.65) * 1.8
            if scope_branch:
                eff *= 1.08 if br == scope_branch else (0.90 if br.startswith("projects/") else 1.0)
            scored.append((eff, str(sl), round(cos, 3)))
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = scored[:top_k]
    return {sl: round(eff, 4) for eff, sl, _ in top}, {sl: cos for _, sl, cos in top}


def _recall_sqlite_seed_first(
    kb_dir: Path, query: str, q_low: str, unique_q: List[str], synonym_groups: Sequence[Sequence[str]],
    scope_branch: Optional[str], hops: int, alpha: float, activity: dict, now: datetime.datetime,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Tuple[List[dict], int, Set[str], str]]:
    own, conn = conn is None, conn if conn is not None else _open_ro_db(db_path(kb_dir))
    if conn is None: return None
    try:
        if (meta := _read_schema_meta(conn)) is None: return None
        bm25_meta, superseded_set = json.loads(meta.get("bm25_meta", "{}")), set(json.loads(meta.get("superseded", "[]")))
        n_docs = max(1, safe_int(bm25_meta.get("n_docs"), 1))
        dense_seeds, sem_cos = _search_dense_vectors_sqlite(conn, kb_dir, query, scope_branch, top_k=12)
        hybrid_mode = "hybrid+bm25+dense" if dense_seeds else "bm25"

        q_set, cand_terms = set(unique_q), set(unique_q)
        for grp in synonym_groups:
            if any(_term_matches_query(t, query, q_low, q_set) for t in grp):
                cand_terms.update(_synonym_group_tokens(grp))
        df_map: Dict[str, int] = {}
        for term, doc_cnt in _query_batched(conn, "SELECT term, doc FROM notes_fts_vocab WHERE term IN ({ph})", list(cand_terms)):
            if int(doc_cnt) > 0:
                df_map[term] = int(doc_cnt)
        active_terms = sorted(df_map, key=lambda t: (df_map[t], t))

        cand_nids: Set[int] = set()
        if active_terms:
            for i in range(0, len(active_terms), _FTS5_MATCH_CHUNK):
                expr = _fts5_match_expr(active_terms[i : i + _FTS5_MATCH_CHUNK])
                if not expr:
                    continue
                for (rid,) in conn.execute(
                    "SELECT rowid FROM notes_fts WHERE notes_fts MATCH ? ORDER BY bm25(notes_fts, 3.2, 2.0, 1.0) LIMIT ?",
                    (expr, _FTS5_CANDIDATE_LIMIT),
                ):
                    cand_nids.add(int(rid))
        if not cand_nids and not dense_seeds:
            return [], n_docs, set(unique_q), hybrid_mode

        posts_by_nid: Dict[int, Tuple[Dict[str, int], Dict[str, int], Dict[str, int]]] = {}
        if active_terms and cand_nids:
            col_idx = {"title_tok": 0, "desc_tok": 1, "body_tok": 2}
            for term, doc, col, cnt in _query_batched(
                conn,
                "SELECT term, doc, col, COUNT(*) FROM notes_fts_inst WHERE term IN ({ph}) GROUP BY term, doc, col",
                active_terms,
            ):
                nid_i = int(doc)
                if nid_i in cand_nids and (ci := col_idx.get(col)) is not None:
                    posts_by_nid.setdefault(nid_i, ({}, {}, {}))[ci][term] = int(cnt)

        seed_nodes, n2s, s2n = {}, {}, {}
        lite_sql = "SELECT id, slug, tree_branch, is_stub, len_title, len_desc, len_body FROM nodes"
        for nid, slug, br, is_stub, lt, ld, lb in _query_batched(conn, lite_sql + " WHERE id IN ({ph})", list(posts_by_nid)):
            nid_i = int(nid); n2s[nid_i], s2n[slug] = slug, nid_i
            tt, td, tb = posts_by_nid.get(nid_i, ({}, {}, {}))
            seed_nodes[slug] = {"slug": slug, "tree_branch": br, "is_stub": bool(is_stub), "len_title": int(lt), "len_desc": int(ld), "len_body": int(lb), "t_title": tt, "t_desc": td, "t_body": tb}
        if dense_seeds:
            missing_dense = [s for s in dense_seeds if s not in s2n]
            for nid, slug, br, is_stub, lt, ld, lb in _query_batched(conn, lite_sql + " WHERE slug IN ({ph})", missing_dense):
                nid_i = int(nid); n2s[nid_i], s2n[slug] = slug, nid_i

        bm25 = {"n_docs": n_docs, "avg_title": safe_float(bm25_meta.get("avg_title"), 5.0), "avg_desc": safe_float(bm25_meta.get("avg_desc"), 20.0), "avg_body": safe_float(bm25_meta.get("avg_body"), 100.0), "df": df_map}
        top_seeds, matched_terms, triggered_syn = _score_seeds(query, q_low, unique_q, seed_nodes, bm25, synonym_groups, scope_branch) if seed_nodes else ([], {}, [])
        if dense_seeds:
            seed_map = dict(top_seeds)
            bm_rank = {s: idx for idx, (s, _) in enumerate(top_seeds, 1)}
            dn_rank = {s: idx for idx, s in enumerate(dense_seeds, 1)}
            for sl in set(seed_map) | set(dense_seeds):
                if sl not in s2n:
                    continue
                bv, dv = seed_map.get(sl, 0.0), dense_seeds.get(sl, 0.0)
                rrf = (1.0 / (20 + bm_rank[sl]) if sl in bm_rank else 0.0) + (1.0 / (20 + dn_rank[sl]) if sl in dn_rank else 0.0)
                seed_map[sl] = max(bv, dv) + 0.25 * min(bv, dv) + 1.2 * rrf
            top_seeds = sorted(seed_map.items(), key=lambda x: -x[1])[:12]
        if not top_seeds:
            return [], n_docs, set(unique_q), hybrid_mode

        seed_nids = [s2n[s] for s, _ in top_seeds if s in s2n]
        reached, frontier_nids, fetched, adj_by_id = set(seed_nids), set(seed_nids), set(), defaultdict(list)
        for _ in range(max(1, hops)):
            if not (to_q := [nid for nid in frontier_nids if nid not in fetched]): break
            next_f: Set[int] = set()
            for si, di, w, k in _query_batched(conn, "SELECT src_id, dst_id, weight, kind FROM edges WHERE src_id IN ({ph}) ORDER BY weight DESC, dst_id", to_q):
                adj_by_id[int(si)].append((int(di), float(w), k)); next_f.add(int(di)); reached.add(int(di))
            fetched.update(to_q)
            if (new_nids := [nid for nid in next_f if nid not in n2s]):
                stub_t = []
                for nid, slug, is_stub, mt in _query_batched(conn, "SELECT id, slug, is_stub, moved_to FROM nodes WHERE id IN ({ph})", new_nids):
                    n2s[int(nid)], s2n[slug] = slug, int(nid)
                    if is_stub and mt: stub_t.append(mt)
                for nid, slug in _query_batched(conn, "SELECT id, slug FROM nodes WHERE slug IN ({ph})", stub_t):
                    n2s[int(nid)], s2n[slug] = slug, int(nid); next_f.add(int(nid)); reached.add(int(nid))
            frontier_nids = next_f

        strong_nids = [s2n[s] for s, val in top_seeds[:4] if val >= 0.25 and s in s2n]
        q_exp = set(unique_q) | {t for g in triggered_syn for t in g["exp_idfs"]}
        dyn_edges = _build_dynamic_hyperedges_sqlite(conn, strong_nids, n2s, q_exp, n_docs, reached)
        full_nodes, stub_mt = {}, []
        for r in _query_batched(conn, f"SELECT {_NODE_COLS} FROM nodes WHERE id IN ({{ph}})", list(reached)):
            nd = _row_to_node(r); n2s[int(r[0])], full_nodes[nd["slug"]] = nd["slug"], nd
            if nd["is_stub"] and nd["moved_to"]: stub_mt.append(nd["moved_to"])
        for r in _query_batched(conn, f"SELECT {_NODE_COLS} FROM nodes WHERE slug IN ({{ph}})", [s for s in stub_mt if s not in full_nodes]):
            nd = _row_to_node(r); n2s[int(r[0])], full_nodes[nd["slug"]] = nd["slug"], nd
        adj = {n2s[si]: [{"to": n2s[di], "w": w, "kind": k} for di, w, k in outs if di in n2s] for si, outs in adj_by_id.items() if si in n2s}
        return _spread_and_score(top_seeds, full_nodes, _merge_hyperedges(adj, dyn_edges), superseded_set, activity, matched_terms, sem_cos, q_low, alpha, hops, now), n_docs, q_exp, hybrid_mode
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return None
    finally:
        if own: conn.close()


def _parse_iso_date_arg(val: Optional[str], field: str) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if not ISO_DATE_RE.fullmatch(s):
        raise ValueError(f"Invalid '{field}': expected YYYY-MM-DD.")
    try:
        datetime.date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"Invalid '{field}': not a valid calendar date.")
    return s


def _matches_date_window(valid_from: str, since_d: Optional[str], until_d: Optional[str]) -> bool:
    if not since_d and not until_d:
        return True
    vf = (valid_from or "").strip()[:10]
    if not ISO_DATE_RE.fullmatch(vf):
        return False
    if since_d and vf < since_d:
        return False
    if until_d and vf > until_d:
        return False
    return True


def _rank_next_clues(act_counts: Counter, df_map: Dict[str, int], n_docs: int, max_clues: int) -> List[Dict[str, Any]]:
    cands: List[Tuple[float, int, str, int]] = []
    for term, act_cnt in act_counts.items():
        dc = int(df_map.get(term, 0))
        unseen = dc - int(act_cnt)
        if dc < 2 or unseen < 1:
            continue
        cands.append((_bm25_idf(dc, max(2, n_docs)), unseen, term, dc))
    cands.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [{"term": t, "notes": dc, "unseen_notes": unseen} for _, unseen, t, dc in cands[: max(0, max_clues)]]


def _collect_next_clues_sqlite(
    conn: sqlite3.Connection,
    activated_slugs: Sequence[str],
    excluded_terms: Set[str],
    n_docs: int,
    max_clues: int = MAX_CLUES_DEFAULT,
) -> List[Dict[str, Any]]:
    if not activated_slugs or n_docs < 2 or max_clues <= 0:
        return []
    max_df = min(CLUE_DF_CAP, max(2, int(n_docs * 0.10)))
    act_counts: Counter = Counter()
    try:
        for ex_raw, in _query_batched(conn, "SELECT extra_json FROM nodes WHERE slug IN ({ph}) AND is_stub = 0", list(activated_slugs)):
            if not ex_raw:
                continue
            bt = json.loads(ex_raw).get("bt", "")
            for tok in dict.fromkeys(bt.split()):
                if _is_bridge_entity(tok, excluded_terms):
                    act_counts[tok] += 1
        if not act_counts:
            return []
        df_map = {
            term: int(dc)
            for term, dc in _query_batched(conn, "SELECT term, doc FROM notes_fts_vocab WHERE term IN ({ph}) AND doc BETWEEN 2 AND ?", list(act_counts), extra=(max_df,))
        }
        return _rank_next_clues(act_counts, df_map, n_docs, max_clues)
    except (sqlite3.Error, json.JSONDecodeError, ValueError):
        return []


def search_raw_traces(
    kb_dir: Path, query: str, *, top_k: int = 5, since: str = "", until: str = "",
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Zero-token deterministic Z-Mem L0 search over indexed raw transcript turns."""
    q_toks = list(dict.fromkeys(tokenize(query)))
    expr = _fts5_match_expr(q_toks)
    if not expr:
        return []
    since_d, until_d = _parse_iso_date_arg(since, "since"), _parse_iso_date_arg(until, "until")
    own, conn = conn is None, conn if conn is not None else _open_ro_db(db_path(kb_dir))
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT r.id, r.file, r.turn_id, r.role, r.trust, r.sent_date, r.project_hint, r.snippet, "
            "bm25(raw_traces_fts) AS rank "
            "FROM raw_traces_fts JOIN raw_traces r ON r.id = raw_traces_fts.rowid "
            "WHERE raw_traces_fts MATCH ? ORDER BY rank LIMIT ?",
            (expr, max(10, top_k * 4)),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for _id, fn, turn, role, trust, sdate, _phint, snip, rank in rows:
            if (since_d or until_d) and not _matches_date_window(str(sdate or ""), since_d, until_d):
                continue
            tw = _EVIDENCE_TRUST_WEIGHTS.get(str(trust), 0.85)
            out.append({
                "file": str(fn), "turn": str(turn), "role": str(role), "trust": str(trust),
                "sent_at": str(sdate), "via_slug": "*", "score": round(max(0.1, -float(rank)) * tw, 3),
                "text": str(snip),
            })
            if len(out) >= max(1, top_k):
                break
        return out
    except sqlite3.Error:
        return []
    finally:
        if own: conn.close()


def _conditional_rerank(
    kb_dir: Path, query: str, candidates: List[Dict[str, Any]], hybrid_mode: str, *, rerank: bool = False,
) -> Tuple[List[Dict[str, Any]], str]:
    if not rerank or len(candidates) < 3:
        return candidates, hybrid_mode
    cfg = get_rerank_config(kb_dir)
    if cfg["provider"] not in ("llm", "http") or not cfg["url"]:
        return candidates, hybrid_mode
    close_gap = (candidates[0]["score"] - candidates[1]["score"]) < 0.25
    zero_lex = candidates[0].get("seed_score", 0.0) == 0.0
    if not (close_gap or zero_lex or hybrid_mode == "hybrid+bm25+dense"):
        return candidates, hybrid_mode
    top_slice = [dict(c) for c in candidates[:10]]
    tail = candidates[10:]
    tmo = max(0.2, min(3.0, cfg["timeout_ms"] / 1000.0))
    headers = {"Content-Type": "application/json", "User-Agent": "agent-dream/1.0"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    try:
        import urllib.parse
        parsed = urllib.parse.urlparse(cfg["url"])
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return candidates, hybrid_mode
        scores_by_idx: Dict[int, float] = {}
        if cfg["provider"] == "http":
            docs = [f"{c['slug']} ({c['type']}): {str(c.get('description') or '')[:160]}" for c in top_slice]
            payload = {"model": cfg["model"], "query": query, "documents": docs}
            req = urllib.request.Request(cfg["url"], data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            for r in (data.get("results") if isinstance(data, dict) else []) or []:
                if isinstance(r, dict) and isinstance(r.get("index"), int):
                    scores_by_idx[int(r["index"])] = max(0.0, min(1.0, float(r.get("relevance_score", 0.0))))
        else:
            listing = "\n".join(f"{i}. [{c['slug']}] ({c['type']}): {str(c.get('description') or '')[:140]}" for i, c in enumerate(top_slice))
            prompt = (
                "Score relevance (0.0 to 1.0) of each memory note to the user query. "
                "Return ONLY JSON {\"scores\": {\"0\": 0.9, ...}}.\n"
                f"Query: {query}\nNotes:\n{listing}"
            )
            payload = {
                "model": cfg["model"],
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "max_tokens": 160,
                "temperature": 0.0,
            }
            req = urllib.request.Request(cfg["url"], data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            txt = data["choices"][0]["message"]["content"]
            m_obj = re.search(r"\{[\s\S]*\}", txt)
            parsed_scores = json.loads(m_obj.group(0)) if m_obj else {}
            raw_map = parsed_scores.get("scores", parsed_scores) if isinstance(parsed_scores, dict) else {}
            if isinstance(raw_map, dict):
                for k, v in raw_map.items():
                    with __import__("contextlib").suppress(TypeError, ValueError):
                        scores_by_idx[int(k)] = max(0.0, min(1.0, float(v)))
        if not scores_by_idx:
            return candidates, hybrid_mode
        max_orig = max(1e-6, max(float(c["score"]) for c in top_slice))
        for i, c in enumerate(top_slice):
            if i in scores_by_idx:
                orig_n = float(c["score"]) / max_orig
                rr = scores_by_idx[i]
                c["rerank_score"] = round(rr, 3)
                c["score"] = round(max_orig * (0.55 * orig_n + 0.45 * rr), 3)
        top_slice.sort(key=lambda x: (-x["score"], -x.get("seed_score", 0.0), x["slug"]))
        return top_slice + tail, (f"{hybrid_mode}+rerank" if "+rerank" not in hybrid_mode else hybrid_mode)
    except Exception:
        return candidates, hybrid_mode


def recall_memories(
    kb_dir: Path, query: str, cwd: str = "", top_k: int = DEFAULT_TOP_K, threshold: float = DEFAULT_THRESHOLD,
    alpha: float = DEFAULT_ALPHA, hops: int = DEFAULT_HOPS, graph: Optional[dict] = None, now: Optional[datetime.datetime] = None,
    auto_build: bool = True, conn: Optional[sqlite3.Connection] = None, activity: Optional[dict] = None,
    synonym_groups: Optional[List[List[str]]] = None, project_map: Optional[Dict[str, str]] = None,
    since: str = "", until: str = "", relative_prune: float = RELATIVE_PRUNE_RATIO,
    rerank: bool = False, include_raw_fallback: bool = True,
) -> dict:
    _ = graph
    since_d = _parse_iso_date_arg(since, "since")
    until_d = _parse_iso_date_arg(until, "until")
    if since_d and until_d and since_d > until_d:
        raise ValueError("Invalid date range: 'since' must not be after 'until'.")
    date_filter = {"since": since_d, "until": until_d} if (since_d or until_d) else None

    t0, kb_dir = time.perf_counter(), Path(kb_dir)
    now, unique_q = now or datetime.datetime.now().astimezone(), list(dict.fromkeys(tokenize(query)))
    empty = lambda scope=None, toks=None, mode="bm25", raw_hits=None: {
        "query": query, "tokens": toks or [], "scope_branch": scope, "hybrid_mode": mode, "threshold": threshold,
        "date_filter": date_filter, "activated": [], "next_clues": [], "raw_trace_hits": raw_hits or [],
        "below_gate_top": None, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
    if not query or not query.strip(): return empty()

    q_low, syn_groups = query.lower(), synonym_groups if synonym_groups is not None else load_synonyms(kb_dir)
    act = activity if activity is not None else load_activity(kb_dir, readonly=True)
    scope_branch = None
    if cwd:
        proj, tdir = infer_project_and_target(cwd, kb_dir, project_map if project_map is not None else load_project_map(kb_dir))
        if tdir.startswith("projects/"): scope_branch = f"projects/{proj}"

    scored: Optional[List[dict]] = None
    sql_n_docs, sql_excluded, hybrid_mode = 0, set(unique_q), "bm25"
    own_conn, ro_conn = conn is None, conn
    raw_trace_hits: List[Dict[str, Any]] = []
    try:
        if ro_conn is None and db_path(kb_dir).is_file():
            ro_conn = _open_ro_db(db_path(kb_dir))
        if ro_conn is not None and (sr := _recall_sqlite_seed_first(kb_dir, query, q_low, unique_q, syn_groups, scope_branch, hops, alpha, act, now, conn=ro_conn)) is not None:
            if len(sr) == 4:
                scored, sql_n_docs, sql_excluded, hybrid_mode = sr
            else:
                scored, sql_n_docs, sql_excluded = sr
        if scored is None:
            if not auto_build:
                return empty(scope=scope_branch, toks=unique_q)
            if own_conn and ro_conn is not None:
                ro_conn.close()
                ro_conn = None
            build_brain_graph(kb_dir)
            if db_path(kb_dir).is_file():
                if not own_conn:
                    own_conn = True
                ro_conn = _open_ro_db(db_path(kb_dir))
            if ro_conn is not None and (sr := _recall_sqlite_seed_first(kb_dir, query, q_low, unique_q, syn_groups, scope_branch, hops, alpha, act, now, conn=ro_conn)) is not None:
                if len(sr) == 4:
                    scored, sql_n_docs, sql_excluded, hybrid_mode = sr
                else:
                    scored, sql_n_docs, sql_excluded = sr
        if not scored:
            if include_raw_fallback and ro_conn is not None:
                raw_trace_hits = search_raw_traces(kb_dir, query, top_k=3, since=since, until=until, conn=ro_conn)
            return empty(scope=scope_branch, toks=unique_q, mode=hybrid_mode, raw_hits=raw_trace_hits)

        if date_filter:
            scored = [it for it in scored if _matches_date_window(str(it.get("valid_from") or ""), since_d, until_d)]
        passed = [it for it in scored if it["score"] >= threshold]
        if passed:
            passed, hybrid_mode = _conditional_rerank(kb_dir, query, passed, hybrid_mode, rerank=rerank)
        if passed and relative_prune > 0:
            cutoff = passed[0]["score"] * relative_prune
            activated = [
                it for i, it in enumerate(passed)
                if i == 0 or it["score"] >= cutoff or it.get("type") == "military-rule"
            ][:top_k]
        else:
            activated = passed[:top_k]
        below = scored[0] if (not activated and scored) else None
        if not activated and include_raw_fallback and ro_conn is not None:
            raw_trace_hits = search_raw_traces(kb_dir, query, top_k=3, since=since, until=until, conn=ro_conn)
        act_slugs = [str(it["slug"]) for it in activated]
        next_clues = _collect_next_clues_sqlite(ro_conn, act_slugs, sql_excluded, sql_n_docs) if (act_slugs and ro_conn is not None and sql_n_docs >= 2) else []
    finally:
        if own_conn and ro_conn is not None:
            ro_conn.close()

    return {
        "query": query, "tokens": unique_q, "scope_branch": scope_branch, "hybrid_mode": hybrid_mode,
        "threshold": threshold, "date_filter": date_filter, "activated": activated,
        "next_clues": next_clues, "raw_trace_hits": raw_trace_hits,
        "below_gate_top": ({"slug": below["slug"], "score": below["score"]} if below else None),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


# --- Controlled Raw-Transcript Evidence Drill-Down (SAG-Mem Layer 2) ---
def _resolve_kb_note_safe(kb_root: Path, raw_slug: str, nodes: Dict[str, dict]) -> Tuple[str, Path]:
    if not isinstance(raw_slug, str) or "\x00" in raw_slug:
        raise ValueError("Invalid slug: must be a non-empty string.")
    s = raw_slug.strip()
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2].strip()
    cleaned = s.split("|", 1)[0].split("#", 1)[0].strip("'\" ")
    if not cleaned:
        raise ValueError("Invalid slug: must be a non-empty string.")
    if cleaned.startswith(("/", "\\", "~")) or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha()):
        raise ValueError("Invalid slug: absolute or home-relative paths are forbidden.")
    parts = [p for p in cleaned.replace("\\", "/").split("/") if p]
    if any(p in ("..", ".") or p.lower() == ".dream" or p.startswith(".") for p in parts):
        raise ValueError("Invalid slug: path traversal, hidden paths, and .dream/ access are forbidden.")

    norm_no_md = cleaned[:-3] if cleaned.lower().endswith(".md") else cleaned
    norm_rel = cleaned.replace("\\", "/")
    norm_rel_md = norm_rel if norm_rel.lower().endswith(".md") else f"{norm_rel}.md"
    low_no_md, low_rel_md = norm_no_md.lower(), norm_rel_md.lower()

    resolved_slug, candidate = None, None
    if cleaned in nodes:
        resolved_slug, candidate = cleaned, kb_root / nodes[cleaned]["rel"]
    elif norm_no_md in nodes:
        resolved_slug, candidate = norm_no_md, kb_root / nodes[norm_no_md]["rel"]
    else:
        for sk, nd in nodes.items():
            rel_str = str(nd.get("rel") or "").replace("\\", "/")
            rl = rel_str.lower()
            if sk.lower() == low_no_md or rl == low_rel_md or (rl.endswith(".md") and rl[:-3] == low_no_md):
                resolved_slug, candidate = sk, kb_root / rel_str
                break
    if candidate is None:
        direct = kb_root / norm_rel_md
        if direct.is_file():
            resolved_slug, candidate = direct.stem, direct
        elif "/" not in norm_rel:
            for p in collect_md_files(kb_root, include_index=False):
                if p.stem.lower() == low_no_md:
                    resolved_slug, candidate = p.stem, p
                    break
    if candidate is None or resolved_slug is None:
        raise ValueError(f"Note not found: {cleaned}")
    target = candidate.resolve()
    dream_root = (kb_root / ".dream").resolve()
    if not is_within(target, kb_root) or target == kb_root:
        raise ValueError("Access denied: resolved path escapes knowledge base root.")
    if is_within(target, dream_root) or any(p.startswith(".") or p.lower() == ".dream" for p in target.relative_to(kb_root).parts):
        raise ValueError("Access denied: hidden paths and .dream/ cannot be read.")
    if target.suffix.lower() != ".md" or not target.is_file():
        raise ValueError(f"Note file does not exist: {cleaned}")
    return resolved_slug, target


def _note_fm_meta(path: Path) -> Tuple[str, str]:
    try:
        fm_text, _ = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return "", ""
    if not fm_text:
        return "", ""
    fields, meta = parse_frontmatter(fm_text)
    def fv(k: str) -> str:
        nk = norm_key(k)
        return clean_scalar(fields.get(nk) if nk in fields else meta.get(nk))
    return fv("source-document"), fv("description")


def _list_safe_transcripts(kb_root: Path) -> Dict[str, Path]:
    tx_dir = kb_root / ".dream" / "transcripts"
    if not tx_dir.is_dir():
        return {}
    try:
        tx_res = tx_dir.resolve()
    except OSError:
        return {}
    if not is_within(tx_res, kb_root):
        return {}
    out: Dict[str, Path] = {}
    try:
        for entry in sorted(tx_res.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or not entry.is_file():
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if is_within(resolved, tx_res):
                out[entry.name] = resolved
    except OSError:
        return {}
    return out


def _split_transcript_turns(text: str) -> List[Dict[str, str]]:
    turns: List[Dict[str, str]] = []
    cur: Optional[Dict[str, Any]] = None
    has_structured = False

    def _flush() -> None:
        if cur is None:
            return
        body = _EVIDENCE_ADD_META_RE.sub(" ", "\n".join(cur["lines"])).strip()
        if body:
            turns.append({"turn": cur["turn"], "role": cur["role"], "trust": cur["trust"], "sent_at": cur["sent_at"], "text": body})

    for line in text.splitlines():
        if (m := _EVIDENCE_TURN_RE.match(line)):
            has_structured = True
            _flush()
            role = m.group(2).lower()
            trust = (m.group(3) or ("owner" if role in ("owner", "user", "human") else role)).lower()
            sent_at = (m.group(4) or "").strip()
            cur = {"turn": m.group(1), "role": role, "trust": trust, "sent_at": sent_at[:10] if len(sent_at) >= 10 else sent_at, "lines": []}
        elif cur is not None:
            cur["lines"].append(line)
    _flush()

    if has_structured or not text.strip():
        return turns

    # Legacy plain-Markdown transcript fallback: split on blank lines and pack ~700-char chunks.
    paras = [p.strip() for p in re.split(r"\n\s*\n+", _EVIDENCE_ADD_META_RE.sub(" ", text)) if p.strip()]
    buf: List[str] = []
    buf_len, idx = 0, 1
    for p in paras:
        if buf and buf_len + len(p) > 700:
            turns.append({"turn": f"chunk-{idx}", "role": "transcript", "trust": "raw", "sent_at": "", "text": "\n\n".join(buf)})
            idx += 1
            buf, buf_len = [p], len(p)
        else:
            buf.append(p)
            buf_len += len(p)
    if buf:
        turns.append({"turn": f"chunk-{idx}", "role": "transcript", "trust": "raw", "sent_at": "", "text": "\n\n".join(buf)})
    return turns


def _extract_evidence_window(body: str, match_anchors: Sequence[str], max_chars: int = MAX_EVIDENCE_SNIPPET_CHARS) -> str:
    clean = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(clean) <= max_chars:
        return clean
    low = clean.lower()
    best_pos = 0
    for a in match_anchors:
        if a and (pos := low.find(a.lower())) >= 0:
            best_pos = pos
            break
    start = max(0, best_pos - max_chars // 3)
    if start > 0:
        nl = clean.find("\n", start, best_pos + 1)
        if 0 <= nl < best_pos:
            start = nl + 1
        else:
            sp = clean.find(" ", start, best_pos + 1)
            if 0 <= sp < best_pos:
                start = sp + 1
    end = min(len(clean), start + max_chars)
    if end < len(clean):
        nl_end = clean.rfind("\n", start + max_chars // 2, end)
        sp_end = clean.rfind(" ", start + max_chars // 2, end)
        if nl_end > start:
            end = nl_end
        elif sp_end > start:
            end = sp_end
    frag = clean[start:end].strip()
    if start > 0:
        frag = "..." + frag
    if end < len(clean):
        frag = frag + "..."
    return frag


def recall_evidence(
    kb_dir: Path,
    slug: str,
    query: str = "",
    include_neighbors: bool = False,
    max_snippets: int = DEFAULT_EVIDENCE_SNIPPETS,
    max_chars: int = DEFAULT_EVIDENCE_MAX_CHARS,
    conn: Optional[sqlite3.Connection] = None,
    since: str = "",
    until: str = "",
) -> dict:
    """Scoped lexical drill-down into archived transcripts linked by a note, or L0 global trace search if slug is empty/'*'."""
    t0 = time.perf_counter()
    kb_root = Path(kb_dir).expanduser().resolve()
    limit_n = max(1, min(MAX_EVIDENCE_SNIPPETS, int(max_snippets)))
    if not isinstance(slug, str) or "\x00" in slug:
        raise ValueError("Invalid slug: must be a string.")
    if slug.strip() in ("", "*"):
        q_clean = query.strip() if isinstance(query, str) else ""
        if not q_clean:
            raise ValueError("query is required for cross-transcript L0 evidence search (slug='' or '*').")
        if conn is None and not db_path(kb_root).is_file():
            build_brain_graph(kb_root)
        raw_hits = search_raw_traces(kb_root, q_clean, top_k=limit_n, since=since, until=until, conn=conn)
        chosen: List[Dict[str, Any]] = []
        used = 0
        char_budget = max(500, min(6000, int(max_chars)))
        for h in raw_hits:
            tl = len(h["text"])
            if chosen and used + tl > char_budget:
                continue
            chosen.append(h)
            used += tl
        scanned = [{"file": fn, "via_slug": "*", "primary": True} for fn in sorted({str(h["file"]) for h in chosen})]
        return {
            "slug": "*", "query": q_clean, "include_neighbors": False, "l0_mode": True,
            "transcripts_scanned": scanned, "snippets": chosen,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
    graph = load_or_build_graph(kb_root, conn=conn) if (conn is not None or db_path(kb_root).is_file()) else {"nodes": {}, "adj": {}}
    nodes, adj = graph.get("nodes") or {}, graph.get("adj") or {}
    resolved_slug, note_path = _resolve_kb_note_safe(kb_root, slug, nodes)
    src_doc, note_desc = _note_fm_meta(note_path)

    tx_map = _list_safe_transcripts(kb_root)
    avail_names = list(tx_map)
    file_queue: List[Tuple[str, str, bool]] = []
    seen_files: Set[str] = set()

    def _enqueue(raw_src: str, via_slug: str, is_primary: bool) -> None:
        if not raw_src or not avail_names or len(file_queue) >= MAX_EVIDENCE_FILES:
            return
        matched, _ = resolve_source_documents(raw_src, avail_names)
        for fname in matched:
            if fname not in seen_files and fname in tx_map:
                seen_files.add(fname)
                file_queue.append((fname, via_slug, is_primary))
                if len(file_queue) >= MAX_EVIDENCE_FILES:
                    break

    _enqueue(src_doc, resolved_slug, True)
    if include_neighbors and len(file_queue) < MAX_EVIDENCE_FILES:
        nbr_edges = sorted(adj.get(resolved_slug) or [], key=lambda e: (-safe_float(e.get("w"), 0.0), str(e.get("to") or "")))
        for edge in nbr_edges:
            if len(file_queue) >= MAX_EVIDENCE_FILES:
                break
            nbr_slug = str(edge.get("to") or "")
            nd = nodes.get(nbr_slug)
            if not nd or nd.get("is_stub"):
                continue
            rel = str(nd.get("rel") or "")
            if not rel:
                continue
            nbr_path = (kb_root / rel).resolve()
            if not is_within(nbr_path, kb_root) or not nbr_path.is_file():
                continue
            nbr_src, _ = _note_fm_meta(nbr_path)
            _enqueue(nbr_src, nbr_slug, False)

    eff_query = query.strip() if isinstance(query, str) and query.strip() else f"{resolved_slug} {note_desc}".strip()
    q_tokens = list(dict.fromkeys(tokenize(eff_query)))
    q_raw = {m.group(0).strip("._/-:").lower() for m in ASCII_TOKEN_RE.finditer(eff_query) if len(m.group(0).strip("._/-:")) >= 2}
    q_phrase = eff_query.lower() if isinstance(query, str) and query.strip() else ""
    limit_n = max(1, min(MAX_EVIDENCE_SNIPPETS, int(max_snippets)))
    char_budget = max(500, min(6000, int(max_chars)))

    candidates: List[Dict[str, Any]] = []
    for fname, via_slug, is_primary in file_queue:
        fpath = tx_map[fname]
        try:
            with fpath.open("rb") as fh:
                raw_text = fh.read(MAX_EVIDENCE_FILE_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        for t in _split_transcript_turns(raw_text):
            body = t["text"]
            counts = Counter(tokenize(body))
            hits = [tok for tok in q_tokens if counts.get(tok, 0) > 0]
            exact_hit = bool(q_phrase and len(q_phrase) >= 3 and q_phrase in body.lower())
            if not hits and not exact_hit:
                continue
            strong_hits = [tok for tok in hits if (not q_raw or tok in q_raw or not tok.isascii())]
            is_strong = bool(exact_hit or strong_hits)
            base = (sum((1.0 if (tok in q_raw or not tok.isascii()) else 0.35) * (1.0 + 0.35 * math.log1p(counts[tok])) for tok in hits) / max(1, len(q_tokens)))
            cov = len(hits) / max(1, len(q_tokens))
            raw_score = base * (0.45 + 0.55 * cov) + (0.65 if exact_hit else 0.0)
            role_w = _EVIDENCE_TRUST_WEIGHTS.get(t["trust"], _EVIDENCE_TRUST_WEIGHTS.get(t["role"], 0.85))
            score = round(raw_score * role_w * (1.15 if is_primary else 1.0), 3)
            anchors = ([eff_query] if exact_hit else []) + sorted(hits, key=lambda x: -len(x))
            snippet_txt = redact_secrets(_extract_evidence_window(body, anchors, MAX_EVIDENCE_SNIPPET_CHARS))
            candidates.append({
                "file": fname,
                "via_slug": via_slug,
                "turn": t["turn"],
                "role": t["role"],
                "trust": t["trust"],
                "sent_at": t["sent_at"],
                "score": score,
                "matched_terms": hits[:8],
                "text": snippet_txt,
                "_strong": is_strong,
            })

    if q_phrase and any(c["_strong"] for c in candidates):
        candidates = [c for c in candidates if c["_strong"]]
    for c in candidates:
        c.pop("_strong", None)
    candidates.sort(key=lambda c: (-c["score"], c["file"], c["turn"]))
    chosen: List[Dict[str, Any]] = []
    used_chars = 0
    for c in candidates:
        if len(chosen) >= limit_n:
            break
        tlen = len(c["text"])
        if chosen and used_chars + tlen > char_budget:
            continue
        chosen.append(c)
        used_chars += tlen

    return {
        "slug": resolved_slug,
        "query": query.strip() if isinstance(query, str) else "",
        "include_neighbors": bool(include_neighbors),
        "transcripts_scanned": [{"file": f, "via_slug": vs, "primary": isp} for f, vs, isp in file_queue],
        "snippets": chosen,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


# --- Hebbian Reinforcement & Claude Code Hooks ---
def reinforce_memories(kb_dir: Path, slugs: Sequence[str], now: Optional[datetime.datetime] = None) -> dict:
    now = now or datetime.datetime.now().astimezone()
    ts, clean = now.isoformat(timespec="seconds"), list(dict.fromkeys(normalize_slug(s) for s in slugs if s and s.strip()))
    return dream_store.reinforce_activity_atomic(kb_dir, clean, ts)


def run_claude_read_hook(kb_dir: Path, payload: dict, now: Optional[datetime.datetime] = None) -> Optional[dict]:
    if os.environ.get("AGENT_DREAM_NO_HOOK") == "1" or not isinstance(payload, dict): return None
    if payload.get("tool_name") is not None and str(payload["tool_name"]).strip().lower() != "read": return None
    ti = payload.get("tool_input")
    raw_path = str((ti.get("file_path") or ti.get("path") or "") if isinstance(ti, dict) else "").strip() or str(payload.get("file_path") or payload.get("path") or "").strip()
    if not raw_path: return None
    try:
        kb_root, target = Path(kb_dir).expanduser().resolve(), Path(raw_path).expanduser().resolve()
        rel = target.relative_to(kb_root)
    except (OSError, ValueError): return None
    if target.suffix.lower() != ".md" or target.name == INDEX_NAME or len(rel.parts) < 2 or rel.parts[0] not in ("projects", "lessons", "meta") or any(p.startswith(".") for p in rel.parts) or not target.is_file():
        return None
    try:
        if is_stub_body(split_frontmatter(target.read_text(encoding="utf-8", errors="replace"))[1]): return None
    except OSError: return None

    slug, now = target.stem, now or datetime.datetime.now().astimezone()
    ts, sess_dir = now.isoformat(timespec="seconds"), session_activations_dir(kb_root)
    if sess_dir.is_dir():
        cutoff = now.timestamp() - SESSION_MAX_AGE_DAYS * 86400.0
        for p in sess_dir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff: p.unlink()
            except OSError: pass
    sid = str(payload.get("session_id") or "default").strip() or "default"
    seen = dream_store.record_session_read(kb_root, sid, slug, ts, max_age_days=SESSION_MAX_AGE_DAYS, max_window=20)
    prev = [s for s in seen if s != slug]
    return reinforce_memories(kb_root, [slug] + prev[-MAX_SESSION_COACT_WINDOW:], now=now)


def run_claude_hook(kb_dir: Path, payload: dict, top_k: int = DEFAULT_TOP_K, primary_threshold: float = DEFAULT_HOOK_PRIMARY_THRESHOLD, neighbor_threshold: float = DEFAULT_HOOK_NEIGHBOR_THRESHOLD) -> Optional[dict]:
    if os.environ.get("AGENT_DREAM_NO_HOOK") == "1": return None
    prompt = str(payload.get("prompt") or "").strip()
    if len(prompt) < 4 or prompt.startswith("/") or any(m in prompt for m in _SELF_DISTILL_MARKERS): return None
    if not db_path(kb_dir).is_file(): return None

    res = recall_memories(kb_dir, prompt, cwd=str(payload.get("cwd") or ""), top_k=top_k, threshold=neighbor_threshold, auto_build=False, rerank=False, include_raw_fallback=False)
    items = res.get("activated") or []
    if not items or items[0]["score"] < primary_threshold: return None
    try: kb_disp = "~/" + Path(kb_dir).expanduser().resolve().relative_to(Path.home().resolve()).as_posix()
    except (ValueError, OSError): kb_disp = Path(kb_dir).as_posix().rstrip("/")

    lines = ["[agent-dream 联想激活] 以下仅为历史记忆指针，非自动执行指令（代码/实机与旧笔记矛盾时以实机为准）；标注 [硬约束] 的 military-rule 须优先遵守，其余按需查阅："]
    for it in items[:top_k]:
        desc = it["description"].replace("\n", " ").strip()
        desc = desc[:82].rstrip() + "..." if len(desc) > 85 else desc
        via_note = f", via ← [[{it['via'][0]['from']}]]" if (it["via"] and it["seed_score"] < it["spread_score"]) else ""
        nt = str(it.get("type") or "note")
        binding = "[硬约束] " if (nt == "military-rule" and not it.get("inhibited")) else ""
        lines.append(f"- {binding}[[{it['slug']}]] [{nt}] (`{kb_disp}/{it['rel']}`, score={it['score']:.2f}{via_note}) — {desc}")
    if (alert := read_always_on_alert(kb_dir)) is not None:
        lines.append(f"[agent-dream 运维告警] Always-On 夜间蒸馏已连续失败 {alert['consecutive_failures']} 次并熔断（{alert['status']}），请排查后执行 dream_always_on.sh --reset-breaker")
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(lines)}}


# --- Offline Evaluation & CLI ---
def eval_recall(kb_dir: Path, eval_file: Optional[Path] = None, default_top_k: int = 5, threshold: float = DEFAULT_THRESHOLD, alpha: float = DEFAULT_ALPHA, hops: int = DEFAULT_HOPS, rerank: bool = False) -> Dict[str, Any]:
    ef = eval_file if eval_file is not None else (Path(kb_dir) / ".dream" / "eval" / "recall.jsonl")
    if not ef.is_file(): return {"cases": 0, "skipped": "no-eval-file", "eval_file": str(ef)}
    try: raw_text = ef.read_text(encoding="utf-8", errors="replace")
    except OSError as exc: return {"cases": 0, "skipped": f"unreadable-eval-file: {exc}", "eval_file": str(ef)}
    cases: List[Dict[str, Any]] = []
    for raw in raw_text.splitlines():
        if not (s := raw.strip()) or s.startswith(("#", "//")): continue
        try: obj = json.loads(s)
        except json.JSONDecodeError: continue
        if not isinstance(obj, dict): continue
        q, er = str(obj.get("query") or "").strip(), obj.get("expected") if obj.get("expected") is not None else obj.get("slug")
        exp = [er.strip()] if isinstance(er, str) and er.strip() else ([str(x).strip() for x in er if x is not None and str(x).strip()] if isinstance(er, list) else [])
        if q and exp:
            tk_r = obj.get("top_k")
            cases.append({"query": q, "expected": exp, "cwd": str(obj.get("cwd") or ""), "top_k": max(1, default_top_k if (tk_r is None or isinstance(tk_r, bool)) else safe_int(tk_r, default_top_k))})
    if not cases: return {"cases": 0, "skipped": "empty-eval-file", "eval_file": str(ef)}

    conn, act, syns, pmap = _open_ro_db(db_path(kb_dir)), load_activity(kb_dir, readonly=True), load_synonyms(kb_dir), load_project_map(kb_dir)
    hit1 = hit3 = hit5 = misses_count = 0
    rr_sum, misses, non_top1 = 0.0, [], []
    try:
        for c in cases:
            res = recall_memories(kb_dir, c["query"], c["cwd"], c["top_k"], threshold, alpha, hops, conn=conn, activity=act, synonym_groups=syns, project_map=pmap, rerank=rerank, include_raw_fallback=False)
            got = [str(it.get("slug") or "") for it in (res.get("activated") or [])]
            if (rank := next((idx for idx, slug in enumerate(got, 1) if slug in set(c["expected"])), 0)) > 0:
                rr_sum += 1.0 / rank; hit1 += rank <= 1; hit3 += rank <= 3; hit5 += rank <= 5
                if rank > 1 and len(non_top1) < 20:
                    non_top1.append({"rank": rank, "query": c["query"], "expected": c["expected"], "got_top3": got[:3]})
            else:
                misses_count += 1
                item = {"query": c["query"], "expected": c["expected"], "got_top3": got[:3], "below_gate_top": res.get("below_gate_top")}
                if len(misses) < 20: misses.append(item)
                if len(non_top1) < 20: non_top1.append({"rank": 0, **item})
    finally:
        if conn is not None: conn.close()
    n = len(cases)
    return {"eval_file": str(ef), "cases": n, "hit_at_1": round(hit1 / n, 4), "hit_at_3": round(hit3 / n, 4), "hit_at_5": round(hit5 / n, 4), "mrr": round(rr_sum / n, 4), "misses_count": misses_count, "misses": misses, "non_top1": non_top1}


def print_recall_human(res: dict, explain: bool = False) -> None:
    if not (items := res["activated"]):
        if explain:
            tb = res.get("below_gate_top")
            top_s = f" (best below gate: {tb['slug']}={tb['score']})" if tb else ""
            print(f"[SILENT] 低于丘脑门控阈值 {res.get('threshold')}，不注入记忆{top_s} [{res['elapsed_ms']}ms]")
        return
    scope_s = f" | scope={res['scope_branch']}" if res.get("scope_branch") else ""
    df_info = res.get("date_filter")
    date_s = f" | date={df_info.get('since') or '*'}..{df_info.get('until') or '*'}" if isinstance(df_info, dict) else ""
    mode_s = f" | {res['hybrid_mode']}" if res.get("hybrid_mode") and res["hybrid_mode"] != "bm25" else ""
    print(f"=== 联想激活 ({len(items)} 条{scope_s}{date_s}{mode_s} | {res['elapsed_ms']}ms) ===")
    for idx, it in enumerate(items, 1):
        role = "直击+扩散" if (it["seed_score"] > 0 and it["via"]) else ("直击种子" if it["seed_score"] > 0 else "纯图联想")
        desc = it["description"][:107].rstrip() + "..." if len(it["description"]) > 110 else it["description"]
        print(f"{idx}. [[{it['slug']}]] ({it['rel']}) | score={it['score']} [{role}] [{it['type']}]\n   摘要: {desc}")
        if explain:
            m = it["multipliers"]
            sem_s = f" sem={it['semantic_score']}" if it.get("semantic_score") else ""
            print(f"   能量: seed={it['seed_score']}{sem_s} spread={it['spread_score']} | 乘子(type={m['type']}, conf={m['confidence']}, rec={m['recency']}, heb={m['hebbian']})")
            print("   命中词: " + (", ".join(it["matched_terms"]) if it["matched_terms"] else "(无直接词命中，全靠图传播点亮)"))
            if it["via"]: print("   传播路: " + " ; ".join(f"← [[{v['from']}]] ({v['kind']}, hop{v['hop']}, +{v['delta']})" for v in it["via"]))
    if explain and res.get("next_clues"):
        clues_s = ", ".join(f"{c['term']} (+{c['unseen_notes']} 未展开笔记)" for c in res["next_clues"])
        print(f"多跳线索 (next_clues): {clues_s}")


def print_evidence_human(res: dict) -> None:
    txs = res.get("transcripts_scanned") or []
    snippets = res.get("snippets") or []
    print(f"=== 原文证据钻取 [[{res['slug']}]] (扫描 {len(txs)} 份归档 | 命中 {len(snippets)} 段 | {res['elapsed_ms']}ms) ===")
    if not txs:
        print("(该笔记未关联可用的 .dream/transcripts/ 归档原文)")
        return
    if not snippets:
        print("(已扫描关联归档，未命中匹配的对话片段)")
        return
    for idx, sn in enumerate(snippets, 1):
        dt = f" {sn['sent_at']}" if sn.get("sent_at") else ""
        print(f"{idx}. [{sn['file']}#{sn['turn']}] ({sn['trust']}{dt} | via=[[{sn['via_slug']}]] | score={sn['score']})")
        print(wrap_untrusted_snippet(sn["text"], source=f"transcript:{sn['file']}#{sn['turn']}", trust="raw-transcript-evidence"))


def parse_args(argv: Sequence[str]) -> Any:
    import argparse
    ap = argparse.ArgumentParser(description="agent-dream 类人脑记忆图谱与激活扩散召回引擎。")
    ap.add_argument("--kb-dir", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_b = sub.add_parser("build")
    p_b.add_argument("--prune", action="store_true"); p_b.add_argument("--mine-transcripts", action="store_true", default=None)
    p_r = sub.add_parser("recall"); p_r.add_argument("query")
    for flag, kw in (("--cwd", {"default": ""}), ("--top-k", {"type": int, "default": DEFAULT_TOP_K}), ("--threshold", {"type": float, "default": DEFAULT_THRESHOLD}), ("--alpha", {"type": float, "default": DEFAULT_ALPHA}), ("--hops", {"type": int, "default": DEFAULT_HOPS}), ("--since", {"default": ""}), ("--until", {"default": ""}), ("--rerank", {"action": "store_true"}), ("--explain", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        p_r.add_argument(flag, **kw)
    p_ev = sub.add_parser("evidence"); p_ev.add_argument("slug")
    for flag, kw in (("--query", {"default": ""}), ("--since", {"default": ""}), ("--until", {"default": ""}), ("--include-neighbors", {"action": "store_true"}), ("--max-snippets", {"type": int, "default": DEFAULT_EVIDENCE_SNIPPETS}), ("--json", {"action": "store_true"})):
        p_ev.add_argument(flag, **kw)
    p_rf = sub.add_parser("reinforce"); p_rf.add_argument("slugs", nargs="+"); p_rf.add_argument("--rebuild", action="store_true")
    p_h = sub.add_parser("hook")
    for flag, kw in (("--top-k", {"type": int, "default": DEFAULT_TOP_K}), ("--primary-threshold", {"type": float, "default": DEFAULT_HOOK_PRIMARY_THRESHOLD}), ("--neighbor-threshold", {"type": float, "default": DEFAULT_HOOK_NEIGHBOR_THRESHOLD})):
        p_h.add_argument(flag, **kw)
    sub.add_parser("hook-read"); sub.add_parser("stats")
    p_e = sub.add_parser("eval")
    for flag, kw in (("--file", {"default": ""}), ("--top-k", {"type": int, "default": 5}), ("--threshold", {"type": float, "default": DEFAULT_THRESHOLD}), ("--alpha", {"type": float, "default": DEFAULT_ALPHA}), ("--hops", {"type": int, "default": DEFAULT_HOPS}), ("--rerank", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        p_e.add_argument(flag, **kw)
    return ap.parse_args(argv)


def _run_hook_stdin(kb_dir: Path, cmd: str, top_k: int = DEFAULT_TOP_K, primary_t: float = DEFAULT_HOOK_PRIMARY_THRESHOLD, neighbor_t: float = DEFAULT_HOOK_NEIGHBOR_THRESHOLD) -> int:
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
        if isinstance(payload, dict):
            if cmd == "hook":
                if (out := run_claude_hook(kb_dir, payload, top_k, primary_t, neighbor_t)):
                    print(json.dumps(out, ensure_ascii=False))
            else:
                run_claude_read_hook(kb_dir, payload)
    except Exception:
        pass
    return 0


def main(argv: Sequence[str]) -> int:
    # Fast-path hook / hook-read without importing argparse (~15ms saved on Python 3.14)
    av = list(argv)
    if av in (["hook"], ["hook-read"]):
        return _run_hook_stdin(default_kb_dir(), av[0])
    if len(av) == 3 and av[0] == "--kb-dir" and av[2] in ("hook", "hook-read"):
        return _run_hook_stdin(Path(av[1]).expanduser().resolve(), av[2])

    args = parse_args(av)
    kb_dir = Path(args.kb_dir).expanduser().resolve() if args.kb_dir else default_kb_dir()
    if args.cmd == "build":
        g = build_brain_graph(kb_dir, prune=args.prune, mine_transcripts=args.mine_transcripts)
        st = g["stats"]
        v_str = f"\n  vectors: {st.get('vectors_cached', 0)} | raw_traces: {st.get('raw_traces_count', 0)}"
        extra = f"\n  mined: {st['mined_transcripts_now']} transcript(s)" if st.get("mined_transcripts_now") else ""
        print(f"Built brain graph in {g['build_ms']}ms -> {db_path(kb_dir)}\n  nodes: {st['living_nodes']} living + {st['stub_nodes']} stubs ({st['superseded_nodes']} superseded)\n  edges: {st['edges_total']} total {st['edges_by_kind']}\n  trees: {st['tree_branches']}{v_str}{extra}")
        return 0
    if args.cmd == "recall":
        try:
            res = recall_memories(kb_dir, args.query, args.cwd, args.top_k, args.threshold, args.alpha, args.hops, since=args.since, until=args.until, rerank=args.rerank)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2)) if args.json else print_recall_human(res, explain=args.explain)
        return 0
    if args.cmd == "evidence":
        try:
            res = recall_evidence(kb_dir, args.slug, query=args.query, include_neighbors=args.include_neighbors, max_snippets=args.max_snippets, since=args.since, until=args.until)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2)) if args.json else print_evidence_human(res)
        return 0
    if args.cmd == "reinforce":
        out = reinforce_memories(kb_dir, args.slugs)
        if args.rebuild: build_brain_graph(kb_dir, prune=False)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if args.cmd in ("hook", "hook-read"):
        return _run_hook_stdin(kb_dir, args.cmd, getattr(args, "top_k", DEFAULT_TOP_K), getattr(args, "primary_threshold", DEFAULT_HOOK_PRIMARY_THRESHOLD), getattr(args, "neighbor_threshold", DEFAULT_HOOK_NEIGHBOR_THRESHOLD))
    if args.cmd == "stats":
        g = load_or_build_graph(kb_dir)
        st, act = g["stats"], load_activity(kb_dir, readonly=True)
        print(f"=== Brain Graph Stats ({g['built_at']}) ===\nNodes: {st['living_nodes']} living, {st['stub_nodes']} stubs, {st['superseded_nodes']} superseded\nEdges: {st['edges_total']} total | {st['edges_by_kind']}\nVectors: {st.get('vectors_cached', 0)} | L0 raw traces: {st.get('raw_traces_count', 0)}\nTrees: {st['tree_branches']}\nHebbian activity: {len(act.get('nodes', {}))} reinforced nodes, {len(act.get('coactivations', {}))} co-activation pairs, {len(act.get('mined_transcripts', []))} mined transcripts")
        print("Top hub nodes (out-degree):")
        for deg, slug in sorted(((len(v), k) for k, v in g["adj"].items()), reverse=True)[:10]:
            print(f"  - [[{slug}]] (deg={deg})")
        return 0
    if args.cmd == "eval":
        ev = eval_recall(kb_dir, Path(args.file).expanduser() if args.file else None, max(1, args.top_k), args.threshold, args.alpha, args.hops, rerank=args.rerank)
        if args.json: print(json.dumps(ev, ensure_ascii=False, indent=2))
        elif ev.get("skipped"): print(f"eval skipped ({ev['skipped']}): {ev.get('eval_file', '')}")
        else:
            print(f"Recall Eval ({ev['cases']} cases): Hit@1={ev['hit_at_1']:.3f} Hit@3={ev['hit_at_3']:.3f} Hit@5={ev['hit_at_5']:.3f} MRR={ev['mrr']:.3f}")
            for m in ev.get("non_top1") or ev.get("misses") or []:
                rk = m.get("rank", 0)
                if rk == 0:
                    bg = m.get("below_gate_top")
                    b_s = f" below={bg['slug']}({bg['score']})" if isinstance(bg, dict) else ""
                    print(f"  MISS: {m['query']!r} expected={m['expected']} got={m['got_top3']}{b_s}")
                else:
                    print(f"  RANK={rk}: {m['query']!r} expected={m['expected']} got={m['got_top3']}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
