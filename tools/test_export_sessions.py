#!/usr/bin/env python3
import datetime
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import export_sessions  # noqa: E402


def write_jsonl(path: Path, records, mtime_dt: datetime.datetime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    ts = mtime_dt.timestamp()
    os.utime(path, (ts, ts))


class ExportSessionsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.kb = self.base / "kb"
        (self.kb / "projects" / "chat-app").mkdir(parents=True)
        (self.kb / ".dream").mkdir(parents=True)
        self.roots = {
            "claude": self.base / "claude_projects",
            "codex": self.base / "codex_sessions",
            "antigravity": self.base / "agy_brain",
            "kimi": self.base / "kimi_sessions",
            "dsh": self.base / "dsh_sessions",
            "zcode": self.base / "zcode_db.sqlite",
            "cursor": self.base / "cursor_projects",
        }
        for k, p in self.roots.items():
            if k != "zcode":
                p.mkdir(parents=True)
        self.now = datetime.datetime(2026, 11, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
        self.idle_time = self.now - datetime.timedelta(hours=2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dedup_cursor_delta_export_and_pending_queue(self):
        sess_path = self.roots["claude"] / "-Users-me-chat-adapter" / "s1.jsonl"
        recs = [
            {
                "type": "user",
                "timestamp": "2026-11-27T09:00:00Z",
                "sessionId": "s1",
                "cwd": "/Users/me/chat-adapter",
                "message": {"role": "user", "content": "排查发送延迟为什么冷启动会到 1.3 秒，帮忙看下连接池代码和日志。"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-11-27T09:01:00Z",
                "sessionId": "s1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": "定位完成：engine.group-wire 包装的是 send_batch，一条请求带全员，冷启动时连接池尚未预热导致首次 TLS+握手放大到 1.3s。建议预热连接并加 healthcheck 保活。测试中还注意不要把 sk-secret1234567890abcdef 打到日志里。",
                        }
                    ],
                },
            },
        ]
        write_jsonl(sess_path, recs, self.idle_time)
        (self.kb / ".dream" / "projects.json").write_text(
            json.dumps({"chat-adapter": "chat-app"}), encoding="utf-8"
        )

        # 1st export: succeeds, routes to projects/chat-app/, redacts secret, queues pending
        r1 = export_sessions.export_sessions(
            kb_dir=self.kb, sources=("claude",), roots=self.roots, now=self.now, min_chars=50
        )
        self.assertEqual(len(r1.exported), 1)
        item = r1.exported[0]
        self.assertEqual(item.project_hint, "chat-app")
        self.assertEqual(item.target_dir, "projects/chat-app/")
        txt = item.files[0].read_text(encoding="utf-8")
        self.assertIn("TARGET_DIR: projects/chat-app/", txt)
        self.assertIn("[REDACTED:SK_KEY]", txt)
        self.assertNotIn("sk-secret1234567890abcdef", txt)
        self.assertEqual(len(export_sessions.load_pending(self.kb)), 1)

        # 2nd export with bumped mtime but identical content: skipped by sha256 fingerprint!
        os.utime(sess_path, (self.idle_time.timestamp() + 60, self.idle_time.timestamp() + 60))
        r2 = export_sessions.export_sessions(
            kb_dir=self.kb, sources=("claude",), roots=self.roots, now=self.now, min_chars=50
        )
        self.assertEqual(len(r2.exported), 0)
        self.assertTrue(any(reason == "unchanged-fingerprint" for _, _, reason in r2.skipped))

        # 3rd export after 2 new turns appended: exports ONLY delta turns 3-4 with turn 2 anchor
        recs.extend(
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-27T09:30:00Z",
                    "sessionId": "s1",
                    "message": {"role": "user", "content": "预热方案上线压测结果如何？确认一下热态和冷态 P50 延迟数据。"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-27T09:31:00Z",
                    "sessionId": "s1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "压测验证通过：预热+healthcheck 保活后冷启动从 1.3s 降到 395ms，热态稳定在 389-409ms，快于基线。"}],
                    },
                },
            ]
        )
        write_jsonl(sess_path, recs, self.idle_time + datetime.timedelta(minutes=30))
        r3 = export_sessions.export_sessions(
            kb_dir=self.kb, sources=("claude",), roots=self.roots, now=self.now, min_chars=50
        )
        self.assertEqual(len(r3.exported), 1)
        delta_file = r3.exported[0].files[0]
        self.assertIn(".turns3-4.txt", delta_file.name)
        delta_txt = delta_file.read_text(encoding="utf-8")
        self.assertIn("[context-anchor]", delta_txt)
        self.assertIn("389-409ms", delta_txt)
        self.assertNotIn("排查发送延迟为什么冷启动", delta_txt)

        # Partial complete leaves 1 pending and does NOT advance last_run; completing last advances last_run
        rem1, adv1 = export_sessions.complete_pending(self.kb, [item.files[0].name])
        self.assertEqual(len(rem1), 1)
        self.assertFalse(adv1)
        rem2, adv2 = export_sessions.complete_pending(self.kb, [delta_file.name])
        self.assertEqual(rem2, [])
        self.assertTrue(adv2)

    def test_filters_self_distill_active_cooldown_error_only_and_ignore(self):
        # 1. Self-distillation session -> skipped
        write_jsonl(
            self.roots["claude"] / "p1" / "self.jsonl",
            [
                {
                    "type": "user",
                    "timestamp": "2026-11-27T09:00:00Z",
                    "sessionId": "self",
                    "message": {"role": "user", "content": "你是记忆维护与组织代理，请阅读 prompts/analyzer.zh.md 蒸馏这份 transcript。"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-11-27T09:01:00Z",
                    "sessionId": "self",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "好的，我将开始整理知识库目录并更新 _index.md。" * 10}]},
                },
            ],
            self.idle_time,
        )

        # 2. Active session within 30m cooldown -> skipped
        write_jsonl(
            self.roots["claude"] / "p2" / "active.jsonl",
            [
                {"type": "user", "timestamp": "2026-11-27T11:55:00Z", "sessionId": "active", "message": {"role": "user", "content": "正在进行的排查对话" * 30}},
                {"type": "assistant", "timestamp": "2026-11-27T11:56:00Z", "sessionId": "active", "message": {"role": "assistant", "content": [{"type": "text", "text": "还在排查中" * 30}]}},
            ],
            self.now - datetime.timedelta(minutes=5),
        )

        # 3. API error-only session (429) -> skipped
        write_jsonl(
            self.roots["claude"] / "p3" / "err429.jsonl",
            [
                {"type": "user", "timestamp": "2026-11-27T09:00:00Z", "sessionId": "err429", "message": {"role": "user", "content": "审查代码" * 40}},
                {"type": "assistant", "timestamp": "2026-11-27T09:00:05Z", "sessionId": "err429", "message": {"role": "assistant", "content": [{"type": "text", "text": "API Error: Request rejected (429) · 您已达到每周/每月使用上限"}]}},
            ],
            self.idle_time,
        )

        # 4. Ignored path via .dream/ignore -> skipped
        (self.kb / ".dream" / "ignore").write_text("# skip tmp\n/tmp/scratch\n", encoding="utf-8")
        write_jsonl(
            self.roots["claude"] / "p4" / "ignored.jsonl",
            [
                {"type": "user", "timestamp": "2026-11-27T09:00:00Z", "sessionId": "ignored", "cwd": "/tmp/scratch/demo", "message": {"role": "user", "content": "临时测试脚本内容" * 40}},
                {"type": "assistant", "timestamp": "2026-11-27T09:01:00Z", "sessionId": "ignored", "message": {"role": "assistant", "content": [{"type": "text", "text": "好的这是临时测试输出" * 40}]}},
            ],
            self.idle_time,
        )

        rep = export_sessions.export_sessions(
            kb_dir=self.kb, sources=("claude",), roots=self.roots, now=self.now, min_chars=50
        )
        self.assertEqual(rep.exported, [])
        reasons = {r for _, _, r in rep.skipped}
        self.assertIn("self-distillation", reasons)
        self.assertIn("api-error-only", reasons)
        self.assertIn("ignored-by-.dream/ignore", reasons)
        self.assertTrue(any(r.startswith("active-cooldown") for r in reasons))

    def test_auto_chunking_lookback_cap_and_token_budget(self):
        # Old session beyond 7-day lookback -> ignored even if last_run is 30 days ago
        (self.kb / ".dream" / "state.json").write_text(
            json.dumps({"last_run": "2026-10-01T00:00:00+00:00"}), encoding="utf-8"
        )
        write_jsonl(
            self.roots["antigravity"] / "old-conv" / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-01T00:00:00Z", "content": "很老的会话" * 50},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-01T00:01:00Z", "response": "很老的回复" * 50},
            ],
            self.now - datetime.timedelta(days=20),
        )

        # Large recent session -> auto-chunks into multiple .part1ofN files
        big_turns = []
        for i in range(8):
            big_turns.append(
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": f"2026-11-27T08:0{i}:00Z", "content": f"第 {i} 轮排查问题：" + ("详细日志上下文信息 " * 60)}
            )
            big_turns.append(
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": f"2026-11-27T08:0{i}:30Z", "response": f"第 {i} 轮结论：" + ("根因分析与验证步骤 " * 60)}
            )
        write_jsonl(
            self.roots["antigravity"] / "big-conv" / ".system_generated" / "logs" / "transcript.jsonl",
            big_turns,
            self.idle_time,
        )

        # Second recent session -> deferred when max_sessions=1
        write_jsonl(
            self.roots["antigravity"] / "second-conv" / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-27T07:00:00Z", "content": "第二个近期会话" * 40},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-27T07:01:00Z", "response": "第二个近期回复" * 40},
            ],
            self.idle_time - datetime.timedelta(hours=1),
        )

        rep = export_sessions.export_sessions(
            kb_dir=self.kb,
            sources=("antigravity",),
            roots=self.roots,
            now=self.now,
            max_bytes=4000,
            max_sessions=1,
            max_lookback_days=7,
            min_chars=50,
        )
        self.assertEqual(len(rep.exported), 1)
        self.assertEqual(rep.exported[0].session_id, "big-conv")
        self.assertGreater(len(rep.exported[0].files), 1)
        self.assertIn(".part1of", rep.exported[0].files[0].name)
        self.assertEqual(len(rep.deferred), 1)
        self.assertEqual(rep.deferred[0][1], "second-conv")

    def test_codex_fork_skips_parent_prefix_and_folds_tool_duplicates(self):
        # Parent session already recorded in state cursor with 2 turns
        (self.kb / ".dream" / "state.json").write_text(
            json.dumps(
                {
                    "last_run": "2026-11-26T00:00:00+00:00",
                    "sessions": {"codex:parent-1": {"turn_count": 2, "sha256": "abc"}},
                }
            ),
            encoding="utf-8",
        )
        write_jsonl(
            self.roots["codex"] / "2026" / "11" / "27" / "rollout-fork.jsonl",
            [
                {"type": "session_meta", "payload": {"session_id": "child-1", "forked_from_id": "parent-1", "cwd": "/tmp/proj"}},
                {"type": "response_item", "timestamp": "2026-11-27T08:00:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "父会话第一问"}]}},
                {"type": "response_item", "timestamp": "2026-11-27T08:01:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "父会话第一答"}]}},
                {"type": "response_item", "timestamp": "2026-11-27T09:00:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "分叉后的新问题：请验证 SQLite WAL 锁表现并输出日志"}]}},
                {"type": "response_item", "timestamp": "2026-11-27T09:00:10Z", "payload": {"type": "function_call_output", "output": "ok\nok\nok\nok\nok\ndone"}},
                {"type": "response_item", "timestamp": "2026-11-27T09:01:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "验证完成：WAL 模式下并发读取不再阻塞写事务，建议保持 synchronous=NORMAL。"}]}},
            ],
            self.idle_time,
        )

        rep = export_sessions.export_sessions(
            kb_dir=self.kb, sources=("codex",), roots=self.roots, now=self.now, min_chars=30
        )
        self.assertEqual(len(rep.exported), 1)
        out_txt = rep.exported[0].files[0].read_text(encoding="utf-8")
        self.assertIn("分叉后的新问题", out_txt)
        self.assertNotIn("父会话第一问", out_txt)
        self.assertIn("previous line repeated 4 more time(s)", out_txt)

    def test_kimi_dsh_and_zcode_parsers(self):
        # 1. Kimi Code wire.jsonl (including duplicate context.append_message + agent.message.appended)
        kpath = self.roots["kimi"] / "wd_chat-adapter_4ad1e22cc695" / "session_kimi1" / "agents" / "main" / "wire.jsonl"
        write_jsonl(
            kpath,
            [
                {"type": "runtime.set_binding", "workspaceId": "wd_chat-adapter_4ad1e22cc695", "time": 1795498099000},
                {"type": "context.append_message", "time": 1795498100000, "message": {"role": "user", "content": [{"type": "text", "text": "<system-reminder>\nignored"}]}},
                {"type": "context.append_message", "time": 1795498101000, "message": {"role": "user", "content": [{"type": "text", "text": "排查 Kimi Code 队列阻塞问题并核实锁顺序"}]}},
                {"type": "agent.message.appended", "time": 1795498101001, "message": {"message": {"role": "user", "content": [{"type": "text", "text": "排查 Kimi Code 队列阻塞问题并核实锁顺序"}]}}},
                {"type": "agent.message.appended", "time": 1795498105000, "message": {"message": {"role": "assistant", "content": [{"type": "think", "think": "hidden"}, {"type": "text", "text": "已核实根因：Send 与 Media 共用同一把队列锁，拆分车道后延迟从 900ms 降至 40ms。"}]}}},
            ],
            self.idle_time,
        )

        # 2. DeepSeek Harness session.v4.jsonl
        dpath = self.roots["dsh"] / "--Users-alice-gateway-svc--" / "session-dsh1" / "session.v4.jsonl"
        write_jsonl(
            dpath,
            [
                {"type": "session", "version": 4, "id": "session-dsh1", "cwd": "/Users/alice/gateway-svc", "delegationDepth": 0},
                {"type": "user/message", "time": 1795498200000, "data": {"content": [{"type": "text", "text": "复核 gateway-svc 的出口代理配置与并发边界"}]}},
                {"type": "assistant/message", "time": 1795498210000, "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "确认出口代理仅代理 LLM 流量且默认关闭，不要与系统 TUN 叠加使用。"}]}}},
            ],
            self.idle_time,
        )

        # 3. ZCode SQLite db
        zdb = self.roots["zcode"]
        conn = sqlite3.connect(zdb)
        conn.executescript(
            """
            CREATE TABLE session (id TEXT, directory TEXT, parent_id TEXT, time_updated INTEGER, time_deleted INTEGER);
            CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, sequence INTEGER, data TEXT);
            CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, sequence INTEGER, data TEXT);
            """
        )
        t_ms = int(self.idle_time.timestamp() * 1000)
        conn.execute("INSERT INTO session VALUES (?, ?, NULL, ?, NULL)", ("sess_z1", "/Users/alice/Projects/agent-dream", t_ms))
        conn.execute("INSERT INTO message VALUES ('m0', 'sess_z1', ?, 0, ?)", (t_ms, json.dumps({"role": "user", "metadata": {"visibility": "model-only"}})))
        conn.execute("INSERT INTO part VALUES ('p0', 'm0', 'sess_z1', ?, 0, ?)", (t_ms, json.dumps({"type": "text", "text": "synthetic date", "synthetic": True})))
        conn.execute("INSERT INTO message VALUES ('m1', 'sess_z1', ?, 1, ?)", (t_ms + 1000, json.dumps({"role": "user"})))
        conn.execute("INSERT INTO part VALUES ('p1', 'm1', 'sess_z1', ?, 0, ?)", (t_ms + 1000, json.dumps({"type": "text", "text": "设计多引擎 Agent 宿主架构与协议边界"})))
        conn.execute("INSERT INTO message VALUES ('m2', 'sess_z1', ?, 2, ?)", (t_ms + 2000, json.dumps({"role": "assistant"})))
        conn.execute("INSERT INTO part VALUES ('p2', 'm2', 'sess_z1', ?, 0, ?)", (t_ms + 2000, json.dumps({"type": "reasoning", "text": "internal thought"})))
        conn.execute("INSERT INTO part VALUES ('p3', 'm2', 'sess_z1', ?, 1, ?)", (t_ms + 2001, json.dumps({"type": "text", "text": "结论：通过轻量进程适配层保留各引擎原生能力，不强行统一内部状态机。"})))
        conn.commit()
        conn.close()

        (self.kb / ".dream" / "projects.json").write_text(
            json.dumps({"gateway-svc": "gateway", "agent-dream": "ai-project-knowledge-base", "chat-adapter": "chat-app"}),
            encoding="utf-8",
        )

        rep = export_sessions.export_sessions(
            kb_dir=self.kb,
            sources=("kimi", "dsh", "zcode"),
            roots=self.roots,
            now=self.now,
            min_chars=30,
        )
        self.assertEqual({item.source for item in rep.exported}, {"kimi", "dsh", "zcode"})
        by_src = {item.source: item for item in rep.exported}
        self.assertEqual(by_src["kimi"].target_dir, "projects/chat-app/")
        self.assertEqual(by_src["dsh"].target_dir, "projects/gateway/")
        self.assertEqual(by_src["zcode"].target_dir, "projects/ai-project-knowledge-base/")

        ktxt = by_src["kimi"].files[0].read_text(encoding="utf-8")
        self.assertEqual(ktxt.count("排查 Kimi Code 队列阻塞问题"), 1)
        self.assertNotIn("hidden", ktxt)
        ztxt = by_src["zcode"].files[0].read_text(encoding="utf-8")
        self.assertNotIn("synthetic date", ztxt)
        self.assertNotIn("internal thought", ztxt)
        self.assertIn("轻量进程适配层", ztxt)

    def test_cursor_parser_and_single_session_budget_cap(self):
        # 1. Cursor top-level transcript + subagent (subagent skipped by default)
        cpath = (
            self.roots["cursor"]
            / "Users-alice-work-chat-desktop"
            / "agent-transcripts"
            / "cur-sess-1"
            / "cur-sess-1.jsonl"
        )
        csub = (
            self.roots["cursor"]
            / "Users-alice-work-chat-desktop"
            / "agent-transcripts"
            / "cur-sess-1"
            / "subagents"
            / "sub-1.jsonl"
        )
        write_jsonl(
            cpath,
            [
                {
                    "role": "user",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "[Image]\n<image_files>\n1. /tmp/a.png\n</image_files>\n<timestamp>Monday, Nov 27, 2026, 9:38 AM (UTC+8)</timestamp>\n<user_query>\n排查 Cursor 里 chat-desktop 的 getById 回显丢失 deptId 问题。\n</user_query>",
                            }
                        ]
                    },
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "定位完成：后端返回的是嵌套 dept:{id,name}，前端浅拷贝 latestRow 时未写回 editData.deptId。"},
                            {"type": "tool_use", "name": "Read", "input": {"path": "/Users/alice/work/admin-web/src/view/client/user/index.vue"}},
                        ]
                    },
                },
                {"type": "turn_ended", "status": "completed"},
            ],
            self.idle_time,
        )
        write_jsonl(
            csub,
            [
                {"role": "user", "message": {"content": [{"type": "text", "text": "子代理临时任务" * 30}]}},
                {"role": "assistant", "message": {"content": [{"type": "text", "text": "子代理回复" * 30}]}},
            ],
            self.idle_time,
        )
        # 2. Giant multi-turn session exceeding single-session budget cap -> sliding-cursor consumes in slices!
        giant_path = (
            self.roots["cursor"]
            / "Users-alice-work-chat-desktop"
            / "agent-transcripts"
            / "cur-giant"
            / "cur-giant.jsonl"
        )
        giant_records = []
        for i in range(6):
            giant_records.append(
                {"role": "user", "message": {"content": [{"type": "text", "text": f"超大会话第 {i + 1} 轮请求：" + ("日志上下文 " * 80)}]}}
            )
            giant_records.append(
                {"role": "assistant", "message": {"content": [{"type": "text", "text": f"超大会话第 {i + 1} 轮回复：" + ("分析结论 " * 80)}]}}
            )
        write_jsonl(
            giant_path,
            giant_records,
            self.idle_time + datetime.timedelta(minutes=10),  # newer than cur-sess-1!
        )

        (self.kb / ".dream" / "projects.json").write_text(
            json.dumps({"/Users/alice/work/chat": "chat-app"}), encoding="utf-8"
        )

        # Run 1: giant session sliced within single-session budget (no starvation!), cur-sess-1 also exported
        rep = export_sessions.export_sessions(
            kb_dir=self.kb,
            sources=("cursor",),
            roots=self.roots,
            now=self.now,
            max_est_tokens=5000,
            max_single_session_tokens=1800,
            min_chars=30,
        )
        by_sid = {item.session_id: item for item in rep.exported}
        self.assertIn("cur-sess-1", by_sid)
        self.assertIn("cur-giant", by_sid)
        self.assertEqual(by_sid["cur-sess-1"].target_dir, "projects/chat-app/")
        self.assertLessEqual(by_sid["cur-giant"].est_tokens, 1950)
        self.assertTrue(
            any(sid == "cur-giant" and reason.startswith("partial-slice-remaining") for _, sid, reason in rep.deferred)
        )
        ctxt = by_sid["cur-sess-1"].files[0].read_text(encoding="utf-8")
        self.assertIn("sent-at: Monday, Nov 27, 2026, 9:38 AM (UTC+8)", ctxt)
        self.assertIn("getById 回显丢失 deptId", ctxt)
        self.assertNotIn("<user_query>", ctxt)
        self.assertNotIn("<image_files>", ctxt)

        # Run 2..N: sliding cursor automatically continues consuming remaining turns of cur-giant until done
        all_done = False
        for _ in range(6):
            r_next = export_sessions.export_sessions(
                kb_dir=self.kb,
                sources=("cursor",),
                roots=self.roots,
                now=self.now,
                max_est_tokens=5000,
                max_single_session_tokens=1800,
                min_chars=30,
            )
            if not r_next.exported:
                all_done = any(sid == "cur-giant" and reason == "unchanged-fingerprint" for _, sid, reason in r_next.skipped)
                break
            self.assertEqual(r_next.exported[0].session_id, "cur-giant")
            self.assertLessEqual(r_next.exported[0].est_tokens, 1950)
        self.assertTrue(all_done, "cur-giant should finish all slices and then skip via unchanged-fingerprint")


if __name__ == "__main__":
    unittest.main()
