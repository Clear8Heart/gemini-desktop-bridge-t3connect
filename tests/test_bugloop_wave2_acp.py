import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import acp_sync
import acp_turn_runner
import acp_watch
import chatstore
import server
import t3_adapter


class _FakeAgent(acp_sync.SyncMixin):
    def __init__(self):
        self.updates = []

    def update(self, session, payload):
        self.updates.append((session, payload))

    def ensure_background_watch(self, binding_id):
        return None


class BugLoopWave2AcpTests(unittest.TestCase):
    def test_1_session_close_idle_clears_pending_steers_and_recent_cancelled(self):
        agent = acp.Agent(io.StringIO())
        agent.result = mock.Mock()
        session = "acp-session-close-1"
        agent.selections[session] = {"model": "gemini-pro"}
        agent.working_directories[session] = "/tmp"
        agent.t3_mcp_overrides[session] = {"x": 1}
        agent.pending_steers[session] = [{"message": "follow up"}]
        agent._recent_cancelled[session] = {"had_active": True, "cancelled_at": time.monotonic()}
        self.assertFalse(agent.is_idle())

        agent.dispatch({"jsonrpc": "2.0", "id": 1, "method": "session/close", "params": {"sessionId": session}})

        self.assertNotIn(session, agent.pending_steers)
        self.assertNotIn(session, agent._recent_cancelled)
        self.assertNotIn(session, agent.selections)
        self.assertNotIn(session, agent.working_directories)
        self.assertNotIn(session, agent.t3_mcp_overrides)
        self.assertTrue(agent.is_idle())
        agent.result.assert_called_once_with(1, {})

    def test_2_live_tracking_thought_dedupe_and_stall_flags(self):
        agent = _FakeAgent()
        cancelled = threading.Event()
        seen_probe_kwargs = []
        poll_count = {"n": 0}
        clock = {"t": 100.0}

        def fake_monotonic():
            return clock["t"]

        def fake_watch_snapshot(conv_id, **kwargs):
            poll_count["n"] += 1
            n = poll_count["n"]
            if n == 1:
                clock["t"] = 100.0
                return {
                    "status": "ready",
                    "version": 1,
                    "progress_version": 1,
                    "sidebar_status": "running",
                    "chat_silent_seconds": 600.0,
                    "progress": {
                        "thought_seq": 1,
                        "thought_text": "thinking step 1",
                        "tool": "search",
                        "tool_phase": "running",
                        "waiting_for_user": False,
                    },
                }
            if n == 2:
                # Same thought_seq and thought_text must NOT refresh last_real_activity_at.
                clock["t"] = 700.0
                return {
                    "status": "ready",
                    "version": 2,
                    "progress_version": 2,
                    "sidebar_status": "running",
                    "chat_silent_seconds": 600.0,
                    "progress": {
                        "thought_seq": 1,
                        "thought_text": "thinking step 1",
                        "tool_running": True,
                        "waiting_for_user": True,
                    },
                }
            cancelled.set()
            return {}

        def fake_should_probe(now_mono, last_real_activity_at, chat_silent_seconds, **kwargs):
            seen_probe_kwargs.append((now_mono, last_real_activity_at, chat_silent_seconds, kwargs))
            return False

        fake_sock = mock.Mock()
        fake_sock.exists.return_value = True

        with (
            mock.patch.object(acp_sync.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(acp.server, "daemon_socket_path", return_value=fake_sock),
            mock.patch.object(acp.server, "daemon_watch_snapshot", side_effect=fake_watch_snapshot),
            mock.patch.object(acp, "_extract_chat_activity_sig", return_value=None),
            mock.patch.object(acp, "_should_probe_silent_running_stall", side_effect=fake_should_probe),
            mock.patch.object(acp.server, "invoke_daemon", return_value={"status": "ready", "entries": []}),
            mock.patch.object(acp.server, "MAX_TRACKING_SECONDS", 1000.0),
        ):
            res = agent._track_live_running_conversation_loop(
                "b-1", cancelled, acp_session="s-1", title="T", conv_id="c-1"
            )

        self.assertIsNone(res)
        self.assertEqual(len(seen_probe_kwargs), 2)
        # First poll: thought changed -> last_real_activity_at == 100.0, tool_running=True from tool_phase
        self.assertEqual(seen_probe_kwargs[0][1], 100.0)
        self.assertTrue(seen_probe_kwargs[0][3]["tool_running"])
        self.assertFalse(seen_probe_kwargs[0][3]["waiting_for_user"])
        # Second poll: identical thought -> last_real_activity_at STAYED 100.0 (not refreshed to 700.0!)
        self.assertEqual(seen_probe_kwargs[1][1], 100.0)
        self.assertTrue(seen_probe_kwargs[1][3]["tool_running"])
        self.assertTrue(seen_probe_kwargs[1][3]["waiting_for_user"])

    def test_3_hot_reload_execv_oserror_unlinks_state_file(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "hot-state.json"
            state_file.write_text('{"token":"secret"}', encoding="utf-8")
            line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            fake_stdin = io.BytesIO(line.encode("utf-8"))

            fake_reader = mock.Mock()
            fake_reader.readline.side_effect = [line, ""]
            fake_reader.buf = bytearray()

            with (
                mock.patch.object(sys, "argv", ["acp.py"]),
                mock.patch.object(acp, "_StdinLineReader", return_value=fake_reader),
                mock.patch.object(acp, "_load_hot_state", return_value=None),
                mock.patch.object(acp, "_hot_reload_changed", return_value=True),
                mock.patch.object(acp, "_hot_reload_syntax_ok", return_value=True),
                mock.patch.object(acp, "_hot_reload_watch_paths", return_value=[]),
                mock.patch.object(acp, "_hot_reload_snapshot", return_value={}),
                mock.patch.object(acp, "_save_hot_state", return_value=str(state_file)),
                mock.patch.object(acp, "_execv_self", side_effect=OSError("exec failed")),
                mock.patch.object(acp, "_dispatch_json_line"),
                mock.patch.dict(os.environ, {acp.HOT_RELOAD_ENV: "1"}, clear=False),
            ):
                rc = acp.run()

            self.assertEqual(rc, 0)
            self.assertFalse(state_file.exists())
            self.assertNotIn(acp.HOT_STATE_ENV, os.environ)

    def test_4_evaluate_once_reads_chatstore_and_reconcile_outside_write_lock(self):
        write_lock_active = {"held": False}
        observed = {"cs_in_write": None, "reconcile_in_write": None}

        stored_rec = {
            "id": "b-lock",
            "binding_id": "b-lock",
            "conversation_id": "c-lock",
            "messages": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}],
            "sync_cursor": [],
            "synced_uuids": {"u1": {"index": 0, "role": "user", "opt": 0, "bytes": 2}},
        }

        @contextlib.contextmanager
        def fake_read_journal():
            yield object()

        @contextlib.contextmanager
        def fake_journal(wait_seconds=4):
            write_lock_active["held"] = True
            try:
                yield object()
            finally:
                write_lock_active["held"] = False

        def fake_read_chatstore(conv_id):
            observed["cs_in_write"] = write_lock_active["held"]
            return {
                "turns": [
                    {"uuid": "u1", "index": 0, "role": "user", "opt": 0, "bytes": 2},
                ]
            }

        def fake_reconcile(session, stored, **kwargs):
            observed["reconcile_in_write"] = write_lock_active["held"]
            return []

        fake_t3 = mock.Mock()
        fake_t3.reconcile_synced_uuids_with_t3.side_effect = fake_reconcile

        with (
            mock.patch.object(acp.server, "read_journal", fake_read_journal),
            mock.patch.object(acp.server, "journal", fake_journal),
            mock.patch.object(acp.server, "binding", return_value=dict(stored_rec)),
            mock.patch.object(acp.server, "save_conversation"),
            mock.patch.object(acp, "unsynced_messages", return_value=[]),
            mock.patch.object(acp, "t3_adapter", fake_t3),
            mock.patch.object(acp, "t3_userdata", return_value=Path("/tmp")),
            mock.patch.object(acp, "resolve_t3_thread_id", return_value="thr-1"),
            mock.patch.object(chatstore, "read_chatstore_turns", side_effect=fake_read_chatstore),
            mock.patch.object(chatstore, "compute_unsynced_turns", return_value=[]),
            mock.patch.object(acp_sync, "_set_watch_cooldown"),
        ):
            out = acp_sync.SyncMixin._deliver_stored_delta(
                "b-lock",
                live_messages=[],
                is_history_gap=False,
                allow_scroll_reveal=False,
                cancelled=None,
                empty_message="empty",
            )

        self.assertEqual(out, "empty")
        self.assertFalse(observed["cs_in_write"])
        self.assertFalse(observed["reconcile_in_write"])

    def test_5_sync_task_backfills_tail_synced_uuids(self):
        agent = _FakeAgent()
        saved_convs = []
        stored = {
            "id": "b-sync",
            "binding_id": "b-sync",
            "conversation_id": "c-sync",
            "messages": [
                {"role": "user", "text": "q1"},
                {"role": "assistant", "text": "a1"},
                {"role": "user", "text": "q2"},
                {"role": "assistant", "text": "a2"},
            ],
            "sync_cursor": [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}],
            "synced_uuids": {
                "u1": {"index": 0, "role": "user", "opt": 0, "bytes": 2},
                "a1": {"index": 1, "role": "assistant", "opt": 0, "bytes": 2},
            },
        }
        task = {
            "task_id": "t-1",
            "binding_id": "b-sync",
            "status": "completed",
            "reply": "a2",
        }
        turns = [
            {"uuid": "u1", "index": 0, "role": "user", "opt": 0, "bytes": 2},
            {"uuid": "a1", "index": 1, "role": "assistant", "opt": 0, "bytes": 2},
            {"uuid": "u2", "index": 2, "role": "user", "opt": 0, "bytes": 2},
            {"uuid": "a2", "index": 3, "role": "assistant", "opt": 0, "bytes": 2},
        ]

        fake_db = mock.Mock()
        fake_db.execute.return_value.fetchone.return_value = (1,)

        @contextlib.contextmanager
        def fake_journal(wait_seconds=None):
            yield fake_db

        with (
            mock.patch.object(acp.server, "journal", fake_journal),
            mock.patch.object(acp.server, "read_task", return_value=task),
            mock.patch.object(acp.server, "normalize_failed_reply"),
            mock.patch.object(acp.server, "expose", side_effect=lambda x: x),
            mock.patch.object(acp.server, "binding", return_value=stored),
            mock.patch.object(acp.server, "save_conversation", side_effect=lambda db, rec: saved_convs.append(dict(rec))),
            mock.patch.object(agent, "deliver_reply", return_value="delivered"),
            mock.patch.object(chatstore, "read_chatstore_turns", return_value={"turns": turns}),
        ):
            res = agent.sync_task("b-sync", "t-1", threading.Event())

        self.assertEqual(res, "delivered")
        self.assertEqual(len(saved_convs), 1)
        self.assertEqual(saved_convs[0]["sync_cursor"], stored["messages"])
        self.assertIn("u2", saved_convs[0]["synced_uuids"])
        self.assertIn("a2", saved_convs[0]["synced_uuids"])

    def test_6_reconcile_sidebar_preserves_prev_status_during_cooldown_and_lease_block(self):
        watch_calls = []
        state = {
            "prev_status": {"b-1": "running"},
            "dispatched_running": set(),
            "cooldowns": {"b-1": 200.0},
            "unimported": {},
            "conv_to_binding": {"c-1": "b-1"},
            "conv_to_binding_sig": None,
        }
        fake_acp = mock.Mock()
        fake_acp.remote_mode.return_value = False
        fake_acp._bridge_locks_busy.return_value = False
        fake_acp.t3_userdata.return_value = Path("/tmp")
        fake_acp.t3_status.return_value = {"running": False, "t3_status": "idle"}
        fake_acp.resolve_t3_thread_id.return_value = "thr-1"
        fake_acp.THREAD_PREFIX = "bridge-"
        fake_acp.watch_once.side_effect = lambda b: watch_calls.append(b) or "ok"

        fake_sock = mock.Mock()
        fake_sock.exists.return_value = True
        entries = [{"id": "c-1", "status": "idle"}]

        with (
            mock.patch.object(acp_watch, "watch_cooldown_until", return_value=0.0),
            mock.patch.object(acp_watch, "acquire_watch_lease", return_value=True),
            mock.patch.object(acp_watch, "release_watch_lease"),
            mock.patch.object(acp_watch, "_file_stat_sig", return_value=None),
            mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=fake_sock),
            mock.patch.object(acp_watch.server, "invoke_daemon", return_value={"status": "ready", "entries": entries}),
        ):
            # Tick 1: blocked by cooldown -> prev_status['b-1'] must remain 'running'.
            acp_watch.reconcile_sidebar_bindings(state, 100.0, acp_mod=fake_acp)
            self.assertEqual(state["prev_status"]["b-1"], "running")
            self.assertEqual(watch_calls, [])

            # Tick 2: cooldown expired, lease denied -> still remain 'running'.
            with mock.patch.object(acp_watch, "acquire_watch_lease", return_value=False):
                acp_watch.reconcile_sidebar_bindings(state, 250.0, acp_mod=fake_acp)
            self.assertEqual(state["prev_status"]["b-1"], "running")
            self.assertEqual(watch_calls, [])

            # Tick 3: cooldown expired & lease acquired -> updates to 'idle' and runs watch_once!
            acp_watch.reconcile_sidebar_bindings(state, 250.0, acp_mod=fake_acp)
            self.assertEqual(state["prev_status"]["b-1"], "idle")
            self.assertEqual(watch_calls, ["b-1"])

    def test_7_watch_state_db_initializes_wal_and_table_only_once(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "watch-state.sqlite3"
            executed_sql = []
            real_connect = sqlite3.connect

            class _ProxyConn:
                def __init__(self, conn):
                    self._conn = conn

                def execute(self, sql, *args):
                    executed_sql.append(sql)
                    return self._conn.execute(sql, *args)

                def commit(self):
                    return self._conn.commit()

                def close(self):
                    return self._conn.close()

            with (
                mock.patch.object(acp_watch, "_watch_state_db_path", return_value=db_path),
                mock.patch.object(acp_watch.sqlite3, "connect", side_effect=lambda *a, **kw: _ProxyConn(real_connect(*a, **kw))),
            ):
                acp_watch._WATCH_STATE_DB_INITIALIZED.discard(str(db_path.resolve()))
                with acp_watch._watch_state_db() as db:
                    db.execute("SELECT 1")
                first_wal = sum(1 for s in executed_sql if "journal_mode=WAL" in s)
                first_ddl = sum(1 for s in executed_sql if "CREATE TABLE IF NOT EXISTS watch_leases" in s)
                self.assertEqual(first_wal, 1)
                self.assertEqual(first_ddl, 1)

                executed_sql.clear()
                with acp_watch._watch_state_db() as db:
                    db.execute("SELECT 1")
                self.assertEqual(sum(1 for s in executed_sql if "journal_mode=WAL" in s), 0)
                self.assertEqual(sum(1 for s in executed_sql if "CREATE TABLE IF NOT EXISTS watch_leases" in s), 0)

    def test_8_t3_adapter_thread_status_uses_projection_runs(self):
        with tempfile.TemporaryDirectory() as td:
            userdata = Path(td)
            db_path = userdata / "statev2.sqlite"
            with contextlib.closing(sqlite3.connect(str(db_path))) as db:
                db.execute(
                    "CREATE TABLE orchestration_v2_projection_threads ("
                    "thread_id TEXT PRIMARY KEY, provider_instance_id TEXT, deleted_at TEXT)"
                )
                db.execute(
                    "CREATE TABLE orchestration_v2_projection_runs ("
                    "run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT, ordinal INTEGER)"
                )
                db.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-idle', 'gemini-desktop-bridge', NULL)"
                )
                db.execute(
                    "INSERT INTO orchestration_v2_projection_runs VALUES ('r1', 'thr-idle', 'completed', 1)"
                )
                db.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-run', 'gemini-desktop-bridge', NULL)"
                )
                db.execute(
                    "INSERT INTO orchestration_v2_projection_runs VALUES ('r2', 'thr-run', 'waiting', 2)"
                )
                db.commit()

            adapter = t3_adapter.T3LocalAdapter(
                userdata_fn=lambda: userdata,
                resolve_thread_fn=lambda s, persist=True: s,
            )
            idle_st = adapter.thread_status("thr-idle")
            self.assertFalse(idle_st["running"])
            self.assertEqual(idle_st["t3_status"], "idle")

            run_st = adapter.thread_status("thr-run")
            self.assertTrue(run_st["running"])
            self.assertEqual(run_st["t3_status"], "waiting")

    def test_9_mark_silent_running_stall_message_reflects_stopped(self):
        fake_sock = mock.Mock()
        fake_sock.exists.return_value = True
        item = {"task_id": "t-stall", "status": "running", "conversation_id": "c-stall", "mode": "task"}

        @contextlib.contextmanager
        def fake_journal(wait_seconds=None):
            yield object()

        with (
            mock.patch.object(server, "read_journal", fake_journal),
            mock.patch.object(server, "journal", fake_journal),
            mock.patch.object(server, "read_task", return_value=dict(item)),
            mock.patch.object(server, "save"),
            mock.patch.object(server, "daemon_socket_path", return_value=fake_sock),
            mock.patch.object(server, "invoke", return_value={"status": "stopped"}),
        ):
            ok_res = acp_turn_runner._mark_silent_running_stall("t-stall", 300.0)
        self.assertIn("已确认停止", ok_res["detail"])

        with (
            mock.patch.object(server, "read_journal", fake_journal),
            mock.patch.object(server, "journal", fake_journal),
            mock.patch.object(server, "read_task", return_value=dict(item)),
            mock.patch.object(server, "save"),
            mock.patch.object(server, "daemon_socket_path", return_value=fake_sock),
            mock.patch.object(server, "invoke", side_effect=RuntimeError("timeout")),
        ):
            fail_res = acp_turn_runner._mark_silent_running_stall("t-stall", 300.0)
        self.assertIn("未获确认", fail_res["detail"])


if __name__ == "__main__":
    unittest.main()
