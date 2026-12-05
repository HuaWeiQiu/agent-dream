#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库硬闸门校验器（只读；支持 lightweight / deep / disabled 三档与批量 --files）。"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
import datetime
import gzip
import json
import math
import os
from pathlib import Path
import posixpath
import re
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_io import REDACT_SPECS, collect_md_files, is_within, iter_non_fence_lines  # noqa: E402
from dream_yaml import (  # noqa: E402,F401
    BLOCK_SCALAR_MARKS, BLOCK_SCALAR_RE, EMPTY_VALUE_MARKERS, FILENAME_CHARS, FM_KEY_RE,
    _closes_quote, _line_indent, _split_inline_metadata, _starts_unclosed_quote,
    _unwrap_outer_quoted_line, clean_scalar, contains_filename, extract_refs,
    is_block_scalar, is_empty_value, is_stub_body, norm_key, normalize_slug,
    parse_frontmatter, resolve_source_documents, split_frontmatter, value_items,
)

try:
    import dream_governance
except ImportError:
    dream_governance = None  # type: ignore[assignment]

_LINK_ROOT = Path(os.path.abspath(__file__)).parent.parent
DEFAULT_ROOT = _LINK_ROOT if (_LINK_ROOT / "projects").is_dir() else SCRIPT_DIR.parent
if not (DEFAULT_ROOT / "projects").is_dir():
    for _cand in (
        Path(os.environ["KB_DIR"]) if os.environ.get("KB_DIR") else None,
        Path.home() / "knowledge",
        Path.home() / "Documents" / "Alma" / "knowledge",
    ):
        if _cand is not None and (_cand / "projects").is_dir():
            DEFAULT_ROOT = _cand
            break

TRANSCRIPTS_SUBDIR = Path(".dream") / "transcripts"
REQUIRED_FIELDS = ("source_document", "source_quote", "valid_from", "confidence")
CONFIDENCE_VALUES = ("high", "medium", "low")
NO_QUOTE_MARKER = "无直接原文,系综合推断"
LARGE_FILE_LIMIT = 80 * 1024
INDEX_NAME = "_index.md"
INDEX_ENTRY_MAX_BYTES = 200
MODES = ("lightweight", "deep", "disabled")
# 仅接受显式脱敏标记，禁止裸 "脱敏" 绕过原文核验或凭证扫描（C5）
REDACTION_MARKERS = ("[REDACTED:", "***", "<redacted>", "[redacted]")

INDEX_ENTRY_RE = re.compile(r"^\s*-\s*(\[\[[^\]]*\]\].*)$")
WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_WS_RE = re.compile(r"\s+")
_ELLIPSIS_RE = re.compile(r"\.{3,}|…+")
_CONFLICT_RE = re.compile(r"(?<![A-Za-z])CONFLICT(?![A-Za-z])")
_META_LINE_RE = re.compile(r"^\s*metadata\s*:", re.IGNORECASE)
_SQ_LINE_RE = re.compile(r"^\s*source_quote\s*:", re.IGNORECASE)
_GIT_HASH_CTX_RE = re.compile(
    r"\b(commit|sha|sha1|sha256|sha512|git|hash|cdhash|digest|checksum|module[\s_-]?id|getModuleByName|moduleManager)\b",
    re.IGNORECASE,
)
_HEX_SECRET_CTX_RE = re.compile(
    r"\b(token|secret|api[_-]?key|private[_-]?key|password|passwd|auth|bearer|cookie|session[_-]?key|credential)\b",
    re.IGNORECASE,
)
_PATH_SEG_RE = re.compile(r"[A-Za-z0-9._\-]+")
_URL_PATH_ONLY_RE = re.compile(r"(?:https?://|www\.)[^\s?#&]*$")
_FILENAME_TOK_RE = re.compile(r"[A-Za-z0-9._-]+")
# 无前导 lookbehind，保留 C 级快扫；贪婪匹配整段连续字符等价于边界 lookaround
CRED_HEX_RE = re.compile(r"[0-9A-Fa-f]{40,}")
CRED_B64_RE = re.compile(r"[A-Za-z0-9+/_\-]{38,}={0,2}")
_B64_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_-")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)\n]+\)")
_URL_RE = re.compile(r"https?://[^\s<>\[\]()\"']+")
_RFC3339_DATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2}))?$"
)
_MENTION_STOP_TERMS = frozenset({
    "index", "readme", "config", "notes", "note", "test", "tests", "main", "todo", "error",
    "errors", "debug", "build", "check", "status", "state", "meta", "lessons", "projects",
    "default", "system", "local", "cache", "client", "server", "agent", "memory", "summary",
    "sim-proposals",
})
_SYNTHESIS_TYPES = frozenset({"decision", "baseline", "military-rule"})


@dataclass
class Note:
    path: Path
    rel: str
    text: str
    fm_text: Optional[str]
    body: str
    fields: Dict[str, str] = field(default_factory=dict)
    meta: Dict[str, str] = field(default_factory=dict)
    is_stub: bool = False
    size: int = 0


def raw_field(note: Note, name: str) -> Tuple[Optional[str], Optional[str]]:
    key = norm_key(name)
    if key in note.fields:
        return note.fields[key], "frontmatter"
    return (note.meta[key], "metadata") if key in note.meta else (None, None)


def field_value(note: Note, name: str) -> str:
    return clean_scalar(raw_field(note, name)[0])


def _fast_resolve(path: Path, root_resolved: Path) -> Path:
    """若 path 已是 root_resolved 下非符号链接路径则跳过 realpath 系统调用。"""
    if not os.path.islink(path):
        try:
            path.relative_to(root_resolved)
            return path
        except ValueError:
            pass
    return path.resolve()


def _is_root_index(path: Path, root: Path) -> bool:
    """仅库根目录 _index.md 为入口目录；子目录同名文件仍按普通笔记校验（H7）。"""
    try:
        return path.resolve() == (root / INDEX_NAME).resolve()
    except OSError:
        return False


def load_note(path: Path, root: Path, root_resolved: Optional[Path] = None) -> Note:
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8", errors="replace")
    fm_text, body = split_frontmatter(text)
    fields, meta = parse_frontmatter(fm_text)
    r_res = root_resolved or root.resolve()
    try:
        rel = _fast_resolve(path, r_res).relative_to(r_res).as_posix()
    except (ValueError, OSError):
        rel = path.as_posix()
    return Note(path, rel, text, fm_text, body, fields, meta, is_stub_body(body), len(raw_bytes))


def collect_markdown(root: Path) -> List[Path]:
    return collect_md_files(root, include_index=True)


