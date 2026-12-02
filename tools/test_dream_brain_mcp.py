#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive unit and subprocess stdio E2E tests for tools/dream_brain_mcp.py."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import dream_brain  # noqa: E402
import dream_brain_mcp  # noqa: E402


def _seed_sample_kb(kb: Path) -> None:
    """Create a generic, self-contained knowledge base for testing."""
    (kb / "projects" / "chat-app").mkdir(parents=True)
    (kb / "projects" / "gateway").mkdir(parents=True)
    (kb / "lessons").mkdir(parents=True)
    (kb / ".dream").mkdir(parents=True)
    (kb / ".dream" / "state.json").write_text('{"secret": "internal-state"}\n', encoding="utf-8")
    (kb / ".dream" / "hidden.md").write_text("# Internal Hidden Note\n", encoding="utf-8")

    (kb / "lessons" / "mesh-ap-disconnect.md").write_text(
        """---
name: mesh-ap-disconnect
description: Office mesh child AP wireless backhaul disconnect diagnosis and channel recovery
metadata:
  type: case-history
  source_document: s1.txt
  source_quote: "child AP isolated"
  valid_from: 2026-12-01
  confidence: high
---
When a child AP enters isolated state, inspect [[core-router-baseline]] bridge settings and [[proxy-egress-rule]].
BODY_SENTINEL_MESH_ONLY_DETAIL: reset DFS channel radar hold timer after 180s.
""",
        encoding="utf-8",
    )

    (kb / "projects" / "chat-app" / "core-router-baseline.md").write_text(
        """---
name: core-router-baseline
description: Core router VLAN policy routing and bridge guard baseline for chat-app lab
metadata:
  type: baseline
  source_document: s1.txt
  source_quote: "bridge guard"
  valid_from: 2026-11-28
  confidence: high
---
Core router enables DHCP snooping and ARP guard on port ether7.
BODY_SENTINEL_ROUTER_ONLY_DETAIL: trunk VLAN 20 carries voice traffic.
""",
        encoding="utf-8",
    )

    (kb / "projects" / "chat-app" / "proxy-egress-rule.md").write_text(
        """---
name: proxy-egress-rule
description: Peak-hour proxy egress congestion isolation rule using dual direct vs proxy checks
metadata:
  type: military-rule
  source_document: s2.txt
  source_quote: "peak congestion"
  valid_from: 2026-12-01
  confidence: high
---
Compare direct download speed against proxy egress throughput at the exact same minute.
BODY_SENTINEL_PROXY_ONLY_DETAIL: never rely solely on ICMP ping latency.
""",
        encoding="utf-8",
    )

    (kb / "projects" / "gateway" / "gateway-deploy-rule.md").write_text(
        """---
name: gateway-deploy-rule
description: Gateway container deployment and outbound proxy concurrency limit
metadata:
  type: decision
  source_document: s3.txt
  source_quote: "outbound proxy"
  valid_from: 2026-12-01
  confidence: high
---
Gateway outbound proxy stays disabled by default to avoid double-tunnel loops.
""",
        encoding="utf-8",
    )

    (kb / "projects" / "chat-app" / "legacy-router-stub.md").write_text(
        "MOVED TO [[core-router-baseline]]\n",
        encoding="utf-8",
    )


class DreamBrainMCPUnitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = Path(self.tmp.name) / "kb"
        self.kb.mkdir()
        _seed_sample_kb(self.kb)
        self.server = dream_brain_mcp.DreamBrainMCPServer(self.kb)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_protocol_handshake_ping_tools_list_and_errors(self) -> None:
        # 1. initialize echoing client protocolVersion
        init_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "alice-cli"}},
            }
        )
        self.assertIsNotNone(init_resp)
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_resp["result"]["capabilities"], {"tools": {}})
        self.assertEqual(
            init_resp["result"]["serverInfo"],
            {"name": "agent-dream-brain", "version": "1.0.0"},
        )

        # 1b. initialize without protocolVersion falls back to 2024-11-05 and preserves id=0
        init_default = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}
        )
        self.assertEqual(init_default["id"], 0)
        self.assertEqual(init_default["result"]["protocolVersion"], "2024-11-05")

        # 2. notifications/initialized produces no response
        notif_resp = self.server.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertIsNone(notif_resp)

        # 3. ping returns empty object
        ping_resp = self.server.handle_message({"jsonrpc": "2.0", "id": "p1", "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": "p1", "result": {}})

        # 4. tools/list exposes exactly the 3 tools with valid schemas
        list_resp = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        tools = list_resp["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, ["brain_recall", "brain_read", "brain_stats"])
        recall_schema = tools[0]["inputSchema"]
        self.assertEqual(recall_schema["required"], ["query"])
        self.assertIn("cwd", recall_schema["properties"])
        self.assertIn("top_k", recall_schema["properties"])
        self.assertIn("explain", recall_schema["properties"])

        # 5. Unknown method with id returns JSON-RPC -32601
        unknown_resp = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 99, "method": "resources/list"}
        )
        self.assertEqual(unknown_resp["error"]["code"], -32601)

        # 6. Unknown tool returns isError: True
        bad_tool = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {"name": "brain_delete", "arguments": {}},
            }
        )
        self.assertTrue(bad_tool["result"]["isError"])

        # 7. Invalid params on tools/call returns -32602
        bad_params = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {"name": "brain_stats", "arguments": "not-an-object"},
            }
        )
        self.assertEqual(bad_params["error"]["code"], -32602)

        # 8. Invalid brain_recall args return isError: True
        empty_query = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {"name": "brain_recall", "arguments": {"query": "   "}},
            }
        )
        self.assertTrue(empty_query["result"]["isError"])

        # 9. Malformed JSON line in serve() yields -32700 and keeps serving
        import io

        in_buf = io.StringIO('{bad json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
        out_buf = io.StringIO()
        rc = self.server.serve(in_buf, out_buf)
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 7, "result": {}})

    def test_brain_recall_hit_and_silent_below_gate(self) -> None:
        # Hit: returns pointer cards + propagation path, NEVER dumps note bodies
        hit_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "brain_recall",
                    "arguments": {
                        "query": "mesh child AP wireless backhaul disconnect",
                        "top_k": 3,
                        "explain": True,
                    },
                },
            }
        )
        res = hit_resp["result"]
        self.assertFalse(res["isError"])
        text = res["content"][0]["text"]
        self.assertIn("[[mesh-ap-disconnect]]", text)
        self.assertIn("Path:", text)
        # Body-only sentinels must NEVER be leaked by brain_recall
        self.assertNotIn("BODY_SENTINEL_MESH_ONLY_DETAIL", text)
        self.assertNotIn("BODY_SENTINEL_ROUTER_ONLY_DETAIL", text)
        self.assertNotIn("BODY_SENTINEL_PROXY_ONLY_DETAIL", text)

        # explain=False omits Energy/Path breakdown
        compact_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "brain_recall",
                    "arguments": {
                        "query": "mesh child AP wireless backhaul disconnect",
                        "explain": False,
                    },
                },
            }
        )
        compact_text = compact_resp["result"]["content"][0]["text"]
        self.assertIn("[[mesh-ap-disconnect]]", compact_text)
        self.assertNotIn("Energy:", compact_text)

        # cwd project scoping biases gateway tree
        scoped_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "brain_recall",
                    "arguments": {
                        "query": "outbound proxy container",
                        "cwd": "/Users/alice/gateway",
                        "top_k": 2,
                    },
                },
            }
        )
        self.assertFalse(scoped_resp["result"]["isError"])
        scoped_text = scoped_resp["result"]["content"][0]["text"]
        self.assertIn("scope=projects/gateway", scoped_text)
        self.assertIn("[[gateway-deploy-rule]]", scoped_text)

        # Below thalamic gate -> silent notice, isError=False
        silent_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "brain_recall",
                    "arguments": {"query": "change button color to pastel lavender"},
                },
            }
        )
        self.assertFalse(silent_resp["result"]["isError"])
        self.assertIn("[SILENT]", silent_resp["result"]["content"][0]["text"])

    def test_brain_read_returns_content_and_triggers_hebbian_coactivation(self) -> None:
        # Read 1st note by slug
        r1 = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "core-router-baseline"}},
            }
        )
        self.assertFalse(r1["result"]["isError"])
        text1 = r1["result"]["content"][0]["text"]
        self.assertIn("BODY_SENTINEL_ROUTER_ONLY_DETAIL", text1)
        self.assertIn("projects/chat-app/core-router-baseline.md", text1)

        act1 = dream_brain.load_activity(self.kb)
        self.assertEqual(act1["nodes"]["core-router-baseline"]["count"], 1)
        self.assertEqual(act1["coactivations"], {})

        # Read 2nd note in same session (wrapped in wikilink syntax)
        r2 = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "[[proxy-egress-rule]]"}},
            }
        )
        self.assertFalse(r2["result"]["isError"])
        self.assertIn("BODY_SENTINEL_PROXY_ONLY_DETAIL", r2["result"]["content"][0]["text"])

        act2 = dream_brain.load_activity(self.kb)
        self.assertEqual(act2["nodes"]["proxy-egress-rule"]["count"], 1)
        self.assertGreaterEqual(act2["nodes"]["core-router-baseline"]["count"], 2)
        pair_key = "core-router-baseline|proxy-egress-rule"
        self.assertIn(pair_key, act2["coactivations"])
        self.assertEqual(act2["coactivations"][pair_key]["count"], 1)

        # Read 3rd note by relative path inside KB
        r3 = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "brain_read",
                    "arguments": {"slug": "projects/gateway/gateway-deploy-rule.md"},
                },
            }
        )
        self.assertFalse(r3["result"]["isError"])
        self.assertIn("double-tunnel loops", r3["result"]["content"][0]["text"])
        act3 = dream_brain.load_activity(self.kb)
        self.assertIn("gateway-deploy-rule|proxy-egress-rule", act3["coactivations"])

    def test_brain_read_rejects_path_traversal_and_protected_files(self) -> None:
        # Create an outside file and symlinks to verify strict post-resolve containment
        outside_md = Path(self.tmp.name) / "outside-secret.md"
        outside_md.write_text("# Outside Secret\n", encoding="utf-8")
        escape_link = self.kb / "lessons" / "escape-link.md"
        escape_link.symlink_to(outside_md)
        dream_link = self.kb / "lessons" / "dream-link.md"
        dream_link.symlink_to(self.kb / ".dream" / "hidden.md")

        # Rebuild graph so symlink files are even visible if anything tried to index them
        bad_slugs = [
            "../../etc/passwd",
            "projects/../../etc/passwd",
            "/etc/passwd",
            "~/secret.md",
            ".dream/state.json",
            ".dream/brain_graph.json",
            ".dream/hidden.md",
            "lessons/escape-link.md",
            "escape-link",
            "lessons/dream-link.md",
            "dream-link",
            "nonexistent-note-slug",
            "",
        ]
        for idx, bad in enumerate(bad_slugs, 1):
            resp = self.server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 300 + idx,
                    "method": "tools/call",
                    "params": {"name": "brain_read", "arguments": {"slug": bad}},
                }
            )
            self.assertTrue(
                resp["result"]["isError"],
                f"Expected isError=True for dangerous/invalid slug {bad!r}, got {resp}",
            )
            text = resp["result"]["content"][0]["text"]
            self.assertNotIn("internal-state", text)
            self.assertNotIn("Outside Secret", text)
            self.assertNotIn("Internal Hidden Note", text)

        # Rejected reads must not pollute Hebbian activity
        act = dream_brain.load_activity(self.kb)
        self.assertEqual(act["nodes"], {})
        self.assertEqual(act["coactivations"], {})

    def test_brain_stats_reports_topology_and_hebbian_counts(self) -> None:
        # Trigger 2 reads first so Hebbian counts are non-zero
        self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "mesh-ap-disconnect"}},
            }
        )
        self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "gateway-deploy-rule"}},
            }
        )

        stats_resp = self.server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {"name": "brain_stats", "arguments": {}},
            }
        )
        self.assertFalse(stats_resp["result"]["isError"])
        text = stats_resp["result"]["content"][0]["text"]
        self.assertIn("4 living, 1 stubs", text)
        self.assertIn("projects/chat-app", text)
        self.assertIn("projects/gateway", text)
        self.assertIn("lessons", text)
        self.assertIn("2 reinforced nodes, 1 co-activation pairs", text)


