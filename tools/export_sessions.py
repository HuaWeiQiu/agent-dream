#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多源 Agent 会话导出器 v1（纯标准库，零外部依赖）。

把本机不同 AI Agent 运行时的会话记录统一导出为纯文本 transcript，
落盘到 `$KB_DIR/.dream/transcripts/`，供 `prompts/analyzer.zh.md` 蒸馏与
`tools/validate.py` 原文溯源校验使用。

核心机制：
  1. 防重复：state.json 维护会话级游标（turn_count + sha256），未变化跳过，
     长会话续聊仅增量导出新增轮次（附 1 轮前文锚点），自动跳过自蒸馏/sidechain/fork 前缀。
  2. 防半成品：默认 30 分钟冷静期（--min-idle-minutes），不导正在进行中的活跃会话。
  3. 控 Token：最大回看天数（默认 7 天）+ 单次会话数/预估 Token 上限 + 低价值/纯报错会话过滤
     + 工具输出压缩折叠 + 超大会话按 turn 边界自动分片（.part1ofN）。
  4. 稳落盘与安全：导出期自动脱敏密钥（sk-/ghp_/AKIA/私钥）+ .dream/pending.json 待蒸馏队列
     + .dream/ignore 忽略规则。
  5. 准分类：结合 cwd 与可选 .dream/projects.json 注入 PROJECT_HINT 与 TARGET_DIR。
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
from dream_config import default_int, resolve_kb_dir  # noqa: E402  默认值与 KB 路径唯一来源

SUPPORTED_SOURCES = ("alma", "claude", "codex", "antigravity", "kimi", "dsh", "zcode", "cursor")
DEFAULT_MAX_TOOL_CHARS = 1200
DEFAULT_MAX_BYTES = default_int("MAX_BYTES")
DEFAULT_MIN_IDLE_MINUTES = default_int("MIN_IDLE_MINUTES")
DEFAULT_MAX_LOOKBACK_DAYS = default_int("MAX_LOOKBACK_DAYS")
DEFAULT_MAX_SESSIONS = default_int("MAX_SESSIONS")
DEFAULT_MAX_EST_TOKENS = default_int("MAX_EST_TOKENS")
DEFAULT_MAX_SINGLE_SESSION_TOKENS = default_int("MAX_SINGLE_SESSION_TOKENS")
DEFAULT_MIN_TURNS = 2
DEFAULT_MIN_CHARS = 300
DEFAULT_CONTEXT_OVERLAP = 1

SELF_DISTILL_MARKERS = (
    "你是记忆维护与组织代理",
    "你是记忆目录收尾员",
    "prompts/analyzer.zh.md",
    "prompts/organizer.zh.md",
    "analyzer_system.md",
    "organizer_system.md",
)

API_ERROR_PATTERNS = (
    re.compile(r"API Error:\s*Request rejected", re.IGNORECASE),
    re.compile(r"\b(429|502|503|504)\b.*(rate limit|quota|timeout|限额|上限|rejected)", re.IGNORECASE),
    re.compile(r"您已达到每周/每月使用上限"),
)

REDACT_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    # 私钥 PEM 块：[A-Z0-9 ]* + IGNORECASE 覆盖 RSA/EC/DSA/OPENSSH/PKCS#8(裸 PRIVATE KEY)/ENCRYPTED 等形态；
    # "PRIVATE KEY BLOCK" 补 PGP 形态（"-----BEGIN PGP PRIVATE KEY BLOCK-----"）。
    # 末尾 (?:-----END ...-----|$) 兜底吞掉只有 BEGIN 没有 END 的截断半块，防止剩余 base64 行漏网。
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
            r"[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|$)",
            re.IGNORECASE,
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    # JWT：eyJ 开头（'{"' 的 base64）三段式 xxx.yyy.zzz；header/payload 每段 ≥10 字符防误杀普通 base64，
    # 签名段 ≥4 字符且可选（真实泄漏出现过换行截断只剩 header.payload 两段的 token，2026-12-01 dsh
    # notifications/stream?token=eyJ... 案），结尾 \.? 兼容 alg=none 的空签名尾点。
    (
        re.compile(
            r"(?<![A-Za-z0-9_.-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r"(?:\.[A-Za-z0-9_-]{4,})?\.?(?![A-Za-z0-9_-])"
        ),
        "[REDACTED:JWT]",
    ),
    # Bearer token：Authorization: Bearer <token>；要求凭证段含数字（真实 token 几乎必混数字，
    # 纯单词如 "Bearer local-test-key" 是测试桩不算密钥），≥16 字符，URL-safe base64/HEX 字符集。
    (
        re.compile(r"(?i)\bbearer\s+(?=[a-z0-9._~+/=-]*[0-9])[a-z0-9._~+/=-]{16,}"),
        "[REDACTED:BEARER_TOKEN]",
    ),
    # GitHub token 全家族：gho_(OAuth)/ghu_(user)/ghs_(server)/ghr_(refresh)/ghp_(classic PAT)。
    (
        re.compile(r"(?<![A-Za-z0-9])gh[ousr]_[A-Za-z0-9]{20,}"),
        "[REDACTED:GH_TOKEN]",
    ),
    # GitHub fine-grained PAT：github_pat_ 前缀 + 长 base62。
    (
        re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"),
        "[REDACTED:GH_PAT]",
    ),
    # GitLab PAT：glpat- 前缀。
    (
        re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"),
        "[REDACTED:GITLAB_TOKEN]",
    ),
    # Slack token：xoxb-(bot)/xoxa-(app)/xoxp-(legacy user)/xoxr-(refresh)/xoxs-(signing secret)。
    (
        re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"),
        "[REDACTED:SLACK_TOKEN]",
    ),
    # Slack incoming webhook URL：hooks.slack.com/services/T.../B.../<secret>。
    (
        re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]+"),
        "[REDACTED:SLACK_WEBHOOK]",
    ),
    # Google API key：AIza 前缀 + 35 位 base64url。
    (
        re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}"),
        "[REDACTED:GOOGLE_API_KEY]",
    ),
    # Stripe：sk_live_(secret)/rk_live_(restricted)。
    (
        re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_live_[A-Za-z0-9]{16,}"),
        "[REDACTED:STRIPE_KEY]",
    ),
    # Anthropic/新型 sk- 前缀（放在泛化 sk- 之前）：sk-ant-/sk-proj-/sk-svcacct-/sk-admin-。
    (
        re.compile(r"(?<![A-Za-z0-9])sk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9-]{16,}"),
        "[REDACTED:SK_KEY]",
    ),
    # OpenAI/通用 sk- 前缀密钥（原有形态保留）。
    (
        re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{16,}"),
        "[REDACTED:SK_KEY]",
    ),
    # ghp_ 单列保留（与 gh[ousr]_ 等价但保底，防未来家族正则被改窄）。
    (
        re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{20,}"),
        "[REDACTED:GHP_TOKEN]",
    ),
    # AWS access key id（原有形态保留）。
    (
        re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
        "[REDACTED:AWS_KEY]",
    ),
)

CODEX_BOILERPLATE_PREFIXES = (
    "<environment_context>",
    "<skills_instructions>",
    "<permissions instructions>",
    "# AGENTS.md instructions",
)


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
    skipped: List[Tuple[str, str, str]]  # (source, session_id, reason)
    deferred: List[Tuple[str, str, str]]  # (source, session_id, reason)
    effective_since: Optional[datetime.datetime]


# ---------------------------------------------------------------------------
# Paths, state, config helpers
# ---------------------------------------------------------------------------

def default_kb_dir() -> Path:
    return resolve_kb_dir()


