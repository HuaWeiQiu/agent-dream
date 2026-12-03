#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用新版 REDACT_PATTERNS 重脱敏 $KB_DIR/.dream/transcripts/ 下存量文件（含 .gz，跳过隐藏文件与 .md）。"""

from __future__ import annotations

import argparse, difflib, gzip, io, os, sys, zlib
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dream_io  # noqa: E402
import export_sessions  # noqa: E402


def iter_transcript_files(transcripts_dir: Path):
    for p in sorted(transcripts_dir.iterdir()):
        if not (p.is_symlink() or not p.is_file() or p.name.startswith(".") or p.name.endswith(".md") or ".tmp." in p.name):
            yield p

def _read_transcript(path: Path) -> Optional[str]:
    if not path.name.endswith(".gz"):
        return path.read_text(encoding="utf-8", errors="replace")
    try:
        return gzip.decompress(path.read_bytes()).decode("utf-8", errors="replace")
    except (OSError, EOFError, zlib.error):
        return None

def _write_transcript(path: Path, text: str) -> None:
    if not path.name.endswith(".gz"):
        export_sessions.atomic_write(path, text)
        return
    st, buf = path.stat(), io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=buf, mtime=st.st_mtime) as dst:
        dst.write(text.encode("utf-8"))
    dream_io.atomic_write_bytes(path, buf.getvalue())
    os.utime(path, (st.st_atime, st.st_mtime))

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="用新版 REDACT_PATTERNS 重脱敏既有 transcripts")
    parser.add_argument("--kb-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    tr_dir = (Path(args.kb_dir).expanduser() if args.kb_dir else export_sessions.default_kb_dir()) / ".dream" / "transcripts"
    if not tr_dir.is_dir():
        print(f"no transcripts dir: {tr_dir}")
        return 1

    markers_all = sorted({r for _, r in export_sessions.REDACT_PATTERNS})
    changed, total_repl = [], 0
    for path in iter_transcript_files(tr_dir):
        if (orig := _read_transcript(path)) is None or (redacted := export_sessions.redact_secrets(orig)) == orig:
            continue
        counts = {m: n for m in markers_all if (n := redacted.count(m) - orig.count(m)) > 0}
        n_subs = sum(counts.values())
        diff_lines = sum(
            1 for ln in difflib.unified_diff(orig.splitlines(), redacted.splitlines(), lineterm="", n=0)
            if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))
        )
        changed.append((path.name, n_subs, counts, diff_lines))
        total_repl += n_subs
        if not args.dry_run:
            _write_transcript(path, redacted)

    if not changed:
        print("no changes needed: all transcripts already clean under new patterns")
        return 0
    print(f"{'[dry-run] ' if args.dry_run else ''}redacted {total_repl} occurrence(s) across {len(changed)} file(s):")
    for name, n_subs, counts, diff_lines in changed:
        print(f"  - {name}: {n_subs} replacement(s) ({', '.join(f'{m}x{c}' for m, c in sorted(counts.items()))}), {diff_lines} diff line(s)")
    print(f"total: {len(changed)} file(s), {total_repl} replacement(s)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