class LibraryIndex:
    """纯内存 slug/相对路径解析索引（零 stat 热路径 + 防根外越界 H7）。"""

    def __init__(self, paths: Sequence[Path], root: Path, preloaded_notes: Optional[Dict[Path, Note]] = None):
        self.root = root
        self._root_resolved = root.resolve()
        self.rel_to_path: Dict[str, Path] = {}
        self.notes_by_path: Dict[Path, Note] = {}
        self.stems: Dict[str, List[Path]] = {}
        self.aliases: Dict[str, List[Path]] = {}
        self.stub_paths: Set[Path] = set()
        self._dir_rel_cache: Dict[Path, Optional[str]] = {}
        pre = preloaded_notes or {}

        for path in paths:
            try:
                resolved = _fast_resolve(path, self._root_resolved)
                rel = resolved.relative_to(self._root_resolved).as_posix()
            except (ValueError, OSError):
                continue
            note = pre.get(resolved) or pre.get(path)
            if note is None:
                try:
                    note = load_note(resolved, root, self._root_resolved)
                except OSError:
                    continue
            self.notes_by_path[resolved] = note
            self.rel_to_path[rel] = resolved
            self.stems.setdefault(path.stem, []).append(resolved)
            if note.is_stub:
                self.stub_paths.add(resolved)
            perm = field_value(note, "permalink")
            perm_last = perm.rstrip("/").split("/")[-1] if perm else ""
            for alias in (field_value(note, "name"), field_value(note, "title"), perm_last):
                if alias:
                    self.aliases.setdefault(normalize_slug(alias), []).append(resolved)

        for tbl in (self.stems, self.aliases):
            for vals in tbl.values():
                if len(vals) > 1:
                    vals.sort()

    def _source_rel_dir(self, source: Path) -> Optional[str]:
        parent = source.parent
        if parent in self._dir_rel_cache:
            return self._dir_rel_cache[parent]
        rel_dir: Optional[str] = None
        for p, base in ((parent, self._root_resolved), (parent, self.root), (parent.resolve(), self._root_resolved)):
            try:
                r = p.relative_to(base).as_posix()
                rel_dir = "" if r == "." else r
                break
            except (ValueError, OSError):
                continue
        self._dir_rel_cache[parent] = rel_dir
        return rel_dir

    def _existing(self, candidate: Path) -> Optional[Path]:
        try:
            if candidate.is_file():
                hit = candidate.resolve()
                return hit if is_within(hit, self._root_resolved) else None
        except OSError:
            return None
        return None

    def resolve(self, target: str, source: Path) -> Optional[Path]:
        t = normalize_slug(target)
        if not t:
            return None
        src_dir = self._source_rel_dir(source)
        if t.endswith(".md"):
            cands = [t] + ([f"{src_dir}/{t}" if src_dir else t] if src_dir is not None else [])
            t_key = t[:-3]
        else:
            cands = [f"{t}.md"] + ([f"{src_dir}/{t}.md" if src_dir else f"{t}.md"] if src_dir is not None else []) + [t]
            t_key = t
        if t_key.startswith("kb/"):
            cands.append(f"{t_key[3:]}.md")

        for rel_cand in cands:
            norm = posixpath.normpath(rel_cand)
            if norm in (".", "..") or norm.startswith(("../", "/")):
                continue
            hit = self.rel_to_path.get(norm)
            if hit is not None:
                return hit
            if not norm.endswith(".md"):
                disk_hit = self._existing(self._root_resolved / norm)
                if disk_hit is not None:
                    return disk_hit

        for table in (self.stems, self.aliases):
            hits = table.get(t_key)
            if hits:
                return hits[0]
        return None

    def is_stub(self, path: Path) -> bool:
        if not self.stub_paths:
            return False
        if path in self.stub_paths:
            return True
        return False if path in self.notes_by_path else (path.resolve() in self.stub_paths)


def _read_transcript_text(path: Path) -> str:
    """读取 transcript 原文；透明解压 .gz 归档（M11）。"""
    try:
        if path.name.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, EOFError, zlib.error):
        return ""


def normalize_for_quote_match(text: str) -> str:
    return _WS_RE.sub(" ", text).strip().casefold()


class TranscriptIndex:
    """预建文件名/stem 索引与归一化原文缓存，消除 O(N×T) 扫描与重复解压。"""

    def __init__(self, transcript_dir: Path):
        self.dir = transcript_dir
        try:
            self.names = sorted(p.name for p in transcript_dir.iterdir() if p.is_file())
        except OSError:
            self.names = []
        by_len = sorted(self.names, key=len, reverse=True)
        self._names_set = set(self.names)
        self._non_std = [n for n in by_len if any(ch not in FILENAME_CHARS for ch in n)]
        self._stem_map: Dict[str, List[str]] = {}
        for name in by_len:
            self._stem_map.setdefault(name, []).append(name)
            idx = name.find(".")
            while idx > 0:
                self._stem_map.setdefault(name[:idx], []).append(name)
                idx = name.find(".", idx + 1)
        self._resolve_cache: Dict[str, Tuple[List[str], List[str]]] = {}
        self._norm_cache: Dict[str, str] = {}

    def resolve(self, value: str) -> Tuple[List[str], List[str]]:
        if value in self._resolve_cache:
            return self._resolve_cache[value]
        if not self.names:
            res: Tuple[List[str], List[str]] = ([], value_items(value) or ["(transcripts 目录为空或不存在，无法验证)"])
            self._resolve_cache[value] = res
            return res

        matched, bad = [], []
        for item in value_items(value):
            text = item.strip().strip("`'\"")
            if not text:
                continue
            if text in self._names_set:
                hits = [text]
            else:
                hits = [tok for tok in _FILENAME_TOK_RE.findall(text) if tok in self._names_set]
                hits.extend(n for n in self._non_std if contains_filename(text, n) and n not in hits)
                if len(hits) > 1:
                    hits.sort(key=len, reverse=True)
            if not hits:
                hits = list(self._stem_map.get(text.replace("\\", "/").split("/")[-1].strip().strip("`'\""), ()))
            if hits:
                matched.extend(h for h in hits if h not in matched)
            else:
                bad.append(text)
        res = (matched, bad)
        self._resolve_cache[value] = res
        return res

    def get_normalized(self, doc_name: str) -> str:
        if doc_name not in self._norm_cache:
            raw = _read_transcript_text(self.dir / doc_name)
            self._norm_cache[doc_name] = normalize_for_quote_match(raw) if raw else ""
        return self._norm_cache[doc_name]


def normalize_quote(value: str) -> str:
    return _WS_RE.sub("", clean_scalar(value).replace("，", ",").replace("；", ",").replace(";", ",")).strip("。.")


_NORM_NO_QUOTE_MARKER = normalize_quote(NO_QUOTE_MARKER)


def missing_source_documents(value: str, transcript_names: Sequence[str]) -> List[str]:
    return resolve_source_documents(value, transcript_names)[1]


