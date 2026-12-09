#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Canonical agent-dream defaults, KB_DIR resolution, and always-on.env parser (stdlib-only)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys
from typing import Dict, Mapping, Optional

DEFAULTS: Dict[str, str] = {
    "DREAM_SOURCES": "alma,claude,codex,antigravity,kimi,dsh,zcode,cursor",
    "MIN_HOURS": "20",
    "MIN_IDLE_MINUTES": "30",
    "MAX_LOOKBACK_DAYS": "7",
    "MIN_NEW_SESSIONS": "1",
    "MIN_NEW_TOKENS": "1500",
    "MAX_SESSIONS": "10",
    "MAX_EST_TOKENS": "150000",
    "MAX_SINGLE_SESSION_TOKENS": "15000",
    "MAX_BYTES": "120000",
}

LEGACY_KB_REL = Path("Documents") / "Alma" / "knowledge"
PRESERVE_EXTRA_KEYS = (
    "DREAM_RUNNER", "ANALYZER_RUNNER", "ORGANIZER_RUNNER",
    "ANALYZER_MODEL", "ORGANIZER_MODEL", "ANALYZER_CONCURRENCY",
    "DREAM_PREFLIGHT_MODELS", "MAX_CONSECUTIVE_FAILURES", "HEARTBEAT_THREAD",
    "DREAM_BASIC_MEMORY_REINDEX", "TRANSCRIPT_COMPRESS_DAYS", "TRANSCRIPT_DELETE_DAYS",
    "DREAM_LEGACY_JSON_MIRROR", "DREAM_DISTILL_MODE",
    "DREAM_SKIP_LOW_SIGNAL", "DREAM_HTTP_STREAM",
    "DREAM_EMBED_PROVIDER", "DREAM_EMBED_URL", "DREAM_EMBED_API_KEY", "DREAM_EMBED_MODEL", "DREAM_EMBED_TIMEOUT_MS",
    "DREAM_RERANK_PROVIDER", "DREAM_RERANK_URL", "DREAM_RERANK_API_KEY", "DREAM_RERANK_MODEL", "DREAM_RERANK_TIMEOUT_MS",
)

_ENV_DEFAULT_RE = re.compile(r'^\s*:\s*"\$\{(\w+):=(.*)\}"\s*(?:#.*)?$')
_ENV_ASSIGN_RE = re.compile(r'^\s*(?:export\s+)?(\w+)=(.*)$')
_ENV_QUOTED_RE = re.compile(r"""^(["'])(.*)\1(?:\s+#.*)?$""")
_ENV_VAR_REF_RE = re.compile(r"\$\{(\w+)\}")


def preserved_keys() -> list:
    return list(DEFAULTS) + [k for k in PRESERVE_EXTRA_KEYS if k not in DEFAULTS]


def default_int(key: str) -> int:
    return int(DEFAULTS[key])


def resolve_kb_dir(env: Optional[Mapping[str, str]] = None, home: Optional[Path] = None) -> Path:
    env = os.environ if env is None else env
    raw = (env.get("KB_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    home = Path.home() if home is None else home
    primary = home / "knowledge"
    if primary.is_dir():
        return primary
    legacy = home / LEGACY_KB_REL
    return legacy if legacy.is_dir() else primary


def shell_defaults() -> str:
    lines = []
    for key, val in DEFAULTS.items():
        if any(c in val for c in '"$`\\}\n'):
            raise ValueError(f"unsafe default for {key}")
        lines.append(f': "${{{key}:={val}}}"')
    return "\n".join(lines)


def parse_env_file(path: Path, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Read-only parser for always-on.env (`: "${K:=V}"`, `K=V`, `export K=V`, inline `#`, `${OTHER}`)."""
    p, vals = Path(path), {}
    if not p.is_file():
        return vals
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return vals
    env_map = os.environ if env is None else env
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = _ENV_DEFAULT_RE.match(raw)
        if m:
            key, val = m.group(1), m.group(2)
        else:
            m2 = _ENV_ASSIGN_RE.match(raw)
            if not m2:
                continue
            key, raw_val = m2.group(1), m2.group(2)
            mq = _ENV_QUOTED_RE.match(raw_val.strip())
            val = mq.group(2) if mq else re.sub(r"\s+#.*$", "", raw_val).strip()
        m_ref = _ENV_VAR_REF_RE.fullmatch(val)
        if m_ref:
            ref = m_ref.group(1)
            val = env_map.get(ref, vals.get(ref, ""))
        vals[key] = val
    return vals


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="agent-dream 默认参数与 KB 路径解析")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--kb-dir", action="store_true", help="输出解析后的知识库根目录")
    g.add_argument("--shell", action="store_true", help="输出可 eval 的 Bash 默认值赋值行")
    g.add_argument("--keys", action="store_true", help="输出 source env 文件时需保护的变量名（空格分隔）")
    a = ap.parse_args(argv)
    print(resolve_kb_dir() if a.kb_dir else (" ".join(preserved_keys()) if a.keys else shell_defaults()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
