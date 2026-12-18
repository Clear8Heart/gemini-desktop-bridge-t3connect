import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))

import acp
import acp_context
import acp_pool
import acp_skills


class HandoffCommandTests(unittest.TestCase):
    def test_parse_handoff_command_variants(self):
        self.assertEqual(acp_skills.parse_handoff_command("/handoff"), ("handoff", ""))
        self.assertEqual(acp_skills.parse_handoff_command("  /HANDOFF  "), ("handoff", ""))
        self.assertEqual(
            acp_skills.parse_handoff_command("/handoff deemac 继续核验 Stage B"),
            ("handoff", "deemac 继续核验 Stage B"),
        )
        self.assertIsNone(acp_skills.parse_handoff_command("/handoff2 foo"))
        self.assertIsNone(acp_skills.parse_handoff_command("hello /handoff"))

    def test_handoff_command_registered_in_discover(self):
        with tempfile.TemporaryDirectory() as td:
            cmds, _ = acp_skills.discover_skill_commands(skill_dirs=(Path(td),))
            names = [c["name"] for c in cmds]
            self.assertIn("handoff", names)
            self.assertIn("sync", names)
            self.assertIn("goal", names)

    def test_bridge_prompt_mounts_t3_thread_read_with_history(self):
        with tempfile.TemporaryDirectory() as td:
            prompt = acp_context.bridge_prompt(
                "继续核验 Stage B",
                [],
                [],
                ["User: 上一轮问题", "Assistant: 上一轮结论"],
                td,
                Path(td) / "staging",
                compact=False,
                handoff_thread={"threadId": "thread-123", "environmentId": "env-abc"},
                acp_mod=acp,
            )
            self.assertIn("T3 Thread: thread-123", prompt)
            self.assertIn('mcp=t3_thread_read({"threadId":"thread-123","environmentId":"env-abc"})', prompt)
            self.assertIn("User: 上一轮问题", prompt)
            self.assertIn("继续核验 Stage B", prompt)

    def test_bridge_prompt_mounts_t3_thread_read_without_history(self):
        with tempfile.TemporaryDirectory() as td:
            prompt = acp_context.bridge_prompt(
                "继续推进",
                [],
                [],
                [],
                td,
                Path(td) / "staging",
                compact=False,
                handoff_thread={"threadId": "thread-456", "environmentId": "env-xyz"},
                acp_mod=acp,
            )
            self.assertIn("T3 Code 一键转交上下文", prompt)
            self.assertIn("thread-456", prompt)
            self.assertIn("t3_thread_read", prompt)
            self.assertIn('"view":"messages"', prompt)
            self.assertIn("继续推进", prompt)

    def test_pool_parse_and_rewrite_handoff(self):
        self.assertEqual(acp_pool._parse_handoff_command("/handoff"), "")
        self.assertEqual(
            acp_pool._parse_handoff_command("/handoff deemac 继续做"),
            "deemac 继续做",
        )
        self.assertIsNone(acp_pool._parse_handoff_command("/handoffx"))
        req = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "session/prompt",
            "params": {
                "sessionId": "s1",
                "prompt": [{"type": "text", "text": "/handoff deemac 继续核验"}],
            },
        }
        rewritten = acp_pool._rewrite_prompt_handoff_text(req, "继续核验")
        self.assertEqual(rewritten["params"]["prompt"][0]["text"], "/handoff 继续核验")
        rewritten_empty = acp_pool._rewrite_prompt_handoff_text(req, "")
        self.assertEqual(rewritten_empty["params"]["prompt"][0]["text"], "/handoff")



    def test_auto_handoff_limits_env_and_defaults(self):
        with mock.patch.dict("os.environ", {"GEMINI_AUTO_HANDOFF_MAX_TURNS": "18", "GEMINI_AUTO_HANDOFF_MAX_BYTES": "250000"}):
            self.assertEqual(acp._auto_handoff_limits(), (18, 250000))
        with mock.patch.dict("os.environ", {"GEMINI_AUTO_HANDOFF_MAX_TURNS": "0", "GEMINI_AUTO_HANDOFF_MAX_BYTES": "0"}):
            self.assertEqual(acp._auto_handoff_limits(), (0, 0))

    def test_check_long_conversation_auto_handoff_triggers_and_skips(self):
        import contextlib
        from datetime import datetime
        agent = object.__new__(acp.Agent)
        fake_stored = {"conversation_id": "sidebar.conversation.c_big", "messages": []}
        cfg = {
            "max_turns": 24,
            "max_bytes": 320_000,
            "min_idle_seconds": 3600,
            "quiet_window_start_hour": 1,
            "quiet_window_end_hour": 7,
            "quiet_window_min_idle_seconds": 900,
        }
        day_now = datetime(2026, 12, 18, 15, 0, 0).timestamp()
        day_active = datetime(2026, 12, 18, 14, 50, 0).timestamp()   # 10 min ago
        day_idle = datetime(2026, 12, 18, 13, 30, 0).timestamp()     # 90 min ago
        quiet_now = datetime(2026, 12, 18, 1, 20, 0).timestamp()
        quiet_active = datetime(2026, 12, 18, 1, 10, 0).timestamp()  # 10 min ago (active)
        quiet_paused = datetime(2026, 12, 18, 0, 50, 0).timestamp()  # 30 min ago (crossed 01:00)

        @contextlib.contextmanager
        def fake_read_journal():
            yield object()

        with mock.patch.object(acp.server, "read_journal", fake_read_journal), \
             mock.patch.object(acp.server, "binding", return_value=fake_stored), \
             mock.patch.object(acp, "_auto_handoff_config", return_value=cfg):
            # Below limits -> None
            with mock.patch("chatstore.read_chatstore_turns", return_value={"updated_at": day_idle - 978307200.0, "turns": [{"bytes": 1000}] * 10}):
                self.assertIsNone(agent._check_long_conversation_auto_handoff("conv-1", now_ts=day_now))
            # Exceeds limits but active daytime (10 min idle) -> protected, None
            with mock.patch("chatstore.read_chatstore_turns", return_value={"updated_at": day_active - 978307200.0, "turns": [{"bytes": 1000}] * 30}):
                self.assertIsNone(agent._check_long_conversation_auto_handoff("conv-1", now_ts=day_now))
            # Missing timestamp -> fail-safe, None
            with mock.patch("chatstore.read_chatstore_turns", return_value={"turns": [{"bytes": 1000}] * 30}):
                self.assertIsNone(agent._check_long_conversation_auto_handoff("conv-1", now_ts=day_now))
            # Active late-night chat (< 15 min idle) -> protected, None
            with mock.patch("chatstore.read_chatstore_turns", return_value={"updated_at": quiet_active - 978307200.0, "turns": [{"bytes": 1000}] * 30}):
                self.assertIsNone(agent._check_long_conversation_auto_handoff("conv-1", now_ts=quiet_now))
            # Exceeds turn limit + idle >= 60 min -> triggers with reason='idle'
            with mock.patch("chatstore.read_chatstore_turns", return_value={"updated_at": day_idle - 978307200.0, "turns": [{"bytes": 1000}] * 24}):
                hit = agent._check_long_conversation_auto_handoff("conv-1", now_ts=day_now)
                self.assertIsNotNone(hit)
                self.assertEqual(hit["turns"], 24)
                self.assertEqual(hit["reason"], "idle")
            # Exceeds byte limit + quiet window pause (>= 15 min) -> triggers with reason='quiet_window'
            with mock.patch("chatstore.read_chatstore_turns", return_value={"updated_at": quiet_paused - 978307200.0, "turns": [{"bytes": 40_000}] * 9}):
                hit = agent._check_long_conversation_auto_handoff("conv-1", now_ts=quiet_now)
                self.assertIsNotNone(hit)
                self.assertEqual(hit["bytes"], 360_000)
                self.assertEqual(hit["reason"], "quiet_window")

if __name__ == "__main__":
    unittest.main()
