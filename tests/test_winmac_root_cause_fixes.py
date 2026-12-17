import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_watch
import gemini_watchdog
import server


class TestAcpWatchReconcileGating(unittest.TestCase):
    def _make_journal_db(self, path: Path, conv_id: str, binding: str) -> None:
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT)")
            conn.execute(
                "INSERT INTO conversation (id, item) VALUES (?, ?)",
                (binding, json.dumps({"conversation_id": conv_id})),
            )
            conn.commit()
        finally:
            conn.close()

    def test_idle_binding_skips_t3_status_and_unimported_is_negative_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tasks_db = tmp_path / "tasks.sqlite3"
            sock = tmp_path / "bridge.sock"
            sock.write_text("")
            t3_dir = tmp_path / "t3"
            t3_dir.mkdir()
            t3_db = t3_dir / "statev2.sqlite"
            t3_db.write_bytes(b"v1")
            self._make_journal_db(tasks_db, "sidebar.conversation.c_abc", "b_unimported")

            fake_acp = mock.MagicMock()
            fake_acp.remote_mode.return_value = False
            fake_acp._bridge_locks_busy.return_value = False
            fake_acp.t3_userdata.return_value = t3_dir
            fake_acp.t3_status.side_effect = ValueError("Import this binding first")
            state = {}
            now = 1000.0

            def _open_db():
                return sqlite3.connect(str(tasks_db))

            # 1. Non-active entry that was never active -> zero t3_status calls
            sidebar_idle = {
                "status": "ready",
                "version": 1,
                "entries": [{"id": "sidebar.conversation.c_abc", "status": "ready"}],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_idle):
                acp_watch.reconcile_sidebar_bindings(state, now, acp_mod=fake_acp)
            self.assertEqual(fake_acp.t3_status.call_count, 0)

            # 2. Entry transitions to running -> calls t3_status once, caches unimported binding
            sidebar_running = {
                "status": "ready",
                "version": 2,
                "entries": [{"id": "sidebar.conversation.c_abc", "status": "running"}],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running):
                acp_watch.reconcile_sidebar_bindings(state, now + 1, acp_mod=fake_acp)
                self.assertEqual(fake_acp.t3_status.call_count, 1)
                # Next version while statev2.sqlite unchanged -> negative cache skips t3_status
                sidebar_running_v3 = dict(sidebar_running, version=3)
                with mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running_v3):
                    acp_watch.reconcile_sidebar_bindings(state, now + 2, acp_mod=fake_acp)
                self.assertEqual(fake_acp.t3_status.call_count, 1)

            # 3. statev2.sqlite changes -> negative cache invalidates and re-probes
            t3_db.write_bytes(b"v2-imported-binding")
            sidebar_running_v4 = dict(sidebar_running, version=4)
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running_v4):
                acp_watch.reconcile_sidebar_bindings(state, now + 3, acp_mod=fake_acp)
            self.assertEqual(fake_acp.t3_status.call_count, 2)

    def test_persisted_watch_cooldown_blocks_redispatch_after_hot_reload_and_flicker(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tasks_db = tmp_path / "tasks.sqlite3"
            sock = tmp_path / "bridge.sock"
            sock.write_text("")
            t3_dir = tmp_path / "t3"
            t3_dir.mkdir()
            (t3_dir / "statev2.sqlite").write_bytes(b"v1")
            self._make_journal_db(tasks_db, "sidebar.conversation.c_cool", "gemini-cool001")

            fake_acp = mock.MagicMock()
            fake_acp.remote_mode.return_value = False
            fake_acp._bridge_locks_busy.return_value = False
            fake_acp.t3_userdata.return_value = t3_dir
            fake_acp.t3_status.return_value = {"running": False, "t3_status": "idle"}
            fake_acp.resolve_t3_thread_id.return_value = "thread-cool"
            now = 2000.0

            def _open_db():
                return sqlite3.connect(str(tasks_db))

            sidebar_running = {
                "status": "ready",
                "version": 1,
                "entries": [{"id": "sidebar.conversation.c_cool", "status": "running"}],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running):
                # Empty /sync persists 180s cooldown into watch-state.sqlite3
                acp_watch.set_watch_cooldown("gemini-cool001", 180.0, now=now)
                # Fresh sidebar_state simulates watch daemon hot-reload wiping in-memory state
                acp_watch.reconcile_sidebar_bindings({}, now + 10.0, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 0)
                # Still blocked at +170s
                acp_watch.reconcile_sidebar_bindings({}, now + 170.0, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 0)
                # After 180s expires, allowed to dispatch once
                acp_watch.reconcile_sidebar_bindings({}, now + 185.0, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 1)
                # Subsequent hot-reload within the new 180s dispatch cooldown is also blocked
                acp_watch.reconcile_sidebar_bindings({}, now + 260.0, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 1)

    def test_silent_ghost_running_sidebar_never_dispatches_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tasks_db = tmp_path / "tasks.sqlite3"
            sock = tmp_path / "bridge.sock"
            sock.write_text("")
            t3_dir = tmp_path / "t3"
            t3_dir.mkdir()
            (t3_dir / "statev2.sqlite").write_bytes(b"v1")
            self._make_journal_db(tasks_db, "sidebar.conversation.c_ghost", "gemini-ghost001")

            fake_acp = mock.MagicMock()
            fake_acp.remote_mode.return_value = False
            fake_acp._bridge_locks_busy.return_value = False
            fake_acp.t3_userdata.return_value = t3_dir
            fake_acp.t3_status.return_value = {"running": False, "t3_status": "completed"}
            fake_acp.resolve_t3_thread_id.return_value = "thread-ghost"
            now = 3000.0

            def _open_db():
                return sqlite3.connect(str(tasks_db))

            # Sidebar AX label is stuck on "running", but ChatStore has been silent for 994s (> threshold)
            sidebar_ghost = {
                "status": "ready",
                "version": 1,
                "entries": [{
                    "id": "sidebar.conversation.c_ghost",
                    "status": "running",
                    "chat_silent_seconds": 994.0,
                }],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_ghost):
                acp_watch.reconcile_sidebar_bindings({}, now, acp_mod=fake_acp)
                acp_watch.reconcile_sidebar_bindings({}, now + 500.0, acp_mod=fake_acp)
            self.assertEqual(fake_acp.run_t3_cli.call_count, 0)
            self.assertEqual(fake_acp.t3_status.call_count, 0)

    def test_completed_delivered_task_with_no_new_chatstore_turns_blocks_stale_sidebar_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tasks_db = tmp_path / "tasks.sqlite3"
            sock = tmp_path / "bridge.sock"
            sock.write_text("")
            t3_dir = tmp_path / "t3"
            t3_dir.mkdir()
            (t3_dir / "statev2.sqlite").write_bytes(b"v1")

            conn = sqlite3.connect(str(tasks_db))
            try:
                conn.execute("CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT)")
                conv_item = {
                    "binding_id": "gemini-done001",
                    "conversation_id": "sidebar.conversation.c_done",
                    "synced_uuids": {
                        "rc_1": {"index": 1, "role": "assistant", "opt": 4, "bytes": 500, "synced_at": 1000.0},
                    },
                }
                conn.execute("INSERT INTO conversation (id, item) VALUES (?, ?)", ("gemini-done001", json.dumps(conv_item)))
                conn.commit()
            finally:
                conn.close()

            fake_acp = mock.MagicMock()
            fake_acp.remote_mode.return_value = False
            fake_acp._bridge_locks_busy.return_value = False
            fake_acp.t3_userdata.return_value = t3_dir
            fake_acp.t3_status.return_value = {"running": False, "t3_status": "completed"}
            fake_acp.resolve_t3_thread_id.return_value = "thread-done"
            fake_acp.latest_acp_task.return_value = {
                "task_id": "acp-done",
                "status": "completed",
                "acp_delivered": True,
            }
            now = 4000.0

            def _open_db():
                return sqlite3.connect(str(tasks_db))

            # Sidebar AX is stuck on "running" with low chat_silent_seconds (e.g. 5s after completion)
            sidebar_running = {
                "status": "ready",
                "version": 1,
                "entries": [{
                    "id": "sidebar.conversation.c_done",
                    "status": "running",
                    "chat_silent_seconds": 5.0,
                }],
            }
            same_turns = {
                "chat_uuid": "c_done",
                "updated_at": 100.0,
                "turns": [{"index": 1, "uuid": "rc_1", "role": "assistant", "opt": 4, "bytes": 500, "created_at": 100.0}],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running), \
                 mock.patch.object(acp_watch.chatstore, "read_chatstore_turns", return_value=same_turns):
                acp_watch.reconcile_sidebar_bindings({}, now, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 0)

            # Once a genuinely new turn appears in ChatStore, /sync IS dispatched
            new_turns = {
                "chat_uuid": "c_done",
                "updated_at": 120.0,
                "turns": [
                    {"index": 1, "uuid": "rc_1", "role": "assistant", "opt": 4, "bytes": 500, "created_at": 100.0},
                    {"index": 2, "uuid": "r_2", "role": "user", "opt": 1, "bytes": 40, "created_at": 120.0},
                ],
            }
            with mock.patch.object(acp_watch.server, "SUPPORT", tmp_path), \
                 mock.patch.object(acp_watch.server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(acp_watch.server, "read_journal", side_effect=_open_db), \
                 mock.patch.object(acp_watch.server, "invoke_daemon", return_value=sidebar_running), \
                 mock.patch.object(acp_watch.chatstore, "read_chatstore_turns", return_value=new_turns):
                acp_watch.reconcile_sidebar_bindings({}, now + 10.0, acp_mod=fake_acp)
                self.assertEqual(fake_acp.run_t3_cli.call_count, 1)


class TestWatchdogFourGateOverride(unittest.TestCase):
    def _base_proc(self, rss_mb=2250.0, uptime_hours=20.0):
        return {
            "running": True,
            "pid": 4242,
            "launcher": "maclator",
            "cpu_percent": 12.0,
            "rss_mb": rss_mb,
            "uptime_hours": uptime_hours,
            "overloaded": False,
        }

    def test_hard_rss_overrides_bridge_busy_only_when_all_four_gates_pass(self):
        proc = self._base_proc(rss_mb=2250.0, uptime_hours=20.0)
        ping = {"status": "ready", "ui_busy": False, "queued": 0, "ax_backoff_s": 0.0}
        now = 10_000.0

        # All 4 safety gates satisfied -> overrides bridge_busy (active_task_count=2 ghost tasks)
        res = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=2, frontmost_gemini=False, idle_seconds=300.0,
            state={}, now=now, sidebar_running_count=0,
            sidebar_window_found=True, wal_quiet_seconds=45.0, send_lock_held=False,
        )
        self.assertEqual(res["action"], "restart")
        self.assertEqual(res["reason"], "idle_rotation_uptime")
        self.assertIn("busy_override=hard_rss", res["detail"])

        # Gate 1 fail: sidebar_window_found=False -> must defer
        res_g1 = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=2, frontmost_gemini=False, idle_seconds=300.0,
            state={}, now=now, sidebar_running_count=0,
            sidebar_window_found=False, wal_quiet_seconds=45.0, send_lock_held=False,
        )
        self.assertEqual(res_g1["action"], "defer")
        self.assertEqual(res_g1["reason"], "bridge_busy")

        # Gate 2 fail: sidebar_running_count=1 -> must defer
        res_g2 = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=2, frontmost_gemini=False, idle_seconds=300.0,
            state={}, now=now, sidebar_running_count=1,
            sidebar_window_found=True, wal_quiet_seconds=45.0, send_lock_held=False,
        )
        self.assertEqual(res_g2["action"], "defer")

        # Gate 3 fail: send_lock_held=True -> must defer
        res_g3 = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=2, frontmost_gemini=False, idle_seconds=300.0,
            state={}, now=now, sidebar_running_count=0,
            sidebar_window_found=True, wal_quiet_seconds=45.0, send_lock_held=True,
        )
        self.assertEqual(res_g3["action"], "defer")

        # Gate 4 fail: wal_quiet_seconds < 30.0 -> must defer
        res_g4 = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=2, frontmost_gemini=False, idle_seconds=300.0,
            state={}, now=now, sidebar_running_count=0,
            sidebar_window_found=True, wal_quiet_seconds=12.0, send_lock_held=False,
        )
        self.assertEqual(res_g4["action"], "defer")

    def test_prolonged_defer_overrides_after_threshold_ticks(self):
        proc = self._base_proc(rss_mb=1500.0, uptime_hours=20.0)
        ping = {"status": "ready", "ui_busy": False, "queued": 0, "ax_backoff_s": 0.0}
        now = 10_000.0

        # 9 prior defers -> 10th tick triggers prolonged_defer override when 4 gates hold
        res = gemini_watchdog.evaluate_watchdog(
            proc, ping, active_task_count=1, frontmost_gemini=False, idle_seconds=300.0,
            state={"consecutive_bridge_busy_defer": 9}, now=now, sidebar_running_count=0,
            sidebar_window_found=True, wal_quiet_seconds=60.0, send_lock_held=False,
        )
        self.assertEqual(res["action"], "restart")
        self.assertIn("busy_override=prolonged_defer", res["detail"])
        self.assertEqual(res["state"]["consecutive_bridge_busy_defer"], 0)


