#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Typed Patch/Claim IR Distillation Compiler (Python 3.9+ stdlib-only)."""

from __future__ import annotations

import argparse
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


def _count_body_chars(body: str) -> int:
    return len(_WS_RE.sub("", body))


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
        locked = bool(patch["locked"]) if ("locked" in patch and patch["locked"] is not None) else (ntype == "military-rule")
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
        desc = _WS_RE.sub(" ", str(patch.get("description") or _get_fm_field(old_fields, old_meta, "description") or slug)).strip()
        ntype = raw_type or old_type or "case-history"
        locked = bool(patch["locked"]) if ("locked" in patch and patch["locked"] is not None) else old_locked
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
        return fm + "\n" + body.lstrip("\n"), {"slug": slug, "target": rel, "description": _WS_RE.sub(" ", str(patch.get("index_line") or desc)).strip()}, []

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
        elif f"### {sim_id}:" in old_body or f"### {sim_id} " in old_body:
            body = old_body.rstrip() + "\n"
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
            locked=bool(patch["locked"]) if ("locked" in patch and patch["locked"] is not None) else old_locked,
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
    old_chars, new_chars = _count_body_chars(old_body), _count_body_chars(new_body)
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
    out, fence_char, fence_len = [], "", 0
    for i, ln in enumerate(lines):
        st = ln.strip()
        if fence_char:
            if len(st) >= fence_len and set(st) == {fence_char}:
                fence_char, fence_len = "", 0
            continue
        m = dream_io._OPEN_FENCE_RE.match(ln.lstrip())
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence_char, fence_len = m.group(1)[0], len(m.group(1))
            continue
        out.append(i)
    return out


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


def compile_patch_batch(
    kb_dir: Path, batch: Dict[str, Any], run_id: str, max_shrink_ratio: float = 0.25, dry_run: bool = False,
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
    applied_files, quarantined_records, index_entries, staged = [], [], [], {}

    with dream_io.file_lock(kb_root / ".dream" / ".compiler.lock"):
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
            existing_text: Optional[str] = staged.get(rel)
            if existing_text is None and target_path.is_file():
                try:
                    existing_text = target_path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    reasons.append(f"failed to read existing target {rel}: {exc}")
            candidate_text, idx_entry, render_errs = _render_candidate(op, patch, rel, target_path, existing_text)
            reasons.extend(render_errs)
            reasons.extend(_check_credentials(patch, candidate_text, rel, target_path))
            if candidate_text is not None and existing_text is not None:
                reasons.extend(_check_governance(existing_text, candidate_text, rel, max_shrink_ratio))
            if reasons or candidate_text is None:
                quarantined_records.append({"index": idx, "target": rel, "op": op, "reasons": reasons or ["failed to render candidate note"], "patch": patch})
                continue
            staged[rel] = candidate_text
            if not dry_run:
                dream_io.atomic_write_text(target_path, candidate_text)
            applied_files.append(rel)
            if idx_entry is not None:
                index_entries.append(idx_entry)

        index_updated = upsert_index_entries(kb_root, index_entries, dry_run=dry_run) if index_entries else 0
        quarantine_file = ""
        if quarantined_records:
            q_path = kb_root / ".dream" / "quarantine" / f"{rid}.json"
            quarantine_file = str(q_path)
            if not dry_run:
                safe_records = _redact_obj(quarantined_records)
                prev = dream_io.load_json(q_path, None)
                prev_items = prev["quarantined"] if isinstance(prev, dict) and isinstance(prev.get("quarantined"), list) else []
                dream_io.save_json(
                    q_path,
                    {"version": SCHEMA_VERSION, "run_id": rid, "updated_at": dream_io.now_iso(utc=True), "quarantined": prev_items + safe_records},
                    mode=0o600,
                )

    return {
        "applied": len(applied_files),
        "quarantined": len(quarantined_records),
        "index_updated": index_updated,
        "quarantine_file": quarantine_file,
        "applied_files": applied_files,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Typed Patch/Claim IR Distillation Compiler")
    ap.add_argument("--kb-dir", required=True, help="Knowledge base root directory")
    ap.add_argument("--run-id", required=True, help="Run ID (used for quarantine file naming)")
    ap.add_argument("--input", default="", help="Path to PatchBatch JSON or LLM stdout file (reads stdin if omitted)")
    ap.add_argument("--max-shrink-ratio", type=float, default=0.25, help="Max allowed body shrink ratio (default 0.25)")
    ap.add_argument("--dry-run", action="store_true", help="Validate and report without writing files")
    args = ap.parse_args(argv)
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
        report = compile_patch_batch(Path(args.kb_dir), batch, args.run_id, max_shrink_ratio=args.max_shrink_ratio, dry_run=bool(args.dry_run))
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
