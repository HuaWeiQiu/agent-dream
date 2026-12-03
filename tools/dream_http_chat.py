#!/usr/bin/env python3
# dream_http_chat.py — OpenAI 兼容 HTTP runner（支持纯对话探针 + 沙箱化文件工具 Agent 循环）。
#
# 两种运行模式：
#   1. 纯对话模式（不传 --kb-dir）：单轮 POST /v1/chat/completions，stdout 输出正文。
#      加 --probe-tools 可在探针请求里附带最小 tools schema，同时校验端点/模型对 tool_calls 字段的兼容性。
#   2. 沙箱 Agent 模式（传 --kb-dir <path>）：向模型暴露 5 个严格锁死在 kb-dir 内的纯文件工具
#      （glob / grep / read_file / edit_file / write_file），严禁 Bash、严禁路径穿越与 symlink 逃逸、
#      大小写无关拦截 .dream/ 与所有隐藏目录/文件（仅允许只读 .dream/transcripts/ 下的非隐藏文件）。
#      Analyzer 与 Organizer 均可直接运行在此模式上，不再依赖外部 CLI。
#
# 密钥可通过 --key 或环境变量 DREAM_HTTP_KEY 传入（推荐环境变量，避免出现在 ps 命令行）。
# 退出码：0 成功；1 HTTP/网络/工具循环超限/协议错误；2 参数缺失。
# 兼容 Python 3.9+，纯标准库零第三方依赖。

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_READ_LINES = 400
MAX_READ_CHARS = 32000
MAX_TOOL_OUTPUT_CHARS = 36000
MAX_GLOB_RESULTS = 200
MAX_GREP_MATCHES = 80
MAX_GREP_SINGLE_FILE_BYTES = 10 * 1024 * 1024
MAX_GREP_SCAN_FILE_BYTES = 2 * 1024 * 1024
MAX_TOOL_CALLS_PER_TURN = 16
MAX_CONTEXT_CHARS = 600000
FOLD_READ_AFTER_TURNS = 2
FOLD_READ_MIN_CHARS = 800


# ---------------------------------------------------------------------------
# 路径沙箱：大小写无关（防 macOS APFS .DREAM 绕过），严控隐藏目录与 .dream/ 边界
# ---------------------------------------------------------------------------

def _is_dream_segment(seg: str) -> bool:
    return seg.lower() == ".dream"


def _is_transcripts_segment(seg: str) -> bool:
    return seg.lower() == "transcripts"


def _resolve_sandbox_path(
    kb_root: Path,
    raw_path: str,
    *,
    write: bool,
    allow_dir: bool = False,
) -> Tuple[Optional[Path], Optional[str]]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path must be a non-empty string"
    cleaned = raw_path.strip()
    if "\x00" in cleaned:
        return None, "invalid NUL byte in path"

    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = kb_root / candidate

    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        return None, f"cannot resolve path: {exc}"

    try:
        rel = resolved.relative_to(kb_root)
    except ValueError:
        return None, f"path escapes kb_dir sandbox: {raw_path}"

    parts = rel.parts
    if not parts:
        if write or not allow_dir:
            return None, "cannot read or overwrite kb_dir root directly"
        return resolved, None

    if _is_dream_segment(parts[0]):
        if write:
            return None, "writing under .dream/ is forbidden (transcripts and state are read-only)"
        # .dream/ 下只允许读 .dream/transcripts/ 内的非隐藏 transcript 文件（大小写无关）
        if len(parts) < 2 or not _is_transcripts_segment(parts[1]):
            return None, "access to internal .dream/ metadata is forbidden"
        if any(p.startswith(".") for p in parts[2:]):
            return None, "access to hidden files under .dream/transcripts/ is forbidden"
        if not allow_dir and len(parts) == 2:
            return None, "path points to transcripts directory, not a file"
        return resolved, None

    # 非 .dream/ 路径：读写均禁止访问任意隐藏目录/文件（如 .git/hooks、.env 等）
    if any(p.startswith(".") for p in parts):
        return None, f"access to hidden path is forbidden: {raw_path}"

    return resolved, None


