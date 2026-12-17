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


if __name__ == "__main__":
    unittest.main()
