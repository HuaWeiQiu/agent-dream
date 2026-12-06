#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for tools/dream_correct.py (tri-state Write-Correctness Laws)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dream_correct  # noqa: E402
import dream_governance  # noqa: E402


def _seed_kb(root: Path) -> Path:
    kb = root / "kb"
    for sub in ("projects/demo", "lessons", "meta", ".dream/transcripts"):
        (kb / sub).mkdir(parents=True, exist_ok=True)
    (kb / ".dream" / "transcripts" / "s1.txt").write_text(
        "最初决定网关默认端口 8080，现已切换为 9090。\n", encoding="utf-8"
    )
    (kb / "_index.md").write_text(
        "# Index\n"
        "- [[gateway-port]] — 端口决策\n"
        "- [[deploy-guide]] — 部署指南\n"
        "- [[port-military-rule]] — 军规\n"
        "- [[incident-2026]] — 历史复盘\n",
        encoding="utf-8",
    )
    # AUTHORITATIVE
    (kb / "projects" / "demo" / "gateway-port.md").write_text(
        "---\nname: gateway-port\ndescription: 网关端口决策\nmetadata:\n"
        "  type: decision\n  source_document: s1.txt\n"
        '  source_quote: "最初决定网关默认端口 8080，现已切换为 9090。"\n'
        "  valid_from: 2026-11-01\n  confidence: high\n---\n"
        "当前配置：网关默认端口 8080。\n"
        "行内代码 `网关默认端口 8080` 与代码块内不受影响：\n"
        "```\n网关默认端口 8080\n```\n",
        encoding="utf-8",
    )
    # RESTATEMENT
    (kb / "projects" / "demo" / "deploy-guide.md").write_text(
        "---\nname: deploy-guide\ndescription: 部署指南\nmetadata:\n"
        "  type: baseline\n  source_document: s1.txt\n"
        '  source_quote: "最初决定网关默认端口 8080，现已切换为 9090。"\n'
        "  valid_from: 2026-11-02\n  confidence: high\n---\n"
        "启动前确认网关默认端口 8080 已放行。\n"
        "注释 <!-- 网关默认端口 8080 --> 与 `网关默认端口 8080` 保持原样。\n",
        encoding="utf-8",
    )
    # PROTECTED_REVIEW (military-rule)
    (kb / "projects" / "demo" / "port-military-rule.md").write_text(
        "---\nname: port-military-rule\ndescription: 端口军规\nmetadata:\n"
        "  type: military-rule\n  locked: true\n  source_document: s1.txt\n"
        '  source_quote: "最初决定网关默认端口 8080，现已切换为 9090。"\n'
        "  valid_from: 2026-11-02\n  confidence: high\n---\n"
        "严禁在未审批时改动网关默认端口 8080。\n",
        encoding="utf-8",
    )
    # HISTORICAL (case-history)
    (kb / "projects" / "demo" / "incident-2026.md").write_text(
        "---\nname: incident-2026\ndescription: 历史事故\nmetadata:\n"
        "  type: case-history\n  source_document: s1.txt\n"
        '  source_quote: "最初决定网关默认端口 8080，现已切换为 9090。"\n'
        "  valid_from: 2026-11-01\n  confidence: high\n---\n"
        "当天事故发生在网关默认端口 8080。\n",
        encoding="utf-8",
    )
    # HISTORICAL (superseded)
    (kb / "projects" / "demo" / "old-design.md").write_text(
        "---\nname: old-design\ndescription: 已废弃方案\nmetadata:\n"
        "  type: decision\n  status: superseded\n  superseded-by: [[gateway-port]]\n"
        "  source_document: s1.txt\n"
        '  source_quote: "最初决定网关默认端口 8080，现已切换为 9090。"\n'
        "  valid_from: 2026-10-01\n  confidence: medium\n---\n"
        "旧设计沿用网关默认端口 8080。\n",
        encoding="utf-8",
    )
    return kb


