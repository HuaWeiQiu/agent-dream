#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Canonical SIM proposal ledger (meta/sim-proposals.md) parser, negative-knowledge ledger & decision CLI."""

from __future__ import annotations

import argparse
import datetime
import gzip
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dream_io  # noqa: E402

SIM_REL_PATH = Path("meta") / "sim-proposals.md"
SIM_OPEN_STATUSES = ("proposed", "accepted", "pending_review")
SIM_VALID_DECISION_STATUSES = ("pending_review", "proposed", "accepted", "verified", "rejected", "rolled_back")
SIM_NEGATIVE_STATUSES = frozenset({"rejected", "rolled_back"})
SIM_PLACEHOLDER_RE = re.compile(r"(待|尚未|TBD|TODO|pending|未实测|未回填)", re.I)
NEGATIVE_LEDGER_HEADING = "## 负知识账本（Negative Knowledge Ledger — 不可回滚）"

_HEADING_RE = re.compile(r"^###\s+(SIM-[0-9A-Za-z-]+)\s*:?\s*(.*)$")
_STATUS_RE = re.compile(r"^\s*-\s*\*{0,2}status\*{0,2}\s*:\s*`?([A-Za-z_]+)`?\s*\(?\s*([0-9]{4}-[0-9]{2}-[0-9]{2})?")
_OUTCOME_RE = re.compile(r"^\s*-\s*\*{0,2}actual_outcome\*{0,2}\s*:\s*(.*)$")
_TARGET_RE = re.compile(r"^\s*-\s*\*{0,2}target_harness\*{0,2}\s*:\s*(.*)$")
_PATTERN_RE = re.compile(r"^\s*-\s*\*{0,2}problem_pattern\*{0,2}\s*:\s*(.*)$")
_NEG_LINE_RE = re.compile(
    r"^\s*-\s*\[([0-9]{4}-[0-9]{2}-[0-9]{2})\]\s*`?(SIM-[0-9A-Za-z-]+)`?\s*\(`?([A-Za-z_]+)`?\)\s*\|\s*target:\s*`?([^`|]*)`?\s*\|\s*reason:\s*(.+?)\s*$"
)
_ASCII_TOK_RE = re.compile(r"[a-z0-9][a-z0-9_.\-/]{1,39}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_WS_RE = re.compile(r"\s+")
_TX_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def is_placeholder_outcome(value: Optional[str]) -> bool:
    v = (value or "").strip()
    return not v or bool(SIM_PLACEHOLDER_RE.search(v))


def _sim_tokens(text: str) -> Set[str]:
    s = (text or "").lower()
    out: Set[str] = set()
    for m in _ASCII_TOK_RE.finditer(s):
        tok = m.group(0).strip("._/-")
        if len(tok) >= 2:
            out.add(tok)
            for part in re.split(r"[._/\-]+", tok):
                if len(part) >= 2:
                    out.add(part)
    for m in _CJK_RUN_RE.finditer(s):
        run = m.group(0)
        if len(run) <= 2:
            out.add(run)
        else:
            for i in range(len(run) - 1):
                out.add(run[i : i + 2])
    return out


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def parse_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    try:
        text = (Path(kb_root) / SIM_REL_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    proposals: List[Dict[str, Optional[str]]] = []
    cur: Optional[Dict[str, Optional[str]]] = None
    in_neg_section = False
    for line in text.splitlines():
        if line.strip().startswith("## "):
            in_neg_section = line.strip() == NEGATIVE_LEDGER_HEADING
            cur = None
            continue
        if in_neg_section:
            continue
        m = _HEADING_RE.match(line)
        if m:
            cur = {
                "id": m.group(1),
                "title": m.group(2).strip(),
                "status": "",
                "date": "",
                "target_harness": "",
                "problem_pattern": "",
                "actual_outcome": None,
            }
            proposals.append(cur)
            continue
        if cur is None:
            continue
        sm = _STATUS_RE.match(line)
        if sm:
            cur["status"], cur["date"] = sm.group(1).strip().lower(), sm.group(2) or ""
        elif (om := _OUTCOME_RE.match(line)):
            cur["actual_outcome"] = om.group(1).strip()
        elif (tm := _TARGET_RE.match(line)):
            cur["target_harness"] = tm.group(1).strip().strip("`")
        elif (pm := _PATTERN_RE.match(line)):
            cur["problem_pattern"] = pm.group(1).strip()
    return proposals


def open_sim_proposals(kb_root: Path) -> List[Dict[str, Optional[str]]]:
    return [
        p for p in parse_sim_proposals(kb_root)
        if p.get("status") in ("proposed", "accepted") and is_placeholder_outcome(p.get("actual_outcome"))
    ]


def parse_negative_ledger(kb_root: Path) -> List[Dict[str, str]]:
    """Return immutable negative-knowledge entries from ledger section + rejected/rolled_back proposals."""
    sim_path = Path(kb_root) / SIM_REL_PATH
    try:
        text = sim_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    by_id: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    in_neg = False
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("## "):
            in_neg = st == NEGATIVE_LEDGER_HEADING
            continue
        if not in_neg:
            continue
        m = _NEG_LINE_RE.match(line)
        if m:
            sid = m.group(2).strip()
            by_id[sid] = {
                "date": m.group(1).strip(),
                "id": sid,
                "status": m.group(3).strip().lower(),
                "target_harness": m.group(4).strip(),
                "reason": m.group(5).strip(),
                "title": "",
                "problem_pattern": "",
            }
            if sid not in order:
                order.append(sid)

    for p in parse_sim_proposals(kb_root):
        sid = str(p.get("id") or "")
        if not sid:
            continue
        if sid in by_id:
            by_id[sid]["title"] = str(p.get("title") or "")
            by_id[sid]["problem_pattern"] = str(p.get("problem_pattern") or "")
            if not by_id[sid]["target_harness"]:
                by_id[sid]["target_harness"] = str(p.get("target_harness") or "")
        elif str(p.get("status") or "") in SIM_NEGATIVE_STATUSES:
            reason = str(p.get("actual_outcome") or p.get("problem_pattern") or p.get("title") or "").strip()
            by_id[sid] = {
                "date": str(p.get("date") or ""),
                "id": sid,
                "status": str(p.get("status") or ""),
                "target_harness": str(p.get("target_harness") or ""),
                "reason": reason or "(no lesson recorded)",
                "title": str(p.get("title") or ""),
                "problem_pattern": str(p.get("problem_pattern") or ""),
            }
            order.append(sid)
    return [by_id[sid] for sid in order]


def render_negative_knowledge_prompt(kb_root: Path, *, max_entries: int = 12, max_chars: int = 2000) -> str:
    """Render compact negative-knowledge block for Extractor/Analyzer prompts (empty if none)."""
    entries = parse_negative_ledger(kb_root)
    if not entries:
        return ""
    lines = [
        "## 历史 SIM 负知识账本（已否决 / 已回滚 — 严禁重复提出同根因提案，除非出现新反证）",
    ]
    used = len(lines[0]) + 1
    for item in entries[-max_entries:]:
        tgt = item.get("target_harness") or "-"
        date_s = item.get("date") or "n/a"
        line = f"- [{date_s}] `{item['id']}` ({item['status']}) target=`{tgt}` | {item['reason']}"
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines) + "\n"


def find_negative_sim_conflict(
    kb_root: Path,
    sim_id: str,
    target_harness: str,
    title: str,
    problem_pattern: str,
    *,
    same_target_threshold: float = 0.50,
    cross_target_threshold: float = 0.65,
) -> Optional[Dict[str, Any]]:
    """Detect duplicate SIM ID or semantic overlap with previously rejected/rolled-back SIM proposals."""
    sid = (sim_id or "").strip()
    existing_ids = {str(p.get("id") or "") for p in parse_sim_proposals(kb_root)}
    neg_entries = parse_negative_ledger(kb_root)
    existing_ids.update(str(item.get("id") or "") for item in neg_entries if item.get("id"))
    if sid and sid in existing_ids:
        return {
            "kind": "duplicate_id",
            "matched_id": sid,
            "similarity": 1.0,
            "reason": f"duplicate_negative_sim: sim.id {sid!r} already exists in {SIM_REL_PATH.as_posix()}",
        }

    if not neg_entries:
        return None
    cand_tgt = (target_harness or "").strip().lower()
    cand_toks = _sim_tokens(" ".join(x for x in (title, problem_pattern) if x))
    if not cand_toks:
        return None

    best: Optional[Dict[str, Any]] = None
    for item in neg_entries:
        item_tgt = (item.get("target_harness") or "").strip().lower()
        orig_toks = _sim_tokens(" ".join(x for x in (item.get("title"), item.get("problem_pattern")) if x))
        reason_toks = _sim_tokens(item.get("reason") or "")
        sim_score = max(_jaccard(cand_toks, orig_toks), _jaccard(cand_toks, reason_toks))
        same_tgt = bool(cand_tgt and item_tgt and (cand_tgt == item_tgt or cand_tgt in item_tgt or item_tgt in cand_tgt))
        thresh = same_target_threshold if same_tgt else cross_target_threshold
        if sim_score >= thresh:
            if best is None or sim_score > best["similarity"]:
                best = {
                    "kind": "negative_conflict",
                    "matched_id": item["id"],
                    "similarity": round(sim_score, 3),
                    "lesson": item.get("reason", ""),
                    "reason": (
                        f"duplicate_negative_sim: overlaps {item['id']} ({item['status']}, sim={sim_score:.2f}); "
                        f"negative knowledge: {item.get('reason', '')}"
                    ),
                }
    return best


def _upsert_negative_ledger_line(text: str, entry_line: str, sim_id: str) -> str:
    """Append or update an immutable audit entry in the negative-knowledge ledger section (never deletes prior entries)."""
    lines = text.splitlines()
    sec_idx: Optional[int] = None
    for i, ln in enumerate(lines):
        if ln.strip() == NEGATIVE_LEDGER_HEADING:
            sec_idx = i
            break
    if sec_idx is None:
        base = text.rstrip()
        return (base + "\n\n" if base else "") + NEGATIVE_LEDGER_HEADING + "\n\n" + entry_line + "\n"

    end_idx = len(lines)
    for j in range(sec_idx + 1, len(lines)):
        if lines[j].strip().startswith("## "):
            end_idx = j
            break
    # Update matching SIM-ID line in place if already recorded, otherwise append before end_idx
    id_pat = re.compile(rf"`?{re.escape(sim_id)}`?\s*\(")
    for k in range(sec_idx + 1, end_idx):
        if id_pat.search(lines[k]):
            lines[k] = entry_line
            return "\n".join(lines) + "\n"
    insert_at = end_idx
    while insert_at > sec_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, entry_line)
    return "\n".join(lines) + "\n"


