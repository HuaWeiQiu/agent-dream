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

    def test_h4_same_project_hint_analyzers_are_serialized(self) -> None:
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
            import threading, time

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
                time.sleep(0.08)
                if is_alpha:
                    with lock:
                        active_alpha["n"] -= 1
                        events.append(("end", "alpha"))
                return 0, "ok\n"

            orch.run_llm_prompt = fake_run_llm  # type: ignore[assignment]
            with contextlib.redirect_stdout(io.StringIO()):
                ok, fail = orch._stage_analyze(["a1.txt", "a2.txt", "b1.txt"])
            self.assertEqual(ok, ["a1.txt", "a2.txt", "b1.txt"])
            self.assertEqual(fail, [])
            self.assertEqual(active_alpha["max"], 1, f"same PROJECT_HINT overlapped: {events}")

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
            orch.runner_analyzer = orch.runner_organizer = "claude"
            orch.run_llm_prompt = lambda *a, **kw: (0, "ok\n")  # type: ignore[assignment]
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


if __name__ == "__main__":
    unittest.main()
