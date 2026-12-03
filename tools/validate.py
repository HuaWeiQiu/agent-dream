#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库硬闸门校验器（dream 流水线 organizer 之后调用）。

设计依据（已调研的成熟方案）：
  - Cognee memory provenance 三档模式：lightweight / deep / disabled
  - Graphiti 双时间：valid_at / invalid_at / expired_at
  本库落地为 frontmatter 五字段：
     source_document / source_quote / valid_from / confidence / supersedes
  （superseded-by 是反向引用，同样校验）

用法：
  python3 validate.py --check                  # 全库校验，有 FAIL -> rc=1
  python3 validate.py --check --file X         # 只校验单文件
  python3 validate.py --audit                  # 只读报告，永远 rc=0
  python3 validate.py --check --mode deep      # 深档：链接/引用/一致性
  python3 validate.py --check --mode disabled  # 关档：什么都不查，直接过

三档模式：
  lightweight（默认）  只查必填字段 + 凭证
  deep                lightweight + 链接完整性 + supersedes 完整性 + 一致性
  disabled            什么都不查

退出码：
  --check   有 FAIL -> 1；只有 WARN 或全过 -> 0
  --audit   永远 0（报告模式，不作为 gate）
  调用错误（根目录/文件不存在等）-> 2

硬性约束：本脚本只读，绝不写库内任何文件。
"""

from __future__ import annotations

import argparse
import datetime
import math
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 脚本位于 <knowledge>/.dream/validate.py，库根 = 上一级。
# 用 __file__ 推导而不是 cwd：dream 流水线可能从任意目录调用它。
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from dream_yaml import _line_indent, _starts_unclosed_quote  # noqa: E402
try:
    import dream_governance
except ImportError:
    dream_governance = None  # type: ignore[assignment]
_LINK_ROOT = Path(os.path.abspath(__file__)).parent.parent
DEFAULT_ROOT = _LINK_ROOT if (_LINK_ROOT / "projects").is_dir() else SCRIPT_DIR.parent
# 防呆:validate.py 同时活在两个身份(agent-dream 仓库的工具 / 知识库 .dream 的闸门)。
# 当从仓库侧调用且旁边没有知识库结构(projects/ 目录)时,回退到 KB_DIR 或约定路径,
# 避免把仓库自己的 README/prompts 当知识文件扫出 3 个假 FAIL(2026-11-18 实证)。
if not (DEFAULT_ROOT / "projects").is_dir():
    _kb = os.environ.get("KB_DIR")
    if _kb and (Path(_kb) / "projects").is_dir():
        DEFAULT_ROOT = Path(_kb)
    elif (Path.home() / "knowledge" / "projects").is_dir():
        DEFAULT_ROOT = Path.home() / "knowledge"
    elif (Path.home() / "Documents" / "Alma" / "knowledge" / "projects").is_dir():
        DEFAULT_ROOT = Path.home() / "Documents" / "Alma" / "knowledge"
TRANSCRIPTS_SUBDIR = Path(".dream") / "transcripts"

REQUIRED_FIELDS = ("source_document", "source_quote", "valid_from", "confidence")
CONFIDENCE_VALUES = ("high", "medium", "low")

# 这条原文标记表示"没有直接引文，是分析推断"。
# 与 confidence 必须联动：既然承认没原文，就不能标 high/medium。
NO_QUOTE_MARKER = "无直接原文,系综合推断"

# 超过 80KB 的文件提示人工复查（单篇知识通常读不完，可能是该拆/该压缩）。
LARGE_FILE_LIMIT = 80 * 1024

# 只读 Markdown；_index.md 是入口目录，不是知识笔记，不参与必填字段校验，
# 但 deep 模式下仍检查它的链接（它是全库最容易断链的地方）。
INDEX_NAME = "_index.md"

# _index.md 索引条目长度硬顶：索引是"指针卡"，新 agent 开工先读它。
# 条目 = 从行首 `[[` 起到行尾整条（含 [[slug]] 与描述）。按 UTF-8 字节计
# （中文一字算约 3 字节），≤200 字节必然 ≤200 字符，是更严的一侧口径。
# 触发条件：--mode deep + --strict-layout（与 always_on 流水线一致）。
INDEX_ENTRY_MAX_BYTES = 200
INDEX_ENTRY_RE = re.compile(r"^\s*-\s*(\[\[[^\]]*\]\].*)$")

MODES = ("lightweight", "deep", "disabled")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Note:
    """一篇 Markdown 笔记的只读快照。"""

    path: Path
    rel: str                 # 相对库根的 POSIX 路径，报告用
    text: str                # 全文（含 frontmatter）
    fm_text: Optional[str]   # frontmatter 内部文本；None = 没有 frontmatter
    body: str                # frontmatter 之后的正文
    fields: Dict[str, str] = field(default_factory=dict)   # 顶层字段
    meta: Dict[str, str] = field(default_factory=dict)     # metadata: 下的字段
    is_stub: bool = False
    size: int = 0


# ---------------------------------------------------------------------------
# frontmatter 解析（纯标准库，不用 PyYAML）
# ---------------------------------------------------------------------------

# YAML 顶层键：ASCII 标识符，允许 _ . -；值可为空。
FM_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-]*)\s*:\s*(.*)$")
BLOCK_SCALAR_MARKS = {"|", ">", "|-", ">-", "|+", ">+"}
BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:\s+#.*)?$")


def is_block_scalar(val: str) -> bool:
    return val in BLOCK_SCALAR_MARKS or bool(BLOCK_SCALAR_RE.match(val))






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
    """仅当首字符引号确实在最末字符才首次闭合时，剥离整行外层引号并还原 YAML 引号转义（`\"`/`\\` 与 `''`）。"""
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


def norm_key(key: str) -> str:
    """字段名归一化：大小写不敏感，下划线与连字符等价。

    为什么：同一个人可能写 source_document，另一个人写 source-document；
    硬闸门不该因为连接符风格不同而误杀。
    """
    return key.strip().lower().replace("_", "-")


def split_frontmatter(text: str) -> Tuple[Optional[str], str]:
    """切出 frontmatter 与正文。

    只认文件首行的 `---` 与后续独立一行的 `---` / `...`。
    不用正则 `.*?`：正文里出现 `---` 分隔线时，正则会切错。
    未闭合的 frontmatter 视为"没有 frontmatter"，交给必填字段检查报错。
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    return None, text


