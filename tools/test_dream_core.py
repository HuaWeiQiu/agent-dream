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


class AlmaSourceGateTestCase(unittest.TestCase):
    """验证 alma 作为 export_sessions.py 一等源接入 dream_gate.sh（过滤/脱敏/trust 边界/默认启用）。"""

    def test_alma_threads_filtered_redacted_and_exported_first_class(self) -> None:
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            (kb / ".dream" / "transcripts").mkdir(parents=True)
            (kb / ".dream" / "state.json").write_text(
                _json.dumps({"last_run": "2026-01-01T00:00:00+00:00"}), encoding="utf-8"
            )
            (kb / ".dream" / "pending.json").write_text("[]", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            threads = [
                {"id": "t-new", "title": "Fix cache bug", "updatedAt": "2026-06-01T00:00:00Z"},
                {"id": "t-old", "title": "Old thread", "updatedAt": "2025-01-01T00:00:00Z"},
                {"id": "t-heartbeat", "title": "Routine check", "updatedAt": "2026-06-01T00:00:00Z"},
                {"id": "t-hb-title", "title": "💓 Heartbeat", "updatedAt": "2026-06-01T00:00:00Z"},
            ]
            # 拼接假 token 避免源码出现真实密钥前缀触发脱敏扫描
            fake_pat = "github_pat_" + "A1B2C3D4E5F6G7H8I9J0K1L2"
            msgs_payload = {
                "messages": [
                    {
                        "id": "m1",
                        "createdAt": "2026-06-01T00:00:00Z",
                        "message": {
                            "role": "user",
                            "parts": [
                                {
                                    "type": "text",
                                    "text": "Please inspect why the worker timed out after deploying the retry queue fix, "
                                    + "and make sure we verify the cache invalidation path carefully. " * 3,
                                }
                            ],
                        },
                    },
                    {
                        "id": "m2",
                        "createdAt": "2026-06-01T00:01:00Z",
                        "message": {
                            "role": "assistant",
                            "parts": [
                                {"type": "reasoning", "text": "internal chain of thought should be skipped"},
                                {
                                    "type": "tool-Bash",
                                    "input": {"command": "env | grep TOKEN"},
                                    "output": f"TOKEN={fake_pat}\nstatus=ok",
                                },
                                {
                                    "type": "text",
                                    "text": "Root cause confirmed: the worker retry loop lacked jitter and exhausted pool slots. "
                                    + "Added exponential backoff with full jitter and verified under load. " * 3,
                                },
                            ],
                        },
                    },
                ],
                "hasMore": False,
            }
            fake = bin_dir / "alma"
            fake.write_text(
                "#!/usr/bin/env python3\nimport sys, json\n"
                f"THREADS = {_json.dumps(threads)!r}\n"
                f"MSGS = {_json.dumps(msgs_payload)!r}\n"
                "a = sys.argv[1:]\n"
                "if a[:2] == ['threads', '--json']:\n    print(THREADS)\n"
                "elif a[:2] == ['thread', 'messages']:\n    print(MSGS)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            env = dict(os.environ)
            env.update(
                {
                    "HOME": str(root),
                    "KB_DIR": str(kb),
                    "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                    "DREAM_SOURCES": "alma",
                    "MIN_HOURS": "0",
                    "MIN_IDLE_MINUTES": "0",
                    "MAX_LOOKBACK_DAYS": "0",
                    "HEARTBEAT_THREAD": "t-heartbeat",
                }
            )
            r = subprocess.run(
                ["/bin/bash", str(TOOLS / "dream_gate.sh"), "export"],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("exported [alma]", r.stdout, r.stdout + r.stderr)
            exported = list((kb / ".dream" / "transcripts").glob("*-alma-t-new*.txt"))
            self.assertEqual(len(exported), 1, list((kb / ".dream" / "transcripts").iterdir()))
            txt = exported[0].read_text(encoding="utf-8")
            self.assertIn("[REDACTED:GH_PAT]", txt)
            self.assertNotIn(fake_pat, txt)
            self.assertIn("tool_result [trust=tool]", txt)
            self.assertNotIn("internal chain of thought", txt)
            pending = _json.loads((kb / ".dream" / "pending.json").read_text(encoding="utf-8"))
            self.assertEqual(pending, [exported[0].name])

    def test_alma_is_in_default_sources(self) -> None:
        self.assertIn("alma", dream_config.DEFAULTS["DREAM_SOURCES"].split(","))


class DreamLedgerTestCase(unittest.TestCase):
    def test_write_status_preserves_last_success_and_breaker_semantics(self) -> None:
        import json as _json
        import dream_ledger

        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "last-auto-run.json"
            opened = dream_ledger.write_status(
                sp,
                "success",
                "ok 2 files",
                extra={"run_id": "2026-12-03-010000", "analyzed_ok": 2, "duration_sec": 42},
                max_failures=2,
                now_iso="2026-12-03T01:00:00+08:00",
            )
            self.assertFalse(opened)
            st1 = _json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(st1["last_success"]["run_id"], "2026-12-03-010000")
            self.assertEqual(st1["last_success"]["duration_sec"], 42)

            # idle_interval 不得覆盖 last_success，也不改变连续失败计数
            dream_ledger.write_status(
                sp, "idle_interval", "hours_since=2 < min=20", max_failures=2, now_iso="2026-12-03T03:30:00+08:00"
            )
            st2 = _json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(st2["status"], "idle_interval")
            self.assertEqual(st2["last_success"]["run_id"], "2026-12-03-010000")

            # 连续失败达到阈值触发熔断，但 last_success 依旧保留
            self.assertFalse(dream_ledger.write_status(sp, "analyzer_failed", "err1", max_failures=2))
            self.assertTrue(dream_ledger.write_status(sp, "model_unavailable", "err2", max_failures=2))
            st3 = _json.loads(sp.read_text(encoding="utf-8"))
            self.assertTrue(st3["circuit_open"])
            self.assertEqual(st3["consecutive_failures"], 2)
            self.assertEqual(st3["last_success"]["run_id"], "2026-12-03-010000")

            # breaker_reset 清零熔断，保留 last_success
            dream_ledger.write_status(sp, "breaker_reset", "manual reset", max_failures=2)
            st4 = _json.loads(sp.read_text(encoding="utf-8"))
            self.assertFalse(st4["circuit_open"])
            self.assertEqual(st4["consecutive_failures"], 0)
            self.assertEqual(st4["last_success"]["run_id"], "2026-12-03-010000")

    def test_append_read_runs_rolling_cap_and_usage_aggregation(self) -> None:
        import json as _json
        import dream_ledger

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            for idx in range(5):
                dream_ledger.append_run(kb, {"run_id": f"r{idx}", "status": "success"}, max_entries=3)
            # 掺入一行损坏 JSON，read_runs 应容错跳过
            ledger = kb / ".dream" / "runs.jsonl"
            ledger.write_text(ledger.read_text(encoding="utf-8") + "{corrupt\n", encoding="utf-8")
            runs = dream_ledger.read_runs(kb, limit=10)
            self.assertEqual([r["run_id"] for r in runs], ["r4", "r3", "r2"])

            u1 = kb / "u1.json"
            u2 = kb / "u2.json"
            u1.write_text(_json.dumps({"prompt_tokens": 100, "completion_tokens": 20, "turns": 2, "cost_usd": 0.01}), encoding="utf-8")
            u2.write_text(_json.dumps({"prompt_tokens": 300, "completion_tokens": 50, "turns": 4, "cost_usd": 0.025}), encoding="utf-8")
            agg = dream_ledger.aggregate_usage_files([u1, u2, kb / "missing.json"])
            self.assertEqual(agg["prompt_tokens"], 400)
            self.assertEqual(agg["completion_tokens"], 70)
            self.assertEqual(agg["total_tokens"], 470)
            self.assertEqual(agg["turns"], 6)
            self.assertEqual(agg["calls"], 2)
            self.assertAlmostEqual(agg["cost_usd"], 0.035, places=6)

            # 非数字 --max-failures 回退到 5，不静默丢弃状态写入
            sp2 = Path(tmp) / "status-fallback.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = dream_ledger.main([
                    "write-status",
                    "--status-file", str(sp2),
                    "--status", "analyzer_failed",
                    "--message", "err",
                    "--max-failures", "not-a-number",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(_json.loads(sp2.read_text(encoding="utf-8"))["consecutive_failures"], 1)


if __name__ == "__main__":
    unittest.main()
