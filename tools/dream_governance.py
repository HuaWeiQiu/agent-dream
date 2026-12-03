#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库治理闸门与反僵尸/打捞引擎（纯 Python 3 标准库，零外部依赖）。

既可作为模块被 validate.py import，也可作为独立 CLI 运行：
  python3 tools/dream_governance.py --kb-dir <kb> snapshot --run-id <id>
  python3 tools/dream_governance.py --kb-dir <kb> check-diff --run-id <id> [--max-shrink-ratio 0.25] [--apply-salvage] [--allow-locked] [--allow-shrink]
  python3 tools/dream_governance.py --kb-dir <kb> undo [--run-id <id>] [--force]
  python3 tools/dream_governance.py --kb-dir <kb> history [--limit 20]
  python3 tools/dream_governance.py --kb-dir <kb> salvage [list | dismiss <hash> | restore <hash>]
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

HISTORY_RETENTION_DAYS = 90
HISTORY_MAX_RUNS = 100
SALVAGE_RECENT_DAYS = 30

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

FM_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-]*)\s*:\s*(.*)$")
BLOCK_SCALAR_MARKS = {"|", ">", "|-", ">-", "|+", ">+"}
BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:\s+#.*)?$")
EMPTY_VALUE_MARKERS = {"", "[]", "[ ]", "null", "none", "~", "-", "无", "无。"}
INDEX_NAME = "_index.md"
NO_QUOTE_MARKER = "无直接原文,系综合推断"

FILENAME_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)

# Rule 3: 决策/规则信号（中英文）
SALVAGE_SIGNAL_RE = re.compile(
    r"(?:军规|禁止|必须|严禁|最终决定|根因|\b(?:always|never|must|decided|rule|prefers|instead\s+of)\b)",
    re.IGNORECASE,
)

# 纯标点/分隔线检测（至少包含一个字母、数字或中文字符才视为有效文本行）
HAS_CONTENT_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")

# 瞬态进度特征（单行命中 >= 2 项触发 WARN）
TRANSIENT_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("pr_ref", re.compile(r"(?:\bPR\s*#\d+\b|/pull/\d+\b)", re.IGNORECASE)),
    (
        "hex_sha",
        re.compile(
            r"(?<![0-9A-Za-z_])(?=[0-9a-f]{7,40}(?![0-9A-Za-z_]))"
            r"(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}"
        ),
    ),
    ("round_n", re.compile(r"\bround\s*#?\d+\b", re.IGNORECASE)),
    ("ci_status", re.compile(r"\bCI\s+(?:green|red)\b", re.IGNORECASE)),
    ("pending_wait", re.compile(r"\b(?:pending|waiting)\b", re.IGNORECASE)),
    (
        "ephemeral_id",
        re.compile(r"\b(?:ctx|task|dispatch|term|wf)_[0-9a-z]{6,}\b", re.IGNORECASE),
    ),
)

TRANSIENT_EXEMPT_TYPES = {"military-rule", "decision"}

# 轮次头匹配（严格匹配 export_sessions / alma 轮次头，避免 `[2026-12-02] user login failed` 误切轮）
TURN_BRACKET_RE = re.compile(
    r"^\[([a-z][a-z0-9_-]*-\d+)\]\s+"
    r"(user|human|assistant|system|tool_call|tool_result|tool)"
    r"(?:(?:\s+\[context-anchor\])?(?:\s+\[trust=([a-z0-9_+-]+)\])?(?:\s+\[context-anchor\])?)"
    r"(?:\s+[—-]\s+sent-at:.*)?\s*$",
    re.IGNORECASE,
)
UNTRUSTED_TURN_TRUSTS = {"tool", "external", "assistant", "system"}
TURN_COLON_RE = re.compile(
    r"^(user|human|assistant|system|tool_call|tool_result|tool)\s*:\s*(.*)$",
    re.IGNORECASE,
)
TURN_HEADING_RE = re.compile(
    r"^#{1,6}\s+(user|human|assistant|system|tool_call|tool_result|tool)\b",
    re.IGNORECASE,
)

# 用户轮次内需要剥离的粘贴块 / 工具输出块
PASTED_TAG_RE = re.compile(r"<(/?)pasted_content\b[^>]*>", re.IGNORECASE)
PASTED_BLOCK_RE = re.compile(
    r"<pasted_content\b[^>]*>.*?(?:</pasted_content>|$)",
    re.IGNORECASE | re.DOTALL,
)
EMBEDDED_TOOL_BLOCK_RE = re.compile(
    r"<(?:tool_result|tool_output|tool_response|command-stdout|system-reminder)\b[^>]*>.*?"
    r"(?:</(?:tool_result|tool_output|tool_response|command-stdout|system-reminder)>|$)",
    re.IGNORECASE | re.DOTALL,
)
TOOL_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:\[(?:tool_result|tool_call|tool_output|tool_use|tool)(?:\s*:[^\]]*)?\]|tool_result\s*:|tool_output\s*:)",
    re.IGNORECASE,
)

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


# ---------------------------------------------------------------------------
# 通用工具：时间 / 原子写 / 路径安全 / Frontmatter 解析
# ---------------------------------------------------------------------------

def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat(timespec="seconds")


def _parse_iso(ts: Optional[str]) -> Optional[datetime.datetime]:
    if not ts:
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except ValueError:
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, obj: Any) -> None:
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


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


def _is_within(base: Path, target: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def _safe_join(base: Path, rel: str) -> Path:
    base_resolved = base.resolve()
    rel_path = _validate_rel_posix(rel)
    joined = base_resolved / rel_path
    # 逐级检查是否经过逃逸软链，再检查 resolve 边界
    resolved = joined.resolve()
    if not _is_within(base_resolved, resolved) or resolved == base_resolved:
        raise ValueError(f"路径越界: {rel!r} 超出 {base_resolved}")
    return joined


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm_key(key: str) -> str:
    return key.strip().lower().replace("_", "-")


def _is_block_scalar(val: str) -> bool:
    return val in BLOCK_SCALAR_MARKS or bool(BLOCK_SCALAR_RE.match(val))


def _clean_scalar(value: Optional[str]) -> str:
    if value is None:
        return ""
    v = value.strip()
    if _is_block_scalar(v):
        return ""
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1].strip()
    return v


def _is_empty_value(raw: Optional[str]) -> bool:
    if raw is None:
        return True
    return _clean_scalar(raw).strip().lower() in EMPTY_VALUE_MARKERS


