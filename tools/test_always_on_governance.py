#!/usr/bin/env python3
"""Integration tests for dream_always_on.sh circuit breaker & governance hookup,
and dream_gate.sh governance subcommand passthrough.

Pure Python stdlib; uses temporary KB_DIR, DREAM_NOTIFY=0, and a mock claude CLI
placed in front of PATH so real LLMs and host user data are never touched.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
REPO_DIR = TOOLS_DIR.parent
ALWAYS_ON_SH = TOOLS_DIR / "dream_always_on.sh"
DREAM_GATE_SH = TOOLS_DIR / "dream_gate.sh"
REAL_GOVERNANCE_PY = TOOLS_DIR / "dream_governance.py"


SAMPLE_TRANSCRIPT_NAME = "2026-12-02-sample.txt"
SAMPLE_TRANSCRIPT_BODY = (
    "User: Investigate storage latency regression\n"
    "Assistant: Batch writes reduce lock contention under high concurrency.\n"
    "Always verify checksums before truncating write-ahead logs.\n"
)

ORIGINAL_RULES_NOTE = textwrap.dedent(
    """\
    ---
    name: rules
    description: Core operational rules and latency checklist
    tags: [military-rule, storage]
    metadata:
      type: military-rule
      source_document: 2026-12-02-sample.txt
      source_quote: "Always verify checksums before truncating write-ahead logs."
      valid_from: 2026-12-02
      confidence: high
    ---
    # Operational Rules

    ## military-rule: Never truncate WAL without checksum verification
    - Always verify checksums before truncating write-ahead logs.
    - Keep pre-compaction snapshots until post-compaction verification succeeds.
    - Record explicit rollback commands before executing destructive maintenance.

    ## Latency Tuning Details
    - Batch writes reduce lock contention under high concurrency.
    - Measure p95 and p99 latency before and after any configuration change.
    - Keep connection pools bounded so burst traffic cannot exhaust file descriptors.
    - Validate schema migrations in an isolated temporary directory before rollout.
    - Emit structured logs with run identifiers for every automated maintenance cycle.
    """
)

SHRUNK_DESTRUCTIVE_NOTE = textwrap.dedent(
    """\
    ---
    name: rules
    description: Shortened note
    metadata:
      source_document: 2026-12-02-sample.txt
      source_quote: "Always verify checksums before truncating write-ahead logs."
      valid_from: 2026-12-02
      confidence: high
    ---
    Short summary only.
    """
)

VALIDATION_FAIL_CORRUPTED_NOTE = textwrap.dedent(
    """\
    ---
    name: rules
    description: Corrupted note with broken link and deleted military rule
    metadata:
      source_document: 2026-12-02-sample.txt
      source_quote: "Always verify checksums before truncating write-ahead logs."
      valid_from: 2026-12-02
      confidence: high
    ---
    # Corrupted Summary
    Military rule removed; broken reference [[nonexistent-broken-target]].
    """
)


def make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class AlwaysOnGovernanceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kb_dir = self.root / "kb"
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True)
        self.mock_bin = self.root / "mock_bin"
        self.mock_bin.mkdir(parents=True)
        self.call_log = self.root / "claude_calls.log"
        self._init_kb(self.kb_dir)
        # Stub basic-memory so tests never touch host user indexes.
        make_executable(self.mock_bin / "basic-memory", "#!/bin/sh\nexit 0\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _init_kb(self, kb: Path, with_pending: bool = True) -> None:
        (kb / "projects" / "demo").mkdir(parents=True, exist_ok=True)
        (kb / ".dream" / "transcripts").mkdir(parents=True, exist_ok=True)
        (kb / ".dream" / "transcripts" / SAMPLE_TRANSCRIPT_NAME).write_text(
            SAMPLE_TRANSCRIPT_BODY, encoding="utf-8"
        )
        (kb / "projects" / "demo" / "rules.md").write_text(
            ORIGINAL_RULES_NOTE, encoding="utf-8"
        )
        (kb / "_index.md").write_text(
            "# Index\n- [[rules]] — Operational rules\n", encoding="utf-8"
        )
        old_run = (
            datetime.datetime.now().astimezone() - datetime.timedelta(hours=48)
        ).isoformat(timespec="seconds")
        (kb / ".dream" / "state.json").write_text(
            json.dumps({"last_run": old_run}, indent=2) + "\n", encoding="utf-8"
        )
        pending = [SAMPLE_TRANSCRIPT_NAME] if with_pending else []
        (kb / ".dream" / "pending.json").write_text(
            json.dumps(pending, indent=2) + "\n", encoding="utf-8"
        )

    def _install_mock_claude(self, mode: str) -> None:
        """Install a mock claude CLI in self.mock_bin.

        Modes:
          - 'fail': log invocation and exit 1
          - 'ok': log invocation and exit 0 without destructive edits
          - 'shrink_rules': Analyzer exits 0; Organizer overwrites rules.md
            deleting the military-rule section and shrinking >70%
          - 'validation_fail': Analyzer exits 0; Organizer overwrites rules.md
            removing military-rule content and introducing a broken wikilink
        """
        script = textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import os, pathlib, sys, time

            prompt = sys.stdin.read()
            is_org = "现在开始整理共享记忆目录" in prompt
            role = "organizer" if is_org else "analyzer"
            with open({str(self.call_log)!r}, "a", encoding="utf-8") as f:
                f.write(role + "\\n")

            mode = {mode!r}
            if mode == "fail":
                sys.stderr.write("mock claude simulated failure\\n")
                sys.exit(1)
            if mode == "ok":
                sys.exit(0)
            if mode == "shrink_rules":
                if is_org:
                    target = pathlib.Path(os.environ["KB_DIR"]) / "projects" / "demo" / "rules.md"
                    target.write_text({SHRUNK_DESTRUCTIVE_NOTE!r}, encoding="utf-8")
                    future = time.time() + 2
                    os.utime(target, (future, future))
                sys.exit(0)
            if mode == "validation_fail":
                if is_org:
                    target = pathlib.Path(os.environ["KB_DIR"]) / "projects" / "demo" / "rules.md"
                    target.write_text({VALIDATION_FAIL_CORRUPTED_NOTE!r}, encoding="utf-8")
                    future = time.time() + 2
                    os.utime(target, (future, future))
                sys.exit(0)
            sys.exit(2)
            """
        )
        make_executable(self.mock_bin / "claude", script)

    def _base_env(self, extra: dict | None = None) -> dict:
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["KB_DIR"] = str(self.kb_dir)
        env["DREAM_NOTIFY"] = "0"
        env["DREAM_RUNNER"] = "claude"
        env["DREAM_SOURCES"] = "claude"
        env["MAX_CONSECUTIVE_FAILURES"] = "2"
        env["MAX_SHRINK_RATIO"] = "0.25"
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        if extra:
            env.update(extra)
        return env

    def _run_always_on(
        self,
        args: list[str] | None = None,
        extra_env: dict | None = None,
        script: Path = ALWAYS_ON_SH,
    ) -> subprocess.CompletedProcess:
        cmd = ["/bin/bash", str(script), *(args or [])]
        return subprocess.run(
            cmd,
            env=self._base_env(extra_env),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _read_status(self) -> dict:
        status_path = self.kb_dir / ".dream" / "last-auto-run.json"
        return json.loads(status_path.read_text(encoding="utf-8"))

    def _claude_call_count(self) -> int:
        if not self.call_log.is_file():
            return 0
        return len([ln for ln in self.call_log.read_text(encoding="utf-8").splitlines() if ln.strip()])

    # ------------------------------------------------------------------
    # 1. Circuit breaker trips at MAX_CONSECUTIVE_FAILURES=2 & blocks runs
    # ------------------------------------------------------------------
    def test_circuit_breaker_opens_and_blocks_without_force(self):
        self._install_mock_claude("fail")

        # Failure 1/2 -> still closed
        r1 = self._run_always_on()
        self.assertEqual(r1.returncode, 1, r1.stdout + r1.stderr)
        st1 = self._read_status()
        self.assertEqual(st1["status"], "analyzer_failed")
        self.assertEqual(st1["consecutive_failures"], 1)
        self.assertFalse(st1["circuit_open"])
        self.assertNotIn("circuit_opened_at", st1)

        # Failure 2/2 -> circuit opens
        r2 = self._run_always_on()
        self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
        st2 = self._read_status()
        self.assertEqual(st2["status"], "analyzer_failed")
        self.assertEqual(st2["consecutive_failures"], 2)
        self.assertTrue(st2["circuit_open"])
        self.assertTrue(st2.get("circuit_opened_at"))

        calls_after_open = self._claude_call_count()
        self.assertEqual(calls_after_open, 2)

        # Subsequent normal run without --force -> CIRCUIT_OPEN, rc=0, runner NOT called
        r3 = self._run_always_on()
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assertIn(
            "CIRCUIT_OPEN consecutive_failures=2 max=2 last_status=analyzer_failed — fix root cause then run --reset-breaker or --force",
            r3.stdout,
        )
        self.assertEqual(self._claude_call_count(), calls_after_open)

        # --dry-run while open also prints CIRCUIT_OPEN and exits 0
        r4 = self._run_always_on(["--dry-run"])
        self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
        self.assertIn("CIRCUIT_OPEN consecutive_failures=2 max=2 last_status=analyzer_failed", r4.stdout)
        self.assertEqual(self._claude_call_count(), calls_after_open)

    # ------------------------------------------------------------------
    # 2. Idle statuses MUST NOT clear consecutive_failures
    # ------------------------------------------------------------------
    def test_idle_status_preserves_consecutive_failures(self):
        self._install_mock_claude("fail")

        # Accumulate 1 failure
        r1 = self._run_always_on()
        self.assertEqual(r1.returncode, 1, r1.stdout + r1.stderr)
        self.assertEqual(self._read_status()["consecutive_failures"], 1)

        # Make next wakeup idle_interval (no pending + recent last_run)
        (self.kb_dir / ".dream" / "pending.json").write_text("[]\n", encoding="utf-8")
        recent_run = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        (self.kb_dir / ".dream" / "state.json").write_text(
            json.dumps({"last_run": recent_run}, indent=2) + "\n", encoding="utf-8"
        )

        r_idle = self._run_always_on(extra_env={"MIN_HOURS": "20"})
        self.assertEqual(r_idle.returncode, 0, r_idle.stdout + r_idle.stderr)
        self.assertIn("IDLE interval", r_idle.stdout)
        st_idle = self._read_status()
        self.assertEqual(st_idle["status"], "idle_interval")
        self.assertEqual(st_idle["consecutive_failures"], 1)
        self.assertFalse(st_idle["circuit_open"])

        # Make next wakeup idle_below_threshold (old last_run + isolated empty HOME)
        old_run = (
            datetime.datetime.now().astimezone() - datetime.timedelta(hours=48)
        ).isoformat(timespec="seconds")
        (self.kb_dir / ".dream" / "state.json").write_text(
            json.dumps({"last_run": old_run}, indent=2) + "\n", encoding="utf-8"
        )
        r_below = self._run_always_on(extra_env={"DREAM_SOURCES": "none", "MIN_NEW_SESSIONS": "1"})
        self.assertEqual(r_below.returncode, 0, r_below.stdout + r_below.stderr)
        self.assertIn("IDLE below-threshold", r_below.stdout)
        st_below = self._read_status()
        self.assertEqual(st_below["status"], "idle_below_threshold")
        self.assertEqual(st_below["consecutive_failures"], 1)
        self.assertFalse(st_below["circuit_open"])

        # One more failure should now trip MAX_CONSECUTIVE_FAILURES=2
        (self.kb_dir / ".dream" / "pending.json").write_text(
            json.dumps([SAMPLE_TRANSCRIPT_NAME]) + "\n", encoding="utf-8"
        )
        r2 = self._run_always_on()
        self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
        st2 = self._read_status()
        self.assertEqual(st2["consecutive_failures"], 2)
        self.assertTrue(st2["circuit_open"])

    # ------------------------------------------------------------------
    # 3. --status BREAKER output, --reset-breaker clears & recovers
    # ------------------------------------------------------------------
    def test_status_and_reset_breaker_and_recovery(self):
        self._install_mock_claude("fail")
        self._run_always_on()
        self._run_always_on()

        # --status shows open breaker
        r_st_open = self._run_always_on(["--status"])
        self.assertEqual(r_st_open.returncode, 0, r_st_open.stdout + r_st_open.stderr)
        self.assertIn("BREAKER: open (consecutive_failures=2/2)", r_st_open.stdout)

        # --reset-breaker resets state and writes breaker_reset
        r_reset = self._run_always_on(["--reset-breaker"])
        self.assertEqual(r_reset.returncode, 0, r_reset.stdout + r_reset.stderr)
        st_reset = self._read_status()
        self.assertEqual(st_reset["status"], "breaker_reset")
        self.assertEqual(st_reset["consecutive_failures"], 0)
        self.assertFalse(st_reset["circuit_open"])
        self.assertNotIn("circuit_opened_at", st_reset)

        # --status now shows closed breaker
        r_st_closed = self._run_always_on(["--status"])
        self.assertEqual(r_st_closed.returncode, 0, r_st_closed.stdout + r_st_closed.stderr)
        self.assertIn("BREAKER: closed (consecutive_failures=0/2)", r_st_closed.stdout)

        # Switch runner to healthy mode -> run succeeds & marks pending done
        self._install_mock_claude("ok")
        r_ok = self._run_always_on()
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        st_ok = self._read_status()
        self.assertEqual(st_ok["status"], "success")
        self.assertEqual(st_ok["consecutive_failures"], 0)
        self.assertFalse(st_ok["circuit_open"])
        pending_after = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending_after, [])

    # ------------------------------------------------------------------
    # 4. --force bypasses open circuit and closes it on success
    # ------------------------------------------------------------------
    def test_force_bypasses_open_breaker(self):
        self._install_mock_claude("fail")
        self._run_always_on()
        self._run_always_on()
        self.assertTrue(self._read_status()["circuit_open"])

        self._install_mock_claude("ok")
        r_force = self._run_always_on(["--force"])
        self.assertEqual(r_force.returncode, 0, r_force.stdout + r_force.stderr)
        st = self._read_status()
        self.assertEqual(st["status"], "success")
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertFalse(st["circuit_open"])
        self.assertNotIn("circuit_opened_at", st)

    # ------------------------------------------------------------------
    # 5. Contract hookup test (runs even before Domain A lands):
    #    verifies snapshot -> check-diff -> undo --force -> governance_failed
    #    AND dream_gate.sh history / undo / salvage passthrough without state.json
    # ------------------------------------------------------------------
    def test_governance_contract_hookup_and_gate_passthrough(self):
        # Create an isolated temporary copy of repo/tools with a contract stub
        # dream_governance.py implementing the frozen CLI contract.
        fake_repo = self.root / "fake_repo"
        fake_tools = fake_repo / "tools"
        fake_tools.mkdir(parents=True)
        os.symlink(REPO_DIR / "prompts", fake_repo / "prompts")
        for fname in ("validate.py", "export_sessions.py"):
            os.symlink(TOOLS_DIR / fname, fake_tools / fname)
        shutil.copy2(ALWAYS_ON_SH, fake_tools / "dream_always_on.sh")
        shutil.copy2(DREAM_GATE_SH, fake_tools / "dream_gate.sh")

        gov_log = self.root / "gov_invocations.jsonl"
        stub_gov = textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import argparse, json, pathlib, shutil, sys

            LOG = pathlib.Path({str(gov_log)!r})
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(sys.argv[1:]) + "\\n")

            p = argparse.ArgumentParser()
            p.add_argument("--kb-dir", required=True)
            sub = p.add_subparsers(dest="cmd", required=True)

            s_snap = sub.add_parser("snapshot")
            s_snap.add_argument("--run-id", required=True)

            s_diff = sub.add_parser("check-diff")
            s_diff.add_argument("--run-id", required=True)
            s_diff.add_argument("--max-shrink-ratio", type=float, default=0.25)
            s_diff.add_argument("--apply-salvage", action="store_true")

            s_undo = sub.add_parser("undo")
            s_undo.add_argument("--run-id", default="")
            s_undo.add_argument("--force", action="store_true")

            s_hist = sub.add_parser("history")
            s_hist.add_argument("--limit", type=int, default=10)

            s_salv = sub.add_parser("salvage")
            s_salv.add_argument("rest", nargs="*")

            args = p.parse_args()
            kb = pathlib.Path(args.kb_dir)
            snap_root = kb / ".dream" / "snapshots"

            if args.cmd == "snapshot":
                dst = snap_root / args.run_id
                dst.mkdir(parents=True, exist_ok=True)
                for md in kb.rglob("*.md"):
                    if ".dream" in md.parts:
                        continue
                    rel = md.relative_to(kb)
                    out = dst / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(md, out)
                print(f"SNAPSHOT_OK {{args.run_id}}")
                sys.exit(0)

            if args.cmd == "check-diff":
                src = snap_root / args.run_id / "projects" / "demo" / "rules.md"
                cur = kb / "projects" / "demo" / "rules.md"
                old_text = src.read_text(encoding="utf-8")
                new_text = cur.read_text(encoding="utf-8")
                shrink = 1.0 - (len(new_text) / max(len(old_text), 1))
                lost_rule = ("military-rule" in old_text) and ("military-rule" not in new_text)
                if lost_rule or shrink > args.max_shrink_ratio:
                    print(f"GOVERNANCE_VIOLATION shrink={{shrink:.2f}} lost_rule={{lost_rule}}")
                    sys.exit(1)
                print("GOVERNANCE_OK")
                sys.exit(0)

            if args.cmd == "undo":
                src = snap_root / args.run_id
                for md in src.rglob("*.md"):
                    rel = md.relative_to(src)
                    dst = kb / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(md, dst)
                print(f"UNDO_OK {{args.run_id}}")
                sys.exit(0)

            if args.cmd == "history":
                print(f"HISTORY_OK limit={{args.limit}}")
                sys.exit(0)

            if args.cmd == "salvage":
                print("SALVAGE_OK " + " ".join(args.rest))
                sys.exit(0)
            """
        )
        make_executable(fake_tools / "dream_governance.py", stub_gov)

        # Run destructive mock Organizer through fake_tools/dream_always_on.sh
        self._install_mock_claude("shrink_rules")
        r = self._run_always_on(
            extra_env={"MAX_CONSECUTIVE_FAILURES": "5"},
            script=fake_tools / "dream_always_on.sh",
        )
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

        # Verify rules.md was rolled back to exact original content
        restored = (self.kb_dir / "projects" / "demo" / "rules.md").read_text(encoding="utf-8")
        self.assertEqual(restored, ORIGINAL_RULES_NOTE)

        # Verify pending.json was NOT cleared
        pending = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending, [SAMPLE_TRANSCRIPT_NAME])

        # Verify last-auto-run.json recorded governance_failed and incremented failures
        st = self._read_status()
        self.assertEqual(st["status"], "governance_failed")
        self.assertIn("governance check-diff blocked and rolled back run", st["message"])
        self.assertEqual(st["consecutive_failures"], 1)

        # Verify exact call sequence: snapshot -> check-diff (--max-shrink-ratio --apply-salvage) -> undo (--force)
        calls = [json.loads(ln) for ln in gov_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 3, calls)
        self.assertIn("snapshot", calls[0])
        self.assertIn("check-diff", calls[1])
        self.assertIn("--max-shrink-ratio", calls[1])
        self.assertIn("0.25", calls[1])
        self.assertIn("--apply-salvage", calls[1])
        self.assertIn("undo", calls[2])
        self.assertIn("--force", calls[2])

        # Verify dream_gate.sh forwards history / undo / salvage even WITHOUT state.json
        (self.kb_dir / ".dream" / "state.json").unlink()
        for sub_args, expected in (
            (["history", "--limit", "3"], "HISTORY_OK limit=3"),
            (["salvage", "list"], "SALVAGE_OK list"),
            (["undo", "--run-id", calls[0][calls[0].index("--run-id") + 1], "--force"], "UNDO_OK"),
        ):
            rg = subprocess.run(
                ["/bin/bash", str(fake_tools / "dream_gate.sh"), *sub_args],
                env=self._base_env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(rg.returncode, 0, rg.stdout + rg.stderr)
            self.assertIn(expected, rg.stdout)

    # ------------------------------------------------------------------
    # 6. Full end-to-end test against real tools/dream_governance.py
    # ------------------------------------------------------------------
    @unittest.skipUnless(
        REAL_GOVERNANCE_PY.is_file(),
        "tools/dream_governance.py not yet present on disk (Domain A parallel)",
    )
    def test_real_governance_blocks_shrink_and_military_rule_deletion(self):
        self._install_mock_claude("shrink_rules")
        r = self._run_always_on(extra_env={"MAX_CONSECUTIVE_FAILURES": "5"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

        # Must trigger Rule 1 military-rule lock violation
        self.assertIn("[Rule 1 / locked]", r.stdout + r.stderr)

        # Original note content must be restored by auto-rollback
        restored = (self.kb_dir / "projects" / "demo" / "rules.md").read_text(encoding="utf-8")
        self.assertEqual(restored, ORIGINAL_RULES_NOTE)

        # Post-rollback KB must pass deep strict-layout + strict-readd validation (M2 closed loop)
        rv = subprocess.run(
            [
                "python3",
                str(TOOLS_DIR / "validate.py"),
                "--check",
                "--mode",
                "deep",
                "--strict-layout",
                "--strict-readd",
                "--root",
                str(self.kb_dir),
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(rv.returncode, 0, rv.stdout + rv.stderr)

        # pending.json must remain un-advanced
        pending = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending, [SAMPLE_TRANSCRIPT_NAME])

        # Status must record governance_failed
        st = self._read_status()
        self.assertEqual(st["status"], "governance_failed")
        self.assertIn("governance check-diff blocked and rolled back run", st["message"])
        self.assertEqual(st["consecutive_failures"], 1)

        # dream_gate.sh history & salvage work even when state.json is absent
        (self.kb_dir / ".dream" / "state.json").unlink()
        for sub_args in (["history", "--limit", "5"], ["salvage", "list"]):
            rg = subprocess.run(
                ["/bin/bash", str(DREAM_GATE_SH), *sub_args],
                env=self._base_env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(rg.returncode, 0, rg.stdout + rg.stderr)

    # ------------------------------------------------------------------
    # 7. M3: validation_failed automatically rolls back snapshot & keeps pending
    # ------------------------------------------------------------------
    @unittest.skipUnless(
        REAL_GOVERNANCE_PY.is_file(),
        "tools/dream_governance.py not yet present on disk",
    )
    def test_validation_failed_rolls_back_snapshot_and_keeps_pending(self):
        self._install_mock_claude("validation_fail")
        r = self._run_always_on(extra_env={"MAX_CONSECUTIVE_FAILURES": "5"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

        # Status must record validation_failed and increment consecutive_failures
        st = self._read_status()
        self.assertEqual(st["status"], "validation_failed")
        self.assertEqual(st["consecutive_failures"], 1)

        # Original military-rule note must be restored by snapshot rollback
        restored = (self.kb_dir / "projects" / "demo" / "rules.md").read_text(encoding="utf-8")
        self.assertEqual(restored, ORIGINAL_RULES_NOTE)

        # pending.json must remain un-advanced
        pending = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending, [SAMPLE_TRANSCRIPT_NAME])

        # Post-rollback KB must pass deep validation
        rv = subprocess.run(
            [
                "python3",
                str(TOOLS_DIR / "validate.py"),
                "--check",
                "--mode",
                "deep",
                "--strict-layout",
                "--strict-readd",
                "--root",
                str(self.kb_dir),
            ],
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(rv.returncode, 0, rv.stdout + rv.stderr)

    # ------------------------------------------------------------------
    # 8. S1: ANALYZER_CONCURRENCY=2 with all pending files missing on disk
    # ------------------------------------------------------------------
    def test_concurrent_analyzer_all_missing_pending_files_no_unbound_variable(self):
        self._install_mock_claude("ok")
        missing_pending = ["2026-12-02-missing-1.txt", "2026-12-02-missing-2.txt"]
        (self.kb_dir / ".dream" / "pending.json").write_text(
            json.dumps(missing_pending, indent=2) + "\n", encoding="utf-8"
        )

        r = self._run_always_on(
            extra_env={
                "ANALYZER_CONCURRENCY": "2",
                "MAX_CONSECUTIVE_FAILURES": "5",
            }
        )
        combined = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, combined)
        self.assertNotIn("unbound variable", combined.lower(), combined)
        self.assertEqual(self._claude_call_count(), 0)

        st = self._read_status()
        self.assertEqual(st["status"], "analyzer_failed")
        self.assertEqual(st["consecutive_failures"], 1)

        pending_after = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending_after, missing_pending)


if __name__ == "__main__":
    unittest.main()
