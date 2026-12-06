#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库治理闸门与反僵尸/打捞引擎（纯 Python 3 标准库，零外部依赖）。"""

from __future__ import annotations

import argparse
from collections import Counter
import datetime
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_io import (  # noqa: E402,F401
    atomic_write_bytes as _atomic_write_bytes, atomic_write_text as _atomic_write_text,
    collect_md_files, is_within, iter_non_fence_lines as _iter_non_fence_lines,
    kb_write_lock as _kb_write_lock, load_json as _load_json, now_iso, parse_iso_dt,
    pid_alive as _pid_alive, read_transcript_text as _io_read_transcript_text,
    save_json as _atomic_write_json, sha256_bytes as _sha256_bytes,
)
import dream_store  # noqa: E402
from dream_yaml import (  # noqa: E402,F401
    BLOCK_SCALAR_MARKS, BLOCK_SCALAR_RE, EMPTY_VALUE_MARKERS, FILENAME_CHARS, FM_KEY_RE,
    _closes_quote, _line_indent, _split_inline_metadata, _starts_unclosed_quote,
    _unwrap_outer_quoted_line, clean_scalar as _clean_scalar,
    contains_filename as _contains_filename, count_body_chars as _count_body_chars,
    extract_refs as _extract_refs, is_block_scalar as _is_block_scalar,
    is_empty_value as _is_empty_value, is_stub_body as _is_stub_body, norm_key as _norm_key,
    normalize_slug as _normalize_slug, parse_frontmatter, resolve_source_documents,
    split_frontmatter, value_items,
)

HISTORY_RETENTION_DAYS = 90
HISTORY_MAX_RUNS = 100
SALVAGE_RECENT_DAYS = 30
INDEX_NAME = "_index.md"
NO_QUOTE_MARKER = "无直接原文,系综合推断"
_MANIFEST_META_KEYS = ("type", "locked", "is_stub", "body_chars", "moved_to", "name", "permalink")

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WS_RE = re.compile(r"\s+")
_WIKI_LINK_ONE_RE = re.compile(r"\[\[([^\]]+)\]\]")
SALVAGE_SIGNAL_RE = re.compile(
    r"(?:军规|禁止|必须|严禁|最终决定|根因|\b(?:always|never|must|decided|rule|prefers|instead\s+of)\b)",
    re.IGNORECASE,
)
HAS_CONTENT_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")

TRANSIENT_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("pr_ref", re.compile(r"(?:\bPR\s*#\d+\b|/pull/\d+\b)", re.IGNORECASE)),
    ("hex_sha", re.compile(r"(?<![0-9A-Za-z_])(?=[0-9a-f]{7,40}(?![0-9A-Za-z_]))(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}")),
    ("round_n", re.compile(r"\bround\s*#?\d+\b", re.IGNORECASE)),
    ("ci_status", re.compile(r"\bCI\s+(?:green|red)\b", re.IGNORECASE)),
    ("pending_wait", re.compile(r"\b(?:pending|waiting)\b", re.IGNORECASE)),
    ("ephemeral_id", re.compile(r"\b(?:ctx|task|dispatch|term|wf)_[0-9a-z]{6,}\b", re.IGNORECASE)),
)
_TRANSIENT_NON_HEX_RE = re.compile(
    r"(?:\b(?:pr\s*#\d+|round\s*#?\d+|ci\s+(?:green|red)|pending|waiting|(?:ctx|task|dispatch|term|wf)_[0-9a-z]{6,})\b|/pull/\d+\b)",
    re.IGNORECASE,
)
TRANSIENT_EXEMPT_TYPES = {"military-rule", "decision"}

TURN_BRACKET_RE = re.compile(
    r"^\[([a-z][a-z0-9_-]*-\d+)\]\s+(user|human|assistant|system|tool_call|tool_result|tool)"
    r"(?:(?:\s+\[context-anchor\])?(?:\s+\[trust=([a-z0-9_+-]+)\])?(?:\s+\[context-anchor\])?)"
    r"(?:\s+[—-]\s+sent-at:.*)?\s*$",
    re.IGNORECASE,
)
UNTRUSTED_TURN_TRUSTS = {"tool", "external", "assistant", "system"}
TURN_COLON_RE = re.compile(r"^(user|human|assistant|system|tool_call|tool_result|tool)\s*:\s*(.*)$", re.IGNORECASE)
TURN_HEADING_RE = re.compile(r"^#{1,6}\s+(user|human|assistant|system|tool_call|tool_result|tool)\b", re.IGNORECASE)
PASTED_TAG_RE = re.compile(r"<(/?)(pasted_content)\b[^>]*>", re.IGNORECASE)
EMBEDDED_TOOL_TAG_RE = re.compile(
    r"<(/?)(tool_result|tool_output|tool_response|command-stdout|system-reminder)\b[^>]*>", re.IGNORECASE
)
TOOL_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:\[(?:tool_result|tool_call|tool_output|tool_use|tool)(?:\s*:[^\]]*)?\]|tool_result\s*:|tool_output\s*:)",
    re.IGNORECASE,
)
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

_MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MD_WIKI_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MD_CODE_RE = re.compile(r"`([^`]*)`")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^*]+)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"__([^_]+)__")
_EN_TOK_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{1,}")
_ZH_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _now_iso() -> str:
    return now_iso(utc=True)


def _parse_iso(ts: Optional[str]) -> Optional[datetime.datetime]:
    return parse_iso_dt(ts, utc=True)


def _validate_run_id(run_id: str) -> str:
    if not run_id or not RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"非法 run_id: {run_id!r}（仅允许字母/数字/._- 且不能含 '..'）")
    return run_id


def _validate_rel_posix(rel: str) -> Path:
    if not rel or rel.startswith("/") or "\\" in rel:
        raise ValueError(f"非法相对路径: {rel!r}")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"检测到路径穿越或非法段: {rel!r}")
    return Path(*parts)


def _safe_join(base: Path, rel: str) -> Path:
    base_res = base.resolve()
    joined = base_res / _validate_rel_posix(rel)
    resolved = joined.resolve()
    if not is_within(resolved, base_res) or resolved == base_res:
        raise ValueError(f"路径越界: {rel!r} 超出 {base_res}")
    return joined


def _get_field(fields: Dict[str, str], meta: Dict[str, str], name: str) -> str:
    k = _norm_key(name)
    return _clean_scalar(fields[k]) if k in fields else (_clean_scalar(meta[k]) if k in meta else "")


def _extract_moved_to_target(body: str, fields: Dict[str, str], meta: Dict[str, str]) -> str:
    fm_target = _get_field(fields, meta, "moved_to")
    if fm_target and not _is_empty_value(fm_target):
        refs = _extract_refs(fm_target)
        return refs[0] if refs else _normalize_slug(fm_target)
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith("MOVED TO"):
            m = _WIKI_LINK_ONE_RE.search(s)
            if m:
                return _normalize_slug(m.group(1))
            tail = s[len("MOVED TO"):].strip(" :：->—–\t")
            return _normalize_slug(tail.split()[0]) if tail else ""
        break
    return ""