def decide_sim_proposal(
    kb_root: Path,
    sim_id: str,
    *,
    status: str,
    outcome: str = "",
    lesson: str = "",
    expected_sha256: Optional[str] = None,
    today: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically update a SIM proposal status/outcome; asymmetric rollback records immutable negative knowledge."""
    st = (status or "").strip().lower()
    if st not in SIM_VALID_DECISION_STATUSES:
        raise ValueError(f"unsupported SIM status: {status!r} (valid: {', '.join(SIM_VALID_DECISION_STATUSES)})")
    clean_lesson = _WS_RE.sub(" ", (lesson or "").strip())
    clean_outcome = _WS_RE.sub(" ", (outcome or "").strip())
    if st in SIM_NEGATIVE_STATUSES and not clean_lesson:
        raise ValueError(f"status={st!r} requires non-empty negative knowledge --lesson")

    kb_res = Path(kb_root).expanduser().resolve()
    sim_path = kb_res / SIM_REL_PATH
    if not sim_path.is_file():
        raise FileNotFoundError(f"SIM ledger not found: {sim_path}")

    date_s = (today or datetime.date.today().isoformat()).strip()
    with dream_io.kb_write_lock(kb_res):
        raw_bytes = sim_path.read_bytes()
        cur_sha = dream_io.sha256_bytes(raw_bytes)
        if expected_sha256 and cur_sha != expected_sha256:
            raise RuntimeError(f"CAS mismatch on {SIM_REL_PATH.as_posix()}: expected {expected_sha256[:12]}, got {cur_sha[:12]}")
        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()

        start_i: Optional[int] = None
        end_i = len(lines)
        for i, ln in enumerate(lines):
            m = _HEADING_RE.match(ln)
            if m and m.group(1) == sim_id:
                start_i = i
                for j in range(i + 1, len(lines)):
                    if lines[j].startswith("### ") or lines[j].startswith("## "):
                        end_i = j
                        break
                break
        if start_i is None:
            raise KeyError(f"SIM proposal not found: {sim_id}")

        block = lines[start_i:end_i]
        target_harness = ""
        status_idx: Optional[int] = None
        outcome_idx: Optional[int] = None
        for idx, bln in enumerate(block):
            if status_idx is None and _STATUS_RE.match(bln):
                status_idx = idx
            if outcome_idx is None and _OUTCOME_RE.match(bln):
                outcome_idx = idx
            if not target_harness and (tm := _TARGET_RE.match(bln)):
                target_harness = tm.group(1).strip().strip("`")

        new_status_line = f"- **status**: `{st}` ({date_s})"
        if status_idx is not None:
            block[status_idx] = new_status_line
        else:
            block.insert(1, new_status_line)
            if outcome_idx is not None:
                outcome_idx += 1

        eff_outcome = clean_outcome or (f"[{st}] {clean_lesson}" if clean_lesson else "")
        if eff_outcome:
            new_outcome_line = f"- **actual_outcome**: {eff_outcome}"
            if outcome_idx is not None:
                block[outcome_idx] = new_outcome_line
            else:
                insert_pos = len(block)
                while insert_pos > 1 and not block[insert_pos - 1].strip():
                    insert_pos -= 1
                block.insert(insert_pos, new_outcome_line)

        new_lines = lines[:start_i] + block + lines[end_i:]
        new_text = "\n".join(new_lines) + "\n"

        negative_recorded = False
        if st in SIM_NEGATIVE_STATUSES:
            tgt_disp = (target_harness or "(unspecified)").replace("|", "/").replace("`", "")
            entry_line = f"- [{date_s}] `{sim_id}` (`{st}`) | target: `{tgt_disp}` | reason: {clean_lesson}"
            new_text = _upsert_negative_ledger_line(new_text, entry_line, sim_id)
            negative_recorded = True

        dream_io.atomic_write_text(sim_path, new_text)
        new_sha = dream_io.sha256_bytes(new_text.encode("utf-8"))

    return {
        "ok": True,
        "id": sim_id,
        "status": st,
        "date": date_s,
        "actual_outcome": eff_outcome,
        "negative_recorded": negative_recorded,
        "sha256": new_sha,
    }


def _parse_iso_date(value: Optional[str]) -> Optional[datetime.date]:
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _transcript_date(path: Path) -> datetime.date:
    m = _TX_DATE_RE.search(path.name)
    if m:
        d = _parse_iso_date(m.group(1))
        if d is not None:
            return d
    try:
        return datetime.date.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return datetime.date.min


def _read_transcript_head(path: Path, max_bytes: int = 262144) -> str:
    try:
        if path.name.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                return fh.read(max_bytes)
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(max_bytes)
    except OSError:
        return ""


def audit_open_proposals(
    kb_root: Path,
    *,
    min_observe_days: int = 7,
    min_scanned: int = 3,
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Audit open SIM proposals against post-adoption transcripts for recurrence or verification readiness."""
    kb = Path(kb_root)
    ref_today = today or datetime.date.today()
    min_days = max(1, int(min_observe_days))
    min_sc = max(1, int(min_scanned))
    open_props = open_sim_proposals(kb)

    tx_dir = kb / ".dream" / "transcripts"
    tx_docs: List[Tuple[datetime.date, str, Set[str]]] = []
    if tx_dir.is_dir():
        paths = sorted(
            [p for p in tx_dir.iterdir() if p.is_file() and (p.name.endswith(".txt") or p.name.endswith(".txt.gz"))],
            key=lambda p: p.name,
        )
        for p in paths:
            raw = _read_transcript_head(p)
            if raw:
                tx_docs.append((_transcript_date(p), p.name, _sim_tokens(raw)))

    summary = {"recommend_verify": 0, "recurrence_detected": 0, "observing": 0}
    items: List[Dict[str, Any]] = []
    for prop in open_props:
        prop_date = _parse_iso_date(prop.get("date"))
        observe_days = max(0, (ref_today - prop_date).days) if prop_date is not None else 0
        sig_toks = _sim_tokens(f"{prop.get('title') or ''} {prop.get('problem_pattern') or ''}")
        scanned = 0
        hits: List[str] = []
        if prop_date is not None:
            for t_date, t_name, doc_toks in tx_docs:
                if t_date <= prop_date:
                    continue
                scanned += 1
                if len(sig_toks) >= 2:
                    overlap = len(sig_toks & doc_toks)
                    if overlap >= 2 and (overlap / float(len(sig_toks))) >= 0.55:
                        hits.append(t_name)

        if hits:
            audit_status = "recurrence_detected"
        elif observe_days >= min_days and scanned >= min_sc:
            audit_status = "recommend_verify"
        else:
            audit_status = "observing"
        summary[audit_status] += 1
        items.append({
            "id": str(prop.get("id") or ""),
            "title": str(prop.get("title") or ""),
            "status": str(prop.get("status") or ""),
            "date": str(prop.get("date") or ""),
            "target_harness": str(prop.get("target_harness") or ""),
            "observe_days": observe_days,
            "scanned_transcripts": scanned,
            "recurrence_hits": len(hits),
            "matched_transcripts": hits[:5],
            "audit_status": audit_status,
        })

    return {
        "today": ref_today.isoformat(),
        "open_count": len(items),
        "min_observe_days": min_days,
        "min_scanned": min_sc,
        "summary": summary,
        "items": items,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="SIM 提案与负知识账本工具")
    ap.add_argument("--kb-dir", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_cnt = sub.add_parser("open-count", help="输出待闭环提案条数（stdout 仅一个整数）")
    p_cnt.add_argument("--report", action="store_true", help="把待闭环明细写到 stderr")

    p_list = sub.add_parser("list", help="列出全部 SIM 提案及负知识账本")
    p_list.add_argument("--status", default="", help="按状态过滤（如 pending_review/accepted/rejected/rolled_back）")
    p_list.add_argument("--json", action="store_true", help="JSON 格式输出")

    p_dec = sub.add_parser("decide", help="审批/回填/否决/非对称回滚指定 SIM 提案")
    p_dec.add_argument("sim_id", help="如 SIM-2026-12-01-01")
    p_dec.add_argument("--status", required=True, choices=SIM_VALID_DECISION_STATUSES)
    p_dec.add_argument("--outcome", default="", help="实测结果 actual_outcome")
    p_dec.add_argument("--lesson", default="", help="rejected/rolled_back 必填：负知识教训（永久保留不可回滚）")
    p_dec.add_argument("--expected-sha256", default="", help="可选 CAS 校验哈希")
    p_dec.add_argument("--json", action="store_true")

    p_neg = sub.add_parser("negative-context", help="输出可注入蒸馏 Prompt 的负知识摘要")
    p_neg.add_argument("--max-entries", type=int, default=12)
    p_neg.add_argument("--max-chars", type=int, default=2000)

    p_aud = sub.add_parser("audit", help="对长期悬置的 SIM 提案做事后复发与验证审计")
    p_aud.add_argument("--days", type=int, default=7)
    p_aud.add_argument("--min-scanned", type=int, default=3)
    p_aud.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    kb = Path(a.kb_dir)

    if a.cmd == "open-count":
        rows = open_sim_proposals(kb)
        if a.report and rows:
            print("--- SIM 提案待闭环 ---", file=sys.stderr)
            for r in rows:
                ao = (r.get("actual_outcome") or "")[:60] or "(空)"
                print(f"  - {r.get('id')}: {r.get('title')}  [{r.get('status')} {r.get('date') or ''}]  actual_outcome: {ao}", file=sys.stderr)
            print(f"  共 {len(rows)} 条 accepted/proposed 未回填 actual_outcome", file=sys.stderr)
        print(len(rows))
        return 0

    if a.cmd == "list":
        props = parse_sim_proposals(kb)
        if a.status:
            props = [p for p in props if (p.get("status") or "") == a.status.strip().lower()]
        negs = parse_negative_ledger(kb)
        if a.json:
            print(json.dumps({"proposals": props, "negative_ledger": negs}, ensure_ascii=False, indent=2))
            return 0
        print(f"SIM proposals ({len(props)}):")
        for p in props:
            print(f"  - {p['id']} [{p.get('status') or '?'}] {p.get('title')}")
        if negs:
            print(f"\nNegative Knowledge Ledger ({len(negs)}):")
            for n in negs:
                print(f"  - [{n.get('date') or 'n/a'}] {n['id']} ({n['status']}) {n.get('target_harness') or '-'}: {n['reason']}")
        return 0

    if a.cmd == "decide":
        try:
            res = decide_sim_proposal(
                kb,
                a.sim_id,
                status=a.status,
                outcome=a.outcome,
                lesson=a.lesson,
                expected_sha256=(a.expected_sha256 or None),
            )
        except (ValueError, KeyError, FileNotFoundError, RuntimeError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            neg_tag = " + 已写入负知识账本" if res["negative_recorded"] else ""
            print(f"已更新 {res['id']} -> {res['status']} ({res['date']}){neg_tag}")
        return 0

    if a.cmd == "negative-context":
        txt = render_negative_knowledge_prompt(kb, max_entries=a.max_entries, max_chars=a.max_chars)
        if txt:
            sys.stdout.write(txt)
        return 0

    if a.cmd == "audit":
        rep = audit_open_proposals(kb, min_observe_days=a.days, min_scanned=a.min_scanned)
        if a.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        s = rep["summary"]
        print(
            f"SIM Open Audit ({rep['today']}): open={rep['open_count']} | "
            f"recommend_verify={s['recommend_verify']} recurrence_detected={s['recurrence_detected']} observing={s['observing']}"
        )
        for it in rep["items"]:
            tag = {
                "recommend_verify": "[建议验证]",
                "recurrence_detected": "[检测到复发]",
                "observing": "[观察中]",
            }.get(it["audit_status"], it["audit_status"])
            extra = f" | matched={','.join(it['matched_transcripts'])}" if it["matched_transcripts"] else ""
            print(
                f"  - {tag} {it['id']} ({it['date'] or 'n/a'}, {it['observe_days']}d, "
                f"scanned={it['scanned_transcripts']}, hits={it['recurrence_hits']}) {it['title']}{extra}"
            )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