def parse_frontmatter(fm_text: Optional[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """解析本库实际出现的 frontmatter 子集。

    不追求完整 YAML，只覆盖这些真实形态：
      1. 顶层 `key: value`
      2. `metadata:` 下的缩进键值块
      3. `metadata: project: x; status: current` 这种单行分号写法
      4. 列表：`key: [a, b]` / `key: [[a]],[[b]]` / 缩进 `- item`
      5. 多行折行值（description 常见）与 `|` 块标量
    为什么不引 PyYAML：硬性要求纯标准库；而本库的 YAML 是手写的，
    用宽容的行解析比"严格 YAML 解析失败就报错"更适合当闸门。
    """
    fields: Dict[str, str] = {}
    meta: Dict[str, str] = {}
    if not fm_text:
        return fields, meta

    # current = ("top"|"meta", key)，表示后续缩进行该挂到哪个键上。
    current: Optional[Tuple[str, str]] = None
    block_scalar_key_indent: Optional[int] = None
    quoted_delim: Optional[str] = None
    meta_child_indent: Optional[int] = None

    for raw in fm_text.splitlines():
        if not raw.strip():
            continue

        stripped = raw.strip()
        indent = _line_indent(raw)

        # ---- 多行引号字符串续行：未闭合引号内绝不解析新字段 ----
        if quoted_delim is not None and current is not None:
            scope, key = current
            target = meta if scope == "meta" else fields
            existing = target.get(key, "")
            target[key] = f"{existing} {stripped}".strip() if existing else stripped
            if _closes_quote(stripped, quoted_delim):
                quoted_delim = None
            continue

        # ---- 块标量（| / >）多行续行：缩进严格大于键缩进时，绝不当作新字段 ----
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

        # YAML 1.2 仅允许 ASCII 空格作映射键缩进，阻断 Tab 与非 ASCII 空白（\u00a0/\u3000）
        lead = raw[:len(raw) - len(raw.lstrip())]
        m = None if any(c != " " for c in lead) else FM_KEY_RE.match(stripped)

        # ---- 顶层键 ----
        if indent == 0 and m:
            key = norm_key(m.group(1))
            val = m.group(2).strip()
            is_bs = is_block_scalar(val)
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
                        meta[norm_key(sub.group(1))] = sub.group(2).strip()
            continue

        if current is None:
            continue

        scope, key = current
        target = meta if scope == "meta" else fields

        # ---- metadata: 空值后的第一个缩进子键 ----
        if (
            indent > 0
            and m
            and scope == "top"
            and key == "metadata"
            and not fields.get("metadata", "")
        ):
            mk = norm_key(m.group(1))
            mv = m.group(2).strip()
            is_bs = is_block_scalar(mv)
            meta[mk] = "" if is_bs else mv
            current = ("meta", mk)
            meta_child_indent = indent
            block_scalar_key_indent = indent if is_bs else None
            quoted_delim = None if is_bs else _starts_unclosed_quote(mv)
            continue

        # ---- metadata 块内的后续同级缩进键 ----
        if (
            indent > 0
            and m
            and scope == "meta"
            and (meta_child_indent is None or indent == meta_child_indent)
        ):
            mk = norm_key(m.group(1))
            mv = m.group(2).strip()
            is_bs = is_block_scalar(mv)
            meta[mk] = "" if is_bs else mv
            current = ("meta", mk)
            block_scalar_key_indent = indent if is_bs else None
            quoted_delim = None if is_bs else _starts_unclosed_quote(mv)
            continue

        # ---- 缩进列表项 ----
        if stripped.startswith("- "):
            item = stripped[2:].strip()
            if item:
                existing = target.get(key, "")
                target[key] = f"{existing}, {item}" if existing else item
            continue

        # ---- 折行续值 ----
        continued = stripped
        existing = target.get(key, "")
        target[key] = f"{existing} {continued}".strip() if existing else continued

    # 清掉 `|` / `>` 这类块标量记号本身
    for mapping in (fields, meta):
        for k, v in list(mapping.items()):
            if is_block_scalar(v.strip()):
                mapping[k] = ""
    return fields, meta


def clean_scalar(value: Optional[str]) -> str:
    """去掉 YAML 引号与首尾空白；空值返回空串。"""
    if value is None:
        return ""
    v = value.strip()
    if is_block_scalar(v):
        return ""
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1].strip()
    return v


# 显式写成空集合/空值的常见写法。它们不算"有值"，避免 `source_document: []`
# 或 `supersedes: []` 被当成合法内容混过去。
EMPTY_VALUE_MARKERS = {"", "[]", "[ ]", "null", "none", "~", "-", "无", "无。"}


def is_empty_value(raw: Optional[str]) -> bool:
    if raw is None:
        return True
    return clean_scalar(raw).strip().lower() in EMPTY_VALUE_MARKERS


def raw_field(note: Note, name: str) -> Tuple[Optional[str], Optional[str]]:
    """取字段原始值，返回 (value, 来源)。None 表示字段完全没写。

    先在顶层找，再在 metadata: 块里找。为什么两处都认：
    本库既有顶层字段风格，也有 `metadata:` 嵌套风格，迁移期两种并存。
    """
    key = norm_key(name)
    if key in note.fields:
        return note.fields[key], "frontmatter"
    if key in note.meta:
        return note.meta[key], "metadata"
    return None, None


def field_value(note: Note, name: str) -> str:
    raw, _ = raw_field(note, name)
    return clean_scalar(raw)


def value_items(raw: Optional[str]) -> List[str]:
    """把字段值拆成条目列表。

    支持三种真实写法：
      source_document: a.md, b.md
      source_document: [a.md, b.md]
      source_document:
        - a.md
        - b.md
    """
    if is_empty_value(raw):
        return []
    v = clean_scalar(raw)
    if v.startswith("[") and v.endswith("]") and "[[" not in v:
        v = v[1:-1]
    return [clean_scalar(part) for part in re.split(r"[,\n]", v) if clean_scalar(part)]


def normalize_slug(raw: str) -> str:
    """把 `[[a|显示名#锚点]]` 归一成 `a`。"""
    s = clean_scalar(raw).strip()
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


def extract_refs(raw: Optional[str]) -> List[str]:
    """从 supersedes / superseded-by 值里抽 slug。

    兼容 `[[a]],[[b]]`、`[a, b]`、YAML 列表与纯逗号串。
    先把 `[[...]]` 挖出来，再把剩余部分按逗号拆，保证两种混写都能收全。
    """
    if is_empty_value(raw):
        return []
    v = clean_scalar(raw)
    refs: List[str] = []

    def take(match: re.Match) -> str:
        refs.append(match.group(1))
        return ""

    rest = re.sub(r"\[\[([^\]]+)\]\]", take, v)
    for part in re.split(r"[,\n]", rest):
        part = clean_scalar(part).strip("[]")
        if part:
            refs.append(part)

    out: List[str] = []
    for ref in refs:
        slug = normalize_slug(ref)
        if slug and slug not in out:
            out.append(slug)
    return out


# ---------------------------------------------------------------------------
# 笔记加载
# ---------------------------------------------------------------------------

def is_stub_body(body: str) -> bool:
    """判断 MOVED TO 存根。

    只认正文第一条非空行以 `MOVED TO` 开头。为什么要卡第一行：
    _index.md 的说明文字里也会出现 "MOVED TO 存根" 这个词，若全文搜索
    会把入口目录误判成存根。本库存根格式统一，这个判据足够且不会误伤。
    """
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        return s.upper().startswith("MOVED TO")
    return False


def load_note(path: Path, root: Path) -> Note:
    """只读加载一篇笔记；读取失败由调用方转成 FAIL。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    fm_text, body = split_frontmatter(text)
    fields, meta = parse_frontmatter(fm_text)
    try:
        size = path.stat().st_size
    except OSError:
        size = len(text.encode("utf-8", errors="replace"))
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()
    return Note(
        path=path,
        rel=rel,
        text=text,
        fm_text=fm_text,
        body=body,
        fields=fields,
        meta=meta,
        is_stub=is_stub_body(body),
        size=size,
    )


def collect_markdown(root: Path) -> List[Path]:
    """收集库内所有 Markdown，排除隐藏目录。

    为什么排除隐藏目录：.dream/transcripts 是原始会话导出（可能含真实
    凭证），不是知识笔记；扫描它会制造大量假阳性，也不该拿它做字段校验。
    其他隐藏目录（.git/.obsidian 等）同理。
    """
    result: List[Path] = []
    for path in root.rglob("*.md"):
        rel_parts = path.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts[:-1]):
            continue
        result.append(path)
    return sorted(result)


# ---------------------------------------------------------------------------
# 库索引 / 链接解析
# ---------------------------------------------------------------------------

class LibraryIndex:
    """slug -> 文件 的解析索引，含别名（name/permalink 末段）。"""

    def __init__(self, paths: Sequence[Path], root: Path):
        self.root = root
        self.stems: Dict[str, List[Path]] = {}
        self.aliases: Dict[str, List[Path]] = {}
        self.stub_paths: Set[Path] = set()
        for path in paths:
            try:
                note = load_note(path, root)
            except OSError:
                continue
            resolved = path.resolve()
            self.stems.setdefault(path.stem, []).append(resolved)
            if note.is_stub:
                self.stub_paths.add(resolved)
            for alias in (
                field_value(note, "name"),
                field_value(note, "title"),
            ):
                if alias:
                    self.aliases.setdefault(normalize_slug(alias), []).append(resolved)
            permalink = field_value(note, "permalink")
            if permalink:
                last = permalink.rstrip("/").split("/")[-1]
                if last:
                    self.aliases.setdefault(normalize_slug(last), []).append(resolved)

    # -- 解析 ------------------------------------------------------------

    def _existing(self, candidate: Path) -> Optional[Path]:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            pass
        return None

    def resolve(self, target: str, source: Path) -> Optional[Path]:
        """把 [[target]] 解析成库内文件；找不到返回 None。

        解析顺序：显式路径 -> 相对源文件路径 -> 全局 slug -> 别名。
        为什么要相对源文件：Markdown 笔记常用 `[[../other]]` 这类写法。
        """
        t = normalize_slug(target)
        if not t:
            return None

        variants: List[Path] = []
        if t.endswith(".md"):
            variants.append(self.root / t)
            variants.append(source.parent / t)
            t = t[:-3]
        else:
            variants.append(self.root / f"{t}.md")
            variants.append(source.parent / f"{t}.md")
            variants.append(self.root / t)

        # 兼容 basic-memory 风格的 kb/ 前缀
        if t.startswith("kb/"):
            stripped = t[3:]
            variants.append(self.root / f"{stripped}.md")

        for candidate in variants:
            hit = self._existing(candidate)
            if hit:
                return hit

        for table in (self.stems, self.aliases):
            hits = table.get(t)
            if hits:
                # 同名多文件时取排序第一份；本库当前无重名，保留确定性即可。
                return sorted(hits)[0]
        return None

    def is_stub(self, path: Path) -> bool:
        return path.resolve() in self.stub_paths


# ---------------------------------------------------------------------------
# 必填字段 / 一致性 / 凭证
# ---------------------------------------------------------------------------

def normalize_quote(value: str) -> str:
    """归一化原文标记，容忍中英文逗号、空格与句末标点差异。"""
    v = clean_scalar(value)
    # 显式写 Unicode 码点：全角逗号、全角分号与 ASCII 分号都归一成 ASCII 逗号。
    # 之前这里误写成了 ASCII 逗号替换 ASCII 逗号，等于没替换。
    v = v.replace("，", ",").replace("；", ",").replace(";", ",")
    v = re.sub(r"\s+", "", v)
    return v.strip("。.")


def check_required_fields(note: Note, transcript_names: Sequence[str]) -> List[str]:
    """校验四项必填字段；返回错误消息列表（空 = 通过）。

    source_document 必须指向真实 transcript：这是防"凭记忆写"的核心。
    只检查"非空"不够——模型完全可能编一个不存在的文件名。
    """
    errors: List[str] = []
    missing: List[str] = []
    empty: List[str] = []

    for name in REQUIRED_FIELDS:
        raw, _ = raw_field(note, name)
        if raw is None:
            missing.append(name)
        elif is_empty_value(raw):
            empty.append(name)

    if missing:
        errors.append("缺 " + "、".join(missing))
    if empty:
        errors.append("为空: " + "、".join(empty))

    # ---- valid_from 格式 ----
    valid_from = field_value(note, "valid_from")
    if valid_from:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", valid_from):
            errors.append(f"valid_from 格式非法（要求 YYYY-MM-DD）: {valid_from!r}")
        else:
            try:
                datetime.date.fromisoformat(valid_from)
            except ValueError:
                errors.append(f"valid_from 不是合法日期: {valid_from!r}")

    # ---- confidence 枚举 ----
    confidence = field_value(note, "confidence")
    if confidence and confidence.lower() not in CONFIDENCE_VALUES:
        errors.append(
            f"confidence 非法（要求 high/medium/low）: {confidence!r}"
        )

    # ---- source_document 指向真实 transcript ----
    source_doc = field_value(note, "source_document")
    if source_doc and not is_empty_value(source_doc):
        bad = missing_source_documents(source_doc, transcript_names)
        if bad:
            errors.append(
                "source_document 在 .dream/transcripts/ 下不存在: "
                + "、".join(f"{x!r}" for x in bad)
            )

    return errors


FILENAME_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)


def contains_filename(text: str, name: str) -> bool:
    """name 是否作为完整文件名出现在 text 里（前后不能是文件名字符）。

    为什么不用裸 `name in text`：`foo.md.bak` 会因子串 `foo.md` 被判通过。
    加边界后，`foo.md:10-20`、`.dream/transcripts/foo.md (part 1/3)` 仍通过。
    """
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


def resolve_source_documents(value: str, transcript_names: Sequence[str]) -> Tuple[List[str], List[str]]:
    """把 source_document 解析为 (命中的真实 transcript 文件名列表, 缺失条目列表)。

    匹配策略按从严到宽：
      1. 值中直接出现某个真实文件名（能容忍 `foo.md:120-140`、
         `.dream/transcripts/foo.md (part 1/3)` 这类附带信息）
      2. 值里能抠出一个带扩展名的文件名，且该文件名真实存在
      3. 值是不带扩展名的 stem，且某个真实文件名以 `stem.` 开头
    注意文件名区分大小写：macOS 默认不区分，但知识库要能跨平台，
    这里按精确名匹配，宁可报错让人看一眼。
    """
    if not transcript_names:
        items = value_items(value)
        return [], items or ["(transcripts 目录为空或不存在，无法验证)"]

    names = sorted(transcript_names, key=len, reverse=True)
    matched: List[str] = []
    bad: List[str] = []

    for item in value_items(value):
        text = item.strip().strip("`'\"")
        if not text:
            continue

        # 1) 真实文件名作为完整文件名出现
        hits = [name for name in names if contains_filename(text, name)]
        if hits:
            for h in hits:
                if h not in matched:
                    matched.append(h)
            continue

        # 2) 从文本中抠出候选文件名
        guesses = re.findall(
            r"[A-Za-z0-9][A-Za-z0-9._\-]*\.(?:md|txt|jsonl|log)", text
        )
        guess_hits = [g for g in guesses if contains_filename(text, g) and g in names]
        if guess_hits:
            for h in guess_hits:
                if h not in matched:
                    matched.append(h)
            continue

        # 3) 允许只写 stem（无扩展名）
        tail = text.replace("\\", "/").split("/")[-1].strip().strip("`'\"")
        stem_hits = [name for name in names if name == tail or name.startswith(tail + ".")]
        if stem_hits:
            for h in stem_hits:
                if h not in matched:
                    matched.append(h)
            continue

        bad.append(text)

    return matched, bad


def missing_source_documents(value: str, transcript_names: Sequence[str]) -> List[str]:
    """返回 value 里无法对应到真实 transcript 的条目。"""
    _, bad = resolve_source_documents(value, transcript_names)
    return bad


def normalize_for_quote_match(text: str) -> str:
    """归一化文本以便核对 source_quote 是否真实出自 transcript。

    折行空白压成单空格、忽略 ASCII 大小写，但保留所有字面内容，
    防止把换行/多空格当成假引用，同时能抓出编造/改写的引文。
    """
    return re.sub(r"\s+", " ", text).strip().casefold()


def check_quote_in_transcripts(
    note: Note,
    transcript_dir: Path,
    transcript_names: Sequence[str],
    transcript_cache: Dict[str, str],
) -> List[str]:
    """deep 档原文核验：逐字回查 source_quote 是否真实出现在源 transcript 中。

    跳过以下合法例外：
      - source_quote 为空或已标 `无直接原文,系综合推断`（由 check_consistency 校验 confidence=low）
      - source_quote 含脱敏标记（如 `***` / `REDACTED` / `已脱敏`，脱敏串不会与原文逐字相等）
      - source_document 本身缺失（已由 check_required_fields 报错，不重复报）
    支持用 `...` / `……` 省略中间片段：拆段后要求每一段有效片段都命中源 transcript。
    """
    quote = field_value(note, "source_quote")
    if not quote or is_empty_value(quote):
        return []
    if normalize_quote(quote) == normalize_quote(NO_QUOTE_MARKER):
        return []
    if any(marker in quote for marker in REDACTION_MARKERS):
        return []

    source_doc = field_value(note, "source_document")
    if not source_doc or is_empty_value(source_doc):
        return []

    matched_docs, _ = resolve_source_documents(source_doc, transcript_names)
    if not matched_docs:
        return []

    raw_segments = re.split(r"\.{3,}|…+", quote)
    segments = [
        normalize_for_quote_match(seg.strip(" \t\r\n\"'“”‘’`"))
        for seg in raw_segments
    ]
    segments = [seg for seg in segments if len(seg) >= 4]
    if not segments:
        whole = normalize_for_quote_match(quote)
        segments = [whole] if whole else []
    if not segments:
        return []

    haystacks: List[str] = []
    for doc_name in matched_docs:
        if doc_name not in transcript_cache:
            try:
                raw_text = (transcript_dir / doc_name).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                transcript_cache[doc_name] = ""
            else:
                transcript_cache[doc_name] = normalize_for_quote_match(raw_text)
        if transcript_cache[doc_name]:
            haystacks.append(transcript_cache[doc_name])

    # 兼容 organizer 合并多篇不同源 transcript 后的引文：
    # 每段有效片段只需命中任一份已声明的源 transcript 即可。
    if haystacks and all(any(seg in h for h in haystacks) for seg in segments):
        return []

    return [
        "source_quote 未在源 transcript ("
        + ", ".join(matched_docs)
        + ") 中找到原文（禁止编造引文；若为综合推断请写 '无直接原文,系综合推断' 且 confidence: low）"
    ]


def check_consistency(note: Note) -> List[str]:
    """deep 档一致性校验：标了"无直接原文"就必须 confidence: low。

    为什么单独作为 deep 档：这是语义一致性，不是格式完整性；lightweight
    只做迁移期最低限度的门禁，deep 才是质检线。
    """
    errors: List[str] = []
    quote = field_value(note, "source_quote")
    confidence = field_value(note, "confidence").lower()
    if quote and not is_empty_value(quote) and normalize_quote(quote) == normalize_quote(NO_QUOTE_MARKER):
        if confidence and confidence != "low":
            errors.append(
                "source_quote 标'无直接原文,系综合推断'但 "
                f"confidence={confidence!r}（必须 low）"
            )
    return errors


# 凭证特征。注意 sk- 前面加了 lookbehind：`risk-fingerprint` 里的
# "sk-" 前一个字符是字母 i，因此不会命中。这就是已知误伤的词内子串排除。
CRED_SK_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{16,}")
CRED_GHP_RE = re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{20,}")
CRED_AKIA_RE = re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")
CRED_PRIVATE_KEY_RE = re.compile(r"BEGIN[^\n]*PRIVATE KEY", re.IGNORECASE)

# 40+ 连续 hex / base64。边界 lookaround 防止从长单词中间截一段误报。
CRED_HEX_RE = re.compile(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{40,})(?![0-9A-Fa-f])")
# 先匹配 38+ 个数据字符再带最多 2 个 `=` 填充，长度门槛在
# is_probable_base64_secret 里按"整串 >= 40"复核。
# 为什么：40 位 base64 常常是 39 个数据字符 + 1 个 `=`；若正则直接写
# `{40,}`，这类恰好 40 位的合法 token 会被漏掉（实测漏过一例）。
CRED_B64_RE = re.compile(
    r"(?<![A-Za-z0-9+/_\-])([A-Za-z0-9+/_\-]{38,}={0,2})(?![A-Za-z0-9+/=_\-])"
)

# 脱敏标记：source_quote 里出现这些字样，说明作者已明确做了掩码，
# 再对整段引文做凭证扫描只会报"sk-***"这种噪声。
REDACTION_MARKERS = (
    "***",
    "****",
    "REDACTED",
    "redacted",
    "<redacted>",
    "[redacted]",
    "已脱敏",
    "脱敏",
)


def shannon_entropy(token: str) -> float:
    """香农熵；用于把 base64 假阳性压下去（长标识符/路径列表熵低）。"""
    if not token:
        return 0.0
    counts = Counter(token)
    length = len(token)
    return -sum((n / length) * math.log2(n / length) for n in counts.values())


def redacted_frontmatter_lines(fm_text: Optional[str]) -> Set[int]:
    """找出 frontmatter 里带脱敏标记的 source_quote 行号（0-based）。

    按整段 source_quote 块处理，而不是只跳标记所在行：作者既然在这段
    引文里标了脱敏，通常整段都是掩码文本；只跳一行仍会扫到同段其他行。
    没有脱敏标记的 source_quote 仍会被扫——引文里真贴了密钥必须报。
    """
    if not fm_text:
        return set()
    lines = fm_text.splitlines()
    skip: Set[int] = set()
    i = 0
    while i < len(lines):
        # 当前团队把字段写在一条 `metadata: "type: ...; source_quote: ...; ..."`
        # 引号串里；这种行没有独立的 source_quote 行。整行跳过是保守取舍：
        # 一行里同时有脱敏引文和别的真实密钥的概率，远低于误报噪声。
        if (
            re.match(r"^\s*metadata\s*:", lines[i], re.IGNORECASE)
            and "source_quote" in lines[i]
            and any(marker in lines[i] for marker in REDACTION_MARKERS)
        ):
            skip.add(i)
            i += 1
            continue

        if not re.match(r"^\s*source_quote\s*:", lines[i], re.IGNORECASE):
            i += 1
            continue

        base_indent = len(lines[i]) - len(lines[i].lstrip(" "))
        block = [i]
        j = i + 1
        while j < len(lines):
            line = lines[j]
            if not line.strip():
                j += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            # 遇到同级或更浅的新键，source_quote 块结束
            if indent <= base_indent and FM_KEY_RE.match(line.strip()):
                break
            if indent == 0:
                break
            block.append(j)
            j += 1

        block_text = "\n".join(lines[k] for k in block)
        if any(marker in block_text for marker in REDACTION_MARKERS):
            skip.update(block)
        i = j
    return skip


def mask_secret(token: str) -> str:
    """报告里只露头尾，避免把扫描到的密钥再打印一遍。"""
    token = token.strip()
    if len(token) <= 10:
        return token[:2] + "***"
    return token[:6] + "…" + token[-4:]


def is_probable_base64_secret(token: str, line: str, column: int) -> bool:
    """40+ base64 的假阳性过滤。

    为什么需要：中文技术笔记里长串 ASCII 极多（斜杠分隔的命令名、
    camelCase 函数名、URL 片段、basic-memory permalink）。实测
    `kb/projects/my-app/bug15-media-send-blocking`、
    `session-806b04a8-6102-42f1-8098-bb891eca2d99` 这类 40+ 串会被
    裸正则命中。规则：
      - 必须同时含大写、小写、数字（随机 base64 几乎必然三者都有；
        路径/slug/session id 往往全小写）
      - 熵 >= 3.5
      - 斜杠分隔且每段都是路径字符（字母数字 . _ -）的，视为路径
      - 紧跟在 http(s):// 或 www. 后面的 URL 片段不报
    这些规则会漏掉"纯字母的 40+ 密钥"这种极端情况，但换来的是闸门
    可持续运行、不被噪声淹没。密钥主战场（sk-/ghp_/AKIA/私钥）不受影响。
    """
    if len(token) < 40:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    if not (has_digit and has_upper and has_lower):
        return False
    if shannon_entropy(token) < 3.5:
        return False

    # 路径/命令列表：`kb/projects/...`、`cc/api/v1/...`、`a/b/c`。
    # 真正的标准 base64 若含 `/`，通常同时含 `+` 或 `=`，不会被这条吞掉；
    # base64url 用 `-`/`_`，一般不含 `/`。两者兼有的情况极罕见，接受漏报。
    if "/" in token:
        segments = [s for s in token.split("/") if s]
        if len(segments) >= 2 and all(
            re.fullmatch(r"[A-Za-z0-9._\-]+", s) for s in segments
        ):
            return False

    prefix = line[:column]
    if re.search(r"(?:https?://|www\.)\S*$", prefix):
        return False

    return True


def scan_credentials(note: Note) -> List[Tuple[int, str, str]]:
    """扫描凭证；返回 [(行号, 类别, 掩码片段)]。

    扫描全文（含 frontmatter 与代码块）：代码示例里硬编码的密钥正是
    要抓的目标，不能因为它在 ``` 里就放过。
    唯一排除：带脱敏标记的 source_quote 块（见上）。
    """
    # redacted_frontmatter_lines 返回的是 fm_text 内部行号（0-based）；
    # 全文比它多一行开头的 `---`，所以要加偏移量，否则会跳过错误的行，
    # 脱敏引文里的 sk- 仍会被报出来（实测踩过）。
    fm_offset = 1 if note.fm_text is not None else 0
    skip_lines = {
        i + fm_offset for i in redacted_frontmatter_lines(note.fm_text)
    }
    lines = note.text.splitlines()
    scan_lines = ["" if i in skip_lines else line for i, line in enumerate(lines)]
    scan_text = "\n".join(scan_lines)

    hits: List[Tuple[int, str, str]] = []
    occupied: List[Tuple[int, int]] = []

    def add(start: int, end: int, kind: str, token: str) -> None:
        line_no = scan_text.count("\n", 0, start) + 1
        hits.append((line_no, kind, mask_secret(token)))
        occupied.append((start, end))

    for regex, kind in (
        (CRED_SK_RE, "sk-"),
        (CRED_GHP_RE, "ghp_"),
        (CRED_AKIA_RE, "AKIA"),
        (CRED_PRIVATE_KEY_RE, "PRIVATE KEY"),
    ):
        for match in regex.finditer(scan_text):
            add(match.start(), match.end(), kind, match.group(0))

    # 40+ hex 单独扫，避免与 base64 重复报同一段
    for match in CRED_HEX_RE.finditer(scan_text):
        token = match.group(1)
        start, end = match.span(1)
        line_no = scan_text.count("\n", 0, start) + 1
        line = scan_lines[line_no - 1]
        # 已知误伤：git commit / SHA 上下文里的 40/64 位 hex 是版本号，
        # 不是密钥。只对明确出现 commit/sha/git/hash 的行放行。
        if len(token) in (40, 64) and re.search(
            r"\b(commit|sha|git|hash)\b", line, re.IGNORECASE
        ):
            continue
        add(start, end, "hex", token)

    for match in CRED_B64_RE.finditer(scan_text):
        token = match.group(1)
        start, end = match.span(1)
        if any(not (e <= start or s >= end) for s, e in occupied):
            continue  # 与已报的 hex/固定特征重叠
        line_no = scan_text.count("\n", 0, start) + 1
        line = scan_lines[line_no - 1]
        if not is_probable_base64_secret(token, line, start - scan_text.rfind("\n", 0, start) - 1):
            continue
        add(start, end, "base64", token)

    # 按行号排序，报告稳定
    hits.sort(key=lambda h: (h[0], h[1]))
    return hits


# ---------------------------------------------------------------------------
# 链接检查
# ---------------------------------------------------------------------------

WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")


def iter_body_links(note: Note) -> Iterable[str]:
    """产出正文中所有 [[slug]]，跳过代码上下文。

    为什么要跳过：提示词模板与文档示例里会写字面 `[[slug]]`；
    这不是真链接，报断链会逼人改文档而不是改链接。
    只做规范要求的两种跳过：
      - ``` / ~~~ 围栏代码块（整块跳过）
      - 行内 `...` 代码（按同行反引号配对剥离）
    缩进四空格的代码块与普通列表缩进无法靠行扫描区分，不做特殊处理，
    避免误跳过嵌套列表里的真链接。
    """
    fence: Optional[str] = None
    for line in note.body.splitlines():
        stripped = line.lstrip()
        fence_match = re.match(r"(`{3,}|~{3,})", stripped)

        if fence is not None:
            if (
                fence_match
                and fence_match.group(1)[0] == fence[0]
                and len(fence_match.group(1)) >= len(fence)
            ):
                fence = None
            continue

        if fence_match:
            fence = fence_match.group(1)
            continue

        # 行内代码：`[[slug]]` / ``[[slug]]``
        cleaned = INLINE_CODE_RE.sub("", line)
        for raw in WIKI_LINK_RE.findall(cleaned):
            target = normalize_slug(raw)
            if target:
                yield target


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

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
    total_kb_bytes: int = 0
    index_bytes: int = 0
    strict_layout: bool = False
    strict_readd: bool = False
    transient_hits: List[Tuple[str, int, str]] = field(default_factory=list)
    readd_hits: List[Tuple[str, str, float, str]] = field(default_factory=list)
    unreadable: List[Tuple[str, str]] = field(default_factory=list)
    index_failed: bool = False
    deep_checked: bool = False
    supersedes_checked: bool = False
    index_long_entries: List[Tuple[int, str, int]] = field(default_factory=list)

    # -- 计数 ------------------------------------------------------------

    def fail_files(self) -> Set[str]:
        failed: Set[str] = set(self.field_errors)
        failed.update(rel for rel, _, _, _ in self.cred_hits)
        failed.update(rel for rel, _ in self.broken_links)
        failed.update(rel for rel, _, _ in self.supersede_misses)
        failed.update(rel for rel, _ in self.unreadable)
        if self.strict_layout:
            failed.update(self.misplaced_files)
            # 索引超长条目与目录散落同属 strict-layout 管的"库形状"问题
            if self.index_long_entries:
                failed.add(INDEX_NAME)
        if self.strict_readd:
            failed.update(rel for rel, _, _, _ in self.readd_hits)
        return failed

    def has_fail(self) -> bool:
        return bool(self.fail_files()) or self.index_failed

    def living_fail(self) -> int:
        failed = self.fail_files()
        return sum(1 for n in self.living if n.rel in failed)

    def stub_fail(self) -> int:
        failed = self.fail_files()
        return sum(1 for n in self.stubs if n.rel in failed)


def check_index_entry_lengths(index_note: Note) -> List[Tuple[int, str, int]]:
    """strict-layout 档索引条目长度检查。

    _index.md 是新 agent 开工先读的指针卡：条目只该是"是什么 + 何时读"，
    不该是摘要。条目定义 = 列表行从 `[[` 起到行尾整条（含 [[slug]] 与描述），
    按 UTF-8 字节计长（中文一字算约 3 字节，≤200 字节必然 ≤200 字符，
    取更严一侧口径）。超过 INDEX_ENTRY_MAX_BYTES 的条目在此返回
    [(文件行号, 该条目, 字节数)]。

    行号是**文件行号**（含 frontmatter）：body.splitlines() 的 1-based
    行号要加上 frontmatter 的行数（开头的 `---` + 内容 + 结尾的 `---`），
    否则报告里 ":11" 实际对应文件第 16 行，照报告去改条目会找错行——
    scan_credentials 的 fm_offset 注释记录过同类坑（"实测踩过"）。

    只认列表行（`- [[...`）：章节引言的普通段落不是条目，不检查；
    行内代码里的字面 `[[slug]]` 示例同样不算（与 iter_body_links 同一理由）。
    """
    fm_offset = 0
    if index_note.fm_text is not None:
        # split_frontmatter 切出的 body 在结尾 `---` 之后：fm_text 行数
        # + 开头 `---` 1 行 + 结尾 `---` 1 行 = body 第一行在文件中的行号偏移。
        fm_offset = len(index_note.fm_text.splitlines()) + 2
    hits: List[Tuple[int, str, int]] = []
    for i, line in enumerate(index_note.body.splitlines(), 1):
        stripped = line.lstrip()
        if not stripped.startswith("- "):
            continue
        cleaned = INLINE_CODE_RE.sub("", stripped[2:])
        m = INDEX_ENTRY_RE.match("- " + cleaned)
        if not m:
            continue
        entry = m.group(1)
        size = len(entry.encode("utf-8"))
        if size > INDEX_ENTRY_MAX_BYTES:
            hits.append((i + fm_offset, entry, size))
    return hits


def build_report(args, root: Path, notes: List[Note]) -> Report:
    scope = "全库"
    if args.file:
        scope = f"单文件 {args.file}"
        if Path(args.file).name == INDEX_NAME:
            scope += "（索引，仅链接）"
    report = Report(mode=args.mode, scope=scope)
    report.living = [n for n in notes if not n.is_stub]
    report.stubs = [n for n in notes if n.is_stub]

    # disabled：直接过，连读文件统计都不做。
    if args.mode == "disabled":
        return report

    transcript_dir = root / TRANSCRIPTS_SUBDIR
    try:
        transcript_names = sorted(
            p.name for p in transcript_dir.iterdir() if p.is_file()
        )
    except OSError:
        transcript_names = []

    # _index.md 不是知识笔记，不查必填字段；但它也是库内文件，
    # 凭证扫描与体积告警应该覆盖到它（例如有人在索引里贴了 token）。
    single_is_index = bool(args.file) and Path(args.file).name == INDEX_NAME
    index_path = root / INDEX_NAME
    index_note: Optional[Note] = None
    if (not args.file or single_is_index) and index_path.is_file():
        try:
            index_note = load_note(index_path, root)
        except OSError:
            index_note = None

    scan_notes = list(notes)
    if index_note is not None and not any(
        n.rel == INDEX_NAME for n in scan_notes
    ):
        scan_notes.append(index_note)

    # 先算全部笔记的字段错误与凭证；存根跳过必填字段（它就是一张搬家便签）。
    transcript_cache: Dict[str, str] = {}
    for note in report.living:
        errors = check_required_fields(note, transcript_names)
        if args.mode == "deep":
            errors.extend(check_consistency(note))
            errors.extend(
                check_quote_in_transcripts(
                    note, transcript_dir, transcript_names, transcript_cache
                )
            )
        if errors:
            report.field_errors[note.rel] = errors

    # 凭证扫描不看文件类型：存根、索引也可能被人贴了密钥（少见，但不能放过）。
    for note in scan_notes:
        for line_no, kind, snippet in scan_credentials(note):
            report.cred_hits.append((note.rel, line_no, kind, snippet))

    for note in report.living:
        if field_value(note, "confidence").lower() == "low":
            report.low_confidence.append(note.rel)
        report.conflict_count += len(
            re.findall(r"(?<![A-Za-z])CONFLICT(?![A-Za-z])", note.text)
        )
        # 目录分类规范检查：活笔记应归入 projects/<project>/、lessons/ 或 meta/
        if not (
            note.rel.startswith("projects/")
            or note.rel.startswith("lessons/")
            or note.rel.startswith("meta/")
        ):
            report.misplaced_files.append(note.rel)
        # 陈旧度审计：valid_from 超过 stale_days 提醒复核
        stale_days = getattr(args, "stale_days", 90)
        vf = field_value(note, "valid_from")
        if stale_days > 0 and vf and re.fullmatch(r"\d{4}-\d{2}-\d{2}", vf):
            try:
                age = (datetime.date.today() - datetime.date.fromisoformat(vf)).days
                if age > stale_days:
                    report.stale_notes.append((note.rel, vf, age))
            except ValueError:
                pass

    report.strict_layout = bool(getattr(args, "strict_layout", False))
    report.strict_readd = bool(getattr(args, "strict_readd", False))
    report.total_kb_bytes = sum(n.size for n in scan_notes)
    report.index_bytes = index_note.size if index_note is not None else 0

    if dream_governance is not None:
        for note in report.living:
            note_type = field_value(note, "type")
            for line_no, snippet in dream_governance.detect_transient_status_lines(
                note_type, note.body
            ):
                report.transient_hits.append((note.rel, line_no, snippet))

    for note in scan_notes:
        if note.size > LARGE_FILE_LIMIT:
            report.big_files.append((note.rel, note.size))

    # deep：链接完整性 + supersedes 完整性。索引文件也查链接，但不计入
    # 存活篇数（它不是知识笔记）。
    if args.mode == "deep":
        report.deep_checked = True
        report.supersedes_checked = True

        # 链接/supersedes 的解析索引必须来自全库：单文件校验时如果只加载
        # 被查的那一篇，所有指向别的文件的链接都会误报断链。
        all_kb_paths = collect_markdown(root)
        lib = LibraryIndex(all_kb_paths, root)

        # _index.md 查不查：全库扫描时查；单文件模式只在 --file 就是
        # _index.md 时查。查别的单篇时不该顺手把入口目录也拖进来。
        # index_note 在上面已按同样条件加载过，这里直接复用。
        link_sources = list(notes)
        if index_note is not None and not any(
            n.rel == INDEX_NAME for n in notes
        ):
            link_sources.append(index_note)

        for note in link_sources:
            for target in iter_body_links(note):
                resolved = lib.resolve(target, note.path)
                if resolved is None:
                    report.broken_links.append((note.rel, target))
                elif lib.is_stub(resolved):
                    report.stub_links.append((note.rel, target))

        for note in report.living:
            for field_name in ("supersedes", "superseded-by"):
                raw, _ = raw_field(note, field_name)
                if is_empty_value(raw):
                    continue
                refs = extract_refs(raw)
                if not refs:
                    report.supersede_misses.append(
                        (note.rel, field_name, f"(无法解析: {raw!r})")
                    )
                    continue
                for slug in refs:
                    if lib.resolve(slug, note.path) is None:
                        report.supersede_misses.append((note.rel, field_name, slug))

        if dream_governance is not None and report.living:
            if args.file:
                loaded_by_path: Dict[Path, Note] = {
                    n.path.resolve(): n for n in report.living
                }
                all_living: List[Note] = list(report.living)
                for p in all_kb_paths:
                    if p.parent == root and p.name == INDEX_NAME:
                        continue
                    rp = p.resolve()
                    if rp in loaded_by_path:
                        continue
                    try:
                        other = load_note(p, root)
                    except OSError:
                        continue
                    if not other.is_stub:
                        all_living.append(other)
            else:
                all_living = list(report.living)

            superseded_rels: Set[str] = set()
            superseded_paths: Set[Path] = set()
            for n in all_living:
                if field_value(n, "status").lower().startswith("superseded"):
                    superseded_rels.add(n.rel)
                raw_sb, _ = raw_field(n, "superseded-by")
                if not is_empty_value(raw_sb):
                    superseded_rels.add(n.rel)
                raw_sp, _ = raw_field(n, "supersedes")
                if not is_empty_value(raw_sp):
                    for slug in extract_refs(raw_sp):
                        target = lib.resolve(slug, n.path)
                        if target is not None:
                            superseded_paths.add(target.resolve())

            superseded_notes = [
                n
                for n in all_living
                if n.rel in superseded_rels or n.path.resolve() in superseded_paths
            ]
            superseded_rel_set = {n.rel for n in superseded_notes}
            active_living = [
                n for n in report.living if n.rel not in superseded_rel_set
            ]
            salvage_candidates = dream_governance.load_salvage_candidates(root)
            report.readd_hits = dream_governance.find_zombie_readd_hits(
                active_living,
                superseded_notes,
                transcript_dir,
                salvage_candidates=salvage_candidates,
            )

        if index_note is not None and index_note.rel in {
            rel for rel, _ in report.broken_links
        }:
            report.index_failed = True

        # strict-layout 档：索引条目超长（指针卡纪律，≤200 字节/条）
        if index_note is not None and getattr(args, "strict_layout", False):
            report.index_long_entries = check_index_entry_lengths(index_note)

    return report


def print_report(report: Report, audit: bool) -> None:
    print("=== 知识库校验 ===")
    print(f"模式: {report.mode} | 范围: {report.scope}")

    if report.mode == "disabled":
        print("跳过全部检查（disabled）")
        print("=== 结论: PASS (disabled) ===")
        return

    print(f"存活 {len(report.living)} 篇 / 存根 {len(report.stubs)} 个")

    # -- FAIL: 必填字段 / 一致性 --
    if report.field_errors:
        print(f"[FAIL] {len(report.field_errors)} 篇缺字段或字段非法:")
        for rel in sorted(report.field_errors):
            print(f"  - {rel}: " + "; ".join(report.field_errors[rel]))

    # -- FAIL: 凭证 --
    if report.cred_hits:
        print(f"[FAIL] {len(report.cred_hits)} 处疑似凭证:")
        for rel, line_no, kind, snippet in report.cred_hits:
            print(f"  - {rel}:{line_no} [{kind}] {snippet}")

    # -- FAIL: supersedes 引用 --
    if report.supersede_misses:
        print(f"[FAIL] {len(report.supersede_misses)} 处 supersedes/superseded-by 引用不存在:")
        for rel, field_name, slug in report.supersede_misses:
            print(f"  - {rel}: {field_name} -> {slug}")

    # -- FAIL: 断链 --
    if report.broken_links:
        print(f"[FAIL] {len(report.broken_links)} 处断链:")
        for rel, target in report.broken_links:
            print(f"  - {rel}: [[{target}]]")

    # -- FAIL: 索引超长条目（strict-layout）--
    if report.strict_layout and report.index_long_entries:
        print(
            f"[FAIL] {len(report.index_long_entries)} 条 _index.md 条目超 "
            f"{INDEX_ENTRY_MAX_BYTES} 字节（索引是指针卡，只写是什么+何时读）:"
        )
        for line_no, entry, size in report.index_long_entries:
            slug = entry.split("]]", 1)[0].lstrip("[")
            print(f"  - {INDEX_NAME}:{line_no} [[{slug}]] ({size} 字节)")

    # -- FAIL: 读不了的文件 --
    if report.unreadable:
        print(f"[FAIL] {len(report.unreadable)} 个文件无法读取:")
        for rel, err in report.unreadable:
            print(f"  - {rel}: {err}")

    # -- WARN（只提示，不 gate） --
    print(f"[WARN] {len(report.low_confidence)} 篇 confidence: low（需人工复查）:")
    for rel in sorted(report.low_confidence):
        print(f"  - {rel}")

    print(f"[WARN] {report.conflict_count} 处 CONFLICT 标记")

    print(f"[WARN] {len(report.big_files)} 个文件超 80KB:")
    for rel, size in sorted(report.big_files):
        print(f"  - {rel} ({size / 1024:.1f} KB)")

    if report.misplaced_files:
        tag = "FAIL" if report.strict_layout else "WARN"
        print(f"[{tag}] {len(report.misplaced_files)} 篇未归入 projects/<项目>/、lessons/ 或 meta/:")
        for rel in sorted(report.misplaced_files):
            print(f"  - {rel}")

    if report.stale_notes:
        print(f"[WARN] {len(report.stale_notes)} 篇陈旧笔记待复核:")
        for rel, vf, age in sorted(report.stale_notes, key=lambda x: x[2], reverse=True)[:15]:
            print(f"  - {rel} (valid_from={vf}, {age} 天前)")

    if report.transient_hits:
        print(f"[WARN] {len(report.transient_hits)} 处疑似瞬态进度噪声:")
        for rel, line_no, snippet in report.transient_hits[:20]:
            print(f"  - {rel}:{line_no} {snippet}")

    if report.readd_hits:
        tag = "FAIL" if report.strict_readd else "WARN"
        print(f"[{tag}] {len(report.readd_hits)} 处疑似僵尸复生（重复已废弃/已移除断言）:")
        for rel, old_src, sim, snippet in report.readd_hits:
            print(f"  - {rel} ~= {old_src} (sim={sim:.2f}): {snippet}")

    print(
        f"库体积: 总计 {report.total_kb_bytes / 1024:.1f} KB"
        + (f"（_index.md {report.index_bytes / 1024:.1f} KB）" if report.index_bytes else "")
    )

    # -- 汇总 --
    if report.deep_checked:
        print(f"断链: {len(report.broken_links)}")
        print(f"指向存根: {len(report.stub_links)} 处（可解析，已区分）")
    else:
        print("断链: 未检查（lightweight）")
        print("指向存根: 未检查（lightweight）")

    print(f"凭证: {len(report.cred_hits)}")

    if report.supersedes_checked:
        print(f"引用完整性: {len(report.supersede_misses)} 处缺失")
    else:
        print("引用完整性: 未检查（lightweight）")

    print(
        f"文件结果: 存活 PASS {len(report.living) - report.living_fail()} / "
        f"FAIL {report.living_fail()}; "
        f"存根 PASS {len(report.stubs) - report.stub_fail()} / "
        f"FAIL {report.stub_fail()}"
    )
    if report.index_failed or INDEX_NAME in report.fail_files():
        print(f"索引: {INDEX_NAME} FAIL")

    verdict = "FAIL" if report.has_fail() else "PASS"
    suffix = ""
    if audit:
        suffix = "（audit，rc=0）"
    print(f"=== 结论: {verdict}{suffix} ===")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="知识库硬闸门校验器（只读）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python3 validate.py --check\n"
            "  python3 validate.py --check --file projects/my-app/foo.md\n"
            "  python3 validate.py --check --mode deep\n"
            "  python3 validate.py --audit\n"
        ),
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check",
        action="store_true",
        help="校验；有 FAIL 返回 rc=1（默认动作）",
    )
    action.add_argument(
        "--audit",
        action="store_true",
        help="只读报告；永远返回 rc=0，不作为 gate",
    )
    parser.add_argument(
        "--file",
        metavar="X",
        help="只校验指定单文件（相对库根或绝对路径）",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="lightweight",
        help="lightweight（默认，字段+凭证）/ deep（+链接+引用+一致性）/ disabled",
    )
    parser.add_argument(
        "--strict-layout",
        action="store_true",
        help="将未归入 projects/<项目>/、lessons/ 或 meta/ 的笔记判为 FAIL（默认 WARN）",
    )
    parser.add_argument(
        "--strict-readd",
        action="store_true",
        help="将 deep 模式下的反僵尸复生命中判为 FAIL（默认 WARN）",
    )
    parser.add_argument(
        "--stale-days",
        type=int,
        default=90,
        help="valid_from 超过该天数提示陈旧待复核（默认 90，0=关闭）",
    )
    # 测试与多库复用用；正常流水线不需要传。
    parser.add_argument(
        "--root",
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def resolve_cli_file(arg: str, root: Path) -> Optional[Path]:
    """解析 --file：先按当前目录，再按库根。"""
    candidate = Path(arg).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    rooted = (root / arg).expanduser()
    if rooted.is_file():
        return rooted.resolve()
    return None


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    audit = bool(args.audit)

    root = Path(args.root).expanduser().resolve() if args.root else DEFAULT_ROOT
    if not root.is_dir():
        print(f"错误: 库根目录不存在或不是目录: {root}", file=sys.stderr)
        return 2

    # 收集库内全部 Markdown（索引与单文件校验都需要完整索引来解析链接）。
    all_paths = collect_markdown(root)
    if not all_paths:
        print(f"错误: 库内没有 Markdown 文件: {root}", file=sys.stderr)
        return 2

    if args.file:
        target = resolve_cli_file(args.file, root)
        if target is None:
            print(f"错误: 找不到文件: {args.file}", file=sys.stderr)
            return 2
        if target.suffix.lower() != ".md":
            print(f"错误: --file 只接受 .md: {target}", file=sys.stderr)
            return 2
        # _index.md 是入口目录，不是知识笔记：不查必填字段。
        # deep 模式下仍会通过内置的索引文件分支检查它的链接。
        paths = [] if target.name == INDEX_NAME else [target]
    else:
        # 只有库根的 _index.md 是入口目录；项目内同名文件仍按笔记校验。
        paths = [
            p for p in all_paths if not (p.parent == root and p.name == INDEX_NAME)
        ]

    notes: List[Note] = []
    read_errors: List[Tuple[str, str]] = []
    for path in paths:
        try:
            note = load_note(path, root)
        except OSError as exc:
            try:
                rel = path.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = path.as_posix()
            read_errors.append((rel, str(exc)))
            continue
        notes.append(note)

    report = build_report(args, root, notes)
    report.unreadable = read_errors
    print_report(report, audit)

    # 退出码语义：--check 是硬闸门；--audit 永远 0（报告工具不该阻断）。
    if audit:
        return 0
    return 1 if report.has_fail() else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
