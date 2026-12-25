#!/usr/bin/env python3
"""Unit tests for Phase 3 & Phase 4 self-healing:
- Phase 3A: submission_unknown auto-confirm polling & diagnostic logging
- Phase 3B: conversation_deleted_or_missing auto-rebind with context handoff
- Phase 3C: acp_pool silent failover on pre-submit node error / early worker disconnect
- Phase 4A: minimal user-facing error whitelist & 6-field diagnostic sink
- Phase 4B: doctor.py self-healing summary & screen_locked/watchdog_restarting classification
"""

import json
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
import acp_errors  # noqa: E402
import acp_pool  # noqa: E402
import bridge_gate  # noqa: E402
import doctor  # noqa: E402
import server  # noqa: E402


class Phase3And4SelfHealingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self.diag_log = Path(self.tmp.name) / "diagnostics.jsonl"
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        self._orig_diag_env = os.environ.get("GEMINI_BRIDGE_DIAG_LOG")
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        os.environ["GEMINI_BRIDGE_DIAG_LOG"] = str(self.diag_log)
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        if self._orig_diag_env is None:
            os.environ.pop("GEMINI_BRIDGE_DIAG_LOG", None)
        else:
            os.environ["GEMINI_BRIDGE_DIAG_LOG"] = self._orig_diag_env
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def test_phase4_error_whitelist_and_6field_diagnostic_sink(self):
        # Hard blocker surfaces crisp actionable message and records 6-field diagnostic
        msg = acp_errors.format_user_error(
            "Mac screen is locked. Unlock the Mac and retry.",
            task_id="acp-t1",
            log_path=self.diag_log,
        )
        self.assertIn("锁屏", msg)

        # Internal AX / helper jargon is suppressed to clean user message
        noise_msg = acp_errors.format_user_error(
            "Gemini returned AX error -25204. helper_exited_without_response",
            code="helper_exited_without_response",
            task_id="acp-t2",
            log_path=self.diag_log,
        )
        self.assertEqual(noise_msg, acp_errors.GENERIC_TRANSIENT_USER_MESSAGE)
        self.assertNotIn("-25204", noise_msg)
        self.assertNotIn("helper_exited_without_response", noise_msg)

        # Verify 6 canonical fields in JSONL sink
        entries = acp_errors.read_recent_diagnostics(limit=10, log_path=self.diag_log)
        self.assertEqual(len(entries), 2)
        for entry in entries:
            for field in ("ts", "task_id", "host_node", "phase", "code", "recovery_action"):
                self.assertIn(field, entry)
                self.assertIsInstance(entry[field], str)
                self.assertTrue(entry[field])
        self.assertEqual(entries[0]["code"], "screen_locked")
        self.assertEqual(entries[0]["recovery_action"], "surface_hard_blocker")
        self.assertEqual(entries[1]["code"], "helper_exited_without_response")
        self.assertEqual(entries[1]["recovery_action"], "suppress_internal_noise")

        # Generic mentions of "quota" or "sign in" should not falsely trigger hard blockers
        self.assertIsNone(acp_errors.detect_hard_blocker("Tool output mentioned quota field in JSON"))
        self.assertIsNone(acp_errors.detect_hard_blocker("User asked about sign in page CSS"))
        self.assertEqual(acp_errors.detect_hard_blocker("API quota exceeded for this account"), "quota_exhausted")
        self.assertEqual(acp_errors.detect_hard_blocker("Please sign in to Gemini Desktop"), "login_required")

    def test_phase3_conversation_deleted_or_missing_auto_rebinds_with_handoff(self):
        old_binding = "gemini-aaaaaaaaaaaaaaaaaaaaaaaa"
        new_binding = "gemini-bbbbbbbbbbbbbbbbbbbbbbbb"
        now = time.time()
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": old_binding,
                "conversation_id": "sidebar.conversation.c_old",
                "title": "Deleted Chat",
                "messages": [
                    {"role": "user", "text": "Earlier user context"},
                    {"role": "assistant", "text": "Earlier assistant answer"},
                ],
                "unreadable_rows": 0,
                "updated_at": now,
            })

        submit_calls = []

        def fake_call(name, args, **_kwargs):
            self.assertEqual(name, "gemini_submit_task")
            submit_calls.append(dict(args))
            if len(submit_calls) == 1:
                return {
                    "status": "not_submitted",
                    "code": "conversation_deleted_or_missing",
                    "may_have_submitted": False,
                    "detail": "Conversation was deleted in Gemini Desktop.",
                }
            with server.journal() as db:
                server.save_conversation(db, {
                    "binding_id": new_binding,
                    "conversation_id": "sidebar.conversation.c_new",
                    "title": "Fresh Chat",
                    "messages": [
                        {"role": "user", "text": args["message"]},
                        {"role": "assistant", "text": "Recovered in fresh conversation!"},
                    ],
                    "unreadable_rows": 0,
                    "updated_at": time.time(),
                })
            return {
                "status": "completed",
                "task_id": args["task_id"],
                "binding_id": new_binding,
                "reply": "Recovered in fresh conversation!",
            }

        frames = []
        agent = acp.Agent(frames.append)
        cancelled = threading.Event()

        with mock.patch.object(agent, "preflight_reconcile", return_value=True), \
             mock.patch.object(server, "call", side_effect=fake_call):
            outcome, final_binding, raw_reply = agent._execute_prompt_turn(
                old_binding,
                [{"type": "text", "text": "Continue work"}],
                "Continue work",
                "",
                old_binding,
                None,
                "",
                cancelled,
            )

        self.assertEqual(outcome, "completed")
        # In-place rehome preserves the stable binding_id while repointing it to the fresh conversation
        self.assertEqual(final_binding, old_binding)
        self.assertEqual(raw_reply, "Recovered in fresh conversation!")
        self.assertEqual(len(submit_calls), 2)
        self.assertEqual(submit_calls[0].get("binding_id"), old_binding)
        self.assertNotIn("binding_id", submit_calls[1])
        self.assertIn("Earlier user context", submit_calls[1]["message"])
        self.assertIn("Continue work", submit_calls[1]["message"])

        with server.read_journal() as db:
            rehomed = server.binding(db, old_binding)
            self.assertEqual(rehomed["conversation_id"], "sidebar.conversation.c_new")
            self.assertEqual(rehomed["title"], "Fresh Chat")
            with self.assertRaises(ValueError):
                server.binding(db, new_binding)

        entries = acp_errors.read_recent_diagnostics(limit=10, log_path=self.diag_log)
        self.assertTrue(any(e["recovery_action"] == "auto_rebind_new_conversation" for e in entries))

    def test_phase3_submission_unknown_auto_confirm_uses_force_lookup_and_logs(self):
        binding = "gemini-cccccccccccccccccccccccc"
        now = time.time()
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_subunk",
                "title": "SubUnk Chat",
                "messages": [],
                "unreadable_rows": 0,
                "updated_at": now,
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        def fake_call(name, args, **_kwargs):
            return {"status": "submission_unknown", "task_id": args["task_id"], "binding_id": binding}

        seen_force_flags = []
        poll_results = [
            {"status": "submission_unknown", "binding_id": binding},
            {"status": "submission_unknown", "binding_id": binding},
            {"status": "completed", "binding_id": binding, "reply": "Confirmed!"},
        ]

        def fake_get_result(task_id, **kwargs):
            seen_force_flags.append(bool(kwargs.get("force_lookup")))
            return dict(poll_results.pop(0), task_id=task_id)

        frames = []
        agent = acp.Agent(frames.append)
        cancelled = threading.Event()
        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(agent, "preflight_reconcile", return_value=True), \
             mock.patch.object(server, "call", side_effect=fake_call), \
             mock.patch.object(server, "get_result", side_effect=fake_get_result):
            outcome, _, raw_reply = agent._execute_prompt_turn(
                binding,
                [{"type": "text", "text": "Hello"}],
                "Hello",
                "",
                binding,
                None,
                "",
                cancelled,
            )

        self.assertEqual(outcome, "completed")
        self.assertEqual(raw_reply, "Confirmed!")
        # 3rd poll (after 2 submission_unknown checks) must pass force_lookup=True
        self.assertEqual(seen_force_flags, [False, False, True])
        entries = acp_errors.read_recent_diagnostics(limit=10, log_path=self.diag_log)
        actions = [e["recovery_action"] for e in entries]
        self.assertIn("auto_confirm_poll", actions)
        self.assertIn("confirmed_delivered", actions)

    def test_phase3_acp_pool_silent_failover_on_pre_submit_node_error(self):
        cfg = acp_pool.PoolConfig(
            nodes=[
                acp_pool.NodeConfig(id="win-mac", hosts=["win-mac"]),
                acp_pool.NodeConfig(id="lamac", hosts=["lamac"]),
            ],
            state_db=Path(self.tmp.name) / "pool.sqlite3",
            allow_failover=True,
            sync_on_complete=False,
        )
        sent_to_lamac = []
        done_evt = threading.Event()

        class FakeWorker:
            def __init__(self, nid):
                self.nid = nid
                self.alive = True

            def ensure_started(self, _init):
                pass

            def send(self, payload, **_kw):
                sent_to_lamac.append((self.nid, payload))
                done_evt.set()

        def fake_probe(node, **_kw):
            if node.id == "win-mac":
                return {"node_id": "win-mac", "reachable": True, "ready": False, "block_reason": "screen_locked"}
            return {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "native"}

        router = acp_pool.ACPPoolRouter(cfg, probe_fn=fake_probe)
        router.workers["lamac"] = FakeWorker("lamac")

        session_id = "gemini-acp-session-1234"
        req = {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
        }
        router.inflight_prompts[42] = ("win-mac", session_id, None)
        router.inflight_failover_meta[42] = {
            "request": req,
            "session_id": session_id,
            "node_id": "win-mac",
            "binding_id": None,
            "tried_nodes": ["win-mac"],
            "submitted_progress": False,
        }

        emitted = []
        with mock.patch.object(acp_pool, "_send_json", side_effect=emitted.append), \
             mock.patch.object(acp_pool.remote_acp, "expose_t3_mcp", side_effect=lambda r: r), \
             mock.patch.object(acp_pool.remote_acp, "rewrite_prompt_parts", side_effect=lambda p, _s: p):
            router._handle_worker_message(
                "win-mac",
                {"jsonrpc": "2.0", "id": 42, "error": {"code": -32000, "message": "Mac 当前处于锁屏状态，请解锁屏幕后重试。"}},
            )
            self.assertTrue(done_evt.wait(timeout=3.0))

        # Error from win-mac MUST NOT have been forwarded to client
        self.assertEqual(emitted, [])
        # Request MUST have been silently rerouted to lamac
        self.assertEqual(len(sent_to_lamac), 1)
        self.assertEqual(sent_to_lamac[0][0], "lamac")
        self.assertEqual(sent_to_lamac[0][1]["id"], 42)
        self.assertIn("win-mac", router._degraded_until)

    def test_phase3_acp_pool_does_not_failover_after_submitted_progress(self):
        self.assertTrue(acp_pool.is_silent_failover_error("Mac 当前处于锁屏状态"))
        self.assertTrue(acp_pool.is_silent_failover_error("watchdog_restarting"))
        self.assertFalse(acp_pool.is_silent_failover_error("Gemini may have received the message."))
        self.assertFalse(acp_pool.is_silent_failover_error("submission_unconfirmed"))
        self.assertTrue(acp_pool.is_silent_failover_error("Clear the existing draft in Gemini composer before sending a Bridge task."))
        self.assertTrue(acp_pool.is_silent_failover_error("draft_present"))
        self.assertTrue(acp_pool.is_silent_failover_error(acp_errors.localize_error_zh("Clear the existing draft in Gemini composer before sending a Bridge task.")))
        self.assertTrue(acp._is_non_retryable_user_draft({"code": "draft_present", "detail": "Clear the existing draft in Gemini composer before sending a Bridge task."}))
        self.assertFalse(acp._is_non_retryable_user_draft({"code": "draft_present", "detail": "Could not clear the existing draft in Gemini composer."}))

    def test_phase4_doctor_self_healing_summary_and_classification(self):
        acp_errors.record_diagnostic(
            task_id="acp-d1",
            phase="submit",
            code="window_unavailable",
            recovery_action="transient_retry_1",
            log_path=self.diag_log,
        )
        with mock.patch.object(bridge_gate, "is_screen_locked", return_value=True), \
             mock.patch.object(bridge_gate, "read_watchdog_restarting", return_value={"phase": "restarting"}):
            summary = doctor.check_self_healing_summary(log_path=self.diag_log)
        self.assertTrue(summary["screen_locked"])
        self.assertIsNotNone(summary["watchdog_restarting"])
        self.assertEqual(summary["diagnostics_count"], 1)
        self.assertEqual(summary["by_code"], {"window_unavailable": 1})

        health, reasons = doctor.classify_health({
            "daemon": {"ok": True},
            "gemini_process": {"running": True, "overloaded": False, "warnings": []},
            "tasks": {"orphaned_tasks": []},
            "daemon_ping": {"ax_backoff_s": 0.0},
            "local_tools": {"ok": True},
            "self_healing": summary,
        })
        self.assertEqual(health, "degraded")
        self.assertIn("screen_locked", reasons)
        self.assertIn("watchdog_restarting", reasons)


if __name__ == "__main__":
    unittest.main()
