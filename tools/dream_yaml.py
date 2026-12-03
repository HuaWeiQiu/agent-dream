#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享 frontmatter/引号/缩进解析器（纯标准库，不用 PyYAML）。

此前 validate.py 与 dream_governance.py 各持一份"逐字一致"的副本，靠 commit
message 里"请保持一致"的口头纪律维持，迟早漂移；2026-12-03 起抽到这里作为
单一实现，两个模块 `from dream_yaml import ...` 继续以原有名字暴露
（governance 侧以 `_is_block_scalar` 等下划线别名导入，模块表面不变）。

tools/ 不是 package：沿用既有兄弟 import 模式——调用方先把 `__file__` 所在
目录（resolve() 过软链）插进 sys.path 再普通 import，本模块自身零兄弟依赖、
无循环 import 风险。

行为契约：函数签名与行为与抽取前逐字一致。test_validate.py 与
test_dream_governance.py（含两模块解析结果互相逐字段比对的用例）是回归保险。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

# YAML 顶层键：ASCII 标识符，允许 _ . -；值可为空。
FM_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-]*)\s*:\s*(.*)$")
BLOCK_SCALAR_MARKS = {"|", ">", "|-", ">-", "|+", ">+"}
BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:\s+#.*)?$")


def is_block_scalar(val: str) -> bool:
    return val in BLOCK_SCALAR_MARKS or bool(BLOCK_SCALAR_RE.match(val))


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
    if text.startswith("﻿"):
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

        # YAML 1.2 仅允许 ASCII 空格作映射键缩进，阻断 Tab 与非 ASCII 空白（ /　）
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
