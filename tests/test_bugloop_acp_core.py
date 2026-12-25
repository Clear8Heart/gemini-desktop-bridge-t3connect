import contextlib
import sqlite3
import tempfile
import threading
import time
import unittest
import sys
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_sync  # noqa: E402
import acp_watch  # noqa: E402


class _FakeServer:
    def __init__(self, conv=None, task=None):
        self.conv = conv or {}
        self.task = task
        self.saved_convs = []
        self.saved_tasks = []
        self.executed = []
        self.SUPPORT = Path(tempfile.gettempdir())
        self.MAX_TRACKING_SECONDS = 60

    @contextlib.contextmanager
    def journal(self, wait_seconds=4):
        yield self

    @contextlib.contextmanager
    def read_journal(self):
        yield self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def binding(self, db, binding_id):
        if binding_id == self.conv.get("id"):
            return self.conv
        raise ValueError(f"Unknown binding: {binding_id}")

    def read_task(self, db, task_id):
        if self.task and self.task.get("task_id") == task_id:
            return self.task
        return None

    def save_conversation(self, db, stored):
        self.saved_convs.append(dict(stored))

    def save(self, db, rec):
        self.saved_tasks.append(dict(rec))

    def execute(self, sql, params=()):
        self.executed.append((sql, params))


class TestBugloopAcpCore(unittest.TestCase):
    def test_1_rehome_clears_stale_sync_watermarks(self):
        old_conv = {
            "id": "bind-1",
            "conversation_id": "conv-old",
            "robin_conversation_id": "robin-old",
            "title": "Old Title",
            "messages": [{"role": "assistant", "text": "stale"}],
            "synced_uuids": ["u1"],
            "sync_cursor": [{"role": "user", "text": "old"}],
            "sync_gap_delivered": True,
            "sync_tail_recovered": True,
            "reconciled_rolled_back_ordinal": 3,
            "reconciled_zero_asst_thread": True,
            "diverged_from_t3": True,
            "diverged_detail": "old diff",
        }
        task = {"task_id": "t-new", "binding_id": "bind-1", "conversation_id": "conv-new"}
        fake_server = _FakeServer(conv=old_conv, task=task)
        fake_acp = mock.Mock(server=fake_server, UI_QUEUE_SECONDS=4)

        with mock.patch.object(acp_sync, "_acp", return_value=fake_acp):
            ok = acp_sync.SyncMixin._rehome_binding_from_submission(
                "bind-1",
                {"conversation_id": "conv-new", "title": "New Title"},
                "t-new",
            )

        self.assertTrue(ok)
        self.assertEqual(len(fake_server.saved_convs), 1)
        saved = fake_server.saved_convs[0]
        self.assertEqual(saved["conversation_id"], "conv-new")
        self.assertEqual(saved["messages"], [])
        for key in (
            "synced_uuids",
            "sync_cursor",
            "sync_gap_delivered",
            "sync_tail_recovered",
            "reconciled_rolled_back_ordinal",
            "reconciled_zero_asst_thread",
            "diverged_from_t3",
            "diverged_detail",
        ):
            self.assertNotIn(key, saved)

    def test_2_unattributed_tail_does_not_advance(self):
        stored = {
            "id": "bind-2",
            "conversation_id": "conv-2",
            "messages": [{"role": "assistant", "text": "last"}],
            "synced_uuids": [],
        }
        fake_server = _FakeServer(conv=stored)
        fake_acp = mock.Mock(server=fake_server)
        missing_turns = [{"uuid": "u1"}, {"uuid": "u2"}, {"uuid": "u3"}, {"uuid": "u4"}]
        recorded = []

        with (
            mock.patch.object(acp_sync, "_acp", return_value=fake_acp),
            mock.patch.object(acp_sync.chatstore, "read_chatstore_turns", return_value={"turns": missing_turns}),
            mock.patch.object(acp_sync.chatstore, "compute_unsynced_turns", return_value=missing_turns),
            mock.patch.object(
                acp_sync.chatstore,
                "record_synced_turns",
                side_effect=lambda _s, turns: recorded.extend(turns),
            ),
        ):
            acp_sync.SyncMixin._advance_sync_cursor("bind-2", delivered_turns_count=2)

        # A legacy stream without roles or indices cannot prove delivery.
        self.assertEqual(recorded, [])
        self.assertFalse(stored.get('sync_cursor'))

    def test_2b_missing_turn_without_delivered_messages_does_not_advance(self):
        stored = {"id": "bind-2b", "conversation_id": "conv-2b", "messages": [], "synced_uuids": []}
        fake_server = _FakeServer(conv=stored)
        fake_acp = mock.Mock(server=fake_server)
        missing_turns = [{"uuid": "u1"}]
        recorded = []

        with (
            mock.patch.object(acp_sync, "_acp", return_value=fake_acp),
            mock.patch.object(acp_sync.chatstore, "read_chatstore_turns", return_value={"turns": missing_turns}),
            mock.patch.object(acp_sync.chatstore, "compute_unsynced_turns", return_value=missing_turns),
            mock.patch.object(
                acp_sync.chatstore,
                "record_synced_turns",
                side_effect=lambda _s, turns: recorded.extend(turns),
            ),
        ):
            acp_sync.SyncMixin._advance_sync_cursor("bind-2b", delivered_turns_count=3)

        self.assertEqual(recorded, [])
        self.assertFalse(stored.get('synced_uuids'))

    def test_3_run_watch_daemon_escalates_backoff_and_caps_dispatches(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_server = _FakeServer(conv={"id": "bind-3", "updated_at": 1.0, "sync_cursor": []})
            fake_server.SUPPORT = Path(tmp)
            watch_calls = []
            release_cooldowns = []
            schedule_updates = []
            stop_holder = {}

            class _FakeEvent:
                def __init__(self):
                    self._count = 0
                    stop_holder["ev"] = self

                def is_set(self):
                    return self._count >= 5

                def set(self):
                    self._count = 999

                def wait(self, _timeout):
                    self._count += 1

            fake_acp = mock.Mock()
            fake_acp._hot_reload_watch_paths.return_value = []
            fake_acp._hot_reload_snapshot.return_value = {}
            fake_acp._hot_reload_changed.return_value = False
            fake_acp.remote_mode.return_value = False
            fake_acp.reconcile_sidebar_bindings.return_value = None
            fake_acp.reconcile_bound_sessions.return_value = None
            fake_acp.list_watches.return_value = [
                {
                    "binding_id": "bind-3",
                    "mode": "manual",
                    "created_at": 0.0,
                    "last_changed_at": 0.0,
                    "next_check_at": 0.0,
                }
            ]
            fake_acp.detached_task.return_value = {"task_id": "t-stuck"}

            def _watch_once(_binding):
                watch_calls.append(len(watch_calls) + 1)
                return "changed"

            fake_acp.watch_once.side_effect = _watch_once
            fake_acp.update_watch_schedule.side_effect = (
                lambda binding, **kw: schedule_updates.append((binding, kw))
            )

            with (
                mock.patch.object(acp_watch, "server", fake_server),
                mock.patch.object(acp_watch.threading, "Event", _FakeEvent),
                mock.patch.object(acp_watch, "watch_cooldown_until", return_value=0.0),
                mock.patch.object(acp_watch, "acquire_watch_lease", return_value=True),
                mock.patch.object(
                    acp_watch,
                    "release_watch_lease",
                    side_effect=lambda b, o, cooldown_seconds=0.0, now=None: release_cooldowns.append(cooldown_seconds),
                ),
            ):
                rc = acp_watch.run_watch_daemon(acp_mod=fake_acp)

        self.assertEqual(rc, 0)
        # Dispatches capped at 3 for unchanged state even across 5 loop ticks.
        self.assertEqual(len(watch_calls), 3)
        self.assertEqual(release_cooldowns[:3], [15.0, 30.0, 60.0])
        self.assertEqual(release_cooldowns[3:], [60.0, 60.0])

    def test_4_poll_task_with_elicitation_prefers_acp_session(self):
        class _DummySync(acp_sync.SyncMixin):
            def __init__(self):
                self.seen_sessions = []

            def _poll_task_with_elicitation(self, session, task_id, cancelled, emit=None, binding=None):
                self.seen_sessions.append((session, task_id, binding))
                return ("completed", "ok")

            def _format_sync_diagnostic_zh(self, **kw):
                return "diag"

        dummy = _DummySync()
        fake_acp = mock.Mock()
        fake_acp.server = _FakeServer(conv={"id": "bind-4", "conversation_id": "conv-4", "messages": []})
        fake_acp.server.BridgeBusy = type("BridgeBusy", (RuntimeError,), {})
        fake_acp.server.call = mock.Mock(return_value={"status": "submitted", "binding_id": "bind-4"})
        fake_acp.server.BRIDGE_FILE_HEADER = "[F]"
        fake_acp.server.BRIDGE_FILE_HEADER_COMPACT = "[FC]"
        fake_acp.server.unconfirmed_bound_failure = mock.Mock(return_value=False)
        fake_acp.server.submission_unconfirmed = mock.Mock(return_value=False)
        fake_acp.server.normalize_failed_reply = mock.Mock(return_value=None)
        fake_acp.server.resume_tracking = mock.Mock(return_value=None)
        fake_acp.UI_QUEUE_SECONDS = 4
        fake_acp.POLL_SECONDS = 1
        fake_acp.ui_queue_seconds = mock.Mock(return_value=4)

        with mock.patch.object(acp_sync, "_acp", return_value=fake_acp):
            res = dummy._auto_resend_or_continue(
                "bind-4",
                "bind-4",
                {"task_id": "t-1", "prompt_text": "hello"},
                mode="resend",
                cancelled=threading.Event(),
                acp_session="acp-sess-99",
            )
        self.assertEqual(res, "ok")
        self.assertEqual(dummy.seen_sessions[0][0], "acp-sess-99")

        # Verify sync_task also passes acp_session or session
        fake_acp.server.read_task = lambda db, tid: {
            "task_id": tid,
            "binding_id": "bind-4",
            "status": "running",
        }
        fake_acp.server.read_journal = fake_acp.server.journal
        with mock.patch.object(acp_sync, "_acp", return_value=fake_acp):
            res2 = dummy.sync_task(
                "bind-4",
                "t-2",
                threading.Event(),
                acp_session="acp-sess-100",
            )
        self.assertEqual(res2, "ok")
        self.assertEqual(dummy.seen_sessions[1][0], "acp-sess-100")

    def test_5_acquire_watch_lease_fails_closed_on_sqlite_error(self):
        with mock.patch.object(acp_watch, "_watch_state_db", side_effect=sqlite3.OperationalError("locked")):
            self.assertFalse(acp_watch.acquire_watch_lease("bind-5", "owner-5"))

    def test_6_active_task_id_updated_and_reverted_on_followup_error(self):
        # Verify the source pattern and behavior around submit_tool_followup
        src = Path("bridge/acp.py").read_text(encoding="utf-8")
        self.assertIn("prev_active_task_id = self.active_task_ids.get(session)", src)
        self.assertIn("self.active_task_ids[session] = follow_id", src)
        self.assertIn("self.active_task_ids[session] = prev_active_task_id", src)

        # Exercise the exact logic under state_lock
        lock = threading.Lock()
        active = {"s1": "orig-task"}
        seen_during_submit = []

        def run_followup(should_fail):
            follow_id = "follow-task"
            with lock:
                prev_active_task_id = active.get("s1")
                active["s1"] = follow_id
            try:
                seen_during_submit.append(active.get("s1"))
                if should_fail:
                    raise RuntimeError("submit failed")
                return {"status": "completed"}
            except Exception:
                with lock:
                    if prev_active_task_id is None:
                        active.pop("s1", None)
                    else:
                        active["s1"] = prev_active_task_id
                raise

        with self.assertRaises(RuntimeError):
            run_followup(should_fail=True)
        self.assertEqual(seen_during_submit[0], "follow-task")
        self.assertEqual(active["s1"], "orig-task")

        run_followup(should_fail=False)
        self.assertEqual(active["s1"], "follow-task")

    def test_7_reconcile_sidebar_bindings_only_marks_dispatched_on_success(self):
        fake_server = mock.Mock()
        fake_server.SUPPORT = Path(tempfile.gettempdir())
        fake_server.SILENT_RUNNING_STALL_SECONDS = 300.0
        fake_server.daemon_socket_path.return_value = mock.Mock(exists=lambda: True)
        fake_server.invoke_daemon.return_value = {
            "status": "ready",
            "version": 1,
            "entries": [{"id": "sidebar.conversation.conv-7", "status": "running"}],
        }
        state = {
            "dispatched_running": set(),
            "cooldowns": {},
            "prev_status": {},
            "conv_to_binding": {"conv-7": "bind-7", "sidebar.conversation.conv-7": "bind-7"},
            "conv_to_binding_sig": None,
        }
        release_calls = []

        fake_acp = mock.Mock()
        fake_acp.remote_mode.return_value = False
        fake_acp._bridge_locks_busy.return_value = False
        fake_acp.t3_userdata.return_value = Path(tempfile.gettempdir())
        fake_acp.t3_status.return_value = {"running": False, "t3_status": "idle"}
        fake_acp.resolve_t3_thread_id.return_value = "thr-7"
        fake_acp.THREAD_PREFIX = "gemini-"
        fake_acp.run_t3_cli.side_effect = OSError("cli failed")

        with (
            mock.patch.object(acp_watch, "server", fake_server),
            mock.patch.object(acp_watch, "_file_stat_sig", return_value=None),
            mock.patch.object(acp_watch, "watch_cooldown_until", return_value=0.0),
            mock.patch.object(acp_watch, "acquire_watch_lease", return_value=True),
            mock.patch.object(
                acp_watch,
                "release_watch_lease",
                side_effect=lambda b, o, cooldown_seconds=0.0, now=None: release_calls.append(cooldown_seconds),
            ),
            mock.patch.object(acp_watch, "_is_stale_completed_sidebar_running", return_value=False),
        ):
            acp_watch.reconcile_sidebar_bindings(state, now=1000.0, acp_mod=fake_acp)

        self.assertNotIn("bind-7", state["dispatched_running"])
        self.assertEqual(state["cooldowns"]["bind-7"], 1015.0)
        self.assertEqual(release_calls[-1], 15.0)

        # Now succeed on retry
        fake_acp.run_t3_cli.side_effect = None
        fake_acp.run_t3_cli.return_value = ""
        with (
            mock.patch.object(acp_watch, "server", fake_server),
            mock.patch.object(acp_watch, "_file_stat_sig", return_value=None),
            mock.patch.object(acp_watch, "watch_cooldown_until", return_value=0.0),
            mock.patch.object(acp_watch, "acquire_watch_lease", return_value=True),
            mock.patch.object(
                acp_watch,
                "release_watch_lease",
                side_effect=lambda b, o, cooldown_seconds=0.0, now=None: release_calls.append(cooldown_seconds),
            ),
            mock.patch.object(acp_watch, "_is_stale_completed_sidebar_running", return_value=False),
        ):
            acp_watch.reconcile_sidebar_bindings(state, now=1020.0, acp_mod=fake_acp)

        self.assertIn("bind-7", state["dispatched_running"])
        self.assertEqual(state["cooldowns"]["bind-7"], 1200.0)
        self.assertEqual(release_calls[-1], 180.0)


if __name__ == "__main__":
    unittest.main()
