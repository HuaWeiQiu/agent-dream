#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Canonical SIM proposal ledger (meta/sim-proposals.md) parser and open-proposal detector."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
from typing import Dict, List, Optional

SIM_REL_PATH = Path("meta") / "sim-proposals.md"
SIM_OPEN_STATUSES = ("proposed", "accepted")
SIM_PLACEHOLDER_RE = re.compile(r"(待|尚未|TBD|TODO|pending|未实测|未回填)", re.I)

_HEADING_RE = re.compile(r"^###\s+(SIM-[0-9A-Za-z-]+)\s*:?\s*(.*)$")
_STATUS_RE = re.compile(r"^\s*-\s*\*{0,2}status\*{0,2}\s*:\s*`?([A-Za-z_]+)`?\s*\(?\s*([0-9]{4}-[0-9]{2}-[0-9]{2})?")
_OUTCOME_RE = re.compile(r"^\s*-\s*\*{0,2}actual_outcome\*{0,2}\s*:\s*(.*)$")


def is_placeholder_outcome(value: Optional[str]) -> bool:
    v = (value or "").strip()
    return not v or bool(SIM_PLACEHOLDER_RE.search(v))


def parse_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    try:
        text = (Path(kb_root) / SIM_REL_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    proposals: List[Dict[str, Optional[str]]] = []
    cur: Optional[Dict[str, Optional[str]]] = None
    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            cur = {"id": m.group(1), "title": m.group(2).strip(), "status": "", "date": "", "actual_outcome": None}
            proposals.append(cur)
            continue
        if cur is None:
            continue
        sm = _STATUS_RE.match(line)
        if sm:
            cur["status"], cur["date"] = sm.group(1).strip().lower(), sm.group(2) or ""
        elif (om := _OUTCOME_RE.match(line)):
            cur["actual_outcome"] = om.group(1).strip()
    return proposals


def open_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    return [p for p in parse_sim_proposals(kb_root) if p.get("status") in SIM_OPEN_STATUSES and is_placeholder_outcome(p.get("actual_outcome"))]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SIM 提案账本工具")
    ap.add_argument("--kb-dir", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_cnt = sub.add_parser("open-count", help="输出待闭环提案条数（stdout 仅一个整数）")
    p_cnt.add_argument("--report", action="store_true", help="把待闭环明细写到 stderr")
    a = ap.parse_args(argv)
    if a.cmd != "open-count":
        return 2
    rows = open_sim_proposals(Path(a.kb_dir))
    if a.report and rows:
        print("--- SIM 提案待闭环 ---", file=sys.stderr)
        for r in rows:
            ao = (r.get("actual_outcome") or "")[:60] or "(空)"
            print(f"  - {r.get('id')}: {r.get('title')}  [{r.get('status')} {r.get('date') or ''}]  actual_outcome: {ao}", file=sys.stderr)
        print(f"  共 {len(rows)} 条 accepted/proposed 未回填 actual_outcome", file=sys.stderr)
    print(len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
