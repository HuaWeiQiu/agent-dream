#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SIM 自进化提案账本（meta/sim-proposals.md）解析与"待闭环"判定的唯一实现。

此前同一规则存在两份：dream_always_on.sh 第 3z 段内嵌 Python（按 `### SIM-` 分块）
与 dream_brain_mcp.py（按行解析，dashboard 复用），注释写着"两边必须同步改"。
README 承诺 always_on 的 sim_open 与 brain_brief 计数"永不打架"——现在由同一份代码保证。

判定口径：status ∈ {proposed, accepted} 且 actual_outcome 为空或仍含占位词，即视为待闭环。
书写约定（与 analyzer 提示词模板一致）：
- 字段写成列表项 `- **status**: ...` / `- **actual_outcome**: ...`，值与字段名写在同一行；
- status 值的反引号可有可无、大小写不敏感，后面可跟日期/备注；
- 同一提案内若追加了多条 status / actual_outcome（状态变迁、先占位后回填），以最后一条为准。

CLI（供 Bash 编排层调用）：
  python3 dream_sim.py --kb-dir <kb> open-count [--report]
    stdout 只输出一个整数；--report 时把待闭环明细写到 stderr。
纯标准库，零兄弟依赖。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

SIM_REL_PATH = Path("meta") / "sim-proposals.md"
SIM_OPEN_STATUSES = ("proposed", "accepted")
SIM_PLACEHOLDER_RE = re.compile(r"(待|尚未|TBD|TODO|pending|未实测|未回填)", re.I)

_HEADING_RE = re.compile(r"^###\s+(SIM-[0-9A-Za-z-]+)\s*:?\s*(.*)$")
_STATUS_RE = re.compile(
    r"^\s*-\s*\*{0,2}status\*{0,2}\s*:\s*`?([A-Za-z_]+)`?\s*\(?\s*([0-9]{4}-[0-9]{2}-[0-9]{2})?"
)
_OUTCOME_RE = re.compile(r"^\s*-\s*\*{0,2}actual_outcome\*{0,2}\s*:\s*(.*)$")


def is_placeholder_outcome(value: Optional[str]) -> bool:
    """actual_outcome 缺失、为空或仍是占位文字（如"已落地，待实测后回填"）时返回 True。"""
    v = (value or "").strip()
    if not v:
        return True
    return bool(SIM_PLACEHOLDER_RE.search(v))


def parse_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    """把 meta/sim-proposals.md 解析为 [{id, title, status, date, actual_outcome}]。文件不存在返回 []。"""
    sim_path = Path(kb_root) / SIM_REL_PATH
    try:
        text = sim_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    proposals: List[Dict[str, Optional[str]]] = []
    current: Optional[Dict[str, Optional[str]]] = None
    for line in text.splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            if current is not None:
                proposals.append(current)
            current = {
                "id": heading.group(1),
                "title": heading.group(2).strip(),
                "status": "",
                "date": "",
                "actual_outcome": None,
            }
            continue
        if current is None:
            continue
        status_m = _STATUS_RE.match(line)
        if status_m:
            current["status"] = status_m.group(1).strip().lower()
            current["date"] = status_m.group(2) or ""
            continue
        outcome_m = _OUTCOME_RE.match(line)
        if outcome_m:
            current["actual_outcome"] = outcome_m.group(1).strip()
    if current is not None:
        proposals.append(current)
    return proposals


def open_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    """返回待闭环提案（status ∈ proposed/accepted 且 actual_outcome 为空或占位）。"""
    return [
        p
        for p in parse_sim_proposals(kb_root)
        if p.get("status") in SIM_OPEN_STATUSES and is_placeholder_outcome(p.get("actual_outcome"))
    ]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SIM 提案账本工具")
    ap.add_argument("--kb-dir", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_cnt = sub.add_parser("open-count", help="输出待闭环提案条数（stdout 仅一个整数）")
    p_cnt.add_argument("--report", action="store_true", help="把待闭环明细写到 stderr")
    a = ap.parse_args(argv)

    if a.cmd == "open-count":
        rows = open_sim_proposals(Path(a.kb_dir))
        if a.report and rows:
            print("--- SIM 提案待闭环 ---", file=sys.stderr)
            for r in rows:
                title = f"{r.get('id')}: {r.get('title')}"
                ao = (r.get("actual_outcome") or "")[:60]
                print(f"  - {title}  [{r.get('status')} {r.get('date') or ''}]  actual_outcome: {ao or '(空)'}", file=sys.stderr)
            print(f"  共 {len(rows)} 条 accepted/proposed 未回填 actual_outcome", file=sys.stderr)
        print(len(rows))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
