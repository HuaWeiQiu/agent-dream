#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for tools/dream_store.py (SQLite WAL runtime store, auto-migration, concurrency, mirror toggle, RO dashboard)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dream_config  # noqa: E402
import dream_dashboard  # noqa: E402
import dream_ledger  # noqa: E402
import dream_store  # noqa: E402


class DreamStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = Path(self.tmp.name) / "kb"
        (self.kb / ".dream").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_all_legacy_files(self) -> None:
        dream = self.kb / ".dream"
        (dream / "state.json").write_text(
            json.dumps({
                "last_run": "2026-12-01T03:30:00+08:00",
                "min_deferred_mtime": "2026-12-01T01:00:00+08:00",
                "deferred_keys": ["claude:sess-d1"],
                "deferred_paths": {"claude:sess-d1": "/tmp/d1.jsonl"},
                "sessions": {
                    "claude:s1": {"turn_count": 12, "sha256": "abc123", "project_hint": "demo"},
                    "codex:s2": {"turn_count": 5, "sha256": "def456", "project_hint": "core"},
                },
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        (dream / "pending.json").write_text(
            json.dumps(["2026-12-01-a.txt", "2026-12-01-b.txt"]) + "\n",
            encoding="utf-8",
        )
        (dream / "last-auto-run.json").write_text(
            json.dumps({
                "timestamp": "2026-12-02T03:30:00+08:00",
                "status": "success",
                "message": "distilled 2 transcripts",
                "consecutive_failures": 0,
                "circuit_open": False,
                "last_success": {"run_id": "2026-12-02-033000", "timestamp": "2026-12-02T03:30:00+08:00", "status": "success"},
            }) + "\n",
            encoding="utf-8",
        )
        (dream / "runs.jsonl").write_text(
            json.dumps({"run_id": "r1", "timestamp": "2026-12-01T03:30:00+08:00", "status": "success"}) + "\n"
            + "{corrupt-line\n"
            + json.dumps({"run_id": "r2", "timestamp": "2026-12-02T03:30:00+08:00", "status": "partial_success"}) + "\n",
            encoding="utf-8",
        )
        (dream / "brain_activity.json").write_text(
            json.dumps({
                "nodes": {"wal-rule": {"count": 3, "strength": 2.76, "last_accessed": "2026-12-01T10:00:00+08:00"}},
                "coactivations": {"alpha|wal-rule": {"count": 2, "strength": 1.84, "last_coactivated": "2026-12-01T10:00:00+08:00"}},
                "mined_transcripts": ["t1.txt", "t2.txt"],
                "last_pruned": "2026-12-01",
            }) + "\n",
            encoding="utf-8",
        )
        (dream / "salvage.json").write_text(
            json.dumps({
                "version": 1,
                "entries": {
                    "deadbeef01": {"hash": "deadbeef01", "state": "candidate", "run_id": "r1", "rel": "lessons/a.md", "line": "禁止跳过校验"},
                },
            }) + "\n",
            encoding="utf-8",
        )
        (dream / "history").mkdir(parents=True, exist_ok=True)
        (dream / "history" / "index.json").write_text(
            json.dumps({
                "version": 1,
                "runs": [
                    {"run_id": "r1", "created_at": "2026-12-01T03:30:00Z", "state": "committed", "undone": False, "added": ["a.md"]},
                    {"run_id": "r2", "created_at": "2026-12-02T03:30:00Z", "state": "committed", "undone": False, "added": ["b.md"]},
                ],
            }) + "\n",
            encoding="utf-8",
        )
        sess_dir = dream / "session_activations"
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "sess-legacy.json").write_text(
            json.dumps({"session_id": "sess-legacy", "updated_at": "2026-12-02T12:00:00+08:00", "slugs": ["alpha", "wal-rule"]}),
            encoding="utf-8",
        )

    def test_legacy_json_auto_migration_all_7_stores(self) -> None:
        self._seed_all_legacy_files()
        self.assertFalse(dream_store.db_path(self.kb).exists())

        # Lazy auto-migration on load for every store
        st = dream_store.load_state(self.kb)
        self.assertTrue(dream_store.db_path(self.kb).is_file())
        self.assertEqual(st["last_run"], "2026-12-01T03:30:00+08:00")
        self.assertEqual(st["deferred_keys"], ["claude:sess-d1"])
        self.assertEqual(st["deferred_paths"], {"claude:sess-d1": "/tmp/d1.jsonl"})
        self.assertEqual(st["sessions"]["claude:s1"]["turn_count"], 12)
        self.assertEqual(st["sessions"]["codex:s2"]["sha256"], "def456")

        self.assertEqual(dream_store.load_pending(self.kb), ["2026-12-01-a.txt", "2026-12-01-b.txt"])
        self.assertEqual(dream_store.load_status(self.kb)["status"], "success")
        self.assertEqual([r["run_id"] for r in dream_store.read_runs(self.kb, limit=10)], ["r2", "r1"])

        act = dream_store.load_activity(self.kb)
        self.assertEqual(act["nodes"]["wal-rule"]["count"], 3)
        self.assertAlmostEqual(act["coactivations"]["alpha|wal-rule"]["strength"], 1.84, places=4)
        self.assertEqual(act["mined_transcripts"], ["t1.txt", "t2.txt"])
        self.assertEqual(act["last_pruned"], "2026-12-01")

        salv = dream_store.load_salvage(self.kb)
        self.assertIn("deadbeef01", salv["entries"])
        self.assertEqual(salv["entries"]["deadbeef01"]["line"], "禁止跳过校验")

        hist = dream_store.load_history_index(self.kb)
        self.assertEqual([r["run_id"] for r in hist["runs"]], ["r1", "r2"])

        # Verify SQLite WAL mode & schema_version=1 directly
        conn = sqlite3.connect(str(dream_store.db_path(self.kb)))
        try:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            sv = conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0]
            self.assertEqual(jm.lower(), "wal")
            self.assertEqual(sv, "1")
        finally:
            conn.close()

    def test_pure_sqlite_mode_zero_legacy_json_written(self) -> None:
        with mock.patch.dict(os.environ, {"DREAM_LEGACY_JSON_MIRROR": "0"}):
            # 1. state
            dream_store.save_state(self.kb, {
                "last_run": "2026-12-03T03:30:00+08:00",
                "min_deferred_mtime": "2026-12-03T02:00:00+08:00",
                "deferred_keys": ["claude:k1"],
                "deferred_paths": {"claude:k1": "/tmp/k1.jsonl"},
                "sessions": {"claude:k2": {"turn_count": 4, "sha256": "xyz"}},
            })
            # 2. pending
            dream_store.save_pending(self.kb, ["x.txt", "y.txt", "x.txt"])
            # 3. status (via dream_ledger.write_status)
            sp = self.kb / ".dream" / "last-auto-run.json"
            self.assertFalse(dream_ledger.write_status(sp, "success", "ok", extra={"run_id": "run-1", "analyzed_ok": 2}, now_iso="2026-12-03T03:30:00+08:00"))
            # 4. runs (rolling cap)
            for i in range(5):
                dream_store.append_run(self.kb, {"run_id": f"run-{i}", "status": "success"}, max_entries=3)
            # 5. activity & session_reads
            dream_store.save_activity(self.kb, {
                "nodes": {"n1": {"count": 1, "strength": 1.0, "last_accessed": "2026-12-03T01:00:00+08:00"}},
                "coactivations": {},
                "mined_transcripts": ["m1.txt"],
                "last_pruned": "2026-12-03",
            })
            dream_store.reinforce_activity_atomic(self.kb, ["n1", "n2"], "2026-12-03T04:00:00+08:00")
            seen = dream_store.record_session_read(self.kb, "s-pure", "n1", "2026-12-03T04:00:00+08:00")
            seen2 = dream_store.record_session_read(self.kb, "s-pure", "n2", "2026-12-03T04:01:00+08:00")
            # 6. salvage
            dream_store.save_salvage(self.kb, {"version": 1, "entries": {"h1": {"hash": "h1", "state": "candidate", "line": "必须校验"}}})
            # 7. snapshots
            dream_store.save_history_index(self.kb, {"version": 1, "runs": [{"run_id": "run-1", "created_at": "2026-12-03T03:30:00Z", "state": "committed", "undone": False}]})

            # Assert ZERO legacy JSON/JSONL files were created!
            for rel in ("state.json", "pending.json", "last-auto-run.json", "runs.jsonl", "brain_activity.json", "salvage.json", "history/index.json"):
                self.assertFalse((self.kb / ".dream" / rel).exists(), f"Legacy mirror must NOT be written when DREAM_LEGACY_JSON_MIRROR=0: {rel}")

            # Verify full roundtrip
            self.assertEqual(dream_store.load_state(self.kb)["sessions"]["claude:k2"]["turn_count"], 4)
            self.assertEqual(dream_store.load_pending(self.kb), ["x.txt", "y.txt"])
            self.assertEqual(dream_store.load_status(self.kb)["last_success"]["run_id"], "run-1")
            self.assertEqual([r["run_id"] for r in dream_store.read_runs(self.kb, limit=10)], ["run-4", "run-3", "run-2"])
            act = dream_store.load_activity(self.kb)
            self.assertEqual(act["nodes"]["n1"]["count"], 2)
            self.assertEqual(act["nodes"]["n2"]["count"], 1)
            self.assertEqual(act["coactivations"]["n1|n2"]["count"], 1)
            self.assertEqual(seen, ["n1"])
            self.assertEqual(seen2, ["n1", "n2"])
            self.assertIn("h1", dream_store.load_salvage(self.kb)["entries"])
            self.assertEqual(dream_store.load_history_index(self.kb)["runs"][0]["run_id"], "run-1")

            # Verify dashboard collect() reads pure SQLite store strictly read-only (zero mtime changes to runtime.db / legacy JSON / KB files)
            _ignored = {"runtime.db-shm", "runtime.db-wal"}
            before = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file() and p.name not in _ignored)
            snap = dream_dashboard.collect(self.kb)
            after = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file() and p.name not in _ignored)
            self.assertEqual(before, after)
            self.assertEqual(snap["health"]["status"], "success")
            self.assertEqual(snap["queue"]["pending"], 2)
            self.assertEqual(snap["kb"]["sessions_tracked"], 1)
            self.assertEqual(snap["last_success"]["run_id"], "run-1")
            self.assertTrue(any(r["run_id"] == "run-4" for r in snap["runs"]))

    def test_concurrent_reinforce_20_threads_and_multiprocess_zero_lost_updates(self) -> None:
        # 1) 20 concurrent threads (pure SQLite mode) -> 20 * 3 = 60 exact updates
        errors: list = []
        with mock.patch.dict(os.environ, {"DREAM_LEGACY_JSON_MIRROR": "0"}):
            def worker(idx: int) -> None:
                try:
                    for j in range(3):
                        dream_store.reinforce_activity_atomic(
                            self.kb, ["shared-a", "shared-b"], f"2026-12-03T05:{idx:02d}:{j:02d}+08:00",
                        )
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(errors, [])
        act = dream_store.load_activity(self.kb)
        self.assertEqual(act["nodes"]["shared-a"]["count"], 60)
        self.assertEqual(act["nodes"]["shared-b"]["count"], 60)
        self.assertAlmostEqual(act["nodes"]["shared-a"]["strength"], 60.0, places=4)
        self.assertEqual(act["coactivations"]["shared-a|shared-b"]["count"], 60)

        # 2) 10 concurrent OS processes hammering a brand-new cold runtime.db (with mirror enabled)
        mp_kb = Path(self.tmp.name) / "kb_mp"
        (mp_kb / ".dream").mkdir(parents=True)
        code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(TOOLS_DIR)!r}); "
            "import dream_store; "
            f"kb = Path({str(mp_kb)!r}); "
            "[dream_store.reinforce_activity_atomic(kb, ['proc-a', 'proc-b'], '2026-12-03T06:00:00+08:00') for _ in range(2)]"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(10)
        ]
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, f"subprocess failed: {out}{err}")

        mp_act = dream_store.load_activity(mp_kb)
        self.assertEqual(mp_act["nodes"]["proc-a"]["count"], 20)
        self.assertEqual(mp_act["nodes"]["proc-b"]["count"], 20)
        self.assertEqual(mp_act["coactivations"]["proc-a|proc-b"]["count"], 20)

    def test_external_legacy_json_edit_detection(self) -> None:
        # Initial write via dream_store (mirror enabled by default)
        dream_store.save_pending(self.kb, ["initial.txt"])
        self.assertEqual(dream_store.load_pending(self.kb), ["initial.txt"])

        # External script writes pending.json directly -> must be picked up!
        p_path = self.kb / ".dream" / "pending.json"
        p_path.write_text(json.dumps(["ext-1.txt", "ext-2.txt"]) + "\n", encoding="utf-8")
        # Bump mtime_ns explicitly in case filesystem tick matched
        st = p_path.stat()
        os.utime(p_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        self.assertEqual(dream_store.load_pending(self.kb), ["ext-1.txt", "ext-2.txt"])

        # Read-only mode must also see newer external legacy edit without mutating runtime.db!
        p_path.write_text(json.dumps(["ro-ext.txt"]) + "\n", encoding="utf-8")
        st2 = p_path.stat()
        os.utime(p_path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 2_000_000))
        db_mtime_before = dream_store.db_path(self.kb).stat().st_mtime_ns
        self.assertEqual(dream_store.load_pending(self.kb, readonly=True), ["ro-ext.txt"])
        self.assertEqual(dream_store.db_path(self.kb).stat().st_mtime_ns, db_mtime_before)

        # Under DREAM_LEGACY_JSON_MIRROR=0, saving new pending must NOT be overwritten by stale legacy file on next load
        with mock.patch.dict(os.environ, {"DREAM_LEGACY_JSON_MIRROR": "0"}):
            dream_store.save_pending(self.kb, ["sqlite-only.txt"])
            self.assertEqual(dream_store.load_pending(self.kb), ["sqlite-only.txt"])

    def test_cli_status_migrate_stats_and_config_key(self) -> None:
        self.assertIn("DREAM_LEGACY_JSON_MIRROR", dream_config.preserved_keys())
        self._seed_all_legacy_files()

        # 1) status before migration (read-only, must not create runtime.db)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = dream_store.main(["--kb-dir", str(self.kb), "status"])
        self.assertEqual(rc, 0)
        st_before = json.loads(buf.getvalue())
        self.assertFalse(st_before["db_exists"])
        self.assertFalse(dream_store.db_path(self.kb).exists())
        self.assertEqual(sorted(st_before["legacy_files_present"]), ["activity", "pending", "runs", "salvage", "snapshots", "state", "status"])

        # 2) migrate imports all 7 stores + session_activations
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = dream_store.main(["--kb-dir", str(self.kb), "migrate"])
        self.assertEqual(rc2, 0)
        mig = json.loads(buf2.getvalue())
        self.assertTrue(mig["db_exists"])
        self.assertEqual(mig["schema_version"], "1")
        self.assertEqual(mig["journal_mode"].lower(), "wal")
        self.assertEqual(mig["counts"]["sessions"], 2)
        self.assertEqual(mig["counts"]["pending"], 2)
        self.assertEqual(mig["counts"]["runs"], 2)
        self.assertEqual(mig["counts"]["activity_nodes"], 1)
        self.assertEqual(mig["counts"]["activity_coacts"], 1)
        self.assertEqual(mig["counts"]["mined_transcripts"], 2)
        self.assertEqual(mig["counts"]["session_reads"], 2)
        self.assertEqual(mig["counts"]["salvage"], 1)
        self.assertEqual(mig["counts"]["snapshots"], 2)

        # 3) stats via CLI subprocess
        r = subprocess.run(
            [sys.executable, str(TOOLS_DIR / "dream_store.py"), "--kb-dir", str(self.kb), "stats"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        stats = json.loads(r.stdout)
        self.assertTrue(stats["db_exists"])
        self.assertEqual(stats["counts"]["snapshots"], 2)

    def test_corrupt_legacy_json_does_not_wipe_runtime_db(self) -> None:
        dream_store.save_state(self.kb, {"last_run": "2026-12-03T00:00:00+00:00", "sessions": {"s1": {"path": "/a"}}})
        dream_store.save_pending(self.kb, ["keep-me.txt"])
        dream_store.append_run(self.kb, {"run_id": "r-keep", "status": "success"})

        # Corrupt all three legacy files with newer mtimes
        for rel, bad in (
            ("state.json", "{truncated"),
            ("pending.json", "[not-json"),
            ("runs.jsonl", "not-a-json-line\n{also-broken\n"),
        ):
            p = self.kb / ".dream" / rel
            p.write_text(bad, encoding="utf-8")
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

        # Both readonly=True and readonly=False must preserve valid SQLite data!
        for ro in (True, False):
            st_loaded = dream_store.load_state(self.kb, readonly=ro)
            self.assertEqual(st_loaded.get("last_run"), "2026-12-03T00:00:00+00:00", f"ro={ro}")
            self.assertIn("s1", st_loaded.get("sessions", {}), f"ro={ro}")
            self.assertEqual(dream_store.load_pending(self.kb, readonly=ro), ["keep-me.txt"], f"ro={ro}")
            runs = dream_store.read_runs(self.kb, limit=5, readonly=ro)
            self.assertEqual([r["run_id"] for r in runs], ["r-keep"], f"ro={ro}")

    def test_p1_recall_telemetry_events_and_read_attribution(self) -> None:
        # Empty DB summary stays strictly read-only
        s0 = dream_store.summarize_recall_telemetry(self.kb, days=7, readonly=True)
        self.assertEqual(s0["total_recalls"], 0)
        self.assertFalse(dream_store.db_path(self.kb).exists())

        dream_store.record_recall_event(
            self.kb, source="mcp", query_preview="hit query", cwd_branch="proj-a",
            hybrid_mode="hybrid", recalled_slugs=["note-a", "note-b"], top1_score=0.82, elapsed_ms=12.4,
        )
        dream_store.record_recall_event(
            self.kb, source="mcp", query_preview="miss query", cwd_branch="",
            hybrid_mode="bm25", recalled_slugs=[], top1_score=0.0, elapsed_ms=4.6,
        )
        self.assertTrue(dream_store.mark_recall_read(self.kb, "note-b"))
        self.assertFalse(dream_store.mark_recall_read(self.kb, "note-not-recalled"))

        s1 = dream_store.summarize_recall_telemetry(self.kb, days=7, readonly=True)
        self.assertEqual(s1["total_recalls"], 2)
        self.assertEqual(s1["hit_recalls"], 1)
        self.assertEqual(s1["zero_hit_count"], 1)
        self.assertEqual(s1["zero_hit_rate"], 0.5)
        self.assertEqual(s1["read_count"], 1)
        self.assertEqual(s1["conversion_rate"], 1.0)
        self.assertEqual(s1["zero_hit_queries"], [{"query": "miss query", "count": 1}])
        st = dream_store.store_stats(self.kb, readonly=True)
        self.assertEqual(st["schema_version"], "1")
        self.assertEqual(st["counts"]["recall_events"], 2)


if __name__ == "__main__":
    unittest.main()