def check_required_fields(
    note: Note, transcript_names: Sequence[str], transcript_index: Optional[TranscriptIndex] = None
) -> List[str]:
    errors, missing, empty = [], [], []
    for name in REQUIRED_FIELDS:
        raw = raw_field(note, name)[0]
        if raw is None:
            missing.append(name)
        elif is_empty_value(raw):
            empty.append(name)
    if missing:
        errors.append("缺 " + "、".join(missing))
    if empty:
        errors.append("为空: " + "、".join(empty))
    vf = field_value(note, "valid_from")
    if vf:
        if not _DATE_RE.fullmatch(vf):
            errors.append(f"valid_from 格式非法（要求 YYYY-MM-DD）: {vf!r}")
        else:
            try:
                datetime.date.fromisoformat(vf)
            except ValueError:
                errors.append(f"valid_from 不是合法日期: {vf!r}")
    conf = field_value(note, "confidence")
    if conf and conf.lower() not in CONFIDENCE_VALUES:
        errors.append(f"confidence 非法（要求 high/medium/low）: {conf!r}")
    src_doc = field_value(note, "source_document")
    if src_doc and not is_empty_value(src_doc):
        bad = transcript_index.resolve(src_doc)[1] if transcript_index else missing_source_documents(src_doc, transcript_names)
        if bad:
            errors.append("source_document 在 .dream/transcripts/ 下不存在: " + "、".join(f"{x!r}" for x in bad))
    return errors


def check_quote_in_transcripts(
    note: Note, transcript_dir: Path, transcript_names: Sequence[str],
    transcript_cache: Dict[str, str], transcript_index: Optional[TranscriptIndex] = None,
) -> List[str]:
    quote = field_value(note, "source_quote")
    if not quote or is_empty_value(quote) or normalize_quote(quote) == _NORM_NO_QUOTE_MARKER or any(m in quote for m in REDACTION_MARKERS):
        return []
    src_doc = field_value(note, "source_document")
    if not src_doc or is_empty_value(src_doc):
        return []
    matched_docs = transcript_index.resolve(src_doc)[0] if transcript_index else resolve_source_documents(src_doc, transcript_names)[0]
    if not matched_docs:
        return []
    segments = [
        seg for s in _ELLIPSIS_RE.split(quote)
        for seg in (normalize_for_quote_match(s.strip(" \t\r\n\"'“”‘’`")),) if len(seg) >= 4
    ] or ([w] if (w := normalize_for_quote_match(quote)) else [])
    if not segments:
        return []

    haystacks: List[str] = []
    for doc in matched_docs:
        if transcript_index is not None:
            hay = transcript_index.get_normalized(doc)
        else:
            if doc not in transcript_cache:
                raw = _read_transcript_text(transcript_dir / doc)
                transcript_cache[doc] = normalize_for_quote_match(raw) if raw else ""
            hay = transcript_cache[doc]
        if hay:
            haystacks.append(hay)
    if haystacks and all(any(seg in h for h in haystacks) for seg in segments):
        return []
    return [
        f"source_quote 未在源 transcript ({', '.join(matched_docs)}) 中找到原文"
        "（禁止编造引文；若为综合推断请写 '无直接原文,系综合推断' 且 confidence: low）"
    ]


def check_consistency(note: Note) -> List[str]:
    quote, conf = field_value(note, "source_quote"), field_value(note, "confidence").lower()
    if quote and not is_empty_value(quote) and normalize_quote(quote) == _NORM_NO_QUOTE_MARKER and conf and conf != "low":
        return [f"source_quote 标'无直接原文,系综合推断'但 confidence={conf!r}（必须 low）"]
    return []


def shannon_entropy(token: str) -> float:
    if not token:
        return 0.0
    n_tot = len(token)
    return -sum((n / n_tot) * math.log2(n / n_tot) for n in Counter(token).values())


def redacted_frontmatter_lines(fm_text: Optional[str]) -> Set[int]:
    if not fm_text or not any(m in fm_text for m in REDACTION_MARKERS):
        return set()
    lines, skip, i = fm_text.splitlines(), set(), 0
    while i < len(lines):
        line_i = lines[i]
        if _META_LINE_RE.match(line_i) and "source_quote" in line_i and any(m in line_i for m in REDACTION_MARKERS):
            skip.add(i)
            i += 1
            continue
        if not _SQ_LINE_RE.match(line_i):
            i += 1
            continue
        base_indent, block, j = len(line_i) - len(line_i.lstrip(" ")), [i], i + 1
        while j < len(lines):
            ln = lines[j]
            if ln.strip():
                indent = len(ln) - len(ln.lstrip(" "))
                if indent == 0 or (indent <= base_indent and FM_KEY_RE.match(ln.strip())):
                    break
                block.append(j)
            j += 1
        if any(m in "\n".join(lines[k] for k in block) for m in REDACTION_MARKERS):
            skip.update(block)
        i = j
    return skip


def mask_secret(token: str) -> str:
    t = token.strip()
    return (t[:2] + "***") if len(t) <= 10 else (t[:6] + "…" + t[-4:])


def is_probable_base64_secret(token: str, line: str, column: int) -> bool:
    if len(token) < 40 or shannon_entropy(token) < 3.5:
        return False
    if not (any(c.isdigit() for c in token) and any(c.isupper() for c in token) and any(c.islower() for c in token)):
        return False
    if "/" in token and len(segs := [s for s in token.split("/") if s]) >= 2 and all(_PATH_SEG_RE.fullmatch(s) for s in segs):
        return False
    return not bool(_URL_PATH_ONLY_RE.search(line[:column]))


