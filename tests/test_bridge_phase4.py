#!/usr/bin/env python3
"""Phase 4 tests: T3 Code interrupt-restart steer (zero preamble bloat), no ACP-side queue, _session/steer, and --verify gate."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

BRIDGE_DIR = Path.home() / "Library/Application Support/Gemini Desktop Bridge"
sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_context  # noqa: E402
import acp_goal  # noqa: E402
import server  # noqa: E402


class Phase4SteerAndVerifyTests(unittest.TestCase):
    def _make_agent(self, tmpdir: Path):
        outputs: list[dict] = []
        out_lock = threading.Lock()
        ev_map: dict[object, threading.Event] = {}

        def capture(msg: dict):
            with out_lock:
                outputs.append(msg)
                rid = msg.get("id")
                if rid in ev_map:
                    ev_map[rid].set()

        agent = acp.Agent(write=capture)
        agent.goal_store = acp_goal.GoalStore(support_dir=tmpdir)
        return agent, outputs, out_lock, ev_map

    def test_no_acp_side_queue_busy_returns_error(self):
        """ACP should NOT queue normal prompts (T3 Code / clients own queueing)."""
        with tempfile.TemporaryDirectory(prefix="bridge-p4-noqueue-") as td:
            agent, outputs, out_lock, ev_map = self._make_agent(Path(td))
            ev_map[1] = threading.Event()
            ev_map[2] = threading.Event()
            first_started = threading.Event()
            release_first = threading.Event()

            def fake_prompt(req_id, session, parts, cancelled, *, steer_hint=False, keep_session_hint=False):
                first_started.set()
                release_first.wait(timeout=5)
                agent.result(req_id, {"stopReason": "end_turn"})

            agent.prompt = fake_prompt
            sess = "gemini-p4-noqueue-test"
            agent.dispatch({"jsonrpc": "2.0", "id": 1, "method": "session/prompt", "params": {"sessionId": sess, "prompt": [{"type": "text", "text": "first"}]}})
            self.assertTrue(first_started.wait(timeout=3))

            # Second prompt while first is active and NOT cancelled -> standard busy error
            agent.dispatch({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {"sessionId": sess, "prompt": [{"type": "text", "text": "second"}]}})
            self.assertTrue(ev_map[2].wait(timeout=3))
            with out_lock:
                err2 = next(m for m in outputs if m.get("id") == 2)
            self.assertIn("error", err2)
            self.assertEqual(err2["error"]["code"], -32000)

            release_first.set()
            self.assertTrue(ev_map[1].wait(timeout=3))
            time.sleep(0.05)
            self.assertTrue(agent.is_idle())

    def test_t3_interrupt_restart_steer_sends_minimal_prompt_without_preamble(self):
        """When T3 Code steers (session/cancel -> immediate session/prompt), ACP strips preamble & bridge headers."""
        with tempfile.TemporaryDirectory(prefix="bridge-p4-t3steer-") as td:
            td_path = Path(td)
            agent, outputs, out_lock, ev_map = self._make_agent(td_path)
            ev_map[10] = threading.Event()
            ev_map[11] = threading.Event()
            ev_map[12] = threading.Event()

            submitted_messages: list[str] = []
            turn1_submitted = threading.Event()

            old_support = server.SUPPORT
            old_call = server.call
            old_stop = server.stop_task
            old_session_binding = acp.session_binding
            old_remember = acp.remember_t3_thread
            old_preflight = agent.preflight_reconcile
            server.SUPPORT = td_path
            try:
                sess = "gemini-binding-steer1234567890"
                with server.journal(wait_seconds=2) as db:
                    server.save_conversation(db, {
                        "binding_id": sess,
                        "conversation_id": "conv-steer-test",
                        "title": "Steer Test",
                        "messages": [],
                        "sync_cursor": [],
                        "updated_at": time.time(),
                    })
                agent.working_directories[sess] = str(td_path)
                acp.session_binding = lambda s: sess
                acp.remember_t3_thread = lambda *a, **k: None
                agent.preflight_reconcile = lambda *a, **k: True
                server.stop_task = lambda task_id, **k: {"task_id": task_id, "status": "cancelled"}

                def fake_call(action, args, **kwargs):
                    if action == "gemini_submit_task":
                        msg = args["message"]
                        submitted_messages.append(msg)
                        idx = len(submitted_messages)
                        if idx == 1:
                            turn1_submitted.set()
                            # Wait for T3 Code's session/cancel during Turn 1
                            kwargs["cancelled"].wait(timeout=5)
                            return {"status": "running", "task_id": args["task_id"], "binding_id": sess}
                        return {
                            "status": "completed",
                            "task_id": args["task_id"],
                            "binding_id": sess,
                            "reply": f"ok-{idx}",
                            "reply_markdown": f"ok-{idx}",
                        }
                    return {"status": "completed", "reply": "ok"}

                server.call = fake_call
                agent.deliver_reply = lambda db, task, result, emit: emit(result.get("reply") or "")

                # 1. Start normal follow-up Turn 1
                agent.dispatch({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "session/prompt",
                    "params": {"sessionId": sess, "cwd": str(td_path), "prompt": [{"type": "text", "text": "先检查日志"}]},
                })
                self.assertTrue(turn1_submitted.wait(timeout=3))

                # 2. User clicks Steer in T3 Code: T3 sends session/cancel, then immediately sends steer session/prompt!
                agent.dispatch({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sess}})
                agent.dispatch({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "session/prompt",
                    "params": {"sessionId": sess, "cwd": str(td_path), "prompt": [{"type": "text", "text": "别查日志了，直接改 config.py"}]},
                })

                self.assertTrue(ev_map[10].wait(timeout=5))
                self.assertTrue(ev_map[11].wait(timeout=5))

                with out_lock:
                    r10 = next(m for m in outputs if m.get("id") == 10)
                    r11 = next(m for m in outputs if m.get("id") == 11)
                self.assertEqual(r10["result"]["stopReason"], "cancelled")
                self.assertEqual(r11["result"]["stopReason"], "end_turn")

                # 3. Normal follow-up Turn 3 after steer should resume normal compact preamble
                agent.dispatch({
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "session/prompt",
                    "params": {"sessionId": sess, "cwd": str(td_path), "prompt": [{"type": "text", "text": "顺便跑下测试"}]},
                })
                self.assertTrue(ev_map[12].wait(timeout=5))

                self.assertEqual(len(submitted_messages), 3)
                # Turn 1 (normal follow-up) has compact preamble + bridge header
                self.assertIn("[本机工具]", submitted_messages[0])
                self.assertIn("[Bridge file access]", submitted_messages[0])

                # Turn 2 (Steer!) MUST be pure steer text: NO ACP fixed preamble, NO bridge header, NO cwd dump!
                self.assertEqual(submitted_messages[1], "别查日志了，直接改 config.py")
                self.assertNotIn("[本机工具]", submitted_messages[1])
                self.assertNotIn("[Bridge file access]", submitted_messages[1])
                self.assertNotIn("cwd (", submitted_messages[1])

                # Turn 3 (normal follow-up again) restores compact preamble
                self.assertIn("[本机工具]", submitted_messages[2])
            finally:
                server.SUPPORT = old_support
                server.call = old_call
                server.stop_task = old_stop
                acp.session_binding = old_session_binding
                acp.remember_t3_thread = old_remember
                agent.preflight_reconcile = old_preflight

    def test_active_steer_rpc_and_initialize_capabilities(self):
        with tempfile.TemporaryDirectory(prefix="bridge-p4-steer-") as td:
            agent, outputs, out_lock, ev_map = self._make_agent(Path(td))
            ev_map[100] = threading.Event()
            ev_map[101] = threading.Event()

            # Check initialize advertises _session/steer and does NOT advertise queuedPrompts
            agent.dispatch({"jsonrpc": "2.0", "id": 100, "method": "initialize", "params": {}})
            self.assertTrue(ev_map[100].wait(timeout=2))
            with out_lock:
                init_res = next(m["result"] for m in outputs if m.get("id") == 100)
            meta = init_res["agentCapabilities"].get("_meta") or {}
            self.assertIn("_session/steer", meta.get("extensionMethods", []))
            self.assertTrue(meta.get("activeSteering"))
            self.assertNotIn("queuedPrompts", meta)

            # Test _session/steer RPC queues steering and emits steering_injected on consume
            sess = "gemini-p4-steer-sess"
            agent.dispatch({"jsonrpc": "2.0", "id": 101, "method": "_session/steer", "params": {"sessionId": sess, "message": "Switch to dark theme"}})
            self.assertTrue(ev_map[101].wait(timeout=2))
            with out_lock:
                s_res = next(m["result"] for m in outputs if m.get("id") == 101)
            self.assertTrue(s_res["queued"])
            self.assertTrue(s_res["messageId"].startswith("steer-"))

            consumed = agent._consume_pending_steers(sess)
            self.assertEqual(len(consumed), 1)
            self.assertEqual(consumed[0]["text"], "Switch to dark theme")
            with out_lock:
                injected = [
                    m for m in outputs
                    if m.get("method") == "session/update"
                    and (m.get("params", {}).get("update", {}).get("_meta") or {}).get("steering_injected")
                ]
            self.assertEqual(len(injected), 1)

            # Direct bridge_prompt steer mode check: zero boilerplate
            clean = acp_context.bridge_prompt(
                "只改 auth.py", [], [], [], "/tmp", Path(td), compact=True, steer=True, acp_mod=acp,
            )
            self.assertEqual(clean, "只改 auth.py")

    def test_goal_verify_flag_hard_gate_blocks_premature_complete(self):
        with tempfile.TemporaryDirectory(prefix="bridge-p4-verify-") as td:
            td_path = Path(td)
            marker = td_path / "verified.ok"
            cmd = f'test -f "{marker}"'

            # 1. Parsing & SQLite persistence
            vcmd, obj = acp_goal.extract_verify_flag(f"--verify '{cmd}' fix the bug")
            self.assertEqual(vcmd, cmd)
            self.assertEqual(obj, "fix the bug")
            self.assertEqual(acp_goal.extract_verify_flag('--verify "pytest -q" fix auth'), ("pytest -q", "fix auth"))
            self.assertEqual(acp_goal.parse_goal_command("/goal verify pytest -q"), ("verify", "pytest -q"))
            self.assertEqual(acp_goal.parse_goal_command("/goal verify off"), ("verify", ""))

            # 2. End-to-end /goal --verify loop inside Agent.prompt
            agent, outputs, out_lock, ev_map = self._make_agent(td_path)
            ev_map[200] = threading.Event()
            old_support = server.SUPPORT
            server.SUPPORT = td_path
            try:
                sess = "gemini-p4-verify-sess"
                agent.working_directories[sess] = str(td_path)
                turn_messages: list[str] = []

                def fake_exec_turn(
                    session, cur_parts, cur_msg, cur_ctx, binding, pending, thread, cancelled,
                    *, goal_mode=False, steer_mode=False,
                ):
                    turn_messages.append(cur_msg)
                    if len(turn_messages) == 1:
                        return ("completed", "gemini-binding-verify", "All done!\n[GOAL_STATUS: COMPLETE]")
                    marker.write_text("ok\n", encoding="utf-8")
                    return ("completed", "gemini-binding-verify", "Fixed and verified!\n[GOAL_STATUS: COMPLETE]")

                agent._execute_prompt_turn = fake_exec_turn
                agent.load = lambda s, *a, **k: None
                agent.dispatch({
                    "jsonrpc": "2.0",
                    "id": 200,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": sess,
                        "cwd": str(td_path),
                        "prompt": [{"type": "text", "text": f"/goal --verify '{cmd}' create verified.ok"}],
                    },
                })
                self.assertTrue(ev_map[200].wait(timeout=5))
                self.assertEqual(len(turn_messages), 2)
                self.assertIn("Verification Failed", turn_messages[1])
                self.assertIn(cmd, turn_messages[1])

                goal_rec = agent.goal_store.get(["gemini-binding-verify", sess])
                self.assertIsNotNone(goal_rec)
                self.assertEqual(goal_rec["status"], "completed")
                self.assertEqual(goal_rec["verify_cmd"], cmd)
                with out_lock:
                    all_text = "\n".join(str(m) for m in outputs)
                self.assertIn("硬验收未通过", all_text)
                self.assertIn("硬验收通过", all_text)
            finally:
                server.SUPPORT = old_support


if __name__ == "__main__":
    unittest.main(verbosity=2)