def _collect_kb_markdown(kb_dir: Path) -> List[Tuple[str, Path]]:
    kb_res = kb_dir.resolve()
    kb_str, prefix_len, items = str(kb_res), len(str(kb_res)) + 1, []
    for dirpath, dirnames, filenames in os.walk(kb_str):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d)))
        rel_dir = "" if dirpath == kb_str else dirpath[prefix_len:].replace(os.sep, "/")
        for fname in sorted(filenames):
            if not fname.endswith(".md") or fname.startswith("."):
                continue
            full, p = os.path.join(dirpath, fname), Path(dirpath, fname)
            if os.path.islink(full):
                try:
                    if not p.is_file() or not is_within(p.resolve(), kb_res):
                        continue
                except OSError:
                    continue
            items.append((f"{rel_dir}/{fname}" if rel_dir else fname, p))
    return sorted(items, key=lambda x: x[0])


def _inspect_bytes(rel: str, raw_bytes: bytes, sha: Optional[str] = None) -> Dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace")
    fm_text, body = split_frontmatter(text)
    fields, meta = parse_frontmatter(fm_text)
    note_type = _get_field(fields, meta, "type").lower()
    locked = (_get_field(fields, meta, "locked").lower() in ("true", "yes", "1")) or (note_type == "military-rule")
    is_stub = _is_stub_body(body)
    return {
        "rel": rel, "raw_bytes": raw_bytes, "text": text, "body": body,
        "sha256": sha or _sha256_bytes(raw_bytes), "size": len(raw_bytes),
        "type": note_type, "locked": locked, "is_stub": is_stub,
        "body_chars": _count_body_chars(body),
        "moved_to": _extract_moved_to_target(body, fields, meta) if is_stub else "",
        "name": _get_field(fields, meta, "name"), "permalink": _get_field(fields, meta, "permalink"),
    }


def _inspect_markdown_file(rel: str, path: Path) -> Dict[str, Any]:
    return _inspect_bytes(rel, path.read_bytes())


def _history_index_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "history" / "index.json"


def load_salvage_candidates(kb_dir: Path) -> List[Dict[str, Any]]:
    entries = dream_store.load_salvage(kb_dir)["entries"]
    return [dict(e, hash=e.get("hash", h)) for h, e in entries.items() if isinstance(e, dict)]


def _read_snapshot_bytes(kb_dir: Path, run_dir: Path, rel: str, snap: Optional[Dict[str, Any]] = None) -> Optional[bytes]:
    """兼容新版 CAS blobs/<sha256> 与旧版 runs/<id>/files/<rel> 快照读取。"""
    _validate_rel_posix(rel)
    if isinstance(snap, dict):
        blobs = kb_dir / ".dream" / "history" / "blobs"
        for key in ("blob", "sha256"):
            sha = snap.get(key)
            if isinstance(sha, str) and _SHA256_RE.fullmatch(sha) and (bp := blobs / sha).is_file():
                return bp.read_bytes()
    files_dir = run_dir / "files"
    if files_dir.is_dir():
        src = _safe_join(files_dir, rel)
        if src.is_file():
            return src.read_bytes()
    return None


def _read_transcript_text(path: Path) -> str:
    """读取 transcript 原文；透明解压 .gz 归档（M11）。"""
    try:
        return _io_read_transcript_text(path)
    except (OSError, EOFError, zlib.error):
        return ""


# ---------------------------------------------------------------------------
# 子命令 1: snapshot（CAS blob 去重 + 原子 run 目录 + 显式 state）
# ---------------------------------------------------------------------------

def _prune_old_runs(
    kb_dir: Path, index_data: Dict[str, Any], keep_run_id: str, now: Optional[datetime.datetime] = None
) -> List[str]:
    cutoff = (now or datetime.datetime.now(datetime.timezone.utc)) - datetime.timedelta(days=HISTORY_RETENTION_DAYS)
    kept, pruned_ids = [], []
    for entry in index_data.get("runs", []):
        if not (rid := str(entry.get("run_id", ""))):
            continue
        dt = _parse_iso(entry.get("created_at"))
        (pruned_ids.append(rid) if (rid != keep_run_id and dt is not None and dt < cutoff) else kept.append(entry))
    if len(kept) > HISTORY_MAX_RUNS:
        pruned_ids.extend(str(e["run_id"]) for e in kept[:-HISTORY_MAX_RUNS] if e.get("run_id") and e.get("run_id") != keep_run_id)
        kept = kept[-HISTORY_MAX_RUNS:]
    index_data["runs"] = kept

    runs_root = kb_dir / ".dream" / "history" / "runs"
    if pruned_ids and runs_root.is_dir():
        runs_res = runs_root.resolve()
        for rid in pruned_ids:
            try:
                _validate_run_id(rid)
            except ValueError:
                continue
            target = runs_root / rid
            if target.is_dir() and is_within(target.resolve(), runs_res) and target.resolve() != runs_res:
                shutil.rmtree(target, ignore_errors=True)
        blobs_dir = kb_dir / ".dream" / "history" / "blobs"
        if blobs_dir.is_dir():
            referenced: Set[str] = set()
            for e in kept:
                m = _load_json(runs_root / str(e.get("run_id", "")) / "manifest.json", None)
                if isinstance(m, dict):
                    for fi in (m.get("files") or {}).values():
                        if isinstance(fi, dict):
                            referenced.update(v for k in ("blob", "sha256") if isinstance((v := fi.get(k)), str))
            for p in blobs_dir.iterdir():
                if p.is_file() and _SHA256_RE.fullmatch(p.name) and p.name not in referenced:
                    try:
                        p.unlink()
                    except OSError:
                        pass
    return pruned_ids