def scan_credentials(note: Note) -> List[Tuple[int, str, str]]:
    """扫描全文凭证；对齐 dream_io.REDACT_SPECS（C5），字面预筛 + 惰性 bisect 行号定位。"""
    fm_offset = 1 if note.fm_text is not None else 0
    skip_lines = {i + fm_offset for i in redacted_frontmatter_lines(note.fm_text)}
    if skip_lines:
        scan_lines: Optional[List[str]] = ["" if i in skip_lines else ln for i, ln in enumerate(note.text.splitlines())]
        scan_text = "\n".join(scan_lines)
    elif "\r" in note.text:
        scan_lines = note.text.splitlines()
        scan_text = "\n".join(scan_lines)
    else:
        scan_lines = None
        scan_text = note.text

    hits: List[Tuple[int, str, str]] = []
    occupied: List[Tuple[int, int]] = []
    line_starts: Optional[List[int]] = None
    low_text: Optional[str] = None
    tlen = len(scan_text)

    def loc(pos: int) -> Tuple[int, int, str]:
        nonlocal scan_lines, line_starts
        if scan_lines is None:
            scan_lines = scan_text.split("\n")
        if line_starts is None:
            starts, off = [0], 0
            for ln in scan_lines:
                off += len(ln) + 1
                starts.append(off)
            line_starts = starts
        idx = bisect_right(line_starts, pos) - 1
        return idx + 1, pos - line_starts[idx], scan_lines[idx]

    def overlaps(s: int, e: int) -> bool:
        return bool(occupied) and any(not (oe <= s or os_ >= e) for os_, oe in occupied)

    def add(s: int, e: int, kind: str, token: str) -> None:
        hits.append((loc(s)[0], kind, mask_secret(token)))
        occupied.append((s, e))

    for regex, marker, needles, ci, also in REDACT_SPECS:
        if ci and low_text is None:
            low_text = scan_text.lower()
        hay = low_text if ci else scan_text
        if hay is None or (also and also not in hay) or not any(n in hay for n in needles):
            continue
        kind = marker[10:-1] if marker.startswith("[REDACTED:") and marker.endswith("]") else marker
        for m in regex.finditer(scan_text):
            s, e = m.span()
            if not overlaps(s, e):
                add(s, e, kind, m.group(0))

    for m in CRED_HEX_RE.finditer(scan_text):
        s, e = m.span()
        if not overlaps(s, e):
            token = m.group(0)
            _, _, line = loc(s)
            if not (len(token) in (40, 64) and _GIT_HASH_CTX_RE.search(line) and not _HEX_SECRET_CTX_RE.search(line)):
                add(s, e, "hex", token)

    for m in CRED_B64_RE.finditer(scan_text):
        s, e = m.span()
        if (e < tlen and scan_text[e] in _B64_CHARS) or overlaps(s, e):
            continue
        token = m.group(0)
        _, col, line = loc(s)
        if is_probable_base64_secret(token, line, col):
            add(s, e, "base64", token)

    hits.sort(key=lambda h: (h[0], h[1]))
    return hits


def iter_body_links(note: Note) -> Iterable[str]:
    """产出正文中所有 [[slug]]，遵循 CommonMark 围栏规则（M9）并跳过行内代码。"""
    if "[[" not in note.body:
        return
    for _, line in iter_non_fence_lines(note.body):
        if "[[" not in line:
            continue
        cleaned = INLINE_CODE_RE.sub("", line) if "`" in line else line
        for raw in WIKI_LINK_RE.findall(cleaned):
            target = normalize_slug(raw)
            if target:
                yield target


def check_index_entry_lengths(index_note: Note) -> List[Tuple[int, str, int]]:
    """strict-layout 索引条目长度检查（不剥离行内反引号，防止长度绕过 M9）。"""
    fm_offset = (len(index_note.fm_text.splitlines()) + 2) if index_note.fm_text is not None else 0
    hits: List[Tuple[int, str, int]] = []
    for line_no, line in iter_non_fence_lines(index_note.body):
        stripped = line.lstrip()
        m = INDEX_ENTRY_RE.match(stripped) if stripped.startswith("- ") else None
        if m:
            entry = m.group(1)
            size = len(entry.encode("utf-8"))
            if size > INDEX_ENTRY_MAX_BYTES:
                hits.append((line_no + fm_offset, entry, size))
    return hits


def _parse_date_strict(raw: str) -> Optional[datetime.date]:
    s = (raw or "").strip()
    m = _RFC3339_DATE_RE.fullmatch(s)
    if not m:
        return None
    try:
        return datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _is_superseded_or_archived(note: Note) -> bool:
    st = field_value(note, "status").lower()
    if st in ("archived", "deprecated") or st.startswith("superseded"):
        return True
    return not is_empty_value(raw_field(note, "superseded-by")[0])


def _note_mtime_date(note: Note) -> Optional[datetime.date]:
    try:
        return datetime.date.fromtimestamp(note.path.stat().st_mtime)
    except OSError:
        return None


def _note_content_date(note: Note) -> Optional[datetime.date]:
    dates = [d for fn in ("updated_at", "valid_from") if (d := _parse_date_strict(field_value(note, fn))) is not None]
    if dates:
        return max(dates)
    return _note_mtime_date(note)


def _note_freshness_anchor(note: Note) -> Optional[datetime.date]:
    for fn in ("verified_at", "updated_at", "valid_from"):
        if (d := _parse_date_strict(field_value(note, fn))) is not None:
            return d
    return _note_mtime_date(note)


def _strip_mention_noise(line: str) -> str:
    s = _HTML_COMMENT_RE.sub(" ", line)
    if "`" in s:
        s = INLINE_CODE_RE.sub(" ", s)
    if "[[" in s:
        s = WIKI_LINK_RE.sub(" ", s)
    if "](" in s:
        s = _MD_LINK_RE.sub(" ", s)
    if "http" in s:
        s = _URL_RE.sub(" ", s)
    return s


def scan_stale_syntheses(
    living: Sequence[Note], lib: LibraryIndex, *, drift_days: int = 7, max_deps_per_note: int = 3,
) -> List[Tuple[str, str, str, str]]:
    """Detect synthesis/referring living notes whose linked dependency notes are significantly newer."""
    if drift_days < 0:
        return []
    hits: List[Tuple[str, str, str, str]] = []
    for note in living:
        if _is_superseded_or_archived(note):
            continue
        note_date = _note_freshness_anchor(note)
        if note_date is None:
            continue
        dep_notes: Dict[str, Note] = {}
        for target in iter_body_links(note):
            resolved = lib.resolve(target, note.path)
            if resolved is None or lib.is_stub(resolved):
                continue
            dep = lib.notes_by_path.get(resolved)
            if dep is None or dep.rel == note.rel or dep.rel == INDEX_NAME or _is_superseded_or_archived(dep):
                continue
            dep_notes[dep.rel] = dep
        is_synth = len(dep_notes) >= 2 or (
            field_value(note, "type").lower() in _SYNTHESIS_TYPES and len(dep_notes) >= 1
        )
        if not is_synth:
            continue
        drifts: List[Tuple[int, str, str]] = []
        for dep in dep_notes.values():
            dep_date = _note_content_date(dep)
            if dep_date is not None and (gap := (dep_date - note_date).days) > drift_days:
                drifts.append((gap, dep.rel, dep_date.isoformat()))
        for _, dep_rel, dep_iso in sorted(drifts, key=lambda x: (-x[0], x[1]))[:max_deps_per_note]:
            hits.append((note.rel, note_date.isoformat(), dep_rel, dep_iso))
    return hits