class TestServerLiveBlockingRunningTask(unittest.TestCase):
    def _make_db(self, rows):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT)")
        for task_id, status, conv_id, updated_at in rows:
            item = {
                "task_id": task_id,
                "status": status,
                "conversation_id": conv_id,
                "updated_at": updated_at,
                "expires_at": updated_at + 3600.0,
            }
            conn.execute(
                "INSERT INTO task (id, item) VALUES (?, ?)",
                (task_id, json.dumps(item)),
            )
        conn.commit()
        return conn

    def test_exempts_ghost_task_explicitly_idle_in_fresh_sidebar(self):
        now = 1000.0
        db = self._make_db([
            ("task_self", "running", "sidebar.conversation.c_self", now - 5),
            ("task_ghost", "running", "sidebar.conversation.c_ghost", now - 10),
        ])
        sb = {
            "status": "ready",
            "window_found": True,
            "age_s": 2.0,
            "entries": [
                {"id": "sidebar.conversation.c_ghost", "status": "ready"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "bridge.sock"
            sock.write_text("")
            with mock.patch.object(server, "daemon_socket_path", return_value=sock), \
                 mock.patch.object(server, "invoke_daemon", return_value=sb):
                self.assertFalse(server._has_live_blocking_running_task(db, "task_self", now))

    def test_blocks_when_other_task_is_running_or_not_in_sidebar_or_stale(self):
        now = 1000.0
        db = self._make_db([
            ("task_self", "running", "sidebar.conversation.c_self", now - 5),
            ("task_live", "running", "sidebar.conversation.c_live", now - 10),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "bridge.sock"
            sock.write_text("")
            with mock.patch.object(server, "daemon_socket_path", return_value=sock):
                # Actively running in sidebar -> blocks
                sb_running = {
                    "status": "ready",
                    "window_found": True,
                    "age_s": 1.0,
                    "entries": [{"id": "sidebar.conversation.c_live", "status": "running"}],
                }
                with mock.patch.object(server, "invoke_daemon", return_value=sb_running):
                    self.assertTrue(server._has_live_blocking_running_task(db, "task_self", now))

                # Missing from sidebar -> conservative fallback blocks
                sb_missing = {
                    "status": "ready",
                    "window_found": True,
                    "age_s": 1.0,
                    "entries": [{"id": "sidebar.conversation.c_other", "status": "ready"}],
                }
                with mock.patch.object(server, "invoke_daemon", return_value=sb_missing):
                    self.assertTrue(server._has_live_blocking_running_task(db, "task_self", now))

                # Stale sidebar (age_s >= 15) -> conservative fallback blocks
                sb_stale = {
                    "status": "ready",
                    "window_found": True,
                    "age_s": 20.0,
                    "entries": [{"id": "sidebar.conversation.c_live", "status": "ready"}],
                }
                with mock.patch.object(server, "invoke_daemon", return_value=sb_stale):
                    self.assertTrue(server._has_live_blocking_running_task(db, "task_self", now))


if __name__ == "__main__":
    unittest.main()