def run_snapshot(kb_dir: Path, run_id: str, owner_pid: Optional[int] = None) -> Dict[str, Any]:
    _validate_run_id(run_id)
    if not kb_dir.is_dir():
        raise FileNotFoundError(f"知识库目录不存在: {kb_dir}")

    index_data = dream_store.load_history_index(kb_dir)
    runs_root = kb_dir / ".dream" / "history" / "runs"
    blobs_dir = kb_dir / ".dream" / "history" / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    prev_by_sha: Dict[str, Dict[str, Any]] = {}
    for entry in reversed(index_data.get("runs", [])):
        rid = entry.get("run_id")
        if isinstance(rid, str):
            prev_m = _load_json(runs_root / rid / "manifest.json", None)
            if isinstance(prev_m, dict) and isinstance(prev_m.get("files"), dict):
                prev_by_sha = {
                    str(f["sha256"]): f for f in prev_m["files"].values()
                    if isinstance(f, dict) and isinstance(f.get("sha256"), str) and "name" in f
                }
                break

    created_at = _now_iso()
    manifest_files: Dict[str, Dict[str, Any]] = {}
    for rel, path in _collect_kb_markdown(kb_dir):
        raw_bytes = path.read_bytes()
        sha = _sha256_bytes(raw_bytes)
        if not (blob_path := blobs_dir / sha).is_file():
            _atomic_write_bytes(blob_path, raw_bytes)
        src = prev_by_sha.get(sha) or _inspect_bytes(rel, raw_bytes, sha)
        manifest_files[rel] = {
            "sha256": sha, "blob": sha, "size": len(raw_bytes),
            **{k: src.get(k, "") if k in ("moved_to", "name", "permalink") else src[k] for k in _MANIFEST_META_KEYS},
        }

    eff_pid = owner_pid if (isinstance(owner_pid, int) and not isinstance(owner_pid, bool) and owner_pid > 0) else os.getpid()
    manifest = {
        "version": 2, "storage": "cas", "run_id": run_id, "owner_pid": eff_pid,
        "created_at": created_at, "file_count": len(manifest_files), "files": manifest_files,
    }
    run_dir = runs_root / run_id
    if run_dir.exists():
        if (run_dir / "files").exists():
            shutil.rmtree(run_dir / "files", ignore_errors=True)
        _atomic_write_json(run_dir / "manifest.json", manifest)
    else:
        stage = runs_root / f".{run_id}.tmp.{os.getpid()}"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        try:
            _atomic_write_json(stage / "manifest.json", manifest)
            os.replace(stage, run_dir)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    runs = [r for r in index_data.get("runs", []) if r.get("run_id") != run_id]
    runs.append({
        "run_id": run_id, "created_at": created_at, "file_count": len(manifest_files),
        "state": "in_progress", "owner_pid": eff_pid,
        "undone": False, "undone_at": None, "checked_at": None,
        "added": [], "modified": [], "deleted": [], "violations": [], "salvaged_count": 0, "post_hashes": {},
    })
    index_data["runs"] = runs
    _prune_old_runs(kb_dir, index_data, keep_run_id=run_id)
    dream_store.save_history_index(kb_dir, index_data)
    return manifest


# ---------------------------------------------------------------------------
# 子命令 2: check-diff（SHA-256 短路 + Rule 1/2/3 + C3 / H2）
# ---------------------------------------------------------------------------

def _resolve_living_target(target_slug: str, self_rel: str, current: Dict[str, Dict[str, Any]]) -> Optional[str]:
    norm = _normalize_slug(target_slug) if target_slug else ""
    if not norm:
        return None
    norm_low = norm.lower()
    for rel in (norm, f"{norm}.md"):
        info = current.get(rel)
        if info and rel != self_rel and not info["is_stub"] and Path(rel).name.lower() != INDEX_NAME:
            return rel
    for rel, info in current.items():
        if rel == self_rel or info["is_stub"] or Path(rel).name.lower() == INDEX_NAME:
            continue
        rel_no_ext = rel[:-3] if rel.endswith(".md") else rel
        name, perm = _normalize_slug(info.get("name", "")), _normalize_slug(info.get("permalink", ""))
        perm_tail = perm.rsplit("/", 1)[-1] if perm else ""
        if norm_low in (rel_no_ext.lower(), Path(rel).stem.lower(), name.lower(), perm.lower(), perm_tail.lower()):
            return rel
    return None


def _extract_removed_salvage_lines(rel: str, old_body: str, new_body: str) -> List[Tuple[str, str]]:
    new_lines = {ln.strip() for _, ln in _iter_non_fence_lines(new_body) if ln.strip()}
    seen, hits = set(), []
    for _, line in _iter_non_fence_lines(old_body):
        s = line.strip()
        if s and s not in seen and s not in new_lines and HAS_CONTENT_CHAR_RE.search(s) and SALVAGE_SIGNAL_RE.search(s):
            seen.add(s)
            hits.append((hashlib.sha256(f"{rel}\n{s}".encode("utf-8")).hexdigest(), s))
    return hits