def _is_searchable_rel(rel: Path, include_transcripts: bool = False) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if _is_dream_segment(parts[0]):
        return (
            include_transcripts
            and len(parts) >= 3
            and _is_transcripts_segment(parts[1])
            and not any(p.startswith(".") for p in parts[2:])
        )
    return not any(p.startswith(".") for p in parts)


def _iter_sandbox_files(
    kb_root: Path,
    base_dir: Path,
    *,
    include_transcripts: bool = False,
) -> Iterable[Tuple[Path, Path]]:
    """使用 os.walk 原地剪枝隐藏目录（避免全量遍历 .dream/history/ 数万历史快照文件）。"""
    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        cur_dir = Path(dirpath)
        try:
            cur_resolved = cur_dir.resolve()
            cur_rel = cur_resolved.relative_to(kb_root)
        except (OSError, ValueError):
            dirnames[:] = []
            continue

        # 原地剪枝：跳过隐藏目录（仅在 include_transcripts 时放行 .dream -> transcripts）
        kept_dirs: List[str] = []
        for d in sorted(dirnames):
            child = cur_dir / d
            if child.is_symlink():
                try:
                    c_res = child.resolve()
                    c_rel = c_res.relative_to(kb_root)
                except (OSError, ValueError):
                    continue
                if not _is_searchable_rel(c_rel, include_transcripts=include_transcripts):
                    continue
            if not cur_rel.parts and _is_dream_segment(d):
                if include_transcripts:
                    kept_dirs.append(d)
                continue
            if len(cur_rel.parts) == 1 and _is_dream_segment(cur_rel.parts[0]):
                if include_transcripts and _is_transcripts_segment(d):
                    kept_dirs.append(d)
                continue
            if d.startswith("."):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            fp = cur_dir / fn
            try:
                rp = fp.resolve()
                rel = rp.relative_to(kb_root)
            except (OSError, ValueError):
                continue
            if not rp.is_file():
                continue
            if _is_searchable_rel(rel, include_transcripts=include_transcripts):
                yield rp, rel


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _truncate(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


# ---------------------------------------------------------------------------
# 5 个沙箱文件工具实现
# ---------------------------------------------------------------------------

def _tool_glob(kb_root: Path, args: Dict[str, Any]) -> str:
    pattern = args.get("pattern", "")
    if not isinstance(pattern, str) or not pattern.strip():
        return "ERROR: pattern is required"
    pat = pattern.strip()
    root_prefix = str(kb_root).rstrip("/") + "/"
    if pat.startswith(root_prefix):
        pat = pat[len(root_prefix):]
    pat = pat.lstrip("/")
    if ".." in Path(pat).parts:
        return "ERROR: '..' is not allowed in glob pattern"

    pat_lower = pat.lower()
    include_transcripts = pat_lower.startswith(".dream/transcripts")
    matches: List[str] = []
    for _rp, rel in _iter_sandbox_files(kb_root, kb_root, include_transcripts=include_transcripts):
        rel_posix = rel.as_posix()
        if fnmatch.fnmatch(rel_posix, pat) or (pat.startswith("**/") and fnmatch.fnmatch(rel_posix, pat[3:])):
            matches.append(rel_posix)
    matches.sort()
    if not matches:
        return "(no matching files)"
    if len(matches) > MAX_GLOB_RESULTS:
        shown = matches[:MAX_GLOB_RESULTS]
        shown.append(f"... ({len(matches) - MAX_GLOB_RESULTS} more files omitted)")
        return "\n".join(shown)
    return "\n".join(matches)


def _tool_grep(kb_root: Path, args: Dict[str, Any]) -> str:
    pattern = args.get("pattern", "")
    if not isinstance(pattern, str) or not pattern:
        return "ERROR: pattern is required"
    raw_path = args.get("path", "") or ""
    case_sensitive = bool(args.get("case_sensitive", True))
    max_matches = args.get("max_matches", MAX_GREP_MATCHES)
    try:
        max_matches = max(1, min(int(max_matches), 200))
    except (TypeError, ValueError):
        max_matches = MAX_GREP_MATCHES

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        return f"ERROR: invalid regex ({exc}); escape special characters or pass literal text"

    single_file = False
    if raw_path:
        target, err = _resolve_sandbox_path(kb_root, raw_path, write=False, allow_dir=True)
        if err or target is None:
            return f"ERROR: {err}"
        if not target.exists():
            return f"ERROR: path not found: {raw_path}"
        if target.is_file():
            single_file = True
            files = [(target, target.relative_to(kb_root))]
        else:
            rel_dir = target.relative_to(kb_root)
            include_tr = (
                len(rel_dir.parts) >= 2
                and _is_dream_segment(rel_dir.parts[0])
                and _is_transcripts_segment(rel_dir.parts[1])
            )
            files = list(_iter_sandbox_files(kb_root, target, include_transcripts=include_tr))
    else:
        files = list(_iter_sandbox_files(kb_root, kb_root, include_transcripts=False))

    files.sort(key=lambda item: item[1].as_posix())
    size_cap = MAX_GREP_SINGLE_FILE_BYTES if single_file else MAX_GREP_SCAN_FILE_BYTES
    hits: List[str] = []
    truncated = False
    for fp, rel in files:
        try:
            st_size = fp.stat().st_size
            if st_size > size_cap:
                if single_file:
                    return f"ERROR: file too large for grep ({st_size} bytes > {size_cap} bytes); use read_file pagination"
                continue
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel_posix = rel.as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                snippet = line[:300] + ("..." if len(line) > 300 else "")
                hits.append(f"{rel_posix}:{lineno}: {snippet}")
                if len(hits) >= max_matches:
                    truncated = True
                    break
        if truncated:
            break

    if not hits:
        return "(no matches)"
    out = "\n".join(hits)
    if truncated:
        out += f"\n... (stopped at {max_matches} matches)"
    return _truncate(out)


def _tool_read_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path = args.get("path", "")
    target, err = _resolve_sandbox_path(kb_root, raw_path, write=False, allow_dir=False)
    if err or target is None:
        return f"ERROR: {err}"
    if not target.is_file():
        return f"ERROR: file not found: {raw_path}"

    try:
        start_line = max(1, int(args.get("start_line", 1)))
    except (TypeError, ValueError):
        start_line = 1
    try:
        limit = max(1, min(int(args.get("limit", 200)), MAX_READ_LINES))
    except (TypeError, ValueError):
        limit = 200

    try:
        raw_bytes = target.read_bytes()
        file_sha = hashlib.sha256(raw_bytes).hexdigest()[:12]
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"ERROR: failed to read file: {exc}"

    total = len(lines)
    rel_posix = target.relative_to(kb_root).as_posix()
    if total == 0:
        return f"[file: {rel_posix} | sha256={file_sha} | 0 lines (empty)]"
    if start_line > total:
        return f"[file: {rel_posix} | sha256={file_sha} | EOF: start_line={start_line} > total_lines={total}]"

    end_idx = min(total, start_line - 1 + limit)
    out_lines: List[str] = []
    char_count = 0
    actual_end = start_line - 1
    for i in range(start_line - 1, end_idx):
        raw_line = lines[i]
        prefix = f"{i + 1}: "
        # 防超长单行（如压缩 JSON）绕过 MAX_READ_CHARS
        max_line_body = max(256, MAX_READ_CHARS - len(prefix) - 64)
        if len(raw_line) > max_line_body:
            raw_line = raw_line[:max_line_body] + f" ... [line truncated {len(lines[i]) - max_line_body} chars]"
        entry = prefix + raw_line
        if out_lines and char_count + len(entry) + 1 > MAX_READ_CHARS:
            break
        out_lines.append(entry)
        char_count += len(entry) + 1
        actual_end = i + 1

    header = f"[file: {rel_posix} | sha256={file_sha} | lines {start_line}-{actual_end} of {total}]"
    return _truncate(header + "\n" + "\n".join(out_lines), MAX_TOOL_OUTPUT_CHARS)


def _tool_edit_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path = args.get("path", "")
    old_string = args.get("old_string")
    new_string = args.get("new_string")
    replace_all = bool(args.get("replace_all", False))

    if not isinstance(old_string, str) or old_string == "":
        return "ERROR: old_string must be a non-empty string"
    if not isinstance(new_string, str):
        return "ERROR: new_string must be a string"

    target, err = _resolve_sandbox_path(kb_root, raw_path, write=True, allow_dir=False)
    if err or target is None:
        return f"ERROR: {err}"
    if not target.is_file():
        return f"ERROR: file not found: {raw_path}"

    try:
        content = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"ERROR: failed to read UTF-8 file: {exc}"

    rel_posix = target.relative_to(kb_root).as_posix()
    count = content.count(old_string)
    if count == 0:
        return f"ERROR: old_string not found in {rel_posix}; re-read file and match exact text"
    if count > 1 and not replace_all:
        return (
            f"ERROR: old_string matched {count} times in {rel_posix}; "
            "provide more surrounding context or set replace_all=true"
        )

    updated = content.replace(old_string, new_string) if replace_all else content.replace(old_string, new_string, 1)
    try:
        _atomic_write_text(target, updated)
    except OSError as exc:
        return f"ERROR: failed to write file: {exc}"
    return f"OK: edited {rel_posix} (replacements={count if replace_all else 1}, bytes={len(updated.encode('utf-8'))})"


def _tool_write_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path = args.get("path", "")
    content = args.get("content")
    expected_sha = args.get("expected_sha256")
    if not isinstance(content, str):
        return "ERROR: content must be a string"

    target, err = _resolve_sandbox_path(kb_root, raw_path, write=True, allow_dir=False)
    if err or target is None:
        return f"ERROR: {err}"

    existed = target.exists()
    rel_posix = target.relative_to(kb_root).as_posix()

    # 可选乐观锁：传入 expected_sha256（来自 read_file 头部的 12 位或完整 64 位 hex，或 "NEW" 要求文件尚不存在）
    if expected_sha is not None and expected_sha != "":
        if not isinstance(expected_sha, str):
            return "ERROR: expected_sha256 must be a string"
        exp = expected_sha.strip()
        if exp.upper() == "NEW":
            if existed:
                return f"ERROR: optimistic lock conflict on {rel_posix}: file already exists (expected NEW); read_file and merge first"
        else:
            if not re.fullmatch(r"[0-9a-fA-F]{8,64}", exp):
                return "ERROR: expected_sha256 must be 8-64 hex chars or 'NEW'"
            if not existed:
                return f"ERROR: optimistic lock conflict on {rel_posix}: file does not exist (expected sha256={exp})"
            try:
                cur_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError as exc:
                return f"ERROR: failed to hash existing file: {exc}"
            if not cur_sha.startswith(exp.lower()):
                return (
                    f"ERROR: optimistic lock conflict on {rel_posix}: "
                    f"expected sha256={exp}, actual={cur_sha[:12]}; re-read file and merge before overwriting"
                )

    try:
        _atomic_write_text(target, content)
    except OSError as exc:
        return f"ERROR: failed to write file: {exc}"
    new_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    action = "overwrote" if existed else "created"
    return f"OK: {action} {rel_posix} (sha256={new_sha}, bytes={len(content.encode('utf-8'))})"


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "Find files inside the knowledge base matching a relative glob pattern (e.g. 'projects/**/*.md', '*.md').",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Relative glob pattern inside the knowledge base."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search text with a regex inside the knowledge base or a specific file/directory (including read-only .dream/transcripts/<file>).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression pattern to search for."},
                    "path": {"type": "string", "description": "Optional file or directory path inside the knowledge base."},
                    "case_sensitive": {"type": "boolean", "description": "Case-sensitive search (default true)."},
                    "max_matches": {"type": "integer", "description": "Maximum matches to return (default 80, max 200)."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read lines from a file inside the knowledge base (or a read-only transcript under .dream/transcripts/). Use start_line and limit to paginate large files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (relative to kb_dir or absolute path inside kb_dir)."},
                    "start_line": {"type": "integer", "description": "1-based starting line number (default 1)."},
                    "limit": {"type": "integer", "description": "Number of lines to read (default 200, max 400)."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact text block in an existing knowledge base file. Cannot modify anything under .dream/ or hidden paths.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target file path inside kb_dir."},
                    "old_string": {"type": "string", "description": "Exact substring to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace all occurrences instead of requiring a unique match (default false)."},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a markdown file inside kb_dir (parent directories are created automatically). Cannot write under .dream/ or hidden paths.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target file path inside kb_dir."},
                    "content": {"type": "string", "description": "Full UTF-8 file content."},
                    "expected_sha256": {
                        "type": "string",
                        "description": "Optional optimistic lock: sha256 prefix from read_file header, or 'NEW' to require creating a new file.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
]

PROBE_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "No-op probe tool to verify tool-calling schema acceptance.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


def _dispatch_tool(kb_root: Path, name: str, raw_args: Any) -> str:
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError as exc:
            return f"ERROR: invalid JSON arguments for {name}: {exc}"
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        return f"ERROR: unexpected arguments type for {name}"

    if not isinstance(args, dict):
        return f"ERROR: tool arguments for {name} must be a JSON object"

    if name == "glob":
        out = _tool_glob(kb_root, args)
    elif name == "grep":
        out = _tool_grep(kb_root, args)
    elif name == "read_file":
        out = _tool_read_file(kb_root, args)
    elif name == "edit_file":
        out = _tool_edit_file(kb_root, args)
    elif name == "write_file":
        out = _tool_write_file(kb_root, args)
    else:
        out = f"ERROR: unknown tool '{name}' (available: glob, grep, read_file, edit_file, write_file)"
    return _truncate(out, MAX_TOOL_OUTPUT_CHARS)


# ---------------------------------------------------------------------------
# HTTP 调用与 Agent 循环
# ---------------------------------------------------------------------------

def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for x in content:
            if isinstance(x, dict):
                t = x.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return ""


def _parse_first_message(data: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, "http runner: missing or malformed choices in response"
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        return None, "http runner: missing or malformed message in response"
    return msg, None


def _post_chat(
    url: str,
    key: str,
    payload: Dict[str, Any],
    timeout: float,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return None, f"http error: expected JSON object response, got {type(parsed).__name__}"
            return parsed, None
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300]
        return None, f"HTTP {exc.code}: {detail!r}"
    except Exception as exc:  # noqa: BLE001
        return None, f"http error: {exc}"


def _estimate_messages_chars(messages: List[Dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            total += len(json.dumps(tcs, ensure_ascii=False))
    return total


def _accumulate_usage(acc: Dict[str, Any], data: Dict[str, Any]) -> None:
    acc["turns"] = int(acc.get("turns", 0)) + 1
    u = data.get("usage")
    if not isinstance(u, dict):
        return
    pt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    ct = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    tt = int(u.get("total_tokens") or (pt + ct))
    acc["prompt_tokens"] = int(acc.get("prompt_tokens", 0)) + pt
    acc["completion_tokens"] = int(acc.get("completion_tokens", 0)) + ct
    acc["total_tokens"] = int(acc.get("total_tokens", 0)) + tt
    for ck in ("cost_usd", "total_cost_usd", "cost"):
        if u.get(ck) is not None:
            try:
                acc["cost_usd"] = round(float(acc.get("cost_usd", 0.0)) + float(u[ck]), 6)
            except (TypeError, ValueError):
                pass
            break


def _fold_old_read_messages(
    messages: List[Dict[str, Any]],
    tool_meta: Dict[int, Tuple[int, str]],
    current_turn: int,
    *,
    enabled: bool,
) -> Tuple[List[Dict[str, Any]], int]:
    """把距离当前轮 >= FOLD_READ_AFTER_TURNS 的旧大块 read_file 结果折叠成 1 行占位，
    避免分页通读几百 KB transcript 时上下文按轮次平方级增长。"""
    if not enabled:
        return messages, 0
    out: List[Dict[str, Any]] = []
    folded = 0
    for idx, m in enumerate(messages):
        meta = tool_meta.get(idx)
        if meta is not None and m.get("role") == "tool":
            produced_turn, fn_name = meta
            content = m.get("content")
            if (
                fn_name == "read_file"
                and isinstance(content, str)
                and (current_turn - produced_turn) >= FOLD_READ_AFTER_TURNS
                and len(content) > FOLD_READ_MIN_CHARS
                and content.startswith("[file: ")
            ):
                header_line = content.splitlines()[0]
                placeholder = f"[folded earlier read_file {header_line} ({len(content)} chars); call read_file again if exact lines are needed]"
                out.append({**m, "content": placeholder})
                folded += 1
                continue
        out.append(m)
    return out, folded


def run_agent_loop(
    *,
    url: str,
    key: str,
    model: str,
    prompt: str,
    kb_dir: Path,
    timeout: float,
    max_turns: int,
    fold_reads: bool = True,
    usage_out: Optional[Dict[str, Any]] = None,
) -> Tuple[int, str, str]:
    kb_root = kb_dir.expanduser().resolve()
    if not kb_root.is_dir():
        return 2, "", f"kb_dir does not exist: {kb_root}"

    messages: List[Dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You have 5 sandboxed file tools scoped strictly to the knowledge base directory: "
                "glob, grep, read_file, edit_file, write_file. "
                "Use these tools to actually inspect and update the files on disk as instructed; "
                "do not merely describe edits in plain text. "
                "When overwriting an existing file with write_file, pass expected_sha256 from read_file to avoid clobbering concurrent edits. "
                "When all file edits and read-back verifications are complete, reply with your final summary."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    tool_meta: Dict[int, Tuple[int, str]] = {}
    usage: Dict[str, Any] = {"turns": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "folded_reads": 0}

    def _finish(rc: int, out_text: str, err_text: str) -> Tuple[int, str, str]:
        if usage_out is not None:
            usage_out.clear()
            usage_out.update(usage)
        return rc, out_text, err_text

    deadline = time.monotonic() + max(timeout, 1.0)
    per_req_cap = min(max(timeout, 1.0), 180.0)

    for turn in range(1, max_turns + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _finish(1, "", f"http agent exceeded total timeout ({timeout}s) at turn {turn}")
        req_messages, folded_now = _fold_old_read_messages(messages, tool_meta, turn, enabled=fold_reads)
        usage["folded_reads"] = max(usage["folded_reads"], folded_now)
        if _estimate_messages_chars(req_messages) > MAX_CONTEXT_CHARS:
            return _finish(1, "", f"http agent exceeded context size cap ({MAX_CONTEXT_CHARS} chars) at turn {turn}")

        payload: Dict[str, Any] = {
            "model": model,
            "messages": req_messages,
            "tools": TOOL_SCHEMAS,
            "tool_choice": "auto",
            "stream": False,
        }
        data, err = _post_chat(url, key, payload, timeout=min(per_req_cap, remaining))
        if err or data is None:
            return _finish(1, "", err or "empty response")
        _accumulate_usage(usage, data)

        msg, m_err = _parse_first_message(data)
        if m_err or msg is None:
            return _finish(1, "", m_err or "malformed message")

        text = _extract_text(msg.get("content"))
        raw_tool_calls = msg.get("tool_calls")
        if raw_tool_calls is not None and not isinstance(raw_tool_calls, list):
            return _finish(1, "", f"http agent: malformed tool_calls type ({type(raw_tool_calls).__name__})")

        if not raw_tool_calls:
            if not text.strip():
                return _finish(1, "", "http agent: empty content and no tool_calls in response")
            return _finish(0, text, "")

        # 规整 tool_calls：过滤非 dict，为缺 id 项补唯一 id，并限制单轮调用上限
        normalized_calls: List[Dict[str, Any]] = []
        dispatch_items: List[Tuple[str, str, Any, Optional[str]]] = []
        for idx, tc in enumerate(raw_tool_calls):
            if not isinstance(tc, dict):
                continue
            tc_id = str(tc.get("id") or f"call_{turn}_{idx}")
            fn = tc.get("function")
            if isinstance(fn, dict):
                fn_name = str(fn.get("name") or "")
                fn_args = fn.get("arguments", "{}")
                arg_str = fn_args if isinstance(fn_args, str) else json.dumps(fn_args, ensure_ascii=False)
                early_err = None
            else:
                fn_name = ""
                fn_args = "{}"
                arg_str = "{}"
                early_err = "ERROR: malformed tool_call.function (expected object)"

            normalized_calls.append(
                {
                    "id": tc_id,
                    "type": "function",
                    "function": {"name": fn_name, "arguments": arg_str},
                }
            )
            if len(dispatch_items) >= MAX_TOOL_CALLS_PER_TURN:
                early_err = f"ERROR: too many tool calls in one turn (limit={MAX_TOOL_CALLS_PER_TURN}); batch fewer calls"
            dispatch_items.append((tc_id, fn_name, fn_args, early_err))

        if not normalized_calls:
            return _finish(1, "", "http agent: tool_calls contained no valid call objects")

        messages.append(
            {
                "role": "assistant",
                "content": text,
                "tool_calls": normalized_calls,
            }
        )

        for tc_id, fn_name, fn_args, early_err in dispatch_items:
            result = early_err if early_err else _dispatch_tool(kb_root, fn_name, fn_args)
            tool_meta[len(messages)] = (turn, fn_name)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": result,
                }
            )

    return _finish(1, "", f"http agent exceeded max_turns ({max_turns}) without finishing")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="OpenAI-compatible HTTP runner for agent-dream (plain chat probe or sandboxed file-tool agent)."
    )
    ap.add_argument("--url", required=True)
    ap.add_argument("--key", default="", help="Optional Bearer token (falls back to DREAM_HTTP_KEY env var).")
    ap.add_argument("--model", required=True)
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--kb-dir", default="", help="Enable sandboxed file-tool agent mode scoped to this directory.")
    ap.add_argument("--max-turns", type=int, default=32, help="Maximum tool-calling turns in agent mode (default 32).")
    ap.add_argument("--probe-tools", action="store_true", help="Attach minimal tools schema in plain probe mode.")
    ap.add_argument("--no-fold-reads", action="store_true", help="Disable folding of older read_file tool outputs.")
    ap.add_argument("--usage-file", default="", help="Optional path to write aggregated token usage JSON.")
    a = ap.parse_args(argv)

    api_key = a.key or os.environ.get("DREAM_HTTP_KEY", "")
    if not a.model:
        print("http runner requires a model", file=sys.stderr)
        return 2
    prompt = sys.stdin.read()
    if not prompt.strip():
        print("http runner got empty prompt", file=sys.stderr)
        return 2

    if a.kb_dir:
        usage_stats: Dict[str, Any] = {}
        rc, out, err = run_agent_loop(
            url=a.url,
            key=api_key,
            model=a.model,
            prompt=prompt,
            kb_dir=Path(a.kb_dir),
            timeout=a.timeout,
            max_turns=max(1, a.max_turns),
            fold_reads=not a.no_fold_reads,
            usage_out=usage_stats,
        )
        if a.usage_file:
            try:
                _atomic_write_text(Path(a.usage_file), json.dumps(usage_stats, ensure_ascii=False) + "\n")
            except OSError:
                pass
        if err:
            print(err, file=sys.stderr)
        if out:
            sys.stdout.write(out)
        return rc

    payload: Dict[str, Any] = {
        "model": a.model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    if a.probe_tools:
        payload["tools"] = PROBE_TOOL_SCHEMAS
        payload["tool_choice"] = "auto"

    data, err = _post_chat(a.url, api_key, payload, timeout=a.timeout)
    if err or data is None:
        print(err or "http error", file=sys.stderr)
        return 1

    msg, m_err = _parse_first_message(data)
    if m_err or msg is None:
        print(m_err or "malformed message", file=sys.stderr)
        return 1

    text = _extract_text(msg.get("content"))
    tool_calls = msg.get("tool_calls")
    has_calls = isinstance(tool_calls, list) and len(tool_calls) > 0
    if not text and not (a.probe_tools and has_calls):
        print("http runner: empty content in response", file=sys.stderr)
        return 1
    sys.stdout.write(text or "OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
