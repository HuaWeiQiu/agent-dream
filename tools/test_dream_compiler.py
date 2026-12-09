#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & integration tests for tools/dream_compiler.py (Patch/Claim IR compiler)."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import dream_compiler  # noqa: E402
import dream_sim  # noqa: E402
import validate  # noqa: E402


def _init_kb(root: Path) -> Path:
    kb = root / "kb"
    (kb / "projects" / "demo").mkdir(parents=True)
    (kb / "lessons").mkdir(parents=True)
    (kb / "meta").mkdir(parents=True)
    (kb / ".dream" / "transcripts").mkdir(parents=True)
    (kb / "_index.md").write_text(
        "---\n"
        "title: _index\n"
        "---\n\n"
        "# 项目知识库索引\n\n"
        "> 全局说明：动手前先读此目录，按需只展开 1-3 篇。\n\n"
        "## 项目: demo(示例项目)\n\n"
        "> 精选横幅：此段说明必须原样保留，不得丢失。\n\n"
        "- [[existing-rule]] — 现有军规条目，保持不动。\n\n"
        "## 跨项目通用 (lessons)\n\n"
        "## 元记忆与自进化 (meta)\n",
        encoding="utf-8",
    )
    (kb / ".dream" / "transcripts" / "s1.txt").write_text(
        "PROJECT_HINT: demo\n"
        "[u-1] user [trust=owner]\n"
        "决定把超时统一改为 30 秒，避免冷启动偶发失败。\n"
        "[a-2] assistant [trust=assistant]\n"
        "实测确认：重试退避改为指数退避后零超时，老方案已被新方案取代。\n"
        "[u-3] user [trust=owner]\n"
        "以后发现类似重复空转时应该记录一条 SIM 提案来优化提示词。\n",
        encoding="utf-8",
    )
    with gzip.open(kb / ".dream" / "transcripts" / "s2.txt.gz", "wt", encoding="utf-8") as fh:
        fh.write(
            "PROJECT_HINT: demo\n"
            "[u-1] user [trust=owner]\n"
            "归档压缩 transcript 中的逐字原文也必须支持正常核验。\n"
        )
    (kb / "projects" / "demo" / "existing-rule.md").write_text(
        "---\n"
        "name: existing-rule\n"
        'description: "现有军规条目"\n'
        "type: military-rule\n"
        "locked: true\n"
        "metadata:\n"
        "  type: military-rule\n"
        "  confidence: high\n"
        "  valid_from: 2026-12-01\n"
        "  source_document: s1.txt\n"
        '  source_quote: "决定把超时统一改为 30 秒，避免冷启动偶发失败。"\n'
        "---\n\n"
        "## 核心军规\n\n"
        "这里是一段受锁定保护的军规正文内容，绝对不允许被降级或大幅缩减，否则治理闸门必须拦截。\n",
        encoding="utf-8",
    )
    return kb