def scan_unlinked_mentions(
    notes: Sequence[Note], lib: LibraryIndex, *, max_per_note: int = 10,
) -> List[Tuple[str, int, str, str]]:
    """Scan non-code prose for unlinked plain-text mentions of other living notes' slugs/names/aliases."""
    term_owners: Dict[str, Set[str]] = {}
    for rp, n in lib.notes_by_path.items():
        if n.rel == INDEX_NAME or n.is_stub or _is_superseded_or_archived(n):
            continue
        slug = n.path.stem
        cands: List[str] = [slug]
        nm = field_value(n, "name")
        if nm:
            cands.append(nm)
        cands.extend(value_items(field_value(n, "aliases")))
        for raw_t in cands:
            t = raw_t.strip()
            if not t:
                continue
            low = t.lower()
            if low in _MENTION_STOP_TERMS or low.isdigit():
                continue
            is_ascii = all(ord(ch) < 128 for ch in t)
            if is_ascii and len(t) < 4:
                continue
            if not is_ascii and len(t) < 3:
                continue
            term_owners.setdefault(low, set()).add(slug)

    unique_terms: Dict[str, str] = {term: next(iter(owners)) for term, owners in term_owners.items() if len(owners) == 1}
    if not unique_terms:
        return []

    patterns: List[str] = []
    for term in sorted(unique_terms, key=len, reverse=True):
        esc = re.escape(term)
        if all(ord(ch) < 128 for ch in term):
            patterns.append(rf"(?<![A-Za-z0-9_\-]){esc}(?![A-Za-z0-9_\-])")
        else:
            patterns.append(esc)
    rx = re.compile("|".join(patterns), re.IGNORECASE)

    hits: List[Tuple[str, int, str, str]] = []
    for note in notes:
        if note.rel == INDEX_NAME or note.is_stub or _is_superseded_or_archived(note):
            continue
        fm_offset = (len(note.fm_text.splitlines()) + 2) if note.fm_text is not None else 0
        linked_slugs: Set[str] = {note.path.stem.lower()}
        for target in iter_body_links(note):
            linked_slugs.add(target.lower())
            if (res := lib.resolve(target, note.path)) is not None:
                linked_slugs.add(res.stem.lower())
        seen_targets: Set[str] = set()
        note_count = 0
        for line_no, line in iter_non_fence_lines(note.body):
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            cleaned = _strip_mention_noise(line)
            for m in rx.finditer(cleaned):
                matched_text = m.group(0)
                target_slug = unique_terms.get(matched_text.lower())
                if not target_slug:
                    continue
                if target_slug.lower() in linked_slugs or target_slug in seen_targets:
                    continue
                seen_targets.add(target_slug)
                hits.append((note.rel, line_no + fm_offset, matched_text, target_slug))
                note_count += 1
                if note_count >= max_per_note:
                    break
            if note_count >= max_per_note:
                break
    return hits


@dataclass
class Report:
    mode: str
    scope: str
    living: List[Note] = field(default_factory=list)
    stubs: List[Note] = field(default_factory=list)
    field_errors: Dict[str, List[str]] = field(default_factory=dict)
    cred_hits: List[Tuple[str, int, str, str]] = field(default_factory=list)
    broken_links: List[Tuple[str, str]] = field(default_factory=list)
    stub_links: List[Tuple[str, str]] = field(default_factory=list)
    supersede_misses: List[Tuple[str, str, str]] = field(default_factory=list)
    low_confidence: List[str] = field(default_factory=list)
    conflict_count: int = 0
    big_files: List[Tuple[str, int]] = field(default_factory=list)
    misplaced_files: List[str] = field(default_factory=list)
    stale_notes: List[Tuple[str, str, int]] = field(default_factory=list)
    stale_after_hits: List[Tuple[str, str, str]] = field(default_factory=list)
    stale_verifications: List[Tuple[str, str, str]] = field(default_factory=list)
    stale_syntheses: List[Tuple[str, str, str, str]] = field(default_factory=list)
    unlinked_mentions: List[Tuple[str, int, str, str]] = field(default_factory=list)
    total_kb_bytes: int = 0
    index_bytes: int = 0
    strict_layout: bool = False
    strict_readd: bool = False
    strict_drift: bool = False
    mentions_checked: bool = False
    transient_hits: List[Tuple[str, int, str]] = field(default_factory=list)
    readd_hits: List[Tuple[str, str, float, str]] = field(default_factory=list)
    unreadable: List[Tuple[str, str]] = field(default_factory=list)
    index_failed: bool = False
    deep_checked: bool = False
    supersedes_checked: bool = False
    index_long_entries: List[Tuple[int, str, int]] = field(default_factory=list)

    def fail_files(self) -> Set[str]:
        failed: Set[str] = set(self.field_errors)
        failed.update(r for r, _, _, _ in self.cred_hits)
        failed.update(r for r, _ in self.broken_links)
        failed.update(r for r, _, _ in self.supersede_misses)
        failed.update(r for r, _ in self.unreadable)
        if self.strict_layout:
            failed.update(self.misplaced_files)
            if self.index_long_entries:
                failed.add(INDEX_NAME)
        if self.strict_readd:
            failed.update(r for r, _, _, _ in self.readd_hits)
        if self.strict_drift:
            failed.update(r for r, _, _, _ in self.stale_syntheses)
        return failed

    def has_fail(self) -> bool:
        return bool(self.fail_files()) or self.index_failed

    def living_fail(self) -> int:
        f = self.fail_files()
        return sum(1 for n in self.living if n.rel in f)

    def stub_fail(self) -> int:
        f = self.fail_files()
        return sum(1 for n in self.stubs if n.rel in f)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "scope": self.scope,
            "passed": not self.has_fail(),
            "living": len(self.living),
            "stubs": len(self.stubs),
            "fail_files": sorted(self.fail_files()),
            "field_errors": self.field_errors,
            "cred_hits": [{"rel": r, "line": ln, "kind": k, "snippet": s} for r, ln, k, s in self.cred_hits],
            "broken_links": [{"rel": r, "target": t} for r, t in self.broken_links],
            "stub_links": [{"rel": r, "target": t} for r, t in self.stub_links],
            "supersede_misses": [{"rel": r, "field": fn, "target": sl} for r, fn, sl in self.supersede_misses],
            "stale_notes": [{"rel": r, "valid_from": vf, "age_days": age} for r, vf, age in self.stale_notes],
            "stale_after_hits": [{"rel": r, "stale_after": sa, "reason": rs} for r, sa, rs in self.stale_after_hits],
            "stale_verifications": [{"rel": r, "verified_at": va, "reference_date": ref} for r, va, ref in self.stale_verifications],
            "stale_syntheses": [{"rel": r, "note_date": nd, "dep_rel": dr, "dep_date": dd} for r, nd, dr, dd in self.stale_syntheses],
            "unlinked_mentions": [{"rel": r, "line": ln, "term": tm, "target_slug": tg} for r, ln, tm, tg in self.unlinked_mentions],
            "mentions_checked": self.mentions_checked,
            "strict_drift": self.strict_drift,
            "counts": {
                "field_errors": len(self.field_errors),
                "cred_hits": len(self.cred_hits),
                "broken_links": len(self.broken_links),
                "stale_notes": len(self.stale_notes),
                "stale_after_hits": len(self.stale_after_hits),
                "stale_verifications": len(self.stale_verifications),
                "stale_syntheses": len(self.stale_syntheses),
                "unlinked_mentions": len(self.unlinked_mentions),
            },
        }


