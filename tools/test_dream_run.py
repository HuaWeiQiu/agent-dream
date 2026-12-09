#!/usr/bin/env python3
"""Direct fast unit tests for tools/dream_run.py (state machine helpers, env fallback, locking)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import dream_run  # noqa: E402


class DreamRunHelpersTestCase(unittest.TestCase):
    def test_parse_env_file_fallback_handles_nested_and_plain_assignments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ef = Path(tmp) / "always-on.env"
            ef.write_text(
                '# comment\n'
                ': "${DREAM_RUNNER:=http}"\n'
                ': "${ANALYZER_RUNNER:=${DREAM_RUNNER}}"\n'
                'ANALYZER_MODEL="glm-5.3-flash"\n'
                "export MAX_SESSIONS='4'\n",
                encoding="utf-8",
            )
            vals = dream_run._parse_env_file_fallback(ef)
            self.assertEqual(vals["DREAM_RUNNER"], "http")
            self.assertEqual(vals["ANALYZER_RUNNER"], "http")
            self.assertEqual(vals["ANALYZER_MODEL"], "glm-5.3-flash")
            self.assertEqual(vals["MAX_SESSIONS"], "4")

    def test_diff_touched_md_detects_new_and_same_second_content_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / ".dream").mkdir()
            note = kb / "projects" / "demo" / "a.md"
            idx = kb / "_index.md"
            note.write_text("v1\n", encoding="utf-8")
            idx.write_text("# idx\n", encoding="utf-8")
            (kb / ".dream" / "ignored.md").write_text("ignore\n", encoding="utf-8")

            base = dream_run._snapshot_md_fingerprints(kb)
            # 内容变化即使强行还原相同 mtime 也能靠 sha256 检出
            orig_st = note.stat()
            note.write_text("v2\n", encoding="utf-8")
            os.utime(note, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            new_note = kb / "projects" / "demo" / "b.md"
            new_note.write_text("new\n", encoding="utf-8")
            idx.write_text("# idx updated\n", encoding="utf-8")

            no_idx = dream_run._diff_touched_md(kb, base, exclude_index=True)
            self.assertEqual(no_idx, sorted([note, new_note]))
            with_idx = dream_run._diff_touched_md(kb, base, exclude_index=False)
            self.assertEqual(with_idx, sorted([idx, note, new_note]))

    def test_acquire_and_release_lock_recovers_dead_pid_and_blocks_live_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            old_kb = os.environ.get("KB_DIR")
            try:
                os.environ["KB_DIR"] = str(kb)
                cfg = dream_run.RunConfig.from_env()
            finally:
                if old_kb is None:
                    os.environ.pop("KB_DIR", None)
                else:
                    os.environ["KB_DIR"] = old_kb

            orch = dream_run.DreamOrchestrator(cfg=cfg)
            # 死 PID 锁应被回收并成功拿锁
            cfg.lock_dir.mkdir()
            (cfg.lock_dir / "pid").write_text("99999999\n", encoding="utf-8")
            self.assertTrue(orch.acquire_lock())
            self.assertTrue(orch.lock_owned)
            # 存活 PID 锁应被第二个实例跳过
            orch2 = dream_run.DreamOrchestrator(cfg=cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(orch2.acquire_lock())
            self.assertFalse(orch2.lock_owned)
            orch.release_lock()
            self.assertFalse(cfg.lock_dir.exists())

    def test_direct_python_invocation_works_without_bash_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / ".dream").mkdir(parents=True)
            (kb / ".dream" / "always-on.env").write_text(
                ': "${ANALYZER_RUNNER:=http}"\n: "${ANALYZER_MODEL:=test-fast}"\n',
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env["KB_DIR"] = str(kb)
            r = subprocess.run(
                [sys.executable, str(TOOLS / "dream_run.py"), "--status"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("ANALYZER: http/test-fast", r.stdout)
            self.assertIn("BREAKER: closed", r.stdout)

    def test_http_key_not_leaked_in_base_env_and_fresh_lock_not_stolen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            old_kb, old_key = os.environ.get("KB_DIR"), os.environ.get("DREAM_HTTP_KEY")
            try:
                os.environ["KB_DIR"] = str(kb)
                os.environ["DREAM_HTTP_KEY"] = "secret-only-for-http"
                cfg = dream_run.RunConfig.from_env()
            finally:
                if old_kb is None:
                    os.environ.pop("KB_DIR", None)
                else:
                    os.environ["KB_DIR"] = old_kb
                if old_key is None:
                    os.environ.pop("DREAM_HTTP_KEY", None)
                else:
                    os.environ["DREAM_HTTP_KEY"] = old_key

            # 基础子进程 env 不得携带 DREAM_HTTP_KEY，仅 _build_http_cmd 注入
            self.assertNotIn("DREAM_HTTP_KEY", cfg.env)
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            _, http_env = orch._build_http_cmd("m1", 30, [])
            self.assertEqual(http_env.get("DREAM_HTTP_KEY"), "secret-only-for-http")

            # 刚创建的空锁目录（尚未写 pid 文件）不得被误当僵尸锁抢占
            cfg.lock_dir.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(orch.acquire_lock())
            self.assertTrue(cfg.lock_dir.is_dir())
            cfg.lock_dir.rmdir()

    def test_timeout_expired_decodes_partial_bytes_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            old_kb = os.environ.get("KB_DIR")
            try:
                os.environ["KB_DIR"] = str(kb)
                cfg = dream_run.RunConfig.from_env()
            finally:
                if old_kb is None:
                    os.environ.pop("KB_DIR", None)
                else:
                    os.environ["KB_DIR"] = old_kb
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            rc, out, err = orch._run_proc(
                [sys.executable, "-c", "import sys,time; sys.stdout.write('partial-hi\\n'); sys.stdout.flush(); time.sleep(5)"],
                timeout=0.3,
                stream_to_log=False,
            )
            self.assertEqual(rc, 124)
            self.assertIn("partial-hi", out)
            self.assertIn("timed out", err)

    def test_phase4_config_defaults_and_basic_memory_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            saved = {k: os.environ.get(k) for k in ("KB_DIR", "DREAM_BASIC_MEMORY_REINDEX", "TRANSCRIPT_COMPRESS_DAYS", "TRANSCRIPT_DELETE_DAYS")}
            try:
                os.environ["KB_DIR"] = str(kb)
                os.environ.pop("DREAM_BASIC_MEMORY_REINDEX", None)
                os.environ.pop("TRANSCRIPT_COMPRESS_DAYS", None)
                os.environ.pop("TRANSCRIPT_DELETE_DAYS", None)
                cfg = dream_run.RunConfig.from_env()
                self.assertFalse(cfg.basic_memory_reindex)
                self.assertEqual(cfg.transcript_compress_days, 30)
                self.assertEqual(cfg.transcript_delete_days, 90)

                os.environ["DREAM_BASIC_MEMORY_REINDEX"] = "1"
                os.environ["TRANSCRIPT_COMPRESS_DAYS"] = "14"
                os.environ["TRANSCRIPT_DELETE_DAYS"] = "60"
                cfg2 = dream_run.RunConfig.from_env()
                self.assertTrue(cfg2.basic_memory_reindex)
                self.assertEqual(cfg2.transcript_compress_days, 14)
                self.assertEqual(cfg2.transcript_delete_days, 60)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def _make_cfg(self, kb: Path, extra: dict | None = None) -> dream_run.RunConfig:
        keys = {"KB_DIR", *(extra or {}).keys()}
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["KB_DIR"] = str(kb)
            for k, v in (extra or {}).items():
                os.environ[k] = v
            return dream_run.RunConfig.from_env()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_h3_stage_timeout_kills_process_group_and_kimi_uses_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            cfg = self._make_cfg(kb, {"ANALYZER_TIMEOUT_SEC": "1", "ORGANIZER_TIMEOUT_SEC": "1"})
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            orch.runner_analyzer = "kimi"
            cmd, cwd, _env, stdin_text, tmo, err = orch._build_runner_cmd("analyzer", "m1", "1.0", "secret-prompt")
            self.assertIsNone(err)
            self.assertIsNotNone(cmd)
            self.assertNotIn("-p", cmd or [])
            self.assertNotIn("secret-prompt", cmd or [])
            self.assertEqual(stdin_text, "secret-prompt")
            self.assertEqual(tmo, 1.0)
            self.assertEqual(cwd, kb)

            # Streaming timeout kills hung child cleanly and returns rc=124
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc, _out, err_s = orch._run_proc(
                    [sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.25, stream_to_log=True
                )
            self.assertEqual(rc, 124)
            self.assertIn("timed out", err_s)

    def test_h4_readonly_slice_analyzers_run_concurrently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            tr = kb / ".dream" / "transcripts"
            tr.mkdir(parents=True)
            (tr / "a1.txt").write_text("PROJECT_HINT: alpha\nbody 1\n", encoding="utf-8")
            (tr / "a2.txt").write_text("PROJECT_HINT: alpha\nbody 2\n", encoding="utf-8")
            (tr / "b1.txt").write_text("PROJECT_HINT: beta\nbody 3\n", encoding="utf-8")

            events: list[tuple[str, str]] = []
            active_alpha = {"n": 0, "max": 0}
            import threading

            both_alpha = threading.Barrier(2, timeout=2.0)
            lock = threading.Lock()
            cfg = self._make_cfg(kb, {"ANALYZER_CONCURRENCY": "3"})
            orch = dream_run.DreamOrchestrator(cfg=cfg)

            def fake_run_llm(role, model, budget, prompt_text, *, job_idx=0, stream_to_log=True):
                is_alpha = ("a1.txt" in prompt_text) or ("a2.txt" in prompt_text)
                if is_alpha:
                    with lock:
                        active_alpha["n"] += 1
                        active_alpha["max"] = max(active_alpha["max"], active_alpha["n"])
                        events.append(("start", "alpha"))
                    both_alpha.wait()
                    with lock:
                        active_alpha["n"] -= 1
                        events.append(("end", "alpha"))
                return 0, "ok\n"

            orch.run_llm_prompt = fake_run_llm  # type: ignore[assignment]
            with contextlib.redirect_stdout(io.StringIO()):
                ok, fail = orch._stage_analyze(["a1.txt", "a2.txt", "b1.txt"])
            self.assertEqual(sorted(ok), ["a1.txt", "a2.txt", "b1.txt"])
            self.assertEqual(fail, [])
            self.assertEqual(active_alpha["max"], 2, f"read-only slices should run concurrently: {events}")

    def test_h9_sanitize_pending_rejects_traversal_and_prunes_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            tr = kb / ".dream" / "transcripts"
            tr.mkdir(parents=True)
            (tr / "good.txt").write_text("ok\n", encoding="utf-8")
            (kb / ".dream" / "outside.txt").write_text("secret\n", encoding="utf-8")
            (kb / ".dream" / "pending.json").write_text(
                json.dumps(["../outside.txt", "/etc/passwd", ".hidden.txt", "missing.txt", "good.txt", "good.txt"]),
                encoding="utf-8",
            )
            cfg = self._make_cfg(kb)
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                kept = orch._sanitize_pending(prune_disk=True)
            self.assertEqual(kept, ["good.txt"])
            self.assertEqual(json.loads((kb / ".dream" / "pending.json").read_text(encoding="utf-8")), ["good.txt"])

    def test_m7_uppercase_md_tracked_and_mark_done_failure_writes_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / ".dream" / "transcripts").mkdir(parents=True)
            base = dream_run._snapshot_md_fingerprints(kb)
            upper = kb / "projects" / "demo" / "README.MD"
            upper.write_text("# Upper\n", encoding="utf-8")
            self.assertIn(upper, dream_run._diff_touched_md(kb, base))

            # mark-done failure must write mark_done_failed status so dashboard does not stay green
            (kb / ".dream" / "transcripts" / "t1.txt").write_text("PROJECT_HINT: demo\nhello\n", encoding="utf-8")
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")
            (kb / "_index.md").write_text("# Index\n", encoding="utf-8")
            cfg = self._make_cfg(kb, {"DREAM_PREFLIGHT_MODELS": "0", "DREAM_NOTIFY": "0"})
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            orch.runner_analyzer = "claude"
            orch.run_llm_prompt = lambda *a, **kw: (0, json.dumps({"schema_version": 1, "transcript": "t1.txt", "patches": []}))  # type: ignore[assignment]
            orch._stage_validate = lambda touched: []  # type: ignore[assignment]
            orch._run_mark_done = lambda ok, has_fail: 1  # type: ignore[assignment]
            orch._run_py_tool = lambda name, args, **kw: (0, "", "")  # type: ignore[assignment]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    rc = orch._execute_locked(1, 0, 0)
                finally:
                    orch.cleanup_resources()
            self.assertEqual(rc, 1)
            st = json.loads(cfg.status_file.read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "mark_done_failed")

    def test_c3_abnormal_exit_rolls_back_snapshot_before_releasing_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir(parents=True)
            cfg = self._make_cfg(kb, {"DREAM_RUNNER": "http", "ANALYZER_MODEL": "m", "ORGANIZER_MODEL": "m"})
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            rolled = {"called": False, "lock_held_during_rollback": False}

            def fake_exec(_pc, _ns, _nt):
                orch.snapshot_taken = True
                raise SystemExit(143)

            def fake_rb():
                rolled["called"] = True
                rolled["lock_held_during_rollback"] = cfg.lock_dir.is_dir()
                orch.snapshot_taken = False

            orch._execute_locked = fake_exec  # type: ignore[assignment]
            orch.rollback_snapshot_if_taken = fake_rb  # type: ignore[assignment]
            with self.assertRaises(SystemExit):
                orch.run()
            self.assertTrue(rolled["called"])
            self.assertTrue(rolled["lock_held_during_rollback"])
            self.assertFalse(cfg.lock_dir.exists())

    def test_compiler_mode_uses_readonly_runner_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir()
            cfg = self._make_cfg(kb, {"DREAM_DISTILL_MODE": "compiler"})
            self.assertEqual(cfg.distill_mode, "compiler")
            orch = dream_run.DreamOrchestrator(cfg=cfg)

            orch.runner_analyzer = "claude"
            cmd_c, _cwd, _env, _stdin, _tmo, err_c = orch._build_runner_cmd("analyzer", "sonnet", "1.0", "prompt")
            self.assertIsNone(err_c)
            self.assertIsNotNone(cmd_c)
            assert cmd_c is not None
            self.assertIn("--allowed-tools", cmd_c)
            self.assertEqual(cmd_c[cmd_c.index("--allowed-tools") + 1], "Read,Glob,Grep")
            self.assertNotIn("acceptEdits", cmd_c)

            orch.runner_analyzer = "codex"
            cmd_x, _cwd2, _env2, _stdin2, _tmo2, err_x = orch._build_runner_cmd("analyzer", "", "1.0", "prompt")
            self.assertIsNone(err_x)
            assert cmd_x is not None
            self.assertEqual(cmd_x[cmd_x.index("-s") + 1], "read-only")

            orch.runner_analyzer = "http"
            cmd_h, _cwd3, _env3, _stdin3, _tmo3, err_h = orch._build_runner_cmd("analyzer", "m-fast", "1.0", "prompt")
            self.assertIsNone(err_h)
            assert cmd_h is not None
            self.assertIn("--read-only", cmd_h)

    def test_compiler_mode_e2e_skips_organizer_validates_and_records_stats(self) -> None:
        import dream_ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / "lessons").mkdir(parents=True)
            (kb / "meta").mkdir(parents=True)
            tr_dir = kb / ".dream" / "transcripts"
            tr_dir.mkdir(parents=True)
            (kb / "_index.md").write_text(
                "# 项目知识库索引\n\n"
                "> 精选横幅：必须原样保留。\n\n"
                "## 项目: demo\n\n"
                "## 跨项目通用 (lessons)\n",
                encoding="utf-8",
            )
            (tr_dir / "t1.txt").write_text(
                "PROJECT_HINT: demo\n"
                "[u-1] user [trust=owner]\n"
                "编译器模式必须保持提取器只读，由确定性编译器统一写盘与更新索引。\n",
                encoding="utf-8",
            )
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")
            (kb / ".dream" / "state.json").write_text('{"last_run": "2026-12-01T00:00:00+00:00", "sessions": {}}\n', encoding="utf-8")

            inv_log = root / "claude_calls.jsonl"
            mock_bin = root / "bin"
            mock_bin.mkdir()
            mock_claude = mock_bin / "claude"
            patch_batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/compiler-arch.md",
                        "name": "compiler-arch",
                        "description": "只读提取器与确定性编译器分离架构。何时读：维护 dream 编译器模式时。",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "t1.txt",
                        "source_location": "u-1",
                        "source_quote": "编译器模式必须保持提取器只读，由确定性编译器统一写盘与更新索引。",
                        "body": "## 架构决策\n\nExtractor 仅具备只读工具权限，落盘与 `_index.md` 更新全部由确定性编译器完成。\n",
                    },
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/bad-quote.md",
                        "name": "bad-quote",
                        "description": "坏引文测试",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "t1.txt",
                        "source_quote": "这段文字在 transcript 中不存在，应被隔离。",
                        "body": "会被隔离\n",
                    },
                ],
            }
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"log_path = {str(inv_log)!r}\n"
                f"batch = {json.dumps(patch_batch, ensure_ascii=False)}\n"
                "prompt = sys.stdin.read()\n"
                "with open(log_path, 'a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'argv': sys.argv[1:], 'is_org': '记忆目录收尾员' in prompt, 'is_ir': 'PatchBatch' in prompt}) + '\\n')\n"
                "print('```json\\n' + json.dumps(batch, ensure_ascii=False) + '\\n```')\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env.update({
                "KB_DIR": str(kb),
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '')}",
                "DREAM_DISTILL_MODE": "compiler",
                "DREAM_RUNNER": "claude",
                "DREAM_PREFLIGHT_MODELS": "0",
                "DREAM_NOTIFY": "0",
                "TRANSCRIPT_COMPRESS_DAYS": "0",
                "TRANSCRIPT_DELETE_DAYS": "0",
            })
            r = subprocess.run(
                [sys.executable, str(TOOLS / "dream_run.py"), "--force"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

            # Verify compiled note & _index.md (with curated banner intact)
            compiled = kb / "projects" / "demo" / "compiler-arch.md"
            self.assertTrue(compiled.is_file())
            self.assertFalse((kb / "projects" / "demo" / "bad-quote.md").exists())
            idx_text = (kb / "_index.md").read_text(encoding="utf-8")
            self.assertIn("> 精选横幅：必须原样保留。", idx_text)
            self.assertIn("[[compiler-arch]]", idx_text)

            # Verify Organizer was NOT invoked and claude used Read,Glob,Grep
            calls = [json.loads(ln) for ln in inv_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 1, calls)
            self.assertTrue(calls[0]["is_ir"])
            self.assertFalse(calls[0]["is_org"])
            self.assertIn("Read,Glob,Grep", calls[0]["argv"])
            self.assertNotIn("acceptEdits", calls[0]["argv"])

            # Verify runs.jsonl & last-auto-run.json record compiler stats
            st = json.loads((kb / ".dream" / "last-auto-run.json").read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "success")
            self.assertEqual(st.get("compiler"), {"applied": 1, "quarantined": 1})
            runs = dream_ledger.read_runs(kb, limit=5)
            self.assertTrue(runs)
            self.assertEqual(runs[0].get("compiler"), {"applied": 1, "quarantined": 1})

            # Verify quarantine artifact created
            q_files = list((kb / ".dream" / "quarantine").glob("*.json"))
            self.assertEqual(len(q_files), 1)

    def test_compiler_mode_all_quarantined_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            (kb / "projects" / "demo").mkdir(parents=True)
            tr_dir = kb / ".dream" / "transcripts"
            tr_dir.mkdir(parents=True)
            (kb / "_index.md").write_text("# 索引\n\n## 项目: demo\n", encoding="utf-8")
            (tr_dir / "t1.txt").write_text("PROJECT_HINT: demo\n真实原文。\n", encoding="utf-8")
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")
            (kb / ".dream" / "state.json").write_text('{"last_run": "2026-12-01T00:00:00+00:00", "sessions": {}}\n', encoding="utf-8")

            mock_bin = root / "bin"
            mock_bin.mkdir()
            mock_claude = mock_bin / "claude"
            bad_batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/only-bad.md",
                        "name": "only-bad",
                        "description": "坏补丁",
                        "type": "pitfall",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "t1.txt",
                        "source_quote": "完全编造的引文，绝不在 transcript 中。",
                        "body": "正文\n",
                    }
                ],
            }
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                f"print(json.dumps({json.dumps(bad_batch, ensure_ascii=False)}, ensure_ascii=False))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env.update({
                "KB_DIR": str(kb),
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '')}",
                "DREAM_DISTILL_MODE": "compiler",
                "DREAM_RUNNER": "claude",
                "DREAM_PREFLIGHT_MODELS": "0",
                "DREAM_NOTIFY": "0",
            })
            r = subprocess.run(
                [sys.executable, str(TOOLS / "dream_run.py"), "--force"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            st = json.loads((kb / ".dream" / "last-auto-run.json").read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "validation_failed")
            self.assertEqual(st.get("compiler"), {"applied": 0, "quarantined": 1})
            # pending.json must remain untouched
            self.assertEqual(json.loads((kb / ".dream" / "pending.json").read_text(encoding="utf-8")), ["t1.txt"])

    def test_mirror_zero_reads_runtime_db_and_enforces_breaker(self) -> None:
        import unittest.mock
        import dream_store

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream").mkdir(parents=True)
            with unittest.mock.patch.dict(os.environ, {"DREAM_LEGACY_JSON_MIRROR": "0"}):
                dream_store.save_state(kb, {"last_run": "2026-12-01T00:00:00+00:00", "sessions": {}})
                dream_store.save_pending(kb, ["only-in-db.txt"])
                dream_store.save_status(kb, {"status": "failed", "consecutive_failures": 3, "circuit_open": True})

            self.assertFalse((kb / ".dream" / "state.json").exists())
            self.assertFalse((kb / ".dream" / "pending.json").exists())
            self.assertFalse((kb / ".dream" / "last-auto-run.json").exists())

            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env.update({"KB_DIR": str(kb), "DREAM_LEGACY_JSON_MIRROR": "0", "DREAM_NOTIFY": "0"})

            r_brk = subprocess.run([sys.executable, str(TOOLS / "dream_run.py")], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r_brk.returncode, 0, r_brk.stderr)
            self.assertIn("CIRCUIT_OPEN", r_brk.stdout)

            r_st = subprocess.run([sys.executable, str(TOOLS / "dream_run.py"), "--status"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertIn("BREAKER: open", r_st.stdout)
            self.assertIn("pending: 1 file(s)", r_st.stdout)
            self.assertIn("last-auto-run (runtime.db)", r_st.stdout)

            cfg = self._make_cfg(kb, {"DREAM_LEGACY_JSON_MIRROR": "0", "MIN_HOURS": "20"})
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            rc_chk, due, _hrs = orch._check_interval_gate()
            self.assertEqual(rc_chk, 0)
            self.assertTrue(due)

    def test_preview_compiler_shadow_mode_is_readonly_and_prints_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            (kb / "projects" / "demo").mkdir(parents=True)
            tr_dir = kb / ".dream" / "transcripts"
            tr_dir.mkdir(parents=True)
            (kb / "_index.md").write_text("# 项目知识库索引\n\n## 项目: demo\n", encoding="utf-8")
            (tr_dir / "t1.txt").write_text("PROJECT_HINT: demo\n[u-1] user [trust=owner]\n影子试跑不能改写磁盘或清空队列。\n", encoding="utf-8")
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")

            mock_bin = root / "bin"
            mock_bin.mkdir()
            batch = {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/shadow-note.md",
                        "name": "shadow-note",
                        "description": "影子试跑验证条目",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "t1.txt",
                        "source_quote": "影子试跑不能改写磁盘或清空队列。",
                        "body": "## 影子预览\n\n仅输出 Diff，不写磁盘。\n",
                    }
                ],
            }
            mock_claude = mock_bin / "claude"
            mock_claude.write_text(
                "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
                f"print(json.dumps({json.dumps(batch, ensure_ascii=False)}, ensure_ascii=False))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env.update({"KB_DIR": str(kb), "PATH": f"{mock_bin}:{os.environ.get('PATH', '')}", "DREAM_RUNNER": "claude", "DREAM_NOTIFY": "0"})
            r = subprocess.run([sys.executable, str(TOOLS / "dream_run.py"), "--preview-compiler"], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Compiler Shadow Preview", r.stdout)
            self.assertIn("--- Diff Preview ---", r.stdout)
            self.assertIn("shadow-note.md", r.stdout)
            # Strictly read-only: no note written, no quarantine, pending & status untouched
            self.assertFalse((kb / "projects" / "demo" / "shadow-note.md").exists())
            self.assertFalse((kb / ".dream" / "quarantine").exists())
            self.assertFalse((kb / ".dream" / "last-auto-run.json").exists())
            self.assertEqual(json.loads((kb / ".dream" / "pending.json").read_text(encoding="utf-8")), ["t1.txt"])

    def test_status_shows_compiler_and_quarantine_summary(self) -> None:
        import dream_compiler

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream" / "transcripts").mkdir(parents=True)
            (kb / "_index.md").write_text("# 索引\n", encoding="utf-8")
            (kb / ".dream" / "transcripts" / "t1.txt").write_text("真实内容\n", encoding="utf-8")
            dream_compiler.compile_patch_batch(
                kb,
                {"version": 1, "patches": [{"op": "upsert_note", "target": "projects/demo/x.md", "name": "x", "description": "d", "type": "pitfall", "confidence": "high", "valid_from": "2026-12-03", "source_document": "t1.txt", "source_quote": "缺失引文", "body": "b\n"}]},
                run_id="st-q-1",
            )
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ANALYZER_", "ORGANIZER_", "DREAM_"))}
            env.update({"KB_DIR": str(kb), "DREAM_DISTILL_MODE": "compiler"})
            r = subprocess.run([sys.executable, str(TOOLS / "dream_run.py"), "--status"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("DISTILL: compiler", r.stdout)
            self.assertIn("QUARANTINE: 1 item(s) across 1 run(s)", r.stdout)
            self.assertIn("dream_gate.sh quarantine list", r.stdout)

    def test_kimi_plan_command_preview_empty_runner_and_sig_handler_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            (kb / ".dream" / "transcripts").mkdir(parents=True)
            (kb / ".dream" / "transcripts" / "t1.txt").write_text("hello\n", encoding="utf-8")
            (kb / ".dream" / "pending.json").write_text('["t1.txt"]\n', encoding="utf-8")
            cfg = self._make_cfg(kb, {"DREAM_RUNNER": "kimi", "DREAM_NOTIFY": "0"})
            orch = dream_run.DreamOrchestrator(cfg=cfg)
            orch.runner_analyzer = "kimi"
            cmd, *_ = orch._build_runner_cmd("kimi", "k2", "0.50", "hello", probe=False)
            self.assertEqual(cmd[:3], ["kimi", "--plan", "--add-dir"])
            orch.resolve_runner = lambda role: ""  # type: ignore[assignment]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(orch.cmd_preview_compiler(), 1)
            # RuntimeError during _sig_handler iteration over mutating _active_procs
            fake_proc = type("P", (), {"poll": lambda self: 0, "pid": -1})()
            orch._active_procs.add(fake_proc)  # type: ignore[arg-type]
            self.assertEqual(len(list(orch._active_procs)), 1)

    def test_p0_low_signal_filter_and_pre_recall_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp)
            tx = kb / ".dream" / "transcripts"
            tx.mkdir(parents=True)
            trivial = tx / "trivial.txt"
            trivial.write_text("[src-1] user\nhi\n[src-2] assistant\nhello there\n", encoding="utf-8")
            keep_t, reason_t = dream_run._assess_transcript_signal(trivial)
            self.assertFalse(keep_t, reason_t)

            real = tx / "real.txt"
            real.write_text("[src-1] user\nHit Traceback on HTTP 524, decision: use SSE streaming.\n[src-2] assistant\nok\n", encoding="utf-8")
            keep_r, reason_r = dream_run._assess_transcript_signal(real)
            self.assertTrue(keep_r, reason_r)

            # Pre-recall safely returns empty string when brain.db has no hits yet
            ctx = dream_run._build_pre_recalled_context(kb, real)
            self.assertEqual(ctx, "")


if __name__ == "__main__":
    unittest.main()
