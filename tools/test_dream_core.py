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
import dream_io  # noqa: E402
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
        src = (TOOLS / "dream_run.py").read_text(encoding="utf-8")
        self.assertIn("import dream_sim", src)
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


class DreamWave0FoundationTestCase(unittest.TestCase):
    """Wave-0 regression tests: M1, M2, C5, H8, M6, M9, file_lock, parse_env_file, atomic IO."""

    def test_m1_clean_scalar_and_column0_frontmatter_close(self) -> None:
        # Internal quotes must not be stripped (M1)
        self.assertEqual(dream_yaml.clean_scalar('"A" 与 "B"'), '"A" 与 "B"')
        self.assertEqual(dream_yaml.clean_scalar("'A' 与 'B'"), "'A' 与 'B'")
        self.assertEqual(dream_yaml.clean_scalar('"hello"'), "hello")
        self.assertEqual(dream_yaml.clean_scalar('"say \\"hi\\""'), 'say "hi"')
        self.assertEqual(dream_yaml.clean_scalar("'it''s ok'"), "it's ok")
        self.assertEqual(dream_yaml.clean_scalar("|"), "")

        # Indented `  ---` inside a block scalar must NOT close frontmatter (M1)
        doc = (
            "---\n"
            "name: demo-note\n"
            "description: |\n"
            "  first line\n"
            "  ---\n"
            "  after indented dashes\n"
            "metadata:\n"
            "  confidence: high\n"
            "---\n"
            "Body text here.\n"
        )
        fm, body = dream_yaml.split_frontmatter(doc)
        self.assertIsNotNone(fm)
        assert fm is not None
        self.assertIn("after indented dashes", fm)
        self.assertIn("confidence: high", fm)
        self.assertEqual(body.strip(), "Body text here.")
        fields, meta = dream_yaml.parse_frontmatter(fm)
        self.assertEqual(fields["name"], "demo-note")
        self.assertIn("after indented dashes", fields["description"])
        self.assertEqual(meta["confidence"], "high")

        # Column-0 `...` closes frontmatter
        fm2, body2 = dream_yaml.split_frontmatter("---\nname: x\n...\nhello\n")
        self.assertEqual(fm2, "name: x\n")
        self.assertEqual(body2, "hello\n")

    def test_dream_yaml_shared_kb_primitives(self) -> None:
        self.assertEqual(dream_yaml.normalize_slug("[[projects/demo|Demo#sec]]"), "projects/demo")
        self.assertEqual(dream_yaml.extract_refs("[[a]], [[b|B]], c"), ["a", "b", "c"])
        self.assertTrue(dream_yaml.is_stub_body("\n\nMOVED TO [[new-note]]\n"))
        self.assertFalse(dream_yaml.is_stub_body("# Title\nMOVED TO later\n"))
        self.assertEqual(dream_yaml.value_items("[a.txt, b.txt]"), ["a.txt", "b.txt"])
        self.assertTrue(dream_yaml.contains_filename("see foo.txt:10-20", "foo.txt"))
        self.assertFalse(dream_yaml.contains_filename("see foo.txt.bak", "foo.txt"))
        matched, bad = dream_yaml.resolve_source_documents(
            "2026-01-01-demo.txt, missing.txt",
            ["2026-01-01-demo.txt"],
        )
        self.assertEqual(matched, ["2026-01-01-demo.txt"])
        self.assertEqual(bad, ["missing.txt"])

    def test_m2_parse_iso_dt_python39_safe_z_and_naive(self) -> None:
        import datetime

        dt_z = dream_io.parse_iso_dt("2026-06-01T12:30:00Z")
        self.assertIsNotNone(dt_z)
        assert dt_z is not None
        self.assertEqual(dt_z.tzinfo, datetime.timezone.utc)

        dt_naive_local = dream_io.parse_iso_dt("2026-06-01T12:30:00", utc=False)
        self.assertIsNotNone(dt_naive_local)
        assert dt_naive_local is not None
        self.assertIsNotNone(dt_naive_local.tzinfo)
        # Aware comparison with Z datetime must never raise TypeError
        _ = dt_z - dt_naive_local

        dt_naive_utc = dream_io.parse_iso_dt("2026-06-01T12:30:00", utc=True)
        self.assertIsNotNone(dt_naive_utc)
        assert dt_naive_utc is not None
        self.assertEqual(dt_naive_utc.tzinfo, datetime.timezone.utc)
        self.assertEqual(dt_naive_utc, dt_z)

        self.assertIsNone(dream_io.parse_iso_dt(""))
        self.assertIsNone(dream_io.parse_iso_dt("not-a-date"))
        self.assertIsNone(dream_io.parse_iso_dt(None))

    def test_c5_redact_secrets_and_guarded_parity(self) -> None:
        # Build synthetic test tokens dynamically so source contains no raw secret prefixes
        sk_proj = "sk-proj-" + "abc_def1234567890_TAIL999"
        sk_ant = "sk-ant-" + "api03_xyz_1234567890abcd"
        sk_gen = "sk-" + "generic_1234567890abcd_end"
        aws_sts = "ASIA" + "IOSFODNN7EXAMPLE"
        aws_ak = "AKIA" + "IOSFODNN7EXAMPLE"
        db_uri = "postgres://admin:" + "s3cr3tPass@db.example.com:5432/app"
        redis_uri = "redis://:" + "redisSecret99@127.0.0.1:6379/0"
        basic_hdr = "Authorization: Basic " + "dXNlcjpwYXNzMTIzNA=="
        x_api = "X-API-Key: " + "secret_key_value_987654"
        gh_pat = "github_pat_" + "1111111111111111111111_222222"
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"

        samples = [
            (f"k1={sk_proj}", "[REDACTED:SK_KEY]", "TAIL999"),
            (f"k2={sk_ant}", "[REDACTED:SK_KEY]", "1234567890abcd"),
            (f"k3={sk_gen}", "[REDACTED:SK_KEY]", "1234567890abcd_end"),
            (f"sts={aws_sts}", "[REDACTED:AWS_KEY]", aws_sts),
            (f"ak={aws_ak}", "[REDACTED:AWS_KEY]", aws_ak),
            (f"dsn={db_uri}", "postgres://[REDACTED:URI_CRED]@db.example.com:5432/app", "s3cr3tPass"),
            (f"dsn={redis_uri}", "redis://[REDACTED:URI_CRED]@127.0.0.1:6379/0", "redisSecret99"),
            (basic_hdr, "[REDACTED:BASIC_AUTH]", "dXNlcjpwYXNzMTIzNA=="),
            (x_api, "[REDACTED:API_KEY]", "secret_key_value_987654"),
            (f"pat={gh_pat}", "[REDACTED:GH_PAT]", gh_pat),
            (f"jwt={jwt_tok}", "[REDACTED:JWT]", "eyJhbGciOiJIUzI1NiJ9"),
            (pem, "[REDACTED:PRIVATE_KEY]", "MIIEowIBAAKCAQEA"),
        ]

        def unguarded(text: str) -> str:
            out = text
            for pat, repl in dream_io.REDACT_PATTERNS:
                out = pat.sub(repl, out)
            return out

        for text, expected_sub, forbidden in samples:
            got = dream_io.redact_secrets(text)
            self.assertIn(expected_sub, got, text)
            self.assertNotIn(forbidden, got, text)
            # Byte-for-byte parity with unguarded loop
            self.assertEqual(got, unguarded(text), text)
            # Idempotency: second pass must not double-redact
            self.assertEqual(dream_io.redact_secrets(got), got, f"not idempotent: {got}")

        # Benign inputs must stay untouched
        for clean in (
            "risk-fingerprint-1234567890abcdef",
            "https://example.com:8080/api/v1/users",
            "Authorization: Bearer local-test-key",
            "basic implementation without header",
        ):
            self.assertEqual(dream_io.redact_secrets(clean), clean)
            self.assertEqual(dream_io.redact_secrets(clean), unguarded(clean))

    def test_h8_sqlite_ro_uri_handles_hash_query_percent(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            tricky = Path(tmp) / "kb#1?x%20dir"
            tricky.mkdir(parents=True)
            db = tricky / "brain.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('ok')")
            conn.commit()
            conn.close()

            uri = dream_io.sqlite_ro_uri(db)
            self.assertIn("%23", uri)
            self.assertTrue(uri.endswith("?mode=ro"))
            ro = sqlite3.connect(uri, uri=True)
            try:
                self.assertEqual(ro.execute("SELECT v FROM t").fetchone()[0], "ok")
            finally:
                ro.close()

    def test_m6_infer_project_path_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "projects" / "app").mkdir(parents=True)
            (kb / "projects" / "ai").mkdir(parents=True)

            # `app` must NOT match `/work/happy` or `/work/apple` or `-Users-me-happy`
            self.assertEqual(dream_io.infer_project_and_target("/work/happy", kb, {}), ("happy", "projects/happy/"))
            self.assertEqual(dream_io.infer_project_and_target("/work/apple", kb, {}), ("apple", "projects/apple/"))
            self.assertEqual(dream_io.infer_project_and_target("-Users-me-happy", kb, {}), ("happy", "projects/happy/"))
            # `ai` must NOT match `/work/maintenance`
            self.assertEqual(
                dream_io.infer_project_and_target("/work/maintenance", kb, {}),
                ("maintenance", "projects/maintenance/"),
            )
            # Exact segment matches MUST succeed
            self.assertEqual(dream_io.infer_project_and_target("/work/app", kb, {}), ("app", "projects/app/"))
            self.assertEqual(dream_io.infer_project_and_target("/work/app/src", kb, {}), ("app", "projects/app/"))
            self.assertEqual(dream_io.infer_project_and_target("-Users-me-app", kb, {}), ("app", "projects/app/"))

            # project_map boundary check: /work/app must NOT match /work/apple
            pmap = {"/work/app": "mapped-app"}
            self.assertEqual(
                dream_io.infer_project_and_target("/work/app/sub", kb, pmap),
                ("mapped-app", "projects/mapped-app/"),
            )
            self.assertEqual(
                dream_io.infer_project_and_target("/work/apple", kb, pmap),
                ("apple", "projects/apple/"),
            )

    def test_m9_iter_non_fence_lines_and_collect_md_files(self) -> None:
        body = (
            "line1\n"
            "```python\n"
            "inside1\n"
            "```python\n"
            "still_inside\n"
            "```\n"
            "line_after\n"
        )
        out = [ln for _, ln in dream_io.iter_non_fence_lines(body)]
        self.assertEqual(out, ["line1", "line_after"])

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "_index.md").write_text("# idx\n", encoding="utf-8")
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / "projects" / "demo" / "a.md").write_text("a\n", encoding="utf-8")
            (kb / ".dream").mkdir()
            (kb / ".dream" / "secret.md").write_text("s\n", encoding="utf-8")
            (kb / ".hidden.md").write_text("h\n", encoding="utf-8")

            with_idx = dream_io.collect_md_files(kb, include_index=True)
            self.assertEqual([p.name for p in with_idx], ["_index.md", "a.md"])
            no_idx = dream_io.collect_md_files(kb, include_index=False)
            self.assertEqual([p.name for p in no_idx], ["a.md"])

    def test_file_lock_and_atomic_write_mode(self) -> None:
        import stat
        import threading
        import dream_ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "always-on.env"
            dream_io.atomic_write_text(secret, "KEY=1\n", mode=0o600)
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

            # Concurrent locked appends to runs.jsonl must lose 0 entries
            errors: list = []

            def worker(idx: int) -> None:
                try:
                    for j in range(5):
                        dream_ledger.append_run(root, {"run_id": f"t{idx}-{j}", "status": "success"}, max_entries=100)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            runs = dream_ledger.read_runs(root, limit=100)
            self.assertEqual(len(runs), 20)

    def test_parse_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ef = Path(tmp) / "always-on.env"
            ef.write_text(
                "# header comment\n"
                ': "${DREAM_RUNNER:=http}"\n'
                ': "${ANALYZER_RUNNER:=${DREAM_RUNNER}}"\n'
                'MIN_HOURS=20 # inline comment\n'
                'ANALYZER_MODEL="glm-5 # keep"\n'
                "export MAX_SESSIONS='4' # trailing\n",
                encoding="utf-8",
            )
            vals = dream_config.parse_env_file(ef, env={})
            self.assertEqual(vals["DREAM_RUNNER"], "http")
            self.assertEqual(vals["ANALYZER_RUNNER"], "http")
            self.assertEqual(vals["MIN_HOURS"], "20")
            self.assertEqual(vals["ANALYZER_MODEL"], "glm-5 # keep")
            self.assertEqual(vals["MAX_SESSIONS"], "4")
            self.assertEqual(dream_config.parse_env_file(Path(tmp) / "missing.env"), {})

    def test_step_a_ledger_mark_done_failed_and_sim_negative_ledger_sanitization(self) -> None:
        import dream_ledger
        import dream_sim

        self.assertIn("mark_done_failed", dream_ledger.FAIL_STATUSES)
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "meta").mkdir(parents=True)
            (kb / "meta" / "sim-proposals.md").write_text(
                "---\nname: sim-proposals\ndescription: sim\n---\n\n"
                "### SIM-2026-12-06-01: Pipe Harness Check\n"
                "- **status**: `proposed`\n"
                "- **target_harness**: `skills/a|b`c/SKILL.md`\n"
                "- **problem_pattern**: Test pipe in target\n"
                "- **actual_outcome**: (待回填)\n",
                encoding="utf-8",
            )
            dream_sim.decide_sim_proposal(kb, "SIM-2026-12-06-01", status="rejected", lesson="bad|reason`check")
            txt = (kb / "meta" / "sim-proposals.md").read_text(encoding="utf-8")
            neg_section = txt.split(dream_sim.NEGATIVE_LEDGER_HEADING, 1)[1]
            # Unescaped pipes must be sanitized so table columns do not break
            row_line = [ln for ln in neg_section.splitlines() if "SIM-2026-12-06-01" in ln][0]
            self.assertNotIn("a|b", row_line)
            self.assertIn("skills/a", row_line)
            # Duplicate check still flags ID present ONLY in negative ledger table
            (kb / "meta" / "sim-proposals.md").write_text(
                "---\nname: sim-proposals\ndescription: sim\n---\n\n"
                f"{dream_sim.NEGATIVE_LEDGER_HEADING}\n"
                "- [2026-12-06] `SIM-2026-12-06-99` (`rejected`) | target: `skills/x.md` | reason: dup test\n",
                encoding="utf-8",
            )
            hit = dream_sim.find_negative_sim_conflict(kb, "SIM-2026-12-06-99", "other", "unrelated", "unrelated")
            self.assertIsNotNone(hit)

    def test_p2_sim_audit_open_proposals(self) -> None:
        import datetime
        import gzip
        import dream_sim

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "meta").mkdir(parents=True)
            tx = kb / ".dream" / "transcripts"
            tx.mkdir(parents=True)
            (kb / "meta" / "sim-proposals.md").write_text(
                "---\nname: sim-proposals\ndescription: sim\n---\n\n"
                "### SIM-2026-12-01-01: Recommend Verify Proposal\n"
                "- **status**: `accepted` (2026-12-01)\n"
                "- **problem_pattern**: unique_alpha_pattern missing_guardrail_check\n"
                "- **actual_outcome**: (待回填)\n\n"
                "### SIM-2026-12-01-02: Recurring Proposal\n"
                "- **status**: `accepted` (2026-12-01)\n"
                "- **problem_pattern**: recurring_beta_crash retry_timeout_loop\n"
                "- **actual_outcome**: (待回填)\n\n"
                "### SIM-2026-12-08-03: Observing Proposal\n"
                "- **status**: `accepted` (2026-12-08)\n"
                "- **problem_pattern**: recent_gamma_issue\n"
                "- **actual_outcome**: (待回填)\n",
                encoding="utf-8",
            )
            # Same-day originating transcript mentioning SIM-01 must NOT trigger recurrence
            (tx / "2026-12-01-origin.txt").write_text("Origin saw unique_alpha_pattern missing_guardrail_check.", encoding="utf-8")
            # Three post-adoption transcripts (.txt & .txt.gz); only SIM-02 recurs in one of them
            (tx / "2026-12-03-a.txt").write_text("Clean run on deployment scripts.", encoding="utf-8")
            with gzip.open(tx / "2026-12-05-b.txt.gz", "wt", encoding="utf-8") as gz:
                gz.write("Hit recurring_beta_crash retry_timeout_loop again in production.")
            (tx / "2026-12-07-c.txt").write_text("Normal build and unit test pass.", encoding="utf-8")

            aud = dream_sim.audit_open_proposals(kb, min_observe_days=7, min_scanned=3, today=datetime.date(2026, 12, 9))
            self.assertEqual(aud["summary"]["recommend_verify"], 1)
            self.assertEqual(aud["summary"]["recurrence_detected"], 1)
            self.assertEqual(aud["summary"]["observing"], 1)
            by_id = {it["id"]: it for it in aud["items"]}
            self.assertEqual(by_id["SIM-2026-12-01-01"]["audit_status"], "recommend_verify")
            self.assertEqual(by_id["SIM-2026-12-01-02"]["audit_status"], "recurrence_detected")
            self.assertEqual(by_id["SIM-2026-12-08-03"]["audit_status"], "observing")


if __name__ == "__main__":
    unittest.main()
