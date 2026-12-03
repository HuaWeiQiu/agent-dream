"""dream_dashboard 的回归：write_config 白名单/注入防护/嵌套替换；collect() 只读。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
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

    def _vals(self) -> dict:
        return {m.group(1): m.group(2) for m in __import__("re").finditer(r':=([^}]*)\}"', self.env.read_text(encoding="utf-8"))} if False else dd._distill_config(self.kb)

    def test_replaces_plain_and_nested_values_in_place(self) -> None:
        r = dd.write_config(self.kb, {"ORGANIZER_RUNNER": "http", "ORGANIZER_MODEL": "auto/glm-5.3", "ANALYZER_CONCURRENCY": "3"})
        self.assertEqual(sorted(r["changed"]), ["ANALYZER_CONCURRENCY", "ORGANIZER_MODEL", "ORGANIZER_RUNNER"])
        self.assertEqual(r["skipped"], [])
        text = self.env.read_text(encoding="utf-8")
        # 嵌套行被原地替换而不是追加第二行
        self.assertEqual(text.count(': "${ORGANIZER_RUNNER:='), 1)
        self.assertIn(': "${ORGANIZER_RUNNER:=http}"', text)
        self.assertIn(': "${ORGANIZER_MODEL:=auto/glm-5.3}"', text)
        self.assertIn(': "${ANALYZER_CONCURRENCY:=3}"', text)
        # 备份存在
        self.assertTrue(Path(r["backup"]).is_file())

    def test_rejects_injection_non_whitelist_and_bad_types(self) -> None:
        before_baks = list(self.env.parent.glob("always-on.env.bak-*"))
        r = dd.write_config(
            self.kb,
            {
                "ANALYZER_MODEL": 'x"$(rm -rf /)',        # 双引号/$ 注入
                "ORGANIZER_MODEL": "glm-5.3\nrm -rf /",   # ASCII 换行注入
                "DREAM_HTTP_URL": "file:///etc/passwd",   # 非 http(s) scheme
                "DREAM_HTTP_KEY": "a\u2028b",             # Unicode 行分隔符（splitlines 会裂行）
                "KB_DIR": "/tmp",                         # 非白名单
                "ORGANIZER_RUNNER": " nonsense",          # 非法 runner
                "ANALYZER_CONCURRENCY": "٢",              # 非 ASCII 数字
                "MIN_HOURS": 12,                          # 非字符串
                "MAX_SESSIONS": "</script><img src=x>",   # HTML/XSS 标签
            },
        )
        self.assertEqual(r["changed"], [])
        self.assertIsNone(r["backup"])
        self.assertEqual(
            sorted(r["skipped"]),
            [
                "ANALYZER_CONCURRENCY",
                "ANALYZER_MODEL",
                "DREAM_HTTP_KEY",
                "DREAM_HTTP_URL",
                "KB_DIR",
                "MAX_SESSIONS",
                "MIN_HOURS",
                "ORGANIZER_MODEL",
                "ORGANIZER_RUNNER",
            ],
        )
        # 全部被拒时不创建多余备份，且 env 未被污染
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
        self.assertEqual(
            sorted(r["changed"]),
            ["ANALYZER_MODEL", "ANALYZER_RUNNER", "DREAM_HTTP_URL", "DREAM_RUNNER"],
        )
        self.assertEqual(r["skipped"], [])
        text = self.env.read_text(encoding="utf-8")
        self.assertIn(': "${ANALYZER_RUNNER:=http}"', text)
        self.assertIn(': "${DREAM_RUNNER:=http}"', text)
        self.assertIn(': "${ANALYZER_MODEL:=provider/GLM 5.3}"', text)

    def test_post_config_csrf_host_and_content_type_guards(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from http.server import HTTPServer

        # 起一个真实 server 在随机空闲端口，验证 Host / Sec-Fetch-Site / Origin / Content-Type 防护
        srv_holder: list[HTTPServer] = []
        orig_http_server = __import__("http.server", fromlist=["HTTPServer"]).HTTPServer

        class CapturingServer(orig_http_server):
            def __init__(self, addr, handler):
                super().__init__(addr, handler)
                srv_holder.append(self)

        import http.server as hs

        orig = hs.HTTPServer
        hs.HTTPServer = CapturingServer
        t = threading.Thread(target=dd._serve, args=(self.kb, 0, False), daemon=True)
        try:
            t.start()
            import time

            for _ in range(50):
                if srv_holder:
                    break
                time.sleep(0.02)
            self.assertTrue(srv_holder, "dashboard server did not start")
            srv = srv_holder[0]
            port = srv.server_port
            url = f"http://127.0.0.1:{port}/api/config"

            # 1) 跨站 Origin 必须 403
            req1 = urllib.request.Request(
                url,
                data=b'{"ANALYZER_MODEL":"evil"}',
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm1:
                urllib.request.urlopen(req1, timeout=5)
            self.assertEqual(cm1.exception.code, 403)
            cm1.exception.close()

            # 2) text/plain（绕过 CORS 预检的 simple request）必须 415
            req2 = urllib.request.Request(
                url,
                data=b'{"ANALYZER_MODEL":"evil"}',
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm2:
                urllib.request.urlopen(req2, timeout=5)
            self.assertEqual(cm2.exception.code, 415)
            cm2.exception.close()

            # 3) Sec-Fetch-Site: cross-site 必须 403
            req_sfs = urllib.request.Request(
                url,
                data=b'{"ANALYZER_MODEL":"evil"}',
                headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm_sfs:
                urllib.request.urlopen(req_sfs, timeout=5)
            self.assertEqual(cm_sfs.exception.code, 403)
            cm_sfs.exception.close()

            # 4) 非法 Host（DNS Rebinding）必须 403
            req_host = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status.json",
                headers={"Host": f"attacker.example:{port}"},
                method="GET",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm_host:
                urllib.request.urlopen(req_host, timeout=5)
            self.assertEqual(cm_host.exception.code, 403)
            cm_host.exception.close()

            # 5) 同源 Origin + application/json 正常 200
            req3 = urllib.request.Request(
                url,
                data=b'{"ANALYZER_CONCURRENCY":"4"}',
                headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
                method="POST",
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

    def test_collect_is_readonly(self) -> None:
        before = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        snap = dd.collect(self.kb)
        after = sorted((p, p.stat().st_mtime_ns) for p in self.kb.rglob("*") if p.is_file())
        self.assertEqual(before, after)
        self.assertEqual(snap["config"]["default_runner"], "claude")
        self.assertEqual(snap["config"]["analyzer"]["model"], "glm-5.3-flash")
        self.assertEqual(snap["health"]["light"], "gray")  # 无 last-auto-run

    def test_lock_held_last_success_and_runs_jsonl_merge(self) -> None:
        import dream_ledger

        # 1) .dream/.run.lock 需校验 PID 存活（死 PID 视作残留锁而非正在运行）
        self.assertFalse(dd._lock_held(self.kb))
        lock_dir = self.kb / ".dream" / ".run.lock"
        lock_dir.mkdir()
        (lock_dir / "pid").write_text(str(os.getpid()), encoding="utf-8")
        self.assertTrue(dd._lock_held(self.kb))
        (lock_dir / "pid").write_text("99999999", encoding="utf-8")
        self.assertFalse(dd._lock_held(self.kb))
        (lock_dir / "pid").unlink()
        lock_dir.rmdir()

        # 2) last_success 持久化后，即便当前状态为 idle_interval，_last_productive 仍返回上次成功
        sp = self.kb / ".dream" / "last-auto-run.json"
        dream_ledger.write_status(
            sp,
            "success",
            "analyzed 1 file",
            extra={"run_id": "2026-12-03-010000", "analyzed_ok": 1, "duration_sec": 35, "usage": {"total_tokens": 5000}},
            now_iso="2026-12-03T01:00:00+08:00",
        )
        dream_ledger.write_status(
            sp,
            "idle_interval",
            "hours_since=2 < min=20",
            now_iso="2026-12-03T03:30:00+08:00",
        )
        # 3) runs.jsonl 写入一条成功 + 一条无快照的前置失败（model_unavailable）
        dream_ledger.append_run(
            self.kb,
            {
                "run_id": "2026-12-03-010000",
                "status": "success",
                "duration_sec": 35,
                "stage_sec": {"preflight": 3, "analyze": 20, "organize": 10, "validate": 1, "govern": 1},
                "usage": {"total_tokens": 5000, "cost_usd": 0.02},
                "rolled_back": False,
            },
        )
        dream_ledger.append_run(
            self.kb,
            {
                "run_id": "2026-12-03-040000",
                "status": "model_unavailable",
                "duration_sec": 4,
                "rolled_back": False,
            },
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


if __name__ == "__main__":
    unittest.main()
