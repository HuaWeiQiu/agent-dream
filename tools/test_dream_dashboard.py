"""dream_dashboard 的回归：write_config 白名单/注入防护/嵌套替换；collect() 只读。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dream_dashboard as dd  # noqa: E402


class WriteConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        kb = Path(self.tmp.name)
        (kb / ".dream").mkdir()
        (kb / "_index.md").write_text("# idx\n", encoding="utf-8")
        (kb / ".dream" / "always-on.env").write_text(
            ': "${DREAM_RUNNER:=claude}"\n'
            ': "${ANALYZER_RUNNER:=${DREAM_RUNNER}}"\n'
            ': "${ANALYZER_MODEL:=glm-5.3-flash}"\n'
            ': "${ORGANIZER_MODEL:=glm-5.3}"\n'
            ': "${ANALYZER_CONCURRENCY:=2}"\n',
            encoding="utf-8",
        )
        self.kb = kb
        self.env = kb / ".dream" / "always-on.env"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _vals(self) -> dict:
        return {m.group(1): m.group(2) for m in __import__("re").finditer(r':=([^}]*)\}"', self.env.read_text(encoding="utf-8"))} if False else dd._distill_config(self.kb)

    def test_replaces_plain_and_nested_values_in_place(self) -> None:
        r = dd.write_config(self.kb, {"ORGANIZER_RUNNER": "http", "ORGANIZER_MODEL": "auto/glm-5.3", "ANALYZER_CONCURRENCY": "3"})
        self.assertEqual(sorted(r["changed"]), ["ANALYZER_CONCURRENCY", "ORGANIZER_MODEL", "ORGANIZER_RUNNER"])
        self.assertEqual(r["skipped"], [])
        text = self.env.read_text(encoding="utf-8")
        # 嵌套行被原地替换而不是追加第二行
        self.assertEqual(text.count(': "${ORGANIZER_RUNNER:='), 1)
        self.assertIn(': "${ORGANIZER_RUNNER:=http}"', text)
        self.assertIn(': "${ORGANIZER_MODEL:=auto/glm-5.3}"', text)
        self.assertIn(': "${ANALYZER_CONCURRENCY:=3}"', text)
        # 备份存在
        self.assertTrue(Path(r["backup"]).is_file())

    def test_rejects_injection_non_whitelist_and_analyzer_http(self) -> None:
        r = dd.write_config(
            self.kb,
            {
                "ANALYZER_RUNNER": "http",            # analyzer 不能 http
                "ANALYZER_MODEL": 'x"$(rm -rf /)',   # 注入
                "KB_DIR": "/tmp",                    # 非白名单
                "ORGANIZER_RUNNER": " nonsense",     # 非法 runner
            },
        )
        self.assertEqual(r["changed"], [])
        self.assertEqual(sorted(r["skipped"]), ["ANALYZER_MODEL", "ANALYZER_RUNNER", "KB_DIR", "ORGANIZER_RUNNER"])
        # env 未被改动（没有 changed 也会写回原文——这里只验证没有注入内容）
        text = self.env.read_text(encoding="utf-8")
        self.assertNotIn("rm -rf", text)
        self.assertNotIn("KB_DIR", text)

    def test_appends_when_key_missing(self) -> None:
        r = dd.write_config(self.kb, {"MIN_HOURS": "24"})
        self.assertEqual(r["changed"], ["MIN_HOURS"])
        self.assertIn(': "${MIN_HOURS:=24}"', self.env.read_text(encoding="utf-8"))

    def test_collect_is_readonly(self) -> None:
        before = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        snap = dd.collect(self.kb)
        after = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        self.assertEqual(before, after)
        self.assertEqual(snap["config"]["default_runner"], "claude")
        self.assertEqual(snap["config"]["analyzer"]["model"], "glm-5.3-flash")
        self.assertEqual(snap["health"]["light"], "gray")  # 无 last-auto-run


if __name__ == "__main__":
    unittest.main()
