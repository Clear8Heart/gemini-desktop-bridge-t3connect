"""Regression coverage for simultaneous Gemini stream failures, without live UI or network IO."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import acp
import bridge_gate
import pool_transport
import server


FAILURE = "[Stream] Failure diagnostics: errorDomain=com.google.iRPC.Error, errorCode=14, streamDurationMs="


class NetworkRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.logs = self.home / "Library/Caches/com.google.GeminiMacOS/Logs"
        self.logs.mkdir(parents=True)
        self.log = self.logs / "diagnostic-replay.log"
        self.support = self.home / "support"
        self.support.mkdir()
        for patch in (
            mock.patch.dict(os.environ, HOME=str(self.home), T3CODE_THREAD_ID=""),
            mock.patch.object(server, "SUPPORT", self.support),
            mock.patch.object(server, "DAEMON_SOCK", self.support / "bridge.sock"),
            mock.patch.object(acp.acp_errors, "record_diagnostic"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        bridge_gate.reset_caches()
        self.addCleanup(bridge_gate.reset_caches)
        self.start = int(time.time()) - 10

    def append(self, seconds, text):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.start + seconds))
        with self.log.open("a") as stream:
            stream.write(f"{stamp}.315 [Gemini] {text}\n")

    def drop(self):
        self.append(0, FAILURE + "176188")
        self.append(0, FAILURE + "56084")

    def test_count_only_distinct_stream_records_and_recover_on_new_data(self):
        self.append(0, "[Stream] Loop exited with ERROR: domain=com.google.iRPC.Error code=14")
        self.append(0, FAILURE + "176188")
        self.append(0, "[RemoteControl] Stream error: domain=com.google.iRPC.Error code=14")
        self.assertFalse(server.network_interrupted())
        self.append(0, FAILURE + "56084")
        self.append(0, "[Stream] [245.7s] RECV#186: buffered")
        self.assertTrue(server.network_interrupted())
        self.assertTrue(server.network_interrupted())  # incremental cursor, no additional failures
        self.append(2, "[Stream] [1.5s] RECV#1: ClientGenerateResponseStream.data")
        self.assertFalse(server.network_interrupted())
        self.append(4, FAILURE + "3200")
        self.append(9, FAILURE + "8800")
        self.assertFalse(server.network_interrupted())

    def test_hold_renews_on_long_retries_then_expires_or_clears_on_registration(self):
        self.start -= 400
        self.drop()
        self.append(160, FAILURE + "158756")
        self.append(320, FAILURE + "158176")
        state = server._read_gemini_mcp_gate_state()
        self.assertTrue(bridge_gate.network_interrupted(state, self.start + 480))
        self.assertFalse(bridge_gate.network_interrupted(state, self.start + 540))
        self.assertTrue(server.network_interrupted())
        self.append(350, "[RemoteControl] Device registered successfully")
        self.assertFalse(server.network_interrupted())

    def test_gate_blocks_new_work_but_preserves_idempotent_lookup_and_recovery_budget(self):
        args = {"task_id": "acp-replay", "message": "hello"}
        with server.journal() as db:
            server.prepare_submission(db, "task", args, ())
        self.drop()
        with mock.patch.object(server, "wait_for_mcp_registration_ready", return_value=20000), \
             mock.patch.object(server, "invoke_with_foreground_recovery") as send:
            previous = server.submit_to_window("task", args, (), None)
            self.assertEqual(previous["status"], "submission_unknown")
            new = server.submit_to_window("task", dict(args, task_id="acp-second"), (), None)
            self.assertEqual((new["status"], new["code"]), ("not_submitted", bridge_gate.NETWORK_BLOCK))
            observed = {"task_id": "acp-replay", "status": "attention_required", "native_recovery_attempts": 1}
            server.continue_native_turn(observed, "tail", cancelled=None)
            self.assertEqual(observed["native_recovery_attempts"], 1)
            send.assert_not_called()
        with server.read_journal() as db:
            self.assertIsNone(server.read_task(db, "acp-second"))

    def test_scheduler_excludes_node_only_while_down(self):
        self.drop()
        with mock.patch.object(server, "daemon_ping", return_value={"status": "ready"}), \
             mock.patch.object(bridge_gate, "is_screen_locked", return_value=False), \
             mock.patch.object(bridge_gate, "request_network_probe") as wake:
            status = acp.node_status()
            self.assertFalse(status["ready"])
            self.assertEqual(status["block_reason"], bridge_gate.NETWORK_BLOCK)
            wake.assert_called_once()
            probes = {"down": dict(status, node_id="down"), "other": {"node_id": "other", "ready": True}}
            state = mock.Mock()
            state.active_lease_counts.return_value = state.last_assigned_map.return_value = {}
            self.assertEqual(pool_transport.select_idle_node(probes, state)["node_id"], "other")
            self.append(5, "[Stream] [5s] RECV#1: data")
            self.assertTrue(acp.node_status()["ready"])

    def test_scheduler_requires_a_usable_gemini_window_even_when_daemon_is_alive(self):
        ping = {'status': 'ready', 'allow': 'running', 'daemon': True, 'submission_probe': True}
        with mock.patch.object(server, 'daemon_ping', return_value=ping), \
             mock.patch.object(bridge_gate, 'is_screen_locked', return_value=False), \
             mock.patch.object(server, '_read_gemini_mcp_gate_state', return_value=None), \
             mock.patch.object(server, 'invoke_daemon') as check:
            for blocker in ('login_required', 'window_not_ready', 'background_unavailable', 'gemini_dialog', None):
                with self.subTest(blocker=blocker):
                    check.return_value = {'status': blocker} if blocker else None
                    status = acp.node_status()
                    self.assertTrue(status['daemon_alive'])
                    self.assertFalse(status['ready'])
                    self.assertFalse(status['idle'])
                    self.assertEqual(status['block_reason'], blocker or 'submission_probe_unavailable')
                    probes = {'lamac': dict(status, node_id='lamac'), 'peer': {'node_id': 'peer', 'ready': True}}
                    state = mock.Mock()
                    state.active_lease_counts.return_value = state.last_assigned_map.return_value = {}
                    self.assertEqual(pool_transport.select_idle_node(probes, state)['node_id'], 'peer')
            check.return_value = {'status': 'ready'}
            self.assertTrue(acp.node_status()['ready'])
            check.assert_called_with('submit-readiness', 1.5)
            check.side_effect = TimeoutError()
            self.assertFalse(acp.node_status()['ready'])

    def test_probe_coalesces_workers_and_never_kills_an_existing_selector(self):
        config = self.home / ".config/mihomo-smart-selector/config.json"
        agent = self.home / "Library/LaunchAgents/local.mihomo-smart-selector.plist"
        with mock.patch.object(bridge_gate.subprocess, "run", return_value=mock.Mock(returncode=0)) as launch:
            self.assertFalse(bridge_gate.request_network_probe())
            for path in (config, agent):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertTrue(bridge_gate.request_network_probe())
            self.assertFalse(bridge_gate.request_network_probe())
            launch.assert_called_once()
            self.assertNotIn("-k", launch.call_args.args[0])
            old = time.time() - 50
            os.utime(config.with_name("bridge-probe"), (old, old))
            launch.side_effect = OSError("launchd unavailable")
            self.assertFalse(bridge_gate.request_network_probe())
            self.assertEqual(launch.call_count, 2)

    def test_ssh_long_poll_keeps_the_same_turn_until_reconnected(self):
        server.DAEMON_SOCK.touch()
        frames = []
        agent = acp.Agent(frames.append)
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": "bound", "conversation_id": "sidebar.conversation.c_ssh",
                "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
            })
        silent = {"status": "running", "phase": "awaiting_sidebar_status", "_chat_silent_seconds": 1400}
        with mock.patch.dict(os.environ, GEMINI_BRIDGE_REMOTE="1"), \
             mock.patch.object(agent, "ensure_background_watch"), \
             mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "call", return_value={"status": "running"}) as submit, \
             mock.patch.object(server, "network_interrupted", side_effect=[True, True, False]), \
             mock.patch.object(acp, "_should_probe_silent_running_stall", return_value=True) as stall, \
             mock.patch.object(server, "get_result", side_effect=[dict(silent), dict(silent),
                               {"status": "completed", "reply": "recovered"}]) as read:
            agent.prompt(1, "bound", [{"type": "text", "text": "hello"}], threading.Event())
        submit.assert_called_once()
        stall.assert_not_called()
        self.assertEqual([c.args[0] for c in read.call_args_list], [submit.call_args.args[1]["task_id"]] * 3)
        titles = [f["params"]["update"].get("title") for f in frames if f.get("method") == "session/update"]
        self.assertEqual(titles.count(acp.NETWORK_WAIT_TITLE), 1)
        self.assertEqual(frames[-1]["result"]["stopReason"], "end_turn")

    def test_live_sync_shows_outage_and_still_reads_a_finished_reply(self):
        server.DAEMON_SOCK.touch()
        frames = []
        agent = acp.Agent(frames.append)
        cancelled = threading.Event()
        waiting = {"sidebar_status": "running", "chat_silent_seconds": 1800}
        with mock.patch.object(cancelled, "wait", return_value=False), \
             mock.patch.object(server, "network_interrupted", side_effect=[True, True, False]), \
             mock.patch.object(server, "daemon_watch_snapshot", side_effect=[waiting, waiting, {"sidebar_status": "ready"}]), \
             mock.patch.object(server, "read_conversation", return_value={"status": "ready", "messages": []}) as read, \
             mock.patch.object(agent, "_deliver_stored_delta", return_value="done"):
            result = agent._track_live_running_conversation_loop("binding", cancelled, acp_session="s", conv_id="c_1")
        self.assertEqual(result, "done")
        read.assert_called_once()
        titles = [f["params"]["update"].get("title") for f in frames if f.get("method") == "session/update"]
        self.assertEqual(titles.count(acp.NETWORK_WAIT_TITLE), 1)
        self.assertIn("正在同步原任务…", titles)

    def test_acp_reconnect_status_is_deduplicated_preserves_confirmation_and_never_resubmits(self):
        for remote in ("1", "0"):
            with self.subTest(remote=remote), mock.patch.dict(os.environ, GEMINI_BRIDGE_REMOTE=remote):
                frames = []
                binding = "bound-" + remote
                with server.journal() as db:
                    server.save_conversation(db, {
                        "binding_id": binding, "conversation_id": "sidebar.conversation.c_test" + remote,
                        "messages": [], "unreadable_rows": 0, "title": "Task", "updated_at": time.time(),
                    })
                agent = acp.Agent(frames.append)
                with mock.patch.object(acp, "wait_to_poll", return_value=True), \
                     mock.patch.object(agent, "ensure_background_watch"), \
                     mock.patch.object(server, "network_interrupted", side_effect=[True, True, True, False, False]), \
                     mock.patch.object(server, "call", side_effect=[
                         {"status": "running"}, {"status": "running"},
                         {"status": "running", "phase": "awaiting_sidebar_status"},
                         {"status": "attention_required", "phase": "user_input_required", "input_options": ["A", "B"]},
                         {"status": "running"}, {"status": "completed", "reply": "original reply"},
                     ]) as calls:
                    agent.prompt(1, binding, [{"type": "text", "text": "hello"}], threading.Event())
                updates = [f["params"]["update"] for f in frames if f.get("method") == "session/update"]
                titles = [u.get("title") for u in updates]
                self.assertEqual(titles.count(acp.NETWORK_WAIT_TITLE), 1, titles)
                self.assertIn("Gemini Desktop is waiting for your answer", titles)
                self.assertIn("Gemini Desktop is running", titles)
                self.assertEqual([u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"],
                                 ["original reply"])
                self.assertEqual(sum(c.args[0] == "gemini_submit_task" for c in calls.call_args_list), 1)


if __name__ == "__main__":
    unittest.main()
