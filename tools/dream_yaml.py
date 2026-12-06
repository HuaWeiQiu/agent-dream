#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared stdlib-only YAML frontmatter parser and KB note primitives (zero sibling imports)."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

FM_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-]*)\s*:\s*(.*)$")
BLOCK_SCALAR_MARKS = {"|", ">", "|-", ">-", "|+", ">+"}
BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:\s+#.*)?$")
EMPTY_VALUE_MARKERS = {"", "[]", "[ ]", "null", "none", "~", "-", "无", "无。"}
FILENAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")

_INLINE_KEY_LOOKAHEAD_RE = re.compile(r"^\s*[A-Za-z0-9_][A-Za-z0-9_.\-]*\s*:")
_WIKI_REF_RE = re.compile(r"\[\[([^\]]+)\]\]")
_SPLIT_ITEMS_RE = re.compile(r"[,\n]")
_GUESS_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*\.(?:md|txt|jsonl|log)")


def is_block_scalar(val: str) -> bool:
    return val in BLOCK_SCALAR_MARKS or bool(BLOCK_SCALAR_RE.match(val))


def _line_indent(raw: str) -> int:
    expanded = raw.expandtabs(4)
    return len(expanded) - len(expanded.lstrip())


def _scan_quote_end(s: str, start: int, q: str) -> int:
    """Return index of first unescaped closing quote q at or after start, or -1."""
    i, n = start, len(s)
    if q == '"':
        while i < n:
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == '"':
                return i
            i += 1
        return -1
    while i < n:
        if s[i] == "'":
            if i + 1 < n and s[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return -1


def _starts_unclosed_quote(val: str) -> Optional[str]:
    v = val.strip()
    if not v or v[0] not in ('"', "'"):
        return None
    return v[0] if _scan_quote_end(v, 1, v[0]) < 0 else None


def _closes_quote(line_stripped: str, quote_char: str) -> bool:
    pos = 0
    while True:
        idx = _scan_quote_end(line_stripped, pos, quote_char)
        if idx < 0:
            return False
        rest = line_stripped[idx + 1:].strip()
        if not rest or rest.startswith("#"):
            return True
        pos = idx + 1


def _unwrap_outer_quoted_line(val: str) -> str:
    """Strip outer quotes and YAML escapes iff the opening quote closes at the final char."""
    v = val.strip()
    if len(v) < 2 or v[0] not in ('"', "'") or v[-1] != v[0]:
        return v
    q = v[0]
    if _scan_quote_end(v, 1, q) != len(v) - 1:
        return v
    inner = v[1:-1]
    return (re.sub(r'\\(["\\])', r"\1", inner) if q == '"' else inner.replace("''", "'")).strip()


def _split_inline_metadata(inline: str) -> List[str]:
    """Quote-aware semicolon splitter for single-line `metadata: k: v; k2: v2`."""
    parts: List[str] = []
    start, i, n = 0, 0, len(inline)
    while i < n:
        ch = inline[i]
        if ch in ('"', "'") and (i == 0 or not (inline[i - 1].isalnum() or inline[i - 1] == "_")):
            end = _scan_quote_end(inline, i + 1, ch)
            i = (end + 1) if end >= 0 else n
            continue
        if ch in (";", "；") and _INLINE_KEY_LOOKAHEAD_RE.match(inline[i + 1:]):
            parts.append(inline[start:i])
            start = i + 1
        i += 1
    parts.append(inline[start:])
    return parts


def norm_key(key: str) -> str:
    return key.strip().lower().replace("_", "-")


def split_frontmatter(text: str) -> Tuple[Optional[str], str]:
    """Split YAML frontmatter from body; requires column-0 `---` opener and `---`/`...` closer."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r\n") in ("---", "..."):
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    return None, text


def parse_frontmatter(fm_text: Optional[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Parse KB frontmatter subset (top-level, metadata block/inline, lists, folded/block scalars)."""
    fields: Dict[str, str] = {}
    meta: Dict[str, str] = {}
    if not fm_text:
        return fields, meta

    current: Optional[Tuple[str, str]] = None
    block_indent: Optional[int] = None
    quoted_delim: Optional[str] = None
    meta_indent: Optional[int] = None

    def _append(cur: Tuple[str, str], text: str, sep: str = " ") -> None:
        tgt = meta if cur[0] == "meta" else fields
        prev = tgt.get(cur[1], "")
        tgt[cur[1]] = f"{prev}{sep}{text}".strip() if prev else text

    def _assign(scope: str, key: str, val: str, indent: int) -> Tuple[Optional[int], Optional[str]]:
        is_bs = is_block_scalar(val)
        (meta if scope == "meta" else fields)[key] = "" if is_bs else val
        return (indent if is_bs else None), (None if is_bs else _starts_unclosed_quote(val))

    for raw in fm_text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        indent = _line_indent(raw)

        if quoted_delim is not None and current is not None:
            _append(current, stripped)
            if _closes_quote(stripped, quoted_delim):
                quoted_delim = None
            continue

        if block_indent is not None:
            if indent > block_indent and current is not None:
                _append(current, stripped)
                continue
            block_indent = None

        if raw.lstrip().startswith("#"):
            continue

        lead = raw[: len(raw) - len(raw.lstrip())]
        m = None if any(c != " " for c in lead) else FM_KEY_RE.match(stripped)

        if indent == 0 and m:
            key, val = norm_key(m.group(1)), m.group(2).strip()
            block_indent, quoted_delim = _assign("top", key, val, indent)
            current = ("top", key)
            if key == "metadata":
                meta_indent = None
                if val and block_indent is None:
                    for part in _split_inline_metadata(_unwrap_outer_quoted_line(val)):
                        sub = FM_KEY_RE.match(part.strip())
                        if sub:
                            meta[norm_key(sub.group(1))] = sub.group(2).strip()
            continue

        if current is None:
            continue
        scope, key = current

        is_first_meta = scope == "top" and key == "metadata" and not fields.get("metadata", "")
        is_next_meta = scope == "meta" and (meta_indent is None or indent == meta_indent)
        if indent > 0 and m and (is_first_meta or is_next_meta):
            mk, mv = norm_key(m.group(1)), m.group(2).strip()
            block_indent, quoted_delim = _assign("meta", mk, mv, indent)
            current = ("meta", mk)
            if is_first_meta:
                meta_indent = indent
            continue

        if stripped.startswith("- "):
            item = stripped[2:].strip()
            if item:
                _append(current, item, sep=", ")
            continue
        _append(current, stripped)

    for mapping in (fields, meta):
        for k, v in list(mapping.items()):
            if is_block_scalar(v.strip()):
                mapping[k] = ""
    return fields, meta


def clean_scalar(value: Optional[str]) -> str:
    if value is None:
        return ""
    v = value.strip()
    return "" if is_block_scalar(v) else _unwrap_outer_quoted_line(v)


def is_empty_value(raw: Optional[str]) -> bool:
    return raw is None or clean_scalar(raw).strip().lower() in EMPTY_VALUE_MARKERS


def value_items(raw: Optional[str]) -> List[str]:
    if is_empty_value(raw):
        return []
    v = clean_scalar(raw)
    if v.startswith("[") and v.endswith("]") and "[[" not in v:
        v = v[1:-1]
    return [c for part in _SPLIT_ITEMS_RE.split(v) for c in (clean_scalar(part),) if c]


def normalize_slug(raw: str) -> str:
    s = clean_scalar(raw).strip()
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2]
    s = s.split("|", 1)[0].split("#", 1)[0].strip().strip("'\"")
    if s.endswith(".md"):
        s = s[:-3]
    return s.lstrip("/").strip()