def run_check_diff(
    kb_dir: Path, run_id: str, max_shrink_ratio: float = 0.25,
    apply_salvage: bool = False, allow_locked: bool = False, allow_shrink: bool = False,
) -> Dict[str, Any]:
    _validate_run_id(run_id)
    run_dir = kb_dir / ".dream" / "history" / "runs" / run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"找不到 snapshot manifest: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snap_files: Dict[str, Dict[str, Any]] = manifest.get("files", {})

    # SHA-256 原始字节短路：未变更文件直接复用快照元数据
    current: Dict[str, Dict[str, Any]] = {}
    for rel, path in _collect_kb_markdown(kb_dir):
        raw_bytes = path.read_bytes()
        sha = _sha256_bytes(raw_bytes)
        snap = snap_files.get(rel)
        current[rel] = dict(snap, rel=rel) if (snap and snap.get("sha256") == sha and "name" in snap) else _inspect_bytes(rel, raw_bytes, sha)

    snap_rels, curr_rels = set(snap_files), set(current)
    added, deleted = sorted(curr_rels - snap_rels), sorted(snap_rels - curr_rels)
    modified = sorted(r for r in (snap_rels & curr_rels) if current[r]["sha256"] != snap_files[r]["sha256"])
    post_hashes = {rel: info["sha256"] for rel, info in current.items()}
    violations: List[str] = []

    def add_v(msg: str, exempt: bool) -> None:
        if not exempt:
            violations.append(msg)

    for rel in sorted(snap_files):
        snap = snap_files[rel]
        if snap.get("is_stub"):
            continue
        old_chars, curr = int(snap.get("body_chars", 0)), current.get(rel)
        if snap.get("locked"):
            if curr is None:
                add_v(f"[Rule 1 / locked] 禁止删除锁定/军规笔记: {rel}", allow_locked)
            elif curr["is_stub"]:
                add_v(f"[Rule 1 / locked] 禁止将锁定/军规笔记改为存根: {rel}", allow_locked)
            else:
                if not curr.get("locked"):
                    add_v(f"[Rule 1 / locked] 禁止降级或解除锁定/军规标记: {rel}", allow_locked)
                new_chars = int(curr["body_chars"])
                if old_chars > 0 and new_chars < old_chars and new_chars < 10:
                    add_v(f"[Rule 1 / locked] 禁止将锁定/军规笔记正文缩减至不足 10 字符: {rel} ({old_chars} -> {new_chars} chars)", allow_locked)
                elif old_chars >= 10 and (sh := (old_chars - new_chars) / old_chars) > max_shrink_ratio:
                    add_v(f"[Rule 1 / locked] 锁定/军规笔记正文缩减 {sh:.1%} 超过阈值 {max_shrink_ratio:.0%}: {rel} ({old_chars} -> {new_chars} chars)", allow_locked)
        if old_chars >= 200:
            if curr is None:
                add_v(f"[Rule 2 / shrink] 禁止删除原正文 >= 200 字符的活笔记: {rel} ({old_chars} chars)", allow_shrink)
            elif curr["is_stub"]:
                tgt = curr.get("moved_to", "")
                if _resolve_living_target(tgt, rel, current) is None:
                    add_v(f"[Rule 2 / shrink] 活笔记转为存根但未合法迁移到目标活笔记: {rel} (moved_to={tgt!r})", allow_shrink)
            elif (sh := (old_chars - int(curr["body_chars"])) / old_chars) > max_shrink_ratio:
                add_v(f"[Rule 2 / shrink] 活笔记正文缩减 {sh:.1%} 超过阈值 {max_shrink_ratio:.0%}: {rel} ({old_chars} -> {int(curr['body_chars'])} chars)", allow_shrink)

    salvage_found: List[Tuple[str, str, str]] = []
    for rel in modified + deleted:
        old_raw = _read_snapshot_bytes(kb_dir, run_dir, rel, snap_files.get(rel))
        if old_raw is not None:
            _, old_body = split_frontmatter(old_raw.decode("utf-8", errors="replace"))
            salvage_found.extend((h, rel, ln) for h, ln in _extract_removed_salvage_lines(rel, old_body, current[rel]["body"] if rel in current else ""))

    checked_at, salvaged_count = _now_iso(), 0
    if apply_salvage and not violations and salvage_found:
        store = dream_store.load_salvage(kb_dir)
        entries = store["entries"]
        for h, rel, line in salvage_found:
            if h not in entries:
                entries[h] = {"hash": h, "state": "candidate", "run_id": run_id, "rel": rel, "line": line, "removed_at": checked_at}
                salvaged_count += 1
        dream_store.save_salvage(kb_dir, store)

    index_data = dream_store.load_history_index(kb_dir)
    runs = index_data["runs"]
    target_entry = next((e for e in runs if e.get("run_id") == run_id), None)
    if target_entry is None:
        target_entry = {"run_id": run_id, "created_at": manifest.get("created_at", checked_at), "file_count": len(snap_files), "undone": False, "undone_at": None}
        runs.append(target_entry)
    target_entry.update({
        "state": "committed" if not violations else "in_progress",
        "added": added, "modified": modified, "deleted": deleted, "violations": violations,
        "salvaged_count": salvaged_count, "checked_at": checked_at, "post_hashes": post_hashes,
    })
    dream_store.save_history_index(kb_dir, index_data)
    return {
        "run_id": run_id, "added": added, "modified": modified, "deleted": deleted,
        "violations": violations, "salvaged_count": salvaged_count,
        "salvage_matched_total": len(salvage_found), "checked_at": checked_at,
    }


# ---------------------------------------------------------------------------
# 子命令 3: stale-active & undo（C3 显式状态机 + CAS/旧版双兼容）
# ---------------------------------------------------------------------------

def find_stale_active_runs(kb_dir: Path, status_path: Optional[Path] = None) -> List[str]:
    """仅标记未提交的 in_progress 快照为 stale，绝不误伤已 committed 运行（C3）。"""
    default_sp = kb_dir / ".dream" / "last-auto-run.json"
    if status_path is None or Path(status_path) == default_sp:
        status_obj = dream_store.load_status(kb_dir, readonly=True)
    else:
        status_obj = _load_json(status_path, {})
    if not isinstance(status_obj, dict):
        return []
    ts_raw = status_obj.get("timestamp")
    ts = _parse_iso(ts_raw) if isinstance(ts_raw, str) else None
    runs_root = kb_dir / ".dream" / "history" / "runs"

    stale: List[str] = []
    for entry in dream_store.load_history_index(kb_dir)["runs"]:
        if not isinstance(entry, dict) or entry.get("undone"):
            continue
        state = entry.get("state")
        if state is None:
            state = "committed" if (entry.get("checked_at") and not entry.get("violations")) else "in_progress"
        if state != "in_progress":
            continue
        rid, created = entry.get("run_id"), entry.get("created_at")
        pid_raw = entry.get("owner_pid")
        if pid_raw is None and rid and (runs_root / rid / "manifest.json").is_file():
            m_obj = _load_json(runs_root / rid / "manifest.json", {})
            pid_raw = m_obj.get("owner_pid") if isinstance(m_obj, dict) else None
        if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) and pid_raw > 0 and pid_raw != os.getpid() and _pid_alive(pid_raw):
            continue
        created_dt = _parse_iso(created) if isinstance(created, str) else None
        if rid and created_dt is not None and (ts is None or created_dt > ts) and (runs_root / rid / "manifest.json").is_file():
            stale.append(rid)
    return stale


