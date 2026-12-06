#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared low-level I/O, locking, time, path, markdown, and secret redaction primitives (stdlib-only)."""

from __future__ import annotations

from contextlib import contextmanager
import datetime
import difflib
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


def atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_bytes(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def load_json(path: Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return default


def save_json(path: Path, data: Any, indent: int = 2, mode: Optional[int] = None) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent) + "\n", mode=mode)


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Exclusive advisory lock via fcntl.flock; auto-creates parent dirs and always unlocks."""
    lp = Path(lock_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lp, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def now_iso(utc: bool = False) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) if utc else datetime.datetime.now().astimezone()
    return dt.isoformat(timespec="seconds")


def parse_iso_dt(raw: Any, utc: bool = False) -> Optional[datetime.datetime]:
    """Parse ISO-8601 safely on Python 3.9+ (handles trailing Z and naive timestamps)."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc) if utc else dt.astimezone()
    return dt.astimezone(datetime.timezone.utc) if utc else dt


def safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def is_within(child: Path, root: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def truncate_text(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + f"\n... [truncated {len(text) - limit} chars]"


def sqlite_ro_uri(path: Path) -> str:
    """RFC-3986 percent-encoded SQLite read-only URI safe for #, ?, %, and spaces (avoids urllib.request import)."""
    from urllib.parse import quote

    posix = Path(path).resolve().as_posix()
    prefix = "file://" if posix.startswith("/") else "file:///"
    return f"{prefix}{quote(posix, safe='/')}?mode=ro"


_OPEN_FENCE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")


def collect_md_files(root: Path, include_index: bool = True) -> List[Path]:
    """Collect .md files under root via os.walk, pruning hidden directories ('.*')."""
    root_path = Path(root)
    if not root_path.is_dir():
        return []
    out: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        cur = Path(dirpath)
        for fname in filenames:
            if not fname.endswith(".md") or fname.startswith("."):
                continue
            if not include_index and cur == root_path and fname == "_index.md":
                continue
            out.append(cur / fname)
    return sorted(out)


def iter_non_fence_lines(body: str) -> Iterable[Tuple[int, str]]:
    """Yield (1-based lineno, line) outside fenced code blocks with strict CommonMark closing match."""
    fence_char, fence_len = "", 0
    for idx, line in enumerate(body.splitlines(), 1):
        stripped = line.strip()
        if fence_char:
            if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                fence_char, fence_len = "", 0
            continue
        m = _OPEN_FENCE_RE.match(line.lstrip())
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence_char, fence_len = m.group(1)[0], len(m.group(1))
            continue
        yield idx, line


_NON_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PATH_SPLIT_RE = re.compile(r"[/\\]+")
_SKIP_LEAVES = frozenset({"tmp", "Desktop", "Downloads", "Documents", "default", "empty-window"})


def safe_slug(raw: str, max_len: int = 24) -> str:
    cleaned = _NON_SLUG_RE.sub("-", raw).strip("-")
    return (cleaned[:max_len] or "session").strip("-")


def load_project_map(kb_dir: Path) -> Dict[str, str]:
    raw = load_json(Path(kb_dir) / ".dream" / "projects.json", {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}


def _has_path_boundary_match(cwd: str, target: str) -> bool:
    t_low = target.strip().strip("/").lower()
    if not t_low:
        return False
    if "/" in cwd or "\\" in cwd:
        return f"/{t_low}/" in "/" + "/".join(s for s in _PATH_SPLIT_RE.split(cwd) if s).lower() + "/"
    return bool(re.search(rf"(?:^|[-_]){re.escape(t_low)}(?:$|[-_])", cwd.lower()))


def infer_project_and_target(cwd: str, kb_dir: Path, project_map: Dict[str, str]) -> Tuple[str, str]:
    """Derive canonical (project_hint, target_dir) using path-boundary matching."""
    norm_cwd = cwd.strip()
    if norm_cwd:
        for key in sorted(project_map, key=len, reverse=True):
            expanded = str(Path(key).expanduser()) if key.startswith("~") else key
            dash_form = expanded.lstrip("/").replace("/", "-")
            if (
                _has_path_boundary_match(norm_cwd, expanded)
                or _has_path_boundary_match(norm_cwd, key)
                or (dash_form and "/" not in norm_cwd and _has_path_boundary_match(norm_cwd, dash_form))
            ):
                proj = safe_slug(project_map[key], max_len=48)
                return proj, f"projects/{proj}/"

        projects_dir = Path(kb_dir) / "projects"
        if projects_dir.is_dir():
            for name in sorted(
                (p.name for p in projects_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=len,
                reverse=True,
            ):
                if _has_path_boundary_match(norm_cwd, name):
                    return name, f"projects/{name}/"

        home_str, cleaned = str(Path.home()), norm_cwd
        if "/" not in cleaned:
            if cleaned.startswith("--") and cleaned.endswith("--"):
                cleaned = re.sub(r"^Users-[^-]+-?", "", cleaned.strip("-"))
            elif cleaned.startswith(("-Users-", "Users-")):
                cleaned = re.sub(r"^-?Users-[^-]+-", "", cleaned)
            elif cleaned.startswith("wd_"):
                cleaned = re.sub(r"_[0-9a-f]{8,}$", "", re.sub(r"^wd_", "", cleaned))
        if cleaned not in ("", "/", home_str, "/tmp", "/private/tmp", "empty-window"):
            leaf = Path(cleaned).name if "/" in cleaned else cleaned
            if leaf and leaf != Path.home().name and leaf not in _SKIP_LEAVES:
                proj = safe_slug(leaf.lower(), max_len=48)
                return proj, f"projects/{proj}/"
    return "general", "lessons/"


# Canonical secret redaction specs: (regex, marker, any_needles, case_insensitive, also_needle)
REDACT_SPECS: Tuple[Tuple[re.Pattern, str, Tuple[str, ...], bool, str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|$)", re.IGNORECASE), "[REDACTED:PRIVATE_KEY]", ("private key",), True, ""),
    (re.compile(r"(?<![A-Za-z0-9_.-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]{4,})?\.?(?![A-Za-z0-9_-])"), "[REDACTED:JWT]", ("eyJ",), False, "."),
    (re.compile(r"(?i)\bbearer\s+(?=[a-z0-9._~+/=-]*[0-9])[a-z0-9._~+/=-]{16,}"), "[REDACTED:BEARER_TOKEN]", ("bearer",), True, ""),
    (re.compile(r"(?<![A-Za-z0-9])gh[ousr]_[A-Za-z0-9]{20,}"), "[REDACTED:GH_TOKEN]", ("gho_", "ghu_", "ghs_", "ghr_"), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:GH_PAT]", ("github_pat_",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"), "[REDACTED:GITLAB_TOKEN]", ("glpat-",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:SLACK_TOKEN]", ("xox",), False, ""),
    (re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]+"), "[REDACTED:SLACK_WEBHOOK]", ("hooks.slack.com/services/",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{30,}"), "[REDACTED:GOOGLE_API_KEY]", ("AIza",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_live_[A-Za-z0-9]{16,}"), "[REDACTED:STRIPE_KEY]", ("_live_",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])sk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{16,}"), "[REDACTED:SK_KEY]", ("sk-",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"), "[REDACTED:SK_KEY]", ("sk-",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{20,}"), "[REDACTED:GHP_TOKEN]", ("ghp_",), False, ""),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED:AWS_KEY]", ("AKIA", "ASIA"), False, ""),
    (re.compile(r"(?<=://)[^/\s:@\"'`<>\[\]]*:[^/\s@\"'`<>\[\]]+(?=@)"), "[REDACTED:URI_CRED]", ("://",), False, "@"),
    (re.compile(r"(?i)\bauthorization\s*:\s*basic\s+[A-Za-z0-9+/=]{8,}"), "[REDACTED:BASIC_AUTH]", ("authorization",), True, "basic"),
    (re.compile(r"(?i)\bx-api-key\s*[:=]\s*['\"]?[A-Za-z0-9._~+/-]{12,}['\"]?"), "[REDACTED:API_KEY]", ("x-api-key",), True, ""),
)