def build_report(
    args, root: Path, notes: List[Note], all_kb_paths: Optional[Sequence[Path]] = None,
    include_root_index: Optional[bool] = None, scope_override: Optional[str] = None,
) -> Report:
    root_res = root.resolve()
    single_file, target_files = getattr(args, "file", None), list(getattr(args, "files", None) or [])
    rs = resolve_cli_file(single_file, root) if (single_file and not target_files) else None
    if scope_override is not None:
        scope = scope_override
    elif target_files:
        scope = f"批量 {len(target_files) + (1 if single_file else 0)} 个文件"
    elif single_file:
        scope = f"单文件 {single_file}" + ("（索引，仅链接）" if rs and _is_root_index(rs, root) else "")
    else:
        scope = "全库"

    report = Report(
        mode=args.mode, scope=scope,
        living=[n for n in notes if not n.is_stub], stubs=[n for n in notes if n.is_stub],
        strict_layout=bool(getattr(args, "strict_layout", False)),
        strict_readd=bool(getattr(args, "strict_readd", False)),
        strict_drift=bool(getattr(args, "strict_drift", False)),
        mentions_checked=bool(getattr(args, "mentions", False)),
    )
    if args.mode == "disabled":
        return report

    transcript_dir = root_res / TRANSCRIPTS_SUBDIR
    t_index = TranscriptIndex(transcript_dir)
    if include_root_index is None:
        include_root_index = bool(rs and _is_root_index(rs, root)) if (single_file or target_files) else True

    index_path = root_res / INDEX_NAME
    index_note: Optional[Note] = None
    if include_root_index and index_path.is_file():
        try:
            index_note = load_note(index_path, root_res, root_res)
        except OSError:
            pass

    scan_notes = list(notes) + ([index_note] if index_note and not any(n.rel == INDEX_NAME for n in notes) else [])
    transcript_cache: Dict[str, str] = {}
    stale_days, today = getattr(args, "stale_days", 90), datetime.date.today()

    for note in report.living:
        errors = check_required_fields(note, t_index.names, transcript_index=t_index)
        if args.mode == "deep":
            errors.extend(check_consistency(note))
            errors.extend(check_quote_in_transcripts(note, transcript_dir, t_index.names, transcript_cache, t_index))
        if errors:
            report.field_errors[note.rel] = errors
        if field_value(note, "confidence").lower() == "low":
            report.low_confidence.append(note.rel)
        if "CONFLICT" in note.text:
            report.conflict_count += len(_CONFLICT_RE.findall(note.text))
        if not note.rel.startswith(("projects/", "lessons/", "meta/")):
            report.misplaced_files.append(note.rel)
        vf = field_value(note, "valid_from")
        if stale_days > 0 and vf and _DATE_RE.fullmatch(vf):
            try:
                if (age := (today - datetime.date.fromisoformat(vf)).days) > stale_days:
                    report.stale_notes.append((note.rel, vf, age))
            except ValueError:
                pass
        sa = field_value(note, "stale_after")
        if sa and not is_empty_value(sa):
            sad = _parse_date_strict(sa)
            if sad is None:
                report.stale_after_hits.append((note.rel, sa, "invalid-date-fail-closed"))
            elif sad < today:
                report.stale_after_hits.append((note.rel, sa, f"expired {(today - sad).days}d"))
        va = field_value(note, "verified_at")
        if va and not is_empty_value(va):
            vad = _parse_date_strict(va)
            ref_d = _note_content_date(note)
            if vad is None:
                report.stale_verifications.append((note.rel, va, "invalid-date"))
            elif ref_d is not None and vad < ref_d:
                report.stale_verifications.append((note.rel, va, ref_d.isoformat()))
        if dream_governance is not None:
            report.transient_hits.extend(
                (note.rel, ln, snip)
                for ln, snip in dream_governance.detect_transient_status_lines(field_value(note, "type"), note.body)
            )

    for note in scan_notes:
        report.cred_hits.extend((note.rel, ln, kind, snip) for ln, kind, snip in scan_credentials(note))
        if note.size > LARGE_FILE_LIMIT:
            report.big_files.append((note.rel, note.size))

    report.total_kb_bytes = sum(n.size for n in scan_notes)
    report.index_bytes = index_note.size if index_note is not None else 0
    if args.mode != "deep":
        return report

    report.deep_checked = report.supersedes_checked = True
    kb_paths = list(all_kb_paths) if all_kb_paths is not None else collect_markdown(root_res)
    lib = LibraryIndex(kb_paths, root_res, preloaded_notes={_fast_resolve(n.path, root_res): n for n in scan_notes})

    for note in scan_notes:
        for target in iter_body_links(note):
            resolved = lib.resolve(target, note.path)
            if resolved is None:
                report.broken_links.append((note.rel, target))
            elif lib.is_stub(resolved):
                report.stub_links.append((note.rel, target))

    for note in report.living:
        for fn in ("supersedes", "superseded-by"):
            raw = raw_field(note, fn)[0]
            if is_empty_value(raw):
                continue
            refs = extract_refs(raw)
            if not refs:
                report.supersede_misses.append((note.rel, fn, f"(无法解析: {raw!r})"))
            else:
                report.supersede_misses.extend((note.rel, fn, s) for s in refs if lib.resolve(s, note.path) is None)

    drift_days = int(getattr(args, "drift_days", 7))
    report.stale_syntheses = scan_stale_syntheses(report.living, lib, drift_days=drift_days)
    if report.mentions_checked:
        report.unlinked_mentions = scan_unlinked_mentions(report.living, lib)

    if dream_governance is not None and report.living:
        all_living = [n for rp, n in lib.notes_by_path.items() if rp != index_path and not n.is_stub]
        sup_rels, sup_paths = set(), set()
        for n in all_living:
            if field_value(n, "status").lower().startswith("superseded") or not is_empty_value(raw_field(n, "superseded-by")[0]):
                sup_rels.add(n.rel)
            if not is_empty_value(raw_sp := raw_field(n, "supersedes")[0]):
                sup_paths.update(t for s in extract_refs(raw_sp) if (t := lib.resolve(s, n.path)) is not None)
        sup_notes = [n for n in all_living if n.rel in sup_rels or _fast_resolve(n.path, root_res) in sup_paths]
        sup_rel_set = {n.rel for n in sup_notes}
        report.readd_hits = dream_governance.find_zombie_readd_hits(
            [n for n in report.living if n.rel not in sup_rel_set],
            sup_notes, transcript_dir, salvage_candidates=dream_governance.load_salvage_candidates(root_res),
        )

    if index_note is not None:
        report.index_failed = any(rel == index_note.rel for rel, _ in report.broken_links)
        if report.strict_layout:
            report.index_long_entries = check_index_entry_lengths(index_note)
    return report