def run_undo(kb_dir: Path, run_id: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    with _kb_write_lock(kb_dir):
        return _run_undo_unlocked(kb_dir, run_id=run_id, force=force)


def _run_undo_unlocked(kb_dir: Path, run_id: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    index_data = dream_store.load_history_index(kb_dir)
    runs: List[Dict[str, Any]] = index_data["runs"]
    runs_root = kb_dir / ".dream" / "history" / "runs"

    # 1. 选择目标 run
    selected: Optional[Dict[str, Any]] = None
    if run_id is not None:
        _validate_run_id(run_id)
        selected = next((e for e in runs if e.get("run_id") == run_id), None)
        if selected is None:
            if not (runs_root / run_id / "manifest.json").is_file():
                raise FileNotFoundError(f"找不到 run_id={run_id!r} 的快照")
            selected = {"run_id": run_id, "undone": False}
            runs.append(selected)
        elif selected.get("undone") and not force:
            raise RuntimeError(f"run_id={run_id!r} 已经执行过 undo（如需强制覆盖请传 --force）")
    else:
        for e in reversed(runs):
            rid = e.get("run_id")
            if rid and not e.get("undone") and (runs_root / rid / "manifest.json").is_file():
                selected, run_id = e, rid
                break
        if selected is None or run_id is None:
            raise FileNotFoundError("没有可回滚的未 undone 快照运行记录")

    run_dir = runs_root / run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"快照 manifest 缺失: {manifest_path}")
    snap_files: Dict[str, Dict[str, Any]] = json.loads(manifest_path.read_text(encoding="utf-8")).get("files", {})
    current_hashes = {rel: _sha256_bytes(path.read_bytes()) for rel, path in _collect_kb_markdown(kb_dir)}

    checked_at, post_hashes = selected.get("checked_at"), selected.get("post_hashes") or {}
    files_to_delete = list(selected.get("added") or []) if checked_at else sorted(set(current_hashes) - set(snap_files))
    files_to_restore = [rel for rel, s in sorted(snap_files.items()) if current_hashes.get(rel) != s["sha256"]]

    if not force and checked_at is not None and isinstance(post_hashes, dict):
        touched = set(files_to_restore) | set(files_to_delete)
        for k in ("modified", "deleted", "added"):
            touched.update(selected.get(k) or [])
        conflicts = [
            f"冲突: {rel} 在 check-diff 后已被外部修改（请人工确认或传 --force）"
            for rel in sorted(touched) if current_hashes.get(rel) != post_hashes.get(rel)
        ]
        if conflicts:
            return {"ok": False, "run_id": run_id, "conflicts": conflicts, "restored": 0, "deleted": 0}

    restore_items: List[Tuple[bytes, Path]] = []
    for rel in files_to_restore:
        dst, data = _safe_join(kb_dir, rel), _read_snapshot_bytes(kb_dir, run_dir, rel, snap_files[rel])
        if data is None:
            raise FileNotFoundError(f"快照原文缺失: {rel}")
        restore_items.append((data, dst))

    delete_paths = [dst for rel in files_to_delete if (dst := _safe_join(kb_dir, rel)).is_file()]
    for data, dst in restore_items:
        _atomic_write_bytes(dst, data)
    deleted_count = sum(1 for dst in delete_paths if dst.is_file() and (dst.unlink() or True))

    selected.update({"undone": True, "undone_at": _now_iso(), "state": "undone"})
    dream_store.save_history_index(kb_dir, index_data)

    salvage_cleaned = 0
    store = dream_store.load_salvage(kb_dir)
    entries = store["entries"]
    to_remove = [h for h, e in entries.items() if isinstance(e, dict) and e.get("run_id") == run_id and e.get("state") == "candidate"]
    if to_remove:
        for h in to_remove:
            del entries[h]
        salvage_cleaned = len(to_remove)
        dream_store.save_salvage(kb_dir, store)
    return {"ok": True, "run_id": run_id, "conflicts": [], "restored": len(restore_items), "deleted": deleted_count, "salvage_cleaned": salvage_cleaned}


# ---------------------------------------------------------------------------
# 子命令 4 & 5: history & salvage
# ---------------------------------------------------------------------------

def format_history(kb_dir: Path, limit: int = 20) -> str:
    runs: List[Dict[str, Any]] = dream_store.load_history_index(kb_dir)["runs"]
    if not runs:
        return "history: (empty)"
    recent = list(reversed(runs))[: max(1, limit)]
    lines = [f"history: showing {len(recent)} of {len(runs)} run(s)"]
    for e in recent:
        status = "undone" if e.get("undone") else "active"
        lines.append(
            f"  - {e.get('run_id', '?')} | {e.get('created_at', '?')} | files={e.get('file_count', 0)} "
            f"| +{len(e.get('added') or [])}/~{len(e.get('modified') or [])}/-{len(e.get('deleted') or [])} "
            f"| violations={len(e.get('violations') or [])} | salvaged={e.get('salvaged_count', 0)} | {status}"
        )
    return "\n".join(lines)


def _require_salvage_entry(kb_dir: Path, hash_prefix: str) -> Tuple[Dict[str, Any], str]:
    store = dream_store.load_salvage(kb_dir)
    entries = store["entries"]
    p = hash_prefix.strip().lower()
    cand = [h for h, e in entries.items() if p and h.lower().startswith(p) and e.get("state") == "candidate"]
    matches = cand if cand else [h for h in entries if p and h.lower().startswith(p)]
    if len(matches) == 1:
        return store, matches[0]
    if len(matches) > 1:
        raise ValueError(f"hash 前缀 {hash_prefix!r} 不唯一，命中: {', '.join(c[:12] for c in sorted(matches)[:5])}")
    raise KeyError(f"找不到匹配 hash 前缀 {hash_prefix!r} 的打捞条目")


def run_salvage_list(kb_dir: Path) -> List[Dict[str, Any]]:
    entries = dream_store.load_salvage(kb_dir)["entries"]
    out = [dict(e, hash=h) for h, e in entries.items() if isinstance(e, dict) and e.get("state") == "candidate"]
    out.sort(key=lambda x: (str(x.get("removed_at", "")), str(x.get("rel", ""))), reverse=True)
    return out


def run_salvage_dismiss(kb_dir: Path, hash_prefix: str) -> Dict[str, Any]:
    store, matched = _require_salvage_entry(kb_dir, hash_prefix)
    entry = store["entries"][matched]
    entry.update({"state": "dismissed", "updated_at": _now_iso()})
    dream_store.save_salvage(kb_dir, store)
    return dict(entry, hash=matched)


def _resolve_salvage_source_document(kb_dir: Path, entry: Dict[str, Any]) -> str:
    tdir = kb_dir / ".dream" / "transcripts"
    try:
        names = sorted(p.name for p in tdir.iterdir() if p.is_file()) if tdir.is_dir() else []
    except OSError:
        names = []
    run_id, rel = str(entry.get("run_id") or "").strip(), str(entry.get("rel") or "").strip()
    if run_id and rel and names:
        try:
            _validate_run_id(run_id)
            run_dir = kb_dir / ".dream" / "history" / "runs" / run_id
            manifest = _load_json(run_dir / "manifest.json", {})
            snap = (manifest.get("files") or {}).get(rel) if isinstance(manifest, dict) else None
            raw = _read_snapshot_bytes(kb_dir, run_dir, rel, snap)
            if raw is not None:
                orig_src = _get_field(*parse_frontmatter(split_frontmatter(raw.decode("utf-8", errors="replace"))[0]), "source_document")
                if orig_src and not _is_empty_value(orig_src):
                    matched = [n for n in sorted(names, key=len, reverse=True) if _contains_filename(orig_src, n)]
                    if matched:
                        return ", ".join(matched)
        except (ValueError, OSError):
            pass
    return names[-1] if names else "salvage-restore"


def run_salvage_restore(kb_dir: Path, hash_prefix: str) -> Dict[str, Any]:
    store, matched = _require_salvage_entry(kb_dir, hash_prefix)
    entry = store["entries"][matched]
    rel, line, today = str(entry.get("rel", "")), str(entry.get("line", "")).strip(), datetime.date.today().isoformat()
    if entry.get("state") == "restored":
        return dict(entry, hash=matched, restored_to=str(entry.get("restored_to") or rel), already_restored=True)

    try:
        orig_path: Optional[Path] = _safe_join(kb_dir, rel)
    except ValueError:
        orig_path = None
    fallback = not (orig_path is not None and orig_path.is_file())
    target_path = (kb_dir / "meta" / "sim-proposals.md") if fallback else orig_path
    assert target_path is not None
    target_rel = "meta/sim-proposals.md" if fallback else rel

    existing = target_path.read_text(encoding="utf-8", errors="replace") if target_path.is_file() else ""
    if line and line in existing:
        entry.update({"state": "restored", "restored_to": target_rel, "updated_at": _now_iso()})
        dream_store.save_salvage(kb_dir, store)
        return dict(entry, hash=matched, restored_to=target_rel, already_restored=True)

    if fallback and not existing.strip():
        src_doc = _resolve_salvage_source_document(kb_dir, entry)
        existing = (
            "---\nname: sim-proposals\ntitle: SIM 自进化提案与打捞恢复账本\n"
            "description: 误杀打捞恢复与自进化提案账本（原文件已移除时自动回退新建）。\n"
            "tags:\n  - sim\n  - salvage-restore\nmetadata:\n  type: open-question\n"
            f'  source_document: {src_doc}\n  source_quote: "{NO_QUOTE_MARKER}"\n'
            f"  valid_from: {today}\n  confidence: low\n---\n\n# SIM 自进化提案与打捞恢复账本\n"
        )

    heading = f"## 打捞恢复 ({today})"
    origin = f"（原文件: `{rel}`）" if fallback else ""
    restored_line = f"{line} {origin}".strip() if line.startswith(("- ", "* ")) else f"- {line} {origin}".strip()
    ex_lines = existing.splitlines()
    if heading in ex_lines:
        h_idx = ex_lines.index(heading)
        insert_at = next((j for j in range(h_idx + 1, len(ex_lines)) if ex_lines[j].startswith("## ")), len(ex_lines))
        while insert_at > h_idx + 1 and not ex_lines[insert_at - 1].strip():
            insert_at -= 1
        ex_lines.insert(insert_at, restored_line)
        new_text = "\n".join(ex_lines).rstrip("\n") + "\n"
    else:
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
        new_text = existing + sep + f"{heading}\n{restored_line}\n"
    with _kb_write_lock(kb_dir):
        _atomic_write_text(target_path, new_text)
        entry.update({"state": "restored", "restored_to": target_rel, "updated_at": _now_iso()})
        dream_store.save_salvage(kb_dir, store)
    return dict(entry, hash=matched, restored_to=target_rel, already_restored=False)


# ---------------------------------------------------------------------------
# 反僵尸与瞬态噪声检测（H1 深度剥离 / M11 .gz / 21×–34× 前缀索引）
# ---------------------------------------------------------------------------

def _strip_nested_tag_blocks(text: str, tag_re: re.Pattern) -> str:
    """用标签深度栈剥离嵌套或未闭合的块标签（<pasted_content> / <tool_result> 等，修复 H1）。"""
    if "<" not in text:
        return text
    out, pos, stack = [], 0, []
    for m in tag_re.finditer(text):
        is_close, tag = m.group(1) == "/", m.group(2).lower()
        if not stack:
            out.append(text[pos:m.start()])
            if not is_close:
                out.append("\n")
                stack.append(tag)
            pos = m.end()
        elif not is_close:
            stack.append(tag)
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx] == tag:
                    del stack[idx:]
                    break
            if not stack:
                pos = m.end()
    return "".join(out if stack else (*out, text[pos:]))