REDACT_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = tuple((p, r) for p, r, _, _, _ in REDACT_SPECS)


def redact_secrets(text: str) -> str:
    """Redact credentials using C-level literal pre-guards (byte-identical to unguarded REDACT_PATTERNS)."""
    if not text:
        return text
    out, low = text, None
    for pattern, repl, needles, ci, also in REDACT_SPECS:
        if ci:
            if low is None:
                low = out.lower()
            hay = low
        else:
            hay = out
        if (also and also not in hay) or not any(n in hay for n in needles):
            continue
        updated = pattern.sub(repl, out)
        if updated != out:
            out, low = updated, None
    return out


def build_unified_diff(rel: str, old_text: Optional[str], new_text: str) -> str:
    old_lines = old_text.splitlines(keepends=True) if old_text is not None else []
    new_lines = new_text.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel}" if old_text is not None else "/dev/null",
            tofile=f"b/{rel}",
            n=3,
        )
    )


def read_transcript_text(path: Path) -> str:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as gz:
            return gz.read()
    return path.read_text(encoding="utf-8", errors="replace")


def parse_bool_strict(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off", ""):
            return False
    return bool(val)


_KB_LOCK_GUARD = threading.Lock()
_KB_LOCKS: Dict[str, Dict[str, Any]] = {}


@contextmanager
def kb_write_lock(kb_dir: Path) -> Iterator[None]:
    """Process+thread safe re-entrant KB write lock serializing compiler/correct/sim/governance."""
    kb_res = Path(kb_dir).expanduser().resolve()
    key = str(kb_res)
    with _KB_LOCK_GUARD:
        slot = _KB_LOCKS.get(key)
        if slot is None:
            slot = {"rlock": threading.RLock(), "depth": 0, "cm": None}
            _KB_LOCKS[key] = slot
    slot["rlock"].acquire()
    try:
        if slot["depth"] == 0:
            cm = file_lock(kb_res / ".dream" / ".kb-write.lock")
            cm.__enter__()
            slot["cm"] = cm
        slot["depth"] += 1
        try:
            yield
        finally:
            slot["depth"] -= 1
            if slot["depth"] == 0 and slot["cm"] is not None:
                cm = slot["cm"]
                slot["cm"] = None
                cm.__exit__(None, None, None)
    finally:
        slot["rlock"].release()
