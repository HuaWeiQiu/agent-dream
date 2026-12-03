#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenAI-compatible HTTP runner: plain chat probe + sandboxed 5-tool file agent (stdlib-only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import dream_io  # noqa: E402

MAX_READ_LINES, MAX_READ_CHARS, MAX_TOOL_OUTPUT_CHARS = 400, 32000, 36000
MAX_GLOB_RESULTS, MAX_GREP_MATCHES, MAX_GREP_PATTERN_LEN = 200, 80, 500
MAX_GREP_SINGLE_FILE_BYTES, MAX_GREP_SCAN_FILE_BYTES = 10 * 1024 * 1024, 2 * 1024 * 1024
MAX_FILE_READ_BYTES, MAX_FILE_EDIT_BYTES, MAX_FILE_WRITE_BYTES = 10 * 1024 * 1024, 10 * 1024 * 1024, 5 * 1024 * 1024
MAX_TOOL_CALLS_PER_TURN, MAX_CONTEXT_CHARS = 16, 600000
FOLD_READ_AFTER_TURNS, FOLD_READ_MIN_CHARS = 2, 800

_BRACE_QUANT_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")
_GLOB_TOK_RE = re.compile(r"\*\*|\*|\?|\[[!^]?\]?[^\]]*\]|.")
_SYSTEM_PROMPT = (
    "You have 5 sandboxed file tools scoped strictly to the knowledge base directory: "
    "glob, grep, read_file, edit_file, write_file. Use these tools to actually inspect and update "
    "the files on disk as instructed; do not merely describe edits in plain text. "
    "When overwriting an existing file with write_file, pass expected_sha256 from read_file to avoid "
    "clobbering concurrent edits. When all file edits and read-back verifications are complete, reply with your final summary."
)
_READ_ONLY_SYSTEM_PROMPT = (
    "You have 3 read-only sandboxed file tools scoped strictly to the knowledge base directory: "
    "glob, grep, read_file. File editing and writing tools are disabled in read-only mode. "
    "Use these read-only tools to inspect transcripts and existing knowledge notes, then reply directly "
    "with your final structured output (e.g. JSON PatchBatch) without attempting to modify files on disk."
)


def _resolve_sandbox_path(
    kb_root: Path, raw_path: str, *, write: bool, allow_dir: bool = False
) -> Tuple[Optional[Path], Optional[str]]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path must be a non-empty string"
    cleaned = raw_path.strip()
    if "\x00" in cleaned:
        return None, "invalid NUL byte in path"
    cand = Path(cleaned) if Path(cleaned).is_absolute() else (kb_root / cleaned)
    try:
        resolved = cand.resolve(strict=False)
    except OSError as exc:
        return None, f"cannot resolve path: {exc}"
    if not dream_io.is_within(resolved, kb_root):
        return None, f"path escapes kb_dir sandbox: {raw_path}"
    parts = resolved.relative_to(kb_root).parts
    if not parts:
        return (None, "cannot read or overwrite kb_dir root directly") if (write or not allow_dir) else (resolved, None)
    if parts[0].lower() == ".dream":
        if write:
            return None, "writing under .dream/ is forbidden (transcripts and state are read-only)"
        if len(parts) < 2 or parts[1].lower() != "transcripts":
            return None, "access to internal .dream/ metadata is forbidden"
        if any(p.startswith(".") for p in parts[2:]):
            return None, "access to hidden files under .dream/transcripts/ is forbidden"
        if not allow_dir and len(parts) == 2:
            return None, "path points to transcripts directory, not a file"
        return resolved, None
    if any(p.startswith(".") for p in parts):
        return None, f"access to hidden path is forbidden: {raw_path}"
    return resolved, None


def _is_searchable_rel(rel: Path, include_transcripts: bool = False) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if parts[0].lower() == ".dream":
        return include_transcripts and len(parts) >= 3 and parts[1].lower() == "transcripts" and not any(p.startswith(".") for p in parts[2:])
    return not any(p.startswith(".") for p in parts)