def _match_turn_header(line: str, bracket_mode: bool) -> Tuple[Optional[str], Optional[str]]:
    if bracket_mode:
        mb = TURN_BRACKET_RE.match(line)
        if not mb:
            return None, None
        role, trust = mb.group(2).lower(), (mb.group(3) or "").strip().lower()
        return (trust if trust in UNTRUSTED_TURN_TRUSTS else role), None
    if (mh := TURN_HEADING_RE.match(line)):
        return mh.group(1).lower(), None
    if (mc := TURN_COLON_RE.match(line)):
        return mc.group(1).lower(), mc.group(2)
    return None, None


def _closed_pasted_line_mask(lines: Sequence[str], bracket_mode: bool) -> Set[int]:
    masked: Set[int] = set()
    open_stack: List[int] = []
    cur_is_user = False
    for idx, line in enumerate(lines):
        if not open_stack:
            role, inline = _match_turn_header(line, bracket_mode)
            if role is not None:
                cur_is_user = role in ("user", "human")
                if inline is None or not cur_is_user:
                    continue
                line = inline
        if "pasted_content" not in line.lower():
            continue
        for m in PASTED_TAG_RE.finditer(line):
            if m.group(1) == "/":
                if open_stack:
                    masked.update(range(open_stack.pop(), idx + 1))
            elif cur_is_user or open_stack:
                open_stack.append(idx)
    return masked


def _closed_fence_line_mask(lines: Sequence[str], pasted_mask: Set[int]) -> Set[int]:
    masked: Set[int] = set()
    open_idx: Optional[int] = None
    fence_char, fence_len = "", 0
    for idx, raw_line in enumerate(lines):
        if idx in pasted_mask:
            continue
        check_line = mc.group(2) if (open_idx is None and (mc := TURN_COLON_RE.match(raw_line))) else raw_line
        fm = FENCE_RE.match(check_line)
        if open_idx is None:
            if fm:
                open_idx, fence_char, fence_len = idx, fm.group(1)[0], len(fm.group(1))
        elif fm and fm.group(1)[0] == fence_char and len(fm.group(1)) >= fence_len and not check_line[fm.end():].strip():
            masked.update(range(open_idx + 1, idx + 1))
            open_idx, fence_char, fence_len = None, "", 0
    return masked


def extract_owner_typed_text(transcript_text: str) -> str:
    """只提取 user 轮次中非工具输出、非 <pasted_content>、非围栏代码块、非 > 引用的纯用户手输文本。"""
    if not transcript_text:
        return ""
    raw_lines = transcript_text.splitlines()
    bracket_mode = any(TURN_BRACKET_RE.match(ln) is not None for ln in raw_lines)
    pasted_mask = _closed_pasted_line_mask(raw_lines, bracket_mode)
    closed_fence_mask = set() if bracket_mode else _closed_fence_line_mask(raw_lines, pasted_mask)

    user_chunks, cur_role, cur_lines = [], None, []
    for idx, raw_line in enumerate(raw_lines):
        if idx not in pasted_mask and idx not in closed_fence_mask:
            role, inline = _match_turn_header(raw_line, bracket_mode)
            if role is not None:
                if cur_role in ("user", "human") and cur_lines:
                    user_chunks.append("\n".join(cur_lines))
                cur_role, cur_lines = role, ([inline] if (inline and inline.strip()) else [])
                continue
        if cur_role in ("user", "human"):
            cur_lines.append(raw_line)
    if cur_role in ("user", "human") and cur_lines:
        user_chunks.append("\n".join(cur_lines))
    if not user_chunks:
        return ""

    cleaned_lines: List[str] = []
    for chunk in user_chunks:
        chunk = _strip_nested_tag_blocks(_strip_nested_tag_blocks(chunk, PASTED_TAG_RE), EMBEDDED_TOOL_TAG_RE)
        in_tool_block = False
        for _, line in _iter_non_fence_lines(chunk):
            stripped = line.lstrip()
            if not stripped:
                in_tool_block = False
                continue
            if TOOL_LINE_PREFIX_RE.match(line):
                in_tool_block = True
                continue
            if not in_tool_block and not stripped.startswith(">"):
                cleaned_lines.append(stripped)
    return "\n".join(cleaned_lines)


