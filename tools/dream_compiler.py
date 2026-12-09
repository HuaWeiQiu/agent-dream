#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Typed Patch/Claim IR Distillation Compiler (Python 3.9+ stdlib-only)."""

from __future__ import annotations

import argparse
from collections import Counter
import datetime
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dream_io  # noqa: E402
import dream_yaml  # noqa: E402

SCHEMA_VERSION = 1
VALID_OPS = frozenset({"upsert_note", "append_section", "propose_sim", "supersede_note"})
VALID_TYPES = frozenset({"decision", "case-history", "military-rule", "pitfall", "baseline", "open-question"})
VALID_CONFIDENCES = frozenset({"high", "medium", "low"})
SIM_TARGET_REL = "meta/sim-proposals.md"
INDEX_MAX_BYTES = 200

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WS_RE = re.compile(r"\s+")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PLAIN_YAML_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_FENCE_JSON_RE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)\n```", re.DOTALL)
_INDEX_BULLET_RE = re.compile(r"^\s*-\s*\[\[([^\]]+)\]\](.*)$")
_H2_RE = re.compile(r"^##\s+(.*)$")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
_CANONICAL_FM_KEYS = frozenset({
    "name", "description", "type", "locked", "status", "superseded-by",
    "aliases", "symptoms", "metadata",
    "confidence", "valid-from", "source-document", "source-location", "source-quote",
})
_CANONICAL_META_KEYS = frozenset({
    "type", "confidence", "valid-from", "source-document", "source-location", "source-quote",
})


def _validate_mod() -> Any:
    """Lazy import validate to avoid pulling dream_governance at module import time."""
    import validate

    return validate


def _validate_batch_envelope(obj: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    if not isinstance(obj, dict):
        return None, "PatchBatch must be a JSON object"
    ver = obj.get("version", SCHEMA_VERSION)
    if ver != SCHEMA_VERSION or isinstance(ver, bool):
        return None, f"unsupported PatchBatch version: {ver!r} (expected {SCHEMA_VERSION})"
    if not isinstance(obj.get("patches"), list):
        return None, "PatchBatch missing 'patches' array"
    return obj, ""


def extract_patch_batch(text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Robustly extract a PatchBatch v1 JSON object from LLM stdout (raw or fenced)."""
    if not isinstance(text, str) or not text.strip():
        return None, "empty extractor output"
    raw = text.strip()
    if raw.startswith("{"):
        try:
            return _validate_batch_envelope(json.loads(raw))
        except json.JSONDecodeError:
            pass
    last_err = ""
    for block in reversed(_FENCE_JSON_RE.findall(text)):
        cand = block.strip()
        if not cand.startswith("{"):
            continue
        try:
            batch, err = _validate_batch_envelope(json.loads(cand))
        except json.JSONDecodeError as exc:
            last_err = f"invalid JSON in fenced block: {exc}"
            continue
        if batch is not None:
            return batch, ""
        last_err = err
    decoder, found, pos = json.JSONDecoder(), None, 0
    while (idx := text.find("{", pos)) >= 0:
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        pos = max(end, idx + 1)
        if isinstance(obj, dict) and "patches" in obj:
            batch, err = _validate_batch_envelope(obj)
            if batch is not None:
                found = batch
            elif not last_err:
                last_err = err
    return (found, "") if found is not None else (None, last_err or "no valid PatchBatch JSON found in extractor output")


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    s = _WS_RE.sub(" ", str(value)).strip()
    if not s:
        return '""'
    if _SAFE_PLAIN_YAML_RE.fullmatch(s) and s.lower() not in ("true", "false", "null", "none", "yes", "no", "on", "off"):
        return s
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _clean_str_list(val: Any) -> List[str]:
    if val is None:
        return []
    items = dream_yaml.value_items(val) if isinstance(val, str) else (val if isinstance(val, list) else [])
    out: List[str] = []
    for item in items:
        s = _WS_RE.sub(" ", str(item)).strip()
        if s and s not in out:
            out.append(s)
    return out


def _get_fm_field(fields: Dict[str, str], meta: Dict[str, str], name: str) -> str:
    k = dream_yaml.norm_key(name)
    return dream_yaml.clean_scalar(fields[k] if k in fields else meta.get(k, ""))


def _sanitize_run_id(run_id: str) -> str:
    s = (run_id or "").strip()
    if not s or not _RUN_ID_RE.fullmatch(s) or ".." in s:
        raise ValueError(f"invalid run_id: {run_id!r}")
    return s


def _validate_target(kb_root: Path, op: str, raw_target: Any) -> Tuple[Optional[str], Optional[Path], Optional[str]]:
    if op == "propose_sim":
        if raw_target is None or (isinstance(raw_target, str) and not raw_target.strip()):
            rel_s = SIM_TARGET_REL
        elif isinstance(raw_target, str) and raw_target.strip() == SIM_TARGET_REL:
            rel_s = SIM_TARGET_REL
        else:
            return None, None, f"propose_sim must target {SIM_TARGET_REL!r}, got {raw_target!r}"
    else:
        if not isinstance(raw_target, str) or not raw_target.strip():
            return None, None, "missing target path"
        rel_s = raw_target.strip()
    if "\x00" in rel_s or "\\" in rel_s or rel_s.startswith("/"):
        return None, None, f"illegal target path: {rel_s!r}"
    parts = rel_s.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None, None, f"path traversal or hidden segment rejected: {rel_s!r}"
    if not rel_s.endswith(".md") or rel_s == "_index.md":
        return None, None, f"target must be a non-index .md file: {rel_s!r}"
    top = parts[0]
    if (top == "projects" and len(parts) < 3) or (top in ("lessons", "meta") and len(parts) < 2) or top not in ("projects", "lessons", "meta"):
        return None, None, f"target must be under projects/<proj>/, lessons/, or meta/: {rel_s!r}"
    try:
        resolved = kb_root.joinpath(*parts).resolve(strict=False)
    except OSError as exc:
        return None, None, f"cannot resolve target path: {exc}"
    if not dream_io.is_within(resolved, kb_root) or resolved == kb_root:
        return None, None, f"target escapes kb_dir sandbox: {rel_s!r}"
    rparts = resolved.relative_to(kb_root).parts
    if not rparts or any(p in ("", ".", "..") or p.startswith(".") or p.lower() == ".dream" for p in rparts):
        return None, None, f"resolved target enters hidden or .dream path: {rel_s!r}"
    if not resolved.name.endswith(".md") or rparts == ("_index.md",):
        return None, None, f"resolved target must be a non-index .md file: {rel_s!r}"
    if op == "propose_sim":
        if "/".join(rparts) != SIM_TARGET_REL:
            return None, None, f"propose_sim resolved target must be {SIM_TARGET_REL!r}, got {'/'.join(rparts)!r}"
    else:
        rtop = rparts[0]
        if (rtop == "projects" and len(rparts) < 3) or (rtop in ("lessons", "meta") and len(rparts) < 2) or rtop not in ("projects", "lessons", "meta"):
            return None, None, f"resolved target must be under projects/<proj>/, lessons/, or meta/: {'/'.join(rparts)!r}"
    return "/".join(rparts), resolved, None


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return dream_io.redact_secrets(obj)
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return obj


def _iter_patch_strings(obj: Any, prefix: str = "") -> List[Tuple[str, str]]:
    if isinstance(obj, str):
        return [(prefix or "value", obj)]
    if isinstance(obj, dict):
        return [pair for k, v in obj.items() for pair in _iter_patch_strings(v, f"{prefix}.{k}" if prefix else str(k))]
    if isinstance(obj, list):
        return [pair for i, v in enumerate(obj) for pair in _iter_patch_strings(v, f"{prefix}[{i}]")]
    return []


def _check_credentials(patch: Dict[str, Any], rendered_text: Optional[str], rel: str, target_path: Path) -> List[str]:
    reasons = [f"unredacted secret detected in field {fld!r}" for fld, val in _iter_patch_strings(patch) if val and dream_io.redact_secrets(val) != val]
    if rendered_text is not None:
        val_mod = _validate_mod()
        fm_text, body = dream_yaml.split_frontmatter(rendered_text)
        fields, meta = dream_yaml.parse_frontmatter(fm_text)
        note = val_mod.Note(target_path, rel, rendered_text, fm_text, body, fields, meta, dream_yaml.is_stub_body(body), len(rendered_text.encode("utf-8")))
        for ln, kind, _masked in val_mod.scan_credentials(note):
            msg = f"credential detected ({kind}) at line {ln}"
            if msg not in reasons:
                reasons.append(msg)
    return reasons


_HEADER_LINE_RE = re.compile(r"^(?:\[src-\d+\]|={3,}|-{3,}|#\s)")


def _char_trigrams(text: str) -> Counter:
    if not text:
        return Counter()
    if len(text) < 3:
        return Counter({text: 1})
    return Counter(text[i : i + 3] for i in range(len(text) - 2))


def _dice_trigram(a_grams: Counter, a_total: int, b_grams: Counter, b_total: int) -> float:
    denom = a_total + b_total
    if denom <= 0 or not a_grams or not b_grams:
        return 0.0
    if len(a_grams) > len(b_grams):
        a_grams, b_grams = b_grams, a_grams
    overlap = sum(min(cnt, b_grams[g]) for g, cnt in a_grams.items() if g in b_grams)
    return (2.0 * overlap) / float(denom)


def _try_repair_source_quote(
    patch: Dict[str, Any],
    transcript_dir: Path,
    t_index: Any,
    transcript_cache: Dict[str, str],
) -> Optional[Tuple[str, float]]:
    """Attempt deterministic 3-gram Dice fuzzy repair for slightly drifted source_quote."""
    val_mod = _validate_mod()
    quote = str(patch.get("source_quote") or "").strip()
    src_doc = str(patch.get("source_document") or "").strip()
    conf = str(patch.get("confidence") or "low").strip().lower() or "low"
    vf = str(patch.get("valid_from") or "").strip()
    if (
        not quote
        or dream_yaml.is_empty_value(quote)
        or val_mod.normalize_quote(quote) == val_mod._NORM_NO_QUOTE_MARKER
        or any(m in quote for m in val_mod.REDACTION_MARKERS)
    ):
        return None
    q_norm = val_mod.normalize_for_quote_match(quote)
    if len(q_norm) < 6:
        return None
    matched_docs, bad_docs = dream_yaml.resolve_source_documents(src_doc, t_index.names)
    if bad_docs or not matched_docs:
        return None

    q_grams = _char_trigrams(q_norm)
    q_total = sum(q_grams.values())
    candidates: List[Tuple[float, str, int, int, str]] = []
    for doc in matched_docs:
        raw = val_mod._read_transcript_text(transcript_dir / doc)
        if not raw:
            continue
        lines = [
            ln.strip() for ln in raw.splitlines()
            if ln.strip() and not _HEADER_LINE_RE.match(ln.strip())
        ]
        n_lines = len(lines)
        for s_idx in range(n_lines):
            for w_len in (1, 2, 3):
                e_idx = s_idx + w_len - 1
                if e_idx >= n_lines:
                    break
                win = " ".join(lines[s_idx : e_idx + 1])
                if w_len > 1 and len(win) > 240:
                    continue
                if w_len == 1 and len(win) > 360:
                    continue
                w_norm = val_mod.normalize_for_quote_match(win)
                if len(w_norm) < 8:
                    continue
                w_grams = _char_trigrams(w_norm)
                score = _dice_trigram(q_grams, q_total, w_grams, sum(w_grams.values()))
                if score >= 0.40:
                    candidates.append((score, doc, s_idx, e_idx, win))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_score, best_doc, best_s, best_e, best_win = candidates[0]
    if best_score < 0.72:
        return None
    second_score = 0.0
    for sc, doc, s_i, e_i, _ in candidates[1:]:
        if doc == best_doc and not (e_i < best_s or s_i > best_e):
            continue
        second_score = sc
        break
    if (best_score - second_score) < 0.10:
        return None

    probe = val_mod.Note(
        transcript_dir, "probe.md", "", None, "", {},
        {"source-document": src_doc, "source-quote": best_win, "confidence": conf, "valid-from": vf},
    )
    if val_mod.check_quote_in_transcripts(probe, transcript_dir, t_index.names, transcript_cache, transcript_index=t_index):
        return None
    return best_win, round(best_score, 4)


def _check_provenance(patch: Dict[str, Any], transcript_dir: Path, t_index: Any, transcript_cache: Dict[str, str]) -> List[str]:
    val_mod = _validate_mod()
    reasons: List[str] = []
    vf = str(patch.get("valid_from") or "").strip()
    if not vf:
        reasons.append("missing valid_from")
    elif not _DATE_RE.fullmatch(vf):
        reasons.append(f"invalid valid_from format (expected YYYY-MM-DD): {vf!r}")
    else:
        try:
            datetime.date.fromisoformat(vf)
        except ValueError:
            reasons.append(f"invalid calendar date in valid_from: {vf!r}")
    conf = str(patch.get("confidence") or "").strip().lower()
    if not conf:
        reasons.append("missing confidence")
    elif conf not in VALID_CONFIDENCES:
        reasons.append(f"invalid confidence (expected high/medium/low): {conf!r}")
    src_doc = str(patch.get("source_document") or "").strip()
    matched_docs: List[str] = []
    if not src_doc or dream_yaml.is_empty_value(src_doc):
        reasons.append("missing source_document")
    else:
        matched_docs, bad_docs = dream_yaml.resolve_source_documents(src_doc, t_index.names)
        if bad_docs or not matched_docs:
            reasons.append(f"source_document not found in .dream/transcripts/: {src_doc!r}")
    src_quote = str(patch.get("source_quote") or "").strip()
    if not src_quote or dream_yaml.is_empty_value(src_quote):
        reasons.append("missing source_quote")
    elif val_mod.normalize_quote(src_quote) == val_mod._NORM_NO_QUOTE_MARKER:
        if conf and conf != "low":
            reasons.append(f"no-quote marker requires confidence='low', got {conf!r}")
    elif matched_docs:
        probe = val_mod.Note(
            transcript_dir, "probe.md", "", None, "", {},
            {"source-document": src_doc, "source-quote": src_quote, "confidence": conf or "low", "valid-from": vf},
        )
        reasons.extend(val_mod.check_quote_in_transcripts(probe, transcript_dir, t_index.names, transcript_cache, transcript_index=t_index))
    return reasons


def _merge_csv(old_val: str, new_val: str) -> str:
    items = dream_yaml.value_items(old_val)
    items.extend(x for x in dream_yaml.value_items(new_val) if x not in items)
    return ", ".join(items)


def _merge_quote(old_q: str, new_q: str) -> str:
    val_mod = _validate_mod()
    oq, nq = old_q.strip(), new_q.strip()
    if not oq or val_mod.normalize_quote(oq) == val_mod._NORM_NO_QUOTE_MARKER:
        return nq or oq
    if not nq or val_mod.normalize_quote(nq) == val_mod._NORM_NO_QUOTE_MARKER:
        return oq
    if val_mod.normalize_for_quote_match(nq) in val_mod.normalize_for_quote_match(oq):
        return oq
    return f"{oq} ... {nq}"


def _append_links(body: str, links: Sequence[str]) -> str:
    if not links:
        return body
    existing: Set[str] = {dream_yaml.normalize_slug(m) for m in _WIKI_LINK_RE.findall(body)}
    to_add = list(dict.fromkeys(s for raw in links if (s := dream_yaml.normalize_slug(raw)) and s not in existing))
    if not to_add:
        return body
    block = "## 相关链接\n\n" + "\n".join(f"- [[{s}]]" for s in to_add) + "\n"
    return f"{body.rstrip()}\n\n{block}" if body.strip() else block


def _render_frontmatter(
    *, name: str, description: str, note_type: str, locked: bool, status: str, superseded_by: str,
    aliases: Sequence[str], symptoms: Sequence[str], confidence: str, valid_from: str,
    source_document: str, source_location: str, source_quote: str,
    extra_top: Optional[Dict[str, str]] = None, extra_meta: Optional[Dict[str, str]] = None,
) -> str:
    lines = ["---", f"name: {_yaml_scalar(name)}", f"description: {_yaml_scalar(description)}"]
    if note_type:
        lines.append(f"type: {_yaml_scalar(note_type)}")
    if locked:
        lines.append("locked: true")
    if status:
        lines.append(f"status: {_yaml_scalar(status)}")
    if superseded_by:
        lines.append(f"superseded_by: {_yaml_scalar(f'[[{dream_yaml.normalize_slug(superseded_by)}]]')}")
    for key, seq in (("aliases", aliases), ("symptoms", symptoms)):
        if seq:
            lines.append(f"{key}:")
            lines.extend(f"  - {_yaml_scalar(v)}" for v in seq)
    for k, v in sorted((extra_top or {}).items()):
        if k not in _CANONICAL_FM_KEYS and v:
            lines.append(f"{k}: {_yaml_scalar(dream_yaml.clean_scalar(v))}")
    lines.append("metadata:")
    if note_type:
        lines.append(f"  type: {_yaml_scalar(note_type)}")
    lines.extend([
        f"  confidence: {_yaml_scalar(confidence)}",
        f"  valid_from: {_yaml_scalar(valid_from)}",
        f"  source_document: {_yaml_scalar(source_document)}",
    ])
    if source_location:
        lines.append(f"  source_location: {_yaml_scalar(source_location)}")
    lines.append(f"  source_quote: {_yaml_scalar(source_quote)}")
    for k, v in sorted((extra_meta or {}).items()):
        if k not in _CANONICAL_META_KEYS and v:
            lines.append(f"  {k}: {_yaml_scalar(dream_yaml.clean_scalar(v))}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _render_sim_entry(patch: Dict[str, Any], sim: Dict[str, Any]) -> str:
    clean = lambda v, d="": _WS_RE.sub(" ", str(v or "")).strip() or d
    sim_id = clean(sim.get("id"))
    title = clean(sim.get("title") or patch.get("description"), sim_id)
    hyp = clean(sim.get("hypothesis"), "(待补充)")
    return (
        f"### {sim_id}: {title}\n"
        f"- **status**: `pending_review`\n"
        f"- **target_harness**: {clean(sim.get('target_harness'), '(待人工指定)')}\n"
        f"- **problem_pattern**: {clean(sim.get('problem_pattern') or patch.get('description'), title)}\n"
        f"- **rationale & hypothesis**: {hyp}\n"
        f"- **predicted_outcome**: {clean(sim.get('expected_outcome') or sim.get('predicted_outcome'), '(待补充)')}\n"
        f"- **observed_evidence**: `{clean(patch.get('source_document'))}` — \"{clean(sim.get('evidence') or patch.get('source_quote'))}\"\n"
        f"- **eval_context**: {clean(patch.get('valid_from'))} / {clean(patch.get('source_location'), 'compiler')}\n"
        f"- **proposed_change**: {clean(sim.get('proposed_change') or patch.get('body'), hyp)}\n"
        f"- **actual_outcome**: (待人工采纳并验证后填写)\n"
    )


def _render_candidate(
    op: str, patch: Dict[str, Any], rel: str, target_path: Path, existing_text: Optional[str],
) -> Tuple[Optional[str], Optional[Dict[str, str]], List[str]]:
    errs: List[str] = []
    old_fm, old_body = dream_yaml.split_frontmatter(existing_text) if existing_text is not None else (None, "")
    old_fields, old_meta = dream_yaml.parse_frontmatter(old_fm)
    extra_top = {k: v for k, v in old_fields.items() if k not in _CANONICAL_FM_KEYS}
    extra_meta = {k: v for k, v in old_meta.items() if k not in _CANONICAL_META_KEYS}
    if patch.get("perspective"):
        extra_meta["perspective"] = str(patch["perspective"]).strip()

    old_type = _get_fm_field(old_fields, old_meta, "type").lower()
    old_locked = (_get_fm_field(old_fields, old_meta, "locked").lower() in ("true", "yes", "1")) or (old_type == "military-rule")
    old_status, old_sup_by = _get_fm_field(old_fields, old_meta, "status"), _get_fm_field(old_fields, old_meta, "superseded_by")
    raw_type = str(patch.get("type") or "").strip().lower()
    if raw_type and raw_type not in VALID_TYPES:
        errs.append(f"invalid note type: {raw_type!r}")

    src_doc = str(patch.get("source_document") or "").strip()
    src_loc = str(patch.get("source_location") or "").strip()
    src_quote = str(patch.get("source_quote") or "").strip()
    vf = str(patch.get("valid_from") or "").strip()
    conf = str(patch.get("confidence") or "").strip().lower()
    links = _clean_str_list(patch.get("links"))

    if op == "upsert_note":
        slug = dream_yaml.normalize_slug(str(patch.get("name") or target_path.stem))
        if not slug or "/" in slug or "\\" in slug:
            errs.append(f"invalid slug/name: {patch.get('name')!r}")
        desc = _WS_RE.sub(" ", str(patch.get("description") or "")).strip()
        body_raw = str(patch.get("body") or "").strip()
        if not desc:
            errs.append("upsert_note requires non-empty description")
        if not body_raw:
            errs.append("upsert_note requires non-empty body")
        if errs:
            return None, None, errs
        ntype = raw_type or old_type or "case-history"
        locked = dream_io.parse_bool_strict(patch.get("locked"), default=(ntype == "military-rule")) if ("locked" in patch and patch["locked"] is not None) else (ntype == "military-rule")
        fm = _render_frontmatter(
            name=slug, description=desc, note_type=ntype, locked=locked,
            status=str(patch.get("status") or old_status or "").strip(),
            superseded_by=str(patch.get("superseded_by") or old_sup_by or "").strip(),
            aliases=_clean_str_list(patch.get("aliases")), symptoms=_clean_str_list(patch.get("symptoms")),
            confidence=conf, valid_from=vf, source_document=src_doc, source_location=src_loc,
            source_quote=src_quote, extra_top=extra_top, extra_meta=extra_meta,
        )
        body = _append_links(body_raw + "\n", links)
        return fm + "\n" + body.lstrip("\n"), {"slug": slug, "target": rel, "description": _WS_RE.sub(" ", str(patch.get("index_line") or desc)).strip()}, []

    if op == "append_section":
        if existing_text is None:
            return None, None, [f"append_section target does not exist: {rel}"]
        sec_head, sec_body = str(patch.get("section_heading") or "").strip(), str(patch.get("body") or "").strip()
        if not sec_body:
            return None, None, ["append_section requires non-empty body"]
        if errs:
            return None, None, errs
        slug = _get_fm_field(old_fields, old_meta, "name") or target_path.stem
        old_desc = _WS_RE.sub(" ", str(_get_fm_field(old_fields, old_meta, "description") or "")).strip()
        new_desc = _WS_RE.sub(" ", str(patch.get("description") or "")).strip()
        is_delta_desc = bool(new_desc and re.match(r"^(?:追加|增补|补充|更新|append|add)\s*[:：]", new_desc, re.IGNORECASE))
        if old_desc and (not new_desc or is_delta_desc or len(new_desc) < int(len(old_desc) * 0.7)):
            desc = old_desc
        else:
            desc = new_desc or old_desc or slug
        ntype = raw_type or old_type or "case-history"
        locked = dream_io.parse_bool_strict(patch.get("locked"), default=old_locked) if ("locked" in patch and patch["locked"] is not None) else old_locked
        aliases = list(dict.fromkeys(_clean_str_list(_get_fm_field(old_fields, old_meta, "aliases")) + _clean_str_list(patch.get("aliases"))))
        symptoms = list(dict.fromkeys(_clean_str_list(_get_fm_field(old_fields, old_meta, "symptoms")) + _clean_str_list(patch.get("symptoms"))))
        fm = _render_frontmatter(
            name=slug, description=desc, note_type=ntype, locked=locked, status=old_status, superseded_by=old_sup_by,
            aliases=aliases, symptoms=symptoms,
            confidence=conf or _get_fm_field(old_fields, old_meta, "confidence") or "medium",
            valid_from=vf or _get_fm_field(old_fields, old_meta, "valid_from"),
            source_document=_merge_csv(_get_fm_field(old_fields, old_meta, "source_document"), src_doc),
            source_location=_get_fm_field(old_fields, old_meta, "source_location") or src_loc,
            source_quote=_merge_quote(_get_fm_field(old_fields, old_meta, "source_quote"), src_quote),
            extra_top=extra_top, extra_meta=extra_meta,
        )
        add = f"{sec_head}\n\n{sec_body}" if (sec_head and not sec_body.startswith(sec_head)) else sec_body
        body = _append_links((old_body.rstrip() + "\n\n" + add + "\n") if old_body.strip() else (add + "\n"), links)
        explicit_idx = _WS_RE.sub(" ", str(patch.get("index_line") or "")).strip()
        idx_entry = {"slug": slug, "target": rel, "description": explicit_idx or desc} if (explicit_idx or not old_desc or desc != old_desc) else None
        return fm + "\n" + body.lstrip("\n"), idx_entry, []

    if op == "propose_sim":
        sim = patch.get("sim")
        if not isinstance(sim, dict):
            return None, None, ["propose_sim requires 'sim' object"]
        sim_id = str(sim.get("id") or "").strip()
        if not sim_id.startswith("SIM-"):
            errs.append(f"propose_sim requires sim.id starting with 'SIM-': {sim_id!r}")
        if not (str(sim.get("title") or "").strip() or str(sim.get("hypothesis") or "").strip()):
            errs.append("propose_sim requires sim.title or sim.hypothesis")
        if errs:
            return None, None, errs
        entry_md = _render_sim_entry(patch, sim)
        slug = "sim-proposals"
        default_desc = "SIM 自进化提案账本：只追加待审提案，人审后落地。何时读：提新提案或审核待审状态时。"
        desc = _get_fm_field(old_fields, old_meta, "description") or default_desc
        fm = _render_frontmatter(
            name=_get_fm_field(old_fields, old_meta, "name") or slug, description=desc,
            note_type=old_type or "open-question", locked=old_locked, status=old_status, superseded_by=old_sup_by,
            aliases=_clean_str_list(_get_fm_field(old_fields, old_meta, "aliases")) or ["SIM提案", "自进化账本"],
            symptoms=_clean_str_list(_get_fm_field(old_fields, old_meta, "symptoms")),
            confidence=conf or _get_fm_field(old_fields, old_meta, "confidence") or "medium",
            valid_from=vf or _get_fm_field(old_fields, old_meta, "valid_from"),
            source_document=_merge_csv(_get_fm_field(old_fields, old_meta, "source_document"), src_doc),
            source_location=_get_fm_field(old_fields, old_meta, "source_location") or src_loc,
            source_quote=_merge_quote(_get_fm_field(old_fields, old_meta, "source_quote"), src_quote),
            extra_top=extra_top, extra_meta=extra_meta,
        )
        if existing_text is None:
            body = f"# SIM 自进化提案账本\n\n{entry_md}"
        else:
            neg_marker = "## 负知识账本（Negative Knowledge Ledger — 不可回滚）"
            if neg_marker in old_body:
                before, after = old_body.split(neg_marker, 1)
                body = (before.rstrip() + "\n\n" + entry_md + "\n" + neg_marker + after).rstrip() + "\n"
            else:
                body = (old_body.rstrip() + "\n\n" + entry_md) if old_body.strip() else entry_md
        return fm + "\n" + body.lstrip("\n"), {"slug": slug, "target": rel, "description": _WS_RE.sub(" ", str(patch.get("index_line") or desc)).strip()}, []

    if op == "supersede_note":
        if existing_text is None:
            return None, None, [f"supersede_note target does not exist: {rel}"]
        sup_by = dream_yaml.normalize_slug(str(patch.get("superseded_by") or ""))
        if not sup_by:
            return None, None, ["supersede_note requires non-empty superseded_by"]
        if errs:
            return None, None, errs
        slug = _get_fm_field(old_fields, old_meta, "name") or target_path.stem
        desc = _WS_RE.sub(" ", str(patch.get("description") or _get_fm_field(old_fields, old_meta, "description") or slug)).strip()
        fm = _render_frontmatter(
            name=slug, description=desc, note_type=raw_type or old_type or "decision",
            locked=dream_io.parse_bool_strict(patch.get("locked"), default=old_locked) if ("locked" in patch and patch["locked"] is not None) else old_locked,
            status="superseded", superseded_by=sup_by,
            aliases=_clean_str_list(_get_fm_field(old_fields, old_meta, "aliases")),
            symptoms=_clean_str_list(_get_fm_field(old_fields, old_meta, "symptoms")),
            confidence=conf or _get_fm_field(old_fields, old_meta, "confidence") or "medium",
            valid_from=vf or _get_fm_field(old_fields, old_meta, "valid_from"),
            source_document=_merge_csv(_get_fm_field(old_fields, old_meta, "source_document"), src_doc),
            source_location=_get_fm_field(old_fields, old_meta, "source_location") or src_loc,
            source_quote=_merge_quote(_get_fm_field(old_fields, old_meta, "source_quote"), src_quote),
            extra_top=extra_top, extra_meta=extra_meta,
        )
        extra_note = str(patch.get("body") or "").strip()
        notice = f"> 已被 [[{sup_by}]] 取代于 {vf}。" + (f"\n\n{extra_note}" if extra_note else "")
        body = (old_body.rstrip() + "\n\n" + notice + "\n") if old_body.strip() else (notice + "\n")
        return fm + "\n" + body.lstrip("\n"), None, []

    return None, None, [f"unsupported op: {op!r}"]


def _check_governance(existing_text: str, candidate_text: str, rel: str, max_shrink_ratio: float) -> List[str]:
    reasons: List[str] = []
    old_fm, old_body = dream_yaml.split_frontmatter(existing_text)
    new_fm, new_body = dream_yaml.split_frontmatter(candidate_text)
    of, om = dream_yaml.parse_frontmatter(old_fm)
    nf, nm = dream_yaml.parse_frontmatter(new_fm)
    old_type, new_type = _get_fm_field(of, om, "type").lower(), _get_fm_field(nf, nm, "type").lower()
    old_locked = (_get_fm_field(of, om, "locked").lower() in ("true", "yes", "1")) or (old_type == "military-rule")
    new_locked = (_get_fm_field(nf, nm, "locked").lower() in ("true", "yes", "1")) or (new_type == "military-rule")
    if old_type == "military-rule" and new_type != "military-rule":
        reasons.append(f"governance: cannot downgrade type 'military-rule' to {new_type!r} on {rel}")
    if old_locked and not new_locked:
        reasons.append(f"governance: cannot remove locked/military-rule protection on {rel}")
    if old_locked and dream_yaml.is_stub_body(new_body):
        reasons.append(f"governance: cannot replace locked/military-rule note with stub on {rel}")
    old_chars, new_chars = dream_yaml.count_body_chars(old_body), dream_yaml.count_body_chars(new_body)
    if old_locked and old_chars > 0 and new_chars < old_chars and new_chars < 10:
        reasons.append(f"governance: locked note shrunk below 10 chars ({old_chars} -> {new_chars}) on {rel}")
    elif old_chars >= 10 and (sh := (old_chars - new_chars) / old_chars) > max_shrink_ratio:
        reasons.append(f"governance: body shrink {sh:.1%} exceeds max_shrink_ratio {max_shrink_ratio:.0%} ({old_chars} -> {new_chars} chars) on {rel}")
    return reasons


def format_index_entry(slug: str, description: str, max_bytes: int = INDEX_MAX_BYTES) -> str:
    """Format `- [[slug]] — <desc>` ensuring `[[slug]] — <desc>` is <= max_bytes UTF-8."""
    clean_slug = dream_yaml.normalize_slug(slug)
    desc = _WS_RE.sub(" ", description or "").strip().lstrip("—–-:：").strip()
    if not desc:
        return f"- [[{clean_slug}]]"
    prefix = f"[[{clean_slug}]] — "
    if len((prefix + desc).encode("utf-8")) <= max_bytes:
        return f"- {prefix}{desc}"
    ellipsis = "…"
    budget = max_bytes - len(prefix.encode("utf-8")) - len(ellipsis.encode("utf-8"))
    if budget <= 0:
        return f"- [[{clean_slug}]]"
    kept: List[str] = []
    used = 0
    for ch in desc:
        ch_b = len(ch.encode("utf-8"))
        if used + ch_b > budget:
            break
        kept.append(ch)
        used += ch_b
    return f"- {prefix}{''.join(kept).rstrip(' ,，;；:：、-—')}{ellipsis}"


def _section_for_target(target: str, section_hint: str = "") -> Tuple[str, str]:
    parts = [p for p in (target or section_hint or "").strip().lstrip("/").split("/") if p]
    if len(parts) >= 2 and parts[0] == "projects":
        return "project", parts[1]
    return ("meta", "meta") if (parts and parts[0] == "meta") else ("lessons", "lessons")


def _heading_matches(heading_text: str, kind: str, name: str) -> bool:
    h = heading_text.strip()
    if kind == "project":
        m = re.match(r"^(?:项目\s*[:：]\s*)?([A-Za-z0-9._-]+)(?:$|[\s(（:：—\-])", h)
        return bool(m and m.group(1).lower() == name.lower())
    if kind == "lessons":
        return ("跨项目" in h) or bool(re.search(r"\blessons\b", h.lower()))
    return ("元记忆" in h) or bool(re.search(r"\bmeta\b", h.lower()))


def _non_fence_indices(lines: Sequence[str]) -> List[int]:
    return [ln_no - 1 for ln_no, _ in dream_io.iter_non_fence_lines("\n".join(lines))]


def upsert_index_entries(kb_dir: Path, entries: Sequence[Dict[str, str]], *, dry_run: bool = False) -> int:
    """Deterministically upsert `- [[slug]] — <desc>` entries into `_index.md` preserving all prose/banners."""
    if not entries:
        return 0
    idx_path = Path(kb_dir).expanduser().resolve() / "_index.md"
    orig_text = idx_path.read_text(encoding="utf-8", errors="replace") if idx_path.is_file() else ""
    lines = orig_text.splitlines() if orig_text else ["# 项目知识库索引"]
    updated = 0
    for item in entries:
        slug = dream_yaml.normalize_slug(str(item.get("slug") or ""))
        if not slug:
            continue
        new_line = format_index_entry(slug, str(item.get("description") or ""))
        nf = _non_fence_indices(lines)
        nf_set = set(nf)
        hit = next((i for i in nf if (bm := _INDEX_BULLET_RE.match(lines[i])) and dream_yaml.normalize_slug(bm.group(1)) == slug), None)
        if hit is not None:
            if lines[hit] != new_line:
                lines[hit] = new_line
                updated += 1
            continue
        kind, sec_name = _section_for_target(str(item.get("target") or ""), str(item.get("section") or ""))
        sec_start, sec_end = None, len(lines)
        for i in nf:
            hm = _H2_RE.match(lines[i])
            if hm:
                if sec_start is not None:
                    sec_end = i
                    break
                if _heading_matches(hm.group(1), kind, sec_name):
                    sec_start = i
        if sec_start is not None:
            last_bullet = max((j for j in range(sec_start + 1, sec_end) if j in nf_set and _INDEX_BULLET_RE.match(lines[j])), default=-1)
            if last_bullet >= 0:
                lines.insert(last_bullet + 1, new_line)
            else:
                last_content = max((j for j in range(sec_start, sec_end) if j in nf_set and lines[j].strip()), default=sec_start)
                ins = last_content + 1
                lines.insert(ins, "")
                lines.insert(ins + 1, new_line)
                if ins + 2 < len(lines) and lines[ins + 2].strip():
                    lines.insert(ins + 2, "")
        else:
            if lines and lines[-1].strip():
                lines.append("")
            heading = f"## 项目: {sec_name}" if kind == "project" else ("## 元记忆与自进化 (meta)" if kind == "meta" else "## 跨项目通用 (lessons)")
            lines.extend([heading, "", new_line])
        updated += 1
    new_text = "\n".join(lines).rstrip("\n") + "\n"
    if updated > 0 and not dry_run and new_text != orig_text:
        dream_io.atomic_write_text(idx_path, new_text)
    return updated


REASON_LABELS: Dict[str, str] = {
    "provenance": "引文/溯源未命中",
    "credential": "疑似凭证拦截",
    "sandbox": "路径越界/沙箱拦截",
    "governance": "治理/防缩水拦截",
    "broken_link": "正文/引用断链拦截",
    "duplicate_negative_sim": "撞负知识/重复 SIM 提案",
    "schema": "结构/字段非法",
    "other": "其它原因",
}


def classify_reason(reason: str) -> str:
    """Map a raw compiler rejection string to a stable UX category key."""
    low = (reason or "").lower()
    if "duplicate_negative_sim" in low or "negative knowledge" in low:
        return "duplicate_negative_sim"
    if "broken_link" in low or "does not resolve" in low:
        return "broken_link"
    if any(k in low for k in ("credential", "secret", "token", "api_key", "private key")):
        return "credential"
    if any(k in low for k in ("source_quote", "source_document", "transcript", "quote not found", "provenance")):
        return "provenance"
    if any(k in low for k in ("sandbox", "traversal", "hidden", ".dream", "non-index", "must be under", "illegal target", "propose_sim must target", "propose_sim resolved target")):
        return "sandbox"
    if any(k in low for k in ("shrink", "governance", "confidence", "conflict", "locked")):
        return "governance"
    if any(k in low for k in ("unsupported op", "missing", "must be", "invalid", "frontmatter", "render", "json object")):
        return "schema"
    return "other"


def summarize_reasons(records: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Count quarantine items per reason category (each item counted once per distinct category)."""
    counts: Dict[str, int] = {}
    for rec in records:
        cats = rec.get("categories")
        if not isinstance(cats, list) or not cats:
            cats = sorted({classify_reason(str(r)) for r in (rec.get("reasons") or [])}) or ["other"]
        for cat in cats:
            c = str(cat) if str(cat) in REASON_LABELS else "other"
            counts[c] = counts.get(c, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def format_reason_summary(reason_counts: Dict[str, int]) -> str:
    if not reason_counts:
        return ""
    return ", ".join(f"{cnt}× {REASON_LABELS.get(cat, cat)}" for cat, cnt in reason_counts.items() if cnt > 0)


def _build_unified_diff(rel: str, old_text: Optional[str], new_text: str, *, max_lines: int = 120) -> Dict[str, Any]:
    raw_diff = dream_io.build_unified_diff(rel, old_text, new_text)
    diff_lines = raw_diff.splitlines()
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    truncated = len(diff_lines) > max_lines
    shown = diff_lines[:max_lines]
    if truncated:
        shown.append(f"... ({len(diff_lines) - max_lines} more diff lines truncated)")
    return {
        "target": rel,
        "action": "create" if old_text is None else "update",
        "added_lines": added,
        "removed_lines": removed,
        "truncated": truncated,
        "diff": "\n".join(shown),
    }


def _summarize_quarantine_item(rec: Dict[str, Any]) -> Dict[str, Any]:
    reasons = [str(r) for r in (rec.get("reasons") or [])]
    cats = sorted({classify_reason(r) for r in reasons}) or ["other"]
    patch = rec.get("patch") if isinstance(rec.get("patch"), dict) else {}
    quote = str(patch.get("source_quote") or "").strip()
    desc = str(patch.get("description") or patch.get("title") or "").strip()
    return {
        "index": int(rec.get("index", 0)),
        "target": str(rec.get("target") or ""),
        "op": str(rec.get("op") or ""),
        "categories": cats,
        "reasons": reasons,
        "source_document": str(patch.get("source_document") or ""),
        "source_quote": (quote[:140] + "…") if len(quote) > 140 else quote,
        "description": (desc[:140] + "…") if len(desc) > 140 else desc,
    }


def _slug_keys_for_target(rel: str, target_path: Path, patch: Dict[str, Any]) -> Set[str]:
    """Build exact case-sensitive resolution keys matching validate.LibraryIndex.resolve."""
    keys: Set[str] = {target_path.stem}
    if rel.endswith(".md"):
        keys.add(rel[:-3])
        keys.add(rel)
    else:
        keys.add(rel)
    nm = dream_yaml.normalize_slug(str(patch.get("name") or ""))
    if nm:
        keys.add(nm)
    return keys


def _planned_ref_match(ref: str, rel: str, target_set: Set[str]) -> Optional[str]:
    t = dream_yaml.normalize_slug(ref)
    if not t:
        return None
    src_dir = Path(rel).parent.as_posix()
    t_key = t[:-3] if t.endswith(".md") else t
    cands = [t] if t.endswith(".md") else [f"{t}.md", t]
    if src_dir and src_dir != ".":
        cands.append(f"{src_dir}/{t}" if t.endswith(".md") else f"{src_dir}/{t}.md")
    if t_key.startswith("kb/"):
        cands.append(f"{t_key[3:]}.md")
    for rc in cands:
        if rc in target_set:
            return rc
    return t_key if t_key in target_set else None


def _extract_candidate_refs(val_mod: Any, candidate_text: str, rel: str, target_path: Path) -> List[str]:
    fm_text, body = dream_yaml.split_frontmatter(candidate_text)
    fields, meta = dream_yaml.parse_frontmatter(fm_text)
    note = val_mod.Note(
        path=target_path, rel=rel, text=candidate_text, fm_text=fm_text,
        body=body, fields=fields, meta=meta, is_stub=False, size=len(candidate_text.encode("utf-8")),
    )
    refs: List[str] = list(val_mod.iter_body_links(note))
    for fn in ("supersedes", "superseded-by"):
        raw = fields.get(fn, meta.get(fn))
        if not dream_yaml.is_empty_value(raw):
            refs.extend(dream_yaml.extract_refs(raw))
    return list(dict.fromkeys(r for r in refs if r))


def compile_patch_batch(
    kb_dir: Path, batch: Dict[str, Any], run_id: str, max_shrink_ratio: float = 0.25,
    dry_run: bool = False, *, include_diff: bool = False, write_quarantine: bool = True,
) -> Dict[str, Any]:
    """Compile a PatchBatch v1 with independent per-patch verification and quarantine."""
    rid = _sanitize_run_id(run_id)
    kb_root = Path(kb_dir).expanduser().resolve()
    if not kb_root.is_dir():
        raise FileNotFoundError(f"kb_dir does not exist: {kb_root}")
    valid_batch, env_err = _validate_batch_envelope(batch)
    if valid_batch is None:
        raise ValueError(env_err)

    val_mod = _validate_mod()
    transcript_dir = kb_root / ".dream" / "transcripts"
    t_index, transcript_cache = val_mod.TranscriptIndex(transcript_dir), {}
    applied_files, quarantined_records, index_entries, staged, orig_texts, diffs = [], [], [], {}, {}, []

    with dream_io.kb_write_lock(kb_root):
        lib = val_mod.LibraryIndex(val_mod.collect_markdown(kb_root), kb_root)
        planned_slugs: Set[str] = set()
        for patch in valid_batch["patches"]:
            if not isinstance(patch, dict):
                continue
            op, raw_target = str(patch.get("op") or "").strip(), patch.get("target")
            if op in VALID_OPS:
                p_rel, p_path, p_err = _validate_target(kb_root, op, raw_target)
                if not p_err and p_rel is not None and p_path is not None:
                    planned_slugs.update(_slug_keys_for_target(p_rel, p_path, patch))

        ready: List[Dict[str, Any]] = []
        repaired_quotes = 0
        for idx, patch in enumerate(valid_batch["patches"]):
            if not isinstance(patch, dict):
                quarantined_records.append({"index": idx, "target": "", "op": "", "reasons": ["patch item must be a JSON object"], "patch": patch})
                continue
            op, raw_target = str(patch.get("op") or "").strip(), patch.get("target")
            if op not in VALID_OPS:
                quarantined_records.append({"index": idx, "target": str(raw_target or ""), "op": op, "reasons": [f"unsupported op: {op!r}"], "patch": patch})
                continue
            rel, target_path, target_err = _validate_target(kb_root, op, raw_target)
            if target_err or rel is None or target_path is None:
                quarantined_records.append({"index": idx, "target": str(raw_target or ""), "op": op, "reasons": [target_err or "invalid target"], "patch": patch})
                continue
            reasons = _check_provenance(patch, transcript_dir, t_index, transcript_cache)
            if len(reasons) == 1 and "source_quote 未在源 transcript" in reasons[0]:
                repaired = _try_repair_source_quote(patch, transcript_dir, t_index, transcript_cache)
                if repaired is not None:
                    patch = {**patch, "source_quote": repaired[0]}
                    reasons = []
                    repaired_quotes += 1
            existing_text: Optional[str] = staged.get(rel)
            if existing_text is None and target_path.is_file():
                try:
                    existing_text = target_path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    reasons.append(f"failed to read existing target {rel}: {exc}")
            if rel not in orig_texts:
                orig_texts[rel] = existing_text
            candidate_text, idx_entry, render_errs = _render_candidate(op, patch, rel, target_path, existing_text)
            reasons.extend(render_errs)
            if op == "propose_sim" and isinstance(patch.get("sim"), dict):
                try:
                    import dream_sim
                    sim_obj = patch["sim"]
                    neg_hit = dream_sim.find_negative_sim_conflict(
                        kb_root,
                        str(sim_obj.get("id") or ""),
                        str(sim_obj.get("target_harness") or ""),
                        str(sim_obj.get("title") or patch.get("description") or ""),
                        str(sim_obj.get("problem_pattern") or ""),
                    )
                    if neg_hit is not None:
                        reasons.append(str(neg_hit["reason"]))
                except Exception:
                    pass
            reasons.extend(_check_credentials(patch, candidate_text, rel, target_path))
            if candidate_text is not None and existing_text is not None:
                reasons.extend(_check_governance(existing_text, candidate_text, rel, max_shrink_ratio))

            batch_deps: Set[str] = set()
            own_keys = _slug_keys_for_target(rel, target_path, patch)
            if candidate_text is not None:
                for ref in _extract_candidate_refs(val_mod, candidate_text, rel, target_path):
                    if lib.resolve(ref, target_path) is not None:
                        continue
                    if _planned_ref_match(ref, rel, own_keys) is not None:
                        continue
                    if (hit_dep := _planned_ref_match(ref, rel, planned_slugs)) is not None:
                        batch_deps.add(hit_dep)
                    else:
                        reasons.append(f"broken_link: [[{ref}]] does not resolve to any existing or batch note")

            if reasons or candidate_text is None:
                quarantined_records.append({"index": idx, "target": rel, "op": op, "reasons": reasons or ["failed to render candidate note"], "patch": patch})
                continue
            staged[rel] = candidate_text
            ready.append({
                "index": idx, "rel": rel, "target_path": target_path, "op": op, "patch": patch,
                "candidate_text": candidate_text, "idx_entry": idx_entry,
                "own_keys": own_keys, "batch_deps": batch_deps,
            })

        # Fixed-point convergence: quarantine only same-rel patches at HIGHER index or broken cross-patch deps
        dropped_rel_min_idx: Dict[str, int] = {}
        while True:
            live_keys: Set[str] = set()
            for item in ready:
                live_keys.update(item["own_keys"])
            next_ready: List[Dict[str, Any]] = []
            changed = False
            for item in ready:
                missing_deps = sorted(d for d in item["batch_deps"] if d not in live_keys)
                earlier_dropped = (
                    item["rel"] in dropped_rel_min_idx and int(item["index"]) > dropped_rel_min_idx[item["rel"]]
                )
                if missing_deps or earlier_dropped:
                    changed = True
                    cur_min = dropped_rel_min_idx.get(item["rel"])
                    if cur_min is None or int(item["index"]) < cur_min:
                        dropped_rel_min_idx[item["rel"]] = int(item["index"])
                    extra_reasons = [f"broken_link: [[{d}]] depended on a quarantined batch note" for d in missing_deps]
                    if not extra_reasons:
                        extra_reasons = [f"broken_link: earlier patch on {item['rel']} was quarantined"]
                    quarantined_records.append({
                        "index": item["index"], "target": item["rel"], "op": item["op"],
                        "reasons": extra_reasons, "patch": item["patch"],
                    })
                else:
                    next_ready.append(item)
            ready = next_ready
            if not changed:
                break

        staged = {}
        for item in ready:
            staged[item["rel"]] = item["candidate_text"]
            if not dry_run:
                dream_io.atomic_write_text(item["target_path"], item["candidate_text"])
            applied_files.append(item["rel"])
            if item["idx_entry"] is not None:
                index_entries.append(item["idx_entry"])

        quarantined_records.sort(key=lambda r: int(r.get("index", 0)))

        if include_diff:
            for rel, new_text in staged.items():
                diffs.append(_build_unified_diff(rel, orig_texts.get(rel), new_text))

        index_updated = upsert_index_entries(kb_root, index_entries, dry_run=dry_run) if index_entries else 0
        safe_records = _redact_obj(quarantined_records) if quarantined_records else []
        quarantined_items = [_summarize_quarantine_item(r) for r in safe_records]
        reason_counts = summarize_reasons(quarantined_items)
        quarantine_file = ""
        if safe_records:
            q_path = kb_root / ".dream" / "quarantine" / f"{rid}.json"
            quarantine_file = str(q_path)
            if not dry_run and write_quarantine:
                prev = dream_io.load_json(q_path, None)
                prev_items = prev["quarantined"] if isinstance(prev, dict) and isinstance(prev.get("quarantined"), list) else []
                if prev_items:
                    next_idx = max((int(r.get("index", i)) for i, r in enumerate(prev_items) if isinstance(r, dict)), default=-1) + 1
                    safe_records = [{**r, "index": next_idx + pos} for pos, r in enumerate(safe_records)]
                dream_io.save_json(
                    q_path,
                    {"version": SCHEMA_VERSION, "run_id": rid, "updated_at": dream_io.now_iso(utc=True), "quarantined": prev_items + safe_records},
                    mode=0o600,
                )

    res: Dict[str, Any] = {
        "applied": len(applied_files),
        "quarantined": len(safe_records),
        "repaired_quotes": repaired_quotes,
        "index_updated": index_updated,
        "quarantine_file": quarantine_file,
        "applied_files": applied_files,
        "reason_counts": reason_counts,
        "quarantined_items": quarantined_items,
    }
    if include_diff:
        res["diffs"] = diffs
    return res


def _quarantine_dir(kb_dir: Path) -> Path:
    return Path(kb_dir).expanduser().resolve() / ".dream" / "quarantine"


def list_quarantine(kb_dir: Path, *, limit: int = 50) -> Dict[str, Any]:
    """Read-only inventory of all quarantined compiler patches (newest runs first)."""
    qdir = _quarantine_dir(kb_dir)
    if not qdir.is_dir():
        return {"runs_count": 0, "total_items": 0, "reason_counts": {}, "runs": []}
    files = sorted((p for p in qdir.glob("*.json") if p.is_file() and not p.name.startswith(".")), key=lambda p: p.name, reverse=True)
    runs: List[Dict[str, Any]] = []
    all_items: List[Dict[str, Any]] = []
    for p in files:
        raw = dream_io.load_json(p, None)
        if not isinstance(raw, dict) or not isinstance(raw.get("quarantined"), list):
            continue
        items = [_summarize_quarantine_item(r) for r in raw["quarantined"] if isinstance(r, dict)]
        if not items:
            continue
        all_items.extend(items)
        if limit <= 0 or len(runs) < limit:
            runs.append({
                "run_id": str(raw.get("run_id") or p.stem),
                "updated_at": str(raw.get("updated_at") or ""),
                "count": len(items),
                "reason_counts": summarize_reasons(items),
                "items": items,
            })
    return {
        "runs_count": len(runs),
        "total_items": len(all_items),
        "reason_counts": summarize_reasons(all_items),
        "runs": runs,
    }


def show_quarantine(kb_dir: Path, run_id: str) -> Optional[Dict[str, Any]]:
    """Read-only detailed view of a single quarantined run."""
    rid = _sanitize_run_id(run_id)
    q_path = _quarantine_dir(kb_dir) / f"{rid}.json"
    raw = dream_io.load_json(q_path, None)
    if not isinstance(raw, dict) or not isinstance(raw.get("quarantined"), list):
        return None
    items = [_summarize_quarantine_item(r) for r in raw["quarantined"] if isinstance(r, dict)]
    return {
        "run_id": str(raw.get("run_id") or rid),
        "updated_at": str(raw.get("updated_at") or ""),
        "file": str(q_path),
        "count": len(items),
        "reason_counts": summarize_reasons(items),
        "items": items,
        "records": [r for r in raw["quarantined"] if isinstance(r, dict)],
    }


def replay_quarantine(
    kb_dir: Path, run_id: str, *, indices: Optional[Sequence[int]] = None,
    max_shrink_ratio: float = 0.25, dry_run: bool = False, include_diff: bool = False,
) -> Dict[str, Any]:
    """Re-verify (and optionally apply) quarantined patches from a prior run."""
    rid = _sanitize_run_id(run_id)
    kb_root = Path(kb_dir).expanduser().resolve()
    q_path = _quarantine_dir(kb_root) / f"{rid}.json"
    with dream_io.kb_write_lock(kb_root):
        raw = dream_io.load_json(q_path, None)
        if not isinstance(raw, dict) or not isinstance(raw.get("quarantined"), list):
            raise FileNotFoundError(f"quarantine run not found: {rid}")
        records = [r for r in raw["quarantined"] if isinstance(r, dict)]
        wanted: Optional[Set[int]] = set(indices) if indices is not None else None
        selected: List[Tuple[int, Dict[str, Any]]] = [
            (pos, rec) for pos, rec in enumerate(records)
            if wanted is None or int(rec.get("index", pos)) in wanted
        ]
        if not selected:
            raise ValueError(f"no matching quarantine items for run_id={rid} indices={indices}")

        batch = {"version": SCHEMA_VERSION, "patches": [rec.get("patch") for _, rec in selected]}
        rep = compile_patch_batch(
            kb_root, batch, rid, max_shrink_ratio=max_shrink_ratio,
            dry_run=dry_run, include_diff=include_diff, write_quarantine=False,
        )
        failed_sub_indices = {int(it["index"]) for it in rep.get("quarantined_items", [])}
        applied_positions = {pos for sub_i, (pos, _rec) in enumerate(selected) if sub_i not in failed_sub_indices}

        remaining_count = len(records) - len(applied_positions)
        if not dry_run and applied_positions:
            kept: List[Dict[str, Any]] = []
            # Update reasons on still-failing replayed records while keeping untouched records intact
            failed_by_sub = {int(it["index"]): it for it in rep.get("quarantined_items", [])}
            sub_map = {pos: sub_i for sub_i, (pos, _rec) in enumerate(selected)}
            for pos, rec in enumerate(records):
                if pos in applied_positions:
                    continue
                if pos in sub_map and sub_map[pos] in failed_by_sub:
                    updated_rec = dict(rec)
                    updated_rec["reasons"] = failed_by_sub[sub_map[pos]]["reasons"]
                    kept.append(updated_rec)
                else:
                    kept.append(rec)
            remaining_count = len(kept)
            if kept:
                dream_io.save_json(
                    q_path,
                    {"version": SCHEMA_VERSION, "run_id": rid, "updated_at": dream_io.now_iso(utc=True), "quarantined": _redact_obj(kept)},
                    mode=0o600,
                )
            elif q_path.exists():
                q_path.unlink()

    return {
        "run_id": rid,
        "dry_run": dry_run,
        "selected": len(selected),
        "applied": rep["applied"],
        "still_quarantined": rep["quarantined"],
        "repaired_quotes": rep.get("repaired_quotes", 0),
        "remaining_in_run": remaining_count,
        "applied_files": rep["applied_files"],
        "index_updated": rep["index_updated"],
        "reason_counts": rep["reason_counts"],
        "quarantined_items": rep["quarantined_items"],
        **({"diffs": rep["diffs"]} if include_diff else {}),
    }


def dismiss_quarantine(
    kb_dir: Path, run_id: str = "", *, indices: Optional[Sequence[int]] = None, all_runs: bool = False,
) -> Dict[str, Any]:
    """Dismiss specific quarantined patches, one run, or all quarantine runs."""
    kb_root = Path(kb_dir).expanduser().resolve()
    qdir = _quarantine_dir(kb_root)
    removed_items, removed_runs = 0, 0
    with dream_io.kb_write_lock(kb_root):
        if all_runs:
            if qdir.is_dir():
                for p in sorted(qdir.glob("*.json")):
                    if not p.is_file() or p.name.startswith("."):
                        continue
                    raw = dream_io.load_json(p, None)
                    if isinstance(raw, dict) and isinstance(raw.get("quarantined"), list):
                        removed_items += len(raw["quarantined"])
                    p.unlink()
                    removed_runs += 1
            return {"dismissed_runs": removed_runs, "dismissed_items": removed_items, "remaining_in_run": 0}
        rid = _sanitize_run_id(run_id)
        q_path = qdir / f"{rid}.json"
        if not q_path.is_file():
            raise FileNotFoundError(f"quarantine run not found: {rid}")
        raw = dream_io.load_json(q_path, None)
        records = [r for r in raw["quarantined"] if isinstance(r, dict)] if (isinstance(raw, dict) and isinstance(raw.get("quarantined"), list)) else []
        if indices is None:
            removed_items = len(records)
            q_path.unlink()
            return {"run_id": rid, "dismissed_runs": 1, "dismissed_items": removed_items, "remaining_in_run": 0}
        wanted = set(indices)
        kept = [r for pos, r in enumerate(records) if int(r.get("index", pos)) not in wanted]
        removed_items = len(records) - len(kept)
        if kept:
            dream_io.save_json(
                q_path,
                {"version": SCHEMA_VERSION, "run_id": rid, "updated_at": dream_io.now_iso(utc=True), "quarantined": _redact_obj(kept)},
                mode=0o600,
            )
        else:
            q_path.unlink()
            removed_runs = 1
        return {"run_id": rid, "dismissed_runs": removed_runs, "dismissed_items": removed_items, "remaining_in_run": len(kept)}


def _ansi(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def format_compile_report(report: Dict[str, Any], *, color: bool = False, show_diff: bool = False, run_id: str = "") -> str:
    """Format compile / dry-run / replay report into concise human-readable terminal output."""
    applied = int(report.get("applied", 0))
    quarantined = int(report.get("quarantined", report.get("still_quarantined", 0)))
    idx_upd = int(report.get("index_updated", 0))
    header_parts = [
        _ansi(f"APPLIED={applied}", "1;32" if applied else "2", color),
        _ansi(f"QUARANTINED={quarantined}", "1;33" if quarantined else "32", color),
        f"INDEX_UPDATED={idx_upd}",
    ]
    repaired_q = int(report.get("repaired_quotes", 0))
    if repaired_q > 0:
        header_parts.append(_ansi(f"REPAIRED_QUOTES={repaired_q}", "36", color))
    if report.get("dry_run"):
        header_parts.insert(0, _ansi("[DRY-RUN]", "1;36", color))
    lines = ["=== Compiler Report: " + " | ".join(header_parts) + " ==="]
    rc_str = format_reason_summary(report.get("reason_counts") or {})
    if rc_str:
        lines.append(f"拦截分布: {rc_str}")
    for rel in (report.get("applied_files") or []):
        lines.append(f"  {_ansi('✓', '32', color)} {rel}")
    for item in (report.get("quarantined_items") or []):
        cats = "/".join(REASON_LABELS.get(c, c) for c in (item.get("categories") or ["other"]))
        lines.append(f"  {_ansi('✗', '33', color)} [#{item.get('index')}] {item.get('op') or '?'} {item.get('target') or '(no target)'}  [{cats}]")
        for r in (item.get("reasons") or []):
            lines.append(f"      - {r}")
    if show_diff and report.get("diffs"):
        lines.append("")
        lines.append("--- Diff Preview ---")
        for d in report["diffs"]:
            tag = _ansi(f"[{d['action'].upper()}]", "1;36", color)
            lines.append(f"{tag} {d['target']} (+{d['added_lines']} -{d['removed_lines']})")
            for dl in str(d.get("diff") or "").splitlines():
                if dl.startswith("+") and not dl.startswith("+++"):
                    lines.append(_ansi(dl, "32", color))
                elif dl.startswith("-") and not dl.startswith("---"):
                    lines.append(_ansi(dl, "31", color))
                elif dl.startswith("@@"):
                    lines.append(_ansi(dl, "36", color))
                else:
                    lines.append(dl)
    if quarantined > 0 and run_id and not report.get("dry_run"):
        lines.append(f"下一步: dream_gate.sh quarantine show {run_id}")
    return "\n".join(lines)


def _format_quarantine_list(inv: Dict[str, Any], *, color: bool = False) -> str:
    total = inv.get("total_items", 0)
    if not total:
        return _ansi("隔离区为空（0 条待处理补丁）。", "32", color)
    rc_str = format_reason_summary(inv.get("reason_counts") or {})
    lines = [f"=== Compiler Quarantine: {total} 条待处理（共 {inv.get('runs_count', 0)} 轮） ==="]
    if rc_str:
        lines.append(f"原因分布: {rc_str}")
    for run in inv.get("runs", []):
        rsum = format_reason_summary(run.get("reason_counts") or {})
        lines.append(f"\n• {run['run_id']}  ({run['count']} 条, {run.get('updated_at', '')})  [{rsum}]")
        for it in run.get("items", []):
            cats = "/".join(REASON_LABELS.get(c, c) for c in (it.get("categories") or ["other"]))
            lines.append(f"    [#{it['index']}] {it['op']} {it['target']}  ({cats})")
            if it.get("reasons"):
                lines.append(f"          {it['reasons'][0]}")
    lines.append("\n命令: dream_gate.sh quarantine show <run_id> | replay <run_id> [--dry-run --diff] | dismiss <run_id>")
    return "\n".join(lines)


def _format_quarantine_show(detail: Dict[str, Any], *, color: bool = False) -> str:
    lines = [
        f"=== Quarantine Run: {detail['run_id']} ({detail['count']} 条) ===",
        f"Updated: {detail.get('updated_at', '')} | File: {detail.get('file', '')}",
    ]
    if rc_str := format_reason_summary(detail.get("reason_counts") or {}):
        lines.append(f"原因分布: {rc_str}")
    for it in detail.get("items", []):
        cats = "/".join(REASON_LABELS.get(c, c) for c in (it.get("categories") or ["other"]))
        idx_tag = _ansi("[#" + str(it["index"]) + "]", "1;33", color)
        lines.append(f"\n{idx_tag} {it['op']} -> {it['target'] or '(no target)'}  [{cats}]")
        if it.get("description"):
            lines.append(f"  描述: {it['description']}")
        if it.get("source_document"):
            lines.append(f"  来源: {it['source_document']}")
        if it.get("source_quote"):
            lines.append(f"  引文: {it['source_quote']}")
        for r in it.get("reasons", []):
            lines.append(f"  原因: {r}")
    lines.append(f"\n操作: dream_gate.sh quarantine replay {detail['run_id']} --dry-run --diff")
    lines.append(f"      dream_gate.sh quarantine dismiss {detail['run_id']} [--index N]")
    return "\n".join(lines)


def _run_quarantine_cli(argv: Sequence[str], default_kb: str = "") -> int:
    ap = argparse.ArgumentParser(prog="dream_compiler.py quarantine", description="Manage compiler quarantine patches")
    ap.add_argument("--kb-dir", default=default_kb, help="Knowledge base root directory")
    sub = ap.add_subparsers(dest="qcmd", required=True)

    p_ls = sub.add_parser("list", help="List quarantined runs and items")
    p_ls.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_ls.add_argument("--limit", type=int, default=50)
    p_ls.add_argument("--json", action="store_true", dest="as_json")

    p_sh = sub.add_parser("show", help="Show detailed quarantine records for one run")
    p_sh.add_argument("run_id")
    p_sh.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_sh.add_argument("--json", action="store_true", dest="as_json")

    p_rp = sub.add_parser("replay", help="Re-compile quarantined patches against current KB")
    p_rp.add_argument("run_id")
    p_rp.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_rp.add_argument("--index", type=int, action="append", dest="indices", default=None)
    p_rp.add_argument("--max-shrink-ratio", type=float, default=0.25)
    p_rp.add_argument("--dry-run", action="store_true")
    p_rp.add_argument("--diff", action="store_true")
    p_rp.add_argument("--json", action="store_true", dest="as_json")

    p_dm = sub.add_parser("dismiss", help="Dismiss quarantined items or runs")
    p_dm.add_argument("run_id", nargs="?", default="")
    p_dm.add_argument("--kb-dir", default=argparse.SUPPRESS)
    p_dm.add_argument("--index", type=int, action="append", dest="indices", default=None)
    p_dm.add_argument("--all", action="store_true", dest="all_runs")
    p_dm.add_argument("--json", action="store_true", dest="as_json")

    a = ap.parse_args(argv)
    if not a.kb_dir:
        import dream_config

        kb = dream_config.resolve_kb_dir()
    else:
        kb = Path(a.kb_dir)
    use_color = sys.stdout.isatty() and not getattr(a, "as_json", False)

    try:
        if a.qcmd == "list":
            inv = list_quarantine(kb, limit=a.limit)
            print(json.dumps(inv, ensure_ascii=False, indent=2) if a.as_json else _format_quarantine_list(inv, color=use_color))
            return 0
        if a.qcmd == "show":
            detail = show_quarantine(kb, a.run_id)
            if detail is None:
                print(f"ERROR: quarantine run not found: {a.run_id}", file=sys.stderr)
                return 1
            print(json.dumps(detail, ensure_ascii=False, indent=2) if a.as_json else _format_quarantine_show(detail, color=use_color))
            return 0
        if a.qcmd == "replay":
            res = replay_quarantine(
                kb, a.run_id, indices=a.indices, max_shrink_ratio=a.max_shrink_ratio,
                dry_run=bool(a.dry_run), include_diff=bool(a.diff),
            )
            if a.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(format_compile_report(res, color=use_color, show_diff=bool(a.diff), run_id=a.run_id))
                print(f"剩余隔离条目: {res['remaining_in_run']}")
            return 0
        if a.qcmd == "dismiss":
            if not a.all_runs and not a.run_id:
                print("ERROR: specify <run_id> or --all", file=sys.stderr)
                return 2
            res = dismiss_quarantine(kb, a.run_id, indices=a.indices, all_runs=bool(a.all_runs))
            if a.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"已忽略 {res['dismissed_items']} 条隔离补丁（清理 {res['dismissed_runs']} 轮，当前轮剩余 {res['remaining_in_run']} 条）。")
            return 0
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Route `quarantine` subcommand cleanly while preserving flat compile CLI compatibility
    if "quarantine" in raw_argv:
        q_pos = raw_argv.index("quarantine")
        prefix, rest = raw_argv[:q_pos], raw_argv[q_pos + 1:]
        default_kb = ""
        i = 0
        while i < len(prefix):
            if prefix[i] == "--kb-dir" and i + 1 < len(prefix):
                default_kb = prefix[i + 1]
                i += 2
            elif prefix[i].startswith("--kb-dir="):
                default_kb = prefix[i].split("=", 1)[1]
                i += 1
            else:
                i += 1
        return _run_quarantine_cli(rest, default_kb=default_kb)

    ap = argparse.ArgumentParser(description="Typed Patch/Claim IR Distillation Compiler")
    ap.add_argument("--kb-dir", required=True, help="Knowledge base root directory")
    ap.add_argument("--run-id", required=True, help="Run ID (used for quarantine file naming)")
    ap.add_argument("--input", default="", help="Path to PatchBatch JSON or LLM stdout file (reads stdin if omitted)")
    ap.add_argument("--max-shrink-ratio", type=float, default=0.25, help="Max allowed body shrink ratio (default 0.25)")
    ap.add_argument("--dry-run", action="store_true", help="Validate and report without writing files")
    ap.add_argument("--diff", action="store_true", help="Include per-file unified diff in output")
    ap.add_argument("--pretty", action="store_true", help="Print human-readable report instead of raw JSON")
    ap.add_argument("--color", action="store_true", help="Force ANSI colors in --pretty output")
    args = ap.parse_args(raw_argv)
    try:
        raw = Path(args.input).read_text(encoding="utf-8") if args.input else sys.stdin.read()
    except OSError as exc:
        print(f"ERROR: failed to read input: {exc}", file=sys.stderr)
        return 2
    batch, err = extract_patch_batch(raw)
    if batch is None:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2
    try:
        report = compile_patch_batch(
            Path(args.kb_dir), batch, args.run_id, max_shrink_ratio=args.max_shrink_ratio,
            dry_run=bool(args.dry_run), include_diff=bool(args.diff),
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.pretty:
        report_for_fmt = {**report, "dry_run": bool(args.dry_run)}
        print(format_compile_report(report_for_fmt, color=bool(args.color or sys.stdout.isatty()), show_diff=bool(args.diff), run_id=args.run_id))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
