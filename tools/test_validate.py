#!/usr/bin/env python3
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate  # noqa: E402


class ValidateTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "projects").mkdir(parents=True)
        (self.root / ".dream" / "transcripts").mkdir(parents=True)
        (self.root / ".dream" / "transcripts" / "2026-11-27-demo.txt").write_text(
            "User: 排查延迟\n"
            "Assistant: engine.group-wire 包的是 send_batch，一条请求带全员，\n"
            "所以在弱网冷启动下会放大到 1.3s 延迟。\n",
            encoding="utf-8",
        )
        (self.root / "_index.md").write_text("# Index\n- [[good-note]] — 有效笔记\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def write_note(self, name: str, content: str) -> Path:
        p = self.root / "projects" / f"{name}.md"
        p.write_text(content, encoding="utf-8")
        return p

    def run_cli(self, *args: str):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = validate.main(["--root", str(self.root), *args])
        return rc, buf.getvalue()

    def test_valid_note_with_real_quote_passes_deep(self):
        self.write_note(
            "good-note",
            """---
name: good-note
description: 冷启动延迟排查
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch，一条请求带全员"
  valid_from: 2026-11-27
  confidence: high
---
正文内容。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)

    def test_fabricated_quote_fails_deep(self):
        self.write_note(
            "good-note",
            """---
name: good-note
description: 编造引文测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "这是一句完全不在 transcript 里的编造原文"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 1, out)
        self.assertIn("source_quote 未在源 transcript", out)

    def test_multiline_and_ellipsis_quote_passes_deep(self):
        self.write_note(
            "good-note",
            """---
name: good-note
description: 跨行与省略号引文测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch ... 放大到 1.3s 延迟"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)

    def test_no_quote_marker_requires_low_confidence(self):
        self.write_note(
            "good-note",
            """---
name: good-note
description: 综合推断一致性测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "无直接原文,系综合推断"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 1, out)
        self.assertIn("必须 low", out)

    def test_credential_leak_and_broken_link_fail(self):
        self.write_note(
            "good-note",
            """---
name: good-note
description: 凭证与断链测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2026-11-27
  confidence: high
---
不要贴密钥：sk-abcdef1234567890abcd
参考 [[missing-target-note]]
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 1, out)
        self.assertIn("疑似凭证", out)
        self.assertIn("missing-target-note", out)

    def test_merged_multi_source_quote_passes_deep(self):
        (self.root / ".dream" / "transcripts" / "2026-11-27-other.txt").write_text(
            "Assistant: 预热+healthcheck 保活后冷启动降到 395ms。\n",
            encoding="utf-8",
        )
        self.write_note(
            "good-note",
            """---
name: good-note
description: 合并两份源 transcript 的跨源笔记
metadata:
  source_document: 2026-11-27-demo.txt, 2026-11-27-other.txt
  source_quote: "engine.group-wire 包的是 send_batch ... 预热+healthcheck 保活后冷启动降到 395ms"
  valid_from: 2026-11-27
  confidence: high
---
合并正文。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)

    def test_strict_layout_and_stale_note_audit(self):
        # Misplaced note directly in KB root with very old valid_from
        (self.root / "_index.md").write_text("# Index\n- [[root-stray]] — 根目录测试\n", encoding="utf-8")
        (self.root / "root-stray.md").write_text(
            """---
name: root-stray
description: 散落根目录的老笔记
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2025-01-01
  confidence: high
---
正文。
""",
            encoding="utf-8",
        )
        rc_warn, out_warn = self.run_cli("--check", "--mode", "deep", "--stale-days", "90")
        self.assertEqual(rc_warn, 0, out_warn)
        self.assertIn("未归入 projects/<项目>/、lessons/ 或 meta/", out_warn)
        self.assertIn("陈旧笔记待复核", out_warn)

        rc_strict, out_strict = self.run_cli("--check", "--mode", "deep", "--strict-layout")
        self.assertEqual(rc_strict, 1, out_strict)

    def test_meta_sim_proposals_passes_strict_layout(self):
        (self.root / "meta").mkdir(parents=True, exist_ok=True)
        (self.root / "_index.md").write_text("# Index\n- [[sim-proposals]] — SIM 自进化提案账本\n", encoding="utf-8")
        (self.root / "meta" / "sim-proposals.md").write_text(
            """---
name: sim-proposals
description: Agent Harness / Skill 自进化提案账本（SIM）
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch，一条请求带全员"
  valid_from: 2026-11-27
  confidence: high
---
### SIM-2026-11-27-01: 示例提案
- **status**: `pending_review`
""",
            encoding="utf-8",
        )
        rc, out = self.run_cli("--check", "--mode", "deep", "--strict-layout")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)


if __name__ == "__main__":
    unittest.main()