def _iter_sandbox_files(kb_root: Path, base_dir: Path, *, include_transcripts: bool = False) -> Iterable[Tuple[Path, Path]]:
    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        cur_dir = Path(dirpath)
        try:
            cur_parts = cur_dir.resolve().relative_to(kb_root).parts
        except (OSError, ValueError):
            dirnames[:] = []
            continue
        kept: List[str] = []
        for d in sorted(dirnames):
            child = cur_dir / d
            if child.is_symlink():
                try:
                    if not _is_searchable_rel(child.resolve().relative_to(kb_root), include_transcripts):
                        continue
                except (OSError, ValueError):
                    continue
            if not cur_parts and d.lower() == ".dream":
                if include_transcripts: kept.append(d)
            elif len(cur_parts) == 1 and cur_parts[0].lower() == ".dream":
                if include_transcripts and d.lower() == "transcripts": kept.append(d)
            elif not d.startswith("."):
                kept.append(d)
        dirnames[:] = kept
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            try:
                rp = (cur_dir / fn).resolve()
                rel = rp.relative_to(kb_root)
            except (OSError, ValueError):
                continue
            if rp.is_file() and _is_searchable_rel(rel, include_transcripts):
                yield rp, rel


def _edit_lock_path(kb_root: Path, target: Path) -> Path:
    return kb_root / ".dream" / ".edit-locks" / f"{dream_io.sha256_bytes(str(target.resolve(strict=False)).encode())[:16]}.lock"


