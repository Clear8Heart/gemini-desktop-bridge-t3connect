#!/usr/bin/env python3
"""Phase 1 regression tests for scheduling, BridgeGate, native MCP preamble, and sync safety."""

import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import policy_shim  # noqa: E402
import server  # noqa: E402


class Phase1RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        self._orig_max_tools = server._MCP_OBSERVED_MAX_TOOLS
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        server._MCP_OBSERVED_MAX_TOOLS = 0
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        server._MCP_OBSERVED_MAX_TOOLS = self._orig_max_tools
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def test_answer_input_is_not_in_read_actions(self):
        self.assertNotIn("answer-input", server.READ_ACTIONS)
        self.assertEqual(server.READ_ACTIONS, {"query", "snapshot"})

    def test_submit_to_window_waits_for_mcp_gate_outside_submission_priority(self):
        events = []

        @contextlib.contextmanager
        def fake_priority(cancelled):
            events.append("enter_priority")
            try:
                yield
            finally:
                events.append("exit_priority")

        def fake_wait(cancelled=None):
            events.append("wait_mcp")
            return 0

        with mock.patch.object(server, "wait_for_mcp_registration_ready", side_effect=fake_wait), \
             mock.patch.object(server, "submission_priority", side_effect=fake_priority), \
             mock.patch.object(server, "prepare_submission", return_value=({"status": "completed"}, None)):
            result = server.submit_to_window("task", {"task_id": "acp-gate-order", "message": "hi"}, (), threading.Event())

        self.assertEqual(result["status"], "completed")
        self.assertEqual(events, ["wait_mcp", "enter_priority", "exit_priority"])

    def test_bridge_gate_uses_512kb_tail_and_dynamic_ceiling(self):
        self.assertEqual(server._DIAG_TAIL_BYTES, 524288)
        now = 2_000_000.0
        # 65 tools (< 72 observed ceiling) must still gate as cold-start without <= 57 hardcode
        state_below = {
            "last_reg_start": now - 2.0,
            "last_reg_ok": now - 1.0,
            "last_reg_tools": 65,
            "max_reg_tools": 72,
            "last_err": 0.0,
            "last_relaunch_at": 0.0,
        }
        self.assertEqual(
            server._mcp_gate_block_reason(state_below, now, expect_custom_mcp=True),
            "cold_start_65_tools",
        )
        # Steady-state host with 50 tools == observed ceiling must NOT gate
        state_steady = {
            "last_reg_start": now - 2.0,
            "last_reg_ok": now - 1.0,
            "last_reg_tools": 50,
            "max_reg_tools": 50,
            "last_err": 0.0,
            "last_relaunch_at": now - 5.0,
        }
        self.assertIsNone(server._mcp_gate_block_reason(state_steady, now, expect_custom_mcp=True))
        # Explicit env ceiling overrides observed ceiling
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_EXPECTED_MCP_TOOLS": "60"}, clear=False):
            self.assertEqual(
                server._mcp_gate_block_reason(state_steady, now, expect_custom_mcp=True),
                "cold_start_50_tools",
            )

    def test_bridge_gate_uds_probe_and_incremental_log_cursor(self):
        import bridge_gate

        bridge_gate.reset_caches()
        self.assertEqual(
            bridge_gate.probe_daemon_readiness(lambda timeout=0.8: {"status": "ready", "ax_backoff_s": 0, "queued": 1}),
            {"daemon_alive": True, "block_reason": None, "queued": 1},
        )
        self.assertEqual(
            bridge_gate.probe_daemon_readiness(lambda timeout=0.8: {"status": "ready", "ax_backoff_s": 2.5}),
            {"daemon_alive": True, "block_reason": "daemon_ax_backoff"},
        )
        self.assertEqual(
            bridge_gate.probe_daemon_readiness(lambda timeout=0.8: {"status": "daemon_restarting"}),
            {"daemon_alive": True, "block_reason": "daemon_restarting"},
        )
        self.assertEqual(
            bridge_gate.probe_daemon_readiness(lambda timeout=0.8: None),
            {"daemon_alive": False, "block_reason": None},
        )

        logs_dir = Path(self.tmp.name) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "diagnostic-test.log"
        log_file.write_text(
            "20261214-060000.000 [RemoteControl] Registering with 52 tools\n",
            encoding="utf-8",
        )
        st1 = bridge_gate.read_gemini_mcp_gate_state(self.support, logs_dir=logs_dir)
        self.assertEqual(st1["last_reg_tools"], 52)
        self.assertEqual(st1["last_reg_ok"], 0.0)
        offset1 = bridge_gate._LOG_CURSOR_CACHE[str(logs_dir)]["offset"]
        self.assertGreater(offset1, 0)

        # Append registration success: incremental cursor should advance and pick it up
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write("20261214-060002.500 [RemoteControl] Device registered successfully\n")
        st2 = bridge_gate.read_gemini_mcp_gate_state(self.support, logs_dir=logs_dir)
        self.assertEqual(st2["last_reg_tools"], 52)
        self.assertGreater(st2["last_reg_ok"], st2["last_reg_start"])
        offset2 = bridge_gate._LOG_CURSOR_CACHE[str(logs_dir)]["offset"]
        self.assertGreater(offset2, offset1)
        bridge_gate.reset_caches()

    def test_preamble_defaults_to_native_mcp_without_tool_call_protocol(self):
        full = policy_shim.preamble("/tmp", compact=False, text_protocol=False)
        compact = policy_shim.preamble("/tmp", compact=True, text_protocol=False)
        self.assertIn("Cloud Terminal MCP", full)
        self.assertIn("task(task='sh.exec'", full)
        self.assertIn("登记任务：", full)
        self.assertNotIn("```tool_call", full)
        self.assertIn("Cloud Terminal MCP", compact)
        self.assertIn("task(sh.exec", compact)
        self.assertNotIn("```tool_call", compact)

        fallback = policy_shim.preamble("/tmp", compact=False, text_protocol=True)
        self.assertNotIn("```tool_call", fallback)
        self.assertIn("Cloud Terminal MCP", fallback)
        self.assertEqual(fallback, full)

    def test_sync_task_normalizes_failure_placeholder_before_acp_delivered_check(self):
        binding = "gemini-" + "d" * 24
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-placeholder-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_ph1",
                "mode": "task",
                "marker": "[Gemini Bridge ph1]",
                "status": "completed",
                "reply": "出了点问题。\n请稍后重试。",
                "acp_delivered": True,
                "expires_at": time.time() + 300,
            })

        agent = acp.Agent()
        with mock.patch.object(server, "get_result", return_value={"status": "completed", "reply": "已恢复正常回复", "binding_id": binding}):
            result = agent.sync_task(binding, "acp-placeholder-1", threading.Event())
        self.assertEqual(result, "已恢复正常回复")
        with server.read_journal() as db:
            stored = server.read_task(db, "acp-placeholder-1")
            self.assertNotEqual(stored.get("reply"), "出了点问题。\n请稍后重试。")

    def test_t3_status_returns_remote_even_when_local_sqlite_exists(self):
        binding = "gemini-" + "e" * 24
        fake_userdata = Path(self.tmp.name) / "t3-userdata"
        fake_userdata.mkdir(parents=True, exist_ok=True)
        (fake_userdata / "statev2.sqlite").write_bytes(b"sqlite")
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_REMOTE": "1"}, clear=False), \
             mock.patch.object(acp, "t3_userdata", return_value=fake_userdata):
            status = acp.t3_status(binding)
        self.assertEqual(
            status,
            {"binding_id": binding, "t3_status": "remote", "running": False, "auto_sync": False},
        )

    def test_prompt_truncation_preserves_message_header_and_appends_notice(self):
        frames = []
        agent = acp.Agent(frames.append)
        captured = {}

        def fake_call(name, args, **kwargs):
            captured["message"] = args["message"]
            return {"status": "completed", "reply": "ok", "new_conversation_id": "sidebar.conversation.c_trunc"}

        long_body = "HEADER_KEEP_ME\n" + ("X" * (server.MAX_MESSAGE_CHARS - 20)) + "\nTAIL_DROP_ME"
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-trunc-test"}, clear=False), \
             mock.patch.object(acp, "bridge_prompt", return_value=long_body), \
             mock.patch.object(server, "call", side_effect=fake_call):
            session = acp.t3_session_id()
            agent.working_directories[session] = str(self.tmp.name)
            agent.prompt(1, session, [{"type": "text", "text": "trigger"}], threading.Event())

        sent = captured["message"]
        self.assertLessEqual(len(sent), server.MAX_MESSAGE_CHARS)
        self.assertIn("HEADER_KEEP_ME", sent)
        self.assertNotIn("TAIL_DROP_ME", sent)
        self.assertTrue(sent.endswith("[消息过长，尾部已截断]"))


if __name__ == "__main__":
    unittest.main()
