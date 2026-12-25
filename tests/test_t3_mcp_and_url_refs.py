"""Tests for multi-session T3 MCP forwarding (_meta.t3Mcp) and plain URL thread expansion."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import policy_shim  # noqa: E402
import remote_acp  # noqa: E402
import t3_adapter  # noqa: E402


class TestT3McpContextAndForwarding(unittest.TestCase):
    def test_save_t3_acp_mcp_context_merges_multiple_sessions_and_keeps_top_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            state_path = support / "t3-acp-mcp.json"
            t3_adapter.save_t3_acp_mcp_context(
                support,
                state_path,
                override={
                    "endpoint": "http://127.0.0.1:3773/mcp",
                    "authorization": "Bearer tok-local-1",
                    "environment_id": "env-local",
                    "thread_id": "thread-1",
                    "source": "local",
                },
            )
            t3_adapter.save_t3_acp_mcp_context(
                support,
                state_path,
                override={
                    "endpoint": "http://100.84.205.23:3773/mcp",
                    "authorization": "Bearer tok-remote-2",
                    "environment_id": "env-lamac",
                    "thread_id": "thread-2",
                    "source": "remote_meta",
                },
            )
            data = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(data["endpoint"], "http://100.84.205.23:3773/mcp")
            self.assertEqual(data["authorization"], "Bearer tok-remote-2")
            self.assertEqual(len(data["sessions"]), 2)
            self.assertEqual(data["sessions"][0]["authorization"], "Bearer tok-remote-2")
            self.assertEqual(data["sessions"][1]["authorization"], "Bearer tok-local-1")
            self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)

    def test_save_t3_acp_mcp_context_delegated_child_preserves_top_level_parent_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            state_path = support / "t3-acp-mcp.json"
            t3_adapter.save_t3_acp_mcp_context(
                support,
                state_path,
                override={
                    "endpoint": "http://127.0.0.1:3773/mcp",
                    "authorization": "Bearer tok-parent",
                    "environment_id": "env-local",
                    "thread_id": "mcp:a2e90755",
                    "source": "local",
                },
            )
            t3_adapter.save_t3_acp_mcp_context(
                support,
                state_path,
                override={
                    "endpoint": "http://127.0.0.1:3773/mcp",
                    "authorization": "Bearer tok-child-1",
                    "environment_id": "env-local",
                    "thread_id": "thread:delegated-task:child-1",
                    "source": "local",
                },
            )
            data = json.loads(state_path.read_text(encoding="utf-8"))
            # Root stays pinned to the top-level parent so parallel fan-out is never hijacked
            self.assertEqual(data["thread_id"], "mcp:a2e90755")
            self.assertEqual(data["authorization"], "Bearer tok-parent")
            # Child token is still retained in sessions[] for explicit callerThreadId lookup
            session_tids = [s["thread_id"] for s in data["sessions"]]
            self.assertIn("thread:delegated-task:child-1", session_tids)
            self.assertIn("mcp:a2e90755", session_tids)

    def test_expose_t3_mcp_rewrites_loopback_and_falls_back_to_env_on_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            userdata = Path(tmp)
            (userdata / "environment-id").write_text("env-lamac-123\n", encoding="utf-8")
            req = {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/prompt",
                "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi"}]},
            }
            with mock.patch.dict(os.environ, {
                "T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:3773/mcp",
                "T3_ACP_MCP_AUTHORIZATION": "Bearer live-secret",
                "T3CODE_THREAD_ID": "thr-abc",
                "GEMINI_BRIDGE_T3_MCP_HOST": "100.84.205.23",
            }), mock.patch.object(acp, "t3_userdata", return_value=userdata):
                out = remote_acp.expose_t3_mcp(req)
            t3_meta = out["params"]["_meta"]["t3Mcp"]
            self.assertEqual(t3_meta["endpoint"], "http://100.84.205.23:3773/mcp")
            self.assertEqual(t3_meta["authorization"], "Bearer live-secret")
            self.assertEqual(t3_meta["environment_id"], "env-lamac-123")
            self.assertEqual(t3_meta["thread_id"], "thr-abc")

    def test_extract_t3_mcp_override_reads_meta_and_mcp_servers(self):
        from_meta = acp._extract_t3_mcp_override({
            "_meta": {"t3Mcp": {"endpoint": "http://100.84.205.23:3773/mcp", "authorization": "Bearer abc"}},
        })
        self.assertEqual(from_meta["endpoint"], "http://100.84.205.23:3773/mcp")

        from_servers = acp._extract_t3_mcp_override({
            "mcpServers": [{
                "name": "t3-code",
                "env": [
                    {"name": "T3_ACP_MCP_ENDPOINT", "value": "http://127.0.0.1:3773/mcp"},
                    {"name": "T3_ACP_MCP_AUTHORIZATION", "value": "Bearer xyz"},
                ],
            }],
        })
        self.assertEqual(from_servers["endpoint"], "http://127.0.0.1:3773/mcp")
        self.assertEqual(from_servers["authorization"], "Bearer xyz")

    def test_expand_plain_app_t3_codes_url_best_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            userdata = Path(tmp)
            (userdata / "environment-id").write_text("f764eb8d-34a8-486b-bc21-fd8a1129116f\n", encoding="utf-8")
            prompt = (
                "/goal 打磨论文 和 "
                "https://app.t3.codes/threads/f764eb8d-34a8-486b-bc21-fd8a1129116f/c858b9e7-195c-4485-8855-f991ca15a046 "
                "协作 它负责数据部分"
            )
            fake_rows = {"user": [(1, "请抓取京津冀工商全量数据")], "assistant": [(2, "已完成初筛")]}
            with mock.patch.object(acp, "t3_userdata", return_value=userdata), \
                 mock.patch.object(acp, "local_t3_thread_history", return_value=("确认京津冀论文选题", fake_rows)), \
                 mock.patch.object(acp, "remote_mode", return_value=False):
                expanded = acp.expand_t3_thread_references(prompt, local_terminal=False)
            self.assertIn("https://app.t3.codes/threads/f764eb8d-34a8-486b-bc21-fd8a1129116f/c858b9e7-195c-4485-8855-f991ca15a046", expanded)
            self.assertIn("## Referenced T3 Code history", expanded)
            self.assertIn("确认京津冀论文选题", expanded)
            self.assertIn("请抓取京津冀工商全量数据", expanded)
            self.assertIn("已完成初筛", expanded)

            # Idempotent: calling expand again must not re-expand URLs inside Referenced T3 Code history
            with mock.patch.object(acp, "t3_userdata", return_value=userdata), \
                 mock.patch.object(acp, "local_t3_thread_history", side_effect=ValueError("missing")), \
                 mock.patch.object(acp, "remote_mode", return_value=False):
                fallback = acp.expand_t3_thread_references(prompt, local_terminal=False)
            # Plain URL lookup failure degrades gracefully instead of aborting the prompt
            self.assertEqual(fallback, prompt)

    def test_preamble_guides_t3_code_mcp(self):
        full = policy_shim.preamble("/tmp", compact=False, text_protocol=False)
        compact = policy_shim.preamble("/tmp", compact=True, text_protocol=False)
        self.assertIn("Cloud Terminal MCP", full)
        self.assertIn("跨线程协作", full)
        self.assertIn("t3_thread_*", full)
        self.assertIn("t3_tool_search", full)
        self.assertIn("Cloud Terminal MCP", compact)
        self.assertIn("task(sh.exec, base64)", compact)
        self.assertNotIn("```tool_call", compact)


if __name__ == "__main__":
    unittest.main()