def validate_batch(
    root: Path, files: Optional[Sequence[Union[Path, str]]] = None, *,
    mode: str = "lightweight", strict_layout: bool = False, strict_readd: bool = False,
    strict_drift: bool = False, stale_days: int = 90, drift_days: int = 7, mentions: bool = False,
) -> Report:
    """共享单次 LibraryIndex 与 TranscriptIndex 批量校验（供 dream_run.py 进程内调用）。"""
    root_path = Path(root).expanduser().resolve()
    all_paths = collect_markdown(root_path)
    idx_resolved = root_path / INDEX_NAME

    include_root_index, target_paths = False, []
    if files is None:
        include_root_index = True
        target_paths = [p for p in all_paths if p != idx_resolved]
        scope_override = "全库"
    else:
        seen: Set[Path] = set()
        for raw in files:
            p = resolve_cli_file(str(raw), root_path)
            if p is None:
                raise FileNotFoundError(f"找不到文件: {raw}")
            if p.suffix.lower() != ".md":
                raise ValueError(f"只接受 .md 文件: {p}")
            if p not in seen:
                seen.add(p)
                if p == idx_resolved:
                    include_root_index = True
                else:
                    target_paths.append(p)
        scope_override = (
            f"单文件 {files[0]}" + ("（索引，仅链接）" if include_root_index and not target_paths else "")
            if len(files) == 1 else f"批量 {len(seen)} 个文件"
        )

    notes, read_errors = [], []
    for path in target_paths:
        try:
            notes.append(load_note(path, root_path, root_resolved=root_path))
        except OSError as exc:
            try:
                rel = _fast_resolve(path, root_path).relative_to(root_path).as_posix()
            except ValueError:
                rel = path.as_posix()
            read_errors.append((rel, str(exc)))
    ns = argparse.Namespace(
        mode=mode, file=None, files=None,
        strict_layout=strict_layout, strict_readd=strict_readd, strict_drift=strict_drift,
        stale_days=stale_days, drift_days=drift_days, mentions=mentions,
    )
    report = build_report(ns, root_path, notes, all_kb_paths=all_paths, include_root_index=include_root_index, scope_override=scope_override)
    report.unreadable = read_errors
    return report


def graph_health_summary(root: Path, *, include_mentions: bool = True, drift_days: int = 7) -> Dict[str, Any]:
    """Fast read-only graph lint summary (drift, stale_after, verified_at, unlinked mentions)."""
    root_path = Path(root).expanduser().resolve()
    all_paths = collect_markdown(root_path)
    idx_resolved = root_path / INDEX_NAME
    notes: List[Note] = []
    for p in all_paths:
        if p == idx_resolved:
            continue
        try:
            notes.append(load_note(p, root_path, root_resolved=root_path))
        except OSError:
            continue
    living = [n for n in notes if not n.is_stub]
    today = datetime.date.today()
    stale_after_hits: List[Dict[str, str]] = []
    stale_verifications: List[Dict[str, str]] = []
    for n in living:
        sa = field_value(n, "stale_after")
        if sa and not is_empty_value(sa):
            sad = _parse_date_strict(sa)
            if sad is None:
                stale_after_hits.append({"rel": n.rel, "stale_after": sa, "reason": "invalid-date-fail-closed"})
            elif sad < today:
                stale_after_hits.append({"rel": n.rel, "stale_after": sa, "reason": f"expired {(today - sad).days}d"})
        va = field_value(n, "verified_at")
        if va and not is_empty_value(va):
            vad = _parse_date_strict(va)
            ref_d = _note_content_date(n)
            if vad is None:
                stale_verifications.append({"rel": n.rel, "verified_at": va, "reference_date": "invalid-date"})
            elif ref_d is not None and vad < ref_d:
                stale_verifications.append({"rel": n.rel, "verified_at": va, "reference_date": ref_d.isoformat()})
    lib = LibraryIndex(all_paths, root_path, preloaded_notes={_fast_resolve(n.path, root_path): n for n in notes})
    synth = scan_stale_syntheses(living, lib, drift_days=drift_days)
    mentions = scan_unlinked_mentions(living, lib) if include_mentions else []
    return {
        "stale_syntheses_count": len(synth),
        "stale_verifications_count": len(stale_verifications),
        "stale_after_count": len(stale_after_hits),
        "unlinked_mentions_count": len(mentions),
        "stale_syntheses": [{"rel": r, "note_date": nd, "dep_rel": dr, "dep_date": dd} for r, nd, dr, dd in synth[:8]],
        "stale_verifications": stale_verifications[:8],
        "stale_after_hits": stale_after_hits[:8],
        "unlinked_mentions": [{"rel": r, "line": ln, "term": tm, "target_slug": tg} for r, ln, tm, tg in mentions[:10]],
    }


def _print_section(header: str, lines: Sequence[str], always: bool = False) -> None:
    if always or lines:
        print(header)
        for line in lines:
            print(f"  - {line}")


