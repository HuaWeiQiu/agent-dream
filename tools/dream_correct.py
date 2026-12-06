#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dream_correct.py — Tri-state fact correction engine (Write-Correctness Laws, stdlib-only).

Tri-state + military-rule classification:
- AUTHORITATIVE    : Single canonical living note updated in place (with date/verified refresh).
- RESTATEMENT      : Other living notes restating the old claim in prose; refactored into [[auth-slug]]
                     (or reported without mutation under --refactor report-only).
- PROTECTED_REVIEW : Non-authoritative notes with locked: true or type: military-rule; NEVER auto-edited.
- HISTORICAL       : .dream/, _index.md, meta/, stubs, superseded/archived notes, and (by default)
                     type: case-history notes; STRICTLY PRESERVED.

Safety guarantees:
- Dry-run by default; explicit --apply (or --apply-plan) required to write.
- Syntax barriers protect YAML frontmatter, fenced code blocks, inline code, [[wikilinks]],
  Markdown links, URLs, and HTML comments.
- SHA-256 Compare-and-Swap (CAS) + exclusive lock + dream_governance CAS snapshot + automatic
  deep validate.py gate (auto-rollback on any failure) + dream_brain rebuild + undoable history ledger.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dream_brain  # noqa: E402
import dream_config  # noqa: E402
import dream_governance  # noqa: E402
import dream_io  # noqa: E402
import dream_store  # noqa: E402
import dream_yaml  # noqa: E402
import validate  # noqa: E402

INDEX_NAME = "_index.md"
PLAN_SCHEMA_VERSION = 1

_PROTECTED_SPAN_RE = re.compile(
    r"<!--[\s\S]*?-->"
    r"|(?<!`)(`+)(?!`)(?:(?!\1)[^\n])*?\1(?!`)"
    r"|\[\[[^\]\n]+\]\]"
    r"|\[[^\]]*\]\([^)\n]+\)"
    r"|https?://[^\s<>\[\]()\"']+"
)
_VALID_FROM_LINE_RE = re.compile(r"^(\s*valid[_-]from\s*:\s*)(.*)$", re.MULTILINE)
_VERIFIED_AT_LINE_RE = re.compile(r"^(\s*verified[_-]at\s*:\s*)(.*)$", re.MULTILINE)
_META_BLOCK_RE = re.compile(r"^metadata\s*:\s*$", re.MULTILINE)
_RUN_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _fm_field(fields: Dict[str, str], meta: Dict[str, str], key: str) -> str:
    nk = dream_yaml.norm_key(key)
    raw = fields.get(nk) if nk in fields else meta.get(nk)
    return dream_yaml.clean_scalar(raw)


def _is_truthy(raw: str) -> bool:
    return (raw or "").strip().lower() in ("true", "yes", "1", "on")


def _build_diff(rel: str, old_text: str, new_text: str, *, max_lines: int = 120) -> str:
    diff_lines = dream_io.build_unified_diff(rel, old_text, new_text).splitlines()
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines] + [f"... ({len(diff_lines) - max_lines} more diff lines truncated)"]
    return "\n".join(diff_lines)


def _replace_outside_protected(
    line: str, pattern: re.Pattern, repl: str
) -> Tuple[str, int]:
    """Replace pattern matches only in plain prose outside inline code, links, URLs, and HTML comments."""
    out: List[str] = []
    pos = 0
    total = 0
    for m in _PROTECTED_SPAN_RE.finditer(line):
        seg = line[pos : m.start()]
        if seg:
            new_seg, cnt = pattern.subn(lambda _: repl, seg)
            out.append(new_seg)
            total += cnt
        out.append(m.group(0))
        pos = m.end()
    tail = line[pos:]
    if tail:
        new_tail, cnt = pattern.subn(lambda _: repl, tail)
        out.append(new_tail)
        total += cnt
    return "".join(out), total


