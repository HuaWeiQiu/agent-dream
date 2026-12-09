"""dream_dashboard 与 shell 脚本回归：write_config/C1 XSS+CSP+0o600/M2/M3/H10/M5/collect 只读与缓存。"""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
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

    def test_replaces_plain_and_nested_values_in_place_with_0600_perms(self) -> None:
        r = dd.write_config(self.kb, {"ORGANIZER_RUNNER": "http", "ORGANIZER_MODEL": "auto/glm-5.3", "ANALYZER_CONCURRENCY": "3"})
        self.assertEqual(sorted(r["changed"]), ["ANALYZER_CONCURRENCY", "ORGANIZER_MODEL", "ORGANIZER_RUNNER"])
        self.assertEqual(r["skipped"], [])
        text = self.env.read_text(encoding="utf-8")
        self.assertEqual(text.count(': "${ORGANIZER_RUNNER:='), 1)
        self.assertIn(': "${ORGANIZER_RUNNER:=http}"', text)
        self.assertIn(': "${ORGANIZER_MODEL:=auto/glm-5.3}"', text)
        self.assertIn(': "${ANALYZER_CONCURRENCY:=3}"', text)
        bak = Path(r["backup"])
        self.assertTrue(bak.is_file())
        # C1: always-on.env 与 .bak-* 均强制 0o600
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)

    def test_rejects_injection_non_whitelist_and_bad_types(self) -> None:
        before_baks = list(self.env.parent.glob("always-on.env.bak-*"))
        r = dd.write_config(
            self.kb,
            {
                "ANALYZER_MODEL": 'x"$(rm -rf /)',
                "ORGANIZER_MODEL": "glm-5.3\nrm -rf /",
                "DREAM_HTTP_URL": "file:///etc/passwd",
                "DREAM_HTTP_KEY": "a\u2028b",
                "KB_DIR": "/tmp",
                "ORGANIZER_RUNNER": " nonsense",
                "ANALYZER_CONCURRENCY": "٢",
                "MIN_HOURS": 12,
                "MAX_SESSIONS": "</script><img src=x>",
            },
        )
        self.assertEqual(r["changed"], [])
        self.assertIsNone(r["backup"])
        self.assertEqual(
            sorted(r["skipped"]),
            [
                "ANALYZER_CONCURRENCY", "ANALYZER_MODEL", "DREAM_HTTP_KEY", "DREAM_HTTP_URL",
                "KB_DIR", "MAX_SESSIONS", "MIN_HOURS", "ORGANIZER_MODEL", "ORGANIZER_RUNNER",
            ],
        )
        self.assertEqual(list(self.env.parent.glob("always-on.env.bak-*")), before_baks)
        text = self.env.read_text(encoding="utf-8")
        self.assertNotIn("rm -rf", text)
        self.assertNotIn("KB_DIR", text)

    def test_allows_analyzer_http_runner_and_spaced_model_id(self) -> None:
        r = dd.write_config(
            self.kb,
            {
                "ANALYZER_RUNNER": "http",
                "DREAM_RUNNER": "http",
                "ANALYZER_MODEL": "provider/GLM 5.3",
                "DREAM_HTTP_URL": "http://127.0.0.1:3425/v1/chat/completions",
            },
        )
        self.assertEqual(sorted(r["changed"]), ["ANALYZER_MODEL", "ANALYZER_RUNNER", "DREAM_HTTP_URL", "DREAM_RUNNER"])
        self.assertEqual(r["skipped"], [])
        text = self.env.read_text(encoding="utf-8")
        self.assertIn(': "${ANALYZER_RUNNER:=http}"', text)
        self.assertIn(': "${DREAM_RUNNER:=http}"', text)
        self.assertIn(': "${ANALYZER_MODEL:=provider/GLM 5.3}"', text)

    def test_m3_allows_empty_string_reset_for_runner_model_and_key(self) -> None:
        r = dd.write_config(
            self.kb,
            {"ANALYZER_RUNNER": "", "ORGANIZER_RUNNER": "", "ANALYZER_MODEL": "", "DREAM_HTTP_KEY": ""},
        )
        self.assertEqual(sorted(r["changed"]), ["ANALYZER_MODEL", "ANALYZER_RUNNER", "DREAM_HTTP_KEY", "ORGANIZER_RUNNER"])
        self.assertEqual(r["skipped"], [])
        cfg = dd._distill_config(self.kb)
        self.assertEqual(cfg["analyzer"]["model"], "")
        self.assertEqual(cfg["analyzer"]["explicit"], "")
        self.assertEqual(cfg["analyzer"]["runner"], "claude")

    def test_post_config_csrf_host_content_type_and_c1_csp_headers(self) -> None:
        import http.server as hs
        import urllib.error
        import urllib.request

        srv_holder: list[hs.HTTPServer] = []
        orig = hs.HTTPServer

        class CapturingServer(orig):
            def __init__(self, addr, handler):
                super().__init__(addr, handler)
                srv_holder.append(self)

            def serve_forever(self, poll_interval: float = 0.01) -> None:
                super().serve_forever(poll_interval=0.01)

        def run_server() -> None:
            with redirect_stdout(io.StringIO()):
                dd._serve(self.kb, 0, False)

        hs.HTTPServer = CapturingServer
        t = threading.Thread(target=run_server, daemon=True)
        try:
            t.start()
            for _ in range(100):
                if srv_holder:
                    break
                time.sleep(0.005)
            self.assertTrue(srv_holder, "dashboard server did not start")
            srv = srv_holder[0]
            port = srv.server_port
            url = f"http://127.0.0.1:{port}/api/config"

            # C1: GET / 返回严格 CSP 头并内置 escHtml 防 XSS
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                csp = resp.headers.get("Content-Security-Policy", "")
                self.assertIn("default-src 'self'", csp)
                self.assertIn("base-uri 'none'", csp)
                self.assertIn("frame-ancestors 'none'", csp)
                body = resp.read().decode("utf-8")
                self.assertIn("const escHtml", body)
                self.assertIn("renderProjects('kbProjects'", body)

            # 1) 跨站 Origin 必须 403
            req1 = urllib.request.Request(
                url, data=b'{"ANALYZER_MODEL":"evil"}',
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm1:
                urllib.request.urlopen(req1, timeout=5)
            self.assertEqual(cm1.exception.code, 403)
            cm1.exception.close()

            # 2) text/plain 必须 415
            req2 = urllib.request.Request(
                url, data=b'{"ANALYZER_MODEL":"evil"}', headers={"Content-Type": "text/plain"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm2:
                urllib.request.urlopen(req2, timeout=5)
            self.assertEqual(cm2.exception.code, 415)
            cm2.exception.close()

            # 3) Sec-Fetch-Site: cross-site 必须 403
            req_sfs = urllib.request.Request(
                url, data=b'{"ANALYZER_MODEL":"evil"}',
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm_sfs:
                urllib.request.urlopen(req_sfs, timeout=5)
            self.assertEqual(cm_sfs.exception.code, 403)
            cm_sfs.exception.close()

            # 4) 非法 Host 必须 403
            req_host = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status.json", headers={"Host": f"attacker.example:{port}"}, method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm_host:
                urllib.request.urlopen(req_host, timeout=5)
            self.assertEqual(cm_host.exception.code, 403)
            cm_host.exception.close()

            # 5) 同源 Origin + application/json 正常 200
            req3 = urllib.request.Request(
                url, data=b'{"ANALYZER_CONCURRENCY":"4"}',
                headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}, method="POST",
            )
            with urllib.request.urlopen(req3, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["changed"], ["ANALYZER_CONCURRENCY"])
            self.assertIn(': "${ANALYZER_CONCURRENCY:=4}"', self.env.read_text(encoding="utf-8"))
            srv.shutdown()
            t.join(timeout=3)
        finally:
            hs.HTTPServer = orig

    def test_appends_when_key_missing(self) -> None:
        r = dd.write_config(self.kb, {"MIN_HOURS": "24"})
        self.assertEqual(r["changed"], ["MIN_HOURS"])
        self.assertIn(': "${MIN_HOURS:=24}"', self.env.read_text(encoding="utf-8"))

    def test_collect_is_readonly_and_zero_notes_safe(self) -> None:
        (self.kb / "projects" / "empty-proj").mkdir(parents=True)
        before = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        snap = dd.collect(self.kb)
        after = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        self.assertEqual(before, after)
        self.assertEqual(snap["config"]["default_runner"], "claude")
        self.assertEqual(snap["config"]["analyzer"]["model"], "glm-5.3-flash")
        self.assertEqual(snap["health"]["light"], "gray")
        # M3: notes_total == 0 安全，前端模板做除零保护
        self.assertEqual(snap["kb"]["notes_total"], 0)
        self.assertEqual(snap["kb"]["projects"], [{"project": "empty-proj", "notes": 0}])
        self.assertIn("K.notes_total > 0 ?", dd.HTML)

    def test_m2_iso_age_and_m3_launchd_parsing_and_ttl_cache(self) -> None:
        # M2: Python 3.9 安全解析 Z 与 naive ISO 时间
        self.assertIsInstance(dd._iso_age_minutes("2026-06-01T12:00:00Z"), float)
        self.assertIsInstance(dd._iso_age_minutes("2026-06-01T12:00:00"), float)
        self.assertIsNone(dd._iso_age_minutes("bad-iso"))

        # M3: 负 LastExitStatus 与 L195 运算符优先级修复
        plist_out = '{\n\t"PID" = 1234;\n\t"LastExitStatus" = -15;\n}'
        self.assertEqual(dd._parse_launchd_output(plist_out), {"loaded": True, "pid": 1234, "last_exit": -15})
        tab_out = '-\t-9\tcom.agent-dream.always-on " = comment'
        self.assertEqual(dd._parse_launchd_output(tab_out), {"loaded": True, "pid": None, "last_exit": "-9"})

        # TTL 缓存：--serve 模式下 30s 内只调用一次 launchctl
        dd._LAUNCHD_CACHE["ts"], dd._LAUNCHD_CACHE["val"] = 0.0, None
        fake = subprocess.CompletedProcess(["launchctl"], 0, stdout='{"PID": 77, "LastExitStatus": 0}', stderr="")
        with mock.patch("dream_dashboard.subprocess.run", return_value=fake) as m_run:
            first = dd._launchd_state(use_cache=True)
            second = dd._launchd_state(use_cache=True)
            self.assertEqual(first, {"loaded": True, "pid": 77, "last_exit": 0})
            self.assertEqual(second, first)
            self.assertEqual(m_run.call_count, 1)

    def test_lock_held_last_success_and_runs_jsonl_merge(self) -> None:
        import dream_ledger

        self.assertFalse(dd._lock_held(self.kb))
        lock_dir = self.kb / ".dream" / ".run.lock"
        lock_dir.mkdir()
        (lock_dir / "pid").write_text(str(os.getpid()), encoding="utf-8")
        self.assertTrue(dd._lock_held(self.kb))
        (lock_dir / "pid").write_text("99999999", encoding="utf-8")
        self.assertFalse(dd._lock_held(self.kb))
        (lock_dir / "pid").unlink()
        lock_dir.rmdir()

        sp = self.kb / ".dream" / "last-auto-run.json"
        dream_ledger.write_status(
            sp, "success", "analyzed 1 file",
            extra={"run_id": "2026-12-03-010000", "analyzed_ok": 1, "duration_sec": 35, "usage": {"total_tokens": 5000}},
            now_iso="2026-12-03T01:00:00+08:00",
        )
        dream_ledger.write_status(sp, "idle_interval", "hours_since=2 < min=20", now_iso="2026-12-03T03:30:00+08:00")
        dream_ledger.append_run(
            self.kb,
            {
                "run_id": "2026-12-03-010000", "status": "success", "duration_sec": 35,
                "stage_sec": {"preflight": 3, "analyze": 20, "organize": 10, "validate": 1, "govern": 1},
                "usage": {"total_tokens": 5000, "cost_usd": 0.02}, "rolled_back": False,
            },
        )
        dream_ledger.append_run(
            self.kb,
            {"run_id": "2026-12-03-040000", "status": "model_unavailable", "duration_sec": 4, "rolled_back": False},
        )
        snap = dd.collect(self.kb)
        self.assertEqual(snap["last_productive"]["run_id"], "2026-12-03-010000")
        self.assertEqual(snap["last_productive"]["duration_sec"], 35)
        self.assertEqual(snap["last_success"]["run_id"], "2026-12-03-010000")
        run_ids = [r["run_id"] for r in snap["runs"]]
        self.assertIn("2026-12-03-040000", run_ids)
        self.assertIn("2026-12-03-010000", run_ids)
        ok_row = [r for r in snap["runs"] if r["run_id"] == "2026-12-03-010000"][0]
        self.assertEqual(ok_row["duration_sec"], 35)
        self.assertEqual(ok_row["usage"]["total_tokens"], 5000)

    def test_compiler_summary_mode_toggle_and_quarantine_http_endpoints(self) -> None:
        import http.server as hs
        import urllib.error
        import urllib.request
        import dream_compiler

        # 1) write_config accepts valid DREAM_DISTILL_MODE and rejects invalid values
        self.assertEqual(dd.write_config(self.kb, {"DREAM_DISTILL_MODE": "compiler"})["changed"], ["DREAM_DISTILL_MODE"])
        self.assertEqual(dd._distill_config(self.kb)["distill_mode"], "compiler")
        bad = dd.write_config(self.kb, {"DREAM_DISTILL_MODE": "evil"})
        self.assertEqual(bad["changed"], [])
        self.assertEqual(bad["skipped"], ["DREAM_DISTILL_MODE"])

        # 2) Seed a quarantined patch, fix its transcript, and exercise /api/quarantine/replay + /dismiss
        tr_dir = self.kb / ".dream" / "transcripts"
        tr_dir.mkdir(parents=True, exist_ok=True)
        (self.kb / "_index.md").write_text("# 项目知识库索引\n\n## 项目: demo\n", encoding="utf-8")
        (tr_dir / "t1.txt").write_text("初始内容\n", encoding="utf-8")
        dream_compiler.compile_patch_batch(
            self.kb,
            {
                "version": 1,
                "patches": [
                    {
                        "op": "upsert_note",
                        "target": "projects/demo/q-dash.md",
                        "name": "q-dash",
                        "description": "Dashboard 重放测试",
                        "type": "decision",
                        "confidence": "high",
                        "valid_from": "2026-12-03",
                        "source_document": "t1.txt",
                        "source_quote": "补充后的可验证引文内容。",
                        "body": "## 面板重放\n\n已通过。\n",
                    },
                    {"op": "bad_op", "target": "projects/demo/drop-me.md"},
                ],
            },
            run_id="dash-q-1",
        )
        snap = dd.collect(self.kb)
        self.assertEqual(snap["compiler"]["mode"], "compiler")
        self.assertEqual(snap["compiler"]["quarantine"]["total_items"], 2)

        # Fix transcript so item #0 can be replayed
        (tr_dir / "t1.txt").write_text("初始内容\n补充后的可验证引文内容。\n", encoding="utf-8")

        srv_holder: list = []
        orig = hs.HTTPServer

        class CapturingServer(orig):
            def __init__(self, addr, handler):
                super().__init__(addr, handler)
                srv_holder.append(self)

            def serve_forever(self, poll_interval: float = 0.01) -> None:
                super().serve_forever(poll_interval=0.01)

        def run_server() -> None:
            with redirect_stdout(io.StringIO()):
                dd._serve(self.kb, 0, False)

        hs.HTTPServer = CapturingServer
        t = threading.Thread(target=run_server, daemon=True)
        try:
            t.start()
            for _ in range(100):
                if srv_holder:
                    break
                time.sleep(0.005)
            srv = srv_holder[0]
            port = srv.server_port
            hdrs = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}

            # Cross-origin replay must be rejected (403)
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/quarantine/replay",
                data=json.dumps({"run_id": "dash-q-1", "index": 0, "dry_run": True}).encode(),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(cm.exception.code, 403)
            cm.exception.close()

            # Dry-run replay returns diff and leaves quarantine untouched
            req_dry = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/quarantine/replay",
                data=json.dumps({"run_id": "dash-q-1", "index": 0, "dry_run": True}).encode(),
                headers=hdrs, method="POST",
            )
            with urllib.request.urlopen(req_dry, timeout=5) as resp:
                d_dry = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d_dry["ok"])
                self.assertEqual(d_dry["result"]["applied"], 1)
                self.assertEqual(len(d_dry["result"]["diffs"]), 1)
                self.assertEqual(d_dry["compiler"]["quarantine"]["total_items"], 2)

            # Real replay writes file and shrinks quarantine to 1
            req_rp = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/quarantine/replay",
                data=json.dumps({"run_id": "dash-q-1", "index": 0, "dry_run": False}).encode(),
                headers=hdrs, method="POST",
            )
            with urllib.request.urlopen(req_rp, timeout=5) as resp:
                d_rp = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(d_rp["result"]["applied"], 1)
                self.assertEqual(d_rp["compiler"]["quarantine"]["total_items"], 1)
            self.assertTrue((self.kb / "projects" / "demo" / "q-dash.md").is_file())

            # Dismiss remaining item clears quarantine completely
            req_dm = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/quarantine/dismiss",
                data=json.dumps({"run_id": "dash-q-1", "index": 1}).encode(),
                headers=hdrs, method="POST",
            )
            with urllib.request.urlopen(req_dm, timeout=5) as resp:
                d_dm = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(d_dm["result"]["dismissed_items"], 1)
                self.assertEqual(d_dm["compiler"]["quarantine"]["total_items"], 0)

            srv.shutdown()
            t.join(timeout=3)
        finally:
            hs.HTTPServer = orig

    def test_inline_dashboard_js_parses_cleanly(self) -> None:
        import re, shutil

        m = re.search(r"<script>(.*)</script>", dd.HTML, re.DOTALL)
        self.assertIsNotNone(m)
        assert m is not None
        js = m.group(1).replace("__DATA__", "{}")
        # Never allow raw unescaped newline inside single-quoted JS string literals
        self.assertNotIn("'\n'", js)
        node = shutil.which("node")
        if node:
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=True) as fh:
                fh.write(js)
                fh.flush()
                r = subprocess.run([node, "--check", fh.name], capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, f"Dashboard inline JS syntax error:\n{r.stderr}")


