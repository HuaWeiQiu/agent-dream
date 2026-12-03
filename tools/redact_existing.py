#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性重脱敏脚本：用新版 REDACT_PATTERNS 全量扫描 $KB_DIR/.dream/transcripts/ 下既有文件。

背景：旧版 REDACT_PATTERNS 只有 4 条（私钥块/sk-/ghp_/AKIA），漏掉 JWT、Bearer、
gho_/github_pat_/glpat-、xox*-、AIza、sk_live_ 等形态。2026-12-01 dsh 会话导出文件
（notifications/stream?token=eyJ...）中已实际泄漏 1 个真 JWT，本脚本负责把存量
transcripts 一并按新正则清洗。

用法：
    python3 tools/redact_existing.py --dry-run   # 只统计不改文件
    python3 tools/redact_existing.py             # 实际写回（原子替换）

安全边界：
    - 只扫 $KB_DIR/.dream/transcripts/ 下的导出产物（.md 手写笔记不动；
      其余全扫，含 .txt / .txt.partNofM / 无 .txt 后缀的 .partNofM 历史分片）；
    - 不删除任何文件；不动 .dream/ 之外的任何东西；
    - 写回走 tmp+os.replace 原子替换，出错保留原文件。
"""

from __future__ import annotations

import argparse
import difflib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import export_sessions  # noqa: E402


def iter_transcript_files(transcripts_dir: Path):
    for p in sorted(transcripts_dir.iterdir()):
        if not p.is_file():
            continue
        # 手写蒸馏笔记（.md）不动；除 .md 外全部纳入（含 .part2of2 这类无 .txt
        # 后缀的历史分片与 .txt.partNofM 分片——均为导出器产物，不是手写内容）。
        if p.name.endswith(".md"):
            continue
        yield p


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="用新版 REDACT_PATTERNS 重脱敏既有 transcripts")
    parser.add_argument("--kb-dir", default=None, help="知识库根目录（默认 KB_DIR 或 ~/knowledge）")
    parser.add_argument("--dry-run", action="store_true", help="只统计替换次数，不写回")
    args = parser.parse_args(argv)

    kb_dir = Path(args.kb_dir).expanduser() if args.kb_dir else export_sessions.default_kb_dir()
    transcripts_dir = kb_dir / ".dream" / "transcripts"
    if not transcripts_dir.is_dir():
        print(f"no transcripts dir: {transcripts_dir}")
        return 1

    total_files = 0
    total_replacements = 0
    changed = []

    for path in iter_transcript_files(transcripts_dir):
        try:
            original = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            original = path.read_text(encoding="utf-8", errors="replace")
        redacted = export_sessions.redact_secrets(original)
        if redacted == original:
            continue

        # 统计每处替换（按标记聚合）+ diff 行数
        marker_counts = {}
        for marker in sorted({r for _, r in export_sessions.REDACT_PATTERNS}):
            n = redacted.count(marker) - original.count(marker)
            if n > 0:
                marker_counts[marker] = n
        n_subs = sum(marker_counts.values())
        diff_lines = sum(
            1
            for line in difflib.unified_diff(
                original.splitlines(), redacted.splitlines(), lineterm="", n=0
            )
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        )

        changed.append((path.name, n_subs, marker_counts, diff_lines))
        total_files += 1
        total_replacements += n_subs

        if not args.dry_run:
            export_sessions.atomic_write(path, redacted)

    if not changed:
        print("no changes needed: all transcripts already clean under new patterns")
        return 0

    print(f"{'[dry-run] ' if args.dry_run else ''}redacted {total_replacements} occurrence(s) across {total_files} file(s):")
    for name, n_subs, marker_counts, diff_lines in changed:
        markers = ", ".join(f"{m}x{c}" for m, c in sorted(marker_counts.items()))
        print(f"  - {name}: {n_subs} replacement(s) ({markers}), {diff_lines} diff line(s)")
    print(f"total: {total_files} file(s), {total_replacements} replacement(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