def _rewrite_body_lines(
    body: str, pattern: re.Pattern, repl: str
) -> Tuple[str, int, List[Dict[str, Any]]]:
    """Rewrite matching prose lines outside fenced code blocks, multiline HTML comments, and protected spans."""
    lines = body.splitlines(keepends=True)
    non_fence_set = {ln_no for ln_no, _ in dream_io.iter_non_fence_lines(body)}
    new_lines: List[str] = []
    total_hits = 0
    matches: List[Dict[str, Any]] = []
    in_html_comment = False

    def _rewrite_with_comment_state(text: str) -> Tuple[str, int]:
        nonlocal in_html_comment
        out_parts: List[str] = []
        hits = 0
        pos = 0
        n = len(text)
        while pos < n:
            if in_html_comment:
                end_idx = text.find("-->", pos)
                if end_idx < 0:
                    out_parts.append(text[pos:])
                    return "".join(out_parts), hits
                out_parts.append(text[pos : end_idx + 3])
                in_html_comment = False
                pos = end_idx + 3
            else:
                open_idx = text.find("<!--", pos)
                if open_idx < 0:
                    seg, c = _replace_outside_protected(text[pos:], pattern, repl)
                    out_parts.append(seg)
                    hits += c
                    return "".join(out_parts), hits
                close_idx = text.find("-->", open_idx + 4)
                if close_idx >= 0:
                    seg, c = _replace_outside_protected(text[pos : close_idx + 3], pattern, repl)
                    out_parts.append(seg)
                    hits += c
                    pos = close_idx + 3
                else:
                    if open_idx > pos:
                        seg, c = _replace_outside_protected(text[pos:open_idx], pattern, repl)
                        out_parts.append(seg)
                        hits += c
                    out_parts.append(text[open_idx:])
                    in_html_comment = True
                    return "".join(out_parts), hits
        return "".join(out_parts), hits

    for idx, raw_line in enumerate(lines, 1):
        if idx not in non_fence_set:
            new_lines.append(raw_line)
            continue
        eol = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else "")
        core = raw_line[: len(raw_line) - len(eol)] if eol else raw_line
        new_core, cnt = _rewrite_with_comment_state(core)
        if cnt > 0:
            total_hits += cnt
            matches.append({"line": idx, "before": core.strip()[:140], "after": new_core.strip()[:140], "count": cnt})
            new_lines.append(new_core + eol)
        else:
            new_lines.append(raw_line)
    return "".join(new_lines), total_hits, matches


def _bump_frontmatter_dates(fm_text: Optional[str], today: str, *, set_verified_at: bool = True) -> Optional[str]:
    if fm_text is None:
        return None
    updated = _VALID_FROM_LINE_RE.sub(lambda m: f"{m.group(1)}{today}", fm_text, count=1)
    if set_verified_at:
        if _VERIFIED_AT_LINE_RE.search(updated):
            updated = _VERIFIED_AT_LINE_RE.sub(lambda m: f"{m.group(1)}{today}", updated, count=1)
        elif _META_BLOCK_RE.search(updated):
            updated = _META_BLOCK_RE.sub(f"metadata:\n  verified_at: {today}", updated, count=1)
        else:
            updated = updated.rstrip("\n") + f"\nverified_at: {today}"
    return updated


def _reassemble_note(raw_text: str, new_fm: Optional[str], new_body: str) -> str:
    if new_fm is None:
        return new_body
    # Preserve standard YAML frontmatter delimiters and up to one blank separator line
    has_blank = new_body.startswith(("\n\n", "\r\n\r\n"))
    body_part = ("\n" if has_blank else "") + new_body.lstrip("\r\n")
    return f"---\n{new_fm.strip(chr(10))}\n---\n{body_part}"