def split_frontmatter(text: str) -> Tuple[Optional[str], str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    return None, text


def _line_indent(raw: str) -> int:
    expanded = raw.expandtabs(4)
    return len(expanded) - len(expanded.lstrip())


def _starts_unclosed_quote(val: str) -> Optional[str]:
    """判断值是否以"未闭合的引号字符串"开头，返回引号字符或 None。

    关键区分（回归修复）：`key: "foo"bar` 与 `key: 'foo'bar` 是本库手写实践中
    常见的"裸标量内含引号字符"——引号在其中间已闭合、后面紧跟正文。
    这种形态不是多行引号字符串，不得进入续行模式；否则后续整段缩进子键
    （source_quote / valid_from / confidence 等）会被吞成续行，
    导致合法笔记被硬闸门误杀。
    只有引号后面为空或注释时才算真正闭合；若"闭合引号后紧跟正文"，
    整个值按 plain scalar 处理，返回 None。
    真正未闭合的 `key: "foo` 仍返回引号，保留多行引号续行能力。
    与 validate._starts_unclosed_quote 保持逐字一致（governance 为底层，不能反向引用）。
    """
    v = val.strip()
    if len(v) < 1 or v[0] not in ('"', "'"):
        return None
    q = v[0]
    if len(v) == 1:
        return q
    if q == '"':
        escaped = False
        for i in range(1, len(v)):
            ch = v[i]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                # 真正闭合（后为空/注释）与"闭合后紧跟正文"（裸标量含引号）
                # 都不是多行引号串；只有扫到末尾仍未闭合才返回引号。
                return None
        return '"'
    i = 1
    while i < len(v):
        if v[i] == "'":
            if i + 1 < len(v) and v[i + 1] == "'":
                i += 2
                continue
            return None  # 同上：闭合或闭合后接正文，均非多行引号串
        i += 1
    return "'"


def _closes_quote(line_stripped: str, quote_char: str) -> bool:
    if quote_char == '"':
        escaped = False
        for i, ch in enumerate(line_stripped):
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                rest = line_stripped[i + 1:].strip()
                if not rest or rest.startswith("#"):
                    return True
        return False
    i = 0
    while i < len(line_stripped):
        if line_stripped[i] == "'":
            if i + 1 < len(line_stripped) and line_stripped[i + 1] == "'":
                i += 2
                continue
            rest = line_stripped[i + 1:].strip()
            if not rest or rest.startswith("#"):
                return True
        i += 1
    return False


_INLINE_KEY_LOOKAHEAD_RE = re.compile(r"^\s*[A-Za-z0-9_][A-Za-z0-9_.\-]*\s*:")


def _unwrap_outer_quoted_line(val: str) -> str:
    v = val.strip()
    if len(v) < 2 or v[0] not in ('"', "'") or v[-1] != v[0]:
        return v
    q = v[0]
    if q == '"':
        escaped = False
        for i in range(1, len(v)):
            ch = v[i]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                if i == len(v) - 1:
                    return re.sub(r'\\(["\\])', r"\1", v[1:-1]).strip()
                return v
        return v
    i = 1
    while i < len(v):
        if v[i] == "'":
            if i + 1 < len(v) and v[i + 1] == "'":
                i += 2
                continue
            if i == len(v) - 1:
                return v[1:-1].replace("''", "'").strip()
            return v
        i += 1
    return v


def _split_inline_metadata(inline: str) -> List[str]:
    """引号感知的单行 metadata 分号拆分器，避免切穿引号内的 `; type: military-rule` 且不把英文撇号 `don't` 误当单引号。"""
    parts: List[str] = []
    start = 0
    quote: Optional[str] = None
    escaped = False
    i = 0
    n = len(inline)
    while i < n:
        ch = inline[i]
        if quote is not None:
            if quote == '"':
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    quote = None
            else:
                if ch == "'":
                    if i + 1 < n and inline[i + 1] == "'":
                        i += 2
                        continue
                    quote = None
            i += 1
            continue
        if ch in ('"', "'") and (i == 0 or not (inline[i - 1].isalnum() or inline[i - 1] == "_")):
            quote = ch
            i += 1
            continue
        if ch in (";", "；") and _INLINE_KEY_LOOKAHEAD_RE.match(inline[i + 1:]):
            parts.append(inline[start:i])
            start = i + 1
        i += 1
    parts.append(inline[start:])
    return parts


def parse_frontmatter(fm_text: Optional[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    fields: Dict[str, str] = {}
    meta: Dict[str, str] = {}
    if not fm_text:
        return fields, meta

    current: Optional[Tuple[str, str]] = None
    block_scalar_key_indent: Optional[int] = None
    quoted_delim: Optional[str] = None
    meta_child_indent: Optional[int] = None
    for raw in fm_text.splitlines():
        if not raw.strip():
            continue
        stripped = raw.strip()
        indent = _line_indent(raw)

        if quoted_delim is not None and current is not None:
            scope, key = current
            target = meta if scope == "meta" else fields
            existing = target.get(key, "")
            target[key] = f"{existing} {stripped}".strip() if existing else stripped
            if _closes_quote(stripped, quoted_delim):
                quoted_delim = None
            continue

        if block_scalar_key_indent is not None:
            if indent > block_scalar_key_indent and current is not None:
                scope, key = current
                target = meta if scope == "meta" else fields
                existing = target.get(key, "")
                target[key] = f"{existing} {stripped}".strip() if existing else stripped
                continue
            block_scalar_key_indent = None

        if raw.lstrip().startswith("#"):
            continue

        lead = raw[:len(raw) - len(raw.lstrip())]
        m = None if any(c != " " for c in lead) else FM_KEY_RE.match(stripped)

        if indent == 0 and m:
            key = _norm_key(m.group(1))
            val = m.group(2).strip()
            is_bs = _is_block_scalar(val)
            fields[key] = "" if is_bs else val
            current = ("top", key)
            block_scalar_key_indent = indent if is_bs else None
            quoted_delim = None if is_bs else _starts_unclosed_quote(val)
            if key == "metadata":
                meta_child_indent = None
            if key == "metadata" and val and not is_bs:
                inline = _unwrap_outer_quoted_line(val)
                for part in _split_inline_metadata(inline):
                    sub = FM_KEY_RE.match(part.strip())
                    if sub:
                        meta[_norm_key(sub.group(1))] = sub.group(2).strip()
            continue

        if current is None:
            continue

        scope, key = current
        target = meta if scope == "meta" else fields

        if (
            indent > 0
            and m
            and scope == "top"
            and key == "metadata"
            and not fields.get("metadata", "")
        ):
            mk = _norm_key(m.group(1))
            mv = m.group(2).strip()
            is_bs = _is_block_scalar(mv)
            meta[mk] = "" if is_bs else mv
            current = ("meta", mk)
            meta_child_indent = indent
            block_scalar_key_indent = indent if is_bs else None
            quoted_delim = None if is_bs else _starts_unclosed_quote(mv)
            continue

        if (
            indent > 0
            and m
            and scope == "meta"
            and (meta_child_indent is None or indent == meta_child_indent)
        ):
            mk = _norm_key(m.group(1))
            mv = m.group(2).strip()
            is_bs = _is_block_scalar(mv)
            meta[mk] = "" if is_bs else mv
            current = ("meta", mk)
            block_scalar_key_indent = indent if is_bs else None
            quoted_delim = None if is_bs else _starts_unclosed_quote(mv)
            continue

        if stripped.startswith("- "):
            item = stripped[2:].strip()
            if item:
                existing = target.get(key, "")
                target[key] = f"{existing}, {item}" if existing else item
            continue

        existing = target.get(key, "")
        target[key] = f"{existing} {stripped}".strip() if existing else stripped

    for mapping in (fields, meta):
        for k, v in list(mapping.items()):
            if _is_block_scalar(v.strip()):
                mapping[k] = ""
    return fields, meta


def _get_field(fields: Dict[str, str], meta: Dict[str, str], name: str) -> str:
    k = _norm_key(name)
    if k in fields:
        return _clean_scalar(fields[k])
    if k in meta:
        return _clean_scalar(meta[k])
    return ""


def _is_stub_body(body: str) -> bool:
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        return s.upper().startswith("MOVED TO")
    return False


def _count_body_chars(body: str) -> int:
    return len(re.sub(r"\s+", "", body))


def _normalize_slug(raw: str) -> str:
    s = _clean_scalar(raw).strip()
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2]
    if "|" in s:
        s = s.split("|", 1)[0]
    if "#" in s:
        s = s.split("#", 1)[0]
    s = s.strip().strip("'\"")
    if s.endswith(".md"):
        s = s[:-3]
    if s.startswith("/"):
        s = s.lstrip("/")
    return s.strip()


def _extract_refs(raw: Optional[str]) -> List[str]:
    if _is_empty_value(raw):
        return []
    v = _clean_scalar(raw)
    refs: List[str] = []

    def take(match: re.Match) -> str:
        refs.append(match.group(1))
        return ""

    rest = re.sub(r"\[\[([^\]]+)\]\]", take, v)
    for part in re.split(r"[,\n]", rest):
        part = _clean_scalar(part).strip("[]")
        if part:
            refs.append(part)

    out: List[str] = []
    for ref in refs:
        slug = _normalize_slug(ref)
        if slug and slug not in out:
            out.append(slug)
    return out


def _extract_moved_to_target(
    body: str, fields: Dict[str, str], meta: Dict[str, str]
) -> str:
    fm_target = _get_field(fields, meta, "moved_to")
    if fm_target and not _is_empty_value(fm_target):
        refs = _extract_refs(fm_target)
        return refs[0] if refs else _normalize_slug(fm_target)

    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith("MOVED TO"):
            m = re.search(r"\[\[([^\]]+)\]\]", s)
            if m:
                return _normalize_slug(m.group(1))
            tail = s[len("MOVED TO"):].strip(" :：->—–\t")
            if tail:
                first_tok = tail.split()[0]
                return _normalize_slug(first_tok)
        break
    return ""


def _collect_kb_markdown(kb_dir: Path) -> List[Tuple[str, Path]]:
    """收集 <kb> 下除隐藏目录（如 .dream/、.git/）外所有 .md 文件（含 _index.md）。"""
    kb_resolved = kb_dir.resolve()
    items: List[Tuple[str, Path]] = []
    for path in sorted(kb_dir.rglob("*.md")):
        try:
            rel_path = path.relative_to(kb_dir)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel_path.parts[:-1]):
            continue
        if not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not _is_within(kb_resolved, resolved):
            continue
        items.append((rel_path.as_posix(), path))
    return items


def _inspect_markdown_file(rel: str, path: Path) -> Dict[str, Any]:
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8", errors="replace")
    fm_text, body = split_frontmatter(text)
    fields, meta = parse_frontmatter(fm_text)
    note_type = _get_field(fields, meta, "type").lower()
    locked_val = _get_field(fields, meta, "locked").lower()
    locked = (locked_val in ("true", "yes", "1")) or (note_type == "military-rule")
    is_stub = _is_stub_body(body)
    body_chars = _count_body_chars(body)
    moved_to = _extract_moved_to_target(body, fields, meta) if is_stub else ""
    name = _get_field(fields, meta, "name")
    permalink = _get_field(fields, meta, "permalink")
    return {
        "rel": rel,
        "raw_bytes": raw_bytes,
        "text": text,
        "body": body,
        "sha256": _sha256_bytes(raw_bytes),
        "size": len(raw_bytes),
        "type": note_type,
        "locked": locked,
        "is_stub": is_stub,
        "body_chars": body_chars,
        "moved_to": moved_to,
        "name": name,
        "permalink": permalink,
    }


def _history_dir(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "history"


def _runs_dir(kb_dir: Path) -> Path:
    return _history_dir(kb_dir) / "runs"


def _history_index_path(kb_dir: Path) -> Path:
    return _history_dir(kb_dir) / "index.json"


def _salvage_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "salvage.json"


def _load_history_index(kb_dir: Path) -> Dict[str, Any]:
    data = _load_json(_history_index_path(kb_dir), {"version": 1, "runs": []})
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        return {"version": 1, "runs": []}
    return data


def _save_history_index(kb_dir: Path, data: Dict[str, Any]) -> None:
    _atomic_write_json(_history_index_path(kb_dir), data)


def _load_salvage_store(kb_dir: Path) -> Dict[str, Any]:
    data = _load_json(_salvage_path(kb_dir), {"version": 1, "entries": {}})
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"version": 1, "entries": {}}
    return data


def _save_salvage_store(kb_dir: Path, data: Dict[str, Any]) -> None:
    _atomic_write_json(_salvage_path(kb_dir), data)


def load_salvage_candidates(kb_dir: Path) -> List[Dict[str, Any]]:
    """供 validate.py 加载 .dream/salvage.json 条目列表。"""
    store = _load_salvage_store(kb_dir)
    out: List[Dict[str, Any]] = []
    for h, entry in store.get("entries", {}).items():
        if isinstance(entry, dict):
            item = dict(entry)
            item.setdefault("hash", h)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# 子命令 1: snapshot
# ---------------------------------------------------------------------------

def _prune_old_runs(
    kb_dir: Path,
    index_data: Dict[str, Any],
    keep_run_id: str,
    now: Optional[datetime.datetime] = None,
) -> List[str]:
    now_dt = now or _now_utc()
    cutoff = now_dt - datetime.timedelta(days=HISTORY_RETENTION_DAYS)
    runs: List[Dict[str, Any]] = index_data.get("runs", [])

    kept: List[Dict[str, Any]] = []
    pruned_ids: List[str] = []

    for entry in runs:
        rid = str(entry.get("run_id", ""))
        if not rid:
            continue
        if rid == keep_run_id:
            kept.append(entry)
            continue
        dt = _parse_iso(entry.get("created_at"))
        if dt is not None and dt < cutoff:
            pruned_ids.append(rid)
        else:
            kept.append(entry)

    # 最多保留 HISTORY_MAX_RUNS 条最新记录
    if len(kept) > HISTORY_MAX_RUNS:
        overflow = kept[:-HISTORY_MAX_RUNS]
        kept = kept[-HISTORY_MAX_RUNS:]
        for entry in overflow:
            rid = str(entry.get("run_id", ""))
            if rid and rid != keep_run_id:
                pruned_ids.append(rid)

    index_data["runs"] = kept

    runs_root = _runs_dir(kb_dir)
    if runs_root.is_dir():
        runs_root_resolved = runs_root.resolve()
        for rid in pruned_ids:
            try:
                _validate_run_id(rid)
            except ValueError:
                continue
            target = runs_root / rid
            if target.exists() and target.is_dir():
                resolved = target.resolve()
                if _is_within(runs_root_resolved, resolved) and resolved != runs_root_resolved:
                    shutil.rmtree(target, ignore_errors=True)
    return pruned_ids


def run_snapshot(kb_dir: Path, run_id: str) -> Dict[str, Any]:
    _validate_run_id(run_id)
    if not kb_dir.is_dir():
        raise FileNotFoundError(f"知识库目录不存在: {kb_dir}")

    run_dir = _runs_dir(kb_dir) / run_id
    files_dir = run_dir / "files"
    if files_dir.exists():
        shutil.rmtree(files_dir)
    files_dir.mkdir(parents=True, exist_ok=True)

    created_at = _now_iso()
    manifest_files: Dict[str, Dict[str, Any]] = {}

    for rel, path in _collect_kb_markdown(kb_dir):
        info = _inspect_markdown_file(rel, path)
        snap_dest = _safe_join(files_dir, rel)
        _atomic_write_bytes(snap_dest, info["raw_bytes"])
        manifest_files[rel] = {
            "sha256": info["sha256"],
            "size": info["size"],
            "type": info["type"],
            "locked": info["locked"],
            "is_stub": info["is_stub"],
            "body_chars": info["body_chars"],
            "snapshot_rel": f"files/{rel}",
        }

    manifest = {
        "version": 1,
        "run_id": run_id,
        "created_at": created_at,
        "file_count": len(manifest_files),
        "files": manifest_files,
    }
    _atomic_write_json(run_dir / "manifest.json", manifest)

    index_data = _load_history_index(kb_dir)
    runs = [r for r in index_data.get("runs", []) if r.get("run_id") != run_id]
    runs.append(
        {
            "run_id": run_id,
            "created_at": created_at,
            "file_count": len(manifest_files),
            "undone": False,
            "undone_at": None,
            "checked_at": None,
            "added": [],
            "modified": [],
            "deleted": [],
            "violations": [],
            "salvaged_count": 0,
            "post_hashes": {},
        }
    )
    index_data["runs"] = runs
    _prune_old_runs(kb_dir, index_data, keep_run_id=run_id)
    _save_history_index(kb_dir, index_data)
    return manifest


# ---------------------------------------------------------------------------
# 子命令 2: check-diff
# ---------------------------------------------------------------------------

def _resolve_living_target(
    target_slug: str,
    self_rel: str,
    current: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    if not target_slug:
        return None
    norm = _normalize_slug(target_slug)
    if not norm:
        return None
    norm_low = norm.lower()
    cand_rels = [norm, f"{norm}.md"]

    for rel in cand_rels:
        info = current.get(rel)
        if (
            info
            and rel != self_rel
            and not info["is_stub"]
            and Path(rel).name.lower() != INDEX_NAME
        ):
            return rel

    matches: List[str] = []
    for rel, info in current.items():
        if rel == self_rel or info["is_stub"] or Path(rel).name.lower() == INDEX_NAME:
            continue
        rel_no_ext = rel[:-3] if rel.endswith(".md") else rel
        stem = Path(rel).stem
        name = _normalize_slug(info.get("name", ""))
        perm = _normalize_slug(info.get("permalink", ""))
        perm_tail = perm.rsplit("/", 1)[-1] if perm else ""
        if (
            rel_no_ext.lower() == norm_low
            or stem.lower() == norm_low
            or (name and name.lower() == norm_low)
            or (perm and perm.lower() == norm_low)
            or (perm_tail and perm_tail.lower() == norm_low)
        ):
            matches.append(rel)
    return matches[0] if matches else None


def _iter_non_fence_lines(body: str) -> Iterable[Tuple[int, str]]:
    """逐行遍历正文，跳过 ``` / ~~~ 围栏代码块，产出 (1-based line_no, raw_line)。"""
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(body.splitlines(), 1):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        if in_fence:
            continue
        yield idx, line


def _extract_removed_salvage_lines(
    rel: str, old_body: str, new_body: str
) -> List[Tuple[str, str]]:
    """找出旧文相对新文被移除、且命中决策/规则信号的非空行。返回 [(hash, stripped_line)]。"""
    new_lines_set: Set[str] = {
        line.strip()
        for _, line in _iter_non_fence_lines(new_body)
        if line.strip()
    }
    seen: Set[str] = set()
    hits: List[Tuple[str, str]] = []
    for _, line in _iter_non_fence_lines(old_body):
        s = line.strip()
        if not s or s in seen:
            continue
        if s in new_lines_set:
            continue
        if not HAS_CONTENT_CHAR_RE.search(s):
            continue
        if not SALVAGE_SIGNAL_RE.search(s):
            continue
        seen.add(s)
        h = hashlib.sha256(f"{rel}\n{s}".encode("utf-8")).hexdigest()
        hits.append((h, s))
    return hits


def run_check_diff(
    kb_dir: Path,
    run_id: str,
    max_shrink_ratio: float = 0.25,
    apply_salvage: bool = False,
    allow_locked: bool = False,
    allow_shrink: bool = False,
) -> Dict[str, Any]:
    _validate_run_id(run_id)
    run_dir = _runs_dir(kb_dir) / run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"找不到 snapshot manifest: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snap_files: Dict[str, Dict[str, Any]] = manifest.get("files", {})
    files_dir = run_dir / "files"

    current: Dict[str, Dict[str, Any]] = {}
    for rel, path in _collect_kb_markdown(kb_dir):
        current[rel] = _inspect_markdown_file(rel, path)

    snap_rels = set(snap_files.keys())
    curr_rels = set(current.keys())

    added = sorted(curr_rels - snap_rels)
    deleted = sorted(snap_rels - curr_rels)
    modified = sorted(
        rel
        for rel in (snap_rels & curr_rels)
        if current[rel]["sha256"] != snap_files[rel]["sha256"]
    )
    post_hashes = {rel: info["sha256"] for rel, info in current.items()}

    violations: List[str] = []

    # Rule 1: 军规 / 锁定保护
    for rel in sorted(snap_files):
        snap = snap_files[rel]
        if not snap.get("locked") or snap.get("is_stub"):
            continue
        if rel not in current:
            if not allow_locked:
                violations.append(f"[Rule 1 / locked] 禁止删除锁定/军规笔记: {rel}")
            continue
        curr = current[rel]
        if curr["is_stub"]:
            if not allow_locked:
                violations.append(
                    f"[Rule 1 / locked] 禁止将锁定/军规笔记改为存根: {rel}"
                )
            continue
        old_chars = int(snap.get("body_chars", 0))
        new_chars = int(curr["body_chars"])
        if old_chars > 0 and new_chars < old_chars and new_chars < 10:
            if not allow_locked:
                violations.append(
                    f"[Rule 1 / locked] 禁止将锁定/军规笔记正文缩减至不足 10 字符: "
                    f"{rel} ({old_chars} -> {new_chars} chars)"
                )
        elif old_chars >= 20:
            shrink = (old_chars - new_chars) / old_chars
            if shrink > max_shrink_ratio and not allow_locked:
                violations.append(
                    f"[Rule 1 / locked] 锁定/军规笔记正文缩减 {shrink:.1%} "
                    f"超过阈值 {max_shrink_ratio:.0%}: {rel} ({old_chars} -> {new_chars} chars)"
                )

    # Rule 2: 25% 缩减熔断
    for rel in sorted(snap_files):
        snap = snap_files[rel]
        if snap.get("is_stub"):
            continue
        old_chars = int(snap.get("body_chars", 0))
        if old_chars < 200:
            continue

        if rel not in current:
            if not allow_shrink:
                violations.append(
                    f"[Rule 2 / shrink] 禁止删除原正文 >= 200 字符的活笔记: "
                    f"{rel} ({old_chars} chars)"
                )
            continue

        curr = current[rel]
        if curr["is_stub"]:
            target_slug = curr.get("moved_to", "")
            resolved_target = _resolve_living_target(target_slug, rel, current)
            if resolved_target is None and not allow_shrink:
                violations.append(
                    f"[Rule 2 / shrink] 活笔记转为存根但未合法迁移到目标活笔记: "
                    f"{rel} (moved_to={target_slug!r})"
                )
            continue

        new_chars = int(curr["body_chars"])
        shrink = (old_chars - new_chars) / old_chars
        if shrink > max_shrink_ratio and not allow_shrink:
            violations.append(
                f"[Rule 2 / shrink] 活笔记正文缩减 {shrink:.1%} 超过阈值 "
                f"{max_shrink_ratio:.0%}: {rel} ({old_chars} -> {new_chars} chars)"
            )

    # Rule 3: 误杀打捞
    salvage_candidates_found: List[Tuple[str, str, str]] = []
    for rel in modified + deleted:
        snap_file = _safe_join(files_dir, rel)
        if not snap_file.is_file():
            continue
        old_text = snap_file.read_text(encoding="utf-8", errors="replace")
        _, old_body = split_frontmatter(old_text)
        new_body = current[rel]["body"] if rel in current else ""
        for h, line in _extract_removed_salvage_lines(rel, old_body, new_body):
            salvage_candidates_found.append((h, rel, line))

    checked_at = _now_iso()
    salvaged_count = 0
    if apply_salvage and not violations and salvage_candidates_found:
        store = _load_salvage_store(kb_dir)
        entries = store.setdefault("entries", {})
        for h, rel, line in salvage_candidates_found:
            if h not in entries:
                entries[h] = {
                    "hash": h,
                    "state": "candidate",
                    "run_id": run_id,
                    "rel": rel,
                    "line": line,
                    "removed_at": checked_at,
                }
                salvaged_count += 1
        _save_salvage_store(kb_dir, store)

    # 更新 history/index.json
    index_data = _load_history_index(kb_dir)
    runs = index_data.get("runs", [])
    target_entry: Optional[Dict[str, Any]] = None
    for entry in runs:
        if entry.get("run_id") == run_id:
            target_entry = entry
            break
    if target_entry is None:
        target_entry = {
            "run_id": run_id,
            "created_at": manifest.get("created_at", checked_at),
            "file_count": len(snap_files),
            "undone": False,
            "undone_at": None,
        }
        runs.append(target_entry)

    target_entry.update(
        {
            "added": added,
            "modified": modified,
            "deleted": deleted,
            "violations": violations,
            "salvaged_count": salvaged_count,
            "checked_at": checked_at,
            "post_hashes": post_hashes,
        }
    )
    index_data["runs"] = runs
    _save_history_index(kb_dir, index_data)

    return {
        "run_id": run_id,
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "violations": violations,
        "salvaged_count": salvaged_count,
        "salvage_matched_total": len(salvage_candidates_found),
        "checked_at": checked_at,
    }


# ---------------------------------------------------------------------------
# 子命令 3: undo
# ---------------------------------------------------------------------------

def find_stale_active_runs(kb_dir: Path, status_path: Optional[Path] = None) -> List[str]:
    """找出"被外力中断"的运行留下的未回滚快照 run_id（按时间升序）。

    判定：快照 undone=False 且其 created_at 晚于 last-auto-run.json 的 timestamp。
    正常运行无论成功/失败/idle 都会 write_status；若某快照创建后从未写过任何状态，
    说明进程在 write_status 之前被外力杀死（如运行中脚本被修改导致 bash 解释器崩溃、
    机器重启、kill -9），EXIT trap 不可靠，快照会永久停留在 active 且知识库处于半成品状态。
    成功运行的快照同样 undone=False，但其 created_at 早于随后的 success 状态写入，故不会误判。
    """
    if status_path is None:
        status_path = kb_dir / ".dream" / "last-auto-run.json"
    status_ts = _load_json(status_path, {})
    if not isinstance(status_ts, dict):
        return []
    ts_raw = status_ts.get("timestamp")
    ts = _parse_iso(ts_raw) if isinstance(ts_raw, str) else None
    index_data = _load_history_index(kb_dir)
    stale: List[str] = []
    for entry in index_data.get("runs", []):
        if not isinstance(entry, dict) or entry.get("undone"):
            continue
        rid = entry.get("run_id")
        created = entry.get("created_at")
        if not rid or not isinstance(created, str):
            continue
        created_dt = _parse_iso(created)
        if created_dt is None:
            continue
        # 无 status 文件时，任何 active 快照都无法证明其运行正常收尾 → 视为 stale
        if ts is None or created_dt > ts:
            if (_runs_dir(kb_dir) / rid / "manifest.json").is_file():
                stale.append(rid)
    return stale


def run_undo(
    kb_dir: Path,
    run_id: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    index_data = _load_history_index(kb_dir)
    runs: List[Dict[str, Any]] = index_data.get("runs", [])

    selected: Optional[Dict[str, Any]] = None
    if run_id is not None:
        _validate_run_id(run_id)
        for entry in runs:
            if entry.get("run_id") == run_id:
                selected = entry
                break
        if selected is None:
            manifest_path = _runs_dir(kb_dir) / run_id / "manifest.json"
            if not manifest_path.is_file():
                raise FileNotFoundError(f"找不到 run_id={run_id!r} 的快照")
            selected = {"run_id": run_id, "undone": False}
            runs.append(selected)
        elif selected.get("undone") and not force:
            raise RuntimeError(
                f"run_id={run_id!r} 已经执行过 undo（如需强制覆盖请传 --force）"
            )
    else:
        for entry in reversed(runs):
            rid = entry.get("run_id")
            if not rid or entry.get("undone"):
                continue
            if (_runs_dir(kb_dir) / rid / "manifest.json").is_file():
                selected = entry
                run_id = rid
                break
        if selected is None or run_id is None:
            raise FileNotFoundError("没有可回滚的未 undone 快照运行记录")

    run_dir = _runs_dir(kb_dir) / run_id
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"快照 manifest 缺失: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snap_files: Dict[str, Dict[str, Any]] = manifest.get("files", {})
    files_dir = run_dir / "files"

    current_hashes: Dict[str, str] = {}
    for rel, path in _collect_kb_markdown(kb_dir):
        current_hashes[rel] = _sha256_bytes(path.read_bytes())

    checked_at = selected.get("checked_at")
    post_hashes: Dict[str, str] = selected.get("post_hashes") or {}

    if checked_at:
        files_to_delete = list(selected.get("added") or [])
    else:
        files_to_delete = sorted(set(current_hashes.keys()) - set(snap_files.keys()))

    files_to_restore = [
        rel
        for rel, snap in sorted(snap_files.items())
        if current_hashes.get(rel) != snap["sha256"]
    ]

    # 冲突检查：若 check-diff 后文件被人工修改过，拒绝覆盖（除非 --force）
    conflicts: List[str] = []
    if not force and checked_at is not None and isinstance(post_hashes, dict):
        touched: Set[str] = set(files_to_restore) | set(files_to_delete)
        touched.update(selected.get("modified") or [])
        touched.update(selected.get("deleted") or [])
        touched.update(selected.get("added") or [])
        for rel in sorted(touched):
            expected = post_hashes.get(rel)
            actual = current_hashes.get(rel)
            if actual != expected:
                conflicts.append(
                    f"冲突: {rel} 在 check-diff 后已被外部修改（请人工确认或传 --force）"
                )

    if conflicts:
        return {
            "ok": False,
            "run_id": run_id,
            "conflicts": conflicts,
            "restored": 0,
            "deleted": 0,
        }

    # 先验证全部目标路径合法（防路径穿越），避免半途失败
    restore_pairs: List[Tuple[Path, Path]] = []
    for rel in files_to_restore:
        src = _safe_join(files_dir, rel)
        dst = _safe_join(kb_dir, rel)
        if not src.is_file():
            raise FileNotFoundError(f"快照原文缺失: {src}")
        restore_pairs.append((src, dst))

    delete_paths: List[Path] = []
    for rel in files_to_delete:
        dst = _safe_join(kb_dir, rel)
        if dst.is_file():
            delete_paths.append(dst)

    for src, dst in restore_pairs:
        _atomic_write_bytes(dst, src.read_bytes())

    deleted_count = 0
    for dst in delete_paths:
        if dst.is_file():
            dst.unlink()
            deleted_count += 1

    selected["undone"] = True
    selected["undone_at"] = _now_iso()
    index_data["runs"] = runs
    _save_history_index(kb_dir, index_data)

    salvage_cleaned = 0
    salvage_file = _salvage_path(kb_dir)
    if salvage_file.is_file():
        store = _load_salvage_store(kb_dir)
        entries = store.get("entries")
        if isinstance(entries, dict):
            to_remove = [
                h
                for h, e in entries.items()
                if isinstance(e, dict)
                and e.get("run_id") == run_id
                and e.get("state") == "candidate"
            ]
            if to_remove:
                for h in to_remove:
                    del entries[h]
                salvage_cleaned = len(to_remove)
                _save_salvage_store(kb_dir, store)

    return {
        "ok": True,
        "run_id": run_id,
        "conflicts": [],
        "restored": len(restore_pairs),
        "deleted": deleted_count,
        "salvage_cleaned": salvage_cleaned,
    }


# ---------------------------------------------------------------------------
# 子命令 4: history
# ---------------------------------------------------------------------------

def format_history(kb_dir: Path, limit: int = 20) -> str:
    index_data = _load_history_index(kb_dir)
    runs: List[Dict[str, Any]] = index_data.get("runs", [])
    if not runs:
        return "history: (empty)"
    recent = list(reversed(runs))[: max(1, limit)]
    lines = [f"history: showing {len(recent)} of {len(runs)} run(s)"]
    for entry in recent:
        rid = entry.get("run_id", "?")
        created = entry.get("created_at", "?")
        nfiles = entry.get("file_count", 0)
        added = len(entry.get("added") or [])
        mod = len(entry.get("modified") or [])
        deleted = len(entry.get("deleted") or [])
        viol = len(entry.get("violations") or [])
        salv = entry.get("salvaged_count", 0)
        status = "undone" if entry.get("undone") else "active"
        lines.append(
            f"  - {rid} | {created} | files={nfiles} | +{added}/~{mod}/-{deleted} "
            f"| violations={viol} | salvaged={salv} | {status}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 子命令 5: salvage
# ---------------------------------------------------------------------------

def _match_salvage_prefix(
    entries: Dict[str, Dict[str, Any]], prefix: str
) -> Tuple[Optional[str], List[str]]:
    p = prefix.strip().lower()
    if not p:
        return None, []
    cand_matches = [
        h
        for h, e in entries.items()
        if h.lower().startswith(p) and e.get("state") == "candidate"
    ]
    if len(cand_matches) == 1:
        return cand_matches[0], cand_matches
    if len(cand_matches) > 1:
        return None, sorted(cand_matches)
    all_matches = [h for h in entries if h.lower().startswith(p)]
    if len(all_matches) == 1:
        return all_matches[0], all_matches
    return None, sorted(all_matches)


def run_salvage_list(kb_dir: Path) -> List[Dict[str, Any]]:
    store = _load_salvage_store(kb_dir)
    out = [
        dict(e, hash=h)
        for h, e in store.get("entries", {}).items()
        if isinstance(e, dict) and e.get("state") == "candidate"
    ]
    out.sort(key=lambda x: (str(x.get("removed_at", "")), str(x.get("rel", ""))), reverse=True)
    return out


def run_salvage_dismiss(kb_dir: Path, hash_prefix: str) -> Dict[str, Any]:
    store = _load_salvage_store(kb_dir)
    entries = store.get("entries", {})
    matched, cands = _match_salvage_prefix(entries, hash_prefix)
    if matched is None:
        if len(cands) > 1:
            raise ValueError(
                f"hash 前缀 {hash_prefix!r} 不唯一，命中: "
                + ", ".join(c[:12] for c in cands[:5])
            )
        raise KeyError(f"找不到匹配 hash 前缀 {hash_prefix!r} 的打捞条目")

    entries[matched]["state"] = "dismissed"
    entries[matched]["updated_at"] = _now_iso()
    _save_salvage_store(kb_dir, store)
    return dict(entries[matched], hash=matched)


def _resolve_salvage_source_document(kb_dir: Path, entry: Dict[str, Any]) -> str:
    """为回退新建的 meta/sim-proposals.md 解析合法 source_document（优先指向真实 transcript）。"""
    tdir = kb_dir / ".dream" / "transcripts"
    transcript_names: List[str] = []
    if tdir.is_dir():
        try:
            transcript_names = sorted(p.name for p in tdir.iterdir() if p.is_file())
        except OSError:
            transcript_names = []

    run_id = str(entry.get("run_id") or "").strip()
    rel = str(entry.get("rel") or "").strip()
    if run_id and rel and transcript_names:
        try:
            _validate_run_id(run_id)
            snap_file = _safe_join(_runs_dir(kb_dir) / run_id / "files", rel)
            if snap_file.is_file():
                snap_text = snap_file.read_text(encoding="utf-8", errors="replace")
                fm_text, _ = split_frontmatter(snap_text)
                fields, meta = parse_frontmatter(fm_text)
                orig_src = _get_field(fields, meta, "source_document")
                if orig_src and not _is_empty_value(orig_src):
                    matched = [
                        name
                        for name in sorted(transcript_names, key=len, reverse=True)
                        if _contains_filename(orig_src, name)
                    ]
                    if matched:
                        return ", ".join(matched)
        except (ValueError, OSError):
            pass

    if transcript_names:
        return transcript_names[-1]
    return "salvage-restore"


def _build_sim_proposals_frontmatter(today: str, source_doc: str) -> str:
    return (
        "---\n"
        "name: sim-proposals\n"
        "title: SIM 自进化提案与打捞恢复账本\n"
        "description: 误杀打捞恢复与自进化提案账本（原文件已移除时自动回退新建）。\n"
        "tags:\n"
        "  - sim\n"
        "  - salvage-restore\n"
        "metadata:\n"
        "  type: open-question\n"
        f"  source_document: {source_doc}\n"
        f'  source_quote: "{NO_QUOTE_MARKER}"\n'
        f"  valid_from: {today}\n"
        "  confidence: low\n"
        "---\n\n"
        "# SIM 自进化提案与打捞恢复账本\n"
    )


def run_salvage_restore(kb_dir: Path, hash_prefix: str) -> Dict[str, Any]:
    store = _load_salvage_store(kb_dir)
    entries = store.get("entries", {})
    matched, cands = _match_salvage_prefix(entries, hash_prefix)
    if matched is None:
        if len(cands) > 1:
            raise ValueError(
                f"hash 前缀 {hash_prefix!r} 不唯一，命中: "
                + ", ".join(c[:12] for c in cands[:5])
            )
        raise KeyError(f"找不到匹配 hash 前缀 {hash_prefix!r} 的打捞条目")

    entry = entries[matched]
    rel = str(entry.get("rel", ""))
    line = str(entry.get("line", "")).strip()
    today = datetime.date.today().isoformat()

    if entry.get("state") == "restored":
        return dict(
            entry,
            hash=matched,
            restored_to=str(entry.get("restored_to") or rel),
            already_restored=True,
        )

    fallback = False
    try:
        orig_path = _safe_join(kb_dir, rel)
    except ValueError:
        orig_path = None

    if orig_path is not None and orig_path.is_file():
        target_path = orig_path
        target_rel = rel
    else:
        target_path = kb_dir / "meta" / "sim-proposals.md"
        target_rel = "meta/sim-proposals.md"
        fallback = True

    existing = target_path.read_text(encoding="utf-8", errors="replace") if target_path.is_file() else ""
    if line and line in existing:
        entry["state"] = "restored"
        entry["restored_to"] = target_rel
        entry["updated_at"] = _now_iso()
        _save_salvage_store(kb_dir, store)
        return dict(entry, hash=matched, restored_to=target_rel, already_restored=True)

    if fallback and not existing.strip():
        source_doc = _resolve_salvage_source_document(kb_dir, entry)
        existing = _build_sim_proposals_frontmatter(today, source_doc)

    heading = f"## 打捞恢复 ({today})"
    origin_note = f"（原文件: `{rel}`）" if fallback else ""
    restored_line = (
        f"{line} {origin_note}".strip()
        if line.startswith(("- ", "* "))
        else f"- {line} {origin_note}".strip()
    )

    sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
    if heading in existing.splitlines():
        new_text = existing.rstrip("\n") + f"\n{restored_line}\n"
    else:
        new_text = existing + sep + f"{heading}\n{restored_line}\n"

    _atomic_write_text(target_path, new_text)

    entry["state"] = "restored"
    entry["restored_to"] = target_rel
    entry["updated_at"] = _now_iso()
    _save_salvage_store(kb_dir, store)
    return dict(entry, hash=matched, restored_to=target_rel, already_restored=False)


# ---------------------------------------------------------------------------
# 可复用检测函数（供 validate.py import）
# ---------------------------------------------------------------------------

def _update_pasted_depth(line: str, depth: int) -> int:
    for m in PASTED_TAG_RE.finditer(line):
        if m.group(1) == "/":
            if depth > 0:
                depth -= 1
        else:
            depth += 1
    return depth


def _is_closing_fence(line: str, fm: re.Match, fence_char: str, fence_len: int) -> bool:
    marker = fm.group(1)
    return (
        marker[0] == fence_char
        and len(marker) >= fence_len
        and not line[fm.end():].strip()
    )


def _strip_nested_pasted_blocks(text: str) -> str:
    """用深度计数器剥离嵌套或未闭合的 <pasted_content> 块，防止非贪婪正则提前闭合泄漏。"""
    out: List[str] = []
    pos = 0
    depth = 0
    for m in PASTED_TAG_RE.finditer(text):
        is_close = m.group(1) == "/"
        if depth == 0:
            if not is_close:
                out.append(text[pos:m.start()])
                out.append("\n")
                depth = 1
            else:
                out.append(text[pos:m.start()])
            pos = m.end()
        else:
            if is_close:
                depth -= 1
                if depth == 0:
                    pos = m.end()
            else:
                depth += 1
    if depth == 0:
        out.append(text[pos:])
    return "".join(out)


def _closed_pasted_line_mask(lines: Sequence[str], bracket_mode: bool) -> Set[int]:
    """返回处于配对闭合 <pasted_content>...</pasted_content> 区间内的行号集合。

    - 每次配对弹栈即屏蔽该区间（不要求栈完全清空，避免前置孤立开标签摧毁后续全篇防护）；
    - 非 user 轮次（assistant/tool_result/system）中的散文标签提及绝不入栈，避免跨轮吞掉真实 user 轮；
    - 未闭合的孤立 <pasted_content> 不进入 mask，避免误吞后续真实 user 轮。
    """
    masked: Set[int] = set()
    open_stack: List[int] = []
    cur_is_user = False  # 首轮头之前的序言不属于 user 轮，与 extract_owner_typed_text 初始 cur_role=None 一致

    for idx, line in enumerate(lines):
        if not open_stack:
            if bracket_mode:
                mb = TURN_BRACKET_RE.match(line)
                if mb:
                    role = mb.group(2).lower()
                    trust = (mb.group(3) or "").strip().lower()
                    eff = trust if trust in UNTRUSTED_TURN_TRUSTS else role
                    cur_is_user = eff in ("user", "human")
                    continue
            else:
                mh = TURN_HEADING_RE.match(line)
                if mh:
                    cur_is_user = mh.group(1).lower() in ("user", "human")
                    continue
                mc = TURN_COLON_RE.match(line)
                if mc:
                    cur_is_user = mc.group(1).lower() in ("user", "human")
                    if not cur_is_user:
                        continue
                    line = mc.group(2)

        for m in PASTED_TAG_RE.finditer(line):
            if m.group(1) == "/":
                if open_stack:
                    start_idx = open_stack.pop()
                    for k in range(start_idx, idx + 1):
                        masked.add(k)
            elif cur_is_user or open_stack:
                open_stack.append(idx)
    return masked


def _closed_fence_line_mask(lines: Sequence[str], pasted_mask: Set[int]) -> Set[int]:
    """返回非 bracket 模式下成对闭合的 Markdown 代码围栏内部及闭合行行号（不含开围栏首行，防相邻围栏粘连）。"""
    masked: Set[int] = set()
    open_idx: Optional[int] = None
    fence_char = ""
    fence_len = 0

    for idx, raw_line in enumerate(lines):
        if idx in pasted_mask:
            continue
        check_line = raw_line
        if open_idx is None:
            mc = TURN_COLON_RE.match(raw_line)
            if mc:
                check_line = mc.group(2)
        fm = FENCE_RE.match(check_line)
        if open_idx is None:
            if fm:
                open_idx = idx
                fence_char = fm.group(1)[0]
                fence_len = len(fm.group(1))
        elif fm and _is_closing_fence(check_line, fm, fence_char, fence_len):
            for k in range(open_idx + 1, idx + 1):
                masked.add(k)
            open_idx = None
            fence_char = ""
            fence_len = 0
    return masked


def _has_bracket_turns(lines: Sequence[str]) -> bool:
    """检测 transcript 是否采用标准 `[source-N] role` 轮次头。"""
    return any(TURN_BRACKET_RE.match(raw_line) is not None for raw_line in lines)


def extract_owner_typed_text(transcript_text: str) -> str:
    """只提取 user 轮次中非工具输出、非 <pasted_content>、非围栏代码块、非 > 引用行的纯用户手输文本。"""
    if not transcript_text:
        return ""

    raw_lines = transcript_text.splitlines()
    use_bracket_only = _has_bracket_turns(raw_lines)
    pasted_mask = _closed_pasted_line_mask(raw_lines, bracket_mode=use_bracket_only)
    closed_fence_mask = set() if use_bracket_only else _closed_fence_line_mask(raw_lines, pasted_mask)

    user_chunks: List[str] = []
    cur_role: Optional[str] = None
    cur_lines: List[str] = []

    def flush() -> None:
        if cur_role in ("user", "human") and cur_lines:
            user_chunks.append("\n".join(cur_lines))

    for idx, raw_line in enumerate(raw_lines):
        in_closed_paste = idx in pasted_mask

        if use_bracket_only:
            if not in_closed_paste:
                m_bracket = TURN_BRACKET_RE.match(raw_line)
                if m_bracket:
                    role = m_bracket.group(2).lower()
                    trust = (m_bracket.group(3) or "").strip().lower()
                    next_role = trust if trust in UNTRUSTED_TURN_TRUSTS else role
                    flush()
                    cur_role = next_role
                    cur_lines = []
                    continue

            if cur_role not in ("user", "human"):
                continue
            cur_lines.append(raw_line)
            continue

        # 非标准 bracket 格式（自由冒号/标题 transcript）
        if in_closed_paste:
            if cur_role in ("user", "human"):
                cur_lines.append(raw_line)
            continue

        # 成对闭合的围栏内部及闭合行一律不触发切轮（开围栏首行不在 mask 内，避免相邻闭合围栏粘连）
        if idx in closed_fence_mask:
            if cur_role in ("user", "human"):
                cur_lines.append(raw_line)
            continue

        m_heading = TURN_HEADING_RE.match(raw_line)
        if m_heading:
            flush()
            cur_role = m_heading.group(1).lower()
            cur_lines = []
            continue

        m_colon = TURN_COLON_RE.match(raw_line)
        if m_colon:
            flush()
            cur_role = m_colon.group(1).lower()
            inline = m_colon.group(2)
            cur_lines = [inline] if inline.strip() else []
            continue

        if cur_role in ("user", "human"):
            cur_lines.append(raw_line)

    flush()

    if not user_chunks:
        return ""

    cleaned_lines: List[str] = []
    for chunk in user_chunks:
        chunk = _strip_nested_pasted_blocks(chunk)
        chunk = EMBEDDED_TOOL_BLOCK_RE.sub("\n", chunk)

        in_fence = False
        fence_char = ""
        fence_len = 0
        in_tool_block = False
        for line in chunk.splitlines():
            fm = FENCE_RE.match(line)
            if fm:
                marker = fm.group(1)
                if not in_fence:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue
                if _is_closing_fence(line, fm, fence_char, fence_len):
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                    continue
            if in_fence:
                continue
            stripped = line.lstrip()
            if not stripped:
                in_tool_block = False
                continue
            if TOOL_LINE_PREFIX_RE.match(line):
                in_tool_block = True
                continue
            if in_tool_block:
                continue
            if stripped.startswith(">"):
                continue
            cleaned_lines.append(stripped)

    return "\n".join(cleaned_lines)


def _strip_markdown_syntax(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", s)
    s = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m.group(2) or m.group(1), s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    return s.strip()


def tokenize_zh_en(text: str) -> Set[str]:
    """中英文混合词元化：英文/数字词元 + 中文 2-gram（单字中文保留原字）。"""
    clean = _strip_markdown_syntax(text).lower()
    tokens: Set[str] = set()
    for w in re.findall(r"[a-z0-9][a-z0-9_.\-]{1,}", clean):
        tokens.add(w)
    for run in re.findall(r"[\u4e00-\u9fff]+", clean):
        if len(run) == 1:
            tokens.add(run)
        else:
            for i in range(len(run) - 1):
                tokens.add(run[i : i + 2])
    return tokens


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def _extract_claim_lines(body: str) -> List[Tuple[str, Set[str]]]:
    """从笔记正文提取核心结论/要点断言行，过滤代码围栏、标题、引用和过短噪声行。"""
    claims: List[Tuple[str, Set[str]]] = []
    seen: Set[str] = set()
    for _, raw in _iter_non_fence_lines(body):
        s = raw.strip()
        if not s:
            continue
        if s.startswith(("#", ">", "|")):
            continue
        if s.upper().startswith("MOVED TO"):
            continue
        if not HAS_CONTENT_CHAR_RE.search(s):
            continue
        plain = _strip_markdown_syntax(s)
        non_ws = re.sub(r"\s+", "", plain)
        if len(non_ws) < 10:
            continue
        toks = tokenize_zh_en(plain)
        if len(toks) < 4:
            continue
        if plain in seen:
            continue
        seen.add(plain)
        claims.append((plain, toks))
    return claims


def _note_attr(note: Any, attr: str, default: Any = "") -> Any:
    if isinstance(note, dict):
        return note.get(attr, default)
    return getattr(note, attr, default)


def _note_field(note: Any, name: str) -> str:
    fields = _note_attr(note, "fields", {}) or {}
    meta = _note_attr(note, "meta", {}) or {}
    return _get_field(fields, meta, name)


def _contains_filename(text: str, name: str) -> bool:
    start = 0
    while True:
        idx = text.find(name, start)
        if idx < 0:
            return False
        before = text[idx - 1] if idx > 0 else ""
        after = text[idx + len(name)] if idx + len(name) < len(text) else ""
        if (not before or before not in FILENAME_CHARS) and (
            not after or after not in FILENAME_CHARS
        ):
            return True
        start = idx + 1


def _resolve_transcript_files(
    source_doc: str, transcript_names: Sequence[str]
) -> List[str]:
    if not source_doc or _is_empty_value(source_doc) or not transcript_names:
        return []
    v = _clean_scalar(source_doc)
    if v.startswith("[") and v.endswith("]") and "[[" not in v:
        v = v[1:-1]
    items = [_clean_scalar(p).strip("`'\"") for p in re.split(r"[,\n]", v) if _clean_scalar(p)]
    names = sorted(transcript_names, key=len, reverse=True)
    matched: List[str] = []
    for text in items:
        if not text:
            continue
        hits = [n for n in names if _contains_filename(text, n)]
        if hits:
            for h in hits:
                if h not in matched:
                    matched.append(h)
            continue
        tail = text.replace("\\", "/").split("/")[-1].strip().strip("`'\"")
        stem_hits = [n for n in names if n == tail or n.startswith(tail + ".")]
        for h in stem_hits:
            if h not in matched:
                matched.append(h)
    return matched


def _note_identifiers(note: Any) -> Set[str]:
    ids: Set[str] = set()
    rel = str(_note_attr(note, "rel", ""))
    if rel:
        rel_no_ext = rel[:-3] if rel.endswith(".md") else rel
        ids.add(rel_no_ext.lower())
        ids.add(Path(rel).stem.lower())
    name = _normalize_slug(_note_field(note, "name"))
    if name:
        ids.add(name.lower())
    perm = _normalize_slug(_note_field(note, "permalink"))
    if perm:
        ids.add(perm.lower())
        ids.add(perm.rsplit("/", 1)[-1].lower())
    return ids


def find_zombie_readd_hits(
    living_notes: Sequence[Any],
    superseded_notes: Sequence[Any],
    transcript_dir: Optional[Path],
    salvage_candidates: Optional[Sequence[Dict[str, Any]]] = None,
    jaccard_threshold: float = 0.80,
    owner_coverage_threshold: float = 0.50,
) -> List[Tuple[str, str, float, str]]:
    """反僵尸复生检测：比对活笔记与已废弃笔记/近30天打捞移除行的核心断言。

    若相似度 >= jaccard_threshold 且活笔记对应 source_document 的用户纯手输文本覆盖率
    < owner_coverage_threshold，则判为命中，返回 [(rel, matched_old_source, sim, snippet)]。
    """
    superseded_rels = {str(_note_attr(n, "rel", "")) for n in superseded_notes}

    # 1) 收集旧断言库：(source_label, old_note_ids_or_None, claim_text, tokens)
    old_claims: List[Tuple[str, Optional[Set[str]], str, Set[str]]] = []

    for old_note in superseded_notes:
        old_rel = str(_note_attr(old_note, "rel", ""))
        old_body = str(_note_attr(old_note, "body", ""))
        old_ids = _note_identifiers(old_note)
        for text, toks in _extract_claim_lines(old_body):
            old_claims.append((old_rel, old_ids, text, toks))

    now_dt = _now_utc()
    cutoff = now_dt - datetime.timedelta(days=SALVAGE_RECENT_DAYS)
    for item in salvage_candidates or []:
        if not isinstance(item, dict):
            continue
        if item.get("state") == "restored":
            continue
        removed_dt = _parse_iso(item.get("removed_at"))
        if removed_dt is not None and removed_dt < cutoff:
            continue
        line = str(item.get("line", "")).strip()
        if not line:
            continue
        plain = _strip_markdown_syntax(line)
        if len(re.sub(r"\s+", "", plain)) < 10:
            continue
        toks = tokenize_zh_en(plain)
        if len(toks) < 4:
            continue
        h = str(item.get("hash", ""))[:12]
        orig_rel = str(item.get("rel", ""))
        label = f"salvage:{h} ({orig_rel})" if h else f"salvage ({orig_rel})"
        old_claims.append((label, None, plain, toks))

    if not old_claims:
        return []

    t_dir = Path(transcript_dir) if transcript_dir is not None else None
    try:
        transcript_names = (
            sorted(p.name for p in t_dir.iterdir() if p.is_file())
            if t_dir is not None and t_dir.is_dir()
            else []
        )
    except OSError:
        transcript_names = []

    owner_tokens_cache: Dict[str, Set[str]] = {}

    def get_owner_tokens_for_note(note: Any) -> Set[str]:
        if t_dir is None or not transcript_names:
            return set()
        src_doc = _note_field(note, "source_document")
        matched_docs = _resolve_transcript_files(src_doc, transcript_names)
        combined: Set[str] = set()
        for doc_name in matched_docs:
            if doc_name not in owner_tokens_cache:
                try:
                    raw = (t_dir / doc_name).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    owner_tokens_cache[doc_name] = set()
                else:
                    owner_text = extract_owner_typed_text(raw)
                    owner_tokens_cache[doc_name] = tokenize_zh_en(owner_text)
            combined.update(owner_tokens_cache[doc_name])
        return combined

    hits: List[Tuple[str, str, float, str]] = []

    for note in living_notes:
        rel = str(_note_attr(note, "rel", ""))
        if rel in superseded_rels:
            continue
        body = str(_note_attr(note, "body", ""))
        note_supersedes = {s.lower() for s in _extract_refs(_note_field(note, "supersedes"))}
        claims = _extract_claim_lines(body)
        if not claims:
            continue

        owner_toks: Optional[Set[str]] = None
        seen_hit_keys: Set[Tuple[str, str]] = set()

        for claim_text, claim_toks in claims:
            best_sim = 0.0
            best_source: Optional[str] = None
            for old_src, old_ids, _old_text, old_toks in old_claims:
                # 排除自身声明了 supersedes 指向该旧笔记（正在合法替换它）
                if old_ids is not None and note_supersedes and (note_supersedes & old_ids):
                    continue
                sim = _jaccard(claim_toks, old_toks)
                if sim >= jaccard_threshold and sim > best_sim:
                    best_sim = sim
                    best_source = old_src

            if best_source is None:
                continue

            if owner_toks is None:
                owner_toks = get_owner_tokens_for_note(note)

            coverage = (
                len(claim_toks & owner_toks) / len(claim_toks)
                if claim_toks and owner_toks
                else 0.0
            )
            if coverage >= owner_coverage_threshold:
                continue

            snippet = claim_text if len(claim_text) <= 120 else claim_text[:117] + "..."
            hit_key = (best_source, snippet)
            if hit_key in seen_hit_keys:
                continue
            seen_hit_keys.add(hit_key)
            hits.append((rel, best_source, round(best_sim, 3), snippet))

    return hits


def detect_transient_status_lines(note_type: str, body: str) -> List[Tuple[int, str]]:
    """检测笔记正文中单行同时命中 >= 2 项瞬态进度特征的噪声行。

    military-rule / decision 类型直接豁免返回 []。
    """
    if (note_type or "").strip().lower() in TRANSIENT_EXEMPT_TYPES:
        return []

    hits: List[Tuple[int, str]] = []
    for line_no, raw_line in _iter_non_fence_lines(body):
        s = raw_line.strip()
        if not s:
            continue
        matched_kinds = 0
        for _kind, pat in TRANSIENT_PATTERNS:
            if pat.search(s):
                matched_kinds += 1
                if matched_kinds >= 2:
                    snippet = s if len(s) <= 120 else s[:117] + "..."
                    hits.append((line_no, snippet))
                    break
    return hits


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _default_kb_dir() -> Path:
    env_kb = os.environ.get("KB_DIR")
    if env_kb:
        return Path(env_kb).expanduser()
    return Path.home() / "knowledge"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="知识库治理闸门（快照 / 差异熔断 / 回滚 / 误杀打捞）。"
    )
    parser.add_argument(
        "--kb-dir",
        default=None,
        help="知识库根目录（默认读取 $KB_DIR 或 ~/knowledge）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="保存当前知识库完整快照与 manifest")
    p_snap.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_snap.add_argument("--run-id", required=True, help="运行 ID")

    p_diff = sub.add_parser("check-diff", help="对比当前知识库与指定快照并执行治理规则")
    p_diff.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_diff.add_argument("--run-id", required=True, help="运行 ID")
    p_diff.add_argument(
        "--max-shrink-ratio",
        type=float,
        default=0.25,
        help="允许的最大正文净缩减比例（默认 0.25）",
    )
    p_diff.add_argument(
        "--apply-salvage",
        action="store_true",
        help="将移除的决策/规则信号行写入 .dream/salvage.json",
    )
    p_diff.add_argument(
        "--allow-locked",
        action="store_true",
        help="显式豁免 Rule 1（锁定/军规保护）",
    )
    p_diff.add_argument(
        "--allow-shrink",
        action="store_true",
        help="显式豁免 Rule 2（25%% 缩减/删除熔断）",
    )

    p_undo = sub.add_parser("undo", help="回滚到指定（或最新未回滚）快照")
    p_undo.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_undo.add_argument(
        "run_id_pos",
        nargs="?",
        default=None,
        metavar="run_id",
        help="指定回滚的 run_id（位置参数，等价于 --run-id；默认最新未 undone）",
    )
    p_undo.add_argument(
        "--run-id",
        dest="run_id_opt",
        default=None,
        help="指定回滚的 run_id（默认最新未 undone）",
    )
    p_undo.add_argument(
        "--force",
        action="store_true",
        help="忽略人工修改冲突或已 undone 状态强制覆盖",
    )

    p_hist = sub.add_parser("history", help="查看最近运行历史")
    p_hist.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_hist.add_argument("--limit", type=int, default=20, help="最多显示条数（默认 20）")

    p_salv = sub.add_parser("salvage", help="管理误杀打捞条目（list / dismiss / restore）")
    p_salv.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_salv.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "dismiss", "restore"),
        help="动作：list（默认）/ dismiss / restore",
    )
    p_salv.add_argument("target_hash", nargs="?", default=None, help="条目 hash 或唯一前缀")

    p_stale = sub.add_parser(
        "stale-active",
        help="列出被外力中断的运行留下的未回滚快照 run_id（每行一个，供 always_on 自动收尾）",
    )
    p_stale.add_argument("--kb-dir", default=argparse.SUPPRESS)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    kb_dir = Path(args.kb_dir).expanduser().resolve() if args.kb_dir else _default_kb_dir().resolve()

    try:
        if args.cmd == "stale-active":
            for rid in find_stale_active_runs(kb_dir):
                print(rid)
            return 0

        if args.cmd == "snapshot":
            manifest = run_snapshot(kb_dir, args.run_id)
            print(f"snapshot: run_id={manifest['run_id']} files={manifest['file_count']}")
            return 0

        if args.cmd == "check-diff":
            res = run_check_diff(
                kb_dir,
                run_id=args.run_id,
                max_shrink_ratio=args.max_shrink_ratio,
                apply_salvage=bool(args.apply_salvage),
                allow_locked=bool(args.allow_locked),
                allow_shrink=bool(args.allow_shrink),
            )
            print(
                f"check-diff: run_id={res['run_id']} "
                f"added={len(res['added'])} modified={len(res['modified'])} "
                f"deleted={len(res['deleted'])} violations={len(res['violations'])} "
                f"salvaged={res['salvaged_count']}"
            )
            if res["violations"]:
                for v in res["violations"]:
                    print(f"  [VIOLATION] {v}")
                return 1
            return 0

        if args.cmd == "undo":
            if (
                args.run_id_pos is not None
                and args.run_id_opt is not None
                and args.run_id_pos != args.run_id_opt
            ):
                print(
                    f"错误: undo 的位置参数 run_id ({args.run_id_pos!r}) "
                    f"与 --run-id ({args.run_id_opt!r}) 不一致",
                    file=sys.stderr,
                )
                return 2
            target_run_id = args.run_id_opt if args.run_id_opt is not None else args.run_id_pos
            res = run_undo(kb_dir, run_id=target_run_id, force=bool(args.force))
            if not res["ok"]:
                print(f"undo: run_id={res['run_id']} aborted ({len(res['conflicts'])} conflict(s))")
                for c in res["conflicts"]:
                    print(f"  [CONFLICT] {c}")
                return 1
            print(
                f"undo: run_id={res['run_id']} restored={res['restored']} deleted={res['deleted']}"
            )
            return 0

        if args.cmd == "history":
            print(format_history(kb_dir, limit=args.limit))
            return 0

        if args.cmd == "salvage":
            if args.action == "list":
                items = run_salvage_list(kb_dir)
                if not items:
                    print("salvage: 0 candidate(s)")
                    return 0
                print(f"salvage: {len(items)} candidate(s)")
                for it in items:
                    print(f"  {it['hash'][:12]}  {it['rel']}  {it['line']}")
                return 0

            if not args.target_hash:
                print(f"错误: salvage {args.action} 需要提供 hash 前缀", file=sys.stderr)
                return 2

            if args.action == "dismiss":
                entry = run_salvage_dismiss(kb_dir, args.target_hash)
                print(f"salvage dismissed: {entry['hash'][:12]} ({entry['rel']})")
                return 0

            if args.action == "restore":
                entry = run_salvage_restore(kb_dir, args.target_hash)
                print(
                    f"salvage restored: {entry['hash'][:12]} -> {entry['restored_to']}"
                )
                return 0

    except (FileNotFoundError, KeyError, ValueError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
