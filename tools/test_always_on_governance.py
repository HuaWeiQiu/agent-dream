#!/usr/bin/env python3
"""Integration tests for dream_always_on.sh circuit breaker & governance hookup,
and dream_gate.sh governance subcommand passthrough.

Pure Python stdlib; uses temporary KB_DIR, DREAM_NOTIFY=0, and a mock claude CLI
placed in front of PATH so real LLMs and host user data are never touched.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import dream_run  # noqa: E402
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
        """Install a mock claude CLI in self.mock_bin (fast /bin/sh for ok/fail/probe_fail_model)."""
        if mode in ("ok", "fail", "probe_fail_model"):
            sh_script = textwrap.dedent(
                f"""\
                #!/bin/sh
                prompt=$(cat)
                log_file={str(self.call_log)!r}
                case "$prompt" in
                  *AGENT_DREAM_PREFLIGHT_PROBE*)
                    model=""
                    while [ $# -gt 0 ]; do
                      if [ "$1" = "--model" ] && [ $# -ge 2 ]; then model="$2"; shift 2; continue; fi
                      shift
                    done
                    printf 'probe:%s\\n' "${{model:-<default>}}" >> "$log_file"
                    if [ {mode!r} = "probe_fail_model" ] && [ -n "$model" ] && [ "$model" = "${{PROBE_FAIL_MODEL:-}}" ]; then
                      printf 'mock claude simulated 503 for %s\\n' "$model" >&2
                      exit 1
                    fi
                    printf 'OK\\n'
                    exit 0
                    ;;
                esac
                case "$prompt" in
                  *现在开始整理共享记忆目录*) role="organizer" ;;
                  *) role="analyzer" ;;
                esac
                printf '%s\\n' "$role" >> "$log_file"
                if [ {mode!r} = "fail" ]; then
                  printf 'mock claude simulated failure\\n' >&2
                  exit 1
                fi
                exit 0
                """
            )
            make_executable(self.mock_bin / "claude", sh_script)
            return
        script = textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import os, pathlib, sys, time

            prompt = sys.stdin.read()
            mode = {mode!r}
            probe_marker = "AGENT_DREAM_PREFLIGHT_PROBE"
            is_probe = probe_marker in prompt
            argv = " ".join(sys.argv[1:])
            if is_probe:
                # extract --model value for per-model probe behavior
                model = ""
                if "--model" in sys.argv:
                    i = sys.argv.index("--model")
                    if i + 1 < len(sys.argv):
                        model = sys.argv[i + 1]
                with open({str(self.call_log)!r}, "a", encoding="utf-8") as f:
                    f.write("probe:" + (model or "<default>") + "\\n")
                # 'probe_fail_model' mode: fail only when --model matches PROBE_FAIL_MODEL env
                if mode == "probe_fail_model":
                    bad = os.environ.get("PROBE_FAIL_MODEL", "")
                    if model and model == bad:
                        sys.stderr.write("mock claude simulated 503 for " + model + "\\n")
                        sys.exit(1)
                sys.stdout.write("OK\\n")
                sys.exit(0)
            # 'fail' / 'ok' / destructive modes: probe always passes so existing
            # tests keep their analyzer_failed/organizer_failed semantics.
            is_org = "现在开始整理共享记忆目录" in prompt
            role = "organizer" if is_org else "analyzer"
            with open({str(self.call_log)!r}, "a", encoding="utf-8") as f:
                f.write(role + "\\n")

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
        if getattr(self, "_probe_fail_model", None):
            env["PROBE_FAIL_MODEL"] = self._probe_fail_model
        if extra:
            env.update(extra)
        return env

    def _run_always_on(
        self,
        args: list[str] | None = None,
        extra_env: dict | None = None,
        script: Path = ALWAYS_ON_SH,
        via_shell: bool = False,
    ) -> subprocess.CompletedProcess:
        env = self._base_env(extra_env)
        if via_shell or script != ALWAYS_ON_SH:
            cmd = ["/bin/bash", str(script), *(args or [])]
            return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = dream_run.main(list(args or []))
        finally:
            os.environ.clear()
            os.environ.update(saved)
        return subprocess.CompletedProcess(["dream_run.py", *(args or [])], rc, out_buf.getvalue(), err_buf.getvalue())

    def _read_status(self) -> dict:
        status_path = self.kb_dir / ".dream" / "last-auto-run.json"
        return json.loads(status_path.read_text(encoding="utf-8"))

    def _claude_call_count(self) -> int:
        if not self.call_log.is_file():
            return 0
        return len([ln for ln in self.call_log.read_text(encoding="utf-8").splitlines() if ln.strip()])

    def _probe_lines(self) -> list[str]:
        if not self.call_log.is_file():
            return []
        return [ln for ln in self.call_log.read_text(encoding="utf-8").splitlines() if ln.startswith("probe:")]

    def _probe_call_count(self) -> int:
        return len(self._probe_lines())

    def _analyzer_org_call_count(self) -> int:
        """Count only analyzer/organizer invocations (model-preflight probes excluded)."""
        if not self.call_log.is_file():
            return 0
        return len(
            [
                ln
                for ln in self.call_log.read_text(encoding="utf-8").splitlines()
                if ln.strip() in ("analyzer", "organizer")
            ]
        )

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

        calls_after_open = self._analyzer_org_call_count()
        self.assertEqual(calls_after_open, 2)
        # each failing run probed the model once before spending analyzer tokens
        self.assertEqual(self._probe_call_count(), 2)

        # Subsequent normal run without --force -> CIRCUIT_OPEN, rc=0, runner NOT called
        r3 = self._run_always_on()
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assertIn(
            "CIRCUIT_OPEN consecutive_failures=2 max=2 last_status=analyzer_failed — fix root cause then run --reset-breaker or --force",
            r3.stdout,
        )
        self.assertEqual(self._claude_call_count(), calls_after_open + 2)

        # --dry-run while open also prints CIRCUIT_OPEN and exits 0
        r4 = self._run_always_on(["--dry-run"])
        self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
        self.assertIn("CIRCUIT_OPEN consecutive_failures=2 max=2 last_status=analyzer_failed", r4.stdout)
        self.assertEqual(self._claude_call_count(), calls_after_open + 2)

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
        for fname in ("validate.py", "export_sessions.py", "dream_io.py", "dream_config.py", "dream_sim.py", "dream_yaml.py", "dream_env.sh", "dream_ledger.py", "dream_run.py", "dream_http_chat.py", "dream_store.py", "dream_compiler.py"):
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

            sub.add_parser("stale-active")

            args = p.parse_args()
            kb = pathlib.Path(args.kb_dir)
            snap_root = kb / ".dream" / "snapshots"

            if args.cmd == "stale-active":
                sys.exit(0)  # stub never has stale snapshots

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

        # Verify exact call sequence:
        #   stale-active (startup cleanup probe) -> snapshot -> check-diff
        #   (--max-shrink-ratio --apply-salvage) -> undo (--force)
        calls = [json.loads(ln) for ln in gov_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 4, calls)
        self.assertIn("stale-active", calls[0])
        self.assertIn("snapshot", calls[1])
        self.assertIn("check-diff", calls[2])
        self.assertIn("--max-shrink-ratio", calls[2])
        self.assertIn("0.25", calls[2])
        self.assertIn("--apply-salvage", calls[2])
        self.assertIn("undo", calls[3])
        self.assertIn("--force", calls[3])

        # Verify dream_gate.sh forwards history / undo / salvage even WITHOUT state.json
        (self.kb_dir / ".dream" / "state.json").unlink()
        for sub_args, expected in (
            (["history", "--limit", "3"], "HISTORY_OK limit=3"),
            (["salvage", "list"], "SALVAGE_OK list"),
            (["undo", "--run-id", calls[1][calls[1].index("--run-id") + 1], "--force"], "UNDO_OK"),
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
        r = self._run_always_on(extra_env={"MAX_CONSECUTIVE_FAILURES": "5"}, via_shell=True)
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
    # 8. S1 + H9: ANALYZER_CONCURRENCY=2 with missing/invalid pending files prunes cleanly
    # ------------------------------------------------------------------
    def test_concurrent_analyzer_all_missing_pending_files_no_unbound_variable(self):
        self._install_mock_claude("ok")
        missing_pending = ["2026-12-02-missing-1.txt", "../escape.txt", "2026-12-02-missing-2.txt"]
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
        self.assertEqual(r.returncode, 0, combined)
        self.assertNotIn("unbound variable", combined.lower(), combined)
        # H9: pruned before burning preflight/analyzer tokens and without tripping breaker
        self.assertEqual(self._probe_call_count(), 0)
        self.assertEqual(self._analyzer_org_call_count(), 0)

        st = self._read_status()
        self.assertEqual(st["status"], "idle_empty_export")
        self.assertEqual(st["consecutive_failures"], 0)

        pending_after = json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8"))
        self.assertEqual(pending_after, [])

    # ------------------------------------------------------------------
    # Model preflight: a dead organizer model must abort BEFORE spending
    # analyzer tokens / creating a snapshot; pending.json must stay intact.
    # ------------------------------------------------------------------
    def _install_mock_claude_probe_fail(self, bad_model: str) -> None:
        self._install_mock_claude("probe_fail_model")
        self._probe_fail_model = bad_model

    def test_model_preflight_failure_aborts_before_analyzer_and_counts_toward_breaker(self):
        self._install_mock_claude("probe_fail_model")
        r = self._run_always_on(
            extra_env={
                "ANALYZER_MODEL": "good-fast",
                "ORGANIZER_MODEL": "dead-model",
                "PROBE_FAIL_MODEL": "dead-model",
            }
        )
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, combined)
        self.assertIn("MODEL_PROBE_FAIL role=organizer model=dead-model", combined)
        self.assertIn("model preflight failed", combined)
        # no analyzer / organizer token spent, no snapshot taken
        self.assertEqual(self._analyzer_org_call_count(), 0)
        self.assertFalse((self.kb_dir / ".dream" / "history" / "runs").exists() and any((self.kb_dir / ".dream" / "history" / "runs").iterdir()))
        # pending.json untouched
        self.assertEqual(json.loads((self.kb_dir / ".dream" / "pending.json").read_text(encoding="utf-8")), [SAMPLE_TRANSCRIPT_NAME])
        # status records which model failed and counts toward breaker
        st = self._read_status()
        self.assertEqual(st["status"], "model_unavailable")
        self.assertEqual(st["consecutive_failures"], 1)
        self.assertEqual(st["model_probe"]["organizer"], "fail")
        self.assertEqual(st["model_probe"]["analyzer"], "ok")

    def test_model_preflight_same_model_is_probed_once_and_success_proceeds(self):
        self._install_mock_claude("ok")
        r = self._run_always_on(extra_env={"ANALYZER_MODEL": "same", "ORGANIZER_MODEL": "same"})
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, combined)
        probes = self._probe_lines()
        self.assertEqual(probes, ["probe:same"], probes)
        # analyzer + organizer really ran after the probe passed
        self.assertEqual(self._analyzer_org_call_count(), 2)
        self.assertEqual(self._read_status()["status"], "success")

    def test_analyzer_http_runner_requires_model_before_any_token(self):
        # analyzer=http 缺 ANALYZER_MODEL 必须在 dry-run 之前被拒，且不污染 status
        self._install_mock_claude("ok")
        r = self._run_always_on(extra_env={"ANALYZER_RUNNER": "http", "ANALYZER_MODEL": ""})
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, combined)
        self.assertIn("ANALYZER_RUNNER=http requires ANALYZER_MODEL", combined)
        self.assertEqual(self._probe_call_count(), 0)
        self.assertFalse((self.kb_dir / ".dream" / "last-auto-run.json").exists())

    def test_organizer_http_runner_uses_http_probe_and_sandboxed_tool_loop(self):
        # organizer=http：探针带 tools schema，真跑通过 tool_calls 实际落盘改文件；analyzer 仍走 claude
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        hits: list[str] = []
        org_called = {"n": 0}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8", errors="replace"))
                body = json.dumps(payload, ensure_ascii=False)
                is_probe = "AGENT_DREAM_PREFLIGHT_PROBE" in body
                if is_probe:
                    hits.append("probe_tools" if "tools" in payload else "probe_no_tools")
                    resp = {"choices": [{"message": {"content": "OK"}}]}
                else:
                    org_called["n"] += 1
                    hits.append(f"call_{org_called['n']}")
                    if org_called["n"] == 1:
                        # 第 1 轮调用沙箱 edit_file，实际给 rules.md 增补一行（避免触发缩减拦截）
                        resp = {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "tc_org_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "edit_file",
                                                    "arguments": json.dumps(
                                                        {
                                                            "path": "projects/demo/rules.md",
                                                            "old_string": "## Latency Tuning Details",
                                                            "new_string": "## Latency Tuning Details\n- Verified via sandboxed HTTP organizer tool loop.",
                                                        }
                                                    ),
                                                },
                                            }
                                        ],
                                    }
                                }
                            ]
                        }
                    else:
                        resp = {"choices": [{"message": {"content": '{"index_entries": 1, "changes": ["updated rules"]}'}}]}
                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = HTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            self._install_mock_claude("ok")
            r = self._run_always_on(
                extra_env={
                    "ORGANIZER_RUNNER": "http",
                    "ORGANIZER_MODEL": "auto/glm-5.3",
                    "DREAM_HTTP_URL": f"http://127.0.0.1:{port}/v1/chat/completions",
                }
            )
        finally:
            srv.shutdown()
            srv.server_close()
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, combined)
        self.assertIn("organizer=http/auto/glm-5.3", combined)
        self.assertEqual(self._probe_lines(), ["probe:<default>"], combined)
        self.assertEqual([ln for ln in self.call_log.read_text(encoding="utf-8").splitlines() if ln == "organizer"], [])
        self.assertEqual(hits, ["probe_tools", "call_1", "call_2"])
        self.assertIn(
            "Verified via sandboxed HTTP organizer tool loop.",
            (self.kb_dir / "projects" / "demo" / "rules.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(self._read_status()["status"], "success")

    def test_preflight_dedup_key_includes_runner_not_only_model(self):
        # analyzer=claude/shared 与 organizer=http/shared 模型名相同但 runner 不同，两者都必须探测
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        http_probes: list[str] = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n).decode("utf-8", errors="replace")
                if "AGENT_DREAM_PREFLIGHT_PROBE" in body:
                    http_probes.append("probe")
                    resp = {"choices": [{"message": {"content": "OK"}}]}
                else:
                    resp = {"choices": [{"message": {"content": "done"}}]}
                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = HTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            self._install_mock_claude("ok")
            r = self._run_always_on(
                extra_env={
                    "ANALYZER_RUNNER": "claude",
                    "ORGANIZER_RUNNER": "http",
                    "ANALYZER_MODEL": "shared-model",
                    "ORGANIZER_MODEL": "shared-model",
                    "DREAM_HTTP_URL": f"http://127.0.0.1:{port}/v1/chat/completions",
                }
            )
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._probe_lines(), ["probe:shared-model"])
        self.assertEqual(http_probes, ["probe"])

    def test_both_analyzer_and_organizer_on_http_runner_end_to_end(self):
        # analyzer=http + organizer=http 全程不依赖 claude，通过沙箱工具循环完成读/改/落盘
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        stage_calls = {"probe": 0, "analyzer": 0, "organizer": 0}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8", errors="replace"))
                msgs = payload.get("messages") or []
                first_user = next((m.get("content", "") for m in msgs if m.get("role") == "user"), "")
                has_tool_reply = any(m.get("role") == "tool" for m in msgs)
                if "AGENT_DREAM_PREFLIGHT_PROBE" in first_user:
                    stage_calls["probe"] += 1
                    resp = {"choices": [{"message": {"content": "OK"}}]}
                elif "现在开始整理共享记忆目录" in first_user:
                    stage_calls["organizer"] += 1
                    resp = {"choices": [{"message": {"content": '{"index_entries": 1, "changes": []}'}}]}
                else:
                    stage_calls["analyzer"] += 1
                    if not has_tool_reply:
                        resp = {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "tc_a1",
                                                "type": "function",
                                                "function": {
                                                    "name": "edit_file",
                                                    "arguments": json.dumps(
                                                        {
                                                            "path": "projects/demo/rules.md",
                                                            "old_string": "## Latency Tuning Details",
                                                            "new_string": "## Latency Tuning Details\n- Added by full-HTTP analyzer.",
                                                        }
                                                    ),
                                                },
                                            }
                                        ],
                                    }
                                }
                            ]
                        }
                    else:
                        resp = {"choices": [{"message": {"content": '{"summary": "analyzed via http"}'}}]}
                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = HTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            self._install_mock_claude("fail")  # 若误调 claude 会直接失败
            r = self._run_always_on(
                extra_env={
                    "ANALYZER_RUNNER": "http",
                    "ORGANIZER_RUNNER": "http",
                    "ANALYZER_MODEL": "fast-http",
                    "ORGANIZER_MODEL": "strong-http",
                    "DREAM_HTTP_URL": f"http://127.0.0.1:{port}/v1/chat/completions",
                }
            )
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._claude_call_count(), 0)
        self.assertEqual(stage_calls["probe"], 2)
        self.assertEqual(stage_calls["analyzer"], 2)
        self.assertEqual(stage_calls["organizer"], 1)
        self.assertIn(
            "Added by full-HTTP analyzer.",
            (self.kb_dir / "projects" / "demo" / "rules.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(self._read_status()["status"], "success")

    def test_model_preflight_can_be_disabled(self):
        self._install_mock_claude("ok")
        r = self._run_always_on(
            extra_env={
                "ORGANIZER_MODEL": "dead-model",
                "PROBE_FAIL_MODEL": "dead-model",
                "DREAM_PREFLIGHT_MODELS": "0",
            }
        )
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, combined)
        self.assertIn("model preflight disabled", combined)
        self.assertEqual(self._probe_call_count(), 0)
        self.assertEqual(self._read_status()["status"], "success")

    def test_status_highlights_failed_model_probe(self):
        self._install_mock_claude("probe_fail_model")
        self._run_always_on(
            extra_env={
                "ORGANIZER_MODEL": "dead-model",
                "PROBE_FAIL_MODEL": "dead-model",
            }
        )
        r = self._run_always_on(["--status"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PREFLIGHT: on", r.stdout)
        self.assertIn("MODEL_PROBE: analyzer=ok, organizer=fail  <-- FAILED: organizer", r.stdout)

    def test_interrupted_run_snapshot_is_rolled_back_on_next_start(self):
        """Simulate a run killed externally after snapshot+analyzer but before any
        write_status: the next start must detect the stale active snapshot, roll it
        back (restoring the KB), and only then proceed."""
        self._install_mock_claude("ok")
        # 1) previous "good" run finishes normally so status timestamp is set
        r0 = self._run_always_on()
        self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
        rules_path = self.kb_dir / "projects" / "demo" / "rules.md"
        original_rules = rules_path.read_text(encoding="utf-8")

        # 2) simulate an interrupted run: backdate last-auto-run.json by 5s instead of sleeping,
        #    take a snapshot NEWER than status, then mutate the KB like a half-finished analyzer
        status_path = self.kb_dir / ".dream" / "last-auto-run.json"
        st_prev = json.loads(status_path.read_text(encoding="utf-8"))
        st_prev["timestamp"] = (datetime.datetime.now().astimezone() - datetime.timedelta(seconds=5)).isoformat(timespec="seconds")
        status_path.write_text(json.dumps(st_prev, indent=2) + "\n", encoding="utf-8")
        run_id = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S") + "-interrupted"
        gov = REAL_GOVERNANCE_PY
        snap = subprocess.run(
            ["python3", str(gov), "--kb-dir", str(self.kb_dir), "snapshot", "--run-id", run_id],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(snap.returncode, 0, snap.stdout + snap.stderr)
        rules_path.write_text(original_rules + "\nHalf-finished analyzer edit.\n", encoding="utf-8")
        half_note = self.kb_dir / "projects" / "demo" / "half-done.md"
        half_note.write_text(
            "---\nname: half-done\ndescription: half\nmetadata:\n  source_document: 2026-12-02-sample.txt\n"
            "  source_quote: \"Always verify checksums before truncating write-ahead logs.\"\n"
            "  valid_from: 2026-12-02\n  confidence: high\n---\nHalf done.\n",
            encoding="utf-8",
        )
        stale = subprocess.run(
            ["python3", str(gov), "--kb-dir", str(self.kb_dir), "stale-active"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(stale.stdout.split(), [run_id], stale.stdout + stale.stderr)

        # 3) next start: with no pending and no new sessions the run would be IDLE,
        #    but stale cleanup must still happen BEFORE the idle exit (otherwise a
        #    half-finished KB could linger forever on a quiet day).
        self._install_mock_claude("ok")
        r = self._run_always_on(extra_env={"MIN_HOURS": "0"})
        combined = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, combined)
        self.assertIn("Stale snapshot cleanup", combined)
        self.assertIn(f"run_id={run_id} (rolling back)", combined)
        self.assertIn("IDLE below-threshold", combined)
        self.assertEqual(rules_path.read_text(encoding="utf-8"), original_rules)
        self.assertFalse(half_note.exists())
        # cleanup on the idle path must not spend any model tokens
        self.assertEqual(self._probe_call_count(), 1)  # only the r0 probe
        self.assertEqual(self._analyzer_org_call_count(), 2)  # only r0's analyzer+organizer
        self.assertEqual(self._read_status()["status"], "idle_below_threshold")
        self.assertIn(f"stale-cleanup run_id={run_id}", (self.kb_dir / ".dream" / "logs" / "stale-cleanup.log").read_text(encoding="utf-8"))

        # 4) a second start must find nothing stale and do nothing
        r2 = self._run_always_on(extra_env={"MIN_HOURS": "0"})
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertNotIn("Stale snapshot cleanup", r2.stdout + r2.stderr)

    # ------------------------------------------------------------------
    # 13. Phase 2: runs.jsonl ledger + persistent last_success across idle
    # ------------------------------------------------------------------
    def test_ledger_runs_jsonl_and_persistent_last_success_across_idle(self):
        self._install_mock_claude("ok")
        r_ok = self._run_always_on()
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

        st_ok = self._read_status()
        self.assertEqual(st_ok["status"], "success")
        self.assertIn("last_success", st_ok)
        ok_run_id = st_ok["last_success"]["run_id"]
        self.assertTrue(ok_run_id)

        ledger_path = self.kb_dir / ".dream" / "runs.jsonl"
        self.assertTrue(ledger_path.is_file(), "runs.jsonl must be created on successful run")
        rows = [json.loads(ln) for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "success")
        self.assertEqual(rows[0]["run_id"], ok_run_id)
        self.assertFalse(rows[0]["rolled_back"])
        self.assertIn("stage_sec", rows[0])

        # 随后一次 idle_interval 不得覆盖 last_success，且 --status 展示 LAST_OK
        r_idle = self._run_always_on(extra_env={"MIN_HOURS": "999"})
        self.assertEqual(r_idle.returncode, 0, r_idle.stdout + r_idle.stderr)
        st_idle = self._read_status()
        self.assertEqual(st_idle["status"], "idle_interval")
        self.assertEqual(st_idle["last_success"]["run_id"], ok_run_id)

        r_status = self._run_always_on(args=["--status"])
        self.assertEqual(r_status.returncode, 0, r_status.stdout + r_status.stderr)
        self.assertIn("LAST_OK:", r_status.stdout)
        self.assertIn(ok_run_id, r_status.stdout)

        # 空白状态文件下 --status 不得报 NameError 崩溃
        (self.kb_dir / ".dream" / "last-auto-run.json").unlink()
        r_fresh = self._run_always_on(args=["--status"])
        self.assertEqual(r_fresh.returncode, 0, r_fresh.stdout + r_fresh.stderr)
        self.assertIn("BREAKER: closed", r_fresh.stdout)


if __name__ == "__main__":
    unittest.main()