def _resolve_authoritative(kb_root: Path, target_arg: str) -> Tuple[Path, str]:
    raw = (target_arg or "").strip()
    if not raw:
        raise ValueError("--target must be non-empty")
    cleaned = dream_yaml.normalize_slug(raw) if raw.startswith("[[") else raw
    cand_paths: List[Path] = []
    p_direct = Path(cleaned)
    if p_direct.is_absolute():
        cand_paths.append(p_direct)
    else:
        cand_paths.append(kb_root / cleaned)
        if not cleaned.endswith(".md"):
            cand_paths.append(kb_root / f"{cleaned}.md")

    resolved: Optional[Path] = None
    for cp in cand_paths:
        if cp.is_file():
            resolved = cp.resolve()
            break

    if resolved is None:
        want = dream_yaml.normalize_slug(cleaned).lower()
        matches = [
            p.resolve() for p in dream_io.collect_md_files(kb_root, include_index=False)
            if p.stem.lower() == want
        ]
        if len(matches) == 1:
            resolved = matches[0]
        elif len(matches) > 1:
            rels = ", ".join(m.relative_to(kb_root).as_posix() for m in matches)
            raise ValueError(f"ambiguous target slug {target_arg!r}; specify relative path: {rels}")
        else:
            raise FileNotFoundError(f"authoritative target note not found: {target_arg}")

    if not dream_io.is_within(resolved, kb_root):
        raise ValueError(f"target escapes kb_dir sandbox: {target_arg}")
    rel = resolved.relative_to(kb_root).as_posix()
    parts = Path(rel).parts
    if any(seg.startswith(".") or seg.lower() == ".dream" for seg in parts):
        raise ValueError(f"target cannot be inside hidden/.dream path: {rel}")
    if rel == INDEX_NAME or not rel.startswith(("projects/", "lessons/")):
        raise ValueError(f"authoritative target must live under projects/ or lessons/: {rel}")
    return resolved, rel


def _classify_non_authoritative(
    rel: str,
    fields: Dict[str, str],
    meta: Dict[str, str],
    body: str,
    *,
    include_case_history: bool = False,
) -> Tuple[str, str]:
    """Return (role, reason) where role in {'HISTORICAL', 'PROTECTED_REVIEW', 'RESTATEMENT'}."""
    if rel == INDEX_NAME or rel.startswith("meta/") or any(p.startswith(".") for p in Path(rel).parts):
        return "HISTORICAL", "reserved/meta file"
    if dream_yaml.is_stub_body(body):
        return "HISTORICAL", "moved stub"
    st = _fm_field(fields, meta, "status").lower()
    if st in ("archived", "deprecated") or st.startswith("superseded"):
        return "HISTORICAL", f"status={st}"
    sup_by = fields.get("superseded-by", meta.get("superseded-by"))
    if not dream_yaml.is_empty_value(sup_by):
        return "HISTORICAL", "superseded-by set"
    nt = _fm_field(fields, meta, "type").lower()
    if nt == "case-history" and not include_case_history:
        return "HISTORICAL", "type=case-history (frozen by default)"
    if _is_truthy(_fm_field(fields, meta, "locked")) or nt == "military-rule":
        return "PROTECTED_REVIEW", "locked or military-rule (manual review required)"
    return "RESTATEMENT", "living note"


def _same_scope(auth_rel: str, cand_rel: str, scope: str) -> bool:
    if scope == "all":
        return True
    auth_parts = Path(auth_rel).parts
    if len(auth_parts) >= 2 and auth_parts[0] == "projects":
        prefix = f"projects/{auth_parts[1]}/"
        return cand_rel.startswith(prefix)
    return True