def _truncate(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def _check_size(path: Path, limit: int, verb: str) -> Optional[str]:
    st_size = path.stat().st_size
    return f"ERROR: file too large to {verb} ({st_size} bytes > {limit} bytes)" if st_size > limit else None


def _seg_glob_to_re(seg: str) -> str:
    def _rep(m: re.Match) -> str:
        t = m.group(0)
        if t == "**": return ".*"
        if t == "*": return "[^/]*"
        if t == "?": return "[^/]"
        if t.startswith("[") and len(t) >= 3:
            body = t[1:-1].replace("\\", "\\\\")
            return f"(?!/)([{'^' + body[1:] if body.startswith('!') else body}])"
        return re.escape(t)
    return _GLOB_TOK_RE.sub(_rep, seg)


def _glob_to_regex(pat: str) -> re.Pattern:
    segs: List[str] = []
    for s in (x for x in pat.split("/") if x):
        if not (s == "**" and segs and segs[-1] == "**"):
            segs.append(s)
    if not segs:
        return re.compile("^$")
    parts, n = [], len(segs)
    for idx, seg in enumerate(segs):
        if seg == "**":
            parts.append(".*" if n == 1 else ("(?:/.*)?" if idx == n - 1 else ("(?:.+/)?" if idx == 0 else "/(?:.+/)?")))
        else:
            if idx > 0 and segs[idx - 1] != "**":
                parts.append("/")
            parts.append(_seg_glob_to_re(seg))
    return re.compile("^" + "".join(parts) + "$")


def _repeat_quant_end(pat: str, pos: int) -> int:
    if pos >= len(pat):
        return 0
    if pat[pos] in "+*":
        return pos + 1
    if pat[pos] == "{":
        m = _BRACE_QUANT_RE.match(pat, pos)
        if m and (m.group(2) == "" or (m.group(2) is not None and int(m.group(2)) > 1) or (m.group(2) is None and int(m.group(1)) > 1)):
            return m.end()
    return 0


def _validate_grep_pattern(pat: str) -> Optional[str]:
    if len(pat) > MAX_GREP_PATTERN_LEN:
        return f"ERROR: regex pattern too long ({len(pat)} > {MAX_GREP_PATTERN_LEN} chars)"
    stack, i, n = [], 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "\\":
            if i + 1 < n and pat[i + 1] in "123456789": return "ERROR: regex backreferences are not allowed"
            i += 2
        elif ch == "[":
            i += 1 + int(i + 1 < n and pat[i + 1] == "^") + int(i + 1 < n and pat[i + 1] == "]")
            while i < n and pat[i] != "]": i += 2 if pat[i] == "\\" else 1
            i += 1
        elif ch == "(":
            if pat[i : i + 4] == "(?P=": return "ERROR: regex backreferences are not allowed"
            stack.append(False); i += 1
        elif ch == ")":
            inner, outer = (stack.pop() if stack else False), _repeat_quant_end(pat, i + 1)
            if inner and outer: return "ERROR: regex pattern rejected (nested quantifiers / potential ReDoS)"
            if (inner or outer) and stack: stack[-1] = True
            i += 1
        else:
            qend = _repeat_quant_end(pat, i)
            if qend and stack: stack[-1] = True
            i = qend if qend else i + 1
    return None

def _tool_glob(kb_root: Path, args: Dict[str, Any]) -> str:
    pattern = args.get("pattern", "")
    if not isinstance(pattern, str) or not pattern.strip(): return "ERROR: pattern is required"
    pat, root_prefix = pattern.strip(), str(kb_root).rstrip("/") + "/"
    pat = (pat[len(root_prefix) :] if pat.startswith(root_prefix) else pat).lstrip("/")
    if ".." in Path(pat).parts: return "ERROR: '..' is not allowed in glob pattern"
    rx, inc_tr = _glob_to_regex(pat), pat.lower().startswith(".dream/transcripts")
    matches = sorted(rel.as_posix() for _rp, rel in _iter_sandbox_files(kb_root, kb_root, include_transcripts=inc_tr) if rx.match(rel.as_posix()))
    if not matches: return "(no matching files)"
    return "\n".join(matches[:MAX_GLOB_RESULTS] + [f"... ({len(matches) - MAX_GLOB_RESULTS} more files omitted)"]) if len(matches) > MAX_GLOB_RESULTS else "\n".join(matches)

def _tool_grep(kb_root: Path, args: Dict[str, Any]) -> str:
    pattern = args.get("pattern", "")
    if not isinstance(pattern, str) or not pattern: return "ERROR: pattern is required"
    pat_err = _validate_grep_pattern(pattern)
    if pat_err: return pat_err
    raw_path = args.get("path", "") or ""
    max_matches = max(1, min(dream_io.safe_int(args.get("max_matches", MAX_GREP_MATCHES), MAX_GREP_MATCHES), 200))
    try: regex = re.compile(pattern, 0 if bool(args.get("case_sensitive", True)) else re.IGNORECASE)
    except re.error as exc: return f"ERROR: invalid regex ({exc}); escape special characters or pass literal text"
    single_file = False
    if raw_path:
        target, err = _resolve_sandbox_path(kb_root, raw_path, write=False, allow_dir=True)
        if err or target is None: return f"ERROR: {err}"
        if not target.exists(): return f"ERROR: path not found: {raw_path}"
        if target.is_file():
            single_file, files = True, [(target, target.relative_to(kb_root))]
        else:
            rd = target.relative_to(kb_root).parts
            files = list(_iter_sandbox_files(kb_root, target, include_transcripts=len(rd) >= 2 and rd[0].lower() == ".dream" and rd[1].lower() == "transcripts"))
    else:
        files = list(_iter_sandbox_files(kb_root, kb_root, include_transcripts=False))
    size_cap, hits, truncated = (MAX_GREP_SINGLE_FILE_BYTES if single_file else MAX_GREP_SCAN_FILE_BYTES), [], False
    for fp, rel in sorted(files, key=lambda item: item[1].as_posix()):
        try:
            st_size = fp.stat().st_size
            if st_size > size_cap:
                if single_file: return f"ERROR: file too large for grep ({st_size} bytes > {size_cap} bytes); use read_file pagination"
                continue
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel_posix = rel.as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append(f"{rel_posix}:{lineno}: {line[:300]}{'...' if len(line) > 300 else ''}")
                if len(hits) >= max_matches:
                    truncated = True; break
        if truncated: break
    return "(no matches)" if not hits else _truncate("\n".join(hits) + (f"\n... (stopped at {max_matches} matches)" if truncated else ""))

def _tool_read_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path = args.get("path", "")
    target, err = _resolve_sandbox_path(kb_root, raw_path, write=False, allow_dir=False)
    if err or target is None: return f"ERROR: {err}"
    if not target.is_file(): return f"ERROR: file not found: {raw_path}"
    start_line = max(1, dream_io.safe_int(args.get("start_line", 1), 1))
    limit = max(1, min(dream_io.safe_int(args.get("limit", 200), 200), MAX_READ_LINES))
    try:
        sz_err = _check_size(target, MAX_FILE_READ_BYTES, "read")
        if sz_err: return sz_err
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return f"ERROR: failed to read file: {exc}"
    file_sha, lines = dream_io.sha256_bytes(raw_bytes)[:12], raw_bytes.decode("utf-8", errors="replace").splitlines()
    total, rel_posix = len(lines), target.relative_to(kb_root).as_posix()
    if total == 0: return f"[file: {rel_posix} | sha256={file_sha} | 0 lines (empty)]"
    if start_line > total: return f"[file: {rel_posix} | sha256={file_sha} | EOF: start_line={start_line} > total_lines={total}]"
    out_lines, char_count, actual_end = [], 0, start_line - 1
    for i in range(start_line - 1, min(total, start_line - 1 + limit)):
        prefix, raw_line = f"{i + 1}: ", lines[i]
        max_body = max(256, MAX_READ_CHARS - len(prefix) - 64)
        if len(raw_line) > max_body:
            raw_line = raw_line[:max_body] + f" ... [line truncated {len(lines[i]) - max_body} chars]"
        entry = prefix + raw_line
        if out_lines and char_count + len(entry) + 1 > MAX_READ_CHARS:
            break
        out_lines.append(entry)
        char_count += len(entry) + 1
        actual_end = i + 1
    return _truncate(f"[file: {rel_posix} | sha256={file_sha} | lines {start_line}-{actual_end} of {total}]\n" + "\n".join(out_lines))


def _tool_edit_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path, old_s, new_s, rep_all = args.get("path", ""), args.get("old_string"), args.get("new_string"), bool(args.get("replace_all", False))
    if not isinstance(old_s, str) or not old_s:
        return "ERROR: old_string must be a non-empty string"
    if not isinstance(new_s, str):
        return "ERROR: new_string must be a string"
    target, err = _resolve_sandbox_path(kb_root, raw_path, write=True, allow_dir=False)
    if err or target is None:
        return f"ERROR: {err}"
    rel_posix = target.relative_to(kb_root).as_posix()
    with dream_io.file_lock(_edit_lock_path(kb_root, target)):
        if not target.is_file():
            return f"ERROR: file not found: {raw_path}"
        try:
            sz_err = _check_size(target, MAX_FILE_EDIT_BYTES, "edit")
            if sz_err:
                return sz_err
            content = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return f"ERROR: failed to read UTF-8 file: {exc}"
        count = content.count(old_s)
        if count == 0:
            return f"ERROR: old_string not found in {rel_posix}; re-read file and match exact text"
        if count > 1 and not rep_all:
            return f"ERROR: old_string matched {count} times in {rel_posix}; provide more surrounding context or set replace_all=true"
        updated = content.replace(old_s, new_s) if rep_all else content.replace(old_s, new_s, 1)
        try:
            dream_io.atomic_write_text(target, updated)
        except OSError as exc:
            return f"ERROR: failed to write file: {exc}"
    return f"OK: edited {rel_posix} (replacements={count if rep_all else 1}, bytes={len(updated.encode('utf-8'))})"


def _tool_write_file(kb_root: Path, args: Dict[str, Any]) -> str:
    raw_path, content, exp_sha = args.get("path", ""), args.get("content"), args.get("expected_sha256")
    if not isinstance(content, str):
        return "ERROR: content must be a string"
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_FILE_WRITE_BYTES:
        return f"ERROR: content too large to write ({len(encoded)} bytes > {MAX_FILE_WRITE_BYTES} bytes)"
    target, err = _resolve_sandbox_path(kb_root, raw_path, write=True, allow_dir=False)
    if err or target is None:
        return f"ERROR: {err}"
    rel_posix = target.relative_to(kb_root).as_posix()
    with dream_io.file_lock(_edit_lock_path(kb_root, target)):
        existed = target.exists()
        if exp_sha is not None and exp_sha != "":
            if not isinstance(exp_sha, str):
                return "ERROR: expected_sha256 must be a string"
            exp = exp_sha.strip()
            if exp.upper() == "NEW":
                if existed:
                    return f"ERROR: optimistic lock conflict on {rel_posix}: file already exists (expected NEW); read_file and merge first"
            elif not re.fullmatch(r"[0-9a-fA-F]{8,64}", exp):
                return "ERROR: expected_sha256 must be 8-64 hex chars or 'NEW'"
            elif not existed:
                return f"ERROR: optimistic lock conflict on {rel_posix}: file does not exist (expected sha256={exp})"
            else:
                try:
                    cur_sha = dream_io.sha256_bytes(target.read_bytes())
                except OSError as exc:
                    return f"ERROR: failed to hash existing file: {exc}"
                if not cur_sha.startswith(exp.lower()):
                    return f"ERROR: optimistic lock conflict on {rel_posix}: expected sha256={exp}, actual={cur_sha[:12]}; re-read file and merge before overwriting"
        try:
            dream_io.atomic_write_bytes(target, encoded)
        except OSError as exc:
            return f"ERROR: failed to write file: {exc}"
    return f"OK: {'overwrote' if existed else 'created'} {rel_posix} (sha256={dream_io.sha256_bytes(encoded)[:12]}, bytes={len(encoded)})"


def _schema(name: str, desc: str, props: Dict[str, Tuple[str, str]], req: Optional[List[str]] = None) -> Dict[str, Any]:
    params: Dict[str, Any] = {"type": "object", "properties": {k: {"type": t, "description": d} for k, (t, d) in props.items()}}
    if req: params["required"] = req
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    _schema("glob", "Find files in kb_dir matching a relative glob pattern.", {"pattern": ("string", "Relative glob pattern.")}, ["pattern"]),
    _schema("grep", "Regex search in kb_dir or a file/dir (including read-only .dream/transcripts/<file>).", {"pattern": ("string", "Regex."), "path": ("string", "Optional path."), "case_sensitive": ("boolean", "Default true."), "max_matches": ("integer", "Max 200.")}, ["pattern"]),
    _schema("read_file", "Read lines from a kb_dir file or .dream/transcripts/.", {"path": ("string", "File path."), "start_line": ("integer", "1-based start."), "limit": ("integer", "Max 400.")}, ["path"]),
    _schema("edit_file", "Replace exact text in a kb_dir file (no .dream/ or hidden paths).", {"path": ("string", "Target file."), "old_string": ("string", "Exact text."), "new_string": ("string", "Replacement."), "replace_all": ("boolean", "Default false.")}, ["path", "old_string", "new_string"]),
    _schema("write_file", "Create/overwrite a kb_dir file (no .dream/ or hidden paths).", {"path": ("string", "Target file."), "content": ("string", "UTF-8 text."), "expected_sha256": ("string", "Optional sha256 prefix or 'NEW'.")}, ["path", "content"]),
]
_READ_ONLY_TOOLS = frozenset(("glob", "grep", "read_file"))
READ_ONLY_TOOL_SCHEMAS: List[Dict[str, Any]] = [t for t in TOOL_SCHEMAS if t["function"]["name"] in _READ_ONLY_TOOLS]
PROBE_TOOL_SCHEMAS: List[Dict[str, Any]] = [_schema("ping", "No-op probe tool for tool-calling schema check.", {})]
_TOOL_HANDLERS: Dict[str, Callable[[Path, Dict[str, Any]], str]] = {
    "glob": _tool_glob, "grep": _tool_grep, "read_file": _tool_read_file, "edit_file": _tool_edit_file, "write_file": _tool_write_file,
}