class DreamBrainMCPSubprocessE2ETestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kb = Path(self.tmp.name) / "kb"
        self.kb.mkdir()
        _seed_sample_kb(self.kb)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_stdio_subprocess_e2e_session(self) -> None:
        mcp_script = TOOLS_DIR / "dream_brain_mcp.py"
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            # Notification: must produce NO stdout response
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "brain_recall",
                    "arguments": {"query": "mesh child AP wireless backhaul disconnect"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "mesh-ap-disconnect"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "proxy-egress-rule"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "brain_read", "arguments": {"slug": "../../etc/passwd"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "brain_stats", "arguments": {}},
            },
            {"jsonrpc": "2.0", "id": 9, "method": "nonexistent/method"},
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"

        proc = subprocess.run(
            [sys.executable, str(mcp_script), "--kb-dir", str(self.kb)],
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")

        out_lines = [line for line in proc.stdout.splitlines() if line.strip()]
        # 10 messages sent, 1 notification -> exactly 9 JSON-RPC response lines
        self.assertEqual(len(out_lines), 9, f"Unexpected stdout lines:\n{proc.stdout}")

        responses = [json.loads(line) for line in out_lines]
        by_id = {r["id"]: r for r in responses}
        self.assertEqual(set(by_id.keys()), {1, 2, 3, 4, 5, 6, 7, 8, 9})

        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agent-dream-brain")
        self.assertEqual(by_id[2]["result"], {})
        self.assertEqual([t["name"] for t in by_id[3]["result"]["tools"]], ["brain_recall", "brain_read", "brain_stats"])

        recall_text = by_id[4]["result"]["content"][0]["text"]
        self.assertIn("[[mesh-ap-disconnect]]", recall_text)
        self.assertNotIn("BODY_SENTINEL_MESH_ONLY_DETAIL", recall_text)

        self.assertFalse(by_id[5]["result"]["isError"])
        self.assertIn("BODY_SENTINEL_MESH_ONLY_DETAIL", by_id[5]["result"]["content"][0]["text"])

        self.assertFalse(by_id[6]["result"]["isError"])
        self.assertIn("BODY_SENTINEL_PROXY_ONLY_DETAIL", by_id[6]["result"]["content"][0]["text"])

        self.assertTrue(by_id[7]["result"]["isError"])
        self.assertIn("2 reinforced nodes, 1 co-activation pairs", by_id[8]["result"]["content"][0]["text"])
        self.assertEqual(by_id[9]["error"]["code"], -32601)

        # Verify persisted Hebbian reinforcement + co-activation edge on disk
        act = dream_brain.load_activity(self.kb)
        self.assertIn("mesh-ap-disconnect|proxy-egress-rule", act["coactivations"])


if __name__ == "__main__":
    unittest.main()