def extract_refs(raw: Optional[str]) -> List[str]:
    if is_empty_value(raw):
        return []
    refs: List[str] = []
    rest = _WIKI_REF_RE.sub(lambda m: (refs.append(m.group(1)) or ""), clean_scalar(raw))
    for part in _SPLIT_ITEMS_RE.split(rest):
        cleaned = clean_scalar(part).strip("[]")
        if cleaned:
            refs.append(cleaned)
    out: List[str] = []
    for ref in refs:
        slug = normalize_slug(ref)
        if slug and slug not in out:
            out.append(slug)
    return out


def is_stub_body(body: str) -> bool:
    for line in body.splitlines():
        s = line.strip()
        if s:
            return s.upper().startswith("MOVED TO")
    return False


_WS_COUNT_RE = re.compile(r"\s+")


def count_body_chars(body: str) -> int:
    return len(_WS_COUNT_RE.sub("", body or ""))


def contains_filename(text: str, name: str) -> bool:
    start, nlen, tlen = 0, len(name), len(text)
    while True:
        idx = text.find(name, start)
        if idx < 0:
            return False
        before = text[idx - 1] if idx > 0 else ""
        after = text[idx + nlen] if idx + nlen < tlen else ""
        if before not in FILENAME_CHARS and after not in FILENAME_CHARS:
            return True
        start = idx + 1


def resolve_source_documents(value: str, transcript_names: Sequence[str]) -> Tuple[List[str], List[str]]:
    if not transcript_names:
        return [], value_items(value) or ["(transcripts 目录为空或不存在，无法验证)"]
    names = sorted(transcript_names, key=len, reverse=True)
    names_set = set(names)
    matched: List[str] = []
    bad: List[str] = []

    for item in value_items(value):
        text = item.strip().strip("`'\"")
        if not text:
            continue
        hits = [n for n in names if contains_filename(text, n)]
        if not hits:
            hits = [g for g in _GUESS_FILENAME_RE.findall(text) if g in names_set and contains_filename(text, g)]
        if not hits:
            tail = text.replace("\\", "/").split("/")[-1].strip().strip("`'\"")
            hits = [n for n in names if n == tail or n.startswith(tail + ".")]
        if hits:
            for h in hits:
                if h not in matched:
                    matched.append(h)
        else:
            bad.append(text)
    return matched, bad
