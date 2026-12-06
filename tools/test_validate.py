#!/usr/bin/env python3
import io
import os
import subprocess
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

    def test_transient_status_lines_warn_only(self):
        self.write_note(
            "good-note",
            """---
name: good-note
type: case-history
description: 含瞬态进度行测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2026-11-27
  confidence: high
---
PR #42 commit a1b2c3d 目前处于 pending 状态，等待 CI green。
""",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)
        self.assertIn("疑似瞬态进度噪声", out)
        self.assertIn("PASS", out)

    def test_strict_readd_blocks_zombie_and_pasted_allows_owner_typed(self):
        claim = "旧方案必须禁用增量缓存策略，因为弱网重连会引发队列乱序与重复消费。"
        tdir = self.root / ".dream" / "transcripts"
        (tdir / "2026-11-28-pasted.txt").write_text(
            "[demo-1] user\n"
            "请看粘贴的旧内容：\n"
            "<pasted_content>\n"
            f"{claim}\n"
            "</pasted_content>\n\n"
            "[demo-2] assistant\n"
            f"{claim}\n",
            encoding="utf-8",
        )
        (tdir / "2026-11-29-owner.txt").write_text(
            "[demo-1] user\n"
            f"我明确决定恢复：{claim}\n\n"
            "[demo-2] assistant\n"
            "好的，已恢复。\n",
            encoding="utf-8",
        )
        (self.root / "_index.md").write_text(
            "# Index\n- [[old-cache]]\n- [[zombie-cache]]\n",
            encoding="utf-8",
        )
        self.write_note(
            "old-cache",
            f"""---
name: old-cache
status: superseded
description: 已废弃旧缓存结论
metadata:
  source_document: 2026-11-28-pasted.txt
  source_quote: "{claim}"
  valid_from: 2026-11-28
  confidence: high
---
- {claim}
""",
        )
        self.write_note(
            "zombie-cache",
            f"""---
name: zombie-cache
status: current
description: 复述旧结论的僵尸笔记
metadata:
  source_document: 2026-11-28-pasted.txt
  source_quote: "{claim}"
  valid_from: 2026-11-28
  confidence: high
---
- {claim}
""",
        )

        # 默认 deep 模式：WARN 不阻断
        rc_warn, out_warn = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc_warn, 0, out_warn)
        self.assertIn("[WARN]", out_warn)
        self.assertIn("疑似僵尸复生", out_warn)

        # --strict-readd：阻断（含 pasted_content 不豁免）
        rc_strict, out_strict = self.run_cli(
            "--check", "--mode", "deep", "--strict-readd"
        )
        self.assertEqual(rc_strict, 1, out_strict)
        self.assertIn("[FAIL]", out_strict)
        self.assertIn("zombie-cache.md", out_strict)

        # 单文件校验 --file 也生效
        rc_file, out_file = self.run_cli(
            "--check", "--mode", "deep", "--strict-readd",
            "--file", "projects/zombie-cache.md",
        )
        self.assertEqual(rc_file, 1, out_file)

        # 改为用户亲手重提的 transcript -> --strict-readd 放行
        self.write_note(
            "zombie-cache",
            f"""---
name: zombie-cache
status: current
description: 用户亲手重提后恢复的结论
metadata:
  source_document: 2026-11-29-owner.txt
  source_quote: "{claim}"
  valid_from: 2026-11-29
  confidence: high
---
- {claim}
""",
        )
        rc_ok, out_ok = self.run_cli(
            "--check", "--mode", "deep", "--strict-readd"
        )
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertIn("PASS", out_ok)

    def test_quote_inside_plain_scalar_does_not_swallow_following_keys(self):
        """回归：`key: "foo"bar` / `key: 'foo'bar` 是裸标量内含引号字符，不是多行引号串。

        真实库曾因 parser 把这种形态误判为"未闭合引号"，把后续整段缩进子键
        （source_quote / valid_from / confidence）吞成续行，导致两篇合法笔记被硬闸门
        误杀为"缺字段"。本测试锁定：子键必须完整解析，且两个 parser 副本行为一致。
        """
        fm = (
            "---\n"
            "name: sample-same-auditor-loop\n"
            'description: "每修完一批交回同一个审计员"的复用式审计闭环——连续六轮\n'
            "metadata:\n"
            "  type: method\n"
            "  source_document: 2026-11-17-demo.txt.part2of2\n"
            '  source_location: "真正要用,怎么做"段(五步回答)\n'
            "  source_quote: 病灶不是某次手滑，是流程本身。\n"
            "  valid_from: 2026-11-16\n"
            "  confidence: high\n"
            "---\n"
        )
        (self.root / ".dream" / "transcripts" / "2026-11-17-demo.txt.part2of2").write_text(
            "Assistant: 病灶不是某次手滑，是流程本身。\n", encoding="utf-8"
        )
        self.write_note("sample-same-auditor-loop", fm + "正文。\n")
        # 严格布局要求新笔记被 _index 收录，否则报断链（与 parser 无关）；
        # 本测试只创建了这一篇笔记，索引不得引用不存在的 good-note。
        (self.root / "_index.md").write_text(
            "# Index\n- [[sample-same-auditor-loop]] — 审计闭环\n",
            encoding="utf-8",
        )

        for mod in (validate, __import__("dream_governance")):
            fm_text, _ = mod.split_frontmatter(fm)
            _, meta = mod.parse_frontmatter(fm_text)
            self.assertEqual(meta.get("source-quote"), "病灶不是某次手滑，是流程本身。", mod.__name__)
            self.assertEqual(meta.get("valid-from"), "2026-11-16", mod.__name__)
            self.assertEqual(meta.get("confidence"), "high", mod.__name__)
            self.assertEqual(meta.get("source-document"), "2026-11-17-demo.txt.part2of2", mod.__name__)
            # 单引号变体同样不得进入续行模式
            self.assertIsNone(mod._starts_unclosed_quote("'foo'bar"), mod.__name__)
            self.assertIsNone(mod._starts_unclosed_quote('"foo"bar'), mod.__name__)
            # 真正未闭合仍须保留多行引号续行能力（防止修过头）
            self.assertEqual(mod._starts_unclosed_quote('"foo'), '"', mod.__name__)
            self.assertEqual(mod._starts_unclosed_quote("'foo"), "'", mod.__name__)
            # 真正闭合
            self.assertIsNone(mod._starts_unclosed_quote('"foo"'), mod.__name__)
            self.assertIsNone(mod._starts_unclosed_quote("'foo'"), mod.__name__)

        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)

    def test_genuinely_unclosed_quote_still_continues_across_lines(self):
        """反向保护：真正未闭合的引号仍走续行模式，不被本次回归修复破坏。

        parser 设计：未闭合引号在后续行遇到闭合引号后退出续行模式，之后的
        子键正常解析。本测试锁定该路径（闭合发生在第二行）。
        """
        fm = (
            "---\n"
            "name: multi-line-quote\n"
            'description: "第一行未闭合\n'
            '  第二行闭合"\n'
            "metadata:\n"
            "  type: lesson\n"
            "  confidence: high\n"
            "---\n"
        )
        fields, meta = validate.parse_frontmatter(fm[4:-4])
        self.assertIn("第一行未闭合", fields.get("description", ""))
        self.assertIn("第二行闭合", fields.get("description", ""))
        # description 不得吞掉 metadata 子键
        self.assertEqual(meta.get("type"), "lesson")
        self.assertEqual(meta.get("confidence"), "high")
        # 直接断言：真正未闭合（扫到末尾无引号）才返回引号字符
        self.assertEqual(validate._starts_unclosed_quote('"第一行未闭合'), '"')
        self.assertEqual(__import__("dream_governance")._starts_unclosed_quote('"第一行未闭合'), '"')

    def test_m4a_block_scalar_does_not_override_type_and_bom_supported(self):
        (self.root / ".dream" / "transcripts" / "2026-11-27-demo.txt").write_text(
            "User: 排查配置\n"
            "Assistant: 示例片段如下：\n"
            "type: military-rule\n"
            "engine.group-wire 包的是 send_batch\n",
            encoding="utf-8",
        )
        note_text = (
            "\ufeff---\n"
            "name: good-note\n"
            "type: pitfall\n"
            "description: >\n"
            "  普通踩坑记录\n"
            "  type: military-rule\n"
            "metadata:\n"
            "  type: pitfall\n"
            "  source_document: 2026-11-27-demo.txt\n"
            "  source_quote: |\n"
            "    type: military-rule\n"
            "    engine.group-wire 包的是 send_batch\n"
            "  valid_from: 2026-11-27\n"
            "  confidence: high\n"
            "---\n"
            "正文内容。\n"
        )
        p = self.write_note("good-note", note_text)
        note = validate.load_note(p, self.root)
        self.assertEqual(validate.field_value(note, "type"), "pitfall")
        self.assertEqual(note.meta.get("type"), "pitfall")
        self.assertIn("type: military-rule", validate.field_value(note, "source_quote"))

        rc, out = self.run_cli("--check", "--mode", "deep", "--strict-layout")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)

    def test_index_long_entry_fails_strict_layout_single_file(self):
        # _index.md 指针卡纪律（663684d 引入）：条目超 200 UTF-8 字节在
        # deep + --strict-layout 下 FAIL。always_on 会把 _index.md 加进
        # TOUCHED 列表走 --file 单文件校验，所以单文件模式必须同样触发。
        (self.root / "_index.md").write_text(
            "# Index\n"
            "- [[good-note]] — 有效笔记\n"
            "- [[fat-entry]] — "
            "很长的摘要细节。详细写结论要点与数字流水账，例如发送冷启动 389-409ms、"
            "gate 放行 120s→14.6s 演进史、MRM 池保活成本与已证伪归因清单全录，"
            "还有 2026-11-15 增补的冷热性能基线全表与验收判据族谱。\n",
            encoding="utf-8",
        )
        self.write_note(
            "good-note",
            """---
name: good-note
description: 索引条目测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        self.write_note(
            "fat-entry",
            """---
name: fat-entry
description: 索引超长条目测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        # 单文件模式：--file 指向 _index.md（always_on 的调用形态）
        rc, out = self.run_cli(
            "--check", "--mode", "deep", "--strict-layout", "--file", "_index.md"
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("超 200 字节", out)
        self.assertIn("fat-entry", out)

        # 全库模式同样触发
        rc_full, out_full = self.run_cli("--check", "--mode", "deep", "--strict-layout")
        self.assertEqual(rc_full, 1, out_full)
        self.assertIn("fat-entry", out_full)

        # 不带 --strict-layout：不阻断（与 misplaced_files 同为 strict 档）。
        # 断链会让 deep 本身 FAIL，所以这里校验"不因条目超长而 FAIL"：
        # 用 --audit 收 rc=0 的报告，确认超长报告只在 strict 档出现。
        rc_audit, out_audit = self.run_cli("--audit", "--mode", "deep")
        self.assertEqual(rc_audit, 0, out_audit)
        self.assertNotIn("超 200 字节", out_audit)

    def test_index_long_entry_reports_file_line_numbers(self):
        # 报告行号必须是文件行号（含 frontmatter 5 行偏移），不是 body 行号：
        # 照报告去文件里找条目，错 5 行会把合规行改坏。
        (self.root / "_index.md").write_text(
            "---\ntitle: _index\n---\n"
            "\n# Index\n\n"
            "- [[good-note]] — 有效笔记\n"
            "- [[fat-entry]] — " + "汉" * 100 + "\n",
            encoding="utf-8",
        )
        rc, out = self.run_cli("--check", "--mode", "deep", "--strict-layout", "--file", "_index.md")
        self.assertEqual(rc, 1, out)
        # fat-entry 在文件第 8 行（1-5 frontmatter、6 空行、7 标题区、8 条目）
        self.assertIn("_index.md:8", out)
        self.assertNotIn("_index.md:3", out)  # body 行号会是 3，必须不再出现

    def test_index_entry_check_ignores_non_entry_lines(self):
        # 章节引言不是条目（哪怕含真链接），行内代码里的字面 [[slug]] 示例
        # 也不算；指向真笔记的 60 汉字条目（180 字节）安全通过。
        # good-note 笔记必须真实存在，否则 deep 模式会把索引里的
        # [[good-note]] 判为断链，PASS 断言就永远到不了。
        self.write_note(
            "good-note",
            """---
name: good-note
description: 非条目行排除测试
metadata:
  source_document: 2026-11-27-demo.txt
  source_quote: "engine.group-wire 包的是 send_batch"
  valid_from: 2026-11-27
  confidence: high
---
正文。
""",
        )
        (self.root / "_index.md").write_text(
            "# Index\n\n"
            "引言见 [[good-note]] 与 `[[literal-example]]` 示例。\n\n"
            "- [[good-note]] — " + "汉" * 60 + "\n",
            encoding="utf-8",
        )
        rc, out = self.run_cli("--check", "--mode", "deep", "--strict-layout", "--file", "_index.md")
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)
        self.assertNotIn("超 200 字节", out)

    def test_index_entry_boundary_200_bytes_exact(self):
        # 恰好 200 字节的条目必须 PASS（> 200 才 FAIL）。
        # prefix "[[good-note]] — " = 18 字节（中文破折号 3 字节），
        # 汉字 ×60 = 180 字节 → filler 2 字节 ASCII 凑整 200。
        desc = "汉" * 60
        prefix = "[[good-note]] — "
        base = len(prefix.encode()) + len(desc.encode())  # 18 + 180 = 198
        filler = "y" * (200 - base)
        (self.root / "_index.md").write_text(
            f"# Index\n- {prefix}{desc}{filler}\n", encoding="utf-8"
        )
        note = validate.load_note(self.root / "_index.md", self.root)
        hits = validate.check_index_entry_lengths(note)
        self.assertEqual(hits, [])
        # 再加 1 字节 → 超线
        filler2 = "y" * (201 - base)
        (self.root / "_index.md").write_text(
            f"# Index\n- {prefix}{desc}{filler2}\n", encoding="utf-8"
        )
        note2 = validate.load_note(self.root / "_index.md", self.root)
        hits2 = validate.check_index_entry_lengths(note2)
        self.assertEqual(len(hits2), 1)
        self.assertEqual(hits2[0][2], 201)

    def test_o3_symlink_invocation_imports_governance_and_resolves_root(self):
        # 通过 <kb>/.dream/validate.py symlink 调用 validate.py：
        # 1) 不传 --root 时能正确定位到 <kb>；
        # 2) 能通过真实脚本路径 import dream_governance，使 --strict-readd 真正生效。
        claim = "旧架构必须禁用增量缓存策略，因为弱网重连会引发队列乱序与重复消费。"
        tdir = self.root / ".dream" / "transcripts"
        (tdir / "2026-11-28-sym.txt").write_text(
            "[demo-1] user [trust=owner]\n"
            "帮我看看：\n"
            "<pasted_content>\n"
            f"{claim}\n"
            "</pasted_content>\n\n"
            "[demo-2] assistant [trust=assistant]\n"
            f"{claim}\n",
            encoding="utf-8",
        )
        (self.root / "_index.md").write_text(
            "# Index\n- [[old-cache]]\n- [[zombie-cache]]\n",
            encoding="utf-8",
        )
        self.write_note(
            "old-cache",
            f"""---
name: old-cache
status: superseded
description: 已废弃旧缓存结论
metadata:
  source_document: 2026-11-28-sym.txt
  source_quote: "{claim}"
  valid_from: 2026-11-28
  confidence: high
---
- {claim}
""",
        )
        self.write_note(
            "zombie-cache",
            f"""---
name: zombie-cache
status: current
description: 复述旧结论的僵尸笔记
metadata:
  source_document: 2026-11-28-sym.txt
  source_quote: "{claim}"
  valid_from: 2026-11-28
  confidence: high
---
- {claim}
""",
        )

        symlink_path = self.root / ".dream" / "validate.py"
        real_script = Path(validate.__file__).resolve()
        os.symlink(real_script, symlink_path)

        proc = subprocess.run(
            [sys.executable, str(symlink_path), "--check", "--mode", "deep", "--strict-readd"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[FAIL]", proc.stdout)
        self.assertIn("zombie-cache.md", proc.stdout)

    def test_c5_credential_gate_catches_new_patterns_and_url_tokens(self):
        # 动态拼接测试凭据避免源码触发静态密钥扫描
        samples = [
            ("sk-proj", "sk-proj-" + "abc_def1234567890_TAIL999"),
            ("gho", "gho_" + "A1B2C3D4E5F6G7H8I9J0K1L2"),
            ("google", "AIza" + "SyDaBcDeFgHiJkLmNoPqRsTuVwXyZ01234"),
            ("aws-sts", "ASIA" + "IOSFODNN7EXAMPLE"),
            ("db-uri", "postgres://admin:" + "s3cr3tPass@db.example.com:5432/app"),
            ("basic", "Authorization: Basic " + "dXNlcjpwYXNzMTIzNA=="),
            ("x-api-key", "X-API-Key: " + "secret_key_value_987654"),
            ("url-jwt", "https://example.com/s?token=" + "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"),
            ("url-b64", "https://example.com/s?token=" + "AbCd1234EfGh5678IjKl9012MnOp3456QrSt7890"),
        ]
        for label, payload in samples:
            p = self.write_note(
                "good-note",
                "---\nname: good-note\ndescription: c5\nmetadata:\n"
                "  source_document: 2026-11-27-demo.txt\n"
                '  source_quote: "engine.group-wire 包的是 send_batch"\n'
                "  valid_from: 2026-11-27\n  confidence: high\n---\n"
                f"leak: {payload}\n",
            )
            hits = validate.scan_credentials(validate.load_note(p, self.root))
            self.assertTrue(hits, f"C5 missed secret ({label}): {payload}")

        # 正常 URL 路径段仍放行（非 query 参数）
        clean_p = self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: clean url\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n"
            "see https://example.com/repos/OrgName/SomeLongRepoNameWithDigits1234567890\n",
        )
        self.assertEqual(validate.scan_credentials(validate.load_note(clean_p, self.root)), [])

    def test_c5_bare_tuomin_word_never_bypasses_quote_or_credential_checks(self):
        # 1) 仅含裸 "脱敏" 的编造 source_quote 不得绕过原文核验
        self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: tuomin bypass\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "这是一句含脱敏字样的编造引文"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n正文。\n",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 1, out)
        self.assertIn("source_quote 未在源 transcript", out)

        # 2) source_quote 中同时含裸 "脱敏" 与真实 sk- 密钥 -> 不得绕过凭证扫描
        fake_sk = "sk-proj-" + "abc_def1234567890_LEAK"
        p = self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: tuomin cred\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            f'  source_quote: "需要脱敏处理 {fake_sk}"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n正文。\n",
        )
        self.assertTrue(validate.scan_credentials(validate.load_note(p, self.root)))

        # 3) 显式 [REDACTED:...] 标记仍合法跳过
        p_ok = self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: explicit redacted\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "token=[REDACTED:SK_KEY]"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n正文。\n",
        )
        rc_ok, out_ok = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertEqual(validate.scan_credentials(validate.load_note(p_ok, self.root)), [])

    def test_benign_hex_module_id_and_digest_exempt_unless_secret_context(self):
        h40 = "576202a1b2c3d4e5f60718293a4b5c6d7e8f5247"
        h64 = h40 + "0123456789abcdef01234567"
        ok_p = self.write_note(
            "hex-benign",
            "---\nname: hex-benign\ndescription: benign hex hashes\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n  source_quote: \"ok\"\n"
            "  valid_from: 2026-12-03\n  confidence: high\n---\n"
            f"- Module ID: `{h40}`\n"
            f"- `moduleManager.getModuleByName(\"{h40}\")`\n"
            f"- Mach-O cdhash: `{h40}` / checksum `{h64}`\n",
        )
        self.assertEqual(validate.scan_credentials(validate.load_note(ok_p, self.root)), [])

        # Same 40-hex on a line containing secret/token keyword must still be flagged!
        bad_p = self.write_note(
            "hex-secret-ctx",
            "---\nname: hex-secret-ctx\ndescription: secret hex\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n  source_quote: \"ok\"\n"
            "  valid_from: 2026-12-03\n  confidence: high\n---\n"
            f"- auth token for module id: {h40}\n",
        )
        self.assertTrue(validate.scan_credentials(validate.load_note(bad_p, self.root)))

    def test_h7_wikilink_traversal_rejected_and_subdir_index_validated(self):
        # 1) 越界链接 [[../../outside-secret]] 不得解析到库外文件
        with tempfile.TemporaryDirectory() as outer:
            outer_root = Path(outer)
            kb = outer_root / "kb"
            (kb / "projects").mkdir(parents=True)
            (kb / ".dream" / "transcripts").mkdir(parents=True)
            (kb / ".dream" / "transcripts" / "2026-11-27-demo.txt").write_text(
                "engine.group-wire 包的是 send_batch\n", encoding="utf-8"
            )
            (outer_root / "outside-secret.md").write_text("TOP SECRET\n", encoding="utf-8")
            (kb / "_index.md").write_text("# Index\n- [[note-a]]\n", encoding="utf-8")
            note_a = kb / "projects" / "note-a.md"
            note_a.write_text(
                "---\nname: note-a\ndescription: h7\nmetadata:\n"
                "  source_document: 2026-11-27-demo.txt\n"
                '  source_quote: "engine.group-wire 包的是 send_batch"\n'
                "  valid_from: 2026-11-27\n  confidence: high\n---\n"
                "See [[../../outside-secret]]\n",
                encoding="utf-8",
            )
            lib = validate.LibraryIndex(validate.collect_markdown(kb), kb)
            self.assertIsNone(lib.resolve("../../outside-secret", note_a))
            self.assertIsNone(lib._existing(outer_root / "outside-secret.md"))
            rep = validate.validate_batch(kb, mode="deep")
            self.assertTrue(any(t == "../../outside-secret" for _, t in rep.broken_links))

        # 2) 子目录 projects/app/_index.md 不得被当作根 _index.md 跳过字段与凭证校验
        sub_dir = self.root / "projects" / "app"
        sub_dir.mkdir(parents=True, exist_ok=True)
        fake_sk = "sk-" + "1234567890abcdef123456"
        (sub_dir / "_index.md").write_text(f"# Missing frontmatter\nsecret={fake_sk}\n", encoding="utf-8")
        rc, out = self.run_cli("--check", "--mode", "deep", "--file", "projects/app/_index.md")
        self.assertEqual(rc, 1, out)
        self.assertIn("缺字段或字段非法", out)
        self.assertIn("疑似凭证", out)

    def test_m9_inline_backtick_length_not_stripped_and_info_fence_not_closing(self):
        # 1) 行内反引号包裹的超长文本不得绕过 200 字节上限
        self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: m9\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n"
            "```python\n[[ignored-1]]\n```python\n[[ignored-2]]\n```\n[[good-note]]\n",
        )
        note = validate.load_note(self.root / "projects" / "good-note.md", self.root)
        self.assertEqual(list(validate.iter_body_links(note)), ["good-note"])

        (self.root / "_index.md").write_text(
            "# Index\n- [[good-note]] — `" + "x" * 210 + "`\n",
            encoding="utf-8",
        )
        rc, out = self.run_cli("--check", "--mode", "deep", "--strict-layout", "--file", "_index.md")
        self.assertEqual(rc, 1, out)
        self.assertIn("超 200 字节", out)

    def test_m11_gzip_transcript_quote_verification(self):
        import gzip

        gz_path = self.root / ".dream" / "transcripts" / "2026-12-01-archive.txt.gz"
        with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
            fh.write("User: 排查重试\nAssistant: 指数退避必须加满抖动避免惊群效应。\n")

        self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: m11\nmetadata:\n"
            "  source_document: 2026-12-01-archive.txt.gz\n"
            '  source_quote: "指数退避必须加满抖动避免惊群效应"\n'
            "  valid_from: 2026-12-01\n  confidence: high\n---\n正文。\n",
        )
        rc, out = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc, 0, out)

        self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: m11 bad\nmetadata:\n"
            "  source_document: 2026-12-01-archive.txt.gz\n"
            '  source_quote: "这是一句不在压缩归档里的编造引文"\n'
            "  valid_from: 2026-12-01\n  confidence: high\n---\n正文。\n",
        )
        rc_bad, out_bad = self.run_cli("--check", "--mode", "deep")
        self.assertEqual(rc_bad, 1, out_bad)
        self.assertIn("source_quote 未在源 transcript", out_bad)

    def test_batch_files_cli_and_validate_batch_api(self):
        self.write_note(
            "good-note",
            "---\nname: good-note\ndescription: batch ok\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n正文。\n",
        )
        self.write_note(
            "bad-note",
            "---\nname: bad-note\ndescription: batch bad\nmetadata:\n"
            "  source_document: 2026-11-27-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-11-27\n  confidence: high\n---\n断链 [[missing-one]]\n",
        )
        (self.root / "_index.md").write_text(
            "# Index\n- [[good-note]] — 正常\n- [[bad-note]] — " + "汉" * 80 + "\n",
            encoding="utf-8",
        )
        rc_ok, out_ok = self.run_cli("--check", "--mode", "deep", "--files", "projects/good-note.md")
        self.assertEqual(rc_ok, 0, out_ok)

        rc_batch, out_batch = self.run_cli(
            "--check", "--mode", "deep", "--strict-layout",
            "--files", "projects/good-note.md", "projects/bad-note.md", "_index.md",
        )
        self.assertEqual(rc_batch, 1, out_batch)
        self.assertIn("批量 3 个文件", out_batch)
        self.assertIn("missing-one", out_batch)
        self.assertIn("超 200 字节", out_batch)

        rep = validate.validate_batch(
            self.root, files=["projects/good-note.md", "projects/bad-note.md"], mode="deep"
        )
        self.assertEqual(len(rep.living), 2)
        self.assertTrue(rep.has_fail())
        self.assertIn("projects/bad-note.md", rep.fail_files())
        self.assertNotIn("projects/good-note.md", rep.fail_files())

    def test_mentions_stale_syntheses_and_okf_trust_checks(self) -> None:
        import json

        (self.root / ".dream" / "transcripts" / "2026-12-01-demo.txt").write_text(
            "engine.group-wire 包的是 send_batch\n", encoding="utf-8"
        )
        # Dependency note updated recently (2026-12-01)
        self.write_note(
            "alpha-gateway",
            "---\nname: alpha-gateway\ndescription: Gateway config\nmetadata:\n"
            "  type: pitfall\n  aliases: AlphaProxy\n  source_document: 2026-12-01-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-12-01\n  confidence: high\n---\nGateway body.\n",
        )
        # Synthesis decision note older than dependency by >7 days + unlinked mention + stale verified_at + bad stale_after
        self.write_note(
            "arch-overview",
            "---\nname: arch-overview\ndescription: Overview\nmetadata:\n"
            "  type: decision\n  source_document: 2026-12-01-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-11-10\n  verified_at: 2026-11-01\n  stale_after: next-month\n"
            "  confidence: high\n---\n"
            "依赖 [[alpha-gateway]] 的整体设计。\n"
            "另外正文里提到了 beta-router 但没加链接。\n"
            "```\n# 代码块里的 beta-router 不应被报\n```\n"
            "行内代码 `beta-router` 也不应被报。\n",
        )
        self.write_note(
            "beta-router",
            "---\nname: beta-router\ndescription: Router\nmetadata:\n"
            "  type: baseline\n  source_document: 2026-12-01-demo.txt\n"
            '  source_quote: "engine.group-wire 包的是 send_batch"\n'
            "  valid_from: 2026-12-01\n  confidence: high\n---\nRouter mentions AlphaProxy in prose.\n",
        )
        (self.root / "_index.md").write_text(
            "# Index\n- [[alpha-gateway]] — gw\n- [[arch-overview]] — arch\n- [[beta-router]] — router\n",
            encoding="utf-8",
        )
        # Default --check (without --strict-drift) passes, drift is advisory
        rc, out = self.run_cli("--check", "--mode", "deep", "--mentions", "--json")
        self.assertEqual(rc, 0, out)
        data = json.loads(out)
        self.assertEqual(data["counts"]["stale_syntheses"], 1)
        self.assertEqual(data["stale_syntheses"][0]["rel"], "projects/arch-overview.md")
        self.assertEqual(data["stale_syntheses"][0]["dep_rel"], "projects/alpha-gateway.md")
        self.assertEqual(data["counts"]["stale_verifications"], 1)
        self.assertEqual(data["counts"]["stale_after_hits"], 1)
        self.assertEqual(data["stale_after_hits"][0]["reason"], "invalid-date-fail-closed")
        # Mentions found in prose (arch-overview -> beta-router, beta-router -> alpha-gateway via alias), ignoring code blocks/inline code
        mention_pairs = {(m["rel"], m["target_slug"]) for m in data["unlinked_mentions"]}
        self.assertIn(("projects/arch-overview.md", "beta-router"), mention_pairs)
        self.assertIn(("projects/beta-router.md", "alpha-gateway"), mention_pairs)
        self.assertEqual(len([m for m in data["unlinked_mentions"] if m["rel"] == "projects/arch-overview.md"]), 1)

        # With --strict-drift, stale synthesis fails the check
        rc_strict, out_strict = self.run_cli("--check", "--mode", "deep", "--strict-drift")
        self.assertEqual(rc_strict, 1, out_strict)
        self.assertIn("综合笔记漂移", out_strict)

    def test_step_a_superseded_skips_stale_and_source_quote_redaction_hyphen(self) -> None:
        import json

        (self.root / ".dream" / "transcripts" / "2026-12-01-demo.txt").write_text("demo log\n", encoding="utf-8")
        self.write_note(
            "dep-new",
            "---\nname: dep-new\ndescription: New\nmetadata:\n  type: decision\n"
            '  source-document: 2026-12-01-demo.txt\n  source-quote: "demo log"\n'
            "  valid-from: 2026-12-05\n  confidence: high\n---\nNew note.\n",
        )
        self.write_note(
            "old-synth",
            "---\nname: old-synth\ndescription: Superseded synth\nmetadata:\n  type: decision\n"
            "  status: superseded\n  superseded-by: [[dep-new]]\n"
            '  source-document: 2026-12-01-demo.txt\n  source-quote: "demo log"\n'
            "  valid-from: 2026-11-01\n  verified-at: 2026-11-01\n  stale-after: 2026-11-02\n"
            "  confidence: high\n---\n旧方案依赖 [[dep-new]]。\n",
        )
        (self.root / "_index.md").write_text("# Index\n- [[dep-new]] — new\n", encoding="utf-8")
        rc, out = self.run_cli("--check", "--mode", "deep", "--json")
        self.assertEqual(rc, 0, out)
        data = json.loads(out)
        self.assertEqual(data["counts"]["stale_syntheses"], 0)
        self.assertEqual(data["counts"]["stale_verifications"], 0)
        self.assertEqual(data["counts"]["stale_after_hits"], 0)

        fm = 'name: n\nmetadata:\n  source-quote: "token [REDACTED:ghp]"\n  confidence: high'
        self.assertEqual(validate.redacted_frontmatter_lines(fm), {2})


if __name__ == "__main__":
    unittest.main()
