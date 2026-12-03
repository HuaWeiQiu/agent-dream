#!/usr/bin/env python3
"""单一真源一致性测试：dream_config（默认值/KB 路径）、dream_sim（SIM 待闭环判定）、
dream_yaml（frontmatter 解析器被 validate / governance 原样再导出，而非各持副本）。"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import dream_config  # noqa: E402
import dream_sim  # noqa: E402
import dream_yaml  # noqa: E402


class SingleSourceParserTestCase(unittest.TestCase):
    def test_validate_and_governance_reexport_the_same_function_objects(self) -> None:
        import dream_governance as gov
        import validate

        for name in ("parse_frontmatter", "split_frontmatter", "_starts_unclosed_quote", "_closes_quote",
                     "_unwrap_outer_quoted_line", "_split_inline_metadata", "_line_indent"):
            self.assertIs(getattr(validate, name), getattr(dream_yaml, name), name)
            self.assertIs(getattr(gov, name), getattr(dream_yaml, name), name)
        self.assertIs(validate.clean_scalar, dream_yaml.clean_scalar)
        self.assertIs(gov._clean_scalar, dream_yaml.clean_scalar)
        self.assertIs(gov._norm_key, dream_yaml.norm_key)
        self.assertIs(gov._is_block_scalar, dream_yaml.is_block_scalar)
        self.assertIs(gov._is_empty_value, dream_yaml.is_empty_value)

    def test_no_local_parser_definitions_left_behind(self) -> None:
        for mod in ("validate.py", "dream_governance.py"):
            src = (TOOLS / mod).read_text(encoding="utf-8")
            for fn in ("def parse_frontmatter", "def split_frontmatter", "def _closes_quote", "def clean_scalar",
                       "def _clean_scalar", "def _split_inline_metadata", "def _unwrap_outer_quoted_line"):
                self.assertNotIn(fn, src, f"{mod} re-grew a private copy: {fn}")


class DreamConfigTestCase(unittest.TestCase):
    def test_resolve_kb_dir_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(dream_config.resolve_kb_dir({"KB_DIR": "~/x"}, home), Path("~/x").expanduser())
            # 两者都不存在 -> ~/knowledge
            self.assertEqual(dream_config.resolve_kb_dir({}, home), home / "knowledge")
            # 只有旧 Alma 布局 -> 回退到旧布局
            (home / "Documents" / "Alma" / "knowledge").mkdir(parents=True)
            self.assertEqual(dream_config.resolve_kb_dir({}, home), home / "Documents" / "Alma" / "knowledge")
            # ~/knowledge 存在时优先
            (home / "knowledge").mkdir()
            self.assertEqual(dream_config.resolve_kb_dir({"KB_DIR": "  "}, home), home / "knowledge")

    def test_shell_defaults_are_safe_and_fill_only_unset_vars(self) -> None:
        out = dream_config.shell_defaults()
        for key, val in dream_config.DEFAULTS.items():
            self.assertIn(f': "${{{key}:={val}}}"', out)
        script = 'set -euo pipefail; MAX_SESSIONS=9; eval "$1"; echo "$MAX_SESSIONS $MAX_EST_TOKENS $MAX_BYTES"'
        r = subprocess.run(["/bin/bash", "-c", script, "_", out], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            r.stdout.split(),
            ["9", dream_config.DEFAULTS["MAX_EST_TOKENS"], dream_config.DEFAULTS["MAX_BYTES"]],
        )

    def test_export_sessions_and_bootstrap_template_follow_dream_config(self) -> None:
        import export_sessions as es

        self.assertEqual(es.DEFAULT_MAX_SESSIONS, dream_config.default_int("MAX_SESSIONS"))
        self.assertEqual(es.DEFAULT_MAX_EST_TOKENS, dream_config.default_int("MAX_EST_TOKENS"))
        self.assertEqual(es.DEFAULT_MAX_BYTES, dream_config.default_int("MAX_BYTES"))
        self.assertEqual(es.DEFAULT_MAX_SINGLE_SESSION_TOKENS, dream_config.default_int("MAX_SINGLE_SESSION_TOKENS"))
        boot = (TOOLS / "bootstrap.sh").read_text(encoding="utf-8")
        for key in ("MAX_SESSIONS", "MAX_EST_TOKENS", "MAX_SINGLE_SESSION_TOKENS", "MAX_BYTES",
                    "MIN_HOURS", "MIN_IDLE_MINUTES", "MAX_LOOKBACK_DAYS"):
            self.assertIn(f': "${{{key}:={dream_config.DEFAULTS[key]}}}"', boot, key)

    def test_shell_scripts_no_longer_hardcode_drifting_defaults(self) -> None:
        for sh in ("dream_gate.sh", "dream_always_on.sh"):
            src = (TOOLS / sh).read_text(encoding="utf-8")
            for key in ("MAX_SESSIONS", "MAX_EST_TOKENS", "MAX_BYTES", "MAX_SINGLE_SESSION_TOKENS"):
                self.assertNotIn(f'{key}="${{{key}:-', src, f"{sh} hardcodes {key}")
            self.assertNotIn("Documents/Alma/knowledge\" ]", src, f"{sh} re-implements KB_DIR fallback")
            self.assertIn("dream_load_env", src, f"{sh} must load env via dream_env.sh")

    def test_env_file_plain_assignment_cannot_override_explicit_caller_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "always-on.env"
            # 普通赋值（非 :=）会覆盖调用方显式传入的值——dream_load_env 必须恢复显式值
            env_file.write_text('MIN_HOURS=20\nMAX_SESSIONS=9\n: "${MAX_BYTES:=777}"\n', encoding="utf-8")
            script = (
                'set -euo pipefail; SCRIPT_DIR="$1"; source "$SCRIPT_DIR/dream_env.sh"; '
                'MIN_HOURS=0 MAX_EST_TOKENS="a b"; dream_load_env "$2"; '
                'printf "%s|%s|%s|%s|%s\\n" "$MIN_HOURS" "$MAX_SESSIONS" "$MAX_BYTES" "$MAX_EST_TOKENS" "$MIN_IDLE_MINUTES"'
            )
            r = subprocess.run(["/bin/bash", "-c", script, "_", str(TOOLS), str(env_file)],
                               capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
            # 显式 MIN_HOURS=0 / 含空格的值保留；env 普通赋值仅对未显式传入的 MAX_SESSIONS 生效；其余走默认
            self.assertEqual(r.stdout.strip(), f"0|9|777|a b|{dream_config.DEFAULTS['MIN_IDLE_MINUTES']}")


class DreamSimTestCase(unittest.TestCase):
    LEDGER = """# SIM