def _strip_markdown_syntax(line: str) -> str:
    s = line.strip()
    if s and (s[0] in "-*+" or s[0].isdigit()):
        s = _MD_LIST_RE.sub("", s)
    if "[[" in s:
        s = _MD_WIKI_RE.sub(lambda m: m.group(2) or m.group(1), s)
    if "`" in s:
        s = _MD_CODE_RE.sub(r"\1", s)
    if "**" in s:
        s = _MD_BOLD_STAR_RE.sub(r"\1", s)
    if "__" in s:
        s = _MD_BOLD_UNDER_RE.sub(r"\1", s)
    return s.strip()


def _tokenize_clean(clean_lower: str) -> Set[str]:
    tokens: Set[str] = set(_EN_TOK_RE.findall(clean_lower))
    for run in _ZH_RUN_RE.findall(clean_lower):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def tokenize_zh_en(text: str) -> Set[str]:
    return _tokenize_clean(_strip_markdown_syntax(text).lower())


def _extract_claim_lines(body: str) -> List[Tuple[str, Set[str]]]:
    claims, seen = [], set()
    for _, raw in _iter_non_fence_lines(body):
        s = raw.strip()
        if not s or s[0] in "#>|" or s.upper().startswith("MOVED TO") or not HAS_CONTENT_CHAR_RE.search(s):
            continue
        plain = _strip_markdown_syntax(s)
        if plain in seen or len(_WS_RE.sub("", plain)) < 10:
            continue
        toks = _tokenize_clean(plain.lower())
        if len(toks) >= 4:
            seen.add(plain)
            claims.append((plain, toks))
    return claims


def _note_field(note: Any, name: str) -> str:
    g = note.get if isinstance(note, dict) else lambda k, d="": getattr(note, k, d)
    return _get_field(g("fields", {}) or {}, g("meta", {}) or {}, name)


def _note_identifiers(note: Any) -> Set[str]:
    ids: Set[str] = set()
    rel = str(note.get("rel", "") if isinstance(note, dict) else getattr(note, "rel", ""))
    if rel:
        ids.update(((rel[:-3] if rel.endswith(".md") else rel).lower(), Path(rel).stem.lower()))
    if (name := _normalize_slug(_note_field(note, "name"))):
        ids.add(name.lower())
    if (perm := _normalize_slug(_note_field(note, "permalink"))):
        ids.update((perm.lower(), perm.rsplit("/", 1)[-1].lower()))
    return ids


def find_zombie_readd_hits(
    living_notes: Sequence[Any],
    superseded_notes: Sequence[Any],
    transcript_dir: Optional[Path],
    salvage_candidates: Optional[Sequence[Dict[str, Any]]] = None,
    jaccard_threshold: float = 0.80,
    owner_coverage_threshold: float = 0.50,
) -> List[Tuple[str, str, float, str]]:
    """反僵尸复生检测：鸽巢原理前缀倒排索引 + 长度比剪枝，与全扫描结果精确一致。"""
    get_attr = lambda n, k: n.get(k, "") if isinstance(n, dict) else getattr(n, k, "")
    superseded_rels = {str(get_attr(n, "rel")) for n in superseded_notes}
    old_claims: List[Tuple[str, Optional[Set[str]], Set[str], int]] = []

    for old_note in superseded_notes:
        old_rel, old_ids = str(get_attr(old_note, "rel")), _note_identifiers(old_note)
        old_claims.extend((old_rel, old_ids, toks, len(toks)) for _, toks in _extract_claim_lines(str(get_attr(old_note, "body"))))

    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=SALVAGE_RECENT_DAYS)
    for item in salvage_candidates or []:
        if not isinstance(item, dict) or item.get("state") == "restored":
            continue
        if (dt := _parse_iso(item.get("removed_at"))) is not None and dt < cutoff:
            continue
        plain = _strip_markdown_syntax(str(item.get("line", "")).strip())
        if len(_WS_RE.sub("", plain)) >= 10 and len(toks := tokenize_zh_en(plain)) >= 4:
            h, orig_rel = str(item.get("hash", ""))[:12], str(item.get("rel", ""))
            old_claims.append((f"salvage:{h} ({orig_rel})" if h else f"salvage ({orig_rel})", None, toks, len(toks)))

    if not old_claims:
        return []

    tok_df: Counter = Counter()
    for _, _, toks, _ in old_claims:
        tok_df.update(toks)
    inv_index: Dict[str, List[int]] = {}
    t = jaccard_threshold
    for idx, (_, _, toks, m) in enumerate(old_claims):
        prefix_len = m if t <= 0.0 else min(m, max(1, m - math.ceil(t * m - 1e-12) + 1))
        for tok in sorted(toks, key=lambda tk: (tok_df[tk], tk))[:prefix_len]:
            inv_index.setdefault(tok, []).append(idx)

    t_dir = Path(transcript_dir) if transcript_dir is not None else None
    try:
        t_names = sorted(p.name for p in t_dir.iterdir() if p.is_file()) if t_dir and t_dir.is_dir() else []
    except OSError:
        t_names = []
    t_names_set = set(t_names)
    owner_cache: Dict[str, Set[str]] = {}

    def owner_tokens(note: Any) -> Set[str]:
        src_doc = _note_field(note, "source_document")
        if t_dir is None or not t_names or not src_doc or _is_empty_value(src_doc):
            return set()
        docs = [src_doc] if src_doc in t_names_set else resolve_source_documents(src_doc, t_names)[0]
        combined: Set[str] = set()
        for doc in docs:
            if doc not in owner_cache:
                raw = _read_transcript_text(t_dir / doc)
                owner_cache[doc] = tokenize_zh_en(extract_owner_typed_text(raw)) if raw else set()
            combined.update(owner_cache[doc])
        return combined

    inv_get = inv_index.get
    hits: List[Tuple[str, str, float, str]] = []
    for note in living_notes:
        rel = str(get_attr(note, "rel"))
        if rel in superseded_rels or not (claims := _extract_claim_lines(str(get_attr(note, "body")))):
            continue
        note_supersedes = {s.lower() for s in _extract_refs(_note_field(note, "supersedes"))}
        owner_toks: Optional[Set[str]] = None
        seen_hits: Set[Tuple[str, str]] = set()
        for claim_text, claim_toks in claims:
            cands: Set[int] = set()
            cands_update = cands.update
            for tok in claim_toks:
                if (postings := inv_get(tok)) is not None:
                    cands_update(postings)
            if not cands:
                continue
            len_a = len(claim_toks)
            min_len = math.ceil(t * len_a - 1e-12) if t > 0.0 else 0
            max_len = int(len_a / t + 1e-12) if t > 0.0 else 10**9
            best_sim, best_idx, best_source = 0.0, 10**9, None
            for idx in cands:
                old_src, old_ids, old_toks, old_len = old_claims[idx]
                if not (min_len <= old_len <= max_len) or (old_ids and note_supersedes and (note_supersedes & old_ids)):
                    continue
                inter = len(claim_toks & old_toks)
                if inter and (sim := inter / (len_a + old_len - inter)) >= t and (sim > best_sim or (sim == best_sim and idx < best_idx)):
                    best_sim, best_idx, best_source = sim, idx, old_src
            if best_source is None:
                continue
            if owner_toks is None:
                owner_toks = owner_tokens(note)
            if owner_toks and (len(claim_toks & owner_toks) / len_a) >= owner_coverage_threshold:
                continue
            snippet = claim_text if len(claim_text) <= 120 else claim_text[:117] + "..."
            if (best_source, snippet) not in seen_hits:
                seen_hits.add((best_source, snippet))
                hits.append((rel, best_source, round(best_sim, 3), snippet))
    return hits