def build_correction_plan(
    kb_dir: Path,
    *,
    target: str,
    old_text: str,
    new_text: Optional[str] = None,
    regex: bool = False,
    append_correction: str = "",
    scope: str = "project",
    refactor: str = "link",
    link_template: str = "详见 [[{slug}]]",
    include_case_history: bool = False,
    bump_date: bool = True,
    today: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a read-only tri-state correction plan with SHA-256 CAS hashes and unified diffs."""
    if scope not in ("project", "all"):
        raise ValueError(f"invalid scope: {scope!r} (expected 'project' or 'all')")
    if refactor not in ("link", "report-only"):
        raise ValueError(f"invalid refactor mode: {refactor!r} (expected 'link' or 'report-only')")
    if not old_text:
        raise ValueError("--old must be a non-empty string")
    if new_text is None and not append_correction:
        raise ValueError("either --new or --append-correction is required")

    kb_root = Path(kb_dir).expanduser().resolve()
    if not kb_root.is_dir():
        raise FileNotFoundError(f"kb_dir does not exist: {kb_root}")

    auth_path, auth_rel = _resolve_authoritative(kb_root, target)
    auth_bytes = auth_path.read_bytes()
    auth_sha = dream_io.sha256_bytes(auth_bytes)
    auth_raw = auth_bytes.decode("utf-8", errors="replace")
    auth_fm, auth_body = dream_yaml.split_frontmatter(auth_raw)
    auth_fields, auth_meta = dream_yaml.parse_frontmatter(auth_fm)
    if dream_yaml.is_stub_body(auth_body):
        raise ValueError(f"authoritative target cannot be a stub: {auth_rel}")
    auth_st = _fm_field(auth_fields, auth_meta, "status").lower()
    auth_sup_by = _fm_field(auth_fields, auth_meta, "superseded-by")
    if auth_st in ("archived", "deprecated") or auth_st.startswith("superseded"):
        raise ValueError(f"authoritative target is {auth_st}: {auth_rel}")
    if auth_sup_by and not dream_yaml.is_empty_value(auth_sup_by):
        raise ValueError(f"authoritative target is superseded-by {auth_sup_by}: {auth_rel}")

    auth_slug = auth_path.stem
    date_s = (today or datetime.date.today().isoformat()).strip()
    pat = re.compile(old_text) if regex else re.compile(re.escape(old_text))

    # 1) Authoritative update
    auth_matches: List[Dict[str, Any]] = []
    auth_new_body = auth_body
    auth_repl_cnt = 0
    if new_text is not None:
        auth_new_body, auth_repl_cnt, auth_matches = _rewrite_body_lines(auth_body, pat, new_text)
    if append_correction:
        sec = f"\n\n## {date_s} 权威事实修订\n\n{append_correction.strip()}\n"
        auth_new_body = auth_new_body.rstrip() + sec
        auth_repl_cnt += 1

    auth_new_fm = _bump_frontmatter_dates(auth_fm, date_s) if (bump_date and auth_repl_cnt > 0) else auth_fm
    auth_candidate = _reassemble_note(auth_raw, auth_new_fm, auth_new_body) if auth_repl_cnt > 0 else auth_raw

    mutations: List[Dict[str, Any]] = []
    if auth_candidate != auth_raw:
        mutations.append({
            "rel": auth_rel,
            "role": "AUTHORITATIVE",
            "expected_sha256": auth_sha,
            "replacements": auth_repl_cnt,
            "matches": auth_matches,
            "diff": _build_diff(auth_rel, auth_raw, auth_candidate),
            "new_text": auth_candidate,
        })

    # 2) Sweep other Markdown files into HISTORICAL / PROTECTED_REVIEW / RESTATEMENT
    link_repl = link_template.format(slug=auth_slug, rel=auth_rel)
    historical: List[Dict[str, Any]] = []
    protected_review: List[Dict[str, Any]] = []
    restatements_report: List[Dict[str, Any]] = []

    for md_path in dream_io.collect_md_files(kb_root, include_index=True):
        res_p = md_path.resolve()
        rel = res_p.relative_to(kb_root).as_posix()
        if rel == auth_rel:
            continue
        if not _same_scope(auth_rel, rel, scope):
            continue
        try:
            raw_b = res_p.read_bytes()
        except OSError:
            continue
        raw_t = raw_b.decode("utf-8", errors="replace")
        fm_t, body_t = dream_yaml.split_frontmatter(raw_t)
        fields_t, meta_t = dream_yaml.parse_frontmatter(fm_t)

        role, reason = _classify_non_authoritative(
            rel, fields_t, meta_t, body_t, include_case_history=include_case_history
        )
        # Check if prose even mentions the old fact
        cand_body, hit_cnt, line_hits = _rewrite_body_lines(body_t, pat, link_repl)
        if hit_cnt == 0:
            continue

        if role == "HISTORICAL":
            historical.append({"rel": rel, "reason": reason, "hits": hit_cnt, "lines": [m["line"] for m in line_hits]})
            continue
        if role == "PROTECTED_REVIEW":
            protected_review.append({
                "rel": rel,
                "reason": reason,
                "hits": hit_cnt,
                "matches": line_hits,
            })
            continue

        # RESTATEMENT
        restatements_report.append({"rel": rel, "hits": hit_cnt, "matches": line_hits})
        if refactor == "link":
            new_full = _reassemble_note(raw_t, fm_t, cand_body)
            if new_full != raw_t:
                mutations.append({
                    "rel": rel,
                    "role": "RESTATEMENT",
                    "expected_sha256": dream_io.sha256_bytes(raw_b),
                    "replacements": hit_cnt,
                    "matches": line_hits,
                    "diff": _build_diff(rel, raw_t, new_full),
                    "new_text": new_full,
                })

    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "generated_at": dream_io.now_iso(),
        "kb_dir": str(kb_root),
        "authoritative": {"rel": auth_rel, "slug": auth_slug, "matched_in_target": auth_repl_cnt},
        "options": {
            "old": old_text,
            "new": new_text,
            "regex": regex,
            "scope": scope,
            "refactor": refactor,
            "link_template": link_template,
            "include_case_history": include_case_history,
        },
        "summary": {
            "mutations": len(mutations),
            "authoritative_changed": sum(1 for m in mutations if m["role"] == "AUTHORITATIVE"),
            "restatements_to_refactor": sum(1 for m in mutations if m["role"] == "RESTATEMENT"),
            "restatements_found": len(restatements_report),
            "protected_review": len(protected_review),
            "historical_preserved": len(historical),
        },
        "mutations": mutations,
        "restatements": restatements_report,
        "protected_review": protected_review,
        "historical": historical,
    }


def apply_correction_plan(
    kb_dir: Path,
    plan: Dict[str, Any],
    *,
    run_id: Optional[str] = None,
    rebuild_brain: bool = True,
) -> Dict[str, Any]:
    """Apply a correction plan atomically with SHA-256 CAS, snapshot, deep validate, and auto-rollback."""
    if not isinstance(plan, dict) or plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        raise ValueError("invalid correction plan envelope")
    mutations = plan.get("mutations")
    if not isinstance(mutations, list):
        raise ValueError("correction plan missing mutations list")

    kb_root = Path(kb_dir).expanduser().resolve()
    if not mutations:
        return {"ok": True, "applied": 0, "run_id": "", "modified": [], "rolled_back": False}

    rid = _RUN_ID_SAFE_RE.sub(
        "-",
        (run_id or f"correct-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:20]}-{os.getpid()}"),
    ).strip("-")

    with dream_io.kb_write_lock(kb_root):
        # 1) Pre-flight strict path sandbox + policy guard + SHA-256 CAS check (0 mutations on any drift)
        staged: List[Tuple[str, Path, str]] = []
        for item in mutations:
            rel = str(item.get("rel") or "")
            exp_sha = str(item.get("expected_sha256") or "")
            new_text = item.get("new_text")
            if not rel or not exp_sha or not isinstance(new_text, str):
                raise ValueError(f"malformed mutation entry: {rel!r}")
            dst = (kb_root / rel).resolve()
            if not dream_io.is_within(dst, kb_root) or dst == kb_root or not dst.is_file():
                raise FileNotFoundError(f"target missing or outside kb_dir: {rel}")
            norm_rel = dst.relative_to(kb_root).as_posix()
            parts = norm_rel.split("/")
            if (
                norm_rel == INDEX_NAME
                or parts[0] in (".dream", "meta")
                or any(p.startswith(".") for p in parts)
                or dst.suffix.lower() != ".md"
            ):
                raise ValueError(f"plan mutation targets protected path: {norm_rel}")
            raw_b = dst.read_bytes()
            cur_sha = dream_io.sha256_bytes(raw_b)
            if cur_sha != exp_sha:
                raise RuntimeError(
                    f"CAS mismatch on {rel}: expected {exp_sha[:12]}, got {cur_sha[:12]} (aborted with 0 files written)"
                )
            cur_fm, cur_body = dream_yaml.split_frontmatter(raw_b.decode("utf-8", errors="replace"))
            cur_fields, cur_meta = dream_yaml.parse_frontmatter(cur_fm)
            if dream_yaml.is_stub_body(cur_body):
                raise ValueError(f"plan mutation targets moved stub: {norm_rel}")
            if str(item.get("role") or "") != "AUTHORITATIVE":
                cur_type = _fm_field(cur_fields, cur_meta, "type").lower()
                if _is_truthy(_fm_field(cur_fields, cur_meta, "locked")) or cur_type == "military-rule":
                    raise ValueError(f"plan mutation targets PROTECTED_REVIEW note: {norm_rel}")
            staged.append((norm_rel, dst, new_text))

        # 2) Take governance CAS snapshot (enables automatic rollback and later `dream_gate.sh undo`)
        dream_governance.run_snapshot(kb_root, rid)

        # 3) Write all staged files atomically
        touched_rels = [rel for rel, _, _ in staged]
        try:
            for _, dst, new_text in staged:
                dream_io.atomic_write_text(dst, new_text)
        except Exception:
            dream_governance.run_undo(kb_root, rid, force=True)
            raise

        # 4) Run deep validate gate on all modified files; auto-rollback on ANY failure
        rep = validate.validate_batch(kb_root, files=touched_rels, mode="deep")
        if rep.has_fail():
            undo_res = dream_governance.run_undo(kb_root, rid, force=True)
            return {
                "ok": False,
                "applied": 0,
                "run_id": rid,
                "modified": [],
                "rolled_back": True,
                "undo": undo_res,
                "validation": rep.to_dict(),
            }

        # 5) Commit governance diff & record in runtime ledger
        dream_governance.run_check_diff(kb_root, rid, allow_locked=True, allow_shrink=True)
        dream_store.append_run(
            kb_root,
            {
                "run_id": rid,
                "timestamp": dream_io.now_iso(),
                "status": "success",
                "mode": "correct",
                "message": f"tri-state correction on {plan.get('authoritative', {}).get('rel', '')} ({len(touched_rels)} files)",
                "modified": touched_rels,
                "validated_files": len(touched_rels),
            },
        )
        if rebuild_brain:
            try:
                dream_brain.build_brain_graph(kb_root, prune=False)
            except Exception as exc:
                print(f"[dream_correct] warning: brain rebuild failed: {exc}", file=sys.stderr)

    return {
        "ok": True,
        "applied": len(touched_rels),
        "run_id": rid,
        "modified": touched_rels,
        "rolled_back": False,
        "protected_review": plan.get("protected_review", []),
        "historical_preserved": len(plan.get("historical", [])),
    }


def _print_plan_human(plan: Dict[str, Any]) -> None:
    s = plan["summary"]
    auth = plan["authoritative"]
    print(f"=== 三态事实纠错计划 (dry-run) ===")
    print(f"权威笔记: {auth['rel']} ([[{auth['slug']}]]) | 命中 {auth['matched_in_target']} 处")
    print(
        f"汇总: 待修改 {s['mutations']} 篇 (权威 {s['authoritative_changed']} + 复述转链 {s['restatements_to_refactor']}) | "
        f"军规人工复核 {s['protected_review']} 篇 | 历史冻结 {s['historical_preserved']} 篇"
    )
    if plan["protected_review"]:
        print("\n[PROTECTED_REVIEW — 军规/锁定笔记，严禁自动改写，请人工审阅]")
        for p in plan["protected_review"]:
            print(f"  - {p['rel']} ({p['reason']}, {p['hits']} 处命中)")
    if plan["historical"]:
        print("\n[HISTORICAL — 历史/归档冻结，严格保留原貌]")
        for h in plan["historical"]:
            print(f"  - {h['rel']} ({h['reason']}, 保留 {h['hits']} 处历史陈述)")
    for m in plan["mutations"]:
        print(f"\n--- [{m['role']}] {m['rel']} ({m['replacements']} 处替换) ---")
        print(m["diff"])


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="三态事实纠错引擎（Write-Correctness Laws，默认只读 dry-run）")
    ap.add_argument("--kb-dir", default=None, help="知识库目录（默认读取 dream_config）")
    ap.add_argument("--target", default="", help="唯一权威笔记（slug 或相对路径，如 projects/app/rule.md）")
    ap.add_argument("--old", default="", help="要纠错的旧陈述字面串（配合 --regex 可用正则）")
    ap.add_argument("--new", default=None, help="权威页中替换为的新陈述")
    ap.add_argument("--append-correction", default="", help="可选：向权威页追加修订说明章节")
    ap.add_argument("--regex", action="store_true", help="将 --old 按正则表达式匹配")
    ap.add_argument("--scope", choices=("project", "all"), default="project", help="扫描范围：同项目或全库")
    ap.add_argument("--refactor", choices=("link", "report-only"), default="link", help="其它活笔记复述处理方式")
    ap.add_argument("--link-template", default="详见 [[{slug}]]", help="复述转链模板（支持 {slug} / {rel}）")
    ap.add_argument("--include-case-history", action="store_true", help="显式允许扫描 type: case-history（默认冻结）")
    ap.add_argument("--no-bump-date", action="store_true", help="不刷新权威页 valid_from / verified_at")
    ap.add_argument("--plan-out", default="", help="将只读纠错计划写入 JSON 文件（0600）")
    ap.add_argument("--apply-plan", default="", help="从已审阅的计划 JSON 原子执行（带 CAS 校验）")
    ap.add_argument("--apply", action="store_true", help="立即原子执行（含 CAS + 快照 + validate 自动回滚）")
    ap.add_argument("--no-rebuild-brain", action="store_true", help="执行后不重建 brain.db")
    ap.add_argument("--json", action="store_true", help="JSON 格式输出")
    return ap.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = parse_args(argv)
    kb_dir = Path(a.kb_dir).expanduser().resolve() if a.kb_dir else dream_config.resolve_kb_dir()

    try:
        if a.apply_plan:
            plan = dream_io.load_json(Path(a.apply_plan).expanduser(), None)
            if not isinstance(plan, dict):
                raise ValueError(f"unable to load plan JSON: {a.apply_plan}")
            res = apply_correction_plan(kb_dir, plan, rebuild_brain=not a.no_rebuild_brain)
            if a.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                if res["ok"]:
                    print(f"已原子应用纠错 run_id={res['run_id']}（修改 {res['applied']} 篇；可用 dream_gate.sh undo {res['run_id']} 撤销）")
                else:
                    print(f"校验未通过，已自动全量回滚 run_id={res['run_id']}", file=sys.stderr)
            return 0 if res["ok"] else 1

        plan = build_correction_plan(
            kb_dir,
            target=a.target,
            old_text=a.old,
            new_text=a.new,
            regex=bool(a.regex),
            append_correction=a.append_correction,
            scope=a.scope,
            refactor=a.refactor,
            link_template=a.link_template,
            include_case_history=bool(a.include_case_history),
            bump_date=not a.no_bump_date,
        )
        if a.plan_out:
            dream_io.save_json(Path(a.plan_out).expanduser(), plan, mode=0o600)

        if not a.apply:
            if a.json:
                # Omit full new_text unless saved to plan_out to keep stdout concise
                slim = {**plan, "mutations": [{k: v for k, v in m.items() if k != "new_text"} for m in plan["mutations"]]}
                print(json.dumps(slim, ensure_ascii=False, indent=2))
            else:
                _print_plan_human(plan)
            return 0

        res = apply_correction_plan(kb_dir, plan, rebuild_brain=not a.no_rebuild_brain)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if res["ok"]:
                print(f"已原子应用纠错 run_id={res['run_id']}（修改 {res['applied']} 篇；可用 dream_gate.sh undo {res['run_id']} 撤销）")
            else:
                print(f"校验未通过，已自动全量回滚 run_id={res['run_id']}", file=sys.stderr)
        return 0 if res["ok"] else 1
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