### SIM-2026-12-01-01: open accepted with placeholder
- **status**: `accepted` (2026-12-02 approved)
- **actual_outcome**: 已落地，待实测后回填

### SIM-2026-12-01-02: closed accepted
- **status**: accepted
- **actual_outcome**: 实测 3 次均通过，问题未再出现

### SIM-2026-12-01-03: proposed without outcome field
- **status**: `proposed`

### SIM-2026-12-01-04: rejected is never open
- **status**: `rejected`
- **actual_outcome**:

### SIM-2026-12-01-05: pending_review is not counted
- **status**: `pending_review`
- **actual_outcome**: (待人工采纳并验证后填写)

### SIM-2026-12-01-06: status_note must not hijack status; last outcome wins
- **status_note**: reviewer comment
- **status**: `accepted`
- **actual_outcome**: 待实测
- **actual_outcome**: 已实测 5 次通过

### SIM-2026-12-01-07: later status transition wins
- **status**: `proposed`
- **status**: `rejected`

### SIM-2026-12-01-08: status_note before real accepted status, no outcome
- **status_note**: x
- **status**: Accepted
"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = Path(self.tmp.name)
        (self.kb / "meta").mkdir()
        (self.kb / "meta" / "sim-proposals.md").write_text(self.LEDGER, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_open_rule(self) -> None:
        ids = [p["id"] for p in dream_sim.open_sim_proposals(self.kb)]
        self.assertEqual(ids, ["SIM-2026-12-01-01", "SIM-2026-12-01-03", "SIM-2026-12-01-08"])
        props = {p["id"]: p for p in dream_sim.parse_sim_proposals(self.kb)}
        self.assertEqual(props["SIM-2026-12-01-01"]["date"], "2026-12-02")
        self.assertEqual(props["SIM-2026-12-01-02"]["status"], "accepted")  # 无反引号也识别

    def test_all_three_callers_agree(self) -> None:
        import dream_brain_mcp as mcp
        import dream_dashboard as dash

        self.assertIs(mcp._parse_sim_proposals, dream_sim.parse_sim_proposals)
        self.assertIs(mcp._is_placeholder_outcome, dream_sim.is_placeholder_outcome)
        self.assertEqual(dash._sim_open(self.kb)["open_count"], 3)
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf_out), redirect_stderr(buf_err):
            rc = dream_sim.main(["--kb-dir", str(self.kb), "open-count", "--report"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf_out.getvalue().strip(), "3")
        self.assertIn("共 3 条", buf_err.getvalue())
        src = (TOOLS / "dream_always_on.sh").read_text(encoding="utf-8")
        self.assertIn("dream_sim.py", src)
        self.assertNotIn("PLACEHOLDER = re.compile", src)

    def test_missing_ledger_is_zero(self) -> None:
        empty = Path(self.tmp.name) / "nokb"
        empty.mkdir()
        self.assertEqual(dream_sim.open_sim_proposals(empty), [])


if __name__ == "__main__":
    unittest.main()