def print_report(report: Report, audit: bool) -> None:
    print(f"=== 知识库校验 ===\n模式: {report.mode} | 范围: {report.scope}")
    if report.mode == "disabled":
        print("跳过全部检查（disabled）\n=== 结论: PASS (disabled) ===")
        return
    print(f"存活 {len(report.living)} 篇 / 存根 {len(report.stubs)} 个")
    _print_section(f"[FAIL] {len(report.field_errors)} 篇缺字段或字段非法:", [f"{r}: {'; '.join(report.field_errors[r])}" for r in sorted(report.field_errors)])
    _print_section(f"[FAIL] {len(report.cred_hits)} 处疑似凭证:", [f"{r}:{ln} [{k}] {s}" for r, ln, k, s in report.cred_hits])
    _print_section(f"[FAIL] {len(report.supersede_misses)} 处 supersedes/superseded-by 引用不存在:", [f"{r}: {fn} -> {sl}" for r, fn, sl in report.supersede_misses])
    _print_section(f"[FAIL] {len(report.broken_links)} 处断链:", [f"{r}: [[{t}]]" for r, t in report.broken_links])
    if report.strict_layout:
        _print_section(
            f"[FAIL] {len(report.index_long_entries)} 条 _index.md 条目超 {INDEX_ENTRY_MAX_BYTES} 字节（索引是指针卡，只写是什么+何时读）:",
            [f"{INDEX_NAME}:{ln} [[{e.split(']]', 1)[0].lstrip('[')}]] ({sz} 字节)" for ln, e, sz in report.index_long_entries],
        )
    _print_section(f"[FAIL] {len(report.unreadable)} 个文件无法读取:", [f"{r}: {err}" for r, err in report.unreadable])
    _print_section(f"[WARN] {len(report.low_confidence)} 篇 confidence: low（需人工复查）:", sorted(report.low_confidence), always=True)
    print(f"[WARN] {report.conflict_count} 处 CONFLICT 标记")
    _print_section(f"[WARN] {len(report.big_files)} 个文件超 80KB:", [f"{r} ({sz / 1024:.1f} KB)" for r, sz in sorted(report.big_files)], always=True)
    _print_section(f"[{'FAIL' if report.strict_layout else 'WARN'}] {len(report.misplaced_files)} 篇未归入 projects/<项目>/、lessons/ 或 meta/:", sorted(report.misplaced_files))
    _print_section(f"[WARN] {len(report.stale_notes)} 篇陈旧笔记待复核:", [f"{r} (valid_from={vf}, {age} 天前)" for r, vf, age in sorted(report.stale_notes, key=lambda x: x[2], reverse=True)[:15]])
    _print_section(f"[WARN] {len(report.stale_after_hits)} 篇 stale_after 已过期或非法（fail-closed）:", [f"{r} (stale_after={sa}: {rs})" for r, sa, rs in report.stale_after_hits[:15]])
    _print_section(f"[WARN] {len(report.stale_verifications)} 篇 verified_at 晚于最近更新（核验已过期）:", [f"{r} (verified_at={va} < {ref})" for r, va, ref in report.stale_verifications[:15]])
    _print_section(f"[{'FAIL' if report.strict_drift else 'WARN'}] {len(report.stale_syntheses)} 处综合笔记漂移（上游依赖笔记更新）:", [f"{r} ({nd}) <- {dr} ({dd})" for r, nd, dr, dd in report.stale_syntheses[:20]])
    if report.mentions_checked:
        _print_section(f"[INFO] {len(report.unlinked_mentions)} 处未链接实体提及（建议补 [[wikilink]]）:", [f"{r}:{ln} {tm!r} -> [[{tg}]]" for r, ln, tm, tg in report.unlinked_mentions[:25]])
    _print_section(f"[WARN] {len(report.transient_hits)} 处疑似瞬态进度噪声:", [f"{r}:{ln} {s}" for r, ln, s in report.transient_hits[:20]])
    _print_section(f"[{'FAIL' if report.strict_readd else 'WARN'}] {len(report.readd_hits)} 处疑似僵尸复生（重复已废弃/已移除断言）:", [f"{r} ~= {o} (sim={sim:.2f}): {s}" for r, o, sim, s in report.readd_hits])
    idx_kb = f"（_index.md {report.index_bytes / 1024:.1f} KB）" if report.index_bytes else ""
    print(f"库体积: 总计 {report.total_kb_bytes / 1024:.1f} KB{idx_kb}")
    print(f"断链: {len(report.broken_links)}" if report.deep_checked else "断链: 未检查（lightweight）")
    print(f"指向存根: {len(report.stub_links)} 处（可解析，已区分）" if report.deep_checked else "指向存根: 未检查（lightweight）")
    print(f"凭证: {len(report.cred_hits)}")
    print(f"引用完整性: {len(report.supersede_misses)} 处缺失" if report.supersedes_checked else "引用完整性: 未检查（lightweight）")
    if report.deep_checked:
        print(f"图谱漂移: {len(report.stale_syntheses)} 处 | 核验过期: {len(report.stale_verifications)} 处 | stale_after: {len(report.stale_after_hits)} 处" + (f" | 未链接提及: {len(report.unlinked_mentions)} 处" if report.mentions_checked else ""))
    print(f"文件结果: 存活 PASS {len(report.living) - report.living_fail()} / FAIL {report.living_fail()}; 存根 PASS {len(report.stubs) - report.stub_fail()} / FAIL {report.stub_fail()}")
    if report.index_failed or INDEX_NAME in report.fail_files():
        print(f"索引: {INDEX_NAME} FAIL")
    print(f"=== 结论: {'FAIL' if report.has_fail() else 'PASS'}{'（audit，rc=0）' if audit else ''} ===")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="知识库硬闸门校验器（只读）。")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="校验；有 FAIL 返回 rc=1（默认）")
    action.add_argument("--audit", action="store_true", help="只读报告；永远返回 rc=0")
    parser.add_argument("--file", metavar="X", help="只校验指定单文件（相对库根或绝对路径）")
    parser.add_argument("--files", nargs="+", metavar="X", help="批量校验多个指定文件（共享单次索引构建）")
    parser.add_argument("--mode", choices=MODES, default="lightweight", help="lightweight / deep / disabled")
    parser.add_argument("--strict-layout", action="store_true", help="目录散落与索引超长条目判 FAIL")
    parser.add_argument("--strict-readd", action="store_true", help="deep 反僵尸复生命中判 FAIL")
    parser.add_argument("--strict-drift", action="store_true", help="deep 综合笔记漂移命中判 FAIL")
    parser.add_argument("--mentions", action="store_true", help="deep 模式扫描未加 [[wikilink]] 的正文实体提及")
    parser.add_argument("--drift-days", type=int, default=7, help="综合笔记漂移天数阈值（默认 7）")
    parser.add_argument("--stale-days", type=int, default=90, help="陈旧天数阈值（0=关闭）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON 报告")
    parser.add_argument("--root", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def resolve_cli_file(arg: str, root: Path) -> Optional[Path]:
    for cand in (Path(arg).expanduser(), (root / arg).expanduser()):
        if cand.is_file():
            return cand.resolve()
    return None


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    audit = bool(args.audit)
    root = Path(args.root).expanduser().resolve() if args.root else DEFAULT_ROOT
    if not root.is_dir() or not collect_markdown(root):
        msg = f"库根目录不存在或不是目录: {root}" if not root.is_dir() else f"库内没有 Markdown 文件: {root}"
        print(f"错误: {msg}", file=sys.stderr)
        return 2
    target_args = ([args.file] if args.file else []) + list(args.files or [])
    try:
        report = validate_batch(
            root, files=target_args or None, mode=args.mode,
            strict_layout=bool(args.strict_layout), strict_readd=bool(args.strict_readd),
            strict_drift=bool(args.strict_drift), stale_days=args.stale_days,
            drift_days=args.drift_days, mentions=bool(args.mentions),
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print_report(report, audit)
    return 0 if audit else (1 if report.has_fail() else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