def detect_transient_status_lines(note_type: str, body: str) -> List[Tuple[int, str]]:
    """检测正文中单行同时命中 >= 2 项瞬态进度特征的噪声行（military-rule/decision 豁免）。"""
    if (note_type or "").strip().lower() in TRANSIENT_EXEMPT_TYPES or not body or not _TRANSIENT_NON_HEX_RE.search(body):
        return []
    hits: List[Tuple[int, str]] = []
    for line_no, raw_line in _iter_non_fence_lines(body):
        s = raw_line.strip()
        if not s or not _TRANSIENT_NON_HEX_RE.search(s):
            continue
        matched = 0
        for _kind, pat in TRANSIENT_PATTERNS:
            if pat.search(s):
                matched += 1
                if matched >= 2:
                    hits.append((line_no, s if len(s) <= 120 else s[:117] + "..."))
                    break
    return hits


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="知识库治理闸门（快照 / 差异熔断 / 回滚 / 误杀打捞）。")
    parser.add_argument("--kb-dir", default=None, help="知识库根目录（默认读取 $KB_DIR 或 ~/knowledge）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_snap = sub.add_parser("snapshot", help="保存当前知识库完整快照与 manifest")
    p_snap.add_argument("--run-id", required=True)
    p_snap.add_argument("--owner-pid", type=int, default=None)
    p_diff = sub.add_parser("check-diff", help="对比当前知识库与指定快照并执行治理规则")
    p_diff.add_argument("--run-id", required=True)
    p_diff.add_argument("--max-shrink-ratio", type=float, default=0.25)
    for flag in ("--apply-salvage", "--allow-locked", "--allow-shrink"):
        p_diff.add_argument(flag, action="store_true")
    p_undo = sub.add_parser("undo", help="回滚到指定（或最新未回滚）快照")
    p_undo.add_argument("run_id_pos", nargs="?", default=None, metavar="run_id")
    p_undo.add_argument("--run-id", dest="run_id_opt", default=None)
    p_undo.add_argument("--force", action="store_true")
    p_hist = sub.add_parser("history", help="查看最近运行历史")
    p_hist.add_argument("--limit", type=int, default=20)
    p_salv = sub.add_parser("salvage", help="管理误杀打捞条目（list / dismiss / restore）")
    p_salv.add_argument("action", nargs="?", default="list", choices=("list", "dismiss", "restore"))
    p_salv.add_argument("target_hash", nargs="?", default=None)
    p_stale = sub.add_parser("stale-active", help="列出被外力中断的运行留下的未回滚快照 run_id")
    for sp in (p_snap, p_diff, p_undo, p_hist, p_salv, p_stale):
        sp.add_argument("--kb-dir", default=argparse.SUPPRESS)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    from dream_config import resolve_kb_dir

    args = _build_parser().parse_args(argv)
    kb_dir = Path(args.kb_dir).expanduser().resolve() if args.kb_dir else resolve_kb_dir().resolve()
    try:
        if args.cmd == "stale-active":
            for rid in find_stale_active_runs(kb_dir):
                print(rid)
            return 0
        if args.cmd == "snapshot":
            m = run_snapshot(kb_dir, args.run_id, owner_pid=args.owner_pid)
            print(f"snapshot: run_id={m['run_id']} files={m['file_count']}")
            return 0
        if args.cmd == "check-diff":
            res = run_check_diff(
                kb_dir, args.run_id, max_shrink_ratio=args.max_shrink_ratio,
                apply_salvage=bool(args.apply_salvage), allow_locked=bool(args.allow_locked), allow_shrink=bool(args.allow_shrink),
            )
            print(
                f"check-diff: run_id={res['run_id']} added={len(res['added'])} modified={len(res['modified'])} "
                f"deleted={len(res['deleted'])} violations={len(res['violations'])} salvaged={res['salvaged_count']}"
            )
            for v in res["violations"]:
                print(f"  [VIOLATION] {v}")
            return 1 if res["violations"] else 0
        if args.cmd == "undo":
            if args.run_id_pos is not None and args.run_id_opt is not None and args.run_id_pos != args.run_id_opt:
                print(f"错误: undo 的位置参数 run_id ({args.run_id_pos!r}) 与 --run-id ({args.run_id_opt!r}) 不一致", file=sys.stderr)
                return 2
            res = run_undo(kb_dir, run_id=args.run_id_opt if args.run_id_opt is not None else args.run_id_pos, force=bool(args.force))
            if not res["ok"]:
                print(f"undo: run_id={res['run_id']} aborted ({len(res['conflicts'])} conflict(s))")
                for c in res["conflicts"]:
                    print(f"  [CONFLICT] {c}")
                return 1
            print(f"undo: run_id={res['run_id']} restored={res['restored']} deleted={res['deleted']}")
            return 0
        if args.cmd == "history":
            print(format_history(kb_dir, limit=args.limit))
            return 0
        if args.cmd == "salvage":
            if args.action == "list":
                items = run_salvage_list(kb_dir)
                print(f"salvage: {len(items)} candidate(s)")
                for it in items:
                    print(f"  {it['hash'][:12]}  {it['rel']}  {it['line']}")
                return 0
            if not args.target_hash:
                print(f"错误: salvage {args.action} 需要提供 hash 前缀", file=sys.stderr)
                return 2
            if args.action == "dismiss":
                e = run_salvage_dismiss(kb_dir, args.target_hash)
                print(f"salvage dismissed: {e['hash'][:12]} ({e['rel']})")
            else:
                e = run_salvage_restore(kb_dir, args.target_hash)
                print(f"salvage restored: {e['hash'][:12]} -> {e['restored_to']}")
            return 0
    except (FileNotFoundError, KeyError, ValueError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