def _dispatch_tool(kb_root: Path, name: str, raw_args: Any, *, read_only: bool = False) -> str:
    if read_only and name not in _READ_ONLY_TOOLS:
        return f"ERROR: tool '{name}' is disabled in read-only mode (available: {', '.join(sorted(_READ_ONLY_TOOLS))})"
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
    fn = _TOOL_HANDLERS.get(name)
    return _truncate(fn(kb_root, args) if fn else f"ERROR: unknown tool '{name}' (available: {', '.join(_TOOL_HANDLERS)})")


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(x["text"] for x in content if isinstance(x, dict) and isinstance(x.get("text"), str))
    return ""


def _post_and_parse(
    url: str, key: str, payload: Dict[str, Any], timeout: float
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    pu = urllib.parse.urlparse(url)
    if pu.scheme not in ("http", "https") or not pu.netloc:
        return None, None, f"http error: unsupported URL scheme (require http:// or https://): {url}"
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    if key: req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return None, None, f"HTTP {exc.code}: {exc.read(300)!r}"
    except Exception as exc:  # noqa: BLE001
        return None, None, f"http error: {exc}"
    if not isinstance(data, dict):
        return None, None, f"http error: expected JSON object response, got {type(data).__name__}"
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return data, None, "http runner: missing or malformed choices in response"
    msg = choices[0].get("message")
    return (data, msg, None) if isinstance(msg, dict) else (data, None, "http runner: missing or malformed message in response")


def _accumulate_usage(acc: Dict[str, Any], data: Dict[str, Any]) -> None:
    acc["turns"] = int(acc.get("turns", 0)) + 1
    u = data.get("usage")
    if not isinstance(u, dict):
        return
    pt, ct = int(u.get("prompt_tokens") or u.get("input_tokens") or 0), int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    acc["prompt_tokens"] = int(acc.get("prompt_tokens", 0)) + pt
    acc["completion_tokens"] = int(acc.get("completion_tokens", 0)) + ct
    acc["total_tokens"] = int(acc.get("total_tokens", 0)) + int(u.get("total_tokens") or (pt + ct))
    for ck in ("cost_usd", "total_cost_usd", "cost"):
        if u.get(ck) is not None:
            try:
                acc["cost_usd"] = round(float(acc.get("cost_usd", 0.0)) + float(u[ck]), 6)
            except (TypeError, ValueError):
                pass
            break


def _fold_old_reads(
    messages: List[Dict[str, Any]], tool_meta: Dict[int, Tuple[int, str]], turn: int, enabled: bool
) -> Tuple[List[Dict[str, Any]], int]:
    if not enabled:
        return messages, 0
    out, folded = [], 0
    for idx, m in enumerate(messages):
        meta, content = tool_meta.get(idx), m.get("content")
        if (
            meta and m.get("role") == "tool" and meta[1] == "read_file" and isinstance(content, str)
            and (turn - meta[0]) >= FOLD_READ_AFTER_TURNS and len(content) > FOLD_READ_MIN_CHARS and content.startswith("[file: ")
        ):
            out.append({**m, "content": f"[folded earlier read_file {content.splitlines()[0]} ({len(content)} chars); call read_file again if exact lines are needed]"})
            folded += 1
        else:
            out.append(m)
    return out, folded


def run_agent_loop(
    *, url: str, key: str, model: str, prompt: str, kb_dir: Path, timeout: float,
    max_turns: int, fold_reads: bool = True, read_only: bool = False, usage_out: Optional[Dict[str, Any]] = None,
) -> Tuple[int, str, str]:
    kb_root = kb_dir.expanduser().resolve()
    if not kb_root.is_dir():
        return 2, "", f"kb_dir does not exist: {kb_root}"
    sys_prompt = _READ_ONLY_SYSTEM_PROMPT if read_only else _SYSTEM_PROMPT
    active_schemas = READ_ONLY_TOOL_SCHEMAS if read_only else TOOL_SCHEMAS
    messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}]
    tool_meta: Dict[int, Tuple[int, str]] = {}
    usage: Dict[str, Any] = {"turns": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "folded_reads": 0}

    def _finish(rc: int, out_s: str, err_s: str) -> Tuple[int, str, str]:
        if usage_out is not None:
            usage_out.clear()
            usage_out.update(usage)
        return rc, out_s, err_s

    deadline, per_req_cap = time.monotonic() + max(timeout, 1.0), min(max(timeout, 1.0), 180.0)
    for turn in range(1, max_turns + 1):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return _finish(1, "", f"http agent exceeded total timeout ({timeout}s) at turn {turn}")
        req_msgs, folded_now = _fold_old_reads(messages, tool_meta, turn, fold_reads)
        usage["folded_reads"] = max(usage["folded_reads"], folded_now)
        if sum((len(m["content"]) if isinstance(m.get("content"), str) else 0) + (len(json.dumps(m["tool_calls"], ensure_ascii=False)) if isinstance(m.get("tool_calls"), list) else 0) for m in req_msgs) > MAX_CONTEXT_CHARS:
            return _finish(1, "", f"http agent exceeded context size cap ({MAX_CONTEXT_CHARS} chars) at turn {turn}")
        data, msg, err = _post_and_parse(url, key, {"model": model, "messages": req_msgs, "tools": active_schemas, "tool_choice": "auto", "stream": False}, timeout=min(per_req_cap, rem))
        if data is not None:
            _accumulate_usage(usage, data)
        if err or msg is None:
            return _finish(1, "", err or "malformed response")
        text, raw_calls = _extract_text(msg.get("content")), msg.get("tool_calls")
        if raw_calls is not None and not isinstance(raw_calls, list):
            return _finish(1, "", f"http agent: malformed tool_calls type ({type(raw_calls).__name__})")
        if not raw_calls:
            return _finish(0, text, "") if text.strip() else _finish(1, "", "http agent: empty content and no tool_calls in response")
        normalized, dispatches = [], []
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            tc_id, fn = str(tc.get("id") or f"call_{turn}_{idx}"), tc.get("function")
            if isinstance(fn, dict):
                fn_name, fn_args = str(fn.get("name") or ""), fn.get("arguments", "{}")
                arg_str, early_err = (fn_args if isinstance(fn_args, str) else json.dumps(fn_args, ensure_ascii=False)), None
            else:
                fn_name, fn_args, arg_str, early_err = "", "{}", "{}", "ERROR: malformed tool_call.function (expected object)"
            normalized.append({"id": tc_id, "type": "function", "function": {"name": fn_name, "arguments": arg_str}})
            if len(dispatches) >= MAX_TOOL_CALLS_PER_TURN:
                early_err = f"ERROR: too many tool calls in one turn (limit={MAX_TOOL_CALLS_PER_TURN}); batch fewer calls"
            dispatches.append((tc_id, fn_name, fn_args, early_err))
        if not normalized:
            return _finish(1, "", "http agent: tool_calls contained no valid call objects")
        messages.append({"role": "assistant", "content": text, "tool_calls": normalized})
        for tc_id, fn_name, fn_args, early_err in dispatches:
            tool_meta[len(messages)] = (turn, fn_name)
            messages.append({"role": "tool", "tool_call_id": tc_id, "content": early_err or _dispatch_tool(kb_root, fn_name, fn_args, read_only=read_only)})
    return _finish(1, "", f"http agent exceeded max_turns ({max_turns}) without finishing")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="OpenAI-compatible HTTP runner.")
    for flag, kw in (
        ("--url", {"required": True}), ("--key", {"default": ""}), ("--model", {"required": True}),
        ("--timeout", {"type": float, "default": 600.0}), ("--kb-dir", {"default": ""}),
        ("--max-turns", {"type": int, "default": 32}), ("--probe-tools", {"action": "store_true"}),
        ("--no-fold-reads", {"action": "store_true"}), ("--read-only", {"action": "store_true"}),
        ("--usage-file", {"default": ""}),
    ):
        ap.add_argument(flag, **kw)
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
            url=a.url, key=api_key, model=a.model, prompt=prompt, kb_dir=Path(a.kb_dir),
            timeout=a.timeout, max_turns=max(1, a.max_turns), fold_reads=not a.no_fold_reads,
            read_only=a.read_only, usage_out=usage_stats,
        )
        if a.usage_file:
            try:
                dream_io.atomic_write_text(Path(a.usage_file), json.dumps(usage_stats, ensure_ascii=False) + "\n")
            except OSError:
                pass
        if err: print(err, file=sys.stderr)
        if out: sys.stdout.write(out)
        return rc
    payload: Dict[str, Any] = {"model": a.model, "messages": [{"role": "user", "content": prompt}], "stream": False}
    if a.probe_tools:
        payload.update({"tools": PROBE_TOOL_SCHEMAS, "tool_choice": "auto"})
    _, msg, err = _post_and_parse(a.url, api_key, payload, timeout=a.timeout)
    if err or msg is None:
        print(err or "http error", file=sys.stderr)
        return 1
    text = _extract_text(msg.get("content"))
    if not text and not (a.probe_tools and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]):
        print("http runner: empty content in response", file=sys.stderr)
        return 1
    sys.stdout.write(text or "OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
