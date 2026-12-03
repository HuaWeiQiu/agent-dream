#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-dream 运行参数默认值与知识库路径解析的唯一来源。

此前同一组默认值散落在 dream_gate.sh / export_sessions.py（15 会话 / 25 万 token / 150KB / 单会话不限）
与 dream_always_on.sh / bootstrap.sh（6 / 10 万 / 120KB / 6 万）两套口径里：手动导出和夜间唤醒的切片
行为不同，README 又写着前一套。KB_DIR 的回退顺序也在 9 个文件里各写一遍。现统一到这里：

- Python 调用方：`from dream_config import DEFAULTS, resolve_kb_dir`
- Bash 调用方：
    KB_DIR="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
    eval "$(python3 "$SCRIPT_DIR/dream_config.py" --shell)"   # 只给未设置的变量赋默认值
  优先级不变：命令行环境变量 > $KB_DIR/.dream/always-on.env > 这里的默认值。

纯标准库，零兄弟依赖。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Dict, Mapping, Optional

# 导出切片与唤醒阈值的规范默认值（与 bootstrap.sh 写入的 always-on.env 模板一致）。
# 预算取保守值：单次蒸馏的 analyzer 上下文可控，超长会话按游标切片跨多次唤醒续吃。
DEFAULTS: Dict[str, str] = {
    # alma 已作为一等源并入 export_sessions.py（含增量游标/预算/脱敏/trust 边界，本机无 alma CLI 时自动跳过）。
    "DREAM_SOURCES": "alma,claude,codex,antigravity,kimi,dsh,zcode,cursor",
    "MIN_HOURS": "20",
    "MIN_IDLE_MINUTES": "30",
    "MAX_LOOKBACK_DAYS": "7",
    "MIN_NEW_SESSIONS": "1",
    "MIN_NEW_TOKENS": "1500",
    "MAX_SESSIONS": "6",
    "MAX_EST_TOKENS": "100000",
    "MAX_SINGLE_SESSION_TOKENS": "60000",
    "MAX_BYTES": "120000",
}

LEGACY_KB_REL = Path("Documents") / "Alma" / "knowledge"

# 除 DEFAULTS 外，调用方常从命令行显式覆盖、需要在 source always-on.env 时保护的变量（见 dream_env.sh）。
PRESERVE_EXTRA_KEYS = (
    "DREAM_RUNNER",
    "ANALYZER_RUNNER",
    "ORGANIZER_RUNNER",
    "ANALYZER_MODEL",
    "ORGANIZER_MODEL",
    "ANALYZER_CONCURRENCY",
    "DREAM_PREFLIGHT_MODELS",
    "MAX_CONSECUTIVE_FAILURES",
    "HEARTBEAT_THREAD",
    "DREAM_BASIC_MEMORY_REINDEX",
    "TRANSCRIPT_COMPRESS_DAYS",
    "TRANSCRIPT_DELETE_DAYS",
)


def preserved_keys() -> list:
    return list(DEFAULTS) + [k for k in PRESERVE_EXTRA_KEYS if k not in DEFAULTS]


def default_int(key: str) -> int:
    return int(DEFAULTS[key])


def resolve_kb_dir(env: Optional[Mapping[str, str]] = None, home: Optional[Path] = None) -> Path:
    """$KB_DIR > ~/knowledge（存在时）> ~/Documents/Alma/knowledge（存在时，兼容旧布局）> ~/knowledge。"""
    env = os.environ if env is None else env
    raw = (env.get("KB_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    home = Path.home() if home is None else home
    primary = home / "knowledge"
    if primary.is_dir():
        return primary
    legacy = home / LEGACY_KB_REL
    if legacy.is_dir():
        return legacy
    return primary


def shell_defaults() -> str:
    """生成 `: "${KEY:=value}"` 行；值全部来自本模块常量，不含任何外部输入。"""
    lines = []
    for key, val in DEFAULTS.items():
        if any(c in val for c in '"$`\\}\n'):
            raise ValueError(f"unsafe default for {key}")
        lines.append(f': "${{{key}:={val}}}"')
    return "\n".join(lines)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="agent-dream 默认参数与 KB 路径解析")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--kb-dir", action="store_true", help="输出解析后的知识库根目录")
    g.add_argument("--shell", action="store_true", help="输出可 eval 的 Bash 默认值赋值行")
    g.add_argument("--keys", action="store_true", help="输出 source env 文件时需保护的变量名（空格分隔）")
    a = ap.parse_args(argv)
    if a.kb_dir:
        print(resolve_kb_dir())
    elif a.keys:
        print(" ".join(preserved_keys()))
    else:
        print(shell_defaults())
    return 0


if __name__ == "__main__":
    sys.exit(main())
