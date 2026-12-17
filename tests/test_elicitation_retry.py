import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

import acp  # noqa: E402
import server  # noqa: E402


class ElicitationRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name)
        self.orig_support = server.SUPPORT
        server.SUPPORT = self.support

    def tearDown(self):
        server.SUPPORT = self.orig_support
        self.tmp.cleanup()

    def _seed_binding(self, *, binding_id="gemini-elicit000000000000000001", conv_id="sidebar.conversation.c_elicit"):
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding_id,
                "conversation_id": conv_id,
                "title": "Elicitation Test",
                "messages": [],
                "unreadable_rows": 0,
                "sync_cursor": [],
                "updated_at": time.time(),
            })
        return binding_id

    def _make_agent(self):
        agent = acp.Agent()
        agent.elicitation_supported = True
        frames = []
        agent.send = lambda msg: frames.append(msg)
        return agent, frames

    def test_should_reset_elicitation_state_preserves_transient_jitter(self):
        self.assertFalse(acp.should_reset_elicitation_state({"status": "attention_required"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "sidebar_waiting"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "helper_busy"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "submission_unknown"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "conversation_not_found"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "result_unavailable"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "running", "code": "helper_busy"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "running", "phase": "read_yielded"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "running", "phase": "sidebar_not_visible"}))
        self.assertFalse(acp.should_reset_elicitation_state({"status": "running", "phase": "waiting_for_input"}))
        self.assertTrue(acp.should_reset_elicitation_state({"status": "running"}))
        self.assertTrue(acp.should_reset_elicitation_state({"status": "completed"}))
        self.assertTrue(acp.should_reset_elicitation_state({"status": "failed"}))
        self.assertTrue(acp.should_reset_elicitation_state({"status": "timed_out"}))

    def test_sync_retries_transient_answer_failure_across_sidebar_jitter_without_reasking(self):
        binding = self._seed_binding()
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-retry-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_elicit",
                "mode": "task",
                "status": "running",
                "prompt_text": "run check",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        card_state = {
            "task_id": "acp-retry-1",
            "binding_id": binding,
            "status": "attention_required",
            "phase": "user_input_required",
            "input_question": "Choose approach",
            "input_options": ["Option A", "Option B"],
            "input_allows_custom_text": True,
        }
        poll_seq = [
            card_state,
            card_state,  # user answers; first answer_task_input returns conversation_not_selected
            {"task_id": "acp-retry-1", "binding_id": binding, "status": "running", "phase": "sidebar_not_visible"},
            {"task_id": "acp-retry-1", "binding_id": binding, "status": "result_unavailable", "code": "helper_busy"},
            card_state,  # retry succeeds!
            {"task_id": "acp-retry-1", "binding_id": binding, "status": "running"},
            {"task_id": "acp-retry-1", "binding_id": binding, "status": "completed", "reply": "Done with custom answer."},
        ]
        idx = {"n": 0}
        agent, frames = self._make_agent()

        def fake_get_result(tid, **kwargs):
            cur = poll_seq[min(idx["n"], len(poll_seq) - 1)]
            idx["n"] += 1
            if idx["n"] == 2:
                elicit_frames = [f for f in frames if f.get("method") == "elicitation/create"]
                self.assertEqual(len(elicit_frames), 1)
                req_id = elicit_frames[0]["id"]
                with agent.state_lock:
                    agent.elicitations[req_id] = {
                        "result": {"action": "accept", "content": {"choice": "1", "custom_text": "2 no opencli"}}
                    }
            return cur

        outcomes = [
            {"status": "conversation_not_selected", "detail": "AX contention"},
            {"status": "input_submitted"},
        ]
        with mock.patch.object(server, "get_result", side_effect=fake_get_result), \
             mock.patch.object(server, "answer_task_input", side_effect=outcomes) as answer_mock, \
             mock.patch.object(acp, "ANSWER_INPUT_RETRY_BACKOFF_SECONDS", (0.0,)), \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            reply = agent.sync_task(binding, "acp-retry-1", threading.Event())

        self.assertEqual(reply, "Done with custom answer.")
        self.assertEqual(answer_mock.call_count, 2)
        self.assertEqual(answer_mock.call_args_list[0].args[3], "2 no opencli")
        self.assertEqual(answer_mock.call_args_list[1].args[3], "2 no opencli")
        elicit_frames = [f for f in frames if f.get("method") == "elicitation/create"]
        self.assertEqual(len(elicit_frames), 1, "Must not re-prompt during retry or sidebar_waiting jitter")

    def test_sync_resets_asked_card_when_answer_retries_exhausted(self):
        binding = self._seed_binding(binding_id="gemini-elicit000000000000000002")
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-exhaust-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_elicit",
                "mode": "task",
                "status": "running",
                "prompt_text": "run check",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        card_state = {
            "task_id": "acp-exhaust-1",
            "binding_id": binding,
            "status": "attention_required",
            "phase": "user_input_required",
            "input_question": "Choose approach",
            "input_options": ["Option A", "Option B"],
        }
        # 1: ask #1; 2: answer #1 fails (retry 1/2); 3: fails (retry 2/2); 4: fails (exhausted -> resets asked_card);
        # 5: ask #2; 6: answer #2 succeeds; 7: completed
        poll_seq = [
            card_state,
            card_state,
            card_state,
            card_state,
            card_state,
            card_state,
            {"task_id": "acp-exhaust-1", "binding_id": binding, "status": "completed", "reply": "Recovered."},
        ]
        idx = {"n": 0}
        answered_ids = set()
        agent, frames = self._make_agent()

        def fake_get_result(tid, **kwargs):
            cur = poll_seq[min(idx["n"], len(poll_seq) - 1)]
            idx["n"] += 1
            for f in frames:
                if f.get("method") == "elicitation/create" and f["id"] not in answered_ids:
                    answered_ids.add(f["id"])
                    with agent.state_lock:
                        agent.elicitations[f["id"]] = {
                            "result": {"action": "accept", "content": {"choice": "0"}}
                        }
            return cur

        outcomes = [
            {"status": "conversation_not_selected"},
            {"status": "conversation_not_selected"},
            {"status": "conversation_not_selected"},
            {"status": "input_submitted"},
        ]
        with mock.patch.object(server, "get_result", side_effect=fake_get_result), \
             mock.patch.object(server, "answer_task_input", side_effect=outcomes) as answer_mock, \
             mock.patch.object(acp, "ANSWER_INPUT_MAX_RETRIES", 2), \
             mock.patch.object(acp, "ANSWER_INPUT_RETRY_BACKOFF_SECONDS", (0.0,)), \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            reply = agent.sync_task(binding, "acp-exhaust-1", threading.Event())

        self.assertEqual(reply, "Recovered.")
        self.assertEqual(answer_mock.call_count, 4)
        elicit_frames = [f for f in frames if f.get("method") == "elicitation/create"]
        self.assertEqual(len(elicit_frames), 2, "Must re-prompt user once retries are exhausted instead of deadlocking")

    def test_no_undefined_self_thought_calls_in_acp(self):
        src = (ROOT / "bridge" / "acp.py").read_text(encoding="utf-8")
        self.assertNotIn("self.thought(", src, "Agent has no thought() method; must use self.update(..., agent_thought_chunk)")

    def test_record_observation_preserves_user_input_on_waiting_for_input_fallback(self):
        binding = self._seed_binding(binding_id="gemini-elicit000000000000000003")
        with server.journal() as db:
            item = {
                "task_id": "acp-wait-fallback-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_elicit",
                "mode": "task",
                "status": "attention_required",
                "phase": "user_input_required",
                "input_question": "Confirm action?",
                "input_options": ["Allow", "Deny"],
                "input_allows_custom_text": True,
                "prompt_text": "do work",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            }
            server.save(db, item)
            out = server.record_observation(
                db,
                dict(item),
                {"conversationId": "sidebar.conversation.c_elicit"},
                {"status": "running", "phase": "waiting_for_input"},
            )
        self.assertEqual(out["status"], "attention_required")
        self.assertEqual(out["phase"], "user_input_required")
        self.assertEqual(out["input_question"], "Confirm action?")
        self.assertEqual(out["input_options"], ["Allow", "Deny"])
        self.assertTrue(out.get("input_allows_custom_text"))

    def test_multi_select_schema_omits_min_items_when_custom_text_allowed(self):
        agent, frames = self._make_agent()
        agent.ask_task_input(
            "sess-1", "t-1", "Pick items", ["A", "B"],
            multi_select=True, allows_custom_text=True,
        )
        schema = frames[-1]["params"]["requestedSchema"]
        self.assertNotIn("minItems", schema["properties"]["choice"])
        self.assertEqual(schema["required"], [])

        agent.ask_task_input(
            "sess-1", "t-2", "Pick items", ["A", "B"],
            multi_select=True, allows_custom_text=False,
        )
        schema2 = frames[-1]["params"]["requestedSchema"]
        self.assertEqual(schema2["properties"]["choice"]["minItems"], 1)
        self.assertEqual(schema2["required"], ["choice"])

    def test_answer_task_input_rejects_empty_and_multi_choice_on_single_select(self):
        binding = self._seed_binding(binding_id="gemini-elicit000000000000000004")
        with server.journal() as db:
            server.save(db, {
                "task_id": "srv-single-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_elicit",
                "mode": "task",
                "status": "attention_required",
                "phase": "user_input_required",
                "input_question": "Pick one",
                "input_options": ["A", "B"],
                "input_multi_select": False,
                "prompt_text": "q",
                "marker": "m-1",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })
        self.assertEqual(
            server.answer_task_input("srv-single-1", "Pick one", ["A", "B"], [], cancelled=threading.Event())["status"],
            "task_input_changed",
        )
        self.assertEqual(
            server.answer_task_input("srv-single-1", "Pick one", ["A", "B"], ["A", "B"], cancelled=threading.Event())["status"],
            "task_input_changed",
        )

    def test_sync_handles_input_skipped_and_reprompts_on_empty_accept(self):
        binding = self._seed_binding(binding_id="gemini-elicit000000000000000005")
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-skip-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_elicit",
                "mode": "task",
                "status": "running",
                "prompt_text": "q",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })
        card_state = {
            "task_id": "acp-skip-1",
            "binding_id": binding,
            "status": "attention_required",
            "phase": "user_input_required",
            "input_question": "Optional Q",
            "input_options": ["Opt 1", "Opt 2"],
            "input_multi_select": True,
            "input_can_skip": True,
        }
        poll_seq = [
            card_state,
            card_state,
            card_state,
            card_state,
            {"task_id": "acp-skip-1", "binding_id": binding, "status": "completed", "reply": "Skipped ok."},
        ]
        idx = {"n": 0}
        agent, frames = self._make_agent()
        seen_ids = []

        def fake_get_result(tid, **kwargs):
            cur = poll_seq[min(idx["n"], len(poll_seq) - 1)]
            idx["n"] += 1
            for f in frames:
                if f.get("method") == "elicitation/create" and f["id"] not in seen_ids:
                    seen_ids.append(f["id"])
                    if len(seen_ids) == 1:
                        resp = {"result": {"action": "accept", "content": {"choice": []}}}
                    else:
                        resp = {"result": {"action": "cancel"}}
                    with agent.state_lock:
                        agent.elicitations[f["id"]] = resp
            return cur

        with mock.patch.object(server, "get_result", side_effect=fake_get_result), \
             mock.patch.object(server, "answer_task_input", return_value={"status": "input_skipped"}) as answer_mock, \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            reply = agent.sync_task(binding, "acp-skip-1", threading.Event())

        self.assertEqual(reply, "Skipped ok.")
        self.assertEqual(answer_mock.call_count, 1)
        self.assertEqual(answer_mock.call_args.args[3], "__skip__")
        self.assertEqual(len(seen_ids), 2)


if __name__ == "__main__":
    unittest.main()