class ShellScriptsSecurityAndEdgeCaseTestCase(unittest.TestCase):
    """H10 (dream.sh), M2 (dream_gate.sh), M5 (install_launchd.sh & bootstrap.sh) 回归测试。"""

    def test_h10_dream_sh_rejects_traversal_and_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "kb"
            (kb / ".dream").mkdir(parents=True)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_pat = "github_pat_" + "A1B2C3D4E5F6G7H8I9J0K1L2"
            alma = bin_dir / "alma"
            alma.write_text(
                f"#!/bin/sh\necho 'TOKEN={fake_pat}'\necho 'END OF MESSAGE PAGES'\n",
                encoding="utf-8",
            )
            alma.chmod(0o755)
            env = {**os.environ, "KB_DIR": str(kb), "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

            for bad_tid in ("../evil", "a/b", ".."):
                r = subprocess.run(["/bin/bash", str(TOOLS_DIR / "dream.sh"), bad_tid], env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(r.returncode, 2, f"{bad_tid}: {r.stdout}{r.stderr}")
                self.assertIn("invalid thread-id", r.stderr)

            ok = subprocess.run(["/bin/bash", str(TOOLS_DIR / "dream.sh"), "tid_ok-1.0"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            files = list((kb / ".dream" / "transcripts").glob("*-tid_ok-1.0.txt"))
            self.assertEqual(len(files), 1)
            body = files[0].read_text(encoding="utf-8")
            self.assertIn("[REDACTED:GH_PAT]", body)
            self.assertNotIn(fake_pat, body)

    def test_m2_dream_gate_handles_z_and_naive_last_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / ".dream").mkdir(parents=True)
            (kb / ".dream" / "pending.json").write_text("[]", encoding="utf-8")
            env = {**os.environ, "KB_DIR": str(kb), "MIN_HOURS": "20"}
            for ts in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00"):
                (kb / ".dream" / "state.json").write_text(json.dumps({"last_run": ts}), encoding="utf-8")
                r = subprocess.run(["/bin/bash", str(TOOLS_DIR / "dream_gate.sh"), "check"], env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(r.returncode, 0, f"{ts}: {r.stdout}{r.stderr}")
                self.assertTrue(r.stdout.startswith("RUN "), r.stdout)

    def test_m5_install_launchd_handles_octal_08_09_and_xml_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home & user"
            kb = root / "kb & notes"
            bin_dir = root / "bin"
            for d in (home, kb, bin_dir):
                d.mkdir(parents=True)
            fake_launchctl = bin_dir / "launchctl"
            fake_launchctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_launchctl.chmod(0o755)
            env = {**os.environ, "HOME": str(home), "KB_DIR": str(kb), "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
            r = subprocess.run(
                ["/bin/bash", str(TOOLS_DIR / "install_launchd.sh"), "install", "08", "09"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("daily at 08:09", r.stdout)
            plist_path = home / "Library" / "LaunchAgents" / "com.agent-dream.always-on.plist"
            parsed = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(parsed["StartCalendarInterval"], {"Hour": 8, "Minute": 9})
            self.assertEqual(parsed["EnvironmentVariables"]["KB_DIR"], str(kb))
            self.assertIn("&amp;", plist_path.read_text(encoding="utf-8"))

    def test_m5_bootstrap_quotes_claude_hooks_and_passes_custom_kb_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "fakehome"
            (home / ".claude").mkdir(parents=True)
            custom_kb = root / "my custom kb"
            env = {**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
            r = subprocess.run(
                ["/bin/bash", str(TOOLS_DIR / "bootstrap.sh"), "--kb-dir", str(custom_kb)],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            prompt_cmd = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
            read_cmd = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
            brain_py = str(TOOLS_DIR / "dream_brain.py")
            self.assertEqual(prompt_cmd, f'python3 "{brain_py}" --kb-dir "{custom_kb}" hook')
            self.assertEqual(read_cmd, f'python3 "{brain_py}" --kb-dir "{custom_kb}" hook-read')
            self.assertEqual(stat.S_IMODE((custom_kb / ".dream" / "always-on.env").stat().st_mode), 0o600)

    def test_sim_decide_endpoint_and_negative_ledger_in_collect(self) -> None:
        import dream_sim

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / "meta").mkdir(parents=True, exist_ok=True)
            (kb / "meta" / "sim-proposals.md").write_text(
                "---\nname: sim-proposals\ndescription: ledger\n---\n\n"
                "### SIM-2026-12-04-09: Test Negative Rollback\n"
                "- **status**: `accepted` (2026-12-04)\n"
                "- **target_harness**: `rules/test.md`\n"
                "- **actual_outcome**: (待回填)\n",
                encoding="utf-8",
            )
            snap0 = dd.collect(kb)
            self.assertEqual(snap0["sim"]["open_count"], 1)
            self.assertEqual(len(snap0["sim"]["negative_entries"]), 0)

            dream_sim.decide_sim_proposal(
                kb, "SIM-2026-12-04-09", status="rejected", lesson="误报率过高不采纳"
            )
            snap1 = dd.collect(kb)
            self.assertEqual(snap1["sim"]["open_count"], 0)
            self.assertEqual(len(snap1["sim"]["negative_entries"]), 1)
            self.assertIn("误报率过高", snap1["sim"]["negative_entries"][0]["reason"])

    def test_graph_data_and_note_content_sandbox(self) -> None:
        import dream_brain

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / ".dream").mkdir(parents=True)
            (kb / ".dream" / "secret.md").write_text("SECRET_DO_NOT_READ", encoding="utf-8")
            (kb / "projects" / "demo" / "alpha.md").write_text(
                "---\nname: alpha\ndescription: Alpha node\nmetadata:\n  type: military-rule\n"
                "  valid_from: 2026-12-01\n  confidence: high\n---\nLinks [[beta]].\n",
                encoding="utf-8",
            )
            (kb / "projects" / "demo" / "beta.md").write_text(
                "---\nname: beta\ndescription: Beta node\nmetadata:\n  type: decision\n"
                "  valid_from: 2026-12-01\n  confidence: high\n---\nBody beta.\n",
                encoding="utf-8",
            )
            # Without brain.db, graph_data stays strictly read-only and returns empty
            self.assertEqual(dd.graph_data(kb)["stats"]["living"], 0)
            self.assertFalse((kb / ".dream" / "brain.db").exists())
            self.assertFalse((kb / ".dream" / "runtime.db").exists())

            dream_brain.build_brain_graph(kb)
            g = dd.graph_data(kb)
            self.assertEqual(g["stats"]["living"], 2)
            self.assertFalse((kb / ".dream" / "runtime.db").exists())
            self.assertEqual(len(g["edges"]), 1)
            self.assertEqual(g["edges"][0]["kind"], "wikilink")

            # note_content returns valid note and blocks traversal / .dream
            ok = dd.note_content(kb, "projects/demo/alpha.md")
            self.assertIsNotNone(ok)
            assert ok is not None
            self.assertIn("Links [[beta]].", ok["content"])
            self.assertIsNone(dd.note_content(kb, ".dream/secret.md"))
            self.assertIsNone(dd.note_content(kb, "../outside.md"))
            self.assertIsNone(dd.note_content(kb, "/etc/passwd"))

    def test_notes_of_skips_fences_and_parses_fullwidth_colon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            kb.mkdir(parents=True)
            (kb / "_index.md").write_text(
                "# 索引\n## 项目：demo\n```markdown\n- [[fake-in-fence]] — ignore\n```\n- [[real-note]] — 真实摘要\n",
                encoding="utf-8",
            )
            self.assertEqual(dd.notes_of(kb, "demo"), [{"slug": "real-note", "one_liner": "真实摘要"}])

    def test_p2_dashboard_collect_telemetry_sim_audit_and_hygiene(self) -> None:
        from array import array
        import sqlite3
        import time
        import dream_brain
        import dream_store

        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / "projects" / "demo").mkdir(parents=True)
            (kb / "meta").mkdir(parents=True)
            (kb / "projects" / "demo" / "old-orphan.md").write_text(
                "---\nname: old-orphan\ndescription: Old orphan\nmetadata:\n  type: note\n  valid_from: 2026-01-01\n  confidence: low\n---\nOld.\n",
                encoding="utf-8",
            )
            (kb / "projects" / "demo" / "sim-a.md").write_text(
                "---\nname: sim-a\ndescription: A\nmetadata:\n  type: decision\n  valid_from: 2026-12-08\n  confidence: high\n---\nA.\n",
                encoding="utf-8",
            )
            (kb / "projects" / "demo" / "sim-b.md").write_text(
                "---\nname: sim-b\ndescription: B\nmetadata:\n  type: decision\n  valid_from: 2026-12-08\n  confidence: high\n---\nB.\n",
                encoding="utf-8",
            )
            old_ts = time.time() - (45 * 86400)
            os.utime(kb / "projects" / "demo" / "old-orphan.md", (old_ts, old_ts))
            (kb / "meta" / "sim-proposals.md").write_text(
                "---\nname: sim-proposals\ndescription: s\n---\n\n"
                "### SIM-2026-12-01-01: Dash Audit\n- **status**: `accepted` (2026-12-01)\n- **problem_pattern**: test\n- **actual_outcome**: (待回填)\n",
                encoding="utf-8",
            )
            dream_brain.build_brain_graph(kb)
            # Inject mock normalized vectors into brain.db
            vec_bytes = array("f", [1.0, 0.0, 0.0]).tobytes()
            conn = sqlite3.connect(str(kb / ".dream" / "brain.db"))
            try:
                rows = dict(conn.execute("SELECT slug, id FROM nodes").fetchall())
                for slug in ("sim-a", "sim-b"):
                    conn.execute(
                        "INSERT OR REPLACE INTO node_vectors(node_id, model, embed_hash, dim, vec) VALUES (?, 'm', 'h', 3, ?)",
                        (rows[slug], sqlite3.Binary(vec_bytes)),
                    )
                conn.commit()
            finally:
                conn.close()
            dream_store.record_recall_event(kb, source="mcp", query_preview="q1", recalled_slugs=["sim-a"], top1_score=0.9, elapsed_ms=10.0)

            snap = dd.collect(kb)
            self.assertEqual(snap["recall_telemetry"]["total_recalls"], 1)
            self.assertEqual(snap["sim"]["audit"]["open_count"], 1)
            hyg = snap["kb"]["hygiene"]
            self.assertEqual(hyg["cold_orphans_count"], 1)
            self.assertEqual(hyg["cold_orphans"][0]["slug"], "old-orphan")
            self.assertEqual(hyg["similar_pairs_count"], 1)
            self.assertEqual({hyg["similar_pairs"][0]["slug_a"], hyg["similar_pairs"][0]["slug_b"]}, {"sim-a", "sim-b"})


if __name__ == "__main__":
    unittest.main()