class DreamCorrectTestCase(unittest.TestCase):
    def test_tri_state_classification_syntax_barriers_apply_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _seed_kb(Path(tmp))
            plan = dream_correct.build_correction_plan(
                kb,
                target="gateway-port",
                old_text="网关默认端口 8080",
                new_text="网关默认端口 9090",
                scope="project",
                today="2026-12-04",
            )
            self.assertEqual(plan["summary"]["authoritative_changed"], 1)
            self.assertEqual(plan["summary"]["restatements_to_refactor"], 1)
            self.assertEqual(plan["summary"]["protected_review"], 1)
            self.assertEqual(plan["summary"]["historical_preserved"], 2)

            # Dry-run must not mutate disk
            self.assertIn("当前配置：网关默认端口 8080。", (kb / "projects/demo/gateway-port.md").read_text(encoding="utf-8"))

            res = dream_correct.apply_correction_plan(kb, plan, run_id="corr-test-1", rebuild_brain=False)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["applied"], 2)

            # Verify authoritative updated prose + date, while preserving inline code & fenced block
            auth_txt = (kb / "projects/demo/gateway-port.md").read_text(encoding="utf-8")
            self.assertIn("当前配置：网关默认端口 9090。", auth_txt)
            self.assertIn("`网关默认端口 8080`", auth_txt)
            self.assertIn("```\n网关默认端口 8080\n```", auth_txt)
            self.assertIn("valid_from: 2026-12-04", auth_txt)
            self.assertIn("verified_at: 2026-12-04", auth_txt)

            # Verify restatement refactored to wikilink while preserving HTML comment & inline code
            rest_txt = (kb / "projects/demo/deploy-guide.md").read_text(encoding="utf-8")
            self.assertIn("启动前确认详见 [[gateway-port]] 已放行。", rest_txt)
            self.assertIn("<!-- 网关默认端口 8080 -->", rest_txt)
            self.assertIn("`网关默认端口 8080`", rest_txt)

            # Verify protected military-rule & historical files untouched
            self.assertIn("网关默认端口 8080", (kb / "projects/demo/port-military-rule.md").read_text(encoding="utf-8"))
            self.assertIn("网关默认端口 8080", (kb / "projects/demo/incident-2026.md").read_text(encoding="utf-8"))
            self.assertIn("网关默认端口 8080", (kb / "projects/demo/old-design.md").read_text(encoding="utf-8"))

            # Verify native dream_governance.run_undo restores both modified files cleanly
            undo = dream_governance.run_undo(kb, "corr-test-1")
            self.assertTrue(undo["ok"], undo)
            self.assertEqual(undo["restored"], 2)
            self.assertIn("当前配置：网关默认端口 8080。", (kb / "projects/demo/gateway-port.md").read_text(encoding="utf-8"))
            self.assertIn("启动前确认网关默认端口 8080 已放行。", (kb / "projects/demo/deploy-guide.md").read_text(encoding="utf-8"))

    def test_cas_drift_aborts_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _seed_kb(Path(tmp))
            plan = dream_correct.build_correction_plan(
                kb, target="gateway-port", old_text="网关默认端口 8080", new_text="网关默认端口 9090"
            )
            # Simulate concurrent external edit on deploy-guide.md
            dep = kb / "projects/demo/deploy-guide.md"
            dep.write_text(dep.read_text(encoding="utf-8") + "\n并发新增行\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                dream_correct.apply_correction_plan(kb, plan, run_id="corr-cas", rebuild_brain=False)
            self.assertIn("CAS mismatch", str(ctx.exception))
            # Authoritative must remain untouched (zero partial writes)
            self.assertIn("当前配置：网关默认端口 8080。", (kb / "projects/demo/gateway-port.md").read_text(encoding="utf-8"))

    def test_validation_failure_triggers_automatic_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _seed_kb(Path(tmp))
            # Introduce a broken wikilink in the replacement to force deep validate failure
            plan = dream_correct.build_correction_plan(
                kb,
                target="gateway-port",
                old_text="网关默认端口 8080",
                new_text="网关默认端口 9090 见 [[nonexistent-broken-target]]",
            )
            res = dream_correct.apply_correction_plan(kb, plan, run_id="corr-rollback", rebuild_brain=False)
            self.assertFalse(res["ok"])
            self.assertTrue(res["rolled_back"])
            # Both files must be restored to original pre-apply contents
            self.assertIn("当前配置：网关默认端口 8080。", (kb / "projects/demo/gateway-port.md").read_text(encoding="utf-8"))
            self.assertIn("启动前确认网关默认端口 8080 已放行。", (kb / "projects/demo/deploy-guide.md").read_text(encoding="utf-8"))

    def test_two_phase_plan_out_and_dream_gate_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _seed_kb(Path(tmp))
            plan_file = Path(tmp) / "corr-plan.json"
            env = {**os.environ, "KB_DIR": str(kb)}
            r1 = subprocess.run(
                [
                    "/bin/bash", str(TOOLS_DIR / "dream_gate.sh"), "correct",
                    "--target", "gateway-port",
                    "--old", "网关默认端口 8080",
                    "--new", "网关默认端口 9090",
                    "--plan-out", str(plan_file),
                    "--json",
                ],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(plan_file.is_file())
            self.assertEqual(json.loads(r1.stdout)["summary"]["mutations"], 2)

            r2 = subprocess.run(
                [
                    "/bin/bash", str(TOOLS_DIR / "dream_gate.sh"), "correct",
                    "--apply-plan", str(plan_file),
                    "--no-rebuild-brain",
                    "--json",
                ],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            out2 = json.loads(r2.stdout)
            self.assertTrue(out2["ok"])
            self.assertEqual(out2["applied"], 2)

    def test_step_a_barriers_hyphen_dates_and_apply_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = _seed_kb(Path(tmp))
            (kb / ".dream" / "transcripts" / "2026-12-01-demo.txt").write_text("port 8080\n", encoding="utf-8")
            # Override authoritative to use hyphenated valid-from / verified-at
            auth = kb / "projects" / "demo" / "gateway-port.md"
            auth.write_text(
                "---\nname: gateway-port\ndescription: Gateway Port\nmetadata:\n"
                "  type: decision\n  source-document: 2026-12-01-demo.txt\n"
                '  source-quote: "port 8080"\n  valid-from: 2026-12-01\n'
                "  verified-at: 2026-12-01\n  confidence: high\n---\n当前配置：网关默认端口 8080。\n",
                encoding="utf-8",
            )
            guide = kb / "projects" / "demo" / "deploy-guide.md"
            guide.write_text(
                guide.read_text(encoding="utf-8")
                + "\n<!-- multi-line\n网关默认端口 8080\ncomment -->\n"
                + "行内双反引号 ``示例 网关默认端口 8080 `nested` `` 不应被改写。\n",
                encoding="utf-8",
            )
            plan = dream_correct.build_correction_plan(
                kb, target="gateway-port", old_text="网关默认端口 8080", new_text="网关默认端口 9090",
                bump_date=True, today="2026-12-06",
            )
            res = dream_correct.apply_correction_plan(kb, plan, run_id="corr-edge", rebuild_brain=False)
            self.assertTrue(res["ok"], res)
            auth_after = auth.read_text(encoding="utf-8")
            self.assertIn("valid-from: 2026-12-06", auth_after)
            self.assertIn("verified-at: 2026-12-06", auth_after)
            guide_after = guide.read_text(encoding="utf-8")
            self.assertIn("<!-- multi-line\n网关默认端口 8080\ncomment -->", guide_after)
            self.assertIn("``示例 网关默认端口 8080 `nested` ``", guide_after)
            self.assertIn("详见 [[gateway-port]]", guide_after)

            # Reject authoritative target that carries superseded-by
            old_sup = kb / "projects" / "demo" / "old-design.md"
            old_sup.write_text(
                "---\nname: old-design\ndescription: Old\nmetadata:\n  type: decision\n"
                "  superseded-by: [[gateway-port]]\n  valid-from: 2026-11-01\n  confidence: high\n---\n网关默认端口 8080\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                dream_correct.build_correction_plan(kb, target="old-design", old_text="8080", new_text="9090")

            # apply_correction_plan must reject .dream/, stub, or PROTECTED_REVIEW mutations
            for bad_rel in (".dream/always-on.env", "projects/demo/port-military-rule.md", "_index.md"):
                bad_plan = {
                    "schema_version": dream_correct.PLAN_SCHEMA_VERSION,
                    "mutations": [{"rel": bad_rel, "role": "RESTATEMENT", "new_text": "tampered"}],
                }
                with self.assertRaises(ValueError):
                    dream_correct.apply_correction_plan(kb, bad_plan, rebuild_brain=False)


if __name__ == "__main__":
    unittest.main()
