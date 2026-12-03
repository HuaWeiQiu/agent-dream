#!/usr/bin/env python3
"""Direct fast unit tests for tools/dream_run.py (state machine helpers, env fallback, locking)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
