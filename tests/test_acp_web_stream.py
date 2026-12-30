import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp


class DummyAgent(acp.Agent):
    def __init__(self, effort="high"):
        self.events = []
        self.state_lock = threading.Lock()
        self.active_task_ids = {}
        self._active_goal_turn_meta = {}
        self._last_turn_tool_calls = {}
        self._effort = effort

    def update(self, session, payload, **extra):
        self.events.append(payload)

    def _prepare_turn_payload(self, session, parts, message, context, binding, pending, thread, task_id, staging, **kw):
        args = {"message": message, "effort": self._effort, "mode": "task", "task_id": task_id}
        return args, message, [], False, None, False


class TestAcpWebStream(unittest.TestCase):
    def _run_turn(self, fake_complete, effort="high", binding=None):
        agent = DummyAgent(effort=effort)

        class FakeWebRouter:
            def __init__(self, cfg):
                self.cfg = cfg

            def select(self, req):
                return {"id": "gemini-helium-task", "efforts": ["low", "medium", "high"]}

            def complete(self, tid, model, message, effort, notify, cancelled):
                return fake_complete(notify)

        with mock.patch.object(acp, "WebRouter", FakeWebRouter):
            return agent, agent._execute_prompt_turn(
                "s1", [], "hello", {}, binding, "p1", None, threading.Event()
            )

    def test_t3_context_does_not_trigger_web_mcp_routing(self):
        wrapped = (
            "<t3_code_instructions>\n"
            "<context>t3_thread_read({threadId: 'old'})</context>\n"
            "<user_request>\n"
            "npx skills@latest add s1dashu/ip-as-logo-skill\n"
            "</user_request>\n"
            "</t3_code_instructions>"
        )
        self.assertFalse(acp._prompt_has_mcp_intent([{"type": "text", "text": wrapped}]))
        self.assertTrue(acp._prompt_has_mcp_intent([{"type": "text", "text": "Use T3 Code MCP to inspect the project"}]))

    def test_bound_high_uses_web_task_and_preserves_native_binding(self):
        def fake_complete(notify):
            notify({"content": "MCP result"})
            return {"content": "MCP result", "reasoning_content": ""}

        agent, (status, binding, reply) = self._run_turn(fake_complete, binding="gemini-bound")
        self.assertEqual(status, "completed")
        self.assertEqual(binding, "gemini-bound")
        self.assertEqual(reply, "MCP result")
        self.assertIn("Web Bridge Task", [e.get("title") for e in agent.events if e.get("sessionUpdate") == "tool_call_update"])

    def test_streams_thought_and_content_incrementally_without_duplication(self):
        def fake_complete(notify):
            notify({"reasoning_content": "step 1"})
            notify({"content": "Hello "})
            notify({"content": "world!"})
            return {"content": "Hello world!", "reasoning_content": "step 1"}

        agent, (status, binding, reply) = self._run_turn(fake_complete)
        self.assertEqual(status, "completed")
        self.assertIsNone(binding)
        self.assertEqual(reply, "Hello world!")

        thoughts = [e["content"]["text"] for e in agent.events if e.get("sessionUpdate") == "agent_thought_chunk"]
        msgs = [e["content"]["text"] for e in agent.events if e.get("sessionUpdate") == "agent_message_chunk"]
        self.assertEqual(thoughts, ["step 1"])
        self.assertEqual(msgs, ["Hello ", "world!"])

    def test_fallback_when_no_content_chunks_notified(self):
        def fake_complete(notify):
            notify({"reasoning_content": "only thought"})
            return {"content": "Final reply", "reasoning_content": "only thought"}

        agent, (status, _, reply) = self._run_turn(fake_complete)
        self.assertEqual(status, "completed")
        self.assertEqual(reply, "Final reply")
        msgs = [e["content"]["text"] for e in agent.events if e.get("sessionUpdate") == "agent_message_chunk"]
        self.assertEqual(msgs, ["Final reply"])

    def test_multi_round_mcp_stream_does_not_duplicate_final_reply(self):
        def fake_complete(notify):
            notify({"content": "Checking... "})
            notify({"content": "Done!"})
            return {"content": "Done!", "reasoning_content": ""}

        agent, (status, _, reply) = self._run_turn(fake_complete)
        self.assertEqual(status, "completed")
        self.assertEqual(reply, "Done!")
        msgs = [e["content"]["text"] for e in agent.events if e.get("sessionUpdate") == "agent_message_chunk"]
        self.assertEqual(msgs, ["Checking... ", "Done!"])


if __name__ == "__main__":
    unittest.main()
