#!/usr/bin/env python3
"""Unit and E2E tests for tools/dream_http_chat.py (sandboxed 5-tool agent + probe)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dream_http_chat as dhc  # noqa: E402


class _MockOpenAIServer:
    def __init__(self, handler_fn: Callable[[Dict[str, Any], int], Dict[str, Any]]):
        self.handler_fn = handler_fn
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                outer.requests.append(payload)
                resp = outer.handler_fn(payload, len(outer.requests))
                status = resp.pop("_status", 200) if isinstance(resp, dict) else 200
                body = json.dumps(resp).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}/v1/chat/completions"
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    def __enter__(self) -> "_MockOpenAIServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class DreamHttpChatSandboxTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kb = self.root / "kb"
        (self.kb / "projects" / "demo").mkdir(parents=True)
        (self.kb / ".dream" / "transcripts").mkdir(parents=True)
        (self.kb / "_index.md").write_text("# Index\n- [[note-a]] — demo note\n", encoding="utf-8")
        (self.kb / "projects" / "demo" / "note-a.md").write_text(
            "---\nname: note-a\ndescription: demo\n---\nalpha line\nbeta line\n",
            encoding="utf-8",
        )
        (self.kb / ".dream" / "transcripts" / "t1.txt").write_text(
            "User: check cache\nAssistant: cache ttl is 300s\n",
            encoding="utf-8",
        )
        (self.kb / ".dream" / "always-on.env").write_text(
            'DREAM_HTTP_KEY="super-secret"\n',
            encoding="utf-8",
        )
        self.outside = self.root / "outside.txt"
        self.outside.write_text("host secret\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sandbox_blocks_traversal_symlink_and_internal_dream_files(self) -> None:
        kb = self.kb.resolve()

        # Escape via .. and absolute path outside kb
        self.assertIn("escapes kb_dir", dhc._tool_read_file(kb, {"path": "../outside.txt"}))
        self.assertIn("escapes kb_dir", dhc._tool_read_file(kb, {"path": str(self.outside)}))

        # Escape via symlink inside kb pointing outside
        link = self.kb / "projects" / "demo" / "evil-link.md"
        link.symlink_to(self.outside)
        self.assertIn("escapes kb_dir", dhc._tool_read_file(kb, {"path": "projects/demo/evil-link.md"}))

        # .dream/ internal metadata forbidden for read/grep (case-insensitive for macOS APFS)
        self.assertIn("forbidden", dhc._tool_read_file(kb, {"path": ".dream/always-on.env"}))
        self.assertIn("forbidden", dhc._tool_grep(kb, {"pattern": "super-secret", "path": ".dream/always-on.env"}))
        self.assertIn("forbidden", dhc._tool_read_file(kb, {"path": ".DREAM/always-on.env"}))
        self.assertIn("forbidden", dhc._tool_grep(kb, {"pattern": "super-secret", "path": ".Dream/always-on.env"}))

        # Hidden directories/files outside .dream/ (e.g. .git/hooks) must also be forbidden
        (self.kb / ".git").mkdir()
        (self.kb / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        self.assertIn("forbidden", dhc._tool_read_file(kb, {"path": ".git/config"}))

        # .dream/transcripts/ is read-only: read & grep allowed
        tr_read = dhc._tool_read_file(kb, {"path": str(self.kb / ".dream" / "transcripts" / "t1.txt")})
        self.assertIn("cache ttl is 300s", tr_read)
        tr_grep = dhc._tool_grep(kb, {"pattern": "300s", "path": ".dream/transcripts/t1.txt"})
        self.assertIn("t1.txt:2:", tr_grep)
        # Global grep/glob never leaks .dream/always-on.env or .git/config
        self.assertEqual(dhc._tool_grep(kb, {"pattern": "super-secret"}), "(no matches)")
        self.assertNotIn("always-on.env", dhc._tool_glob(kb, {"pattern": "**/*"}))
        self.assertNotIn(".git/config", dhc._tool_glob(kb, {"pattern": "**/*"}))

    def test_single_huge_line_truncated_and_write_tools_absent(self) -> None:
        kb = self.kb.resolve()
        huge = "X" * 80000
        (self.kb / "projects" / "demo" / "huge.md").write_text(huge + "\nsecond\n", encoding="utf-8")
        rd = dhc._tool_read_file(kb, {"path": "projects/demo/huge.md", "start_line": 1, "limit": 5})
        self.assertLessEqual(len(rd), dhc.MAX_TOOL_OUTPUT_CHARS + 128)
        self.assertIn("line truncated", rd)

        self.assertIn("unknown read-only tool", dhc._dispatch_tool(kb, "edit_file", {"path": "projects/demo/note-a.md"}))
        self.assertIn("unknown read-only tool", dhc._dispatch_tool(kb, "write_file", {"path": "projects/demo/note-a.md"}))

    def test_malformed_gateway_responses_and_missing_tool_ids_handled_gracefully(self) -> None:
        # 1) Non-object JSON response ([])
        with _MockOpenAIServer(lambda payload, step: ["not", "an", "object"]) as srv:  # type: ignore[arg-type]
            rc, _out, err = dhc.run_agent_loop(
                url=srv.url, key="", model="m", prompt="hi", kb_dir=self.kb, timeout=15.0, max_turns=3
            )
            self.assertEqual(rc, 1)
            self.assertIn("expected JSON object", err)

        # 2) text: None in content list + missing tool_call ids + non-dict function field
        seen_second: List[Dict[str, Any]] = []

        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            if step == 1:
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": None}, {"type": "text", "text": "thinking"}],
                                "tool_calls": [
                                    {"function": {"name": "glob", "arguments": '{"pattern": "*.md"}'}},
                                    {"function": "not_a_dict"},
                                ],
                            }
                        }
                    ]
                }
            seen_second.append(payload)
            return {"choices": [{"message": {"content": "recovered"}}]}

        with _MockOpenAIServer(handler) as srv:
            rc, out, err = dhc.run_agent_loop(
                url=srv.url, key="", model="m", prompt="hi", kb_dir=self.kb, timeout=15.0, max_turns=4
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out, "recovered")
            self.assertEqual(len(seen_second), 1)
            msgs = seen_second[0]["messages"]
            asst = [m for m in msgs if m.get("role") == "assistant"][0]
            tool_msgs = [m for m in msgs if m.get("role") == "tool"]
            # Two unique generated ids matching between assistant.tool_calls and role=tool replies
            ids_asst = [tc["id"] for tc in asst["tool_calls"]]
            ids_tool = [m["tool_call_id"] for m in tool_msgs]
            self.assertEqual(ids_asst, ["call_1_0", "call_1_1"])
            self.assertEqual(ids_tool, ids_asst)
            self.assertIn("malformed tool_call.function", tool_msgs[1]["content"])

    def test_key_from_env_var_sends_bearer_header(self) -> None:
        import io
        from contextlib import redirect_stdout

        auth_seen: List[str] = []

        class AuthServer(_MockOpenAIServer):
            pass

        outer_auth = auth_seen

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                outer_auth.append(self.headers.get("Authorization", ""))
                n = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(n)
                body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), H)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        old_stdin = sys.stdin
        old_key = os.environ.get("DREAM_HTTP_KEY")
        buf = io.StringIO()
        try:
            os.environ["DREAM_HTTP_KEY"] = "env-secret-token"
            sys.stdin = io.StringIO("ping")
            with redirect_stdout(buf):
                rc = dhc.main(["--url", url, "--model", "m1"])
        finally:
            sys.stdin = old_stdin
            if old_key is None:
                os.environ.pop("DREAM_HTTP_KEY", None)
            else:
                os.environ["DREAM_HTTP_KEY"] = old_key
            srv.shutdown()
            srv.server_close()
        self.assertEqual(rc, 0)
        self.assertEqual(auth_seen, ["Bearer env-secret-token"])

    def test_file_tools_glob_grep_read_edit_write_happy_path(self) -> None:
        kb = self.kb.resolve()

        g = dhc._tool_glob(kb, {"pattern": "projects/**/*.md"})
        self.assertEqual(g, "projects/demo/note-a.md")

        gr = dhc._tool_grep(kb, {"pattern": "beta"})
        self.assertIn("projects/demo/note-a.md:6: beta line", gr)

        rd = dhc._tool_read_file(kb, {"path": "projects/demo/note-a.md", "start_line": 5, "limit": 2})
        self.assertIn("lines 5-6 of 6", rd)
        self.assertIn("5: alpha line", rd)

    def test_agent_loop_executes_read_tools_and_recovers_bad_json(self) -> None:
        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            if step == 1:
                self.assertIn("tools", payload)
                self.assertEqual([t["function"]["name"] for t in payload["tools"]], ["glob", "grep", "read_file"])
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": ".dream/transcripts/t1.txt"}),
                                        },
                                    },
                                    {
                                        "id": "call_bad",
                                        "type": "function",
                                        "function": {
                                            "name": "grep",
                                            "arguments": "{not valid json",
                                        },
                                    },
                                ],
                            }
                        }
                    ]
                }
            if step == 2:
                tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
                self.assertEqual(len(tool_msgs), 2)
                self.assertIn("cache ttl is 300s", tool_msgs[0]["content"])
                self.assertIn("invalid JSON", tool_msgs[1]["content"])
            return {
                "choices": [
                    {"message": {"role": "assistant", "content": '{"patches": []}'}}
                ]
            }

        with _MockOpenAIServer(handler) as srv:
            rc, out, err = dhc.run_agent_loop(
                url=srv.url,
                key="",
                model="test-model",
                prompt="read transcript cleanly",
                kb_dir=self.kb,
                timeout=30.0,
                max_turns=4,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn('"patches"', out)
            self.assertEqual(len(srv.requests), 2)

    def test_agent_loop_fails_when_max_turns_exceeded(self) -> None:
        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"c_{step}",
                                    "type": "function",
                                    "function": {"name": "glob", "arguments": '{"pattern": "*.md"}'},
                                }
                            ],
                        }
                    }
                ]
            }

        with _MockOpenAIServer(handler) as srv:
            rc, _out, err = dhc.run_agent_loop(
                url=srv.url,
                key="",
                model="test-model",
                prompt="loop forever",
                kb_dir=self.kb,
                timeout=30.0,
                max_turns=2,
            )
            self.assertEqual(rc, 1)
            self.assertIn("exceeded max_turns", err)
            self.assertEqual(len(srv.requests), 2)

    def test_probe_tools_attaches_schema_and_succeeds(self) -> None:
        import io
        from contextlib import redirect_stdout

        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            self.assertIn("tools", payload)
            return {"choices": [{"message": {"content": "OK"}}]}

        with _MockOpenAIServer(handler) as srv:
            old_stdin = sys.stdin
            buf = io.StringIO()
            try:
                sys.stdin = io.StringIO("AGENT_DREAM_PREFLIGHT_PROBE: reply OK")
                with redirect_stdout(buf):
                    rc = dhc.main(["--url", srv.url, "--model", "m1", "--probe-tools"])
            finally:
                sys.stdin = old_stdin
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "OK")

    def test_read_folding_and_usage_file_tracking(self) -> None:
        long_text = ("This is a detailed log line for read folding verification.\n" * 30)
        (self.kb / "projects" / "demo" / "big.md").write_text(long_text, encoding="utf-8")
        seen_payloads: List[Dict[str, Any]] = []

        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            seen_payloads.append(payload)
            if step == 1:
                return {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost": 0.002},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {"name": "read_file", "arguments": '{"path": "projects/demo/big.md"}'},
                                    }
                                ],
                            }
                        }
                    ],
                }
            if step == 2:
                return {
                    "usage": {"prompt_tokens": 500, "completion_tokens": 30, "total_tokens": 530, "cost": 0.005},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c2",
                                        "type": "function",
                                        "function": {"name": "glob", "arguments": '{"pattern": "*.md"}'},
                                    }
                                ],
                            }
                        }
                    ],
                }
            if step == 3:
                return {
                    "usage": {"prompt_tokens": 250, "completion_tokens": 15, "total_tokens": 265, "cost": 0.003},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c3",
                                        "type": "function",
                                        "function": {"name": "glob", "arguments": '{"pattern": "projects/**/*.md"}'},
                                    }
                                ],
                            }
                        }
                    ],
                }
            return {
                "usage": {"prompt_tokens": 260, "completion_tokens": 10, "total_tokens": 270, "cost": 0.003},
                "choices": [{"message": {"content": "DONE"}}],
            }

        import io
        from contextlib import redirect_stdout

        usage_file = self.root / "usage.json"
        with _MockOpenAIServer(handler) as srv:
            old_stdin = sys.stdin
            buf = io.StringIO()
            try:
                sys.stdin = io.StringIO("inspect big.md")
                with redirect_stdout(buf):
                    rc = dhc.main([
                        "--url", srv.url,
                        "--model", "test-model",
                        "--kb-dir", str(self.kb),
                        "--max-turns", "6",
                        "--usage-file", str(usage_file),
                    ])
            finally:
                sys.stdin = old_stdin
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "DONE")
        # step 2 (turn 2, 1 turn after read): 仍见完整内容
        t2_tool = [m for m in seen_payloads[1]["messages"] if m.get("tool_call_id") == "c1"][0]["content"]
        self.assertIn("detailed log line", t2_tool)
        # step 4 (turn 4, >=2 turns after read): 已被折叠
        t4_tool = [m for m in seen_payloads[3]["messages"] if m.get("tool_call_id") == "c1"][0]["content"]
        self.assertIn("[folded earlier read_file", t4_tool)
        self.assertNotIn("detailed log line", t4_tool)
        # usage 文件准确汇总
        u = json.loads(usage_file.read_text(encoding="utf-8"))
        self.assertEqual(u["turns"], 4)
        self.assertEqual(u["prompt_tokens"], 1110)
        self.assertEqual(u["completion_tokens"], 75)
        self.assertEqual(u["total_tokens"], 1185)
        self.assertAlmostEqual(u["cost_usd"], 0.013, places=6)
        self.assertGreaterEqual(u["folded_reads"], 1)

        # fold_reads=False 时第 4 轮依然保留完整原文
        seen_payloads.clear()
        with _MockOpenAIServer(handler) as srv:
            rc2, _, err2 = dhc.run_agent_loop(
                url=srv.url,
                key="",
                model="test-model",
                prompt="inspect big.md",
                kb_dir=self.kb,
                timeout=30.0,
                max_turns=6,
                fold_reads=False,
            )
        self.assertEqual(rc2, 0, err2)
        t4_unfolded = [m for m in seen_payloads[3]["messages"] if m.get("tool_call_id") == "c1"][0]["content"]
        self.assertIn("detailed log line", t4_unfolded)

    def test_m8_globstar_matches_direct_and_nested_while_single_star_stays_shallow(self) -> None:
        kb = self.kb.resolve()
        (kb / "projects" / "top.md").write_text("# top\n", encoding="utf-8")
        (kb / "projects" / "demo" / "sub").mkdir(parents=True)
        (kb / "projects" / "demo" / "sub" / "deep.md").write_text("# deep\n", encoding="utf-8")

        star_hits = dhc._tool_glob(kb, {"pattern": "projects/*.md"}).splitlines()
        self.assertEqual(star_hits, ["projects/top.md"])

        globstar_hits = dhc._tool_glob(kb, {"pattern": "projects/**/*.md"}).splitlines()
        self.assertEqual(
            globstar_hits,
            ["projects/demo/note-a.md", "projects/demo/sub/deep.md", "projects/top.md"],
        )

        root_star = dhc._tool_glob(kb, {"pattern": "*.md"}).splitlines()
        self.assertEqual(root_star, ["_index.md"])

    def test_h5_redos_file_size_caps_and_url_scheme_rejected(self) -> None:
        kb = self.kb.resolve()
        # ReDoS nested quantifiers, backreference, and >500 char pattern
        for bad_pat in ("(a+)+b", "([a-z]*)*x", r"(foo)\1", "a" * 501):
            res = dhc._tool_grep(kb, {"pattern": bad_pat})
            self.assertTrue(res.startswith("ERROR:"), f"should reject {bad_pat!r}: {res}")
        # Benign alternation/quantifiers still allowed
        self.assertIn("note-a.md", dhc._tool_grep(kb, {"pattern": "(alpha|beta) line"}))

        # File size cap (>10MB read)
        big = kb / "projects" / "demo" / "too_big.md"
        with big.open("wb") as fh:
            fh.seek(dhc.MAX_FILE_READ_BYTES + 1)
            fh.write(b"x")
        self.assertIn("too large", dhc._tool_read_file(kb, {"path": "projects/demo/too_big.md"}))

        # Non-http/https URL scheme rejected
        rc, _out, err = dhc.run_agent_loop(
            url="file:///etc/passwd", key="", model="m", prompt="hi", kb_dir=kb, timeout=5.0, max_turns=1
        )
        self.assertEqual(rc, 1)
        self.assertIn("unsupported URL scheme", err)

    def test_read_only_mode_omits_write_tools_and_blocks_write_dispatch(self) -> None:
        seen_tools: list = []

        def handler(payload: Dict[str, Any], step: int) -> Dict[str, Any]:
            seen_tools.append([t["function"]["name"] for t in payload.get("tools", [])])
            if step == 1:
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_ro_write",
                                        "type": "function",
                                        "function": {
                                            "name": "write_file",
                                            "arguments": json.dumps({"path": "projects/demo/forbidden.md", "content": "nope"}),
                                        },
                                    },
                                    {
                                        "id": "call_ro_read",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": ".dream/transcripts/t1.txt"}),
                                        },
                                    },
                                ],
                            }
                        }
                    ]
                }
            tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
            self.assertIn("unknown read-only tool", tool_msgs[0]["content"])
            self.assertIn("cache ttl is 300s", tool_msgs[1]["content"])
            return {"choices": [{"message": {"role": "assistant", "content": '{"version": 1, "patches": []}'}}]}

        with _MockOpenAIServer(handler) as srv:
            rc, out, err = dhc.run_agent_loop(
                url=srv.url, key="", model="test-model", prompt="extract only",
                kb_dir=self.kb, timeout=15.0, max_turns=4, read_only=True,
            )
            self.assertEqual(rc, 0, err)
            self.assertIn('"patches"', out)
            self.assertEqual(seen_tools[0], ["glob", "grep", "read_file"])
            self.assertFalse((self.kb / "projects" / "demo" / "forbidden.md").exists())

    def test_p0_sse_streaming_tool_calls_user_agent_and_524_retry(self) -> None:
        from unittest import mock

        seen_uas: List[str] = []
        attempt_counter = {"n": 0}

        class _SSERetryHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                _payload = json.loads(self.rfile.read(n).decode("utf-8"))
                seen_uas.append(self.headers.get("User-Agent", ""))
                attempt_counter["n"] += 1
                step = attempt_counter["n"]
                if step == 1:
                    body = b"cloudflare timeout"
                    self.send_response(524)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if step == 2:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    chunks = [
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_sse_1", "function": {"name": "read_file", "arguments": '{"path": ".dream/'}}]}}]},
                        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'transcripts/t1.txt"}'}}]}}]},
                        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                    ]
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for part in ('{"version": 1, ', '"patches": []}'):
                    self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'content': part}}]})}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")

        srv = HTTPServer(("127.0.0.1", 0), _SSERetryHandler)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()
        try:
            with mock.patch("time.sleep"):
                rc, out, err = dhc.run_agent_loop(
                    url=url, key="", model="test-model", prompt="stream test",
                    kb_dir=self.kb, timeout=10.0, max_turns=4, read_only=True, stream=True,
                )
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), {"version": 1, "patches": []})
            self.assertGreaterEqual(attempt_counter["n"], 3)
            self.assertTrue(all(ua == dhc.DEFAULT_USER_AGENT for ua in seen_uas), seen_uas)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fold_old_reads_preserves_transcripts_and_folds_kb_notes(self) -> None:
        tx_content = "[file: .dream/transcripts/s1.txt (lines 1-50 of 50)]\n" + ("transcript line\n" * 80)
        kb_content = "[file: projects/demo/big.md (lines 1-50 of 50)]\n" + ("kb note line\n" * 80)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c1", "content": tx_content},
            {"role": "tool", "tool_call_id": "c2", "content": kb_content},
        ]
        tool_meta = {3: (1, "read_file"), 4: (1, "read_file")}
        out, folded = dhc._fold_old_reads(messages, tool_meta, turn=4, enabled=True)
        self.assertEqual(folded, 1)
        self.assertEqual(out[3]["content"], tx_content)
        self.assertTrue(out[4]["content"].startswith("[folded earlier read_file"))

    def test_p0_retry_on_empty_sse_reasoning_and_stream_error(self) -> None:
        from unittest import mock

        attempts = {"n": 0}

        class _EmptySSEHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(n)
                attempts["n"] += 1
                step = attempts["n"]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if step == 1:
                    # Reasoning-only delta with empty content & no tool_calls
                    ch = {"choices": [{"delta": {"reasoning_content": "thinking..."}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                elif step == 2:
                    # Inline SSE error chunk with no content
                    ch = {"error": {"message": "upstream stream reset"}}
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                else:
                    ch = {"choices": [{"delta": {"content": '{"version": 1, "patches": []}'}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")

        srv = HTTPServer(("127.0.0.1", 0), _EmptySSEHandler)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()
        try:
            with mock.patch("time.sleep"):
                rc, out, err = dhc.run_agent_loop(
                    url=url, key="", model="test-model", prompt="retry empty sse",
                    kb_dir=self.kb, timeout=10.0, max_turns=3, read_only=True, stream=True,
                )
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), {"version": 1, "patches": []})
            self.assertEqual(attempts["n"], 3)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
