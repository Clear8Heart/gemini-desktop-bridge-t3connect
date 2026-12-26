import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import server
import acp
import acp_errors


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.work_dir = Path(self.tmp.name) / "project"
        self.support.mkdir()
        self.work_dir.mkdir()
        (self.support / "input-mode").write_text("foreground\n", encoding="utf-8")
        self.file_a = self.work_dir / "a.txt"
        self.file_a.write_text("a", encoding="utf-8")
        self.file_b = self.work_dir / "b.pdf"
        self.file_b.write_bytes(b"%PDF-test")
        self.patch_support = mock.patch.object(server, "SUPPORT", self.support)
        self.patch_diag = mock.patch.object(acp_errors, "DIAGNOSTIC_LOG_PATH", self.support / "diagnostics.jsonl")
        self.patch_support.start()
        self.patch_diag.start()

    def tearDown(self):
        self.patch_diag.stop()
        self.patch_support.stop()
        self.tmp.cleanup()

    def test_dispatch_allows_null_params_and_rejects_non_dict(self):
        self.assertFalse(hasattr(server, "dispatch"))
        frames = []
        agent = acp.Agent(frames.append)
        agent.dispatch({"id": 1, "method": "session/list", "params": None})
        self.assertNotIn("error", frames[-1])
        self.assertIn("sessions", frames[-1]["result"])

        agent.dispatch({"id": 2, "method": "session/list", "params": ["bad"]})
        self.assertNotIn("result", frames[-1])
        self.assertEqual(frames[-1]["error"]["code"], -32602)

        with self.assertRaisesRegex(ValueError, "arguments must be an object"):
            server.call("gemini_health", ["bad"])

    def test_null_health_arguments_and_lock_independence(self):
        with mock.patch.object(server, "invoke", return_value={"status": "ready", "may_have_submitted": False}) as helper:
            with server.journal():
                result = server.call("gemini_health", None)
                self.assertEqual(result, {"status": "ready"})
                helper.assert_called_once_with("health", 5)
        with self.assertRaisesRegex(ValueError, "arguments must be an object"):
            server.call("gemini_health", [])

    def test_native_binding_keeps_identity_and_history_across_window_changes(self):
        native = "sidebar.conversation.example"
        first = [{"role": "user", "text": "old prompt"}, {"role": "assistant", "text": "old answer"}]
        newer = first + [{"role": "user", "text": "new prompt"}]
        snapshot = {"status": "ready", "conversation_id": native, "title": "Title",
                    "unreadable_rows": 0, "messages": first}
        with mock.patch.object(server, "invoke", side_effect=[
            snapshot, {"status": "not_selected"}, {**snapshot, "messages": newer},
        ]) as helper:
            bound = server.call("gemini_bind_conversation", {})
            args = {"binding_id": bound["binding_id"]}
            self.assertNotIn("conversation_id", bound)
            self.assertEqual(server.call("gemini_read_conversation", args)["messages"], first)
            self.assertEqual(server.call("gemini_read_conversation", args)["messages"], newer)
            self.assertEqual(helper.call_args.kwargs["conversationID"], native)
            self.assertEqual(helper.call_args.kwargs["conversationTitle"], "Title")
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            args.update(task_id="bound-test", message="next turn")
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "running")
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "running")
            self.assertEqual(helper.call_count, 1)
            self.assertEqual(helper.call_args.kwargs["conversationID"], native)
            self.assertEqual(helper.call_args.kwargs["conversationTitle"], "Title")
            self.assertIsNone(helper.call_args.kwargs["directory"])
            pin = self.support / "conversation-pins" / "bound-test.json"
            self.assertEqual(json.loads(pin.read_text())["conversation_id"], native)
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "done"}) as helper:
            self.assertEqual(server.get_result("bound-test", force_lookup=True)["status"], "completed")
            self.assertFalse(pin.exists())
            self.assertEqual(helper.call_args.kwargs["conversationTitle"], "Title")

    def test_bound_tasks_can_overlap_and_poll_their_own_conversations(self):
        def snapshot(name):
            return {"status": "ready", "conversation_id": "sidebar.conversation." + name,
                    "title": name, "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", side_effect=[snapshot("first"), snapshot("second")]):
            first, second = [server.call("gemini_bind_conversation", {})["binding_id"] for _ in range(2)]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0,
        }) as submit:
            for name, binding in (("first", first), ("second", second)):
                self.assertEqual(server.call("gemini_submit_task", {
                    "task_id": name, "binding_id": binding, "message": name,
                })["status"], "running")
            with mock.patch.object(server, "invoke", return_value={"status": "running"}):
                duplicate = server.call("gemini_submit_task", {
                    "task_id": "first-next", "binding_id": first, "message": "next",
                })
                self.assertEqual(duplicate["active_task_id"], "first")
                self.assertEqual(duplicate["status"], "busy")
            self.assertEqual(submit.call_count, 2)
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "attention_required"}, {"status": "completed", "reply": "second reply"},
            {"status": "completed", "reply": "first reply"},
        ]) as query:
            self.assertEqual(server.call("gemini_get_result", {"task_id": "first"})["status"], "attention_required")
            self.assertEqual(server.call("gemini_get_result", {"task_id": "second"})["reply"], "second reply")
            self.assertEqual(server.call("gemini_get_result", {"task_id": "first"})["reply"], "first reply")
            self.assertEqual([call.kwargs["conversationID"] for call in query.call_args_list], [
                "sidebar.conversation.first", "sidebar.conversation.second", "sidebar.conversation.first",
            ])
        self.assertEqual(list((self.support / "conversation-pins").glob("*.json")), [])

    def test_a_slow_read_does_not_block_a_submission_to_another_task(self):
        with server.journal() as db:
            for name in ("first", "second"):
                server.save_conversation(db, {
                    "binding_id": name, "conversation_id": f"sidebar.conversation.{name}",
                    "messages": [], "unreadable_rows": 0, "title": name, "updated_at": time.time(),
                })
        reading = threading.Event()
        release = threading.Event()
        observation = []

        def query(*args, **kwargs):
            reading.set()
            if not release.wait(5):
                raise TimeoutError("Timed out waiting for the concurrent submission")
            return {"status": "completed", "reply": "first reply"}

        def send(*args, **kwargs):
            self.assertTrue(server.submission_pending())
            self.assertEqual(real_invoke("snapshot", 1)["status"], "submission_pending")
            return {"status": "running", "previous_prompt_id": "userMessage.anchor"}

        real_invoke = server.invoke
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=send):
            server.call("gemini_submit_task", {"task_id": "first", "binding_id": "first", "message": "ask first"})
            with mock.patch.object(server, "invoke", side_effect=query) as helper:
                reader = threading.Thread(target=lambda: observation.append(server.get_result("first")))
                reader.start()
                try:
                    self.assertTrue(reading.wait(2))
                    result = server.call("gemini_submit_task", {
                        "task_id": "second", "binding_id": "second", "message": "ask second",
                    })
                    self.assertEqual(result["status"], "running")
                    self.assertFalse(observation)
                    self.assertEqual(helper.call_args.kwargs["previousPromptID"], "userMessage.anchor")
                finally:
                    release.set()
                    reader.join(5)
        self.assertEqual(observation[0]["reply"], "first reply")
        self.assertFalse(server.submission_pending())

    def test_cancelled_queued_submission_never_launches_a_second_helper(self):
        with server.journal() as db:
            for name in ("first", "second"):
                server.save_conversation(db, {
                    "binding_id": name, "conversation_id": f"sidebar.conversation.{name}",
                    "messages": [], "unreadable_rows": 0, "title": name, "updated_at": time.time(),
                })
        first_launch = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()
        failures = []

        def send(*args, **kwargs):
            first_launch.set()
            release.wait(5)
            return {"status": "running"}

        def submit(name, cancellation=None):
            try:
                server.call("gemini_submit_task", {"task_id": name, "binding_id": name, "message": name},
                            cancelled=cancellation)
            except server.BridgeBusy as error:
                failures.append(str(error))

        first = threading.Thread(target=submit, args=("first",))
        second = threading.Thread(target=submit, args=("second", cancelled))
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=send) as helper:
            first.start()
            try:
                self.assertTrue(first_launch.wait(2))
                second.start()
                second.join(0.15)
                self.assertTrue(second.is_alive())
                cancelled.set()
                second.join(2)
                self.assertFalse(second.is_alive())
                helper.assert_called_once()
                self.assertIn("cancelled", failures[0])
            finally:
                release.set()
                first.join(5)
        with server.read_journal() as db:
            self.assertIsNone(server.read_task(db, "second"))

    def test_stop_priority_blocks_reads_before_the_stop_reaches_the_ui(self):
        with server.stop_priority():
            self.assertTrue(server.submission_pending())
            self.assertEqual(
                server.invoke("snapshot", 1)["status"],
                "submission_pending",
            )
        self.assertFalse(server.submission_pending())

    def test_expired_bound_task_does_not_block_a_new_explicit_prompt(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Example", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as submit:
            args = {"task_id": "old", "binding_id": binding, "message": "First request"}
            server.call("gemini_submit_task", args)
            with server.journal() as db:
                task = json.loads(db.execute("SELECT item FROM task WHERE id='old'").fetchone()[0])
                task.update(status="timed_out", expires_at=0)
                server.save(db, task)
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "timed_out")
            self.assertEqual(submit.call_count, 1)
            self.assertEqual(server.call("gemini_submit_task", {
                **args, "task_id": "next", "message": "Second request",
            })["status"], "running")
            self.assertEqual(submit.call_count, 2)
            with server.journal() as db:
                server.resume_tracking(db, task)
                self.assertEqual(task["status"], "timed_out")

    def test_bound_query_without_arm_record_uses_unique_prompt_for_recovery(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Example", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "helper_timeout", "may_have_submitted": True,
        }):
            self.assertEqual(server.call("gemini_submit_task", {
                "task_id": "uncertain", "binding_id": binding, "message": "Unique request",
            })["status"], "submission_unknown")
        with mock.patch.object(server, "invoke", return_value={
            "status": "completed", "reply": "Recovered", "turn_observed": True,
        }) as query:
            self.assertEqual(server.call("gemini_get_result", {"task_id": "uncertain"})["reply"], "Recovered")
            self.assertEqual(query.call_args.kwargs.get("message"), "Unique request")
            self.assertEqual(query.call_args.kwargs.get("priorMatches"), 0)
            self.assertEqual(query.call_args.args[:2], ("query", 300))

    def test_bound_sidebar_wait_keeps_uncertain_submission_and_throttles_fallback(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "submission_unknown"}):
            server.call("gemini_submit_task", {"task_id": "sidebar", "binding_id": binding, "message": "Request"})
        with server.journal() as db:
            item = json.loads(db.execute("SELECT item FROM task WHERE id='sidebar'").fetchone()[0])
            item["next_sidebar_lookup"] = 0
            server.save(db, item)
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "sidebar_waiting", "phase": "sidebar_not_visible"},
            {"status": "sidebar_waiting", "phase": "awaiting_sidebar_status"},
            {"status": "completed", "reply": "Result", "turn_observed": True},
        ]) as helper:
            args = {"task_id": "sidebar"}
            missed = server.call("gemini_get_result", args)
            self.assertEqual(missed["status"], "submission_unknown")
            self.assertEqual(missed["phase"], "sidebar_not_visible")
            self.assertNotIn("gemini_reopened", missed)
            self.assertEqual(server.call("gemini_get_result", args)["phase"], "awaiting_sidebar_status")
            self.assertEqual(server.call("gemini_get_result", args)["reply"], "Result")
            self.assertEqual([call.kwargs["allowUnlabelledLookup"] for call in helper.call_args_list],
                             [True, False, False])
            self.assertEqual([call.kwargs.get("conversationTitle") for call in helper.call_args_list],
                             ["Task", None, None])

    def test_bound_press_needs_turn_evidence_despite_sidebar_and_timeouts(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.bound",
                "title": "Bound", "messages": [{"role": "user", "text": "Earlier"}], "unreadable_rows": 0,
            })["binding_id"]
        args = {"task_id": "acp-bound-check", "binding_id": binding, "message": "Next"}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "previous_prompt_text": "Earlier", "submission_timings_ms": {"press": 0},
        }) as send:
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "submission_unknown")
            with mock.patch.object(server, "invoke", side_effect=[
                {"status": "sidebar_waiting", "phase": "generating"},
                {"status": "submission_pending"},
                {"status": "result_unavailable"},
                {"status": "conversation_not_found", "observed_launch": 20},
                {"status": "sidebar_waiting", "phase": "awaiting_sidebar_status"},
                {"status": "attention_required", "phase": "user_input_required", "input_options": ["A", "B"]},
                {"status": "running", "turn_observed": True},
                {"status": "completed", "turn_observed": True, "reply": "New reply"},
            ]) as query:
                for _ in range(6):
                    result = server.get_result(args["task_id"], force_lookup=True)
                    self.assertEqual(result["status"], "submission_unknown")
                    self.assertNotIn("input_options", result)
                    self.assertTrue(query.call_args.kwargs["verifyDelivery"])
                self.assertEqual(server.get_result(args["task_id"])["status"], "running")
                self.assertEqual(server.get_result(args["task_id"])["reply"], "New reply")
                self.assertNotIn("verifyDelivery", query.call_args.kwargs)
            send.assert_called_once()

    def test_preempted_read_after_five_minutes_does_not_lose_late_reply(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.bound",
                "title": "Bound", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        args = {"task_id": "acp-stalled", "binding_id": binding, "message": "Check", "timeout_seconds": 86400}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "submission_unknown", "submission_timings_ms": {"press": 5}, "prior_matches": 0,
        }) as submit:
            server.call("gemini_submit_task", args)
            with mock.patch.object(time, "time", return_value=time.time() + 301), \
                 mock.patch.object(server, "invoke", return_value={"status": "submission_pending"}):
                result = server.get_result("acp-stalled")
            self.assertEqual(result["status"], "submission_unknown")
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "submission_unknown")
            with mock.patch.object(time, "time", return_value=time.time() + 410), \
                 mock.patch.object(server, "invoke", return_value={
                     "status": "completed", "reply": "Late reply", "turn_observed": True,
                 }):
                self.assertEqual(server.get_result("acp-stalled")["reply"], "Late reply")
            submit.assert_called_once()

    def test_confirmation_scan_yield_does_not_report_a_queued_send(self):
        with server.journal() as db:
            item = {"task_id": "acp-yield", "binding_id": "bound", "status": "running",
                    "phase": "generating", "expires_at": time.time() + 60}
            server.save(db, item)
            response = server.record_observation(db, item, {}, {"status": "helper_busy", "phase": "read_yielded"})
            self.assertEqual(response["code"], "helper_busy")
            self.assertEqual(response["phase"], "read_yielded")
            self.assertEqual(server.read_task(db, "acp-yield")["phase"], "generating")

    def test_bound_failed_delivery_sync_only_reads_matching_turn(self):
        with server.journal() as db:
            item = {
                "task_id": "acp-late", "binding_id": "bound", "conversation_id": "sidebar.conversation.bound",
                "mode": "task", "marker": "marker", "status": "task_failed", "code": "conversation_not_found",
                "submission_timings_ms": {"press": 2}, "prompt_text": "Repeat", "prior_matches": 1,
                "expires_at": time.time() - 10,
            }
            server.save(db, item)
        agent = acp.Agent()
        with mock.patch.object(server, "invoke_with_foreground_recovery") as submit, \
             mock.patch.object(server, "invoke", side_effect=[
                 {"status": "completed", "reply": "Old reply"},
                 {"status": "completed", "reply": "Recovered", "turn_observed": True},
             ]) as query:
            self.assertIn("无法确认", agent.sync_task("bound", "acp-late", threading.Event()))
            self.assertEqual(query.call_args.args[0], "query")
            self.assertEqual(query.call_args.kwargs["priorMatches"], 1)
            self.assertTrue(query.call_args.kwargs["verifyDelivery"])
            with server.read_journal() as db:
                self.assertEqual(server.read_task(db, "acp-late")["status"], "task_failed")
            self.assertEqual(agent.sync_task("bound", "acp-late", threading.Event()), "Recovered")
            self.assertIn("已经投递过了", agent.sync_task("bound", "acp-late", threading.Event()))
            self.assertEqual(query.call_count, 2)
            submit.assert_not_called()

    def test_delivery_recheck_rejects_a_newer_turn_during_read(self):
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-old", "binding_id": "bound", "conversation_id": "sidebar.conversation.bound",
                "mode": "task", "marker": "original", "status": "task_failed", "code": "submission_unconfirmed",
                "prompt_text": "Again", "previous_prompt_id": "userMessage.anchor", "expires_at": time.time(),
            })

        def observe(*args, **kwargs):
            with server.journal() as db:
                server.save(db, {"task_id": "acp-new", "binding_id": "bound", "status": "running"})
            return {"status": "completed", "turn_observed": True, "reply": "Wrong turn"}

        with mock.patch.object(server, "invoke", side_effect=observe) as query:
            for _ in range(2):
                result = acp.Agent().sync_task("bound", "acp-old", threading.Event())
                self.assertIn("无法确认", result)
            query.assert_called_once()

    def test_acp_sync_recovers_a_completed_reply_without_resending(self):
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-original", "binding_id": "bound", "status": "completed",
                "reply": "Recovered", "reply_markdown": "**Recovered**",
            })
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.object(server, "invoke") as helper, \
             mock.patch.object(server.fcntl, "flock", side_effect=[BlockingIOError(), None]) as lock:
            agent.prompt(1, "bound", [{"type": "text", "text": "/sync acp-original"}], acp.threading.Event())
            helper.assert_not_called()
            self.assertEqual(lock.call_count, 2)
        self.assertEqual(frames[0]["params"]["update"]["content"]["text"], "**Recovered**")
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        with server.read_journal() as db:
            task = json.loads(db.execute("SELECT item FROM task WHERE id='acp-original'").fetchone()[0])
            self.assertTrue(task["acp_delivered"])

    def test_sync_reports_failed_picker_without_delivering_stale_history(self):
        with server.journal() as db:
            server.save(db, {"task_id": "acp-old", "binding_id": "bound", "status": "completed", "reply": "OK"})
            server.save(db, {"task_id": "acp-picker", "binding_id": "bound", "status": "not_submitted",
                             "code": "gemini_dialog", "detail": "Finish or cancel the open picker in Gemini."})
            self.assertIsNone(acp.detached_task(db, "bound"))
        frames = []
        with mock.patch.object(server, "invoke") as invoke, mock.patch.object(server, "call") as call:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "/sync"}], threading.Event())
            invoke.assert_not_called()
            call.assert_not_called()
        text = frames[0]["params"]["update"]["content"]["text"]
        self.assertIn("未收到任务 `acp-picker`", text)
        self.assertNotIn("OK", text)
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        with server.read_journal() as db:
            self.assertFalse(server.read_task(db, "acp-old").get("acp_delivered"))
            self.assertEqual(server.read_task(db, "acp-picker")["status"], "not_submitted")
        with server.journal() as db:
            failed = server.read_task(db, "acp-picker")
            failed["acp_failure_reported"] = 1
            server.save(db, failed)
        frames.clear()
        with mock.patch.object(server, "invoke") as invoke, mock.patch.object(server, "call") as call:
            acp.Agent(frames.append).prompt(2, "bound", [{"type": "text", "text": "/sync"}], threading.Event())
            invoke.assert_not_called()
            call.assert_not_called()
        self.assertIn("未收到任务 `acp-picker`", frames[0]["params"]["update"]["content"]["text"])
        self.assertNotIn("OK", frames[0]["params"]["update"]["content"]["text"])
        with mock.patch.object(server, "invoke") as invoke:
            self.assertIn("未收到任务 `acp-picker`", acp.Agent().sync_task("bound", "acp-picker", threading.Event()))
            with self.assertRaisesRegex(ValueError, "不属于当前 Gemini 会话"):
                acp.Agent().sync_task("other", "acp-picker", threading.Event())
            invoke.assert_not_called()

    def test_failure_message_distinguishes_unverified_send_from_rejected_send(self):
        item = {
            "task_id": "acp-unverified",
            "code": "submission_not_observed",
            "detail": "Gemini did not receive this task.",
            "submission_timings_ms": {"press": 6506},
        }
        text = acp.Agent.failure_message(item)
        self.assertIn("已尝试发送", text)
        self.assertIn("未能确认是否落地", text)
        self.assertNotIn("未收到任务", text)
        item["submission_timings_ms"]["press"] = 0
        self.assertIn("未能确认是否落地", acp.Agent.failure_message(item))
        item.pop("submission_timings_ms")
        self.assertIn("未收到任务", acp.Agent.failure_message(item))

    def test_sync_never_replays_cached_delta_from_unverified_window(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.example",
                "title": "Task", "unreadable_rows": 0, "messages": [{"role": "assistant", "text": "stale"}],
            })["binding_id"]
            stored = server.binding(db, session)
            stored["sync_cursor"] = []
            server.save_conversation(db, stored)
        with mock.patch.object(server, "invoke", return_value={"status": "not_selected"}):
            diag = acp.Agent().sync(session)
            self.assertIn("同步诊断", diag)
            self.assertIn("已拒绝盲目重发", diag)
        with server.read_journal() as db:
            self.assertEqual(server.binding(db, session)["sync_cursor"], [])
        with server.journal() as db:
            server.save(db, {"task_id": "acp-active", "binding_id": session, "status": "running",
                             "acp_owner_pid": os.getpid()})
        with mock.patch.object(server, "invoke") as invoke:
            self.assertIn("仍在处理", acp.Agent().sync(session))
            invoke.assert_not_called()

    def test_t3_reconnect_replays_verified_binding_without_window_scan(self):
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "reconnecting"}):
            pending = acp.t3_session_id()
            with server.journal() as db:
                server.save(db, {"task_id": "acp-first", "acp_session": pending, "status": "completed",
                                 "new_conversation_id": "sidebar.conversation.reconnect",
                                 "acp_first_prompt": "Question", "reply": "Answer"})
            frames = []
            with mock.patch.object(server, "invoke") as invoke:
                acp.Agent(frames.append).load(pending, True)
                invoke.assert_not_called()
            texts = [frame["params"]["update"]["content"]["text"] for frame in frames[:-1]]
            self.assertEqual(texts[:2], ["Question", "Answer"])

    def test_sync_rescues_completed_live_owner_only_after_grace_and_claim_expiry(self):
        with server.journal() as db, mock.patch.object(time, "time", return_value=1000):
            task = {"task_id": "acp-stuck", "binding_id": "bound", "status": "completed",
                    "reply": "Recovered", "acp_owner_pid": os.getpid(), "last_liveness_at": 999}
            server.save(db, task)
            self.assertIsNone(acp.detached_task(db, "bound"))
            task.update(last_liveness_at=900, delivery_claimed_at=995, acp_track_detached=True)
            server.save(db, task)
            self.assertIsNone(acp.detached_task(db, "bound"))
            self.assertIn("正在投递中", acp.Agent.deliver_reply(db, task, task, None))
            task.update(delivery_claimed_at=910, acp_track_detached=False)
            server.save(db, task)
            self.assertEqual(acp.detached_task(db, "bound", completed_only=True)["task_id"], "acp-stuck")
        with mock.patch.object(server, "invoke") as invoke:
            self.assertEqual(acp.Agent().sync("bound"), "Recovered")
            invoke.assert_not_called()
        with server.read_journal() as db:
            self.assertIsNone(acp.detached_task(db, "bound"))
            self.assertNotIn("delivery_claimed_at", server.read_task(db, "acp-stuck"))

    def test_bridge_prompt_preserves_full_size_request_and_rejects_blank_input(self):
        staging = self.support / "acp-attachments" / "acp-full"
        request = "字" * server.MAX_MESSAGE_CHARS
        prompt = acp.bridge_prompt(request, [], [], [], None, staging)
        self.assertLessEqual(len(prompt), server.MAX_MESSAGE_CHARS)
        self.assertEqual((staging / "t3-request.txt").read_text(), request)
        self.assertIn("terminal.read_file", prompt)
        with self.assertRaises(ValueError):
            acp.bridge_prompt("  ", [], [], [], None, staging)
        with self.assertRaises(ValueError):
            acp.bridge_prompt("see files", ["file"] * 11, [], [], None, staging)

    def test_remote_image_only_prompt_is_readable_until_completion(self):
        frames = []
        def submit(*args, **request):
            self.assertNotIn("sharedFolder", request)
            path, = (self.support / "acp-attachments").glob("*/0/screen.png")
            self.assertEqual(request["files"], [str(path.resolve())])
            self.assertEqual(path.read_bytes(), b"\x89PNG")
            self.assertNotIn("terminal.read_file", request["message"])
            self.assertIn("T3 client only", request["message"])
            return {"status": "completed", "reply": "Done", "new_conversation_id": "sidebar.conversation.image"}

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "img", "GEMINI_BRIDGE_REMOTE": "1"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=submit):
            agent = acp.Agent(frames.append)
            session = acp.t3_session_id()
            agent.working_directories[session] = "/client/project"
            agent.prompt(1, session, [{"type": "resource", "resource": {"name": "screen.png", "blob": "iVBORw=="}}],
                         threading.Event())
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        self.assertEqual(list((self.support / "acp-attachments").iterdir()), [])

    def test_native_error_placeholder_is_not_delivered_as_a_reply(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.failed",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.bind_conversation()["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0,
        }) as submit:
            server.call("gemini_submit_task", {"task_id": "acp-error", "binding_id": binding, "message": "Request"})
            with mock.patch.object(server, "invoke", return_value={
                "status": "completed", "reply": "出了点问题。请稍后重试。",
            }):
                result = server.get_result("acp-error")
            self.assertEqual(result["status"], "task_failed")
            self.assertNotIn("reply", result)
            self.assertEqual(submit.call_count, 1)

    def test_native_retry_sends_a_bounded_continue_recovery(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.retry",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.bind_conversation()["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": "acp-auto-retry", "binding_id": binding, "message": "Request"})
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "attention_required", "phase": "native_retry",
             "code": "gemini_turn_error", "recovery_tail": "verified-tail"},
            {"status": "running"},
        ]) as helper:
            with mock.patch.object(server, "submission_pending", return_value=False):
                result = server.get_result("acp-auto-retry")
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["native_recovery_attempts"], 1)
        self.assertEqual(helper.call_args_list[1].args[0], "submit")
        self.assertEqual(helper.call_args_list[1].kwargs["message"].splitlines()[-1], "Request")
        self.assertTrue(helper.call_args_list[1].kwargs["marker"].endswith(" recovery 1]"))
        self.assertEqual(helper.call_args_list[1].kwargs["conversationID"], snapshot["conversation_id"])
        self.assertEqual(helper.call_args_list[1].kwargs["recoveryAfter"], "verified-tail")
        self.assertIs(helper.call_args_list[1].kwargs["restartNativeRecovery"], False)
        submitted_marker = helper.call_args_list[1].kwargs["marker"]
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "running", "phase": "recovery_waiting"},
            {"status": "running", "phase": "recovery_waiting", "stream_sample": {"prefix": "answer", "chars": 12}},
            {"status": "running", "phase": "recovery_waiting", "stream_sample": {"prefix": "answer", "chars": 12}},
            {"status": "running", "phase": "recovery_waiting", "stream_sample": {"prefix": "answer", "chars": 36}},
            {"status": "completed", "reply": "Recovered"},
        ]) as helper:
            results = [server.get_result("acp-auto-retry") for _ in range(5)]
        self.assertTrue(all("native_stream_observed" not in result for result in results[:3]))
        self.assertEqual(results[3]["phase"], "native_recovery_streaming")
        self.assertTrue(results[3]["native_stream_observed"])
        self.assertEqual(results[4]["reply"], "Recovered")
        self.assertTrue(all(call.kwargs["recoveryMarker"] == submitted_marker for call in helper.call_args_list))

    def test_restart_recovery_waits_for_other_turns_and_can_resume_legacy_failures(self):
        failed_id = "acp-legacy-retry"
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.retry",
                "title": "Retry", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
            server.save(db, {
                "task_id": failed_id, "binding_id": bound, "conversation_id": "sidebar.conversation.retry",
                "mode": "task", "marker": "[Gemini Bridge legacy]", "status": "attention_required",
                "code": server.NATIVE_TURN_ERROR, "expires_at": time.time() + 60,
                "native_recovery_attempts": 5, "native_recovery_marker": "[Gemini Bridge legacy recovery 5]",
            })
            server.save(db, {
                "task_id": "acp-unrelated", "conversation_id": "sidebar.conversation.other",
                "status": "running", "expires_at": time.time() + 60,
            })

        failure = {"status": "attention_required", "code": server.NATIVE_TURN_ERROR, "recovery_tail": "verified-tail"}
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_APP_RESTART": "1"}), \
             mock.patch.object(server, "invoke", side_effect=lambda *_args, **_kwargs: failure.copy()), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as restart:
            self.assertEqual(server.get_result(failed_id)["status"], "attention_required")
            restart.assert_not_called()
            with server.journal() as db:
                other = server.read_task(db, "acp-unrelated")
                other["status"] = "released"
                server.save(db, other)
            self.assertEqual(server.get_result(failed_id)["native_recovery_attempts"], 1)
            restart.assert_called_once()
            self.assertTrue(restart.call_args.kwargs["marker"].endswith(" recovery 6]"))
            self.assertIs(restart.call_args.kwargs["restartNativeRecovery"], True)

    def test_native_recovery_stops_after_five_verified_failures(self):
        task_id = "acp-exhausted"
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.retry",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.bind_conversation()["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": task_id, "binding_id": binding, "message": "Request"})
        sends = []

        def helper(action, budget, **request):
            if action == "submit":
                sends.append(request)
                return {"status": "running"}
            return {"status": "task_failed", "code": "gemini_turn_error", "recovery_tail": "failed-turn"}

        with mock.patch.object(server, "invoke", side_effect=helper):
            for count in range(1, 6):
                self.assertEqual(server.get_result(task_id)["native_recovery_attempts"], count)
                with server.journal() as db:
                    item = server.read_task(db, task_id)
                    item["native_recovery_next"] = 0
                    server.save(db, item)
            result = server.get_result(task_id)
            self.assertEqual(result["code"], "native_recovery_exhausted")
            self.assertEqual(server.get_result(task_id), result)
        self.assertEqual(len(sends), 5)
        self.assertEqual(len({request["message"] for request in sends}), 5)
        pin = self.support / "conversation-pins" / f"{task_id}.json"
        self.assertTrue(json.loads(pin.read_text())["bridge_handles_retry"])

    def test_acp_sync_reads_original_turn_after_a_native_error_without_resending(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.retry",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.bind_conversation()["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0,
        }) as submit:
            server.call("gemini_submit_task", {"task_id": "acp-retry", "binding_id": binding, "message": "Request"})
            with server.journal() as db, db:
                task = server.read_task(db, "acp-retry")
                task.update(status="completed", acp_delivered=True, reply="出了点问题。请稍后重试。")
                db.execute("UPDATE task SET item=? WHERE id=?", (json.dumps(task), "acp-retry"))
            frames = []
            with mock.patch.object(server, "invoke", side_effect=[
                {"status": "attention_required", "phase": "native_retry", "code": "gemini_turn_error"},
                {"status": "completed", "reply": "Recovered"},
            ]) as query, mock.patch.object(acp, "wait_to_poll", side_effect=[True, True]):
                acp.Agent(frames.append).prompt(
                    1, binding, [{"type": "text", "text": "/sync acp-retry"}], threading.Event()
                )
            self.assertEqual(frames[0]["params"]["update"]["content"]["text"], "Recovered")
            self.assertEqual([call.args[0] for call in query.call_args_list], ["query", "query"])
            self.assertTrue(all(call.kwargs["conversationID"] == snapshot["conversation_id"]
                                and call.kwargs["priorMatches"] == 0 for call in query.call_args_list))
            self.assertEqual(submit.call_count, 1)

    def test_t3_restart_tracks_the_original_task_without_submitting_again(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.original",
                "title": "Original task", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
        thread = acp.THREAD_PREFIX + binding
        task_id = "acp-original"
        database = self.work_dir / "statev2.sqlite"
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE orchestration_v2_projection_runs (
                    run_id TEXT, thread_id TEXT, ordinal INTEGER, provider_instance_id TEXT, status TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    run_id TEXT, thread_id TEXT, type TEXT, payload_json TEXT
                );
            """)
            for ordinal, status, restart_of in [(1, "cancelled", None), (2, "cancelled", "run-1"),
                                                (3, "running", "run-2")]:
                db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?)",
                           (f"run-{ordinal}", thread, ordinal, "gemini-desktop-bridge", status,
                            json.dumps({"restartContinuationOfRunId": restart_of})))
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)",
                       ("run-1", thread, "dynamic_tool", json.dumps({
                           "nativeItemRef": {"driver": "acpRegistry", "nativeId": task_id, "strength": "strong"},
                       })))
            db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)",
                       ("run-2", thread, "dynamic_tool", json.dumps({
                           "nativeItemRef": {"driver": "acpRegistry", "nativeId": "acp-blocked", "strength": "strong"},
                       })))
        for stored_binding, expected_reply in [(binding, "Recovered"), ("gemini-" + "b" * 24, None)]:
            with self.subTest(stored_binding=stored_binding):
                with server.journal() as db:
                    server.save(db, {"task_id": task_id, "binding_id": stored_binding,
                                     "status": "completed", "reply": "Recovered"})
                frames = []
                parts = [{"type": "text", "text": "Continue where you left off."}]
                with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": thread}), \
                     mock.patch.object(acp, "t3_userdata", return_value=self.work_dir), \
                     mock.patch.object(server, "call") as call:
                    acp.Agent(frames.append).prompt(1, binding, parts, threading.Event())
                    call.assert_not_called()
                if expected_reply:
                    self.assertEqual(frames[0]["params"]["update"]["content"]["text"], expected_reply)
                    self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
                else:
                    self.assertIn("不属于当前 Gemini 会话", frames[-1]["error"]["message"])

    def test_t3_restart_with_no_verified_task_stops_before_sending(self):
        frames = []
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": "thread"}), \
             mock.patch.object(acp, "t3_userdata", return_value=self.work_dir), \
             mock.patch.object(server, "call") as call:
            acp.Agent(frames.append).prompt(
                1, "bound", [{"type": "text", "text": acp.RESTART_NOTICE + ", so check it."}], threading.Event())
        call.assert_not_called()
        self.assertIn("could not verify", frames[-1]["error"]["message"])

    def test_reopened_gemini_recovers_the_active_t3_turn_once(self):
        with server.journal() as db:
            binding_id = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.original",
                "title": "Original task", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            server.save(db, {
                "task_id": "acp-stalled", "binding_id": binding_id, "mode": "task",
                "conversation_id": "sidebar.conversation.original", "marker": "marker",
                "status": "running", "expires_at": time.time() + 600, "submission_launch": 100,
                "previous_prompt_id": "userMessage.previous", "prompt_text": "Original request",
                "files": [str(self.file_a)],
            })
        thread = acp.THREAD_PREFIX + binding_id
        cancelled = threading.Event()
        for launch, expected in [(100, False), (200, True)]:
            with mock.patch.object(server, "invoke", return_value={
                "status": "conversation_not_found", "observed_launch": launch,
            }):
                observed = server.get_result("acp-stalled", force_lookup=True)
            self.assertEqual(bool(observed.get("gemini_reopened")), expected)
        with mock.patch.object(acp, "t3_active_task", return_value="acp-different"), \
             mock.patch.object(server, "invoke_with_foreground_recovery") as helper:
            self.assertEqual(acp.recover_after_reopen(thread, binding_id, "acp-stalled", observed, cancelled), observed)
            helper.assert_not_called()
        with mock.patch.object(acp, "t3_active_task", return_value="acp-stalled"), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
                 "status": "running", "submission_launch": 200, "previous_prompt_id": "userMessage.previous",
             }) as helper:
            for _ in range(2):
                result = acp.recover_after_reopen(thread, binding_id, "acp-stalled", observed, cancelled)
                self.assertEqual(result["status"], "running")
                self.assertEqual(result["task_id"], "acp-stalled")
            helper.assert_called_once()
            message = helper.call_args.kwargs["message"]
            self.assertTrue(message.endswith("Original request"))
            self.assertIn(str(self.file_a), message)
            self.assertEqual(helper.call_args.kwargs["files"], [])
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)
            self.assertEqual(helper.call_args.kwargs["conversationID"], "sidebar.conversation.original")
            self.assertEqual(helper.call_args.kwargs["previousPromptID"], "userMessage.previous")
            self.assertTrue(helper.call_args.kwargs["recoverStalledTurn"])
        with server.read_journal() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task").fetchone()[0], 1)
            self.assertEqual(server.read_task(db, "acp-stalled")["prompt_text"], message)

    def test_bound_snapshot_rejects_messages_from_another_native_task(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.expected",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            bound = server.bind_conversation()["binding_id"]
        with mock.patch.object(server, "invoke", return_value={
            **snapshot, "conversation_id": "sidebar.conversation.other",
            "messages": [{"role": "user", "text": "Other conversation"}],
        }):
            result = server.read_conversation(bound)
        self.assertEqual(result["status"], "not_selected")
        self.assertEqual(result["messages"], [])

    def test_recover_visible_tail_from_a_larger_virtualized_snapshot(self):
        existing = [
            {"role": "user", "text": "old user"},
            {"role": "assistant", "text": "old reply"},
            {"role": "user", "text": "anchor user"},
            {"role": "assistant", "text": "anchor reply"},
        ]
        visible = [
            *existing[:2],
            {"role": "user", "text": "inserted earlier"},
            *existing[2:],
            {"role": "user", "text": "new user"},
            {"role": "assistant", "text": "new reply"},
        ]
        self.assertEqual(
            server.recover_visible_tail(existing, visible),
            existing + visible[5:],
        )
        self.assertEqual(server.recover_visible_tail(existing, visible[3:]), existing + visible[5:])
        self.assertIsNone(server.recover_visible_tail(existing, visible[3:] + visible[3:]))
        self.assertIsNone(server.recover_visible_tail(existing, existing[:2]))

    def test_merge_and_recover_tolerate_ax_virtualized_table_drop_in_assistant_history(self):
        full_reply = (
            "可以自动检测，也能在大部分场景下更新 T3 Code 的原生进行状态，但必须走原生协议。\n"
            "三类状态不一致的能力边界如下：\n"
            "状态不一致场景\n"
            "自动检测\n"
            "① Gemini 正在跑，T3 显示空闲\n"
            "可\n"
            "② Gemini 已完成新回复，T3 仍是旧状态\n"
            "可\n"
            "要不要我先把 ① 和 ② 这两块直接落地？"
        )
        ax_stripped_reply = (
            "可以自动检测，也能在大部分场景下更新 T3 Code 的原生进行状态，但必须走原生协议。\n"
            "三类状态不一致的能力边界如下：\n"
            "要不要我先把 ① 和 ② 这两块直接落地？"
        )
        existing = [
            {"role": "user", "text": "前序问题"},
            {"role": "assistant", "text": "前序回复"},
            {"role": "user", "text": "sync 能力边界是什么"},
            {"role": "assistant", "text": full_reply, "markdown": "| table |", "markdown_source": "copy"},
            {"role": "user", "text": "可以直接落地"},
        ]
        new_tail = [
            {"role": "assistant", "text": "已完成落地并部署。"},
            {"role": "user", "text": "为什么双端 bridge 没运行？"},
        ]
        # 1. merge_messages overlap where existing[-2] lost its AX table in passive snapshot
        visible = [
            existing[1],
            existing[2],
            {"role": "assistant", "text": ax_stripped_reply},
            existing[4],
            *new_tail,
        ]
        merged = server.merge_messages(existing, visible, False)
        self.assertIsNotNone(merged)
        self.assertEqual(len(merged), len(existing) + len(new_tail))
        # High-fidelity stored assistant reply must be preserved rather than downgraded
        self.assertEqual(merged[3]["text"], full_reply)
        self.assertEqual(merged[3]["markdown_source"], "copy")
        self.assertEqual(merged[5:], new_tail)

        # Even without markdown_source="copy", fuller stored assistant text is preserved
        existing_no_copy = [dict(m) for m in existing]
        existing_no_copy[3].pop("markdown_source", None)
        merged_no_copy = server.merge_messages(existing_no_copy, visible, False)
        self.assertIsNotNone(merged_no_copy)
        self.assertEqual(merged_no_copy[3]["text"], full_reply)

        # 2. recover_visible_tail when an earlier row was inserted AND existing[-2] lost its table
        visible_with_gap = [
            {"role": "user", "text": "inserted earlier row"},
            existing[2],
            {"role": "assistant", "text": ax_stripped_reply},
            existing[4],
            *new_tail,
        ]
        recovered = server.recover_visible_tail(existing, visible_with_gap)
        self.assertEqual(recovered, existing_no_copy[:3] + [existing[3], existing[4]] + new_tail)

        # 3. Safety: user message subset must NOT match
        bad_user_visible = [
            existing[1],
            {"role": "user", "text": "sync 能力"},
            {"role": "assistant", "text": ax_stripped_reply},
            existing[4],
            *new_tail,
        ]
        self.assertIsNone(server.merge_messages(existing, bad_user_visible, False))

        # 4. Safety: trivial short assistant text (< 40 chars) must NOT fuzzy-match
        short_existing = [
            {"role": "user", "text": "u1"},
            {"role": "assistant", "text": "好的\n这里有详细步骤一\n步骤二"},
            {"role": "user", "text": "u2"},
        ]
        short_visible = [
            {"role": "user", "text": "u1"},
            {"role": "assistant", "text": "好的"},
            {"role": "user", "text": "u2"},
            {"role": "assistant", "text": "new"},
        ]
        self.assertIsNone(server.merge_messages(short_existing, short_visible, False))
        self.assertIsNone(server.recover_visible_tail(short_existing, short_visible))

    def test_acp_watch_checks_sidebar_for_unselected_completion(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.call("gemini_bind_conversation", {})["binding_id"]
        with server.journal() as db:
            item = server.binding(db, binding)
            item["sync_cursor"] = []
            server.save_conversation(db, item)
        with mock.patch.object(acp, "t3_status", return_value={"running": False}), \
             mock.patch.object(server, "invoke", return_value={
                 **snapshot, "messages": [{"role": "assistant", "text": "Finished"}],
             }) as helper, mock.patch.object(acp.subprocess, "run") as run:
            acp.sync_if_changed(binding)
            self.assertTrue(helper.call_args.kwargs["followSidebar"])
            self.assertNotIn("allowUnlabelledLookup", helper.call_args.kwargs)
            self.assertEqual(run.call_args.args[0][-2:], [acp.THREAD_PREFIX + binding, "/sync"])

    def test_manual_sync_requests_the_bound_task_even_without_a_sidebar_status(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding = server.bind_conversation()["binding_id"]

        def observe(action, budget, **request):
            self.assertEqual(request["conversationID"], snapshot["conversation_id"])
            if not request.get("allowUnlabelledLookup"):
                return {"status": "not_selected"}
            return {**snapshot, "messages": [{"role": "assistant", "text": "Newest native reply"}]}

        with mock.patch.object(server, "invoke", side_effect=observe):
            self.assertIn("Newest native reply", acp.Agent().sync(binding))
            self.assertEqual(acp.Agent().sync(binding), "当前 Gemini 任务没有新的可读消息。")

    def test_reads_a_legacy_nested_submission_anchor(self):
        with server.journal() as db, db:
            legacy = {
                "task_id": "acp-legacy", "binding_id": "bound", "status": "running", "expires_at": time.time() + 60,
                "mode": "task", "marker": "marker", "conversation_id": "sidebar.conversation.example",
                "prompt_text": "Next turn", "prior_matches": {"previousPromptText": "Last turn"},
            }
            db.execute("INSERT INTO task VALUES (?, ?, 0)", (legacy["task_id"], json.dumps(legacy)))
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "Done"}) as helper:
            self.assertEqual(server.get_result("acp-legacy")["reply"], "Done")
        self.assertEqual(helper.call_args.kwargs["previousPromptText"], "Last turn")
        self.assertNotIn("priorMatches", helper.call_args.kwargs)
        with server.read_journal() as db:
            stored = server.read_task(db, "acp-legacy")
        self.assertEqual(stored["previous_prompt_text"], "Last turn")
        self.assertNotIn("prior_matches", stored)

    def test_generic_expand_control_is_not_a_previous_turn(self):
        item = {
            "task_id": "acp-expanded", "binding_id": "bound", "status": "running", "expires_at": time.time() + 60,
            "mode": "task", "marker": "marker", "conversation_id": "sidebar.conversation.example",
            "prompt_text": "New request", "cached_prior_matches": 0,
            "previous_prompt_id": "userMessage.expandButton-userMessage.expandButton",
        }
        with server.journal() as db, db:
            db.execute("INSERT INTO task VALUES (?, ?, 0)", (item["task_id"], json.dumps(item)))
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "Original reply"}) as query:
            self.assertEqual(server.get_result(item["task_id"])["reply"], "Original reply")
        self.assertNotIn("previousPromptID", query.call_args.kwargs)
        self.assertEqual(query.call_args.kwargs["message"], item["prompt_text"])
        self.assertEqual(query.call_args.kwargs["priorMatches"], 0)
        self.assertTrue(query.call_args.kwargs["recoverUniquePrompt"])

    def test_missing_real_anchor_can_only_fall_back_for_a_new_prompt(self):
        with server.journal() as db:
            for prior_matches in (0, 1):
                server.save(db, {
                    "task_id": f"acp-anchor-{prior_matches}", "binding_id": "bound",
                    "status": "running", "expires_at": time.time() + 60,
                    "mode": "task", "marker": "marker", "conversation_id": "sidebar.conversation.example",
                    "prompt_text": "Request", "cached_prior_matches": prior_matches,
                    "previous_prompt_id": "userMessage.realPreviousTurn",
                })
        missing = {"status": "conversation_not_found"}
        recovered = {"status": "completed", "reply": "Original reply", "turn_observed": True}
        with mock.patch.object(server, "invoke", side_effect=[recovered, missing.copy()]) as query:
            self.assertEqual(server.get_result("acp-anchor-0")["reply"], "Original reply")
            self.assertEqual(server.get_result("acp-anchor-1")["status"], "conversation_not_found")
        unique, repeated = [call.kwargs for call in query.call_args_list]
        self.assertEqual(unique["previousPromptID"], "userMessage.realPreviousTurn")
        self.assertEqual(unique["conversationID"], "sidebar.conversation.example")
        self.assertTrue(unique.pop("recoverUniquePrompt"))
        self.assertEqual(repeated, unique)

    def test_acp_sync_resumes_an_expired_task_without_submitting_again(self):
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-expired", "binding_id": "bound", "status": "timed_out", "expires_at": 0,
                "code": "running", "mode": "task", "marker": "marker",
                "conversation_id": "sidebar.conversation.example", "prompt_text": "Question", "prior_matches": 0,
            })
        frames = []
        cancelled = mock.Mock()
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "sidebar_waiting", "phase": "generating"},
            {"status": "completed", "reply": "Done", "turn_observed": True},
        ]) as helper, mock.patch.object(server, "invoke_with_foreground_recovery") as submit:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "/sync acp-expired"}], cancelled)
        submit.assert_not_called()
        self.assertEqual([call.args[0] for call in helper.call_args_list], ["query", "query"])
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        with server.read_journal() as db:
            stored = json.loads(db.execute("SELECT item FROM task WHERE id='acp-expired'").fetchone()[0])
            self.assertGreater(stored["expires_at"], time.time() + 23 * 3600)
            self.assertTrue(stored["acp_delivered"])
        self.assertFalse((self.support / "conversation-pins" / "acp-expired.json").exists())

    def test_acp_replays_bound_messages_and_syncs_after_restart(self):
        native = "sidebar.conversation.example"
        first = [{"role": "user", "text": "old prompt"}]
        newer = first + [{"role": "assistant", "text": "new reply"}]
        snapshot = {"status": "ready", "conversation_id": native, "title": "Task title",
                    "unreadable_rows": 0, "messages": first}
        with mock.patch.object(server, "invoke", side_effect=[snapshot, snapshot, {**snapshot, "messages": newer}]):
            bound = server.call("gemini_bind_conversation", {})
            session = bound["binding_id"]
            frames = []
            acp.Agent(frames.append).dispatch({"id": 1, "method": "session/load", "params": {"sessionId": session}})
            self.assertEqual(frames[0]["params"]["_meta"], {"isReplay": True})
            self.assertEqual(frames[0]["params"]["update"]["content"]["text"], "old prompt")
            self.assertIn("new reply", acp.Agent().sync(session))

    def test_acp_preserves_reply_markdown_without_resyncing_existing_messages(self):
        question = {"role": "user", "text": "old prompt"}
        answer = {"role": "assistant", "text": "Title\nImportant"}
        formatted = {**answer, "markdown": "## Title\n\n**Important**", "markdown_source": "copy"}
        flattened = {**answer, "markdown": "Title\n**Important**"}
        new_question = {"role": "user", "text": "new prompt"}
        new_answer = {"role": "assistant", "text": "List\nItem", "markdown": "## List\n\n- Item"}
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0}
        with mock.patch.object(server, "invoke", side_effect=[
            {**snapshot, "messages": [question, answer]},
            {**snapshot, "messages": [question, formatted]},
            {**snapshot, "messages": [question, flattened]},
            {**snapshot, "messages": [question, flattened, new_question, new_answer]},
        ]) as helper:
            bound = server.call("gemini_bind_conversation", {})
            session = bound["binding_id"]
            with server.journal() as db:
                stored = server.binding(db, session)
                stored["sync_cursor"] = [question, answer]
                server.save_conversation(db, stored)
            frames = []
            agent = acp.Agent(frames.append)
            agent.load(session, True)
            replays = [frame["params"]["update"]["content"]["text"] for frame in frames
                       if frame.get("params", {}).get("_meta", {}).get("isReplay")]
            self.assertEqual(replays, [question["text"], formatted["markdown"]])
            self.assertEqual(agent.sync(session), "当前 Gemini 任务没有新的可读消息。")
            self.assertEqual(helper.call_args.kwargs["cachedReplyText"], answer["text"])
            with server.read_journal() as db:
                self.assertEqual(server.binding(db, session)["messages"][-1], formatted)
            synced = agent.sync(session)
            self.assertIn(new_answer["markdown"], synced)
            self.assertNotIn(formatted["markdown"], synced)

    def test_acp_load_replays_cached_binding_while_bridge_is_busy(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0,
                    "messages": [{"role": "assistant", "text": "Cached answer", "markdown": "**Cached answer**"}]}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            session = server.call("gemini_bind_conversation", {})["binding_id"]
        with (self.support / "server.lock").open("a") as lock, mock.patch.object(server, "invoke") as helper:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            frames = []
            acp.Agent(frames.append).dispatch({"id": 1, "method": "session/load", "params": {"sessionId": session}})
            self.assertEqual(frames[0]["params"]["update"]["content"]["text"], "**Cached answer**")
            self.assertIn("result", frames[-1])
            helper.assert_not_called()

    def test_acp_new_recovers_only_the_imported_t3_threads_native_binding(self):
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with mock.patch.object(server, "invoke", return_value=snapshot):
            session = server.call("gemini_bind_conversation", {})["binding_id"]
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + session}):
            agent.dispatch({"id": 1, "method": "session/new"})
            first = [f for f in frames if f.get("id") == 1][-1]["result"]["sessionId"]
            agent.dispatch({"id": 2, "method": "session/new"})
            fresh = [f for f in frames if f.get("id") == 2][-1]["result"]["sessionId"]
            self.assertNotIn(fresh, {first, session})
            self.assertEqual(acp.session_binding(fresh), session)
            self.assertEqual(acp.session_binding(first), session)
            with mock.patch.object(server, "invoke", return_value=snapshot):
                agent.dispatch({"id": 3, "method": "session/load", "params": {"sessionId": fresh}})
                self.assertIn("result", [f for f in frames if f.get("id") == 3][-1])
            with mock.patch.object(agent, "sync", return_value="Synced") as sync:
                cancelled = threading.Event()
                agent.prompt(4, fresh, [{"type": "text", "text": "/sync"}], cancelled)
                sync.assert_called_once_with(session, cancelled, emit=mock.ANY, acp_session=fresh)
                self.assertEqual(frames[-2]["params"]["sessionId"], fresh)
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + "gemini-" + "0" * 24}):
            with self.assertRaisesRegex(ValueError, "another T3 Code thread"):
                acp.session_binding(fresh)
            agent.dispatch({"id": 5, "method": "session/new"})
            self.assertIsNone(acp.session_binding([f for f in frames if f.get("id") == 5][-1]["result"]["sessionId"]))

    def test_t3_new_session_creates_one_native_task_and_resumes_after_reconnect(self):
        frames = []
        first = acp.Agent(frames.append)
        native = "sidebar.conversation.new-task"
        self.support.mkdir(exist_ok=True)
        (self.support / "default-shared-folder").write_text(str(self.work_dir))
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": "new-t3-thread"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
                 {"status": "completed", "new_conversation_id": native, "reply": "First"},
                 {"status": "completed", "reply": "Second"},
             ]) as helper:
            first.dispatch({"id": 1, "method": "session/new"})
            session = [f for f in frames if f.get("id") == 1][-1]["result"]["sessionId"]
            first.prompt(2, session, [{"type": "text", "text": "New task"}], threading.Event())
            self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
            after_reconnect = acp.Agent(frames.append)
            after_reconnect.dispatch({"id": 3, "method": "session/new"})
            fresh = [f for f in frames if f.get("id") == 3][-1]["result"]["sessionId"]
            self.assertNotEqual(fresh, session)
            self.assertEqual(acp.session_binding(fresh), acp.session_binding(session))
            after_reconnect.prompt(4, fresh, [{"type": "text", "text": "Follow up"}], threading.Event())
            self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        self.assertNotIn("conversationID", helper.call_args_list[0].kwargs)
        self.assertNotIn("sharedFolder", helper.call_args_list[0].kwargs)
        self.assertEqual(helper.call_args_list[1].kwargs["conversationID"], native)

    def test_acp_completion_appends_to_existing_binding_history(self):
        binding = "gemini-" + "a" * 24
        native = "sidebar.conversation.acp-history"
        previous = [
            {"role": "user", "text": "First request"},
            {"role": "assistant", "text": "First reply"},
        ]
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": native,
                "title": "Task",
                "messages": previous,
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
            server.save(db, {
                "task_id": "acp-history-follow-up",
                "acp_session": "acp-history-session",
                "binding_id": binding,
                "conversation_id": native,
                "acp_first_prompt": "Second request",
                "prompt_text": "Second request",
                "status": "completed",
                "reply": "Second reply",
                "window_title": "Gemini - Task",
            })
            server.save(db, {
                "task_id": "acp-history-follow-up",
                "acp_session": "acp-history-session",
                "binding_id": binding,
                "conversation_id": native,
                "acp_first_prompt": "Second request",
                "prompt_text": "Second request",
                "status": "completed",
                "reply": "Second reply",
                "reply_markdown": "**Second reply**",
                "window_title": "Gemini - Task",
            })
            stored = server.binding(db, binding)
        self.assertEqual(stored["messages"], previous + [
            {"role": "user", "text": "Second request"},
            {"role": "assistant", "text": "Second reply", "markdown": "**Second reply**"},
        ])

    def test_acp_keeps_t3_instructions_out_of_gemini_prompts(self):
        wrapped = (
            "<t3_code_instructions>\nUse the ACP client.\n</t3_code_instructions>\n\n"
            "<user_request>\n[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n"
            "/sync\n</user_request>\n<runtime_info>Host details.</runtime_info>"
        )
        self.assertEqual(acp.user_prompt(wrapped), "/sync")
        self.assertEqual(acp.user_prompt("Please explain <user_request>."), "Please explain <user_request>.")
        handoff = (
            "Context handoff (delta_since_target_last_seen):\n"
            f"Provider context handoff. Thread: {acp.THREAD_PREFIX}bound\n\n"
            'User message:\n[T3 Code: the agent in T3 thread "source" sent this message, not the user.]\n\n'
            "Continue with the selected model."
        )
        self.assertEqual(acp.user_prompt(handoff, "bound"), "Continue with the selected model.")
        self.assertEqual(acp.user_prompt(handoff, "different"), handoff)

    def test_acp_handoff_forwards_only_new_items_and_recorded_changes(self):
        session = "bound"
        thread = acp.THREAD_PREFIX + session
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.example",
                    "title": "Task", "unreadable_rows": 0, "messages": []}
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": session, "conversation_id": snapshot["conversation_id"],
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        database = self.work_dir / "userdata/statev2.sqlite"
        database.parent.mkdir()
        saved_attachment = database.parent / "attachments" / "artifact.md"
        saved_attachment.parent.mkdir()
        saved_attachment.write_text("T3 artifact", encoding="utf-8")
        diff = "diff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n-before\n+after"
        with sqlite3.connect(database) as t3:
            t3.execute("CREATE TABLE orchestration_v2_projection_turn_items "
                       "(turn_item_id TEXT, thread_id TEXT, type TEXT, payload_json TEXT)")
            t3.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)",
                       ("change", thread, "file_change", json.dumps({"diffStr": diff})))

        def history(kind, item_id, provider, text, role="assistant"):
            return f"[Historical {role}; {kind}; thread={thread}; run=test; item={item_id}; " \
                   f"provider-thread={provider}; status=completed]\n{text}"

        handoff = "\n\n".join([
            f"Context handoff (delta_since_target_last_seen):\nProvider context handoff. Thread: {thread}. Covered app runs: 3-4.\n"
            "Recover an omitted item only when the request needs it.",
            history("assistant_message", "old", "provider-" + thread, "Already in Gemini"),
            history("user_message", "need", "sol", "Keep reranking optional.", "user"),
            history("file_change", "change", "sol", "File change: a.txt"),
            history("command_execution", "test", "sol", "Command: go test ./...\nExit code: 0"),
            f'User message:\nContinue\n\n[Attached file "artifact.md" is saved at: {saved_attachment}]',
        ])
        frames = []
        sent = []

        def helper(*args, **kwargs):
            sent.append(kwargs)
            for file in kwargs["files"]:
                self.assertTrue(Path(file).is_file())
            return {"status": "completed", "reply": "ready"}

        parts = [
            {"type": "text", "text": "<external_workspace>Host-only context</external_workspace>"},
            {"type": "text", "text": f"<t3_code_instructions>\nClient instructions\n</t3_code_instructions>"
                                     f"\n\n<user_request>\n{handoff}\n</user_request>"},
            {"type": "resource_link", "uri": self.file_a.as_uri(), "name": self.file_a.name},
            {"type": "text", "text": "<runtime_info>In case you're asked: you are running in T3 Code...</runtime_info>"},
        ]
        with mock.patch.dict(acp.os.environ, {"T3CODE_HOME": str(self.work_dir)}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=helper):
            agent = acp.Agent(frames.append)
            agent.working_directories[session] = str(self.work_dir)
            agent.prompt(1, session, parts, threading.Event())
            agent.prompt(2, session, parts, threading.Event())
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["conversationID"], snapshot["conversation_id"])
        self.assertEqual(sent[0]["files"], [])
        for path in (self.file_a, saved_attachment):
            self.assertIn(str(path.resolve()), sent[0]["message"])
        for text in ("Keep reranking optional.", diff, "Exit code: 0", "Current request:\nContinue", str(self.work_dir)):
            self.assertIn(text, sent[0]["message"])
        self.assertNotIn("Already in Gemini", sent[0]["message"])
        self.assertNotIn("Recover an omitted item", sent[0]["message"])
        self.assertNotIn("Client instructions", sent[0]["message"])
        self.assertNotIn("Host-only context", sent[0]["message"])
        self.assertIn("[Bridge file access]", sent[1]["message"])
        self.assertTrue(sent[1]["message"].endswith("Continue"))
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_acp_forwards_messages_from_the_t3_thread_chip(self):
        session = "bound"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": session, "conversation_id": "sidebar.conversation.current",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        userdata = self.work_dir / "userdata"
        userdata.mkdir()
        (userdata / "environment-id").write_text("local-environment\n", encoding="utf-8")
        with contextlib.closing(sqlite3.connect(userdata / "statev2.sqlite")) as db, db:
            db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id, title, deleted_at)")
            db.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL)", [
                ("ui-thread", "UI review"), ("other-thread", "Other review"),
            ])
            db.execute("CREATE TABLE orchestration_v2_projection_messages "
                       "(message_id, thread_id, role, streaming, created_at, payload_json)")
            db.executemany("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)", [
                (1, "ui-thread", "user", 0, 1, json.dumps({"text": "Keep the existing motion and verify all three screens."})),
                (2, "ui-thread", "assistant", 0, 2, json.dumps({"text": "The desktop layout clipped the upload button."})),
                (3, "ui-thread", "assistant", 1, 3, json.dumps({"text": "Unfinished response"})),
                (4, "other-thread", "user", 0, 4, json.dumps({"text": "Unrelated message"})),
            ])
        prompt = (
            'Upgrade the UI loop.[Thread: UI review; ref=thread_ui-thread]\n\n'
            '<t3_context version="1">\n<context kind="thread" id="thread_ui-thread">\n'
            'title: UI review\nthreadId: ui-thread\nenvironmentId: local-environment\n'
            'Read its history with t3_thread_read.\n</context>\n</t3_context>'
        )
        frames = []
        agent = acp.Agent(frames.append)
        agent.working_directories[session] = str(self.work_dir)
        with mock.patch.object(acp, "t3_userdata", return_value=userdata), \
             mock.patch.object(server, "invoke_with_foreground_recovery",
                               return_value={"status": "completed", "reply": "ready"}) as submit:
            agent.prompt(1, session, [{"type": "text", "text": prompt}], threading.Event())
            forwarded = submit.call_args.kwargs["message"]
            self.assertIn("Upgrade the UI loop.", forwarded)
            self.assertIn("Keep the existing motion and verify all three screens.", forwarded)
            self.assertIn("The desktop layout clipped the upload button.", forwarded)
            self.assertIn(str(self.work_dir), forwarded)
            self.assertIn("t3-thread://v2/local-environment/ui-thread", forwarded)
            self.assertIn('`t3_thread_read` with `{"environmentId": "local-environment", "threadId": "ui-thread", '
                          '"view": "messages"}`', forwarded)
            self.assertNotIn("Unfinished response", forwarded)
            self.assertNotIn("Unrelated message", forwarded)
            self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

            submit.reset_mock()
            remote_prompt = prompt.replace("environmentId: local-environment", "environmentId: another-machine")
            with mock.patch.dict(os.environ, {"T3_ACP_MCP_ENDPOINT": "", "T3_ACP_MCP_AUTHORIZATION": ""}):
                agent.prompt(2, session, [{"type": "text", "text": remote_prompt}], threading.Event())
            submit.assert_not_called()
            self.assertIn("another-machine", frames[-1]["error"]["message"])

    def test_linked_t3_thread_uses_session_mcp_and_forwards_the_read_reference(self):
        (self.work_dir / "environment-id").write_text("local-environment\n", encoding="utf-8")
        prompt = (
            'Use the linked conversation.\n\n<t3_context version="1">\n'
            '<context kind="thread" id="ref">\nthreadId: linked-thread\nenvironmentId: linked-environment\n'
            '</context>\n</t3_context>'
        )
        item = {"position": 4, "sourceThreadId": "linked-thread", "status": "completed",
                "type": "user_message", "createdBy": "user", "text": "Include the latest linked prompt."}
        response = {"structuredContent": {"thread": {"threadId": "linked-thread", "title": "Linked review"},
                                          "items": [item, {**item, "position": 5, "sourceThreadId": "different",
                                                           "text": "Unrelated prompt"}]}}
        with mock.patch.dict(os.environ, {"T3_ACP_MCP_ENDPOINT": "https://t3.example.invalid/mcp",
                                         "T3_ACP_MCP_AUTHORIZATION": "session-credential"}), \
             mock.patch.object(acp, "t3_userdata", return_value=self.work_dir), \
             mock.patch.object(acp.subprocess, "run", return_value=mock.Mock(stdout=json.dumps(response))) as cli:
            forwarded = acp.expand_t3_thread_references(prompt)
        self.assertIn("t3-thread://v2/linked-environment/linked-thread", forwarded)
        self.assertIn("Include the latest linked prompt.", forwarded)
        self.assertNotIn("Unrelated prompt", forwarded)
        self.assertNotIn("Terminal on the same Mac", forwarded)
        self.assertNotIn("session-credential", forwarded)
        self.assertNotIn("t3.example.invalid", forwarded)
        self.assertEqual(cli.call_args.args[0][1:], ["acp-mcp-call", "t3_thread_read", "-"])
        self.assertEqual(json.loads(cli.call_args.kwargs["input"])["environmentId"], "linked-environment")

    def test_acp_embedded_attachment_name_cannot_escape_staging(self):
        staging = self.support / "acp-attachments" / "acp-path-test"
        escaped = self.support / "escaped.txt"
        files, references = acp.prompt_attachments(
            [{
                "type": "resource",
                "resource": {"name": str(escaped), "text": "contained"},
            }],
            staging,
        )

        self.assertEqual(references, [])
        self.assertEqual(Path(files[0]).parent, staging / "0")
        self.assertEqual(Path(files[0]).name, "escaped.txt")
        self.assertEqual(Path(files[0]).read_text(encoding="utf-8"), "contained")
        self.assertFalse(escaped.exists())

    def test_acp_attachment_staging_rejects_symlinked_subdirectories(self):
        staging = self.support / "acp-attachments" / "acp-symlink-test"
        outside = self.support / "outside"
        outside.mkdir(parents=True)
        staging.mkdir(parents=True)
        (staging / "0").symlink_to(outside, target_is_directory=True)

        with self.assertRaises(ValueError):
            acp.prompt_attachments(
                [{"type": "resource", "resource": {"name": "safe.txt", "text": "contained"}}],
                staging,
            )
        self.assertFalse((outside / "safe.txt").exists())

    def test_acp_surfaces_gemini_question_and_delivers_original_turn(self):
        frames = []
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": "bound", "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        question = {"status": "attention_required", "phase": "user_input_required",
                    "input_options": ["1, Switch to XML", "2, Keep JSON without examples"]}
        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "call", side_effect=[
                 {"status": "running"}, question, question,
                 {"status": "running"}, {"status": "completed", "reply": "Updated the examples."},
             ]) as call:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "Update examples"}], threading.Event())
        updates = [frame["params"]["update"] for frame in frames if frame.get("method") == "session/update"]
        questions = [update for update in updates if update.get("title") == "Gemini Desktop is waiting for your answer"]
        self.assertEqual(len(questions), 1)
        self.assertIn("2, Keep JSON without examples", questions[0]["content"][0]["content"]["text"])
        self.assertEqual(questions[0]["status"], "in_progress")
        progress = next(update for update in updates if update.get("title") == "Gemini Desktop is running")
        self.assertEqual(progress["content"], [])
        self.assertEqual(call.call_args_list[0].args[0], "gemini_submit_task")
        task_id = call.call_args_list[0].args[1]["task_id"]
        self.assertEqual([entry.args for entry in call.call_args_list[1:]],
                         [("gemini_get_result", {"task_id": task_id})] * 4)
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        replies = [update["content"]["text"] for update in updates if update["sessionUpdate"] == "agent_message_chunk"]
        self.assertEqual(replies, ["Updated the examples."])

    def test_acp_native_question_submits_selected_choice_once(self):
        question = "Which format?"
        options = ("1, XML", "2, JSON")
        waiting = {"status": "attention_required", "phase": "user_input_required",
                   "input_question": question, "input_options": list(options)}
        for response in ({"action": "accept", "content": {"choice": "1"}}, {"action": "decline"},
                         {"action": "accept", "content": {"choice": "unknown"}}):
            with self.subTest(response=response):
                frames = []
                agent = acp.Agent(frames.append)
                agent.dispatch({"id": 1, "method": "initialize",
                                "params": {"clientCapabilities": {"elicitation": {"form": {}}}}})
                with server.journal() as db:
                    server.save_conversation(db, {
                        "binding_id": "bound", "conversation_id": "sidebar.conversation.example",
                        "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
                    })

                def write(frame):
                    frames.append(frame)
                    if frame.get("method") == "elicitation/create":
                        self.assertEqual(frame["params"]["message"], question)
                        self.assertEqual(frame["params"]["sessionId"], "bound")
                        self.assertEqual(
                            frame["params"]["requestedSchema"]["properties"]["choice"]["oneOf"],
                            [{"const": "0", "title": options[0]}, {"const": "1", "title": options[1]}],
                        )
                results = iter([{"status": "running"}, waiting, waiting, {"status": "completed", "reply": "Done"}])

                def call_server(*args, **kwargs):
                    for frame in frames:
                        if frame.get("method") == "elicitation/create":
                            agent.dispatch({"id": frame["id"], "result": response})
                    return next(results)

                agent.write = write
                with mock.patch.object(acp, "wait_to_poll", return_value=True), \
                     mock.patch.object(server, "call", side_effect=call_server) as call, \
                     mock.patch.object(server, "answer_task_input", return_value={"status": "input_submitted"}) as submit:
                    agent.prompt(2, "bound", [{"type": "text", "text": "Update examples"}], threading.Event())
                self.assertEqual(sum(frame.get("method") == "elicitation/create" for frame in frames), 1)
                task_id = call.call_args_list[0].args[1]["task_id"]
                if response.get("content", {}).get("choice") == "1":
                    submit.assert_called_once_with(task_id, question, options, options[1], cancelled=mock.ANY)
                else:
                    submit.assert_not_called()
                self.assertFalse(agent.elicitations)
                self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_choice_submission_requires_original_pending_question(self):
        options = ["1, XML", "2, JSON"]
        with server.journal() as db:
            server.save(db, {"task_id": "choice-qa", "status": "attention_required", "mode": "task",
                             "phase": "user_input_required", "input_question": "Which format?",
                             "input_options": options, "conversation_id": "sidebar.conversation.example",
                             "binding_id": "bound", "expires_at": time.time() + 60})
        cancelled = threading.Event()
        with mock.patch.object(server, "invoke", return_value={"status": "input_submitted"}) as invoke:
            stale = server.answer_task_input("choice-qa", "Old question", options, options[0], cancelled=cancelled)
            self.assertEqual(stale["status"], "task_input_changed")
            invoke.assert_not_called()
            result = server.answer_task_input("choice-qa", "Which format?", options, options[1], cancelled=cancelled)
            self.assertEqual(result["status"], "input_submitted")
            invoke.assert_called_once_with("answer-input", 40, cancelled=cancelled, mode="task",
                                          conversationID="sidebar.conversation.example", inputQuestion="Which format?",
                                          inputOptions=options, inputChoice="2, JSON")

    def test_acp_provides_a_local_path_for_a_t3_zip_attachment(self):
        session = "bound"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": session, "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        saved = self.work_dir / "userdata/attachments/upload-id-zip.zip"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(b"PK\x05\x06" + b"\0" * 18)
        parts = [{"type": "text", "text":
                  f'Review classroom.zip\n\n[Attached file "classroom.zip" is saved at: {saved}]'}]
        frames = []
        with mock.patch.dict(acp.os.environ, {"T3CODE_HOME": str(self.work_dir)}), \
             mock.patch.object(server, "invoke_with_foreground_recovery",
                               return_value={"status": "completed", "reply": "ready"}) as helper:
            acp.Agent(frames.append).prompt(1, session, parts, threading.Event())
        request = helper.call_args.kwargs
        self.assertEqual(request["files"], [])
        self.assertIn(f'ZIP attachment "classroom.zip" on this Mac: {saved.resolve()}', request["message"])
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_acp_accepts_a_t3_attachment_marker_outside_default_userdata(self):
        outside = self.work_dir / "explicitly-shared.zip"
        outside.write_bytes(b"PK\x05\x06" + b"\0" * 18)
        files = []
        message = f'[Attached file "shared.zip" is saved at: {outside}]'

        with mock.patch.dict(acp.os.environ, {"T3CODE_HOME": str(self.work_dir)}):
            rewritten = acp.t3_saved_attachments(message, files)

        self.assertEqual(files, [str(outside.resolve())])
        self.assertIn(f'ZIP attachment "shared.zip" on this Mac: {outside.resolve()}', rewritten)

    def test_acp_first_handoff_keeps_moderate_history_in_the_prompt(self):
        thread = "first-handoff"
        history = "Earlier context for this turn. " * 250
        prompt = (
            f"Context handoff (delta_since_target_last_seen):\nProvider context handoff. Thread: {thread}.\n\n"
            f"[Historical assistant; assistant_message; thread={thread}; run=test; item=prior; provider-thread=sol; status=completed]\n"
            f"{history}\n\nUser message:\nContinue"
        )
        frames = []
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": thread}), \
             mock.patch.object(server, "default_shared_folder", return_value=str(self.work_dir)), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
                 "status": "completed", "new_conversation_id": "sidebar.conversation.first", "reply": "ready",
             }) as helper:
            agent = acp.Agent(frames.append)
            agent.dispatch({"id": 1, "method": "session/new"})
            session = [f for f in frames if f.get("id") == 1][-1]["result"]["sessionId"]
            agent.prompt(2, session, [{"type": "text", "text": prompt}], threading.Event())
        request = helper.call_args.kwargs
        self.assertIn(history.strip(), request["message"])
        self.assertTrue(request["message"].endswith("Current request:\nContinue"))
        self.assertEqual(request["files"], [])
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_acp_stages_a_long_handoff_for_terminal_mcp(self):
        session = "bound"
        thread = acp.THREAD_PREFIX + session
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": session, "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        long_history = "Historical details. " * 900
        prompt = (
            f"Context handoff (delta_since_target_last_seen):\nProvider context handoff. Thread: {thread}.\n\n"
            f"[Historical assistant; assistant_message; thread={thread}; run=test; item=item; provider-thread=sol; status=completed]\n"
            f"{long_history}\n\nUser message:\nContinue"
        )
        files = {}

        def helper(*args, **kwargs):
            self.assertEqual(kwargs["message"].splitlines()[-1], "Continue")
            self.assertNotIn(long_history, kwargs["message"])
            self.assertEqual(kwargs["files"], [])
            for path in (self.support / "acp-attachments").rglob("*.*"):
                self.assertIn(str(path), kwargs["message"])
                files[path.name] = path.read_text()
            return {"status": "completed", "reply": "ready"}

        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=helper):
            acp.Agent(lambda frame: None).prompt(1, session, [
                {"type": "text", "text": prompt},
                {"type": "resource", "resource": {"uri": "file:///remote/result.md", "text": "artifact"}},
            ], threading.Event())
        self.assertEqual(files["result.md"], "artifact")
        self.assertIn(long_history.strip(), files["t3-code-handoff.md"])
        self.assertEqual(list((self.support / "acp-attachments").iterdir()), [])

    def test_acp_uses_terminal_for_images_and_history_without_a_picker(self):
        session = "bound"
        thread = acp.THREAD_PREFIX + session
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": session, "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        root = self.support
        image = root / "Screenshot with spaces.png"
        image.write_bytes(b"image")
        outside = self.work_dir / "outside.png"
        outside.write_bytes(b"outside image")
        history = "Earlier details. " * 1100
        prompt = (
            f"Context handoff (delta_since_target_last_seen):\nProvider context handoff. Thread: {thread}.\n\n"
            f"[Historical assistant; assistant_message; thread={thread}; run=test; item=prior; provider-thread=sol; status=completed]\n"
            f"{history}\n\nUser message:\nInspect both images"
        )

        def helper(*_args, **request):
            self.assertNotIn("sharedFolder", request)
            self.assertEqual(request["files"], [str(image.resolve()), str(outside.resolve())])
            self.assertIsNone(request["directory"])
            self.assertIn("terminal.read_file", request["message"])
            self.assertNotIn(str(outside.resolve()), request["message"])
            self.assertNotIn(str(image.resolve()), request["message"])
            self.assertNotIn("Read the attached t3-code-handoff.md", request["message"])
            self.assertIn("Inspect both images", request["message"])
            handoff, = (self.support / "acp-attachments").glob("*/t3-code-handoff.md")
            self.assertIn(str(handoff), request["message"])
            self.assertIn(history.strip(), handoff.read_text())
            return {"status": "completed", "reply": "ready"}

        frames = []
        with mock.patch.object(server, "default_shared_folder", return_value=str(root)), \
             mock.patch.object(server, "read_shared_folders", return_value={str(root): "Shared"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=helper):
            agent = acp.Agent(frames.append)
            agent.set_option(session, "shared_folder", next(iter(acp.task_folders())), {})
            agent.prompt(1, session, [
                {"type": "text", "text": prompt},
                {"type": "resource_link", "uri": image.as_uri()},
                {"type": "resource_link", "uri": outside.as_uri()},
            ], threading.Event())
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")
        self.assertEqual(list((self.support / "acp-attachments").iterdir()), [])

    def test_acp_retries_a_busy_submission_with_the_same_task_id(self):
        frames = []
        cancelled = mock.Mock()
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        with mock.patch.object(server, "call", side_effect=[
            server.BridgeBusy("locked"), {"status": "not_submitted", "detail": "Target has a draft"},
        ]) as call:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "Request"}], cancelled)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args_list[0], call.call_args_list[1])
        self.assertEqual(frames[-1]["error"]["message"], "Target has a draft")

    def test_t3_first_turn_waits_for_another_native_binding_without_holding_the_window(self):
        frames = []
        self.support.mkdir(exist_ok=True)
        (self.support / "default-shared-folder").write_text(str(self.work_dir))
        first_args = {"task_id": "first", "message": "First task"}
        first_native = "sidebar.conversation.first"
        second_native = "sidebar.conversation.second"
        cancelled = mock.Mock(spec=threading.Event)
        cancelled.is_set.return_value = False

        def bind_first(_interval):
            self.assertFalse(server.submission_pending())
            with server.journal() as db:
                first = server.read_task(db, first_args["task_id"])
                first["new_conversation_id"] = first_native
                server.save(db, first)
            return False

        cancelled.wait.side_effect = bind_first
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": "second-child"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
                 {"status": "running"},
                 {"status": "completed", "new_conversation_id": second_native, "reply": "Second reply"},
             ]) as helper:
            server.call("gemini_submit_task", first_args, acp_session="first-child")
            agent = acp.Agent(frames.append)
            agent.dispatch({"id": 1, "method": "session/new"})
            session = [f for f in frames if f.get("id") == 1][-1]["result"]["sessionId"]
            agent.prompt(2, session, [{"type": "text", "text": "Second task"}], cancelled)
            self.assertEqual(frames[-1].get("result"), {"stopReason": "end_turn"}, frames[-1])
            self.assertEqual(helper.call_count, 2)
            with server.read_journal() as db:
                first = server.read_task(db, first_args["task_id"])
                second = server.acp_first_task(db, acp.pending_session(session))
            self.assertEqual((first["status"], first["conversation_id"]), ("running", first_native))
            self.assertEqual((second["conversation_id"], second["reply"]), (second_native, "Second reply"))
        cancelled.wait.assert_called_once()

    def test_acp_steer_waits_for_the_original_native_turn(self):
        native = "sidebar.conversation.example"
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": native, "title": "Example",
                "unreadable_rows": 0, "messages": [],
            })["binding_id"]
        frames = []
        cancelled = mock.Mock(spec=threading.Event)
        cancelled.is_set.return_value = False

        def wait_without_holding_window(_interval):
            self.assertFalse(server.submission_pending())
            return False

        cancelled.wait.side_effect = wait_without_holding_window
        original = {"task_id": "acp-original", "binding_id": binding, "message": "Original request"}
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
            {"status": "running"},
            {"status": "completed", "reply": "Follow-up reply"},
        ]) as submit, mock.patch.object(server, "invoke", side_effect=[
            {"status": "running", "phase": "generating"},
            {"status": "attention_required"},
            {"status": "completed", "reply": "Original reply"},
        ]) as query:
            server.call("gemini_submit_task", original)
            acp.Agent(frames.append).prompt(1, binding, [{"type": "text", "text": "Follow-up"}], cancelled)
        self.assertEqual(frames[-1].get("result"), {"stopReason": "end_turn"}, frames[-1])
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(submit.call_args.kwargs["conversationID"], native)
        self.assertTrue(submit.call_args.kwargs["message"].endswith("\nFollow-up"))
        self.assertEqual(query.call_count, 3)
        for call in query.call_args_list:
            self.assertEqual(call.kwargs["conversationID"], native)
        self.assertTrue(any(
            "needs attention in Gemini Desktop" in frame.get("params", {}).get("update", {}).get("title", "")
            for frame in frames
        ))
        with server.read_journal() as db:
            self.assertEqual(server.read_task(db, original["task_id"])["reply"], "Original reply")

    def test_acp_cancelling_queued_steer_leaves_the_original_running(self):
        frames = []
        cancelled = mock.Mock(spec=threading.Event)
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = True
        with mock.patch.object(server, "call", return_value={
            "status": "busy", "code": "bound_task_pending", "active_task_id": "acp-original",
        }) as call:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "Follow-up"}], cancelled)
        call.assert_called_once()
        self.assertEqual(frames[-1].get("result"), {"stopReason": "cancelled"}, frames[-1])

    def test_acp_accepts_steer_before_cancelled_prompt_finishes_unwinding(self):
        frames = []
        agent = acp.Agent(frames.append)
        original_started = threading.Event()
        finish_original = threading.Event()
        followup_started = threading.Event()

        def prompt(request_id, session, parts, cancelled, **kwargs):
            if request_id == 1:
                original_started.set()
                if finish_original.wait(3) and cancelled.is_set():
                    agent.result(request_id, {"stopReason": "cancelled"})
            elif request_id == 2:
                agent.result(request_id, {"stopReason": "end_turn"})
                followup_started.set()

        params = {"sessionId": "bound", "prompt": [{"type": "text", "text": "Request"}]}
        with mock.patch.object(agent, "prompt", side_effect=prompt), \
             mock.patch.object(acp.threading, "Thread", wraps=threading.Thread) as workers:
            try:
                agent.dispatch({"id": 1, "method": "session/prompt", "params": params})
                self.assertTrue(original_started.wait(3))
                agent.dispatch({"method": "session/cancel", "params": params})
                agent.dispatch({"id": 2, "method": "session/prompt", "params": params})
                self.assertFalse(followup_started.is_set())
            finally:
                finish_original.set()
            self.assertTrue(followup_started.wait(3), frames)
            self.assertEqual(workers.call_count, 2)
        self.assertEqual([(frame["id"], frame["result"]["stopReason"]) for frame in frames],
                         [(1, "cancelled"), (2, "end_turn")])

    def test_acp_stops_polling_when_journal_stays_busy_past_deadline(self):
        frames = []
        cancelled = mock.Mock()
        cancelled.is_set.return_value = False
        cancelled.wait.side_effect = [False, True]
        clock = 100

        def call(tool, args, **kwargs):
            nonlocal clock
            if tool == "gemini_submit_task":
                return {"status": "running"}
            clock += server.MAX_TRACKING_SECONDS
            raise server.BridgeBusy("locked")

        with mock.patch.object(acp.time, "monotonic", side_effect=lambda: clock), \
             mock.patch.object(server, "call", side_effect=call) as bridge:
            acp.Agent(frames.append).prompt(1, "bound", [{"type": "text", "text": "Request"}], cancelled)
        self.assertEqual(bridge.call_count, 2)
        task_id = bridge.call_args_list[0].args[1]["task_id"]
        self.assertIn(f"/sync {task_id}", frames[-1]["error"]["message"])
        self.assertEqual(frames[-2]["params"]["update"]["status"], "failed")
        self.assertEqual(cancelled.wait.call_count, 1)

    def test_bound_model_and_effort_are_part_of_the_request_identity(self):
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": "bound", "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Title", "updated_at": time.time(),
            })
        args = {"task_id": "selection", "binding_id": "bound", "message": "next turn",
                "model": "Neon", "effort": "high"}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "running")
            self.assertEqual(helper.call_args.args, ("submit", server.BOUND_SUBMIT_SECONDS))
            self.assertEqual(helper.call_args.kwargs["model"], "Neon")
            self.assertEqual(helper.call_args.kwargs["effort"], "high")
            self.assertEqual(server.call("gemini_submit_task", args)["status"], "running")
            with self.assertRaisesRegex(ValueError, "different request"):
                server.call("gemini_submit_task", {**args, "effort": "low"})
            self.assertEqual(helper.call_count, 1)

    def test_model_selector_short_label_requires_an_exact_unambiguous_catalog_entry(self):
        neon = "更深入的分析、4 Neon"
        with server.journal() as db:
            def save_catalog(*labels):
                db.execute("INSERT OR REPLACE INTO model_catalog VALUES (?, ?)", (
                    "task", json.dumps({"models": [{"label": label} for label in labels]}),
                ))
            save_catalog(neon, "代码和复杂工作、4 Carbon")
            self.assertEqual(server.model_selector_label(db, "task", neon), "Neon")
            self.assertIsNone(server.model_selector_label(db, "chat", neon))
            self.assertIsNone(server.model_selector_label(db, "task", "4 Neon"))
            save_catalog(neon, "实验推理、5 Neon")
            self.assertIsNone(server.model_selector_label(db, "task", neon))

    def test_shared_folder_choices_keep_duplicate_names_distinct(self):
        first = str(self.work_dir / "first" / "shared")
        second = str(self.work_dir / "second" / "shared")
        with server.journal() as db:
            db.executemany(
                "INSERT OR REPLACE INTO shared_folder(path, name) VALUES (?, ?)",
                [(first, "shared"), (second, "shared")],
            )
            db.commit()
        with mock.patch.object(server, "invoke", side_effect=AssertionError("must not probe Swift shared-folders")):
            listed = server.call("gemini_list_shared_folders", {})
        self.assertEqual(listed, {"status": "ready", "folders": [{"path": first, "name": "shared"}, {"path": second, "name": "shared"}]})
        folders = acp.task_folders()
        self.assertEqual(len(folders), 2)
        agent = acp.Agent()
        chosen = next(key for key, (path, _) in folders.items() if path == second)
        agent.set_option("one", "shared_folder", chosen, {})
        self.assertEqual(len(agent.configuration("one", {})), 1)
        self.assertEqual(len(agent.configuration("two", {})), 1)
        native = {"status": "ready", "conversation_id": "sidebar.conversation.task", "title": "Task",
                  "messages": [], "unreadable_rows": 0}
        with server.journal() as db:
            bound = server.remember_conversation(db, native)
        args = {"task_id": "shared", "binding_id": bound["binding_id"], "message": "next", "shared_folder": second}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            server.call("gemini_submit_task", args)
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)
            self.assertIn(second, helper.call_args.kwargs["message"])
            with self.assertRaisesRegex(ValueError, "different request"):
                server.call("gemini_submit_task", {**args, "shared_folder": first})

    def test_configured_default_never_opens_a_folder_picker(self):
        shared = str(self.work_dir)
        with server.journal() as db:
            db.execute("INSERT OR REPLACE INTO shared_folder(path, name) VALUES (?, ?)", (shared, "project"))
            db.commit()
        with mock.patch.object(server, "invoke", side_effect=AssertionError("must not probe Swift shared-folders")):
            listed = server.call("gemini_list_shared_folders", {})
        self.assertEqual(listed, {"status": "ready", "folders": [{"path": shared, "name": "project"}]})
        self.assertEqual(server.set_default_shared_folder(shared), shared)
        agent = acp.Agent()
        self.assertEqual(len(agent.configuration("one", {})), 1)
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "completed"}) as helper:
            server.call("gemini_submit_task", {"task_id": "default", "message": "next"})
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)
            server.call("gemini_submit_task", {"task_id": "current", "message": "next", "shared_folder": "current"})
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)
            server.call("gemini_submit_task", {"task_id": "directory", "message": "next", "directory": shared})
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)
            self.assertIsNone(helper.call_args.kwargs["directory"])
            self.assertIn(str(self.work_dir.resolve()), helper.call_args.kwargs["message"])
            server.call("gemini_submit_chat", {"task_id": "chat", "message": "next"})
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)

    def test_discovered_task_is_listed_and_replays_when_gemini_has_switched_away(self):
        messages = [{"role": "user", "text": "original prompt"}, {"role": "assistant", "text": "original answer"}]
        snapshot = {"status": "ready", "conversation_id": "sidebar.conversation.old", "title": "Old task",
                    "unreadable_rows": 0, "messages": messages}
        discovery = {"status": "ready", "tasks": [snapshot], "visible": 1, "attempted": 1, "skipped": 0}
        with mock.patch.object(server, "invoke", side_effect=[discovery, discovery,
                                                               {"status": "task_mode_unverified"},
                                                               {"status": "not_selected"}]):
            task = server.call("gemini_discover_tasks", {})["tasks"][0]
            self.assertNotIn("messages", task)
            self.assertEqual(server.call("gemini_discover_tasks", {})["tasks"][0]["binding_id"], task["binding_id"])
            frames = []
            agent = acp.Agent(frames.append)
            agent.dispatch({"id": 1, "method": "session/list", "params": {"cwd": str(self.work_dir)}})
            self.assertEqual([item["sessionId"] for item in frames[-1]["result"]["sessions"]], [task["binding_id"]])
            agent.dispatch({"id": 2, "method": "session/load", "params": {"sessionId": task["binding_id"]}})
            replays = [frame["params"]["update"]["content"]["text"] for frame in frames
                       if frame.get("params", {}).get("_meta", {}).get("isReplay")]
            self.assertEqual(replays, ["original prompt", "original answer"])

    def test_acp_exposes_effort_only_for_supported_model_and_session(self):
        catalog = {"status": "ready", "models": [
            {"label": "Neon", "available": True, "selected": True, "efforts": [{"value": "high", "label": "High"}]},
            {"label": "Hydrogen", "available": True, "selected": False, "efforts": []},
        ]}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value=catalog):
            server.call("gemini_list_models", {"mode": "task"})
        models = acp.task_models()
        neon, hydrogen = models
        frames = []
        agent = acp.Agent(frames.append)
        agent.dispatch({"id": 1, "method": "session/new"})
        model_option = [f for f in frames if f.get("id") == 1][-1]["result"]["configOptions"][0]
        self.assertEqual([item["value"] for item in model_option["options"]], [acp.MODEL, neon, hydrogen])
        for key, value in [("model", neon), ("effort", "high")]:
            agent.dispatch({"id": 2, "method": "session/set_config_option",
                            "params": {"sessionId": "one", "configId": key, "value": value}})
        effort_option = [f for f in frames if f.get("id") == 2][-1]["result"]["configOptions"][1]
        self.assertEqual((effort_option["category"], effort_option["currentValue"]), ("thought_level", "high"))
        self.assertEqual(len(agent.configuration("two", models)), 1)
        agent.set_option("one", "model", hydrogen, models)
        self.assertEqual(len(agent.configuration("one", models)), 1)
        with self.assertRaises(ValueError):
            agent.set_option("one", "effort", "high", models)

    def test_acp_preserves_bound_model_across_close_and_reconnect(self):
        with server.journal() as db:
            session, other = [
                server.remember_conversation(db, {
                    "status": "ready", "conversation_id": "sidebar.conversation." + name,
                    "title": name, "unreadable_rows": 0, "messages": [],
                })["binding_id"]
                for name in ("first", "second")
            ]
        models = {"neon": {"label": "Neon", "efforts": [{"value": "high", "label": "High"}]}}
        frames = []
        with mock.patch.object(acp, "task_models", return_value=models), \
             mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + session}):
            agent = acp.Agent(frames.append)
            agent.set_option(session, "model", "neon", models)
            agent.set_option(session, "effort", "high", models)
            agent.dispatch({"id": 1, "method": "session/close", "params": {"sessionId": session}})
            reconnected = acp.Agent(frames.append)
            reconnected.dispatch({"id": 2, "method": "session/new"})
            options = [f for f in frames if f.get("id") == 2][-1]["result"]["configOptions"]
            self.assertEqual([option["currentValue"] for option in options], ["neon", "high"])
            self.assertEqual(reconnected.configuration(other, models)[0]["currentValue"], acp.MODEL)
            with mock.patch.object(server, "call", return_value={"status": "completed", "reply": "Done"}) as call:
                reconnected.prompt(3, session, [{"type": "text", "text": "next"}], threading.Event())
            self.assertEqual(call.call_args.args[1]["model"], "Neon")
            self.assertEqual(call.call_args.args[1]["effort"], "high")
            reconnected.set_option(acp.PROBE_SESSION, "model", acp.MODEL, models)
            self.assertEqual(acp.Agent(frames.append).configuration(session, models)[0]["currentValue"], acp.MODEL)

    def test_acp_sync_skips_a_delivered_turn_but_retains_an_identical_later_prompt(self):
        turn = [{"role": "user", "text": "same"}, {"role": "assistant", "text": "reply"}]
        with server.journal() as db:
            server.save(db, {"task_id": "acp-delivered", "status": "completed", "binding_id": "binding",
                             "prompt_text": "same", "prior_matches": 0, "reply": "reply", "acp_delivered": True})
            self.assertEqual(acp.unsynced_messages(db, "binding", [], turn), [])
            self.assertEqual(acp.unsynced_messages(db, "binding", [], turn + turn), turn)
            earlier_history = [{"role": "user", "text": "Already in the old T3 transcript"}]
            self.assertEqual(
                acp.unsynced_messages(db, "binding", [], earlier_history + turn + turn, recovered_tail=True),
                turn,
            )

    def test_acp_sync_skips_the_native_continuation_already_delivered_to_t3(self):
        turn = [{"role": "user", "text": "重做台账"}, {"role": "user", "text": "继续"},
                {"role": "assistant", "text": "V3 台账已生成"}]
        with server.journal() as db:
            task = {"task_id": "acp-continuation", "status": "completed", "binding_id": "binding",
                    "prompt_text": turn[0]["text"], "cached_prior_matches": 0, "reply": turn[2]["text"],
                    "reply_to_native_prompt": turn[1]["text"]}
            server.save(db, task)
            self.assertEqual(acp.unsynced_messages(db, "binding", [], turn), turn)
            task["acp_delivered"] = True
            server.save(db, task)
            self.assertEqual(acp.unsynced_messages(db, "binding", [], turn), [])
            self.assertEqual(acp.unsynced_messages(db, "binding", [], turn + turn), turn)

    def test_foreground_recovery_only_retries_known_pre_submit_failure(self):
        conversation = {"conversationID": "sidebar.conversation.example"}
        for status, recoverable in (("accessibility_required", True), ("gemini_not_frontmost", True),
                                    ("window_unavailable", True),
                                    ("conversation_not_selected", True), ("model_menu_missing", True),
                                    ("model_selector_missing", True), ("folder_control_missing", True),
                                    ("folder_menu_missing", True), ("folder_menu_still_open", True),
                                    ("attachment_menu_missing", True), ("draft_present", True),
                                    ("conversation_deleted_or_missing", False)):
            for armed in (True, False, None):
                with self.subTest(status=status, may_have_submitted=armed):
                    initial = {"status": status, "may_have_submitted": armed}
                    with mock.patch.object(server, "invoke", side_effect=[initial, {"status": "running"}]) as invoke, \
                         mock.patch.object(server.bridge_gate, "is_screen_locked", return_value=False), \
                         mock.patch.object(server.time, "sleep"), \
                         mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0)) as launch:
                        result = server.invoke_with_foreground_recovery("submit", 10, **conversation)
                    retry = recoverable and armed is False
                    self.assertEqual(invoke.call_count, 2 if retry else 1)
                    if retry:
                        self.assertGreaterEqual(launch.call_count, 1)
                    else:
                        self.assertEqual(launch.call_count, 0)
                    self.assertEqual(result["status"], "running" if retry else status)
                    if retry:
                        self.assertEqual(invoke.call_args.kwargs, conversation)

    def test_bound_submit_retries_up_to_three_times_and_stops_if_send_is_uncertain(self):
        window_missing = {"status": "model_menu_missing", "may_have_submitted": False}
        uncertain = {"status": "helper_timeout", "may_have_submitted": True}
        for results, expected_attempts in (([window_missing] * 5, 5), ([window_missing, uncertain], 2)):
            with self.subTest(expected_attempts=expected_attempts):
                with mock.patch.object(server, "invoke", side_effect=results) as invoke, \
                     mock.patch.object(server.time, "sleep"), \
                     mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0)) as launch:
                    result = server.invoke_with_foreground_recovery(
                        "submit", 30, conversationID="sidebar.conversation.example",
                    )
                self.assertEqual(result, results[-1])
                self.assertEqual(invoke.call_count, expected_attempts)
                self.assertEqual(launch.call_count, expected_attempts - 1)

    def test_new_image_batch_budget_covers_maclator_picker_round_trips(self):
        images = [self.work_dir / f'case-{i}.png' for i in range(6)]
        for image in images:
            image.write_bytes(b'fixture')
        for count, budget in [(0, 120), (1, 120), (6, 240)]:
            with self.subTest(count=count), mock.patch.object(server, 'wait_for_mcp_registration_ready'), \
                 mock.patch.object(server, 'invoke_with_foreground_recovery', return_value={
                     'status': 'ui_deadline', 'may_have_submitted': False, 'retry_safe': False,
                 }) as submit:
                result = server.submit_to_window('task', dict(task_id=f'batch-{count}', message='inspect',
                                                 files=[str(p) for p in images[:count]]), (), None)
                self.assertEqual(submit.call_args.args, ('submit', budget))
                self.assertEqual(result['status'], 'not_submitted')
                if count:
                    self.assertIs(result['retry_safe'], False)

    def test_acp_image_retry_requires_untouched_composer(self):
        image = self.work_dir / 'case-0.png'
        image.write_bytes(b'fixture')
        for code, safe, attempts in [('ui_deadline', False, 1), ('composer_not_ready', False, 1),
                                     ('ui_deadline', None, 1), ('ui_deadline', True, 2)]:
            with self.subTest(code=code, safe=safe):
                agent = acp.Agent(lambda _: None)
                def prepare(*values, **kwargs):
                    args = dict(task_id=values[7], message='inspect', files=[str(image)])
                    return args, 'inspect', (), False, None, False
                first = dict(status=code, may_have_submitted=False, detail='initial failure')
                if safe is not None:
                    first['retry_safe'] = safe
                second = dict(status='file_not_attached', may_have_submitted=False, detail='second attempt')
                cancelled = threading.Event()
                with mock.patch.object(agent, '_prepare_turn_payload', side_effect=prepare), \
                     mock.patch.object(server, 'wait_for_mcp_registration_ready'), \
                     mock.patch.object(server, 'invoke_with_foreground_recovery', side_effect=[first, second]) as submit, \
                     mock.patch.object(cancelled, 'wait', return_value=False), \
                     self.assertRaises(acp.ACPBridgeError) as caught:
                    agent._execute_prompt_turn('session', [], 'inspect', '', None, 'pending', 'thread', cancelled)
                self.assertEqual(submit.call_count, attempts)
                self.assertEqual(caught.exception.bridge_code, code if attempts == 1 else 'file_not_attached')

    def test_attachment_recovery_only_replays_an_unchanged_composer(self):
        for status in ("model_menu_missing", "gemini_not_frontmost", "attachment_menu_missing"):
            for untouched in (True, False):
                with self.subTest(status=status, untouched=untouched):
                    failure = {"status": status, "may_have_submitted": False, "retry_safe": untouched}
                    with mock.patch.object(server, "invoke", side_effect=[failure, {"status": "running"}]) as invoke, \
                         mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0)):
                        result = server.invoke_with_foreground_recovery(
                            "submit", 30, conversationID="sidebar.conversation.example", files=[str(self.file_a)],
                        )
                    self.assertEqual(invoke.call_count, 2 if untouched else 1)
                    self.assertEqual(result["status"], "running" if untouched else status)

    def test_inflight_cancellation_signals_helper_before_it_can_send(self):
        cancelled = threading.Event()
        helper = Path(self.tmp.name) / "fake.app"
        helper.mkdir()
        worker = mock.Mock()

        def launch(command, **kwargs):
            folder = Path(command[-2])
            cancelled.set()

            def finish():
                deadline = time.monotonic() + 0.7
                while not (folder / "cancelled").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                stopped = (folder / "cancelled").exists()
                pending = folder / "response.tmp"
                pending.write_text(json.dumps(
                    {"status": "submission_cancelled", "may_have_submitted": False}
                    if stopped else {"status": "running"}
                ))
                pending.replace(folder / "response.json")

            worker.wait.side_effect = finish
            return worker

        with mock.patch.object(server, "HELPER", helper), \
             mock.patch.object(server.subprocess, "Popen", side_effect=launch):
            result = server.invoke_with_foreground_recovery("submit", 3, cancelled=cancelled)
        self.assertEqual(result["status"], "submission_cancelled")
        self.assertFalse(result["may_have_submitted"])

    def test_acp_reports_inflight_presend_stop_as_cancelled(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.example",
                "title": "Example", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
        frames = []
        cancelled = threading.Event()

        def cancel_submission(name, args, **kwargs):
            self.assertEqual(name, "gemini_submit_task")
            self.assertIs(kwargs["cancelled"], cancelled)
            cancelled.set()
            return {"status": "not_submitted", "code": "submission_cancelled"}

        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + session}), \
             mock.patch.object(server, "call", side_effect=cancel_submission) as call:
            acp.Agent(frames.append).prompt(8, session, [{"type": "text", "text": "hello"}], cancelled)
        call.assert_called_once()
        self.assertEqual(frames[-1]["result"]["stopReason"], "cancelled")

    def test_remote_acp_prompt_waits_for_the_terminal_native_reply(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.example",
                "title": "Example", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
        frames = []
        thread = acp.THREAD_PREFIX + session
        with mock.patch.dict(
            acp.os.environ,
            {"GEMINI_BRIDGE_REMOTE": "1", "T3CODE_THREAD_ID": thread},
            clear=False,
        ), mock.patch.object(server, "call", side_effect=[
            {"status": "running"},
            {"status": "completed", "reply": "Remote reply"},
        ]) as bridge:
            acp.Agent(frames.append).prompt(
                1, session, [{"type": "text", "text": "Wait for the remote task"}], threading.Event()
            )

        self.assertEqual(bridge.call_count, 2)
        self.assertEqual(frames[-1]["result"], {"stopReason": "end_turn"})
        self.assertEqual(
            [frame["params"]["update"]["content"]["text"] for frame in frames if frame.get("method") == "session/update"
             and frame["params"]["update"]["sessionUpdate"] == "agent_message_chunk"],
            ["Remote reply"],
        )

    def test_cancelled_acp_turn_is_read_and_synced_by_the_background_watcher(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.example",
                "title": "Example", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
        thread = acp.THREAD_PREFIX + session
        cancelled = threading.Event()
        frames = []

        def submit_and_cancel(*args, **kwargs):
            cancelled.set()
            return {"status": "running"}

        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": thread}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=submit_and_cancel) as submit, \
             mock.patch.object(acp.Agent, "ensure_background_watch") as watch:
            acp.Agent(frames.append).prompt(1, session, [{"type": "text", "text": "Inspect"}], cancelled)
        self.assertEqual([call.args[0] for call in submit.call_args_list], ["submit", "stop"])
        watch.assert_called_once_with(session)
        self.assertEqual(frames[-1]["result"]["stopReason"], "cancelled")
        task_id = frames[0]["params"]["update"]["toolCallId"]

        with mock.patch.object(acp, "t3_status", return_value={"running": False}), \
             mock.patch.object(server, "invoke", side_effect=[
                 {"status": "running", "phase": "generating"},
                 {"status": "completed", "reply": "Original Gemini reply"},
             ]) as query, mock.patch.object(acp.subprocess, "run") as send:
            acp.watch_once(session)
            send.assert_not_called()
            acp.watch_once(session)
            send.assert_called_once_with(
                [acp.T3, "thread", "send", thread, f"/sync {task_id}"],
                check=True, capture_output=True, timeout=12,
            )
        self.assertEqual([call.args[0] for call in query.call_args_list], ["query", "query"])
        self.assertEqual(query.call_args.kwargs["conversationID"], "sidebar.conversation.example")
        with server.read_journal() as db:
            self.assertEqual(server.read_task(db, task_id)["reply"], "Original Gemini reply")
        agent = acp.Agent()
        self.assertEqual(agent.sync(session), "Original Gemini reply")
        with server.read_journal() as db:
            self.assertTrue(server.read_task(db, task_id)["acp_delivered"])
            self.assertIsNone(acp.detached_task(db, session))

    def test_validation_checks_message_and_timeout_boundaries(self):
        tool = next(tool for tool in server.TOOLS if tool["name"] == "gemini_submit_chat")
        good = {"task_id": "chat_1", "message": "a" * 16000, "timeout_seconds": 30}
        server.validate(tool, good)
        server.validate(tool, good | {"timeout_seconds": 86400})
        for bad in ({"timeout_seconds": True}, {"timeout_seconds": 29}, {"timeout_seconds": 86401},
                    {"message": "a" * 16001}, {"message": "a\0b"}, {"task_id": "bad id"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server.validate(tool, good | bad)

    def test_file_attachment_validation_and_limits(self):
        tool = next(tool for tool in server.TOOLS if tool["name"] == "gemini_submit_chat")
        base = {"task_id": "chat-files", "message": "inspect"}
        server.validate(tool, base | {"files": [str(self.file_a)]})
        for bad in (
            {"files": ["relative.txt"]},
            {"files": [str(self.file_a), str(self.file_a)]},
            {"files": [str(self.file_a)] * 11},
            {"files": [str(self.file_a), 3]},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server.validate(tool, base | bad)

    def test_chat_files_use_terminal_without_picker_or_duplicate_submission(self):
        link = self.work_dir / "alias.txt"
        link.symlink_to(self.file_a)
        args = {
            "task_id": "chat-files",
            "message": "inspect both",
            "files": [str(self.file_a), str(self.file_b)],
        }
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "running"},
        ) as mocked:
            result = server.call("gemini_submit_chat", args | {"files": [str(link), str(self.file_b)]})
            with self.assertRaisesRegex(ValueError, "different request"):
                server.call("gemini_submit_chat", args | {"files": [str(self.file_a)]})
            with self.assertRaisesRegex(ValueError, "distinct paths"):
                server.call("gemini_submit_chat", args | {"files": [str(self.file_a), str(link)]})
            self.file_a.unlink()
            self.assertEqual(server.call("gemini_submit_chat", args), result)
        mocked.assert_called_once()
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["files"], [str(self.file_a.resolve()), str(self.file_b.resolve())])
        _, kwargs = mocked.call_args
        self.assertEqual(kwargs["files"], [])
        self.assertIn("terminal.read_file", kwargs["message"])
        self.assertTrue(kwargs["message"].endswith("inspect both"))
        for path in result["files"]:
            self.assertEqual(kwargs["message"].count(path), 1)

    def test_bound_task_files_use_same_bridge_prompt_for_submit_and_query(self):
        image = self.work_dir / '图 "1".png'
        image.write_bytes(b"\x89PNG")
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.files",
                "title": "Files", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        args = {"task_id": "bound-files", "binding_id": binding, "message": "inspect",
                "files": [str(image), str(self.file_b)]}
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            server.call("gemini_submit_task", args)
        sent = helper.call_args.kwargs
        self.assertEqual(sent["files"], [str(image.resolve())])
        self.assertIsNone(sent["directory"])
        self.assertNotIn("sharedFolder", sent)
        self.assertNotIn(json.dumps(str(image.resolve()), ensure_ascii=False), sent["message"])
        self.assertIn(json.dumps(str(self.file_b.resolve()), ensure_ascii=False), sent["message"])
        with server.read_journal() as db:
            self.assertEqual(server.recovery_prompt(server.read_task(db, "bound-files")), sent["message"])
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "done"}) as query:
            server.get_result("bound-files")
        self.assertEqual(query.call_args.kwargs["message"], sent["message"])

    def test_submit_retry_accepts_legacy_fingerprint_without_files(self):
        args = {"task_id": "legacy-chat", "message": "inspect"}
        with server.journal() as db:
            server.save(db, {
                "task_id": args["task_id"],
                "status": "completed",
                "fingerprint": hashlib.sha256(json.dumps(["chat", "inspect", None, 300]).encode()).hexdigest(),
            })
        with mock.patch.object(server, "invoke_with_foreground_recovery") as mocked:
            self.assertEqual(server.call("gemini_submit_chat", args)["status"], "completed")
            self.assertEqual(server.call("gemini_submit_chat", args | {"files": []})["status"], "completed")
            with self.assertRaisesRegex(ValueError, "different request"):
                server.call("gemini_submit_chat", args | {"files": [str(self.file_a)]})
        mocked.assert_not_called()

    def test_submit_rejects_missing_or_directory_attachment(self):
        for path in (self.work_dir / "missing.txt", self.work_dir):
            with self.subTest(path=path):
                with mock.patch.object(server, "invoke_with_foreground_recovery") as mocked:
                    with self.assertRaises(ValueError):
                        server.call("gemini_submit_chat", {
                            "task_id": f"bad-{path.name}",
                            "message": "inspect",
                            "files": [str(path)],
                        })
                mocked.assert_not_called()

    def test_active_task_blocks_second_submission_and_release(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            server.call("gemini_submit_chat", {"task_id": "first", "message": "hi"})
            result = server.call("gemini_submit_chat", {"task_id": "second", "message": "hi"})
            self.assertEqual(result["status"], "busy")
            self.assertEqual(result["active_task_id"], "first")
            self.assertEqual(helper.call_count, 1)
        for state in ("running", "completed"):
            with self.subTest(state=state):
                if state == "completed":
                    with mock.patch.object(server, "invoke", return_value={"status": state, "reply": "ok"}):
                        server.call("gemini_get_result", {"task_id": "first"})
                with self.assertRaises(ValueError):
                    server.call("gemini_release", {"task_id": "first", "confirmed": True})

    def test_expired_unbound_task_does_not_block_another_t3_thread(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as helper:
            args = {"task_id": "first", "message": "First task", "directory": str(self.work_dir)}
            server.call("gemini_submit_task", args, acp_session="first-thread")
            with server.journal() as db:
                expired = server.read_task(db, "first")
                expired.update(status="timed_out", expires_at=0)
                server.save(db, expired)
                self.assertEqual(db.execute("SELECT active FROM task WHERE id='first'").fetchone()[0], 0)
                with db:
                    db.execute("UPDATE task SET active=1 WHERE id='first'")
            next_args = {**args, "task_id": "second", "message": "Another task"}
            self.assertEqual(server.call("gemini_submit_task", next_args, acp_session="first-thread")["status"], "busy")
            self.assertEqual(server.call("gemini_submit_task", next_args, acp_session="second-thread")["status"], "running")
            self.assertEqual(helper.call_count, 2)

    def test_timeout_preserves_armed_file_until_exit_and_never_resubmits(self):
        helper = Path(self.tmp.name) / "fake.app"
        helper.mkdir()
        worker_code = """
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import server
folder = Path(sys.argv[2])
def fake_open(*args, **kwargs):
    assert "-W" in args[0]
    (folder / "armed").touch()
    limit = time.monotonic() + 8
    while not (folder.parent / "helper-can-exit").exists() and time.monotonic() < limit:
        time.sleep(0.01)
    assert (folder / "armed").is_file()
    assert (folder / "request.json").is_file()
    (folder.parent / "helper-saw-armed").touch()
    return subprocess.CompletedProcess(args[0], 0, "", "")
server.subprocess.run = fake_open
server.run_helper(folder, Path(sys.argv[3]))
"""
        real_popen = subprocess.Popen
        real_invoke = server.invoke
        workers = []

        def launch_worker(command, **kwargs):
            self.assertEqual(command[1], '-B')
            marker = command.index('--run-helper')
            worker = real_popen(
                [command[0], '-B', '-c', worker_code, command[marker - 1], *command[marker + 1:]], **kwargs
            )
            workers.append(worker)
            return worker

        def wait_for(path):
            limit = time.monotonic() + 4
            while not path.exists() and time.monotonic() < limit:
                time.sleep(0.01)
            self.assertTrue(path.exists(), str(path))

        args = {"task_id": "timeout-armed", "message": "hello"}
        try:
            with mock.patch.object(server, "HELPER", helper), \
                 mock.patch.object(server.subprocess, "Popen", side_effect=launch_worker), \
                 mock.patch.object(server, "invoke", side_effect=lambda action, _, **kw: real_invoke(action, -1.7, **kw)):
                first = server.call("gemini_submit_chat", args)
                self.assertEqual(first["code"], "helper_timeout")
                self.assertEqual(first["status"], "submission_unknown")
                folder, = self.support.glob("call-*")
                wait_for(folder / "armed")
                self.assertTrue((folder / "request.json").is_file())
                repeated = server.call("gemini_submit_chat", args)
                self.assertEqual(repeated["status"], "submission_unknown")
                self.assertEqual(len(workers), 1)
                self.assertIsNone(workers[0].poll())
        finally:
            (self.support / "helper-can-exit").touch()
            for worker in workers:
                worker.wait(timeout=10)
        wait_for(self.support / "helper-saw-armed")
        self.assertFalse(folder.exists())
        self.assertEqual(server.call("gemini_submit_chat", args)["status"], "submission_unknown")

    @staticmethod
    def swift_libraries(project):
        return [project / line.strip() for line in (project / 'scripts/swift_sources.txt').read_text().splitlines()
                if line.strip() and not line.startswith('#')]

    def run_swift_fixture(self, project, fixture):
        main = Path(self.tmp.name) / 'main.swift'
        exe = main.with_suffix('.test')
        main.write_text((project / 'bridge/GeminiDesktopBridge.swift').read_text() + '\n' + fixture)
        subprocess.run(['/usr/bin/swiftc', '-D', 'BRIDGE_PARSER_TEST', '-warnings-as-errors', main,
                        *self.swift_libraries(project), '-lsqlite3', '-o', exe], check=True, timeout=120)
        subprocess.run([exe], check=True, timeout=30)

    def test_swift_accessibility_parsers(self):
        project = Path(__file__).resolve().parents[1]
        for name in ('quota', 'sidebar', 'markdown', 'allow', 'attachments', 'taskinput'):
            with self.subTest(parser=name):
                self.run_swift_fixture(project, (project / 'tests' / name / 'main.swift').read_text())

    def test_helper_exit_without_response_is_not_timeout(self):
        helper = Path(self.tmp.name) / "fake.app"
        helper.mkdir()

        for armed in (False, True):
            with self.subTest(armed=armed):
                def write_exit(command, **kwargs):
                    folder = Path(command[command.index('--run-helper') + 1])
                    if armed:
                        (folder / "armed").touch()
                    (folder / "exit.json").write_text(json.dumps({"returncode": 0, "detail": ""}))
                    return mock.Mock()

                with mock.patch.object(server, "HELPER", helper), \
                     mock.patch.object(server.subprocess, "Popen", side_effect=write_exit):
                    result = server.invoke("submit", 5)
                self.assertEqual(result["status"], "helper_exited_without_response")
                self.assertIs(result["may_have_submitted"], armed)

    def test_submit_normalizes_directory_fingerprint(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}) as mocked:
            first = server.call("gemini_submit_task", {
                "task_id": "task-1",
                "message": "hello",
                "directory": str(self.work_dir) + "/",
            })
            second = server.call("gemini_submit_task", {
                "task_id": "task-1",
                "message": "hello",
                "directory": str(self.work_dir),
            })
        self.assertEqual(first["status"], "running")
        self.assertEqual(second["status"], "running")
        self.assertEqual(mocked.call_count, 1)

    def test_transient_query_error_preserves_submission_unknown(self):
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "helper_timeout", "may_have_submitted": True},
        ):
            submitted = server.call("gemini_submit_chat", {"task_id": "chat-1", "message": "hi"})
        self.assertEqual(submitted["status"], "submission_unknown")

        with mock.patch.object(
            server,
            "invoke",
            return_value={"status": "window_unavailable", "detail": "Unlock Mac"},
        ):
            diag = server.call("gemini_get_result", {"task_id": "chat-1"})
        self.assertEqual(diag["status"], "submission_unknown")
        self.assertEqual(diag["code"], "window_unavailable")
        self.assertEqual(diag["detail"], "Unlock Mac")

        # Transient error without detail must not leak stale detail from the persisted state.
        with mock.patch.object(server, "invoke", return_value={"status": "helper_busy"}):
            no_detail = server.call("gemini_get_result", {"task_id": "chat-1"})
        self.assertEqual(no_detail["status"], "submission_unknown")
        self.assertEqual(no_detail["code"], "helper_busy")
        self.assertNotIn("detail", no_detail)

        # Subsequent conversation_not_found must still preserve submission_unknown.
        with mock.patch.object(
            server,
            "invoke",
            return_value={"status": "conversation_not_found", "detail": "Not visible"},
        ):
            after = server.call("gemini_get_result", {"task_id": "chat-1"})
        self.assertEqual(after["status"], "submission_unknown")

    def test_release_allows_attention_required(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_chat", {"task_id": "chat-2", "message": "hi"})
        with mock.patch.object(
            server,
            "invoke",
            return_value={"status": "attention_required", "detail": "Confirm dialog"},
        ):
            observed = server.call("gemini_get_result", {"task_id": "chat-2"})
        self.assertEqual(observed["status"], "attention_required")

        released = server.call("gemini_release", {"task_id": "chat-2", "confirmed": True})
        self.assertEqual(released["status"], "released")

    def test_expired_transient_error_transitions_to_timed_out(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_chat", {"task_id": "chat-3", "message": "hi", "timeout_seconds": 30})
        with mock.patch.object(server, "invoke", return_value={"status": "helper_busy", "detail": "Busy"}), \
             mock.patch.object(time, "time", return_value=time.time() + 100):
            timed_out = server.call("gemini_get_result", {"task_id": "chat-3"})
        self.assertEqual(timed_out["status"], "timed_out")
        self.assertEqual(timed_out["code"], "helper_busy")

        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "late"}):
            result = server.call("gemini_get_result", {"task_id": "chat-3"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "late")

    def test_continue_chat_forwards_parent_marker_and_window_title(self):
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "running", "window_title": "Gemini - Topic"},
        ):
            server.call("gemini_submit_chat", {"task_id": "chat-a", "message": "first"})
        with mock.patch.object(
            server,
            "invoke",
            return_value={"status": "completed", "reply": "first reply", "window_title": "Gemini - Topic"},
        ):
            server.call("gemini_get_result", {"task_id": "chat-a"})

        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "running", "window_title": "Gemini - Topic"},
        ) as mocked:
            cont = server.call("gemini_submit_chat", {
                "task_id": "chat-b",
                "message": "follow up",
                "continue_from_task_id": "chat-a",
            })
        self.assertEqual(cont["status"], "running")
        self.assertEqual(cont["continue_from_task_id"], "chat-a")
        _, kwargs = mocked.call_args
        self.assertTrue(kwargs["continueMarker"].startswith("[Gemini Bridge "))
        self.assertEqual(kwargs["windowTitle"], "Gemini - Topic")

        # Retrying with the same task_id and continue_from_task_id is idempotent.
        with mock.patch.object(server, "invoke_with_foreground_recovery") as retry_mock:
            again = server.call("gemini_submit_chat", {
                "task_id": "chat-b",
                "message": "follow up",
                "continue_from_task_id": "chat-a",
            })
        self.assertEqual(again["status"], "running")
        self.assertEqual(retry_mock.call_count, 0)

    def test_continue_task_inherits_directory_and_validates_constraints(self):
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "running", "window_title": "Gemini - Repo Task"},
        ):
            server.call("gemini_submit_task", {
                "task_id": "task-a",
                "message": "inspect",
                "directory": str(self.work_dir),
            })
        with mock.patch.object(
            server,
            "invoke",
            return_value={"status": "completed", "reply": "done", "window_title": "Gemini - Repo Task"},
        ):
            server.call("gemini_get_result", {"task_id": "task-a"})

        other_dir = Path(self.tmp.name) / "other"
        other_dir.mkdir()
        with self.assertRaises(ValueError):
            server.call("gemini_submit_task", {
                "task_id": "task-bad-dir",
                "message": "follow up",
                "directory": str(other_dir),
                "continue_from_task_id": "task-a",
            })
        with self.assertRaises(ValueError):
            server.call("gemini_submit_chat", {
                "task_id": "chat-wrong-mode",
                "message": "follow up",
                "continue_from_task_id": "task-a",
            })
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "completed", "reply": "Done"},
        ) as fresh:
            no_dir = server.call("gemini_submit_task", {
                "task_id": "task-no-dir",
                "message": "fresh without dir",
            })
        self.assertEqual(no_dir["status"], "completed")
        self.assertNotIn("sharedFolder", fresh.call_args.kwargs)
        with self.assertRaises(ValueError):
            server.call("gemini_submit_chat", {
                "task_id": "self-ref",
                "message": "loop",
                "continue_from_task_id": "self-ref",
            })

        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "running", "window_title": "Gemini - Repo Task"},
        ):
            cont = server.call("gemini_submit_task", {
                "task_id": "task-b",
                "message": "follow up",
                "continue_from_task_id": "task-a",
            })
        self.assertEqual(cont["status"], "running")
        self.assertEqual(cont["directory"], str(self.work_dir.resolve()))
        self.assertEqual(cont["continue_from_task_id"], "task-a")

    def test_swift_daemon_typechecks(self):
        project = Path(__file__).resolve().parents[1]
        main_swift = Path(self.tmp.name) / "main.swift"
        main_swift.write_text((project / "bridge/GeminiDesktopBridge.swift").read_text(encoding="utf-8"), encoding="utf-8")
        subprocess.run(
            [
                "/usr/bin/swiftc", "-typecheck", "-warnings-as-errors",
                str(main_swift),
                *self.swift_libraries(project),
            ],
            check=True, timeout=60,
        )

    def test_swift_daemon_preserves_buffered_cancel_and_keyboard_fallback(self):
        project = Path(__file__).resolve().parents[1]
        harness = r'''
extension BridgeDaemon {
    func testReadLine(from fd: Int32) -> (line: Data, remainder: Data)? {
        readLine(from: fd)
    }

    func testRequiresKeyboardEvents(_ request: Request) -> Bool {
        requiresKeyboardEvents(request)
    }

    func testUnboundCooldown() {
        func lookup(_ extra: String) -> Request {
            let data = Data("{\"action\":\"query\",\"deadline\":9999999999,\"captureConversation\":true,\(extra)}".utf8)
            return try! JSONDecoder().decode(Request.self, from: data)
        }
        latestSidebar = SidebarSnapshot(entries: [:], selectedID: "previous-selection", updatedAt: 100, windowFound: true)
        recordUnboundMiss(marker: "first", now: 100)
        let original = lookup("\"marker\":\"first\"")
        precondition(shouldDeferUnboundLookup(original, now: 100))
        precondition(!shouldDeferUnboundLookup(original, now: 105))
        recordUnboundMiss(marker: "first", now: 106)
        precondition(shouldDeferUnboundLookup(original, now: 115))
        precondition(!shouldDeferUnboundLookup(original, now: 116))
        recordUnboundMiss(marker: "first", now: 117)
        recordUnboundMiss(marker: "first", now: 138)
        precondition(shouldDeferUnboundLookup(original, now: 162))
        precondition(!shouldDeferUnboundLookup(original, now: 163))
        precondition(!shouldDeferUnboundLookup(lookup("\"marker\":\"second\""), now: 100))
        precondition(!shouldDeferUnboundLookup(lookup("\"marker\":\"first\",\"conversationID\":\"demo\""), now: 100))
        precondition(!shouldDeferUnboundLookup(lookup("\"marker\":\"first\",\"windowTitle\":\"Gemini - found\""), now: 100))
        latestSidebar = SidebarSnapshot(entries: [:], selectedID: "changed", updatedAt: 100, windowFound: true)
        precondition(!shouldDeferUnboundLookup(original, now: 139))
        recordUnboundMiss(marker: "first", now: 140)
        precondition(!shouldDeferUnboundLookup(original, now: 145))
        let entry = SidebarEntry(id: "demo", status: .running, selected: true, title: "Demo", description: "Running")
        latestSidebar = SidebarSnapshot(entries: ["demo": entry], selectedID: "demo",
                                         updatedAt: Date().timeIntervalSince1970, windowFound: true)
        let bound = "\"marker\":\"first\",\"conversationID\":\"demo\""
        precondition(cachedSidebarQueryResponse(lookup(bound)) != nil)
        precondition(cachedSidebarQueryResponse(lookup(bound + ",\"verifyDelivery\":true")) == nil)
    }
}

let requestData = Data("{\"action\":\"submit\",\"deadline\":9999999999}\n{\"cancel\":true}\n".utf8)
var sockets = [Int32](repeating: 0, count: 2)
precondition(socketpair(AF_UNIX, SOCK_STREAM, 0, &sockets) == 0)
defer { close(sockets[0]); close(sockets[1]) }
requestData.withUnsafeBytes { raw in
    _ = send(sockets[0], raw.baseAddress, requestData.count, 0)
}
let support = URL(fileURLWithPath: NSTemporaryDirectory())
try? Data("foreground\n".utf8).write(to: support.appendingPathComponent("input-mode"))
let daemon = BridgeDaemon(support: support)
daemon.testUnboundCooldown()
var backoff = AXUnresponsiveBackoff()
precondition(!backoff.isActive && backoff.remaining(at: 100) == 0)
precondition(backoff.recordTimeout(at: 100) == 0.5)
precondition(backoff.isActive && backoff.remaining(at: 100.25) == 0.25 && backoff.remaining(at: 100.5) == 0)
precondition(backoff.recordTimeout(at: 101) == 1.0)
precondition(backoff.recordTimeout(at: 102) == 2.0)
precondition(backoff.recordTimeout(at: 104) == 4.0)
precondition(backoff.recordTimeout(at: 108) == 6.0)
precondition(backoff.recordTimeout(at: 114) == 6.0)
precondition(backoff.remaining(at: 114, maxDelay: 2.0) == 2.0)
precondition(backoff.remaining(at: 116, maxDelay: 2.0) == 0.0)
backoff.recordHealthy()
precondition(!backoff.isActive && backoff.remaining(at: 115) == 0)
precondition(BridgeDaemon.classifyDiagnosticAllowSignal("DesktopToolServiceImpl execute") == .immediate)
precondition(BridgeDaemon.classifyDiagnosticAllowSignal("handleSessionRequest id=1") == .immediate)
precondition(BridgeDaemon.classifyDiagnosticAllowSignal("[RemoteControl] Received tool call foo") == .lightweight)
precondition(BridgeDaemon.classifyDiagnosticAllowSignal("RemyGoalActivity updated") == .lightweight)
precondition(BridgeDaemon.classifyDiagnosticAllowSignal("unrelated log line") == .none)
let parkEntries: [String: SidebarEntry] = [
    "sidebar.conversation.c_run": SidebarEntry(id: "sidebar.conversation.c_run", status: .running, selected: true, title: "Run", description: "“Run”，进行中"),
    "sidebar.conversation.c_ready": SidebarEntry(id: "sidebar.conversation.c_ready", status: .ready, selected: false, title: "Ready", description: "“Ready”，准备就绪"),
    "sidebar.conversation.c_idle": SidebarEntry(id: "sidebar.conversation.c_idle", status: .unlabelled, selected: false, title: "Idle", description: "Idle"),
]
precondition(selectIdleParkCandidate(entries: parkEntries, tracked: ["sidebar.conversation.c_run"], preferredID: "", selectedStatus: .running, geminiActive: true, hasPendingSwitch: false, hasFlagged: false, elapsedSincePark: 60, cooldown: 30) == nil)
precondition(selectIdleParkCandidate(entries: parkEntries, tracked: ["sidebar.conversation.c_run"], preferredID: "", selectedStatus: .running, geminiActive: false, hasPendingSwitch: false, hasFlagged: false, elapsedSincePark: 10, cooldown: 30) == nil)
precondition(selectIdleParkCandidate(entries: parkEntries, tracked: ["sidebar.conversation.c_run"], preferredID: "", selectedStatus: .running, geminiActive: false, hasPendingSwitch: false, hasFlagged: false, elapsedSincePark: 60, cooldown: 30) == "sidebar.conversation.c_idle")
precondition(selectIdleParkCandidate(entries: parkEntries, tracked: ["sidebar.conversation.c_run"], preferredID: "c_ready", selectedStatus: .running, geminiActive: false, hasPendingSwitch: false, hasFlagged: false, elapsedSincePark: 60, cooldown: 30) == "sidebar.conversation.c_ready")
let frame = daemon.testReadLine(from: sockets[1])!
precondition(String(data: frame.line, encoding: .utf8) == "{\"action\":\"submit\",\"deadline\":9999999999}")
precondition(String(data: frame.remainder, encoding: .utf8) == "{\"cancel\":true}\n")
let request = try! JSONDecoder().decode(Request.self, from: frame.line)
let client = ClientRequest(fd: sockets[1], request: request, initialBuffer: frame.remainder)
precondition(client.isCancelled())
let textClient = ClientRequest(
    fd: -1,
    request: request,
    initialBuffer: Data("{\"note\":\"cancel appears as text\"}\n".utf8)
)
precondition(!textClient.isCancelled())
precondition(daemon.testRequiresKeyboardEvents(request))
let disconnected = ClientRequest(fd: sockets[1], request: request)
precondition(!disconnected.isCancelled())
precondition(shutdown(sockets[0], SHUT_WR) == 0)
precondition(disconnected.isCancelled())
func queryIdentity(_ extras: String) -> BridgeDaemon.QueryIdentity? {
    let data = Data("{\"action\":\"query\",\"conversationID\":\"demo\",\"deadline\":9999999999,\(extras)}".utf8)
    return BridgeDaemon.QueryIdentity(try! JSONDecoder().decode(Request.self, from: data))
}
let original = queryIdentity("\"marker\":\"first\"")
precondition(original != nil)
precondition(original == queryIdentity("\"marker\":\"first\",\"longPollMs\":250"))
precondition(original != queryIdentity("\"marker\":\"next\""))
precondition(original != queryIdentity("\"marker\":\"first\",\"recoveryMarker\":\"retry\""))
precondition(original != queryIdentity("\"marker\":\"first\",\"allowScrollReveal\":true"))
precondition(original != queryIdentity("\"marker\":\"first\",\"allowUnlabelledLookup\":false"))
precondition(original != queryIdentity("\"marker\":\"first\",\"previousReplyHash\":\"different\""))
precondition(original != queryIdentity("\"marker\":\"first\",\"previousPromptText\":\"earlier\""))
precondition(original != queryIdentity("\"marker\":\"first\",\"recoverUniquePrompt\":true"))
precondition(original != queryIdentity("\"marker\":\"first\",\"requireTrailingPrompt\":true"))
precondition(original != queryIdentity("\"marker\":\"first\",\"verifyDelivery\":true"))
precondition(queryIdentity("\"marker\":\"\"") == nil)
var schedule = BridgeDaemon.ConfirmationSchedule()
precondition(!schedule.reservesWindow)
schedule.scanned(actionable: true, madeProgress: true)
precondition(schedule.reservesWindow)
schedule.scanned(actionable: true, madeProgress: false)
precondition(schedule.reservesWindow)
schedule.scanned(actionable: true, madeProgress: false)
precondition(!schedule.reservesWindow)
schedule.scanned(actionable: true, madeProgress: true)
precondition(schedule.reservesWindow)
schedule.scanned(actionable: false, madeProgress: false)
precondition(!schedule.reservesWindow)
print("daemon_buffer_cancel_and_keyboard_fallback_ok")
'''
        self.run_swift_fixture(project, harness)

    def test_invoke_daemon_roundtrip_cancel_fallback_and_restart(self):
        self.support.mkdir(mode=0o700, parents=True, exist_ok=True)
        sock_dir = tempfile.TemporaryDirectory(prefix="gbs-", dir="/tmp")
        self.addCleanup(sock_dir.cleanup)
        sock_path = Path(sock_dir.name) / "bridge.sock"

        def run_mock_daemon(handler):
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(8)
            srv.settimeout(5.0)
            stop = threading.Event()
            accepted = [0]

            def loop():
                try:
                    while not stop.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        accepted[0] += 1
                        with conn:
                            handler(conn, accepted[0])
                finally:
                    srv.close()

            t = threading.Thread(target=loop, daemon=True)
            t.start()
            return stop, t, accepted, srv

        # 1. Normal round-trip skips open-helper Popen
        def ok_handler(conn, _):
            line = conn.recv(65536)
            req = json.loads(line.decode("utf-8"))
            self.assertEqual(req["action"], "health")
            conn.sendall(b'{"status":"ready","daemon":true}\n')

        with mock.patch.object(server, "DAEMON_SOCK", sock_path):
            stop, t, _, srv = run_mock_daemon(ok_handler)
            try:
                with mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("should not spawn")):
                    res = server.invoke("health", 5)
                self.assertEqual(res, {"status": "ready", "daemon": True})
            finally:
                stop.set()
                srv.close()
                sock_path.unlink(missing_ok=True)
                t.join(timeout=2)

        # 2. In-flight cancel sends {"cancel":true}
        cancel_seen = threading.Event()

        def cancel_handler(conn, _):
            conn.recv(65536)
            conn.settimeout(2.0)
            data = conn.recv(1024)
            if b"cancel" in data:
                cancel_seen.set()
            conn.sendall(b'{"status":"submission_cancelled","may_have_submitted":false}\n')

        with mock.patch.object(server, "DAEMON_SOCK", sock_path):
            stop, t, _, srv = run_mock_daemon(cancel_handler)
            try:
                cancelled = threading.Event()
                threading.Timer(0.1, cancelled.set).start()
                res = server.invoke("submit", 5, cancelled=cancelled)
                self.assertTrue(cancel_seen.is_set())
                self.assertEqual(res["status"], "submission_cancelled")
            finally:
                stop.set()
                srv.close()
                sock_path.unlink(missing_ok=True)
                t.join(timeout=2)

        # 3. keyboard_events_unavailable_in_daemon falls back to helper app
        def no_kb_handler(conn, _):
            conn.recv(65536)
            conn.sendall(b'{"status":"keyboard_events_unavailable_in_daemon","may_have_submitted":false}\n')

        helper = Path(self.tmp.name) / "fake.app"
        helper.mkdir()

        def fallback_popen(command, **kwargs):
            folder = Path(command[command.index('--run-helper') + 1])
            (folder / "response.json").write_text(json.dumps({"status": "ready", "from_helper": True}))
            return mock.Mock()

        with mock.patch.object(server, "DAEMON_SOCK", sock_path), \
             mock.patch.object(server, "HELPER", helper):
            stop, t, _, srv = run_mock_daemon(no_kb_handler)
            try:
                with mock.patch.object(server.subprocess, "Popen", side_effect=fallback_popen) as popen:
                    res = server.invoke("quota", 5)
                popen.assert_called_once()
                self.assertTrue(res["from_helper"])
            finally:
                stop.set()
                srv.close()
                sock_path.unlink(missing_ok=True)
                t.join(timeout=2)

        # 4a. daemon_restarting retries attempt 0 cleanly even on submit
        def restart_once_handler(conn, idx):
            conn.recv(65536)
            if idx == 1:
                conn.sendall(b'{"status":"daemon_restarting","may_have_submitted":false}\n')
            else:
                conn.sendall(b'{"status":"running","retried":true}\n')

        with mock.patch.object(server, "DAEMON_SOCK", sock_path):
            stop, t, accepted, srv = run_mock_daemon(restart_once_handler)
            try:
                with mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("should retry daemon")):
                    res = server.invoke("submit", 5)
                self.assertEqual(accepted[0], 2)
                self.assertEqual(res, {"status": "running", "retried": True})
            finally:
                stop.set()
                srv.close()
                sock_path.unlink(missing_ok=True)
                t.join(timeout=2)

        # 4b. daemon_restarting on both attempts safely falls back to helper on submit
        def restart_always_handler(conn, _):
            conn.recv(65536)
            conn.sendall(b'{"status":"daemon_restarting","may_have_submitted":false}\n')

        with mock.patch.object(server, "DAEMON_SOCK", sock_path), \
             mock.patch.object(server, "HELPER", helper):
            stop, t, accepted, srv = run_mock_daemon(restart_always_handler)
            try:
                with mock.patch.object(server.subprocess, "Popen", side_effect=fallback_popen) as popen:
                    res = server.invoke("submit", 5)
                self.assertEqual(accepted[0], 2)
                popen.assert_called_once()
                self.assertTrue(res["from_helper"])
            finally:
                stop.set()
                srv.close()
                sock_path.unlink(missing_ok=True)
                t.join(timeout=2)

        # 5. Mid-flight EOF on submit returns helper_timeout with may_have_submitted=True and NEVER retries or falls back
        def eof_handler(conn, _):
            conn.recv(65536)

        for action in ("submit", "answer-input", "stop"):
            with self.subTest(action=action), mock.patch.object(server, "DAEMON_SOCK", sock_path), \
                 mock.patch.object(server, "HELPER", helper):
                stop, t, accepted, srv = run_mock_daemon(eof_handler)
                try:
                    with mock.patch.object(server.subprocess, "Popen", side_effect=AssertionError("must not fall back")):
                        res = server.invoke(action, 5)
                    self.assertEqual(accepted[0], 1)
                    self.assertEqual(res["status"], "helper_timeout")
                    self.assertIs(res["may_have_submitted"], action == "submit")
                    self.assertIs(res["retry_safe"], False)
                finally:
                    stop.set()
                    srv.close()
                    sock_path.unlink(missing_ok=True)
                    t.join(timeout=2)

    def test_continuation_ignores_legacy_folder_selections(self):
        folder_a = str(self.work_dir / "folder_a")
        folder_b = str(self.work_dir / "folder_b")
        Path(folder_a).mkdir()
        Path(folder_b).mkdir()
        with server.journal() as db:
            db.executemany(
                "INSERT OR REPLACE INTO shared_folder(path, name) VALUES (?, ?)",
                [(folder_a, "folder_a"), (folder_b, "folder_b")],
            )
            db.commit()
        with mock.patch.object(server, "invoke", side_effect=AssertionError("must not probe Swift shared-folders")):
            listed = server.call("gemini_list_shared_folders", {})
        self.assertEqual(listed, {"status": "ready", "folders": [{"path": folder_a, "name": "folder_a"}, {"path": folder_b, "name": "folder_b"}]})
        server.set_default_shared_folder(folder_a)
        folders = acp.task_folders()
        key_b = next(k for k, (p, _) in folders.items() if p == folder_b)

        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.folder",
                "title": "Folder Task", "messages": [], "unreadable_rows": 0,
            })["binding_id"]

            stored = server.binding(db, bound)
            stored["acp_folder"] = key_b
            server.save_conversation(db, stored)
        agent = acp.Agent()
        self.assertEqual(len(agent.configuration("unbound-session", {})), 1)
        self.assertEqual(len(agent.configuration(bound, {})), 1)

        frames = []
        agent.write = frames.append
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "completed", "reply": "ok"}) as helper:
            agent.prompt(1, bound, [{"type": "text", "text": "continue here"}], threading.Event())
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)

        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "completed", "reply": "ok2"}) as helper:
            agent.prompt(2, bound, [{"type": "text", "text": "continue without folder"}], threading.Event())
            self.assertNotIn("sharedFolder", helper.call_args.kwargs)

    def test_turn2_completion_updates_conversation_messages(self):
        initial = [{"role": "user", "text": "u1"}, {"role": "assistant", "text": "a1"}]
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.t2",
                "title": "Turn2", "messages": initial, "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": "turn-2", "binding_id": bound, "message": "u2"})
        updated = initial + [{"role": "user", "text": "u2"}, {"role": "assistant", "text": "a2"}]
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "a2", "messages": updated}):
            res = server.call("gemini_get_result", {"task_id": "turn-2"})
        self.assertEqual(res["status"], "completed")
        with server.read_journal() as db:
            stored = server.binding(db, bound)
            self.assertEqual(stored["messages"], updated)
            self.assertTrue(server.read_task(db, "turn-2").get("conversation_updated"))

    def test_stale_and_expired_pin_cleanup(self):
        pins = self.support / "conversation-pins"
        pins.mkdir(mode=0o700, parents=True, exist_ok=True)
        expired_pin = pins / "old-expired.json"
        same_conv_pin = pins / "old-same-conv.json"
        other_conv_pin = pins / "other-valid.json"
        corrupt_pin = pins / "corrupt.json"
        now = time.time()
        expired_pin.write_text(json.dumps({"task_id": "old-expired", "conversation_id": "sidebar.c1", "expires_at": now - 10}))
        same_conv_pin.write_text(json.dumps({"task_id": "old-same", "conversation_id": "sidebar.target", "expires_at": now + 60}))
        other_conv_pin.write_text(json.dumps({"task_id": "other", "conversation_id": "sidebar.other", "expires_at": now + 60}))
        corrupt_pin.write_text("{invalid")
        server.pin_conversation({"task_id": "new-task", "conversation_id": "sidebar.target", "expires_at": now + 120})
        self.assertFalse(expired_pin.exists())
        self.assertFalse(same_conv_pin.exists())
        self.assertTrue(other_conv_pin.exists())
        self.assertTrue((pins / "new-task.json").exists())

    def test_continue_native_turn_rolls_back_attempt_when_not_submitted(self):
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.rec",
                "title": "Recover", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": "rec-1", "binding_id": bound, "message": "go"})
        with mock.patch.object(server, "invoke", return_value={
            "status": "task_failed", "code": server.NATIVE_TURN_ERROR, "recovery_tail": "tail-1", "detail": "err",
        }), mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "helper_busy", "may_have_submitted": False, "detail": "Busy UI",
        }):
            res = server.call("gemini_get_result", {"task_id": "rec-1"})
        self.assertEqual(res["status"], "attention_required")
        with server.read_journal() as db:
            task = server.read_task(db, "rec-1")
            self.assertEqual(task.get("native_recovery_attempts", 0), 0)
            self.assertNotIn("native_recovery_marker", task)

    def test_second_elicitation_in_same_turn(self):
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": "bound", "conversation_id": "sidebar.conversation.example",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        q1 = {"status": "attention_required", "phase": "user_input_required", "input_question": "First?", "input_options": ["A", "B"]}
        q2 = {"status": "attention_required", "phase": "user_input_required", "input_question": "Second?", "input_options": ["X", "Y"]}
        frames = []
        agent = acp.Agent(frames.append)
        agent.dispatch({"id": 1, "method": "initialize", "params": {"clientCapabilities": {"elicitation": {"form": {}}}}})
        results = iter([{"status": "running"}, q1, q1, {"status": "running"}, q2, q2, {"status": "completed", "reply": "All done"}])

        def call_server(*args, **kwargs):
            for frame in frames:
                if frame.get("method") == "elicitation/create":
                    req_id = frame["id"]
                    with agent.state_lock:
                        pending = req_id in agent.elicitations and agent.elicitations[req_id] is None
                    if pending:
                        agent.dispatch({"id": req_id, "result": {"action": "accept", "content": {"choice": "1"}}})
            return next(results)

        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "call", side_effect=call_server), \
             mock.patch.object(server, "answer_task_input", return_value={"status": "input_submitted"}) as answer_mock:
            agent.prompt(2, "bound", [{"type": "text", "text": "Two questions"}], threading.Event())
        elicitations = [f for f in frames if f.get("method") == "elicitation/create"]
        self.assertEqual([f["params"]["message"] for f in elicitations], ["First?", "Second?"])
        self.assertEqual(answer_mock.call_count, 2)
        self.assertFalse(agent.elicitations)

    def test_read_submission_anchor_runs_before_folder_cleanup(self):
        helper = Path(self.tmp.name) / "fake.app"
        helper.mkdir()

        def fake_open(cmd, **kwargs):
            folder = Path(cmd[7]).parent
            (folder / "armed").write_text(json.dumps({"previousPromptID": "userMessage.99", "priorMatches": 2}))
            (folder / "response.json").write_text(json.dumps({"status": "running"}))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def start_helper(command, **kwargs):
            folder = Path(command[command.index('--run-helper') + 1])
            t = threading.Thread(
                target=lambda: server.run_helper(folder, helper),
                daemon=True,
            )
            t.start()
            return mock.Mock(wait=lambda timeout=None: t.join(timeout))

        with mock.patch.object(server, "HELPER", helper), \
             mock.patch.object(server, "daemon_socket_path", return_value=self.support / "missing.sock"), \
             mock.patch.object(server.subprocess, "run", side_effect=fake_open), \
             mock.patch.object(server.subprocess, "Popen", side_effect=start_helper):
            res = server.invoke("submit", 5, conversationID="sidebar.conversation.example")
        self.assertEqual(res["previous_prompt_id"], "userMessage.99")
        self.assertEqual(res["prior_matches"], 2)

    def test_turn1_recover_after_reopen_discovers_binding(self):
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.turn1",
                "title": "Turn1", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.dict(acp.os.environ, {"T3CODE_THREAD_ID": "thread-turn1"}), \
             mock.patch.object(server, "default_shared_folder", return_value=str(self.work_dir)), \
             mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "call", side_effect=[
                 {"status": "running", "binding_id": bound},
                 {"status": "conversation_not_found", "gemini_reopened": True},
                 {"status": "completed", "reply": "Done after reopen"},
             ]), \
             mock.patch.object(acp, "recover_t3_turn", return_value={"status": "running"}) as recover:
            session = acp.t3_session_id()
            agent.prompt(1, session, [{"type": "text", "text": "hello"}], threading.Event())
        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[1], bound)
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_wait_for_previous_turn_cancel_and_timed_out(self):
        agent = acp.Agent(lambda _: None)
        cancelled = threading.Event()
        seen_cancelled = []

        def cancelled_get_result(task_id, **kwargs):
            seen_cancelled.append(kwargs.get("cancelled"))
            cancelled.set()
            return {"status": "running"}

        with mock.patch.object(server, "get_result", side_effect=cancelled_get_result):
            self.assertFalse(agent.wait_for_previous_turn(
                "s", {"toolCallId": "t"}, "prev-1", time.monotonic() + 10, cancelled
            ))
        self.assertEqual(seen_cancelled, [cancelled])

        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "get_result", return_value={"status": "timed_out"}):
            self.assertTrue(agent.wait_for_previous_turn(
                "s", {"toolCallId": "t"}, "prev-2", time.monotonic() + 10, threading.Event()
            ))

    def test_idle_without_reply_escalates_allow_scroll_reveal(self):
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.scroll",
                "title": "Scroll", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": "scroll-1", "binding_id": bound, "message": "go"})
        now = time.time()
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}) as q1:
            server.call("gemini_get_result", {"task_id": "scroll-1"})
            self.assertNotIn("allowScrollReveal", q1.call_args.kwargs)
        with mock.patch.object(time, "time", return_value=now + 11), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}) as q2:
            server.call("gemini_get_result", {"task_id": "scroll-1"})
            self.assertTrue(q2.call_args.kwargs.get("allowScrollReveal"))
        with mock.patch.object(time, "time", return_value=now + 15), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}) as q3:
            server.call("gemini_get_result", {"task_id": "scroll-1"})
            self.assertNotIn("allowScrollReveal", q3.call_args.kwargs)
        with mock.patch.object(time, "time", return_value=now + 32), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}) as q4:
            server.call("gemini_get_result", {"task_id": "scroll-1"})
            self.assertTrue(q4.call_args.kwargs.get("allowScrollReveal"))

    def test_direct_statev2_t3_status_and_unified_watch(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.watchtest",
                "title": "Watch", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        t3_home = Path(self.tmp.name) / "t3home"
        userdata = t3_home / "userdata"
        userdata.mkdir(parents=True)
        statev2 = userdata / "statev2.sqlite"
        with sqlite3.connect(statev2) as t3db:
            t3db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, provider_instance_id TEXT, deleted_at TEXT)")
            t3db.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT)")
            thread_id = acp.THREAD_PREFIX + binding
            t3db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL)", (thread_id, "gemini-desktop-bridge"))
            t3db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r1', ?, 1, 'running')", (thread_id,))

        with mock.patch.dict(acp.os.environ, {"T3CODE_HOME": str(t3_home)}), \
             mock.patch.object(acp.subprocess, "run", side_effect=AssertionError("must not spawn t3")):
            status = acp.t3_status(binding)
        self.assertEqual(status, {"binding_id": binding, "t3_status": "running", "running": True, "auto_sync": False})

        # Fallback when statev2.sqlite is missing
        with mock.patch.dict(acp.os.environ, {"T3CODE_HOME": str(t3_home / "missing")}), \
             mock.patch.object(acp.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, stdout=json.dumps({"thread": {"providerInstanceId": "gemini-desktop-bridge", "threadId": thread_id, "status": "completed"}}).encode(),
             )) as cli:
            fallback = acp.t3_status(binding)
        cli.assert_called_once()
        self.assertFalse(fallback["running"])

        # Unified SQLite watch table + backoff + never downgrade manual to detached
        acp.add_watch(binding, mode="detached")
        self.assertEqual(acp.list_watches()[0]["mode"], "detached")
        acp.add_watch(binding, mode="manual")
        self.assertEqual(acp.list_watches()[0]["mode"], "manual")
        acp.add_watch(binding, mode="detached")
        self.assertEqual(acp.list_watches()[0]["mode"], "manual")
        self.assertTrue(acp.is_watched(binding))
        self.assertEqual(acp.manual_backoff_seconds(10), 8)
        self.assertEqual(acp.manual_backoff_seconds(120), 15)
        self.assertEqual(acp.manual_backoff_seconds(400), 30)
        self.assertEqual(acp.manual_backoff_seconds(1000), 60)
        self.assertTrue(acp.remove_watch(binding))
        self.assertFalse(acp.is_watched(binding))

    def test_list_returns_before_snapshot_and_throttles_refresh(self):
        frames = []
        agent = acp.Agent(frames.append)
        snapshots = []

        def record_snapshot(*args, **kwargs):
            snapshots.append(len(frames))
            return {"status": "not_selected"}

        with mock.patch.object(server, "invoke", side_effect=record_snapshot), \
             mock.patch.object(threading, "Thread", side_effect=lambda target, daemon: mock.Mock(start=target)), \
             mock.patch.object(acp.time, "monotonic", side_effect=[5, 6, 35]):
            for request_id in (1, 2, 3):
                agent.dispatch({"id": request_id, "method": "session/list", "params": {}})
        self.assertEqual(snapshots, [1, 3])

    def test_async_dispatch_does_not_block_cancel_while_list_slow(self):
        frames = []
        agent = acp.Agent(frames.append)
        list_entered = threading.Event()
        release_list = threading.Event()
        prompt_cancelled = threading.Event()

        def slow_list(*args, **kwargs):
            list_entered.set()
            release_list.wait(timeout=3)
            return {"status": "not_selected"}

        def fake_prompt(req_id, session, parts, cancelled, **kwargs):
            cancelled.wait(timeout=3)
            if cancelled.is_set():
                prompt_cancelled.set()
            agent.result(req_id, {"stopReason": "cancelled"})

        try:
            with mock.patch.object(agent, "prompt", side_effect=fake_prompt), \
                 mock.patch.object(server, "invoke", side_effect=slow_list):
                agent.dispatch({"id": 1, "method": "session/prompt", "params": {"sessionId": "s1", "prompt": [{"type": "text", "text": "hi"}]}}, async_dispatch=True)
                agent.dispatch({"id": 2, "method": "session/list", "params": {}}, async_dispatch=True)
                self.assertTrue(list_entered.wait(timeout=2))
                started = time.monotonic()
                agent.dispatch({"method": "session/cancel", "params": {"sessionId": "s1"}}, async_dispatch=True)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(prompt_cancelled.wait(timeout=2))
        finally:
            release_list.set()

    def test_acp_rejects_non_object_requests_without_crashing(self):
        frames = []
        agent = acp.Agent(frames.append)

        agent.dispatch(["invalid"])
        self.assertEqual(frames[-1]["id"], None)
        self.assertEqual(frames[-1]["error"]["code"], -32600)

        agent.dispatch({"id": 1, "method": "session/new", "params": []})
        self.assertEqual(frames[-1]["id"], 1)
        self.assertEqual(frames[-1]["error"]["code"], -32602)

        agent.dispatch({"id": 2, "method": "session/load", "params": {"sessionId": 1}})
        self.assertEqual(frames[-1]["id"], 2)
        self.assertEqual(frames[-1]["error"]["code"], -32602)

        agent.dispatch({"id": 3, "method": "initialize", "params": {"clientCapabilities": "bad"}})
        self.assertEqual(frames[-1]["id"], 3)
        self.assertEqual(frames[-1]["error"]["code"], -32602)

        agent.dispatch({"id": 4, "method": "session/prompt", "params": {"prompt": "bad"}})
        self.assertEqual(frames[-1]["id"], 4)
        self.assertEqual(frames[-1]["error"]["code"], -32602)

    def test_session_cancel_requests_a_native_stop_without_blocking_dispatch(self):
        agent = acp.Agent(lambda _: None)
        cancelled = threading.Event()
        finished = threading.Event()
        with agent.state_lock:
            agent.active["session"] = (cancelled, finished)
            agent.active_task_ids["session"] = "acp-stop-me"
        stopped = threading.Event()

        def stop(task_id):
            self.assertEqual(task_id, "acp-stop-me")
            stopped.set()
            return {"task_id": task_id, "status": "task_failed", "code": "gemini_turn_stopped"}

        with mock.patch.object(server, "stop_task", side_effect=stop):
            started = time.monotonic()
            agent.dispatch({"method": "session/cancel", "params": {"sessionId": "session"}})
            self.assertTrue(cancelled.is_set())
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertTrue(stopped.wait(2))

    def test_stopped_turn_without_reply_fails_cleanly_without_auto_recovery(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.stopped", "title": "Stopped Task",
            "messages": [{"role": "user", "text": "older prompt"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})
        self.assertEqual(bound["status"], "ready")

        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0, "window_title": "Gemini - Stopped Task",
        }):
            submitted = server.call("gemini_submit_task", {
                "task_id": "stopped-task-1",
                "binding_id": bound["binding_id"],
                "message": "分析一下",
            })
        self.assertEqual(submitted["status"], "running")

        with mock.patch.object(server, "invoke", return_value={
            "status": "task_failed",
            "code": "gemini_turn_stopped",
            "detail": "Gemini stopped responding before producing a reply.",
            "window_title": "Gemini - Stopped Task",
            "recovery_tail": "deadbeef",
        }), mock.patch.object(server, "continue_native_turn", side_effect=AssertionError("must not auto-recover stopped turn")):
            observed = server.call("gemini_get_result", {"task_id": "stopped-task-1"})
        self.assertEqual(observed["status"], "task_failed")
        self.assertEqual(observed["code"], "gemini_turn_stopped")

    def test_stop_task_clicks_the_native_stop_path_and_releases_the_binding(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.stop",
                "title": "Stop Task", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
            {"status": "running"},
            {
                "status": "task_failed",
                "code": "gemini_turn_stopped",
                "detail": "Gemini stopped responding before producing a reply.",
                "window_title": "Gemini - Stop Task",
            },
            {"status": "running"},
        ]) as stop:
            submitted = server.call("gemini_submit_task", {
                "task_id": "stop-task-1", "binding_id": binding, "message": "Long request",
            })
            self.assertEqual(submitted["status"], "running")
            stopped = server.stop_task("stop-task-1")
        self.assertEqual(stopped["status"], "task_failed")
        self.assertEqual(stopped["code"], "gemini_turn_stopped")
        self.assertEqual(stop.call_args.args[0], "stop")
        self.assertEqual(stop.call_args.kwargs["conversationID"], "sidebar.conversation.stop")
        with server.read_journal() as db:
            self.assertEqual(server.read_task(db, "stop-task-1")["status"], "task_failed")
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            next_result = server.call("gemini_submit_task", {
                "task_id": "stop-task-2", "binding_id": binding, "message": "Follow-up",
            })
        self.assertEqual(next_result["status"], "running")

    def test_stop_task_recovers_a_native_turn_that_finished_before_stop(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.stop-race",
                "title": "Stop Race", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
            {"status": "running"},
            {"status": "not_running", "conversation_id": "sidebar.conversation.stop-race"},
        ]), mock.patch.object(server, "invoke", return_value={
            "status": "completed", "reply": "Finished before cancellation", "window_title": "Gemini - Stop Race",
        }):
            server.call("gemini_submit_task", {
                "task_id": "stop-race-task", "binding_id": binding, "message": "Long request",
            })
            stopped = server.stop_task("stop-race-task")
        self.assertEqual(stopped["status"], "completed")
        self.assertEqual(stopped["reply"], "Finished before cancellation")

    def test_transient_status_reply_never_commits_completed(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.transient", "title": "Transient",
            "messages": [{"role": "user", "text": "older prompt"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0, "window_title": "Gemini - Transient",
        }):
            server.call("gemini_submit_task", {
                "task_id": "transient-1", "binding_id": bound, "message": "run check",
            })
        for banner in ("正在等待输入", "正在深入思考"):
            with mock.patch.object(server, "invoke", return_value={
                "status": "completed", "reply": banner, "window_title": "Gemini - Transient",
            }):
                observed = server.call("gemini_get_result", {"task_id": "transient-1"})
            self.assertEqual(observed["status"], "running")
            self.assertEqual(observed["phase"], "waiting_for_input")
        with server.read_journal() as db:
            conv = server.binding(db, bound)
        self.assertEqual([m["text"] for m in conv["messages"]], ["older prompt"])

    def test_unanchored_prior_matches_zero_requires_trailing_until_observed(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.trail", "title": "Trail",
            "messages": [{"role": "user", "text": "older prompt"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0, "window_title": "Gemini - Trail",
        }):
            server.call("gemini_submit_task", {
                "task_id": "trail-1", "binding_id": bound, "message": "可以",
            })
        with mock.patch.object(server, "invoke", return_value={
            "status": "running", "phase": "generating", "turn_observed": True, "window_title": "Gemini - Trail",
        }) as first_query:
            server.call("gemini_get_result", {"task_id": "trail-1"})
        self.assertTrue(first_query.call_args.kwargs.get("requireTrailingPrompt"))
        with mock.patch.object(server, "invoke", return_value={
            "status": "completed", "reply": "Done", "window_title": "Gemini - Trail",
        }) as second_query:
            done = server.call("gemini_get_result", {"task_id": "trail-1"})
        self.assertNotIn("requireTrailingPrompt", second_query.call_args.kwargs)
        self.assertEqual(done["status"], "completed")

    def test_collect_generated_media_reads_only_exact_reply_urls_in_reply_order(self):
        cache = Path(self.tmp.name) / "gemini-cache"
        (cache / "fsCachedData").mkdir(parents=True)
        png = b"\x89PNG\r\n\x1a\n" + b"pixels-one"
        jpg = b"\xff\xd8\xff\xe0" + b"pixels-two"
        outside = b"\x89PNG\r\n\x1a\n" + b"older-turn"
        files = {"A" * 36: png, "B" * 36: png, "C" * 36: jpg, "D" * 36: outside, "E" * 36: b"not media"}
        for name, data in files.items():
            (cache / "fsCachedData" / name).write_bytes(data)
        with sqlite3.connect(cache / "Cache.db") as db:
            db.execute("CREATE TABLE cfurl_cache_response (entry_ID INTEGER PRIMARY KEY, request_key TEXT, time_stamp TEXT)")
            db.execute("CREATE TABLE cfurl_cache_receiver_data (entry_ID INTEGER, isDataOnFS INTEGER, receiver_data BLOB)")
            rows = [
                (1, "https://lh3.googleusercontent.com/gg-dl/one", "2026-12-01 10:30:00", "A" * 36),
                (2, "https://lh3.googleusercontent.com/gg-dl/two", "2026-12-11 14:33:23", "C" * 36),
                (3, "https://lh3.googleusercontent.com/gg/one", "2026-12-11 14:33:23", "B" * 36),
                (4, "https://lh3.googleusercontent.com/gg/other-thread", "2026-12-11 14:33:23", "D" * 36),
                (5, "https://lh3.googleusercontent.com/a/avatar", "2026-12-11 14:33:23", "A" * 36),
                (6, "https://lh3.googleusercontent.com/gg/notmedia", "2026-12-11 14:33:23", "E" * 36),
            ]
            for entry, url, when, name in rows:
                db.execute("INSERT INTO cfurl_cache_response VALUES (?, ?, ?)", (entry, url, when))
                db.execute("INSERT INTO cfurl_cache_receiver_data VALUES (?, 1, ?)", (entry, name.encode()))
        output = Path(self.tmp.name) / "outputs"
        urls = ["https://lh3.googleusercontent.com/" + path for path in
                ("gg-dl/two", "gg-dl/one", "gg/one", "a/avatar", "gg/notmedia")]
        media = server.collect_generated_media("acp-media", urls, cache=cache, output=output)
        self.assertEqual([item["name"] for item in media], ["gemini-image-1.jpg", "gemini-image-2.png"])
        self.assertEqual([item["mime_type"] for item in media], ["image/jpeg", "image/png"])
        self.assertEqual(Path(media[0]["path"]).read_bytes(), jpg)
        self.assertEqual(Path(media[1]["path"]).read_bytes(), png)
        self.assertEqual(server.collect_generated_media("acp-media", [], cache=cache, output=output), [])
        self.assertEqual(server.collect_generated_media("../escape", urls, cache=cache, output=output), [])

    def test_completed_text_turn_does_not_scan_for_media(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.media", "title": "Media",
            "messages": [{"role": "user", "text": "older prompt"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "running", "prior_matches": 0, "window_title": "Gemini - Media",
        }):
            server.call("gemini_submit_task", {"task_id": "media-1", "binding_id": bound, "message": "draw"})
        output = Path(self.tmp.name) / "out"
        output.mkdir()
        image = output / "gemini-image-1.png"
        image.write_bytes(b"png")
        report = output / "report.pdf"
        report.write_bytes(b"%PDF")
        saved = [{"path": str(image), "name": image.name, "mime_type": "image/png", "bytes": 3},
                 {"path": str(report), "name": report.name, "mime_type": "application/pdf", "bytes": 4}]
        with mock.patch.object(server, "collect_generated_media", return_value=saved) as collect, \
             mock.patch.object(server, "invoke", return_value={
                 "status": "completed", "reply": "Here you go", "window_title": "Gemini - Media"}):
            self.assertNotIn("media", server.call("gemini_get_result", {"task_id": "media-1"}))
        collect.assert_not_called()

    def test_completed_turn_records_only_media_owned_by_its_conversation_and_task(self):
        url = "https://lh3.googleusercontent.com/gg/shared"
        native_a = "sidebar.conversation.media-a"
        native_b = "sidebar.conversation.media-b"
        with server.journal() as db:
            bindings = {
                native: server.remember_conversation(db, {
                    "status": "ready", "conversation_id": native, "title": native,
                    "messages": [], "unreadable_rows": 0,
                })["binding_id"] for native in (native_a, native_b)
            }
        for task_id, native, source_native, own_turn in (
            ("media-a", native_a, native_a, True),
            ("media-b-wrong-conversation", native_b, native_a, True),
            ("media-b-wrong-task", native_b, native_b, False),
            ("media-b", native_b, native_b, True),
        ):
            with self.subTest(task_id=task_id):
                with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
                    "status": "running", "prior_matches": 0,
                }) as submit:
                    server.call("gemini_submit_task", {
                        "task_id": task_id, "message": "draw", "binding_id": bindings[native],
                    })
                marker = submit.call_args.kwargs["marker"]
                image = self.work_dir / f"{task_id}.png"
                image.write_bytes(b"same image bytes in both conversations")
                saved = [{"path": str(image), "name": image.name, "mime_type": "image/png", "url": url}]
                with mock.patch.object(server, "collect_generated_media", return_value=saved) as collect, \
                     mock.patch.object(server, "invoke", return_value={
                         "status": "completed", "reply": "Here you go",
                         "reply_media_source": {
                             "conversation_id": source_native, "task_marker": marker if own_turn else "other",
                             "urls": [url],
                         },
                     }):
                    result = server.call("gemini_get_result", {"task_id": task_id})
                self.assertEqual(result["reply"], "Here you go")
                self.assertNotIn("reply_media_source", result)
                if source_native == native and own_turn:
                    self.assertEqual(result["media"], saved)
                    collect.assert_called_once_with(task_id, [url])
                    self.assertIn(f"![Gemini 生成的图片 1](<{image}>)", acp.reply_with_media(result))
                else:
                    collect.assert_not_called()
                    self.assertNotIn("media", result)
                self.assertEqual(server.call("gemini_get_result", {"task_id": task_id}).get("media"),
                                 result.get("media"))
        self.assertEqual(acp.reply_with_media({"reply": "plain"}), "plain")
        self.assertEqual(acp.media_markdown([{"path": "relative.png", "mime_type": "image/png"},
                                             {"path": "/tmp/a>b.png", "mime_type": "image/png"}]), "")

    def test_first_acp_reply_keeps_media_from_the_new_native_binding(self):
        native = "sidebar.conversation.first-image"
        url = "https://lh3.googleusercontent.com/gg/new"
        saved = [{"path": str(self.work_dir / "new.png"), "mime_type": "image/png", "url": url}]

        def complete(*_args, **request):
            return {
                "status": "completed", "reply": "", "new_conversation_id": native,
                "reply_media_source": {"conversation_id": native, "task_marker": request["marker"], "urls": [url]},
            }

        with mock.patch.object(server, "collect_generated_media", return_value=saved) as collect, \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=complete):
            result = server.submit("task", {"task_id": "acp-first-image", "message": "draw"}, acp_session="pending")
        self.assertEqual(result["media"], saved)
        collect.assert_called_once_with("acp-first-image", [url])
        with server.read_journal() as db:
            self.assertEqual(server.binding(db, result["binding_id"])["conversation_id"], native)

    def test_sync_of_legacy_turn_does_not_reattach_unattributed_images(self):
        image = self.work_dir / "old.png"
        image.write_bytes(b"old")
        with server.journal() as db:
            item = {
                "task_id": "acp-legacy-media", "status": "completed", "binding_id": "old",
                "reply": "Completed a text task.", "expires_at": time.time() + 60,
                "reply_media_urls": ["https://lh3.googleusercontent.com/gg/legacy"],
                "media": [{"path": str(image), "mime_type": "image/png"}],
            }
            with db:
                db.execute("INSERT INTO task VALUES (?, ?, 0)", (item["task_id"], json.dumps(item)))
        self.assertNotIn("media", server.expose(item))
        self.assertEqual(acp.Agent(lambda _: None).sync_task("old", item["task_id"], threading.Event()),
                         "Completed a text task.")

    def test_media_markdown_skips_pruned_files_and_numbers_images_sequentially(self):
        first = Path(self.tmp.name) / "gemini-image-1.png"
        second = Path(self.tmp.name) / "gemini-image-2.png"
        report = Path(self.tmp.name) / "report.pdf"
        for path, data in ((first, b"one"), (second, b"two"), (report, b"%PDF")):
            path.write_bytes(data)
        media = [
            {"path": str(first), "name": first.name, "mime_type": "image/png"},
            {"path": str(Path(self.tmp.name) / "gone.png"), "name": "gone.png", "mime_type": "image/png"},
            {"path": str(report), "name": report.name, "mime_type": "application/pdf"},
            {"path": str(second), "name": second.name, "mime_type": "image/png"},
        ]
        self.assertEqual(
            acp.media_markdown(media),
            f"![Gemini 生成的图片 1](<{first}>)\n\n[report.pdf](<{report}>)\n\n![Gemini 生成的图片 2](<{second}>)",
        )

    def test_acp_reply_sends_generated_media_as_markdown_text_only(self):
        frames = []
        image = Path(self.tmp.name) / "gemini-image-1.jpg"
        image.write_bytes(b"\xff\xd8\xff")
        result = {
            "reply": "Here you go",
            "media": [{"path": str(image), "name": image.name, "mime_type": "image/jpeg"}],
        }
        acp.Agent(frames.append).reply("session", result)

        updates = [frame["params"]["update"] for frame in frames
                   if frame.get("method") == "session/update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["content"]["type"], "text")
        self.assertIn(f"![Gemini 生成的图片 1](<{image}>)", updates[0]["content"]["text"])

    def test_stop_task_converges_idle_without_reply_and_unblocks_binding(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.stop-idle",
                "title": "Stop Idle", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        # Case 1: stop action returns running/idle_without_reply directly
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
            {"status": "running"},
            {"status": "running", "phase": "idle_without_reply", "window_title": "Gemini - Stop Idle"},
        ]):
            server.call("gemini_submit_task", {"task_id": "stop-idle-1", "binding_id": binding, "message": "First"})
            stopped = server.stop_task("stop-idle-1")
        self.assertEqual(stopped["status"], "task_failed")
        self.assertEqual(stopped["code"], "gemini_turn_stopped")
        self.assertFalse((self.support / "conversation-pins" / "stop-idle-1.json").exists())

        # Case 2: stop action returns not_running and forced lookup returns idle_without_reply
        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=[
            {"status": "running"},
            {"status": "not_running", "conversation_id": "sidebar.conversation.stop-idle"},
            {"status": "running"},
        ]), mock.patch.object(server, "invoke", return_value={
            "status": "running", "phase": "idle_without_reply", "window_title": "Gemini - Stop Idle",
        }) as query:
            server.call("gemini_submit_task", {"task_id": "stop-idle-2", "binding_id": binding, "message": "Second"})
            stopped2 = server.stop_task("stop-idle-2")
            self.assertEqual(stopped2["status"], "task_failed")
            self.assertEqual(stopped2["code"], "gemini_turn_stopped")
            self.assertTrue(query.call_args.kwargs.get("allowScrollReveal"))
            next_turn = server.call("gemini_submit_task", {"task_id": "stop-idle-3", "binding_id": binding, "message": "Third"})
        self.assertEqual(next_turn["status"], "running")

    def test_idle_without_reply_survives_sidebar_waiting_and_converges_after_max_reveals(self):
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.idle-converge",
                "title": "Idle Converge", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            server.call("gemini_submit_task", {"task_id": "idle-1", "binding_id": bound, "message": "go"})
        now = time.time()
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}):
            self.assertEqual(server.call("gemini_get_result", {"task_id": "idle-1"})["phase"], "idle_without_reply")
        # Intervening sidebar_waiting when another conversation is focused must NOT wipe idle_without_reply_since
        with mock.patch.object(time, "time", return_value=now + 4), \
             mock.patch.object(server, "invoke", return_value={"status": "sidebar_waiting", "phase": "awaiting_sidebar_status"}):
            self.assertEqual(server.call("gemini_get_result", {"task_id": "idle-1"})["status"], "running")
        # At +11s, should force both allowUnlabelledLookup and allowScrollReveal (reveal #1)
        with mock.patch.object(time, "time", return_value=now + 11), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}) as q1:
            r1 = server.call("gemini_get_result", {"task_id": "idle-1"})
            self.assertEqual(r1["status"], "running")
            self.assertTrue(q1.call_args.kwargs.get("allowScrollReveal"))
            self.assertTrue(q1.call_args.kwargs.get("allowUnlabelledLookup"))
        # Reveal #2 at +32s
        with mock.patch.object(time, "time", return_value=now + 32), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply"}):
            self.assertEqual(server.call("gemini_get_result", {"task_id": "idle-1"})["status"], "running")
        # Reveal #3 at +53s converges to terminal task_failed and removes pin
        with mock.patch.object(time, "time", return_value=now + 53), \
             mock.patch.object(server, "invoke", return_value={"status": "running", "phase": "idle_without_reply", "window_title": "Gemini - Idle Converge"}):
            final = server.call("gemini_get_result", {"task_id": "idle-1"})
        self.assertEqual(final["status"], "task_failed")
        self.assertEqual(final["code"], "gemini_idle_without_reply")
        self.assertNotIn("idle_without_reply_reveals", final)
        self.assertFalse((self.support / "conversation-pins" / "idle-1.json").exists())

    def test_unconfirmed_failed_first_turn_allows_only_a_new_request(self):
        with server.journal() as db:
            args = {"task_id": "acp-first-lost", "message": "first"}
            item, _ = server.prepare_submission(db, "task", args, (), "pending")
            self.assertEqual(server.acp_first_task(db, "pending")["status"], "submission_unknown")
            item.update(status="task_failed", code="submission_unconfirmed")
            server.save(db, item)
            self.assertIsNone(server.prepare_submission(db, "task", args, (), "pending")[1])
            self.assertIsNone(server.acp_first_task(db, "pending"))
            self.assertEqual(acp.latest_acp_task(db, "pending", pending=True)["status"], "task_failed")
        resent = []

        def fake_call(name, call_args, **kwargs):
            resent.append((name, dict(call_args), kwargs))
            return {"task_id": call_args["task_id"], "status": "completed", "reply": "resent first reply"}

        with mock.patch.object(server, "call", side_effect=fake_call), \
             mock.patch.object(server, "invoke") as invoke:
            reply = acp.Agent().sync_task(None, "acp-first-lost", threading.Event(), pending="pending")
            self.assertEqual(reply, "resent first reply")
            self.assertEqual(len(resent), 1)
            self.assertEqual(resent[0][0], "gemini_submit_task")
            self.assertEqual(resent[0][1]["message"], "first")
            self.assertNotEqual(resent[0][1]["task_id"], "acp-first-lost")
            invoke.assert_not_called()
        with server.journal() as db:
            bare = server.read_task(db, "acp-first-lost")
            bare.pop("prompt_text", None)
            bare.pop("acp_first_prompt", None)
            server.save(db, bare)
        with mock.patch.object(server, "invoke") as invoke:
            reply = acp.Agent().sync_task(None, "acp-first-lost", threading.Event(), pending="pending")
            self.assertIn("未能确认首轮消息是否落地", reply)
            invoke.assert_not_called()
        with server.journal() as db:
            new = {"task_id": "acp-next", "message": "new request"}
            self.assertEqual(server.prepare_submission(db, "task", new, (), "pending")[1]["message"], "new request")

    def test_lost_submit_response_does_not_prove_the_message_was_not_sent(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.subunk", "title": "SubUnk",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        now = 2_000_000.0
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
                 "status": "helper_timeout", "may_have_submitted": True, "window_title": "Gemini - SubUnk",
             }):
            submitted = server.call("gemini_submit_task", {
                "task_id": "subunk-1", "binding_id": bound, "message": "lost send",
            })
        self.assertEqual(submitted["status"], "submission_unknown")
        # Checks #1 and #2 stay submission_unknown
        for offset in (35, 70):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
                obs = server.call("gemini_get_result", {"task_id": "subunk-1"})
            self.assertEqual(obs["status"], "submission_unknown")
        with mock.patch.object(time, "time", return_value=now + 130), \
             mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
            final = server.call("gemini_get_result", {"task_id": "subunk-1"})
        self.assertEqual(final["status"], "task_failed")
        self.assertEqual(final["code"], "submission_unconfirmed")
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            nxt = server.call("gemini_submit_task", {"task_id": "subunk-2", "binding_id": bound, "message": "next"})
        self.assertEqual(nxt["status"], "running")

    def test_result_unavailable_converges_after_max_scroll_reveals_across_sidebar_waiting(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.resunavail", "title": "ResUnavail",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        now = 2_100_000.0
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running", "prior_matches": 0}):
            server.call("gemini_submit_task", {"task_id": "resunavail-1", "binding_id": bound, "message": "card only"})
        with mock.patch.object(time, "time", return_value=now + 1), \
             mock.patch.object(server, "invoke", return_value={"status": "result_unavailable", "phase": "completed_reply_unavailable"}):
            self.assertEqual(server.call("gemini_get_result", {"task_id": "resunavail-1"})["status"], "result_unavailable")
        # Intervening sidebar_waiting must not clear result_unavailable_since
        with mock.patch.object(time, "time", return_value=now + 5), \
             mock.patch.object(server, "invoke", return_value={"status": "sidebar_waiting", "phase": "awaiting_sidebar_status"}):
            server.call("gemini_get_result", {"task_id": "resunavail-1"})
        # 4 scroll-reveal attempts at +12, +33, +54, +75 converge to task_failed
        for idx, offset in enumerate((12, 33, 54, 75), 1):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "result_unavailable", "phase": "completed_reply_unavailable"}) as q:
                obs = server.call("gemini_get_result", {"task_id": "resunavail-1"})
                self.assertTrue(q.call_args.kwargs.get("allowScrollReveal"))
            if idx < server.RESULT_UNAVAILABLE_MAX_REVEALS:
                self.assertEqual(obs["status"], "result_unavailable")
            else:
                self.assertEqual(obs["status"], "task_failed")
                self.assertEqual(obs["code"], "reply_unavailable")

    def test_conversation_not_found_converges_to_task_failed(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.notfound", "title": "NotFound",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        now = 2_200_000.0
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running", "prior_matches": 0}):
            server.call("gemini_submit_task", {"task_id": "nf-1", "binding_id": bound, "message": "deleted thread"})
        for offset in (35, 70, 105):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
                self.assertEqual(server.call("gemini_get_result", {"task_id": "nf-1"})["status"], "conversation_not_found")
        with mock.patch.object(time, "time", return_value=now + 160), \
             mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
            final = server.call("gemini_get_result", {"task_id": "nf-1"})
        self.assertEqual(final["status"], "task_failed")
        self.assertEqual(final["code"], "conversation_not_found")

    def test_transient_status_reply_converges_to_failed_when_stuck(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.transstuck", "title": "TransStuck",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        now = 2_300_000.0
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running", "prior_matches": 0}):
            server.call("gemini_submit_task", {"task_id": "trans-stuck-1", "binding_id": bound, "message": "check"})
        for idx in range(1, server.TRANSIENT_REPLY_MAX_OBSERVATIONS):
            with mock.patch.object(time, "time", return_value=now + idx * 10), \
                 mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "正在等待输入"}):
                obs = server.call("gemini_get_result", {"task_id": "trans-stuck-1"})
            self.assertEqual(obs["status"], "running")
            self.assertEqual(obs["phase"], "waiting_for_input")
        with mock.patch.object(time, "time", return_value=now + 75), \
             mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "正在等待输入"}):
            final = server.call("gemini_get_result", {"task_id": "trans-stuck-1"})
        self.assertEqual(final["status"], "task_failed")
        self.assertEqual(final["code"], "gemini_transient_reply_stuck")

    def test_stop_task_releases_unbound_submission_unknown_and_unblocks_new_sessions(self):
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
            "status": "helper_timeout", "may_have_submitted": True,
        }):
            first = server.submit("task", {"task_id": "unbound-cancel-1", "message": "hello"}, acp_session="acp-s1")
        self.assertEqual(first["status"], "submission_unknown")
        # Cancel before any conversation_id is ever bound
        ticks = iter([0.0, 4.0, 4.0, 4.0, 4.0, 4.0])
        with mock.patch.object(time, "monotonic", side_effect=lambda: next(ticks, 4.0)):
            stopped = server.stop_task("unbound-cancel-1")
        self.assertEqual(stopped["status"], "released")
        self.assertEqual(stopped["code"], "stopped_before_binding")
        # Another unbound session must NOT be blocked by NATIVE_BINDING_PENDING
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            second = server.submit("task", {"task_id": "unbound-cancel-2", "message": "world"}, acp_session="acp-s2")
        self.assertEqual(second["status"], "running")

    def test_stop_does_not_claim_success_when_neither_stop_nor_query_can_confirm(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.stoperr", "title": "StopErr",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running", "prior_matches": 0}):
            server.call("gemini_submit_task", {"task_id": "stoperr-1", "binding_id": bound, "message": "cancel me"})
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "helper_timeout"}), \
             mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
            stopped = server.stop_task("stoperr-1")
        self.assertEqual(stopped["status"], "conversation_not_found")
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "helper_timeout"}), \
             mock.patch.object(server, "get_result", side_effect=server.BridgeBusy("busy")):
            self.assertNotIn(server.stop_task("stoperr-1")["status"], server.TERMINAL)
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "Still recoverable"}):
            self.assertEqual(server.get_result("stoperr-1")["reply"], "Still recoverable")

    def test_late_submit_response_does_not_resurrect_cancelled_task(self):
        def late_response(*args, **kwargs):
            with server.journal() as db:
                item = server.read_task(db, "acp-late")
                item.update(status="released", code="stopped_before_binding")
                server.save(db, item)
            return {"status": "running"}

        with mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=late_response):
            result = server.submit("task", {"task_id": "acp-late", "message": "hi"}, acp_session="new")
        self.assertEqual(result["status"], "released")
        with server.read_journal() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task WHERE active=1").fetchone()[0], 0)

    def test_sync_if_changed_clears_failed_detached_task_and_resumes_normal_sync(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.detachfail",
                "title": "DetachFail", "unreadable_rows": 0,
                "messages": [{"role": "user", "text": "hi"}],
            })["binding_id"]
            stored = server.binding(db, session)
            stored["sync_cursor"] = list(stored["messages"])
            server.save_conversation(db, stored)
            server.save(db, {
                "task_id": "detach-fail-1", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.detachfail", "marker": "[Gemini Bridge detachfail]",
                "status": "running", "acp_track_detached": True, "expires_at": time.time() + 600,
            })
        with mock.patch.object(acp, "t3_status", return_value={"running": False}), \
             mock.patch.object(server, "get_result", return_value={"task_id": "detach-fail-1", "status": "task_failed"}), \
             mock.patch.object(server, "read_conversation", return_value={"status": "ready"}) as read_conv:
            outcome = acp.sync_if_changed(session)
        self.assertEqual(outcome, "idle")
        read_conv.assert_called_once()
        with server.read_journal() as db:
            self.assertNotIn("acp_track_detached", server.read_task(db, "detach-fail-1"))

    def test_native_recovery_starvation_converges_to_task_failed(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.starve1",
                "title": "Starve1", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            now = 2_400_000.0
            server.save(db, {
                "task_id": "starve-1", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.starve1", "marker": "[Gemini Bridge starve1]",
                "status": "attention_required", "code": server.NATIVE_TURN_ERROR,
                "expires_at": now + 3600,
            })
            server.save(db, {
                "task_id": "blocker-other", "mode": "task",
                "conversation_id": "sidebar.conversation.other", "marker": "[Gemini Bridge other]",
                "status": "running", "submitted_at": now - 10, "expires_at": now + 3600,
            })
            item = server.read_task(db, "starve-1")
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_APP_RESTART": "1"}):
            with mock.patch.object(time, "time", return_value=now):
                r1 = server.continue_native_turn(item, "tail", cancelled=None)
            self.assertEqual(r1["status"], "attention_required")
            with server.read_journal() as db:
                item2 = server.read_task(db, "starve-1")
            with mock.patch.object(time, "time", return_value=now + server.NATIVE_RECOVERY_STARVATION_SECONDS + 5):
                r2 = server.continue_native_turn(item2, "tail", cancelled=None)
            self.assertEqual(r2["status"], "task_failed")
            self.assertEqual(r2["code"], "native_recovery_starved")

    def test_native_recovery_not_blocked_by_other_tasks_without_app_restart_or_stale_submission_unknown(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.nostarve1",
                "title": "NoStarve1", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            now = 2_400_000.0
            server.save(db, {
                "task_id": "nostarve-1", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.nostarve1", "marker": "[Gemini Bridge nostarve1]",
                "status": "attention_required", "code": server.NATIVE_TURN_ERROR,
                "expires_at": now + 3600,
            })
            server.save(db, {
                "task_id": "ghost-unknown", "mode": "task",
                "conversation_id": "sidebar.conversation.other", "marker": "[Gemini Bridge other]",
                "status": "submission_unknown", "submitted_at": now - 60, "expires_at": now + 86400,
            })
            item = server.read_task(db, "nostarve-1")
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_ALLOW_APP_RESTART": "0"}), \
             mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "submitted"}) as mock_submit:
            res = server.continue_native_turn(item, "tail", cancelled=None)
        mock_submit.assert_called_once()
        self.assertEqual(res["status"], "running")

    def test_parameterless_sync_reattaches_to_orphaned_running_task(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.reattach1",
                "title": "Reattach1", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            server.save(db, {
                "task_id": "acp-orphan-running-1", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.reattach1", "marker": "[Gemini Bridge reattach1]",
                "status": "running", "phase": "waiting_for_input", "expires_at": time.time() + 600,
            })
        frames = []
        with mock.patch.object(server, "invoke", side_effect=[
            {"status": "running", "phase": "generating"},
            {"status": "completed", "reply": "Finished after reattach"},
        ]):
            reply = acp.Agent(frames.append).sync(session, threading.Event())
        self.assertEqual(reply, "Finished after reattach")
        with server.read_journal() as db:
            self.assertTrue(server.read_task(db, "acp-orphan-running-1").get("acp_delivered"))
            self.assertIsNone(acp.detached_task(db, session))

    def test_dispatched_sync_uses_active_cancellation_event(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.dispatched",
                "title": "Imported", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
            server.save(db, {
                "task_id": "acp-recover", "status": "running", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.dispatched", "marker": "recover", "expires_at": time.time() + 120,
            })
        frames = []
        finished = threading.Event()

        def receive(frame):
            frames.append(frame)
            if frame.get("id") == 22:
                finished.set()

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": acp.THREAD_PREFIX + session}), \
             mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "Delivered"}):
            acp.Agent(receive).dispatch({"method": "session/prompt", "id": 22, "params": {
                "sessionId": session, "prompt": [{"type": "text", "text": "/sync"}],
            }}, async_dispatch=True)
            self.assertTrue(finished.wait(4))
        self.assertEqual(frames[-1].get("result"), {"stopReason": "end_turn"}, frames)
        self.assertEqual(frames[0]["params"]["update"]["content"]["text"], "Delivered")

    def test_detached_task_discovers_orphaned_dead_pid_task_without_detached_flag(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.deadpid",
                "title": "DeadPid", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            server.save(db, {
                "task_id": "acp-live-owner", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.deadpid", "marker": "[Gemini Bridge live]",
                "status": "running", "acp_owner_pid": os.getpid(), "expires_at": time.time() + 600,
            })
            self.assertIsNone(acp.detached_task(db, session))
            server.save(db, {
                "task_id": "acp-dead-owner", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.deadpid", "marker": "[Gemini Bridge dead]",
                "status": "completed", "reply": "Done while disconnected",
                "acp_owner_pid": 99999999, "expires_at": time.time() + 600,
            })
            found = acp.detached_task(db, session)
            self.assertIsNotNone(found)
            self.assertEqual(found["task_id"], "acp-dead-owner")

    def test_wait_for_previous_turn_delivers_completed_reply_instead_of_swallowing(self):
        with server.journal() as db:
            session = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.waitdeliver",
                "title": "WaitDeliver", "unreadable_rows": 0, "messages": [],
            })["binding_id"]
            server.save(db, {
                "task_id": "acp-prev-turn", "mode": "task", "binding_id": session,
                "conversation_id": "sidebar.conversation.waitdeliver", "marker": "[Gemini Bridge prev]",
                "status": "running", "expires_at": time.time() + 600,
            })
        frames = []
        agent = acp.Agent(frames.append)
        tool = {"toolCallId": "tool-next"}
        with mock.patch.object(server, "get_result", return_value={
            "task_id": "acp-prev-turn", "status": "completed", "reply": "Previous turn answer",
        }):
            ok = agent.wait_for_previous_turn(session, tool, "acp-prev-turn", time.monotonic() + 30, threading.Event())
        self.assertTrue(ok)
        delivered_texts = [
            f["params"]["update"]["content"]["text"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertIn("Previous turn answer", delivered_texts)
        with server.read_journal() as db:
            self.assertTrue(server.read_task(db, "acp-prev-turn").get("acp_delivered"))

    def test_failed_acp_output_leaves_reply_recoverable_and_delivery_is_serialized(self):
        with server.journal() as db:
            server.save(db, {"task_id": "acp-output", "mode": "task", "binding_id": "bound",
                             "status": "completed", "reply": "Original answer"})
        def fail_text(frame):
            if frame.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk":
                raise BrokenPipeError("client left")

        prompt = [{"type": "text", "text": "/sync acp-output"}]
        acp.Agent(fail_text).prompt(1, "bound", prompt, threading.Event())
        with server.read_journal() as db:
            self.assertFalse(server.read_task(db, "acp-output").get("acp_delivered"))
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.object(acp, "wait_to_poll", return_value=True):
            agent.wait_for_previous_turn("bound", {}, "acp-output", time.monotonic() + 1, threading.Event())
        agent.prompt(2, "bound", prompt, threading.Event())
        self.assertEqual(sum(frame.get("params", {}).get("update", {}).get("content", {}).get("text")
                             == "Original answer" for frame in frames), 1)

    def test_acp_immediately_completed_previous_turn_is_delivered_before_next_submission(self):
        with server.journal() as db:
            binding = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.immediate",
                "title": "Queue", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
            server.save(db, {"task_id": "acp-first", "mode": "task", "binding_id": binding,
                             "conversation_id": "sidebar.conversation.immediate", "marker": "first",
                             "status": "running", "expires_at": time.time() + 600})
        frames = []
        def submitted(*args, **kwargs):
            self.assertTrue(any(frame.get("params", {}).get("update", {}).get("content", {}).get("text")
                                == "Previous reply" for frame in frames))
            return {"status": "completed", "reply": "Next reply"}

        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "Previous reply"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=submitted), \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            acp.Agent(frames.append).prompt(1, binding, [{"type": "text", "text": "next"}], threading.Event())
        self.assertEqual(frames[-1].get("result"), {"stopReason": "end_turn"}, frames)

    def test_doctor_separates_expired_inactive_rows_from_live_and_blocking_tasks(self):
        import doctor

        now = time.time()
        with server.journal() as db, db:
            for task_id, active, fields in [
                ("legacy", 0, {}),
                ("live-mcp", 1, {"expires_at": now + 90}),
                ("acp-bound", 0, {"binding_id": "bound"}),
                ("acp-live", 0, {"acp_owner_pid": os.getpid()}),
            ]:
                item = {"status": "running", "submitted_at": now - 600, "expires_at": now - 300, **fields}
                db.execute("INSERT INTO task VALUES (?, ?, ?)", (task_id, json.dumps(item), active))
        report = doctor.check_tasks_and_events()
        self.assertEqual([item["task_id"] for item in report["expired_tasks"]], ["legacy"])
        self.assertEqual({item["task_id"] for item in report["active_tasks"]}, {"live-mcp", "acp-bound", "acp-live"})
        self.assertEqual([item["task_id"] for item in report["orphaned_tasks"]], ["acp-bound"])
        with server.read_journal() as db:
            self.assertEqual(server.read_task(db, "legacy")["status"], "running")

    def test_task_events_records_state_transitions_and_doctor_reports_health(self):
        import doctor

        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.evt1", "title": "Events",
            "messages": [], "unreadable_rows": 0,
        }):
            bound = server.call("gemini_bind_conversation", {})["binding_id"]
        with mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running", "prior_matches": 0}):
            server.call("gemini_submit_task", {"task_id": "evt-1", "binding_id": bound, "message": "hello"})
        with mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "world"}):
            server.call("gemini_get_result", {"task_id": "evt-1"})
        with server.read_journal() as db:
            events = db.execute(
                "SELECT from_status, to_status FROM task_events WHERE task_id=? ORDER BY id",
                ("evt-1",),
            ).fetchall()
        self.assertEqual(events, [(None, "submission_unknown"), ("submission_unknown", "running"), ("running", "completed")])
        with mock.patch.object(doctor, "check_daemon_socket", return_value={"ok": True, "path": "/tmp/bridge.sock"}), \
             mock.patch.object(doctor, "check_daemon_ping", return_value={"ok": True, "status": "ready", "ax_backoff_s": 0.0}), \
             mock.patch.object(doctor, "check_gemini_process", return_value={"running": True, "pid": 42, "overloaded": False, "warnings": []}), \
             mock.patch.object(server, "invoke", side_effect=[
                 {"status": "ready"},
                 {"models": [{"id": "m1"}]},
             ]):
            report = doctor.collect_report(probe_ui=True)
        self.assertTrue(report["ok"])
        self.assertEqual(report["health"], "healthy")
        self.assertNotIn("shared_folders", report["ui_contract"])
        self.assertTrue(all(v["ok"] for v in report["ui_contract"].values()))
        self.assertGreaterEqual(len(report["tasks"]["recent_events"]), 3)

    def test_remember_conversation_matches_legacy_hex_conversation_id(self):
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": "gemini-legacy000000000000000001",
                "conversation_id": "abcd1234",
                "title": "Legacy Thread",
                "messages": [{"role": "user", "text": "old"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
            updated = server.remember_conversation(db, {
                "status": "ready",
                "conversation_id": "sidebar.conversation.c_abcd1234",
                "title": "Legacy Thread",
                "messages": [{"role": "user", "text": "old"}, {"role": "assistant", "text": "new"}],
                "unreadable_rows": 0,
            })
        self.assertEqual(updated["binding_id"], "gemini-legacy000000000000000001")
        self.assertEqual(updated["title"], "Legacy Thread")
        self.assertEqual(updated["status"], "ready")
        self.assertEqual(updated["messages"][-1]["text"], "new")
        with server.read_journal() as db:
            self.assertEqual(server.binding(db, updated["binding_id"])["conversation_id"],
                             "sidebar.conversation.c_abcd1234")

    def test_folder_error_never_drops_an_explicit_folder_or_retries_uncertain_send(self):
        with server.journal() as db:
            bound = server.remember_conversation(db, {
                "status": "ready", "conversation_id": "sidebar.conversation.specific",
                "title": "Project", "messages": [], "unreadable_rows": 0,
            })["binding_id"]
        for status in ("not_submitted", "submission_unknown"):
            with self.subTest(status=status):
                frames = []
                agent = acp.Agent(frames.append)
                with mock.patch.object(acp, "task_folders", return_value={"folder": ("/project", "Project")}), \
                     mock.patch.object(server, "call", side_effect=[
                         {"status": status, "code": "folder_menu_missing", "detail": "Missing menu"},
                         {"status": "completed", "reply": "already sent"},
                     ]) as calls, mock.patch.object(acp, "wait_to_poll", return_value=True):
                    agent.set_option(bound, "shared_folder", "folder", {})
                    agent.prompt(1, bound, [{"type": "text", "text": "hello"}], threading.Event())
                submit_calls = [call for call in calls.call_args_list if call.args[0] == "gemini_submit_task"]
                expected_count = 1 if status == "submission_unknown" else 2
                self.assertEqual(len(submit_calls), expected_count)
                self.assertIsNone(agent.active_task_ids.get(bound))

    def test_acp_prompt_does_not_retry_a_folder_menu_failure(self):
        frames = []
        agent = acp.Agent(frames.append)
        calls = []

        def fake_call(name, args, **kwargs):
            calls.append(dict(args))
            if len(calls) == 1:
                return {"status": "not_submitted", "code": "folder_menu_missing", "detail": "Gemini did not expose the shared folder menu."}
            return {"status": "completed", "reply": "Fallback succeeded"}

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-folder-fallback"}, clear=False), \
             mock.patch.object(server, "call", side_effect=fake_call):
            session = acp.t3_session_id()
            agent.prompt(1, session, [{"type": "text", "text": "hello"}], threading.Event())
        self.assertEqual(len(calls), 2)
        self.assertNotIn("shared_folder", calls[0])
        self.assertNotIn("shared_folder", calls[1])
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_submission_unknown_with_send_pressed_and_focus_contention_does_not_false_fail(self):
        with mock.patch.object(server, "invoke", return_value={
            "status": "ready", "conversation_id": "sidebar.conversation.other", "title": "Other Active",
            "messages": [{"role": "user", "text": "older"}], "unreadable_rows": 0,
        }):
            bound_other = server.call("gemini_bind_conversation", {})["binding_id"]
        now = 2_500_000.0
        # 1. Start another active bound task that contests Gemini.app window focus
        with mock.patch.object(time, "time", return_value=now), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={"status": "running"}):
            other = server.call("gemini_submit_task", {"task_id": "other-active", "binding_id": bound_other, "message": "busy task", "timeout_seconds": 1800})
        self.assertEqual(other["status"], "running")

        # 2. Submit an unbound task where Send WAS pressed, then post-send capture timed out
        with mock.patch.object(time, "time", return_value=now + 1), \
             mock.patch.object(server, "invoke_with_foreground_recovery", return_value={
                 "status": "helper_timeout",
                 "may_have_submitted": True,
                 "submission_timings_ms": {"press": 6506, "composer": 1549},
             }):
            submitted = server.call("gemini_submit_task", {"task_id": "pressed-subunk", "shared_folder": "current", "message": "deep prompt", "timeout_seconds": 1800})
        self.assertEqual(submitted["status"], "submission_unknown")

        # 3. While other-active is running (focus_contested=True), even polls past 300s must NOT kill pressed-subunk
        for offset in (30, 60, 120, 200, 350, 400):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
                obs = server.call("gemini_get_result", {"task_id": "pressed-subunk"})
            self.assertEqual(obs["status"], "submission_unknown")

        # 4. Finish other-active so focus contention clears
        with mock.patch.object(time, "time", return_value=now + 410), \
             mock.patch.object(server, "invoke", return_value={"status": "completed", "reply": "done"}):
            done_other = server.call("gemini_get_result", {"task_id": "other-active"})
        self.assertEqual(done_other["status"], "completed")

        # 5. Rapid 2s polls must be rate-limited (only 1 check counted per 25s)
        for offset in (420, 422, 424, 426, 428, 430):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
                obs = server.call("gemini_get_result", {"task_id": "pressed-subunk"})
            self.assertEqual(obs["status"], "submission_unknown")

        # 6. Spaced checks past 300s (from first uncontested missing at +420 -> +750) converge honestly to task_failed/submission_unconfirmed
        for offset in (450, 480, 510, 540, 725):
            with mock.patch.object(time, "time", return_value=now + offset), \
                 mock.patch.object(server, "invoke", return_value={"status": "conversation_not_found"}):
                final = server.call("gemini_get_result", {"task_id": "pressed-subunk"})
        self.assertEqual(final["status"], "task_failed")
        self.assertEqual(final["code"], "submission_unconfirmed")

    def test_acp_stale_model_gracefully_falls_back_to_default(self):
        frames = []
        agent = acp.Agent(frames.append)
        calls = []

        def fake_call(name, args, **kwargs):
            calls.append(dict(args))
            return {"status": "completed", "reply": "Default model succeeded"}

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-stale-model"}, clear=False), \
             mock.patch.object(agent, "selection", return_value=("deprecated-model-x", "default")), \
             mock.patch.object(acp, "task_models", return_value={"thinking": {"label": "Thinking"}}), \
             mock.patch.object(server, "default_shared_folder", return_value="/Users/dee"), \
             mock.patch.object(server, "read_shared_folders", return_value=[]), \
             mock.patch.object(server, "call", side_effect=fake_call):
            session = acp.t3_session_id()
            agent.prompt(1, session, [{"type": "text", "text": "hello"}], threading.Event())
        self.assertEqual(len(calls), 1)
        self.assertNotIn("model", calls[0])
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_acp_handoff_uses_git_info_exclude_without_touching_gitignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".git" / "info").mkdir(parents=True)
            gitignore = repo / ".gitignore"
            gitignore.write_text("*.pyc\n", encoding="utf-8")
            staging = Path(tmp) / "staging"
            pack = acp.handoff_pack_path(staging, cwd=str(repo), path_folder=tmp, task_id="acp-test-123")
            self.assertEqual(pack, repo.resolve() / ".gemini-handoff" / "acp-test-123" / "t3-code-handoff.md")
            exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn(".gemini-handoff/", exclude_text)
            # Idempotent second call must not duplicate entry or touch .gitignore
            acp.handoff_pack_path(staging, cwd=str(repo), path_folder=tmp, task_id="acp-test-456")
            self.assertEqual((repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").count(".gemini-handoff/"), 1)
            self.assertEqual(gitignore.read_text(encoding="utf-8"), "*.pyc\n")
            # Outside shared folder falls back to staging
            fallback = acp.handoff_pack_path(staging, cwd=str(repo), path_folder="/nonexistent/shared", task_id="acp-test-789")
            self.assertEqual(fallback, staging / "t3-code-handoff.md")
            # Git worktree must write exclude into commondir, not per-worktree gitdir
            worktree_gitdir = repo / ".git" / "worktrees" / "wt1"
            worktree_gitdir.mkdir(parents=True)
            (worktree_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            wt_dir = Path(tmp) / "wt1"
            wt_dir.mkdir()
            (wt_dir / ".git").write_text(f"gitdir: {worktree_gitdir}\n", encoding="utf-8")
            (repo / ".git" / "info" / "exclude").write_text("", encoding="utf-8")
            wt_pack = acp.handoff_pack_path(staging, cwd=str(wt_dir), path_folder=tmp, task_id="acp-wt-1")
            self.assertEqual(wt_pack, wt_dir.resolve() / ".gemini-handoff" / "acp-wt-1" / "t3-code-handoff.md")
            self.assertIn(".gemini-handoff/", (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
            self.assertFalse((worktree_gitdir / "info" / "exclude").exists())

    def test_benchmark_separates_ipc_from_ui_failures_without_fallback(self):
        import doctor

        replies = [{"status": "ready"}, {"status": "app_unresponsive"}, {"status": "ready"}, None]
        with mock.patch.object(server, "invoke_daemon", side_effect=replies) as invoke, \
             mock.patch.object(doctor.time, "sleep"), \
             mock.patch.object(doctor.time, "monotonic", side_effect=[0, .001, 1, 1.5, 2, 2.003, 3, 3.005]), \
             mock.patch.object(server, "invoke", side_effect=AssertionError("No UI helper fallback")):
            result = doctor.benchmark(2)
        self.assertEqual(invoke.call_args_list, [mock.call("ping", 3), mock.call("health", 3)] * 2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["ping"]["ready_p50_ms"], 2)
        self.assertEqual(result["ping"]["ready_p95_ms"], 3)
        self.assertIsNone(result["health"]["ready_p50_ms"])
        self.assertEqual(result["health"]["statuses"], {"app_unresponsive": 1, "daemon_unavailable": 1})
        with self.assertRaises(ValueError):
            doctor.benchmark(0)

    def test_doctor_reads_ui_diagnostics_log(self):
        import doctor
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "ui-diag.log"
            log_file.write_text(
                json.dumps({"ts": "2026-12-12T15:00:00Z", "action": "submit", "code": "folder_menu_missing", "elements": [{"role": "AXButton", "title": "文件夹"}]}) + "\n",
                encoding="utf-8",
            )
            entries = doctor.check_ui_diagnostics(limit=5, log_path=log_file)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["code"], "folder_menu_missing")
            self.assertEqual(entries[0]["elements"][0]["title"], "文件夹")

    def test_doctor_checks_gemini_process_overload(self):
        import doctor

        self.assertEqual(doctor.parse_etime_hours("01-16:30:00"), 40.5)
        self.assertEqual(doctor.parse_etime_hours("02:15:00"), 2.2)
        self.assertEqual(doctor.parse_etime_hours("30:00"), 0.5)
        overloaded = doctor.check_gemini_process(
            "86673 105.4 1331200 01-16:16:02 /Applications/Gemini.app/Contents/MacOS/Gemini\n"
        )
        self.assertTrue(overloaded["running"])
        self.assertTrue(overloaded["overloaded"])
        self.assertEqual(overloaded["pid"], 86673)
        self.assertEqual(overloaded["warnings"], ["high_cpu", "high_memory", "long_uptime"])

        healthy = doctor.check_gemini_process(
            "12345 3.2 262144 01:30:00 /Applications/Gemini.app/Contents/MacOS/Gemini\n"
        )
        self.assertTrue(healthy["running"])
        self.assertFalse(healthy["overloaded"])
        self.assertEqual(healthy["warnings"], [])

        missing = doctor.check_gemini_process("100 0.1 1024 00:05:00 /usr/sbin/syslogd\n")
        self.assertFalse(missing["running"])
        self.assertFalse(missing["overloaded"])

        maclator = doctor.check_gemini_process(
            "32650 100.0 1647488 41:12 /Users/layuncheng/bin/maclator --sysroot /Users/layuncheng/maclator-sysroot/24G90__Mac14,2 --gpu /Users/layuncheng/maclator-test/Gemini.app/Contents/MacOS/Gemini\n"
        )
        self.assertTrue(maclator["running"])
        self.assertTrue(maclator["overloaded"])
        self.assertEqual(maclator["launcher"], "maclator")
        self.assertEqual(maclator["pid"], 32650)
        # 1609 MB is normal baseline under maclator (warn>=2400, overloaded>=2800), only high_cpu triggers here
        self.assertEqual(maclator["warnings"], ["high_cpu"])

        maclator_baseline = doctor.check_gemini_process(
            "32650 5.0 1647488 41:12 /Users/layuncheng/bin/maclator --sysroot /Users/layuncheng/maclator-sysroot/24G90__Mac14,2 --gpu /Users/layuncheng/maclator-test/Gemini.app/Contents/MacOS/Gemini\n"
        )
        self.assertFalse(maclator_baseline["overloaded"])
        self.assertEqual(maclator_baseline["warnings"], [])

        maclator_bloated = doctor.check_gemini_process(
            "32650 5.0 2969600 02:30:00 /Users/layuncheng/bin/maclator --sysroot /Users/layuncheng/maclator-sysroot/24G90__Mac14,2 --gpu /Users/layuncheng/maclator-test/Gemini.app/Contents/MacOS/Gemini\n"
        )
        self.assertTrue(maclator_bloated["overloaded"])
        self.assertEqual(maclator_bloated["warnings"], ["high_memory"])

    def test_gemini_watchdog_policy(self):
        import gemini_watchdog as wd

        healthy = {"running": True, "pid": 100, "cpu_percent": 5.0, "rss_mb": 400.0, "uptime_hours": 2.0, "overloaded": False}
        aged = {"running": True, "pid": 100, "cpu_percent": 10.0, "rss_mb": 600.0, "uptime_hours": 19.0, "overloaded": False}
        bloated = {"running": True, "pid": 100, "cpu_percent": 10.0, "rss_mb": 1300.0, "uptime_hours": 5.0, "overloaded": False}
        wedged = {"running": True, "pid": 100, "cpu_percent": 98.0, "rss_mb": 900.0, "uptime_hours": 3.0, "overloaded": True}
        idle_ping = {"ui_busy": False, "queued": 0, "ax_consecutive_timeouts": 0}
        wedged_ping = {"ui_busy": False, "queued": 0, "ax_consecutive_timeouts": 3}

        res = wd.evaluate_watchdog(healthy, idle_ping, 0, False, None, {}, 10000)
        self.assertEqual(res["action"], "noop")
        self.assertEqual(res["reason"], "healthy")

        # Aged but bridge busy -> defer
        res = wd.evaluate_watchdog(aged, idle_ping, 1, False, None, {}, 10000)
        self.assertEqual(res["action"], "defer")
        self.assertEqual(res["reason"], "bridge_busy")

        # Aged and user active in frontmost Gemini -> defer
        res = wd.evaluate_watchdog(aged, idle_ping, 0, True, 30.0, {}, 10000)
        self.assertEqual(res["action"], "defer")
        self.assertEqual(res["reason"], "user_active_in_gemini")

        # Aged and idle -> restart (idle_rotation_uptime)
        res = wd.evaluate_watchdog(aged, idle_ping, 0, False, None, {}, 10000)
        self.assertEqual(res["action"], "restart")
        self.assertEqual(res["reason"], "idle_rotation_uptime")

        # Within cooldown -> noop
        res2 = wd.evaluate_watchdog(bloated, idle_ping, 0, False, None, res["state"], 10500)
        self.assertEqual(res2["action"], "noop")
        self.assertEqual(res2["reason"], "cooldown")

        # Bloated after cooldown -> restart (idle_rotation_memory)
        res3 = wd.evaluate_watchdog(bloated, idle_ping, 0, True, 240.0, res["state"], 12000)
        self.assertEqual(res3["action"], "restart")
        self.assertEqual(res3["reason"], "idle_rotation_memory")

        # Emergency freeze requires 2 consecutive wedged ticks
        f1 = wd.evaluate_watchdog(wedged, wedged_ping, 2, True, 5.0, {}, 20000)
        self.assertEqual(f1["action"], "noop")
        self.assertEqual(f1["state"]["consecutive_freeze"], 1)
        f2 = wd.evaluate_watchdog(wedged, wedged_ping, 2, True, 5.0, f1["state"], 20060)
        self.assertEqual(f2["action"], "restart")
        self.assertEqual(f2["reason"], "emergency_freeze")
        self.assertEqual(f2["state"]["consecutive_freeze"], 0)

        # Preventive FD leak rotation when idle (open_fds >= 2000)
        busy_ping = {"ui_busy": True, "queued": 2, "ax_consecutive_timeouts": 0}
        fd_defer = wd.evaluate_watchdog(healthy, busy_ping, 3, False, None, {}, 30000, open_fds=2200)
        self.assertEqual(fd_defer["action"], "defer")
        self.assertEqual(fd_defer["reason"], "bridge_busy")
        fd_idle = wd.evaluate_watchdog(healthy, idle_ping, 0, False, None, {}, 30000, open_fds=2200)
        self.assertEqual(fd_idle["action"], "restart")
        self.assertEqual(fd_idle["reason"], "idle_rotation_fd_leak")

        # Emergency FD exhaustion / EMFILE bypasses bridge_busy after 2 consecutive ticks
        e1 = wd.evaluate_watchdog(wedged, busy_ping, 3, False, None, {}, 40000, open_fds=4200, emfile_errors=5)
        self.assertEqual(e1["action"], "defer")
        self.assertEqual(e1["state"]["consecutive_fd_critical"], 1)
        e2 = wd.evaluate_watchdog(wedged, busy_ping, 3, False, None, e1["state"], 40060, open_fds=4300, emfile_errors=0)
        self.assertEqual(e2["action"], "restart")
        self.assertEqual(e2["reason"], "emergency_fd_exhaustion")
        self.assertEqual(e2["state"]["consecutive_fd_critical"], 0)

        # Sustained app_unresponsive from BridgeDaemon health probe bypasses bridge_busy after 3 ticks
        unresp_health = {"status": "app_unresponsive"}
        u1 = wd.evaluate_watchdog(wedged, busy_ping, 3, False, None, {}, 50000, daemon_health=unresp_health)
        self.assertEqual(u1["state"]["consecutive_unresponsive"], 1)
        u2 = wd.evaluate_watchdog(wedged, busy_ping, 3, False, None, u1["state"], 50060, daemon_health=unresp_health)
        self.assertEqual(u2["state"]["consecutive_unresponsive"], 2)
        u3 = wd.evaluate_watchdog(wedged, busy_ping, 3, False, None, u2["state"], 50120, daemon_health=unresp_health)
        self.assertEqual(u3["action"], "restart")
        self.assertEqual(u3["reason"], "emergency_unresponsive")
        self.assertEqual(u3["state"]["consecutive_unresponsive"], 0)

    def test_cached_previous_prompt_normalizes_newlines_and_skips_identical_prompt(self):
        snapshot = {
            "status": "ready",
            "conversation_id": "sidebar.conversation.example",
            "title": "Task",
            "unreadable_rows": 0,
            "messages": [
                {"role": "user", "text": "[本机工具] 第一行\n[Bridge file access] 第二行\n上一轮问题"},
                {"role": "assistant", "text": "上一轮回复"},
            ],
        }
        with mock.patch.object(server, "invoke", return_value=snapshot):
            binding_id = server.bind_conversation()["binding_id"]

        # Distinct multi-line follow-up: previousPromptText must collapse newlines to single spaces
        with server.journal() as db, db:
            item1, req = server.prepare_submission(
                db, "task",
                {"task_id": "acp-norm-1", "binding_id": binding_id, "message": "[本机工具] 第一行\n下一轮问题"},
                handoff_items=(),
            )
            item1["status"] = "released"
            server.save(db, item1)
        self.assertEqual(req["previousPromptText"], "[本机工具] 第一行 [Bridge file access] 第二行 上一轮问题")
        self.assertNotIn("\n", req["previousPromptText"])

        # Identical consecutive prompt: must NOT pass previousPromptText so AX scan captures ID/priorMatches
        with server.journal() as db, db:
            _, req_dup = server.prepare_submission(
                db, "task",
                {"task_id": "acp-norm-2", "binding_id": binding_id,
                 "message": "[本机工具] 第一行\n[Bridge file access] 第二行\n上一轮问题"},
                handoff_items=(),
            )
        self.assertIsNotNone(req_dup)
        self.assertNotIn("previousPromptText", req_dup)

        # Stored task with legacy multi-line previous_prompt_text is normalized on read
        item = {"previous_prompt_text": "line1\n  line2\r\nline3"}
        server.normalize_task_anchor(item)
        self.assertEqual(item["previous_prompt_text"], "line1 line2 line3")

    def test_read_journal_handles_cleanly_closed_wal_without_shm_and_blocks_writes(self):
        with server.journal() as db, db:
            db.execute(
                "INSERT INTO task(id, item, active) VALUES (?, ?, 0)",
                ("t-wal-clean", json.dumps({"task_id": "t-wal-clean", "status": "completed"})),
            )
        # Simulate non-Apple SQLite clean WAL close that unlinks -wal and -shm
        for suffix in ("tasks.sqlite3-wal", "tasks.sqlite3-shm"):
            sidecar = server.SUPPORT / suffix
            if sidecar.exists():
                sidecar.unlink()
        with server.read_journal() as db:
            self.assertIsNotNone(db)
            rows = db.execute("SELECT id FROM task WHERE id=?", ("t-wal-clean",)).fetchall()
            self.assertEqual(rows, [("t-wal-clean",)])
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM task WHERE id=?", ("t-wal-clean",))

    def test_image_attachments_upload_natively_while_non_images_use_terminal_read_file(self):
        img_a = self.work_dir / "proto-1.png"
        img_b = self.work_dir / "proto-2.WEBP"
        doc = self.work_dir / "notes.md"
        img_a.write_bytes(b"\x89PNG\r\n\x1a\n")
        img_b.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        doc.write_text("# Notes\n", encoding="utf-8")

        # 1) Direct server submit: images go in request["files"], non-images go in terminal.read_file
        with mock.patch.object(
            server,
            "invoke_with_foreground_recovery",
            return_value={"status": "completed", "reply": "ok"},
        ) as mocked:
            result = server.call(
                "gemini_submit_task",
                {
                    "task_id": "native-img-split",
                    "message": "inspect prototype components",
                    "files": [str(img_a), str(doc), str(img_b)],
                },
            )
        self.assertEqual(result["status"], "completed")
        sent = mocked.call_args.kwargs
        self.assertEqual(sent["files"], [str(img_a.resolve()), str(img_b.resolve())])
        self.assertIn("terminal.read_file", sent["message"])
        self.assertIn(str(doc.resolve()), sent["message"])
        self.assertNotIn(str(img_a.resolve()), sent["message"])
        self.assertNotIn(str(img_b.resolve()), sent["message"])

        # 2) Image-only ACP turn: images upload natively via request["files"] and are NOT sent to terminal.read_file
        frames = []
        captured = {}

        def fake_submit(*_args, **request):
            captured.update(request)
            return {"status": "completed", "reply": "seen"}

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "img-proto"}), \
             mock.patch.object(server, "invoke_with_foreground_recovery", side_effect=fake_submit):
            agent = acp.Agent(frames.append)
            session = acp.t3_session_id()
            agent.working_directories[session] = str(self.work_dir)
            agent.prompt(
                2,
                session,
                [
                    {"type": "text", "text": "原型中的这两个组件 我怎么看不到"},
                    {"type": "resource", "resource": {"name": "proto-1.png", "blob": "iVBORw=="}},
                ],
                threading.Event(),
            )
        self.assertEqual(len(captured.get("files") or []), 1)
        self.assertTrue(captured["files"][0].endswith("proto-1.png"))
        self.assertNotIn("terminal.read_file", captured["message"])


if __name__ == "__main__":
    unittest.main()