def default_source_roots() -> Dict[str, Path]:
    home = Path.home()
    return {
        "claude": Path(os.environ.get("CLAUDE_PROJECTS_DIR") or (home / ".claude" / "projects")).expanduser(),
        "codex": Path(os.environ.get("CODEX_SESSIONS_DIR") or (home / ".codex" / "sessions")).expanduser(),
        "antigravity": Path(os.environ.get("ANTIGRAVITY_BRAIN_DIR") or (home / ".gemini" / "antigravity" / "brain")).expanduser(),
        "kimi": Path(os.environ.get("KIMI_SESSIONS_DIR") or (home / ".kimi-code" / "sessions")).expanduser(),
        "dsh": Path(os.environ.get("DSH_SESSIONS_DIR") or (home / ".dsh" / "sessions")).expanduser(),
        "zcode": Path(os.environ.get("ZCODE_DB_PATH") or (home / ".zcode" / "cli" / "db" / "db.sqlite")).expanduser(),
        "cursor": Path(os.environ.get("CURSOR_PROJECTS_DIR") or (home / ".cursor" / "projects")).expanduser(),
    }


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_json_file(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_file(path: Path, data) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def parse_iso_dt(raw: str) -> Optional[datetime.datetime]:
    if not raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.astimezone()
    except Exception:
        return None


def file_mtime(path: Path) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone()


def safe_slug(raw: str, max_len: int = 24) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    return (cleaned[:max_len] or "session").strip("-")


def estimate_tokens(text: str) -> int:
    # Conservative estimate for mixed Chinese/English technical logs (~3 UTF-8 bytes / token)
    return max(1, len(text.encode("utf-8")) // 3)


def redact_secrets(text: str) -> str:
    out = text
    for pattern, repl in REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def compress_tool_text(text: str, limit: int) -> str:
    """Fold consecutive duplicate lines and truncate oversized tool output."""
    lines = text.strip().splitlines()
    folded: List[str] = []
    prev: Optional[str] = None
    repeat = 0
    for line in lines:
        if line == prev:
            repeat += 1
            continue
        if repeat > 0:
            folded.append(f"... [previous line repeated {repeat} more time(s)]")
            repeat = 0
        folded.append(line)
        prev = line
    if repeat > 0:
        folded.append(f"... [previous line repeated {repeat} more time(s)]")
    joined = "\n".join(folded).strip()
    if len(joined) <= limit:
        return joined
    return joined[:limit].rstrip() + f"\n... [truncated {len(joined) - limit} chars]"


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n... [truncated {len(text) - limit} chars]"


def load_ignore_patterns(kb_dir: Path) -> List[str]:
    p = kb_dir / ".dream" / "ignore"
    if not p.is_file():
        return []
    out: List[str] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def is_ignored(session: SessionRecord, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    haystacks = [
        session.session_id,
        session.cwd,
        str(session.path),
        f"{session.source}://{session.session_id}",
    ]
    for pat in patterns:
        for h in haystacks:
            if not h:
                continue
            if pat in h or fnmatch.fnmatch(h, pat):
                return True
    return False


def load_project_map(kb_dir: Path) -> Dict[str, str]:
    raw = load_json_file(kb_dir / ".dream" / "projects.json", {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}


def infer_project_and_target(cwd: str, kb_dir: Path, project_map: Dict[str, str]) -> Tuple[str, str]:
    """Derive canonical (project_hint, target_dir) from cwd + .dream/projects.json + existing projects/."""
    norm_cwd = cwd.strip()
    if norm_cwd:
        # 1. Explicit mapping from .dream/projects.json (longest key wins)
        for key in sorted(project_map.keys(), key=len, reverse=True):
            expanded = str(Path(key).expanduser()) if key.startswith("~") else key
            dash_form = expanded.lstrip("/").replace("/", "-")
            if expanded in norm_cwd or key in norm_cwd or (dash_form and dash_form in norm_cwd):
                proj = safe_slug(project_map[key], max_len=48)
                return proj, f"projects/{proj}/"

        # 2. Match against existing folder names in $KB_DIR/projects/
        projects_dir = kb_dir / "projects"
        if projects_dir.is_dir():
            existing = sorted(
                (p.name for p in projects_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=len,
                reverse=True,
            )
            low_cwd = norm_cwd.lower()
            for name in existing:
                if name.lower() in low_cwd:
                    return name, f"projects/{name}/"

        # 3. Fallback: derive from leaf directory name unless it is home/tmp/root
        home_str = str(Path.home())
        cleaned = norm_cwd
        if cleaned.startswith("--") and cleaned.endswith("--") and "/" not in cleaned:
            # DSH workspace slug e.g. --Users-alice-work-demo--
            cleaned = cleaned.strip("-")
            cleaned = re.sub(r"^Users-[^-]+-?", "", cleaned)
        elif cleaned.startswith("-Users-") and "/" not in cleaned:
            # Claude project slug e.g. -Users-alice-work-my-app
            cleaned = re.sub(r"^-Users-[^-]+-", "", cleaned)
        elif cleaned.startswith("Users-") and "/" not in cleaned:
            # Cursor project slug e.g. Users-alice-work-desktop-app
            cleaned = re.sub(r"^Users-[^-]+-", "", cleaned)
        elif cleaned.startswith("wd_") and "/" not in cleaned:
            # Kimi workspace id e.g. wd_my-app_4ad1e22cc695
            cleaned = re.sub(r"^wd_", "", cleaned)
            cleaned = re.sub(r"_[0-9a-f]{8,}$", "", cleaned)
        if cleaned not in ("", "/", home_str, "/tmp", "/private/tmp", "empty-window"):
            leaf = Path(cleaned).name if "/" in cleaned else cleaned
            if leaf and leaf not in (Path.home().name, "tmp", "Desktop", "Downloads", "Documents", "default", "empty-window"):
                proj = safe_slug(leaf.lower(), max_len=48)
                return proj, f"projects/{proj}/"

    return "general", "lessons/"


# ---------------------------------------------------------------------------
# Session parsers
# ---------------------------------------------------------------------------

def _extract_typed_blocks(
    content,
    max_tool_chars: int,
    skip_system_reminder: bool = False,
) -> List[Tuple[str, str]]:
    """Extract ordered (kind, text) blocks where kind is 'text' or 'tool'."""
    if isinstance(content, str):
        t = content.strip()
        if t and not (skip_system_reminder and t.startswith("<system-reminder>")):
            return [("text", t)]
        return []
    if not isinstance(content, list):
        return []
    blocks: List[Tuple[str, str]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("text", "input_text", "output_text"):
            t = str(block.get("text", "")).strip()
            if t and not (skip_system_reminder and t.startswith("<system-reminder>")):
                blocks.append(("text", t))
        elif btype == "tool_use":
            name = block.get("name", "tool")
            inp = json.dumps(block.get("input", {}), ensure_ascii=False)
            blocks.append(("tool", f"[tool_use: {name}] {truncate(inp, 360)}"))
        elif btype == "tool_result":
            rc = block.get("content", "")
            if isinstance(rc, list):
                rc = "\n".join(str(x.get("text", "")) for x in rc if isinstance(x, dict))
            rc_str = str(rc).strip()
            if rc_str:
                blocks.append(("tool", f"[tool_result]\n{compress_tool_text(rc_str, max_tool_chars)}"))
    return blocks


def _emit_role_turns(
    turns: List[Turn],
    role: str,
    sent_at: str,
    blocks: List[Tuple[str, str]],
    clean_cursor_user: bool = False,
) -> None:
    """Emit Turn records while separating tool_result blocks out of user turns.

    Separating tool blocks into explicit `tool_result` turns with `[trust=tool]`
    eliminates blank-line boundary leaks when a provider embeds tool outputs
    inside `role="user"` messages (e.g. Claude / Kimi / DSH / Cursor).
    """
    if not blocks:
        return
    if role.strip().lower() != "user":
        text = "\n".join(txt for _, txt in blocks)
        if text:
            turns.append(Turn(role=role, sent_at=sent_at, text=text))
        return

    grouped: List[Tuple[str, List[str]]] = []
    for kind, txt in blocks:
        if grouped and grouped[-1][0] == kind:
            grouped[-1][1].append(txt)
        else:
            grouped.append((kind, [txt]))

    for kind, parts in grouped:
        joined = "\n".join(parts)
        ts = sent_at
        if kind == "tool":
            turns.append(Turn(role="tool_result", sent_at=ts, text=joined, trust_override="tool"))
        else:
            if clean_cursor_user:
                extracted_ts, joined = _clean_cursor_user_text(joined)
                if extracted_ts and not ts:
                    ts = extracted_ts
            if joined:
                turns.append(Turn(role="user", sent_at=ts, text=joined))


def _extract_claude_content_with_kinds(content, max_tool_chars: int) -> Tuple[List[str], bool, bool]:
    blocks = _extract_typed_blocks(content, max_tool_chars=max_tool_chars, skip_system_reminder=False)
    parts = [txt for _, txt in blocks]
    has_text = any(k == "text" for k, _ in blocks)
    has_tool = any(k == "tool" for k, _ in blocks)
    return parts, has_text, has_tool


def _extract_claude_content(content, max_tool_chars: int) -> List[str]:
    parts, _, _ = _extract_claude_content_with_kinds(content, max_tool_chars)
    return parts


def parse_claude_session(
    path: Path,
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
    include_sidechain: bool = False,
) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    cwd = path.parent.name
    session_id = path.stem

    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("isMeta"):
                continue
            if not include_sidechain and rec.get("isSidechain"):
                continue
            if rec.get("sessionId"):
                session_id = str(rec["sessionId"])
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
            rtype = rec.get("type")
            if rtype not in ("user", "assistant"):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or rtype)
            blocks = _extract_typed_blocks(msg.get("content"), max_tool_chars=max_tool_chars, skip_system_reminder=False)
            if not blocks:
                continue
            _emit_role_turns(turns, role, str(rec.get("timestamp", "")), blocks)

    if not turns:
        return None
    return SessionRecord(
        source="claude",
        session_id=session_id,
        path=path,
        mtime=file_mtime(path),
        cwd=cwd,
        turns=turns,
    )


def _extract_codex_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("input_text", "output_text", "text"):
            t = str(item.get("text", "")).strip()
            if t and not any(t.startswith(p) for p in CODEX_BOILERPLATE_PREFIXES):
                parts.append(t)
    return "\n".join(parts).strip()


def parse_codex_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    cwd = ""
    session_id = path.stem
    forked_from_id = ""

    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = rec.get("type")
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue
            ts = str(rec.get("timestamp", ""))

            if rtype == "session_meta":
                session_id = str(payload.get("session_id") or payload.get("id") or session_id)
                if payload.get("cwd"):
                    cwd = str(payload["cwd"])
                if payload.get("forked_from_id"):
                    forked_from_id = str(payload["forked_from_id"])
                continue
            if rtype == "turn_context" and payload.get("cwd") and not cwd:
                cwd = str(payload["cwd"])
                continue
            if rtype != "response_item":
                continue

            ptype = payload.get("type")
            if ptype == "message":
                role = str(payload.get("role", ""))
                if role not in ("user", "assistant"):
                    continue
                text = _extract_codex_text(payload.get("content"))
                if text:
                    turns.append(Turn(role=role, sent_at=ts, text=text))
            elif ptype == "function_call":
                name = str(payload.get("name", "tool"))
                args = str(payload.get("arguments", ""))
                turns.append(Turn(role="tool_call", sent_at=ts, text=f"[{name}] {truncate(args, 360)}"))
            elif ptype == "function_call_output":
                out = str(payload.get("output", "")).strip()
                if out:
                    turns.append(Turn(role="tool_result", sent_at=ts, text=compress_tool_text(out, max_tool_chars)))

    if not turns:
        return None
    return SessionRecord(
        source="codex",
        session_id=session_id,
        path=path,
        mtime=file_mtime(path),
        cwd=cwd,
        turns=turns,
        forked_from_id=forked_from_id,
    )


def parse_antigravity_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    turns: List[Turn] = []
    conv_id = path.parent.parent.parent.name if len(path.parents) >= 3 else path.stem

    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = rec.get("type")
            source = rec.get("source")
            ts = str(rec.get("created_at", ""))

            if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
                text = str(rec.get("content", "")).strip()
                if text:
                    turns.append(Turn(role="user", sent_at=ts, text=text))
            elif rtype == "PLANNER_RESPONSE":
                parts: List[str] = []
                for key in ("response", "content"):
                    val = str(rec.get(key, "")).strip()
                    if val:
                        parts.append(val)
                tcalls = rec.get("tool_calls")
                if isinstance(tcalls, list):
                    for tc in tcalls:
                        if isinstance(tc, dict):
                            name = tc.get("name") or tc.get("tool") or "tool"
                            args = tc.get("arguments") or tc.get("args") or ""
                            args_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                            parts.append(f"[tool_call: {name}] {truncate(args_s, 360)}")
                if parts:
                    turns.append(Turn(role="assistant", sent_at=ts, text="\n".join(parts)))
            elif rtype == "GENERIC" and source == "MODEL":
                text = str(rec.get("content", "")).strip()
                if text:
                    turns.append(Turn(role="tool_result", sent_at=ts, text=compress_tool_text(text, max_tool_chars)))

    if not turns:
        return None
    return SessionRecord(
        source="antigravity",
        session_id=conv_id,
        path=path,
        mtime=file_mtime(path),
        cwd="",
        turns=turns,
    )


def _ms_to_iso(ms_val) -> str:
    try:
        v = float(ms_val)
        if v > 1e12:
            v /= 1000.0
        return datetime.datetime.fromtimestamp(v, tz=datetime.timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return ""


def _extract_generic_blocks(content, max_tool_chars: int, skip_system_reminder: bool = True) -> List[str]:
    return [
        txt
        for _, txt in _extract_typed_blocks(
            content,
            max_tool_chars=max_tool_chars,
            skip_system_reminder=skip_system_reminder,
        )
    ]


def parse_kimi_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    """Parse Kimi Code wire.jsonl (~/.kimi-code/sessions/<ws>/<session>/agents/main/wire.jsonl)."""
    turns: List[Turn] = []
    # Path layout: .../<workspaceId>/<session_xxx>/agents/main/wire.jsonl
    session_id = path.parent.parent.parent.name if len(path.parents) >= 4 else path.stem
    cwd = path.parent.parent.parent.parent.name if len(path.parents) >= 5 else ""
    last_sig: Optional[Tuple[str, str]] = None

    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = rec.get("type")
            if rtype == "runtime.set_binding" and rec.get("workspaceId"):
                cwd = str(rec["workspaceId"])
                continue
            if rtype not in ("agent.message.appended", "context.append_message"):
                continue

            msg = rec.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("message"), dict):
                msg = msg["message"]
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", ""))
            if role not in ("user", "assistant", "tool"):
                continue
            blocks = _extract_typed_blocks(
                msg.get("content"), max_tool_chars=max_tool_chars, skip_system_reminder=True
            )
            if not blocks:
                continue
            text_preview = "\n".join(txt for _, txt in blocks)
            eff_role = "tool_result" if role == "tool" else role
            sig = (eff_role, text_preview[:120])
            if sig == last_sig:
                continue  # wire.jsonl may emit both context.append_message and agent.message.appended
            last_sig = sig
            ts = _ms_to_iso(rec.get("time"))
            if role == "tool":
                turns.append(
                    Turn(
                        role="tool_result",
                        sent_at=ts,
                        text=compress_tool_text(text_preview, max_tool_chars),
                        trust_override="tool",
                    )
                )
            else:
                _emit_role_turns(turns, role, ts, blocks)

    if not turns:
        return None
    return SessionRecord(
        source="kimi",
        session_id=session_id,
        path=path,
        mtime=file_mtime(path),
        cwd=cwd,
        turns=turns,
    )


def _iter_jsonl_lines(path: Path) -> Iterable[str]:
    if path.suffix == ".zstd" or path.name.endswith(".jsonl.zstd"):
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            return
        proc = subprocess.Popen(
            [zstd_bin, "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                yield line
        finally:
            proc.stdout.close()
            proc.wait()
    else:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line


def parse_dsh_session(
    path: Path,
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
    include_sidechain: bool = False,
) -> Optional[SessionRecord]:
    """Parse DeepSeek Harness session.v4.jsonl(.zstd)."""
    turns: List[Turn] = []
    session_id = path.parent.name if path.name.startswith("session.") else path.stem
    cwd = path.parent.parent.name if len(path.parents) >= 3 else ""

    for line in _iter_jsonl_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        rtype = rec.get("type")
        if rtype == "session":
            if rec.get("id"):
                session_id = str(rec["id"])
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
            if not include_sidechain and int(rec.get("delegationDepth") or 0) > 0:
                return None
            continue

        data = rec.get("data")
        if not isinstance(data, dict):
            continue
        ts = _ms_to_iso(rec.get("time"))

        if rtype == "user/message":
            blocks = _extract_typed_blocks(
                data.get("content"), max_tool_chars=max_tool_chars, skip_system_reminder=True
            )
            if blocks:
                _emit_role_turns(turns, "user", ts, blocks)
        elif rtype == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            parts = _extract_generic_blocks(msg.get("content"), max_tool_chars=max_tool_chars)
            if parts:
                turns.append(Turn(role="assistant", sent_at=ts, text="\n".join(parts)))
        elif rtype == "tool/call":
            name = str(data.get("name", "tool"))
            args = str(data.get("arguments", ""))
            turns.append(Turn(role="tool_call", sent_at=ts, text=f"[{name}] {truncate(args, 360)}"))
        elif rtype == "tool/result":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            parts = _extract_generic_blocks(msg.get("content"), max_tool_chars=max_tool_chars)
            if parts:
                turns.append(
                    Turn(role="tool_result", sent_at=ts, text=compress_tool_text("\n".join(parts), max_tool_chars))
                )

    if not turns:
        return None
    return SessionRecord(
        source="dsh",
        session_id=session_id,
        path=path,
        mtime=file_mtime(path),
        cwd=cwd,
        turns=turns,
    )


def discover_zcode_sessions(
    db_path: Path,
    effective_since: Optional[datetime.datetime],
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
    include_sidechain: bool = False,
) -> List[Tuple[datetime.datetime, Optional[SessionRecord], str]]:
    """Read ZCode sessions from ~/.zcode/cli/db/db.sqlite (read-only)."""
    if not db_path.is_file():
        return []
    out: List[Tuple[datetime.datetime, Optional[SessionRecord], str]] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT id, directory, parent_id, time_updated, time_deleted FROM session ORDER BY time_updated DESC"
        ).fetchall()
        for sid, directory, parent_id, time_updated, time_deleted in rows:
            if time_deleted is not None:
                continue
            if not include_sidechain and parent_id:
                continue
            if not time_updated:
                continue
            mt = datetime.datetime.fromtimestamp(float(time_updated) / 1000.0).astimezone()
            if effective_since is not None and mt <= effective_since:
                continue

            turns: List[Turn] = []
            msg_rows = conn.execute(
                """
                SELECT m.time_created, m.data, p.data
                FROM message m
                JOIN part p ON p.message_id = m.id
                WHERE m.session_id = ?
                ORDER BY m.time_created, m.sequence, p.time_created, p.sequence
                """,
                (sid,),
            ).fetchall()

            for m_ts, m_raw, p_raw in msg_rows:
                try:
                    md = json.loads(m_raw)
                    pd = json.loads(p_raw)
                except Exception:
                    continue
                if pd.get("synthetic"):
                    continue
                if isinstance(md.get("metadata"), dict) and md["metadata"].get("visibility") == "model-only":
                    continue
                role = str(md.get("role", ""))
                if role not in ("user", "assistant"):
                    continue
                ptype = pd.get("type")
                ts = _ms_to_iso(m_ts)
                if ptype == "text":
                    t = str(pd.get("text", "")).strip()
                    if t:
                        turns.append(Turn(role=role, sent_at=ts, text=t))
                elif ptype == "tool":
                    tname = str(pd.get("tool", "tool"))
                    state = pd.get("state") if isinstance(pd.get("state"), dict) else {}
                    tinp = state.get("input")
                    tout = state.get("output") or state.get("error")
                    if tinp is not None:
                        inp_s = tinp if isinstance(tinp, str) else json.dumps(tinp, ensure_ascii=False)
                        turns.append(Turn(role="tool_call", sent_at=ts, text=f"[{tname}] {truncate(inp_s, 360)}"))
                    if tout:
                        out_s = tout if isinstance(tout, str) else json.dumps(tout, ensure_ascii=False)
                        turns.append(Turn(role="tool_result", sent_at=ts, text=compress_tool_text(out_s, max_tool_chars)))

            rec = (
                SessionRecord(
                    source="zcode",
                    session_id=str(sid),
                    path=db_path,
                    mtime=mt,
                    cwd=str(directory or ""),
                    turns=turns,
                )
                if turns
                else None
            )
            out.append((mt, rec, str(sid)))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return out


CURSOR_TS_RE = re.compile(r"<timestamp>(.*?)</timestamp>", re.DOTALL)
CURSOR_USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
CURSOR_IMAGE_FILES_RE = re.compile(r"\[Image\]\s*<image_files>.*?</image_files>\s*", re.DOTALL)


def _clean_cursor_user_text(raw: str) -> Tuple[str, str]:
    """Extract optional <timestamp> and unwrap <user_query> wrapper from Cursor transcripts."""
    ts = ""
    m_ts = CURSOR_TS_RE.search(raw)
    if m_ts:
        ts = m_ts.group(1).strip()
        raw = CURSOR_TS_RE.sub("", raw)
    raw = CURSOR_IMAGE_FILES_RE.sub("", raw)
    m_q = CURSOR_USER_QUERY_RE.search(raw)
    if m_q:
        body = m_q.group(1).strip()
    else:
        body = raw.strip()
    return ts, body


def parse_cursor_session(path: Path, max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS) -> Optional[SessionRecord]:
    """Parse Cursor agent transcript JSONL (~/.cursor/projects/<proj>/agent-transcripts/<sid>/<sid>.jsonl)."""
    turns: List[Turn] = []
    session_id = path.stem
    # Layout: .../<proj>/agent-transcripts/<sid>/<sid>.jsonl (or .../subagents/<subid>.jsonl)
    cwd = ""
    for idx, part in enumerate(path.parts):
        if part == "agent-transcripts" and idx > 0:
            cwd = path.parts[idx - 1]
            break

    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = str(rec.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            blocks = _extract_typed_blocks(
                msg.get("content"), max_tool_chars=max_tool_chars, skip_system_reminder=True
            )
            if not blocks:
                continue
            ts = str(rec.get("timestamp") or "")
            _emit_role_turns(turns, role, ts, blocks, clean_cursor_user=(role == "user"))

    if not turns:
        return None
    return SessionRecord(
        source="cursor",
        session_id=session_id,
        path=path,
        mtime=file_mtime(path),
        cwd=cwd,
        turns=turns,
    )


def _alma_thread_mtime(meta: dict) -> Optional[datetime.datetime]:
    """Parse Alma thread updatedAt/createdAt (ISO-8601 or epoch ms/s) to tz-aware datetime."""
    for key in ("updatedAt", "createdAt"):
        raw = meta.get(key)
        if isinstance(raw, str) and raw.strip():
            dt = parse_iso_dt(raw.strip())
            if dt is not None:
                return dt
        elif isinstance(raw, (int, float)) and raw > 0:
            ts = float(raw) / 1000.0 if float(raw) > 1e12 else float(raw)
            try:
                return datetime.datetime.fromtimestamp(ts).astimezone()
            except Exception:
                continue
    return None


def _is_alma_heartbeat_title(title: str) -> bool:
    """仅匹配纯心跳线程标题（如 '💓 Heartbeat' / 'Heartbeat'），不误杀 'Fix WebSocket heartbeat timeout'。"""
    s = (title or "").strip()
    return bool(s and re.fullmatch(r"[\W_]*heartbeat[\W_]*", s, re.IGNORECASE))


def _alma_msg_ts(item: dict) -> str:
    msg = item.get("message") if isinstance(item.get("message"), dict) else None
    sources = (item, msg) if msg is not None else (item,)
    for src in sources:
        for key in ("createdAt", "updatedAt"):
            raw = src.get(key)
            if isinstance(raw, str) and raw.strip():
                if parse_iso_dt(raw.strip()) is not None:
                    return raw.strip()
            elif isinstance(raw, (int, float)) and raw > 0:
                return _ms_to_iso(raw)
        ts_raw = src.get("timestamp")
        if isinstance(ts_raw, (int, float)) and ts_raw > 0:
            return _ms_to_iso(ts_raw)
        if isinstance(ts_raw, str) and ts_raw.strip():
            return ts_raw.strip()
    return ""


def _resolve_alma_bin() -> Optional[str]:
    env_bin = os.environ.get("ALMA_BIN")
    if env_bin is not None:
        env_bin = env_bin.strip()
        return env_bin or None
    return shutil.which("alma")


def list_alma_threads(timeout: float = 15.0) -> List[dict]:
    """List Alma threads via `alma threads --json`; returns [] if CLI absent or failing."""
    alma_bin = _resolve_alma_bin()
    if not alma_bin:
        return []
    try:
        proc = subprocess.run(
            [alma_bin, "threads", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict) and isinstance(data.get("threads"), list):
        data = data["threads"]
    if not isinstance(data, list):
        return []
    return [t for t in data if isinstance(t, dict)]


def fetch_alma_messages(
    thread_id: str,
    page_size: int = 100,
    max_pages: int = 50,
    timeout: float = 20.0,
) -> List[dict]:
    """Fetch full active-path message list for an Alma thread with pagination."""
    alma_bin = _resolve_alma_bin()
    if not alma_bin or not thread_id:
        return []
    out: List[dict] = []
    offset = 0
    for _ in range(max_pages):
        try:
            proc = subprocess.run(
                [
                    alma_bin,
                    "thread",
                    "messages",
                    thread_id,
                    str(page_size),
                    "--full",
                    "--offset",
                    str(offset),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []
        if isinstance(data, list):
            out.extend(m for m in data if isinstance(m, dict))
            break
        if not isinstance(data, dict):
            return []
        batch = data.get("messages")
        if not isinstance(batch, list) or not batch:
            break
        out.extend(m for m in batch if isinstance(m, dict))
        if not data.get("hasMore"):
            break
        next_off = data.get("nextOffset")
        if isinstance(next_off, int) and next_off > offset:
            offset = next_off
        else:
            offset += len(batch)
    return out


def parse_alma_messages(
    thread_meta: dict,
    raw_messages: Sequence[dict],
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
) -> Optional[SessionRecord]:
    """Parse Alma thread metadata + Vercel AI SDK v5 message array into SessionRecord."""
    tid = str(thread_meta.get("id") or "").strip()
    if not tid:
        return None
    mt = _alma_thread_mtime(thread_meta) or datetime.datetime.now().astimezone()
    # 仅采纳明确目录路径，不把自由对话标题当作 cwd，防止 infer_project_and_target 误造 projects/<title>/
    cwd = str(thread_meta.get("cwd") or thread_meta.get("workspacePath") or "").strip()
    forked_from_id = str(thread_meta.get("parentThreadId") or "").strip()

    turns: List[Turn] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        msg = item.get("message") if isinstance(item.get("message"), dict) else item
        role = str(msg.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        ts = _alma_msg_ts(item)
        parts = msg.get("parts")
        if isinstance(parts, list) and parts:
            text_buf: List[str] = []

            def _flush_text() -> None:
                if text_buf:
                    joined = "\n".join(text_buf).strip()
                    if joined:
                        turns.append(Turn(role=role, sent_at=ts, text=joined))
                    text_buf.clear()

            for part in parts:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").strip()
                if ptype in ("reasoning", "step-start", "step-finish"):
                    continue
                if ptype in ("text", "input_text", "output_text"):
                    t = str(part.get("text") or "").strip()
                    if t:
                        text_buf.append(t)
                elif ptype.startswith("tool-") or ptype in ("tool-invocation", "dynamic-tool", "tool_use"):
                    _flush_text()
                    tool_name = (
                        ptype[5:]
                        if ptype.startswith("tool-") and ptype != "tool-invocation"
                        else str(part.get("toolName") or part.get("name") or "tool")
                    )
                    inp = part.get("input")
                    if inp is None:
                        inp = part.get("rawInput") if part.get("rawInput") is not None else part.get("args")
                    if inp is not None:
                        inp_s = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
                        turns.append(
                            Turn(
                                role="tool_call",
                                sent_at=ts,
                                text=f"[{tool_name}] {truncate(inp_s, 360)}",
                                trust_override="tool",
                            )
                        )
                    out_pieces: List[str] = []
                    out_val = part.get("output")
                    if out_val is None:
                        out_val = part.get("result")
                    if out_val is not None and out_val != "":
                        out_s = out_val if isinstance(out_val, str) else json.dumps(out_val, ensure_ascii=False)
                        if out_s.strip():
                            out_pieces.append(out_s.strip())
                    err_val = part.get("errorText") or part.get("error")
                    if err_val is not None and str(err_val).strip():
                        err_s = err_val if isinstance(err_val, str) else json.dumps(err_val, ensure_ascii=False)
                        if err_s.strip():
                            out_pieces.append(f"[error] {err_s.strip()}")
                    if out_pieces:
                        turns.append(
                            Turn(
                                role="tool_result",
                                sent_at=ts,
                                text=compress_tool_text("\n".join(out_pieces), max_tool_chars),
                                trust_override="tool",
                            )
                        )
            _flush_text()
        else:
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                turns.append(Turn(role=role, sent_at=ts, text=content.strip()))
            elif isinstance(content, list):
                blocks = _extract_typed_blocks(content, max_tool_chars=max_tool_chars, skip_system_reminder=True)
                if blocks:
                    _emit_role_turns(turns, role, ts, blocks)

    if not turns:
        return None
    return SessionRecord(
        source="alma",
        session_id=tid,
        path=Path(f"alma://{tid}"),
        mtime=mt,
        cwd=cwd,
        turns=turns,
        forked_from_id=forked_from_id,
    )


def fetch_alma_session(
    thread_meta: dict,
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
) -> Optional[SessionRecord]:
    tid = str(thread_meta.get("id") or "").strip()
    if not tid:
        return None
    raw_messages = fetch_alma_messages(tid)
    if not raw_messages:
        return None
    return parse_alma_messages(thread_meta, raw_messages, max_tool_chars=max_tool_chars)


def discover_source_files(source: str, roots: Dict[str, Path], include_sidechain: bool = False) -> List[Path]:
    root = roots[source]
    if not root.is_dir():
        return []
    if source == "claude":
        return sorted(root.glob("*/*.jsonl"))
    if source == "codex":
        return sorted(root.rglob("*.jsonl"))
    if source == "antigravity":
        return sorted(root.glob("*/.system_generated/logs/transcript.jsonl"))
    if source == "kimi":
        return sorted(root.glob("*/*/agents/main/wire.jsonl"))
    if source == "dsh":
        files = list(root.glob("*/*/session.v4.jsonl.zstd")) + list(root.glob("*/*/session.v4.jsonl"))
        return sorted(files)
    if source == "cursor":
        files = list(root.glob("*/agent-transcripts/*/*.jsonl"))
        if include_sidechain:
            files += list(root.glob("*/agent-transcripts/*/subagents/*.jsonl"))
        return sorted(files)
    return []


def parse_session(
    source: str,
    path: Path,
    max_tool_chars: int,
    include_sidechain: bool = False,
) -> Optional[SessionRecord]:
    if source == "claude":
        return parse_claude_session(path, max_tool_chars=max_tool_chars, include_sidechain=include_sidechain)
    if source == "codex":
        return parse_codex_session(path, max_tool_chars=max_tool_chars)
    if source == "antigravity":
        return parse_antigravity_session(path, max_tool_chars=max_tool_chars)
    if source == "kimi":
        return parse_kimi_session(path, max_tool_chars=max_tool_chars)
    if source == "dsh":
        return parse_dsh_session(path, max_tool_chars=max_tool_chars, include_sidechain=include_sidechain)
    if source == "cursor":
        return parse_cursor_session(path, max_tool_chars=max_tool_chars)
    return None


# ---------------------------------------------------------------------------
# Quality, dedup, slicing, chunking
# ---------------------------------------------------------------------------

def turns_fingerprint(turns: Sequence[Turn]) -> str:
    h = hashlib.sha256()
    for t in turns:
        h.update(f"{t.role}|{t.sent_at}|{t.text}\n".encode("utf-8"))
    return h.hexdigest()


def is_self_distillation(turns: Sequence[Turn]) -> bool:
    checked = 0
    for t in turns:
        if t.role != "user":
            continue
        if any(m in t.text for m in SELF_DISTILL_MARKERS):
            return True
        checked += 1
        if checked >= 3:
            break
    return False


def is_error_only_session(turns: Sequence[Turn]) -> bool:
    assistant_turns = [t for t in turns if t.role == "assistant"]
    if not assistant_turns:
        return False
    for t in assistant_turns:
        if not any(pat.search(t.text) for pat in API_ERROR_PATTERNS):
            return False
    return True


def low_value_reason(
    turns: Sequence[Turn],
    min_turns: int,
    min_chars: int,
    is_delta: bool = False,
) -> Optional[str]:
    dialogue = [t for t in turns if t.role in ("user", "assistant")]
    if not dialogue or not any(t.role == "user" for t in dialogue):
        return "no-user-dialogue"
    if is_error_only_session(dialogue):
        return "api-error-only"
    eff_min_turns = 1 if is_delta else min_turns
    eff_min_chars = min(150, min_chars) if is_delta else min_chars
    if len(dialogue) < eff_min_turns:
        return f"too-few-turns ({len(dialogue)}<{eff_min_turns})"
    total_chars = sum(len(t.text) for t in dialogue)
    if total_chars < eff_min_chars:
        return f"too-short ({total_chars}<{eff_min_chars} chars)"
    return None


def select_turn_slice(
    session: SessionRecord,
    prev_cursor: Optional[dict],
    parent_cursor: Optional[dict],
    effective_since: Optional[datetime.datetime],
    context_overlap: int = DEFAULT_CONTEXT_OVERLAP,
) -> Tuple[int, int, int]:
    """Return (render_start_idx, new_start_idx, total_turns).

    - render_start_idx: first turn index to include (may include context overlap anchor)
    - new_start_idx: first truly new turn index
    - total_turns: len(session.turns)
    """
    total = len(session.turns)
    prev_count = 0
    if prev_cursor and isinstance(prev_cursor.get("turn_count"), int):
        prev_count = min(prev_cursor["turn_count"], total)
    elif parent_cursor and isinstance(parent_cursor.get("turn_count"), int):
        # Codex forked session: skip parent's already-distilled prefix
        prev_count = min(parent_cursor["turn_count"], total)

    if prev_count > 0:
        render_start = max(0, prev_count - context_overlap)
        return render_start, prev_count, total

    # Unseen old session revived recently: slice from first turn inside effective_since window
    if effective_since is not None:
        first_in_window: Optional[int] = None
        for idx, t in enumerate(session.turns):
            dt = parse_iso_dt(t.sent_at)
            if dt is not None and dt > effective_since:
                first_in_window = idx
                break
        if first_in_window is not None and first_in_window > 2:
            render_start = max(0, first_in_window - max(2, context_overlap))
            return render_start, first_in_window, total

    return 0, 0, total


_MD_QUOTE_LINE_RE = re.compile(r"(?m)^\s*>")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_TOOL_BLOCK_LINE_RE = re.compile(r"^\[tool(?:_use|_call)?:\s*[^\]]+\]")
_USER_TOOL_BLOCK_RE = re.compile(r"^\[(?:tool_result\]|tool(?:_use|_call)?:\s*[^\]]+\])")
_PARAGRAPH_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n+")
_TOOL_CONTINUATION_RE = re.compile(
    r"^\.\.\.\s*\[(?:truncated \d+ chars|previous line repeated \d+ more time\(s\))\]$"
)
_EXTERNAL_PASTE_MARKERS = (
    "Traceback (most recent call last):",
    "HTTP/1.",
)


def _has_large_code_fence(text: str, min_lines: int = 6) -> bool:
    """Return True if text contains a fenced code block (``` or ~~~) with >= min_lines body lines."""
    fence_char: Optional[str] = None
    fence_len = 0
    body_lines = 0
    for line in text.splitlines():
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                body_lines = 0
        else:
            stripped = line.strip()
            if (
                len(stripped) >= fence_len
                and set(stripped) == {fence_char}
            ):
                if body_lines >= min_lines:
                    return True
                fence_char = None
                fence_len = 0
                body_lines = 0
            else:
                body_lines += 1
    return fence_char is not None and body_lines >= min_lines


def classify_turn_trust(role: str, text: str) -> str:
    """Classify the trust boundary level of a transcript turn.

    - tool / tool_call / tool_result: "tool".
    - user: "tool" when all non-empty blank-line paragraphs start with a tool block marker
      ([tool_result] / [tool:...] / [tool_use:...] / [tool_call:...]); "owner+quoted" when
      mixing user input with tool blocks or containing external quote / large paste markers;
      else "owner".
    - assistant: "tool" when composed solely of compressed [tool:...] / [tool_use:...] / [tool_call:...]
      blocks with no ordinary assistant prose, else "assistant".
    - any other role: "external".
    """
    norm_role = (role or "").strip().lower()
    if norm_role in ("tool", "tool_call", "tool_result"):
        return "tool"

    if norm_role == "user":
        paragraphs = [p.strip() for p in _PARAGRAPH_SPLIT_RE.split(text) if p.strip()]
        if paragraphs:
            tool_flags = [bool(_USER_TOOL_BLOCK_RE.match(p)) for p in paragraphs]
            if all(tool_flags):
                return "tool"
            if any(tool_flags) or any(
                _USER_TOOL_BLOCK_RE.match(ln.strip())
                for ln in text.splitlines()
                if ln.strip()
            ):
                return "owner+quoted"
        if (
            "<pasted_content" in text.lower()
            or _MD_QUOTE_LINE_RE.search(text) is not None
            or any(marker in text for marker in _EXTERNAL_PASTE_MARKERS)
            or _has_large_code_fence(text, min_lines=6)
        ):
            return "owner+quoted"
        return "owner"

    if norm_role == "assistant":
        non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if non_empty:
            saw_tool = False
            all_tool = True
            for ln in non_empty:
                if _TOOL_BLOCK_LINE_RE.match(ln):
                    saw_tool = True
                elif saw_tool and _TOOL_CONTINUATION_RE.match(ln):
                    continue
                else:
                    all_tool = False
                    break
            if saw_tool and all_tool:
                return "tool"
        return "assistant"

    return "external"


def _render_turn_block(session: SessionRecord, idx: int, new_start: int, redact: bool) -> str:
    t = session.turns[idx]
    text = redact_secrets(t.text) if redact else t.text
    trust = t.trust_override or classify_turn_trust(t.role, text)
    anchor = " [context-anchor]" if idx < new_start else ""
    ts_part = f" — sent-at: {t.sent_at}" if t.sent_at else ""
    return f"[{session.source}-{idx + 1}] {t.role} [trust={trust}]{anchor}{ts_part}\n{text}\n\n"


def find_budget_end_turn(
    session: SessionRecord,
    render_start: int,
    new_start: int,
    max_tokens: int,
    redact: bool,
) -> int:
    """Find the largest end_turn (new_start..total_turns) fitting within max_tokens."""
    total_turns = len(session.turns)
    if max_tokens <= 0:
        return total_turns
    # Reserve ~150 tokens for transcript header & part banner
    used = 150
    for idx in range(render_start, new_start):
        used += estimate_tokens(_render_turn_block(session, idx, new_start, redact))
    end_idx = new_start
    for idx in range(new_start, total_turns):
        t_tok = estimate_tokens(_render_turn_block(session, idx, new_start, redact))
        if used + t_tok > max_tokens:
            break
        used += t_tok
        end_idx = idx + 1
    return end_idx


def render_chunks(
    session: SessionRecord,
    render_start: int,
    new_start: int,
    project_hint: str,
    target_dir: str,
    max_bytes: int,
    redact: bool,
    end_turn: Optional[int] = None,
) -> List[str]:
    exported_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    total_turns = len(session.turns)
    eff_end = total_turns if end_turn is None else min(total_turns, max(new_start, end_turn))
    rem_note = f", remaining={total_turns - eff_end}" if eff_end < total_turns else ""
    header_lines = [
        f"SOURCE: {session.source}",
        f"SESSION_ID: {session.session_id}",
        f"PROJECT_HINT: {project_hint}",
        f"TARGET_DIR: {target_dir}",
        f"ORIGIN_FILE: {session.path}",
    ]
    if session.cwd:
        header_lines.append(f"CWD: {session.cwd}")
    header_lines.append(f"TURNS: {new_start + 1}-{eff_end} (total={total_turns}{rem_note})")
    header_lines.append(f"UPDATED_AT: {session.mtime.isoformat(timespec='seconds')}")
    header_lines.append(f"EXPORTED_AT: {exported_at}")
    base_header = "\n".join(header_lines) + "\n\n"

    turn_blocks = [
        _render_turn_block(session, idx, new_start, redact)
        for idx in range(render_start, eff_end)
    ]

    if max_bytes <= 0:
        return [(base_header + "".join(turn_blocks)).rstrip() + "\n"]

    chunks: List[List[str]] = []
    cur: List[str] = []
    cur_bytes = len(base_header.encode("utf-8"))
    for block in turn_blocks:
        b_len = len(block.encode("utf-8"))
        if cur and cur_bytes + b_len > max_bytes:
            chunks.append(cur)
            cur = [block]
            cur_bytes = len(base_header.encode("utf-8")) + b_len
        else:
            cur.append(block)
            cur_bytes += b_len
    if cur:
        chunks.append(cur)

    total_parts = len(chunks)
    rendered: List[str] = []
    for i, part_blocks in enumerate(chunks, 1):
        part_banner = f"PART: {i}/{total_parts}\n" if total_parts > 1 else ""
        rendered.append((part_banner + base_header + "".join(part_blocks)).rstrip() + "\n")
    return rendered


def build_output_paths(
    out_dir: Path,
    session: SessionRecord,
    new_start: int,
    total_turns: int,
    num_parts: int,
    end_turn: Optional[int] = None,
) -> List[Path]:
    day = session.mtime.strftime("%Y-%m-%d")
    sid = safe_slug(session.session_id, max_len=16)
    eff_end = total_turns if end_turn is None else end_turn
    delta_tag = f".turns{new_start + 1}-{eff_end}" if (new_start > 0 or eff_end < total_turns) else ""
    stem = f"{day}-{session.source}-{sid}{delta_tag}"
    if num_parts == 1:
        return [out_dir / f"{stem}.txt"]
    return [out_dir / f"{stem}.part{i}of{num_parts}.txt" for i in range(1, num_parts + 1)]


# ---------------------------------------------------------------------------
# Pending queue & State management
# ---------------------------------------------------------------------------

def pending_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "pending.json"


def state_path(kb_dir: Path) -> Path:
    return kb_dir / ".dream" / "state.json"


def load_pending(kb_dir: Path) -> List[str]:
    raw = load_json_file(pending_path(kb_dir), [])
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    return []


def add_pending(kb_dir: Path, filenames: Sequence[str]) -> List[str]:
    cur = load_pending(kb_dir)
    for fn in filenames:
        if fn and fn not in cur:
            cur.append(fn)
    save_json_file(pending_path(kb_dir), cur)
    return cur


def complete_pending(kb_dir: Path, targets: Sequence[str], advance_when_empty: bool = True) -> Tuple[List[str], bool]:
    """Mark specific pending files (or all if targets is empty) as distilled.

    Returns (remaining_pending, window_advanced).
    """
    cur = load_pending(kb_dir)
    if not targets:
        remaining: List[str] = []
    else:
        done_set = {Path(t).name for t in targets}
        remaining = [f for f in cur if Path(f).name not in done_set and f not in done_set]
    save_json_file(pending_path(kb_dir), remaining)

    advanced = False
    if advance_when_empty and not remaining:
        sp = state_path(kb_dir)
        st = load_json_file(sp, {})
        if not isinstance(st, dict):
            st = {}
        st["last_run"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        save_json_file(sp, st)
        advanced = True
    return remaining, advanced


# ---------------------------------------------------------------------------
# Main export orchestration
# ---------------------------------------------------------------------------

def compute_effective_since(
    since_arg: Optional[str],
    state: dict,
    max_lookback_days: int,
    now: datetime.datetime,
) -> Optional[datetime.datetime]:
    if since_arg:
        if since_arg.lower() == "all":
            return None
        parsed = parse_iso_dt(since_arg)
        if parsed is None:
            raise ValueError(f"invalid --since ISO timestamp: {since_arg!r}")
        return parsed

    last_run = parse_iso_dt(str(state.get("last_run", "")))
    if max_lookback_days > 0:
        floor = now - datetime.timedelta(days=max_lookback_days)
        if last_run is None or last_run < floor:
            return floor
    return last_run


def export_sessions(
    kb_dir: Path,
    sources: Sequence[str],
    since_arg: Optional[str] = None,
    roots: Optional[Dict[str, Path]] = None,
    dry_run: bool = False,
    max_tool_chars: int = DEFAULT_MAX_TOOL_CHARS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    min_idle_minutes: int = DEFAULT_MIN_IDLE_MINUTES,
    max_lookback_days: int = DEFAULT_MAX_LOOKBACK_DAYS,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    max_est_tokens: int = DEFAULT_MAX_EST_TOKENS,
    max_single_session_tokens: int = DEFAULT_MAX_SINGLE_SESSION_TOKENS,
    min_turns: int = DEFAULT_MIN_TURNS,
    min_chars: int = DEFAULT_MIN_CHARS,
    include_sidechain: bool = False,
    redact: bool = True,
    exclude_ids: Optional[Sequence[str]] = None,
    now: Optional[datetime.datetime] = None,
) -> ExportReport:
    now = now or datetime.datetime.now().astimezone()
    roots = roots or default_source_roots()
    out_dir = kb_dir / ".dream" / "transcripts"
    sp = state_path(kb_dir)
    state = load_json_file(sp, {})
    if not isinstance(state, dict):
        state = {}
    sessions_cursor = state.get("sessions")
    if not isinstance(sessions_cursor, dict):
        sessions_cursor = {}

    effective_since = compute_effective_since(since_arg, state, max_lookback_days, now)
    ignore_patterns = load_ignore_patterns(kb_dir)
    project_map = load_project_map(kb_dir)
    excluded = set(exclude_ids or ())
    env_hb = (os.environ.get("HEARTBEAT_THREAD") or "").strip()
    if env_hb:
        excluded.add(env_hb)

    exported: List[ExportItem] = []
    skipped: List[Tuple[str, str, str]] = []
    deferred: List[Tuple[str, str, str]] = []
    alma_meta: Dict[str, dict] = {}

    # Collect candidates sorted newest-first so budget prioritizes freshest work
    # Entry shape: (mtime, source, path_or_none, preloaded_session_or_none, fallback_id)
    candidates: List[Tuple[datetime.datetime, str, Optional[Path], Optional[SessionRecord], str]] = []
    for src in sources:
        if src not in SUPPORTED_SOURCES:
            continue
        if src == "alma":
            for meta in list_alma_threads():
                tid = str(meta.get("id") or "").strip()
                if not tid:
                    continue
                mt = _alma_thread_mtime(meta)
                if mt is None:
                    continue
                if effective_since is not None and mt <= effective_since:
                    continue
                if tid in excluded:
                    skipped.append(("alma", tid, "excluded"))
                    continue
                if _is_alma_heartbeat_title(str(meta.get("title") or "")):
                    skipped.append(("alma", tid, "heartbeat-thread"))
                    continue
                alma_meta[tid] = meta
                candidates.append((mt, "alma", None, None, tid))
            continue
        if src == "zcode":
            for mt, rec, sid in discover_zcode_sessions(
                roots["zcode"],
                effective_since=effective_since,
                max_tool_chars=max_tool_chars,
                include_sidechain=include_sidechain,
            ):
                candidates.append((mt, "zcode", roots["zcode"], rec, sid))
            continue
        for path in discover_source_files(src, roots, include_sidechain=include_sidechain):
            try:
                mt = file_mtime(path)
            except OSError:
                continue
            if effective_since is not None and mt <= effective_since:
                continue
            candidates.append((mt, src, path, None, path.stem))
    candidates.sort(key=lambda x: x[0], reverse=True)

    used_tokens = 0
    new_pending_files: List[str] = []

    for mt, src, path, preloaded, fallback_id in candidates:
        if min_idle_minutes > 0:
            idle_sec = (now - mt).total_seconds()
            if idle_sec < min_idle_minutes * 60:
                skipped.append((src, fallback_id, f"active-cooldown ({int(idle_sec // 60)}m<{min_idle_minutes}m)"))
                continue

        if src == "alma":
            if fallback_id in excluded:
                skipped.append((src, fallback_id, "excluded"))
                continue
            # 预算已耗尽时直接延后，避免白白拉起 `alma thread messages` 子进程
            if max_sessions > 0 and len(exported) >= max_sessions:
                deferred.append((src, fallback_id, f"max-sessions ({max_sessions})"))
                continue
            single_cap_pre = max_single_session_tokens if max_single_session_tokens > 0 else max_est_tokens
            min_slice_floor = min(1000, max_est_tokens, single_cap_pre or max_est_tokens) if max_est_tokens > 0 else 0
            if max_est_tokens > 0 and used_tokens > 0 and (max_est_tokens - used_tokens) < min_slice_floor:
                deferred.append((src, fallback_id, f"token-budget ({used_tokens}/{max_est_tokens})"))
                continue
            session = fetch_alma_session(alma_meta[fallback_id], max_tool_chars=max_tool_chars)
        elif src == "zcode":
            session = preloaded
        else:
            assert path is not None
            session = parse_session(src, path, max_tool_chars=max_tool_chars, include_sidechain=include_sidechain)
        if session is None:
            skipped.append((src, fallback_id, "empty"))
            continue
        if session.session_id in excluded:
            skipped.append((src, session.session_id, "excluded"))
            continue
        if is_ignored(session, ignore_patterns):
            skipped.append((src, session.session_id, "ignored-by-.dream/ignore"))
            continue
        if is_self_distillation(session.turns):
            skipped.append((src, session.session_id, "self-distillation"))
            continue

        key = f"{src}:{session.session_id}"
        fp = turns_fingerprint(session.turns)
        prev_cursor = sessions_cursor.get(key)
        if isinstance(prev_cursor, dict) and prev_cursor.get("sha256") == fp:
            skipped.append((src, session.session_id, "unchanged-fingerprint"))
            continue

        parent_cursor = None
        if session.forked_from_id:
            parent_cursor = sessions_cursor.get(f"{src}:{session.forked_from_id}")

        render_start, new_start, total_turns = select_turn_slice(
            session, prev_cursor, parent_cursor, effective_since
        )
        new_turns = session.turns[new_start:]
        if not new_turns:
            skipped.append((src, session.session_id, "no-new-turns"))
            continue

        reason = low_value_reason(
            new_turns,
            min_turns=min_turns,
            min_chars=min_chars,
            is_delta=(new_start > 0),
        )
        if reason:
            skipped.append((src, session.session_id, reason))
            continue

        project_hint, target_dir = infer_project_and_target(session.cwd, kb_dir, project_map)
        end_turn = total_turns
        chunks = render_chunks(
            session=session,
            render_start=render_start,
            new_start=new_start,
            project_hint=project_hint,
            target_dir=target_dir,
            max_bytes=max_bytes,
            redact=redact,
            end_turn=end_turn,
        )
        chunk_tokens = sum(estimate_tokens(c) for c in chunks)
        chunk_bytes = sum(len(c.encode("utf-8")) for c in chunks)

        if max_sessions > 0 and len(exported) >= max_sessions:
            deferred.append((src, session.session_id, f"max-sessions ({max_sessions})"))
            continue

        single_cap = max_single_session_tokens if max_single_session_tokens > 0 else max_est_tokens
        rem_budget = (max_est_tokens - used_tokens) if max_est_tokens > 0 else 0
        if single_cap > 0 and rem_budget > 0:
            effective_cap = min(single_cap, rem_budget)
        else:
            effective_cap = single_cap or rem_budget

        if effective_cap > 0 and chunk_tokens > effective_cap:
            # 滑动游标分段消费：不再把超长会话永久饿死在 deferred，按预算先吃前一段并推进游标
            if max_est_tokens > 0 and rem_budget < min(1000, single_cap or 1000):
                deferred.append((src, session.session_id, f"token-budget ({used_tokens + chunk_tokens}>{max_est_tokens})"))
                continue
            sliced_end = find_budget_end_turn(session, render_start, new_start, effective_cap, redact)
            if sliced_end <= new_start:
                deferred.append((src, session.session_id, f"single-session-over-budget ({chunk_tokens}>{effective_cap})"))
                continue
            end_turn = sliced_end
            chunks = render_chunks(
                session=session,
                render_start=render_start,
                new_start=new_start,
                project_hint=project_hint,
                target_dir=target_dir,
                max_bytes=max_bytes,
                redact=redact,
                end_turn=end_turn,
            )
            chunk_tokens = sum(estimate_tokens(c) for c in chunks)
            chunk_bytes = sum(len(c.encode("utf-8")) for c in chunks)
            deferred.append(
                (
                    src,
                    session.session_id,
                    f"partial-slice-remaining ({end_turn}/{total_turns}, {total_turns - end_turn} turns left)",
                )
            )

        dests = build_output_paths(out_dir, session, new_start, total_turns, len(chunks), end_turn=end_turn)
        if not dry_run:
            for dest, content in zip(dests, chunks):
                atomic_write(dest, content)
                new_pending_files.append(dest.name)
            sessions_cursor[key] = {
                "turn_count": end_turn,
                # 仅在整会话消费完毕时才锁定 sha256，分段消费期间留空以便下次继续接着吃剩余 turns
                "sha256": fp if end_turn >= total_turns else "",
                "project_hint": project_hint,
                "last_files": [d.name for d in dests],
                "updated_at": session.mtime.isoformat(timespec="seconds"),
            }

        used_tokens += chunk_tokens
        exported.append(
            ExportItem(
                source=src,
                session_id=session.session_id,
                project_hint=project_hint,
                target_dir=target_dir,
                files=dests,
                total_bytes=chunk_bytes,
                est_tokens=chunk_tokens,
                turn_range=f"{new_start + 1}-{end_turn}/{total_turns}",
            )
        )

    if not dry_run and exported:
        state["sessions"] = sessions_cursor
        save_json_file(sp, state)
        add_pending(kb_dir, new_pending_files)

    return ExportReport(
        exported=exported,
        skipped=skipped,
        deferred=deferred,
        effective_since=effective_since,
    )


# ---------------------------------------------------------------------------
# Transcript retention / GC (protect referenced & pending transcripts)
# ---------------------------------------------------------------------------

def collect_referenced_transcripts(kb_dir: Path, transcript_names: Sequence[str]) -> set:
    """收集知识库全部 .md 笔记的 source_document 所引用的 transcript 文件名。

    复用 validate.resolve_source_documents（与硬闸门完全同口径），同时兼容 .gz 后缀，
    确保被引用的原文永不被压缩或删除，以免破坏 validate.py --mode deep 溯源校验。
    """
    if not transcript_names:
        return set()
    import dream_yaml  # noqa: E402
    import validate  # noqa: E402

    # 对称映射原名与 .gz/去 .gz 变体，确保无论笔记引用 foo.txt 还是 foo.txt.gz 都能命中保护
    base_to_actual: Dict[str, List[str]] = {}
    candidate_names: List[str] = []
    for name in transcript_names:
        candidate_names.append(name)
        base_to_actual.setdefault(name, []).append(name)
        if name.endswith(".gz"):
            bare = name[:-3]
            if bare:
                candidate_names.append(bare)
                base_to_actual.setdefault(bare, []).append(name)
        else:
            gz_alias = name + ".gz"
            candidate_names.append(gz_alias)
            base_to_actual.setdefault(gz_alias, []).append(name)
    unique_candidates = sorted(set(candidate_names))

    referenced: set = set()
    src_key = dream_yaml.norm_key("source_document")
    for root, dirs, files in os.walk(kb_dir):
        dirs[:] = [d for d in dirs if d not in (".dream", ".git")]
        for fn in files:
            if not fn.endswith(".md"):
                continue
            p = Path(root) / fn
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fm_text, _ = dream_yaml.split_frontmatter(text)
            if not fm_text:
                continue
            top, meta = dream_yaml.parse_frontmatter(fm_text)
            # 同时保护顶层字段与 metadata 下字段的并集（避免顶层/metadata 优先级差异误漏）
            for src_val in (top.get(src_key), meta.get(src_key)):
                if not src_val or dream_yaml.is_empty_value(str(src_val)):
                    continue
                matched, _ = validate.resolve_source_documents(str(src_val), unique_candidates)
                for m in matched:
                    for actual in base_to_actual.get(m, (m,)):
                        referenced.add(actual)
                        if actual.endswith(".gz"):
                            referenced.add(actual[:-3])
                        else:
                            referenced.add(actual + ".gz")
    return referenced


def gc_transcripts(
    kb_dir: Path,
    compress_days: int = 30,
    delete_days: int = 90,
    dry_run: bool = False,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """对 .dream/transcripts/ 执行安全分级保留策略：

    - 被任意笔记 source_document 引用或仍在 pending.json 中的文件：永不压缩、永不删除。
    - 符号链接跳过，不跟随也不解链。
    - 未引用且非 pending 的普通 transcript 超过 compress_days 天：原子 gzip 压缩并保留 mtime（已有同名 .gz 时跳过不覆写）。
    - 未引用且非 pending 的 .gz 归档超过 delete_days 天：删除释放空间（当轮新压出的 .gz 不在同轮删除）。
    """
    now_dt = now or datetime.datetime.now().astimezone()
    if now_dt.tzinfo is None:
        now_dt = now_dt.astimezone()
    tr_dir = kb_dir / ".dream" / "transcripts"
    if not tr_dir.is_dir():
        return {
            "dry_run": dry_run,
            "total_scanned": 0,
            "protected": 0,
            "compressed": [],
            "deleted": [],
            "bytes_saved": 0,
            "bytes_freed": 0,
            "errors": [],
        }

    entries = [
        p
        for p in sorted(tr_dir.iterdir())
        if not p.is_symlink()
        and p.is_file()
        and not p.name.startswith(".")
        and not p.name.endswith(".md")
        and ".tmp." not in p.name
    ]
    all_names = [p.name for p in entries]
    protected = collect_referenced_transcripts(kb_dir, all_names)
    for pf in load_pending(kb_dir):
        for cand in (pf, Path(pf).name):
            if not cand:
                continue
            protected.add(cand)
            protected.add(cand + ".gz")
            if cand.endswith(".gz"):
                protected.add(cand[:-3])

    compressed: List[str] = []
    deleted: List[str] = []
    errors: List[str] = []
    just_compressed_gz: set = set()
    protected_cnt = 0
    bytes_saved = 0
    bytes_freed = 0

    for p in entries:
        if p.name in protected:
            protected_cnt += 1
            continue
        if p.name in just_compressed_gz:
            continue
        try:
            st = p.stat()
        except OSError as exc:
            errors.append(f"{p.name}: {exc}")
            continue
        mt = datetime.datetime.fromtimestamp(st.st_mtime).astimezone()
        age_days = (now_dt - mt).total_seconds() / 86400.0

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
        else:
            if compress_days > 0 and age_days >= compress_days:
                gz_path = p.with_name(p.name + ".gz")
                if gz_path.exists() or gz_path.is_symlink():
                    errors.append(f"compress collision {p.name}: {gz_path.name} already exists")
                    continue
                if dry_run:
                    compressed.append(p.name)
                    just_compressed_gz.add(gz_path.name)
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
                    just_compressed_gz.add(gz_path.name)
                    bytes_saved += max(0, st.st_size - gz_size)
                except OSError as exc:
                    errors.append(f"compress {p.name}: {exc}")
                    try:
                        tmp_gz.unlink()
                    except OSError:
                        pass

    return {
        "dry_run": dry_run,
        "total_scanned": len(entries),
        "protected": protected_cnt,
        "compressed": compressed,
        "deleted": deleted,
        "bytes_saved": bytes_saved,
        "bytes_freed": bytes_freed,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="多源 Agent 会话导出器 v1（防重/增量游标/冷静期/Token 预算/自动分片/脱敏/分类路由）。"
    )
    parser.add_argument("--kb-dir", default=None, help="知识库根目录（默认 KB_DIR 或 ~/knowledge）")
    parser.add_argument("--sources", default=",".join(SUPPORTED_SOURCES), help="来源列表：alma,claude,codex,antigravity,kimi,dsh,zcode,cursor")
    parser.add_argument("--since", default=None, help="起始时间 ISO-8601 或 'all'（省略则读 state.json）")
    parser.add_argument("--dry-run", action="store_true", help="只预览导出清单与预估 Token，不写文件")
    parser.add_argument("--json-summary", action="store_true", help="以 JSON 格式输出汇总（供定时/阈值唤醒脚本解析）")
    parser.add_argument("--max-tool-chars", type=int, default=DEFAULT_MAX_TOOL_CHARS)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help=f"单片字节上限（默认 {DEFAULT_MAX_BYTES}，0=不分片）")
    parser.add_argument("--min-idle-minutes", type=int, default=DEFAULT_MIN_IDLE_MINUTES, help=f"活跃会话冷静期分钟数（默认 {DEFAULT_MIN_IDLE_MINUTES}）")
    parser.add_argument("--max-lookback-days", type=int, default=DEFAULT_MAX_LOOKBACK_DAYS, help=f"停跑重启最大回看天数（默认 {DEFAULT_MAX_LOOKBACK_DAYS}，0=不限）")
    parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS, help=f"单次最多导出会话数（默认 {DEFAULT_MAX_SESSIONS}，0=不限）")
    parser.add_argument("--max-est-tokens", type=int, default=DEFAULT_MAX_EST_TOKENS, help=f"单次预估 Token 预算上限（默认 {DEFAULT_MAX_EST_TOKENS}，0=不限）")
    parser.add_argument("--max-single-session-tokens", type=int, default=DEFAULT_MAX_SINGLE_SESSION_TOKENS, help="单会话 Token 硬顶（默认 0=沿用 max-est-tokens，防单个超长会话打爆预算）")
    parser.add_argument("--min-turns", type=int, default=DEFAULT_MIN_TURNS)
    parser.add_argument("--min-chars", type=int, default=DEFAULT_MIN_CHARS)
    parser.add_argument("--include-sidechain", action="store_true", help="包含 Claude Code sidechain 子代理记录")
    parser.add_argument("--no-redact", action="store_true", help="禁用导出期密钥脱敏")
    parser.add_argument("--exclude", action="append", default=[], help="排除指定 session_id（可重复）")
    parser.add_argument("--list-pending", action="store_true", help="列出 .dream/pending.json 中待蒸馏文件")
    parser.add_argument("--add-pending", nargs="+", metavar="FILE", help="把外部导出的文件加入 .dream/pending.json")
    parser.add_argument("--complete", nargs="*", metavar="FILE", help="标记指定文件（或全部）已完成蒸馏；清空时自动推进 last_run")
    parser.add_argument("--gc-transcripts", action="store_true", help="对未被引用的过期 transcript 执行分级压缩与清理")
    parser.add_argument("--compress-days", type=int, default=30, help="未引用 transcript 超过多少天执行 gzip 压缩（默认 30，0=不压缩）")
    parser.add_argument("--delete-days", type=int, default=90, help="未引用 .gz 归档超过多少天删除（默认 90，0=不删除）")
    parser.add_argument("--verbose", action="store_true", help="同时打印被跳过会话的原因")
    return parser.parse_args(argv)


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
        cur = add_pending(kb_dir, [Path(x).name for x in args.add_pending])
        print(f"pending: {len(cur)} file(s)")
        return 0

    if args.complete is not None:
        remaining, advanced = complete_pending(kb_dir, args.complete)
        print(f"remaining pending: {len(remaining)} file(s); window_advanced={advanced}")
        return 0

    if args.gc_transcripts:
        gc_res = gc_transcripts(
            kb_dir=kb_dir,
            compress_days=max(0, args.compress_days),
            delete_days=max(0, args.delete_days),
            dry_run=args.dry_run,
        )
        if args.json_summary:
            print(json.dumps(gc_res, ensure_ascii=False))
        else:
            mode = "would " if args.dry_run else ""
            print(
                f"transcript-gc: scanned={gc_res['total_scanned']} protected={gc_res['protected']} "
                f"{mode}compressed={len(gc_res['compressed'])} {mode}deleted={len(gc_res['deleted'])} "
                f"saved={gc_res['bytes_saved']}B freed={gc_res['bytes_freed']}B"
            )
        return 0 if not gc_res["errors"] else 1

    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    report = export_sessions(
        kb_dir=kb_dir,
        sources=sources,
        since_arg=args.since,
        dry_run=args.dry_run,
        max_tool_chars=args.max_tool_chars,
        max_bytes=args.max_bytes,
        min_idle_minutes=args.min_idle_minutes,
        max_lookback_days=args.max_lookback_days,
        max_sessions=args.max_sessions,
        max_est_tokens=args.max_est_tokens,
        max_single_session_tokens=args.max_single_session_tokens,
        min_turns=args.min_turns,
        min_chars=args.min_chars,
        include_sidechain=args.include_sidechain,
        redact=not args.no_redact,
        exclude_ids=args.exclude,
    )

    if args.json_summary:
        payload = {
            "dry_run": bool(args.dry_run),
            "effective_since": report.effective_since.isoformat(timespec="seconds") if report.effective_since else None,
            "sessions": len(report.exported),
            "files": sum(len(i.files) for i in report.exported),
            "est_tokens": sum(i.est_tokens for i in report.exported),
            "total_bytes": sum(i.total_bytes for i in report.exported),
            "skipped": len(report.skipped),
            "deferred": len(report.deferred),
            "exported_items": [
                {
                    "source": i.source,
                    "session_id": i.session_id,
                    "project_hint": i.project_hint,
                    "target_dir": i.target_dir,
                    "files": [f.name for f in i.files],
                    "est_tokens": i.est_tokens,
                    "turn_range": i.turn_range,
                }
                for i in report.exported
            ],
            "deferred_items": [
                {"source": s, "session_id": sid, "reason": r} for s, sid, r in report.deferred
            ],
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    verb = "would export" if args.dry_run else "exported"
    total_tokens = 0
    total_files = 0
    for item in report.exported:
        total_tokens += item.est_tokens
        total_files += len(item.files)
        files_desc = item.files[0].name if len(item.files) == 1 else f"{item.files[0].name} .. ({len(item.files)} parts)"
        print(
            f"{verb} [{item.source}] turns={item.turn_range} -> {item.target_dir} "
            f"| {files_desc} ({item.total_bytes}B, ~{item.est_tokens} tok)"
        )

    if report.deferred:
        print(f"deferred ({len(report.deferred)} over budget, will pick up next run):")
        for src, sid, reason in report.deferred:
            print(f"  - [{src}] {sid}: {reason}")

    if args.verbose and report.skipped:
        print(f"skipped ({len(report.skipped)}):")
        for src, sid, reason in report.skipped:
            print(f"  - [{src}] {sid}: {reason}")

    since_s = report.effective_since.isoformat(timespec="seconds") if report.effective_since else "all"
    print(
        f"total: {len(report.exported)} session(s), {total_files} file(s), "
        f"~{total_tokens} est_tokens, skipped={len(report.skipped)}, deferred={len(report.deferred)} (since={since_s})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