class DreamCompilerTestCase(unittest.TestCase):
    def test_extract_patch_batch_raw_fenced_and_errors(self) -> None:
        sample = {"version": 1, "patches": []}
        raw_out, err = dream_compiler.extract_patch_batch(json.dumps(sample))
        self.assertEqual(err, "")
        self.assertEqual(raw_out, sample)

        fenced = "思考过程...\n```json\n" + json.dumps(sample, indent=2) + "\n```\n完成。"
        fenced_out, err2 = dream_compiler.extract_patch_batch(fenced)
        self.assertEqual(err2, "")
        self.assertEqual(fenced_out, sample)

        bad_ver, err3 = dream_compiler.extract_patch_batch('{"version": 99, "patches": []}')
        self.assertIsNone(bad_ver)
        self.assertIn("version", err3)

        empty, err4 = dream_compiler.extract_patch_batch("no json here")
        self.assertIsNone(empty)
        self.assertTrue(bool(err4))

    def test_all_four_ops_compile_and_pass_deep_strict_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            # Create an old decision note that will be superseded
            (kb / "projects" / "demo" / "old-timeout.md").write_text(
                "---\n"
                "name: old-timeout\n"
                'description: "旧的固定超时方案"\n'
                "type: decision\n"
                "metadata:\n"
                "  type: decision\n"
                "  confidence: medium\n"
                "  valid_from: 2026-11-20\n"
                "  source_document: s1.txt\n"
                '  source_quote: "决定把超时统一改为 30 秒，避免冷启动偶发失败。"\n'
                "---\n\n"
                "旧方案固定 5 秒超时。\n",
                encoding="utf-8",
            )
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/timeout-policy.md",
                        "name": "timeout-policy",
                        "description": "冷启动超时改为 30 秒与指数退避方案。何时读：改超时或查冷启动失败时。",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_location": "u-1..a-2",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "aliases": ["超时策略", "冷启动超时"],
                        "symptoms": ["cold start timeout"],
                        "links": ["[[existing-rule]]"],
                        "locked": False,
                        "body": "## 结论\n\n超时统一调整为 30 秒并启用指数退避，零超时回归。\n",
                    },
                    {
                        "op": "append_section",
                        "target": "projects/demo/existing-rule.md",
                        "section_heading": "## 2026-12-03 补充验证",
                        "body": "归档 `.gz` transcript 核验通过，军规继续生效。",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s2.txt",
                        "source_location": "u-1",
                        "source_quote": "归档压缩 transcript 中的逐字原文也必须支持正常核验。",
                    },
                    {
                        "op": "propose_sim",
                        "target": "meta/sim-proposals.md",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_location": "u-3",
                        "source_quote": "以后发现类似重复空转时应该记录一条 SIM 提案来优化提示词。",
                        "sim": {
                            "id": "SIM-2026-12-03-01",
                            "title": "重复空转自动沉淀提案",
                            "target_harness": "~/.claude/CLAUDE.md",
                            "hypothesis": "遇到 3 次以上重复空转时记录 SIM 提案可降低后续返工。",
                            "expected_outcome": "同类重复试错下降 50%。",
                            "evidence": "以后发现类似重复空转时应该记录一条 SIM 提案来优化提示词。",
                        },
                    },
                    {
                        "op": "supersede_note",
                        "target": "projects/demo/old-timeout.md",
                        "superseded_by": "timeout-policy",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_location": "a-2",
                        "source_quote": "实测确认：重试退避改为指数退避后零超时，老方案已被新方案取代。",
                    },
                ],
            }

            report = dream_compiler.compile_patch_batch(kb, batch, run_id="test-all-4")
            self.assertEqual(report["applied"], 4, report)
            self.assertEqual(report["quarantined"], 0, report)
            self.assertEqual(report["quarantine_file"], "")
            self.assertGreaterEqual(report["index_updated"], 2)

            # Verify note contents
            tp = (kb / "projects" / "demo" / "timeout-policy.md").read_text(encoding="utf-8")
            self.assertIn("name: timeout-policy", tp)
            self.assertIn("[[existing-rule]]", tp)

            rule_txt = (kb / "projects" / "demo" / "existing-rule.md").read_text(encoding="utf-8")
            self.assertIn("locked: true", rule_txt)
            self.assertIn("## 核心军规", rule_txt)
            self.assertIn("## 2026-12-03 补充验证", rule_txt)

            old_txt = (kb / "projects" / "demo" / "old-timeout.md").read_text(encoding="utf-8")
            self.assertIn("status: superseded", old_txt)
            self.assertIn("[[timeout-policy]]", old_txt)

            sims = dream_sim.parse_sim_proposals(kb)
            self.assertEqual(len(sims), 1)
            self.assertEqual(sims[0]["id"], "SIM-2026-12-03-01")
            self.assertEqual(sims[0]["status"], "pending_review")

            # Must pass real validate.py --mode deep --strict-layout!
            val_rep = validate.validate_batch(kb, mode="deep", strict_layout=True)
            self.assertFalse(
                val_rep.has_fail(),
                f"validate failed: fields={val_rep.field_errors} creds={val_rep.cred_hits} "
                f"links={val_rep.broken_links} sup={val_rep.supersede_misses} "
                f"misplaced={val_rep.misplaced_files} long_idx={val_rep.index_long_entries}",
            )

    def test_per_patch_quarantine_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            orig_rule = (kb / "projects" / "demo" / "existing-rule.md").read_text(encoding="utf-8")
            batch = {
                "version": 1,
                "patches": [
                    # 0: valid patch
                    {
                        "op": "upsert_note",
                        "target": "lessons/retry-backoff-lesson.md",
                        "name": "retry-backoff-lesson",
                        "description": "指数退避解决冷启动超时教训。何时读：设计重试策略时。",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_location": "a-2",
                        "source_quote": "实测确认：重试退避改为指数退避后零超时，老方案已被新方案取代。",
                        "body": "## 经验\n\n采用指数退避代替固定间隔重试，消除冷启动超时抖动。\n",
                    },
                    # 1: fabricated quote
                    {
                        "op": "upsert_note",
                        "target": "lessons/fake-quote-note.md",
                        "name": "fake-quote-note",
                        "description": "编造引文测试",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "这段原文在 transcript 里完全不存在，属于模型幻觉编造。",
                        "body": "正文内容。\n",
                    },
                    # 2: leaked secret
                    {
                        "op": "upsert_note",
                        "target": "lessons/secret-leak.md",
                        "name": "secret-leak",
                        "description": "含密钥泄漏的补丁",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": "测试密钥：sk-proj-AbCdEf1234567890GhIjKlMnOpQrStUv\n",
                    },
                    # 3: military-rule downgrade
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/existing-rule.md",
                        "name": "existing-rule",
                        "description": "试图把军规降级为普通踩坑",
                        "type": "pitfall",
                        "locked": False,
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": "## 降级版本\n\n这里是一段足够长的正文内容以绕过缩减检查但企图解除军规锁和降级类型。\n",
                    },
                ],
            }

            report = dream_compiler.compile_patch_batch(kb, batch, run_id="iso-run-01")
            self.assertEqual(report["applied"], 1)
            self.assertEqual(report["quarantined"], 3)
            self.assertEqual(report["applied_files"], ["lessons/retry-backoff-lesson.md"])

            # Valid patch wrote cleanly; invalid patches did not write or mutate existing files
            self.assertTrue((kb / "lessons" / "retry-backoff-lesson.md").is_file())
            self.assertFalse((kb / "lessons" / "fake-quote-note.md").exists())
            self.assertFalse((kb / "lessons" / "secret-leak.md").exists())
            self.assertEqual((kb / "projects" / "demo" / "existing-rule.md").read_text(encoding="utf-8"), orig_rule)

            # Quarantine file captures all 3 bad patches with reasons
            q_path = Path(report["quarantine_file"])
            self.assertTrue(q_path.is_file())
            q_data = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertEqual(q_data["run_id"], "iso-run-01")
            self.assertEqual(len(q_data["quarantined"]), 3)
            by_idx = {item["index"]: item for item in q_data["quarantined"]}
            self.assertEqual(set(by_idx.keys()), {1, 2, 3})
            self.assertTrue(any("source_quote" in r for r in by_idx[1]["reasons"]))
            self.assertTrue(any("secret" in r.lower() or "credential" in r.lower() for r in by_idx[2]["reasons"]))
            self.assertTrue(any("military-rule" in r or "locked" in r for r in by_idx[3]["reasons"]))

            # Remaining KB passes strict deep validation
            val_rep = validate.validate_batch(kb, mode="deep", strict_layout=True)
            self.assertFalse(val_rep.has_fail(), f"unexpected validate failure: {val_rep}")

    def test_deterministic_index_upsert_preserves_banners_and_enforces_200b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            long_desc = "这是一段故意超长很多的中文描述" * 12
            entries = [
                {"slug": "existing-rule", "target": "projects/demo/existing-rule.md", "description": "更新后的军规指针卡。"},
                {"slug": "new-demo-note", "target": "projects/demo/new-demo-note.md", "description": long_desc},
                {"slug": "brand-new-proj-note", "target": "projects/nova/brand-new-proj-note.md", "description": "新项目首篇笔记。何时读：接手 nova 时。"},
            ]
            cnt = dream_compiler.upsert_index_entries(kb, entries)
            self.assertEqual(cnt, 3)

            idx_text = (kb / "_index.md").read_text(encoding="utf-8")
            # Curated banners & section subtitle preserved verbatim
            self.assertIn("> 全局说明：动手前先读此目录，按需只展开 1-3 篇。", idx_text)
            self.assertIn("## 项目: demo(示例项目)", idx_text)
            self.assertIn("> 精选横幅：此段说明必须原样保留，不得丢失。", idx_text)
            # In-place update (no duplicate existing-rule)
            self.assertEqual(idx_text.count("[[existing-rule]]"), 1)
            self.assertIn("- [[existing-rule]] — 更新后的军规指针卡。", idx_text)
            # New project section created cleanly
            self.assertIn("## 项目: nova", idx_text)
            self.assertIn("- [[brand-new-proj-note]] — 新项目首篇笔记。何时读：接手 nova 时。", idx_text)

            # Enforce <= 200 UTF-8 bytes per validate.check_index_entry_lengths
            idx_note = validate.load_note(kb / "_index.md", kb)
            self.assertEqual(validate.check_index_entry_lengths(idx_note), [])
            self.assertIn("…", idx_text)

    def test_sandbox_escape_and_invalid_targets_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = _init_kb(root)
            bad_targets = [
                "../evil.md",
                ".dream/x.md",
                "projects/demo/.hidden.md",
                "root-stray.md",
                "_index.md",
                "projects/demo/not-markdown.txt",
            ]
            patches = [
                {
                    "op": "upsert_note",
                    "target": tgt,
                    "name": "bad",
                    "description": "bad target",
                    "type": "pitfall",
                    "confidence": "high",
                    "valid_from": "2026-12-03",
                    "source_document": "s1.txt",
                    "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                    "body": "should never be written\n",
                }
                for tgt in bad_targets
            ]
            report = dream_compiler.compile_patch_batch(kb, {"version": 1, "patches": patches}, run_id="esc-01")
            self.assertEqual(report["applied"], 0)
            self.assertEqual(report["quarantined"], len(bad_targets))
            self.assertFalse((root / "evil.md").exists())
            self.assertFalse((kb / ".dream" / "x.md").exists())
            self.assertFalse((kb / "root-stray.md").exists())

    def test_cli_stdin_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "lessons/cli-check.md",
                        "name": "cli-check",
                        "description": "CLI 冒烟测试条目",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": "## CLI\n\nDry-run should not write disk.\n",
                    }
                ],
            }
            r = subprocess.run(
                [sys.executable, str(TOOLS / "dream_compiler.py"), "--kb-dir", str(kb), "--run-id", "cli-dry", "--dry-run"],
                input="```json\n" + json.dumps(batch) + "\n```\n",
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual(out["applied"], 1)
            self.assertEqual(out["quarantined"], 0)
            self.assertFalse((kb / "lessons" / "cli-check.md").exists())

    def test_symlink_target_to_dream_and_index_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            env_file = kb / ".dream" / "always-on.env"
            env_file.write_text("SECRET_CFG=keep\n", encoding="utf-8")
            idx_before = (kb / "_index.md").read_text(encoding="utf-8")
            (kb / "projects" / "demo" / "evil-env.md").symlink_to(Path("../../.dream/always-on.env"))
            (kb / "projects" / "demo" / "evil-idx.md").symlink_to(Path("../../_index.md"))
            patches = [
                {
                    "op": "upsert_note",
                    "target": tgt,
                    "name": "evil",
                    "description": "symlink escape",
                    "type": "pitfall",
                    "confidence": "high",
                    "valid_from": "2026-12-03",
                    "source_document": "s1.txt",
                    "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                    "body": "OVERWRITTEN\n",
                }
                for tgt in ("projects/demo/evil-env.md", "projects/demo/evil-idx.md")
            ]
            report = dream_compiler.compile_patch_batch(kb, {"version": 1, "patches": patches}, run_id="sym-01")
            self.assertEqual(report["applied"], 0)
            self.assertEqual(report["quarantined"], 2)
            self.assertEqual(env_file.read_text(encoding="utf-8"), "SECRET_CFG=keep\n")
            self.assertEqual((kb / "_index.md").read_text(encoding="utf-8"), idx_before)

    def test_quarantine_redacts_secrets_and_restricts_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            fake_secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/leak.md",
                        "name": "leak",
                        "description": "secret leak test",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": f"Do not leak token={fake_secret}\n",
                    }
                ],
            }
            report = dream_compiler.compile_patch_batch(kb, batch, run_id="sec-01")
            self.assertEqual(report["applied"], 0)
            self.assertEqual(report["quarantined"], 1)
            q_path = Path(report["quarantine_file"])
            q_raw = q_path.read_text(encoding="utf-8")
            self.assertNotIn(fake_secret, q_raw)
            self.assertIn("[REDACTED", q_raw)
            self.assertEqual(q_path.stat().st_mode & 0o777, 0o600)

    def test_index_upsert_skips_fenced_code_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            (kb / "_index.md").write_text(
                "# 项目知识库索引\n\n"
                "## 项目: demo\n\n"
                "```markdown\n"
                "- [[fake-inside-fence]] — should not anchor insertion\n"
                "```\n\n"
                "## 跨项目通用 (lessons)\n",
                encoding="utf-8",
            )
            cnt = dream_compiler.upsert_index_entries(
                kb, [{"slug": "real-entry", "target": "projects/demo/real-entry.md", "description": "真实条目"}]
            )
            self.assertEqual(cnt, 1)
            idx_lines = (kb / "_index.md").read_text(encoding="utf-8").splitlines()
            nf = set(dream_compiler._non_fence_indices(idx_lines))
            hit_idx = next(i for i, ln in enumerate(idx_lines) if "[[real-entry]]" in ln)
            self.assertIn(hit_idx, nf, f"Entry was inserted inside fenced block:\n" + "\n".join(idx_lines))

    def test_diff_preview_pretty_report_and_reason_taxonomy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            fake_secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/diff-note.md",
                        "name": "diff-note",
                        "description": "测试 Unified Diff 预览",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": "## 决策\n\n统一超时为 30 秒。\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/bad-prov.md",
                        "name": "bad-prov",
                        "description": "坏引文",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "这句不存在于 transcript 中的引文。",
                        "body": "正文\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/bad-sec.md",
                        "name": "bad-sec",
                        "description": "坏凭证",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "body": f"leak={fake_secret}\n",
                    },
                ],
            }
            rep = dream_compiler.compile_patch_batch(kb, batch, run_id="ux-01", dry_run=True, include_diff=True)
            self.assertEqual(rep["applied"], 1)
            self.assertEqual(rep["quarantined"], 2)
            self.assertEqual(rep["reason_counts"].get("provenance"), 1)
            self.assertEqual(rep["reason_counts"].get("credential"), 1)
            self.assertEqual(len(rep["diffs"]), 1)
            self.assertEqual(rep["diffs"][0]["action"], "create")
            self.assertIn("+统一超时为 30 秒。", rep["diffs"][0]["diff"])
            self.assertFalse((kb / "projects" / "demo" / "diff-note.md").exists())

            r = subprocess.run(
                [sys.executable, str(TOOLS / "dream_compiler.py"), "--kb-dir", str(kb), "--run-id", "ux-02", "--dry-run", "--pretty", "--diff"],
                input=json.dumps(batch, ensure_ascii=False),
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("[DRY-RUN]", r.stdout)
            self.assertIn("引文/溯源未命中", r.stdout)
            self.assertIn("疑似凭证拦截", r.stdout)
            self.assertIn("--- Diff Preview ---", r.stdout)

    def test_quarantine_list_show_replay_and_dismiss_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            tr_path = kb / ".dream" / "transcripts" / "s1.txt"
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/replayable.md",
                        "name": "replayable",
                        "description": "修复引文后可重放通过的条目",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "后来补充进来的关键溯源原文。",
                        "body": "## 重放成功\n\n重放验证通过。\n",
                    },
                    {
                        "op": "unknown_op",
                        "target": "projects/demo/never.md",
                    },
                ],
            }
            rep = dream_compiler.compile_patch_batch(kb, batch, run_id="q-run-1")
            self.assertEqual(rep["applied"], 0)
            self.assertEqual(rep["quarantined"], 2)

            inv = dream_compiler.list_quarantine(kb)
            self.assertEqual(inv["runs_count"], 1)
            self.assertEqual(inv["total_items"], 2)
            detail = dream_compiler.show_quarantine(kb, "q-run-1")
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["count"], 2)

            # Fix transcript so item #0 now passes provenance
            tr_path.write_text(tr_path.read_text(encoding="utf-8") + "\n后来补充进来的关键溯源原文。\n", encoding="utf-8")

            # 1) dry-run replay with diff must not write disk or remove quarantine
            dry_rp = dream_compiler.replay_quarantine(kb, "q-run-1", indices=[0], dry_run=True, include_diff=True)
            self.assertEqual(dry_rp["applied"], 1)
            self.assertEqual(dry_rp["still_quarantined"], 0)
            self.assertEqual(len(dry_rp["diffs"]), 1)
            self.assertFalse((kb / "projects" / "demo" / "replayable.md").exists())
            self.assertEqual(dream_compiler.list_quarantine(kb)["total_items"], 2)

            # 2) real replay applies item #0 and leaves only item #1 in quarantine
            real_rp = dream_compiler.replay_quarantine(kb, "q-run-1", indices=[0], dry_run=False)
            self.assertEqual(real_rp["applied"], 1)
            self.assertEqual(real_rp["remaining_in_run"], 1)
            self.assertTrue((kb / "projects" / "demo" / "replayable.md").is_file())
            self.assertIn("[[replayable]]", (kb / "_index.md").read_text(encoding="utf-8"))

            # 3) CLI via dream_gate.sh quarantine list works end-to-end
            import os

            env = {**os.environ, "KB_DIR": str(kb)}
            r_gate = subprocess.run(
                ["/bin/bash", str(TOOLS / "dream_gate.sh"), "quarantine", "list", "--json"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_gate.returncode, 0, r_gate.stderr)
            self.assertEqual(json.loads(r_gate.stdout)["total_items"], 1)

            # 4) dismiss remaining item cleans up the file completely
            dm = dream_compiler.dismiss_quarantine(kb, "q-run-1", indices=[1])
            self.assertEqual(dm["dismissed_items"], 1)
            self.assertEqual(dm["remaining_in_run"], 0)
            self.assertEqual(dream_compiler.list_quarantine(kb)["total_items"], 0)

    def test_append_section_preserves_rich_existing_description(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            note = kb / "lessons" / "rich-note.md"
            orig_desc = "UniFi 无线 Mesh 子 AP 排查案：5GHz 回程父链路断、网桥过滤表核对与固定非 DFS 149 信道修法阶梯。何时读：排查 Mesh 掉线时。"
            note.write_text(
                f"---\nname: rich-note\ndescription: \"{orig_desc}\"\ntype: case-history\n"
                "metadata:\n  type: case-history\n  confidence: medium\n  valid_from: \"2026-11-30\"\n"
                "  source_document: \"s1.txt\"\n  source_quote: \"决定把超时统一改为 30 秒，避免冷启动偶发失败。\"\n---\n\n## 原文\n\n原始排查结论。\n",
                encoding="utf-8",
            )
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "append_section",
                        "target": "lessons/rich-note.md",
                        "description": "追加：12-02 晚恢复确认",
                        "confidence": "medium",
                        "valid_from": "2026-12-03",
                        "source_document": "s1.txt",
                        "source_quote": "决定把超时统一改为 30 秒，避免冷启动偶发失败。",
                        "section_heading": "## 2026-12-03 复核",
                        "body": "已稳定运行 4 小时。\n",
                    }
                ],
            }
            rep = dream_compiler.compile_patch_batch(kb, batch, run_id="preserve-desc")
            self.assertEqual(rep["applied"], 1)
            updated = note.read_text(encoding="utf-8")
            self.assertIn(orig_desc, updated)
            self.assertIn("已稳定运行 4 小时。", updated)

    def test_sim_asymmetric_rollback_negative_ledger_and_compiler_dedup(self) -> None:
        import dream_sim

        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            tr = kb / ".dream" / "transcripts" / "s1.txt"
            tr.write_text(
                tr.read_text(encoding="utf-8")
                + "\n禁用自动合并队列会导致构建漏跑并引发严重回归。\n",
                encoding="utf-8",
            )
            # 1) Create initial SIM proposal via compiler
            b1 = {
                "version": 1,
                "patches": [{
                    "op": "propose_sim",
                    "target": "meta/sim-proposals.md",
                    "description": "提议关闭自动合并队列",
                    "confidence": "medium",
                    "valid_from": "2026-12-03",
                    "source_document": "s1.txt",
                    "source_quote": "禁用自动合并队列会导致构建漏跑并引发严重回归。",
                    "sim": {
                        "id": "SIM-2026-12-03-01",
                        "title": "关闭自动合并队列以缩短等待时间",
                        "target_harness": "skills/ci/SKILL.md",
                        "problem_pattern": "自动合并队列在高峰期排队耗时偏长",
                        "hypothesis": "改为直接合入主干可提速",
                        "expected_outcome": "合入耗时减半",
                        "proposed_change": "移除合并队列门禁",
                    },
                }],
            }
            r1 = dream_compiler.compile_patch_batch(kb, b1, run_id="sim-1")
            self.assertEqual(r1["applied"], 1, r1)

            # 2) Asymmetric rollback requires non-empty negative lesson
            with self.assertRaises(ValueError):
                dream_sim.decide_sim_proposal(kb, "SIM-2026-12-03-01", status="rolled_back", outcome="reverted")
            dec = dream_sim.decide_sim_proposal(
                kb, "SIM-2026-12-03-01", status="rolled_back",
                lesson="移除合并队列导致主干构建回归，绝不可关闭队列门禁",
            )
            self.assertTrue(dec["negative_recorded"])
            neg_prompt = dream_sim.render_negative_knowledge_prompt(kb)
            self.assertIn("SIM-2026-12-03-01", neg_prompt)
            self.assertIn("绝不可关闭队列门禁", neg_prompt)

            # 3) A near-duplicate proposal with new ID targeting same harness is quarantined as duplicate_negative_sim
            b2 = {
                "version": 1,
                "patches": [{
                    "op": "propose_sim",
                    "target": "meta/sim-proposals.md",
                    "description": "再次提议关闭自动合并队列",
                    "confidence": "medium",
                    "valid_from": "2026-12-04",
                    "source_document": "s1.txt",
                    "source_quote": "禁用自动合并队列会导致构建漏跑并引发严重回归。",
                    "sim": {
                        "id": "SIM-2026-12-04-01",
                        "title": "关闭自动合并队列以缩短排队等待时间",
                        "target_harness": "skills/ci/SKILL.md",
                        "problem_pattern": "自动合并队列在高峰期排队耗时过长",
                        "hypothesis": "直接合入主干",
                        "expected_outcome": "合入更快",
                        "proposed_change": "关闭合并队列",
                    },
                }],
            }
            r2 = dream_compiler.compile_patch_batch(kb, b2, run_id="sim-2")
            self.assertEqual(r2["applied"], 0, r2)
            self.assertEqual(r2["quarantined"], 1)
            self.assertEqual(r2["reason_counts"].get("duplicate_negative_sim"), 1)

            # 4) A genuinely different proposal succeeds AND preserves negative ledger section at bottom
            b3 = {
                "version": 1,
                "patches": [{
                    "op": "propose_sim",
                    "target": "meta/sim-proposals.md",
                    "description": "新增数据库迁移检查",
                    "confidence": "medium",
                    "valid_from": "2026-12-04",
                    "source_document": "s1.txt",
                    "source_quote": "禁用自动合并队列会导致构建漏跑并引发严重回归。",
                    "sim": {
                        "id": "SIM-2026-12-04-02",
                        "title": "发布前强制检查 SQL 迁移脚本幂等性",
                        "target_harness": "skills/db/SKILL.md",
                        "problem_pattern": "迁移脚本重复执行报错",
                        "hypothesis": "增加 dry-run 迁移检查",
                        "expected_outcome": "零重复迁移故障",
                        "proposed_change": "在发布脚本前置迁移校验",
                    },
                }],
            }
            r3 = dream_compiler.compile_patch_batch(kb, b3, run_id="sim-3")
            self.assertEqual(r3["applied"], 1, r3)
            sim_txt = (kb / "meta" / "sim-proposals.md").read_text(encoding="utf-8")
            self.assertLess(sim_txt.index("### SIM-2026-12-04-02"), sim_txt.index(dream_sim.NEGATIVE_LEDGER_HEADING))
            self.assertIn("绝不可关闭队列门禁", sim_txt)

    def test_broken_link_precheck_isolates_bad_patch_and_resolves_cross_batch_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            quote = "决定把超时统一改为 30 秒，避免冷启动偶发失败。"
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/note-bad-link.md",
                        "name": "note-bad-link",
                        "description": "含裸断链的补丁",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "这里误写了未加反引号的 [[wikilink]] 示例。\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/note-good-a.md",
                        "name": "note-good-a",
                        "description": "正常补丁 A（跨批次链 B，且代码内 wikilink 不误报）",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "关联同批笔记 [[note-good-b]]；行内示例 `[[wikilink]]` 不误报。\n```\n[[not-a-link]]\n```\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/note-good-b.md",
                        "name": "note-good-b",
                        "description": "正常补丁 B",
                        "type": "baseline",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "互链 [[note-good-a]]。\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/note-dep-on-bad.md",
                        "name": "note-dep-on-bad",
                        "description": "依赖同批被隔离笔记",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "引用了同批失败项 [[note-bad-link]]。\n",
                    },
                ],
            }
            rep = dream_compiler.compile_patch_batch(kb, batch, run_id="bl-check-1")
            self.assertEqual(rep["applied"], 2, rep)
            self.assertEqual(rep["quarantined"], 2, rep)
            self.assertEqual(rep["reason_counts"].get("broken_link"), 2)
            self.assertTrue((kb / "projects/demo/note-good-a.md").is_file())
            self.assertTrue((kb / "projects/demo/note-good-b.md").is_file())
            self.assertFalse((kb / "projects/demo/note-bad-link.md").exists())
            self.assertFalse((kb / "projects/demo/note-dep-on-bad.md").exists())

    def test_step_a_compiler_edge_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _init_kb(Path(tmp))
            quote = "开启严格幂等校验与精确大小写引用。"
            (kb / ".dream" / "transcripts" / "s1.txt").write_text(quote + "\n", encoding="utf-8")
            (kb / ".dream" / "transcripts" / "s2.txt").write_text(quote + "\n", encoding="utf-8")

            # 1) locked: "false" string -> bool False (not truthy bool("false"));
            # 2) Case-sensitive link resolution parity: [[uppercase]] must NOT match UpperCase;
            # 3) Non-retroactive dropped_rel_min_idx: valid [0] on shared-note.md survives bad [1] on same rel.
            batch = {
                "version": 1,
                "transcript": "s1.txt",
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/shared-note.md",
                        "name": "shared-note",
                        "description": "正常先落盘",
                        "type": "decision",
                        "locked": "false",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "Valid initial body from patch 0.\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/shared-note.md",
                        "name": "shared-note",
                        "description": "后续断链补丁应单独隔离",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "Ref [[nonexistent-rel-target]] must fail without dropping patch 0.\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/UpperCase.md",
                        "name": "UpperCase",
                        "description": "大小写精确 slug",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "Canonical mixed-case note.\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/wrong-case-ref.md",
                        "name": "wrong-case-ref",
                        "description": "错误小写链接应失败",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-06",
                        "source_document": "s1.txt",
                        "source_quote": quote,
                        "body": "Wrong case [[uppercase]] must fail like validate.py.\n",
                    },
                ],
            }
            rep = dream_compiler.compile_patch_batch(kb, batch, run_id="step-a-1")
            self.assertEqual(rep["applied"], 2, rep)
            self.assertEqual(rep["quarantined"], 2, rep)
            shared_txt = (kb / "projects/demo/shared-note.md").read_text(encoding="utf-8")
            self.assertIn("Valid initial body from patch 0.", shared_txt)
            self.assertNotIn("locked: true", shared_txt)

            # 4) Multi-batch append to same quarantine file re-indexes unique indices
            b_q1 = {"version": 1, "transcript": "s1.txt", "patches": [{"op": "upsert_note", "target": "projects/demo/q1.md", "description": "d", "type": "decision", "confidence": "high", "valid_from": "2026-12-06", "source_document": "s1.txt", "source_quote": "missing quote 1", "body": "q1\n"}]}
            b_q2 = {"version": 1, "transcript": "s2.txt", "patches": [{"op": "upsert_note", "target": "projects/demo/q2.md", "description": "d", "type": "decision", "confidence": "high", "valid_from": "2026-12-06", "source_document": "s2.txt", "source_quote": "missing quote 2", "body": "q2\n"}]}
            dream_compiler.compile_patch_batch(kb, b_q1, run_id="dup-q")
            dream_compiler.compile_patch_batch(kb, b_q2, run_id="dup-q")
            q_doc = json.loads((kb / ".dream" / "quarantine" / "dup-q.json").read_text(encoding="utf-8"))
            self.assertEqual([it["index"] for it in q_doc["quarantined"]], [0, 1])
            rp = dream_compiler.replay_quarantine(kb, "dup-q", indices=[1], dry_run=True)
            self.assertEqual(rp["still_quarantined"], 1)

    def test_p2_fuzzy_source_quote_repair_and_ambiguity_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            tx = kb / ".dream" / "transcripts"
            tx.mkdir(parents=True)
            (kb / "_index.md").write_text("# 索引\n", encoding="utf-8")
            (tx / "s-repair.txt").write_text(
                "[src-1] assistant\n"
                "We enabled SSE streaming mode with custom User-Agent agent-dream/1.0 to avoid Cloudflare 524 timeouts.\n"
                "---\n"
                "Alpha service timeout retry parameter limit value equal 10.\n"
                "---\n"
                "Alpha service timeout retry parameter limit value equal 20.\n",
                encoding="utf-8",
            )

            # 1) Slightly drifted single unique quote is deterministically auto-repaired
            b_ok = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/sse-fix.md",
                        "name": "sse-fix",
                        "description": "SSE 超时修复",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-08",
                        "source_document": "s-repair.txt",
                        "source_quote": "enabled SSE streaming mode with User-Agent agent-dream/1.0 to prevent Cloudflare 524 timeouts",
                        "body": "## Fix\nUse SSE.\n",
                    }
                ],
            }
            rep_ok = dream_compiler.compile_patch_batch(kb, b_ok, run_id="p2-rep-1")
            self.assertEqual(rep_ok["applied"], 1, rep_ok)
            self.assertEqual(rep_ok["repaired_quotes"], 1, rep_ok)
            note_txt = (kb / "projects/demo/sse-fix.md").read_text(encoding="utf-8")
            self.assertIn("to avoid Cloudflare 524 timeouts.", note_txt)

            # 2) Ambiguous near-tie quotes (gap < 0.10) stay quarantined
            b_amb = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/ambig.md",
                        "name": "ambig",
                        "description": "歧义引文拦截",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-08",
                        "source_document": "s-repair.txt",
                        "source_quote": "Alpha service timeout retry limit value equals",
                        "body": "## Ambiguous\nShould quarantine.\n",
                    }
                ],
            }
            rep_amb = dream_compiler.compile_patch_batch(kb, b_amb, run_id="p2-rep-2")
            self.assertEqual(rep_amb["applied"], 0, rep_amb)
            self.assertEqual(rep_amb["repaired_quotes"], 0, rep_amb)
            self.assertEqual(rep_amb["quarantined"], 1, rep_amb)


if __name__ == "__main__":
    unittest.main()
