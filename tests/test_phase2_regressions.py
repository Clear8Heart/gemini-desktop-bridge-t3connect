#!/usr/bin/env python3
"""Phase 2 regression tests for WatchHub convergence, 3-tier doctor health, and watchdog anti-false-kill."""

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
import doctor  # noqa: E402
import gemini_watchdog as wd  # noqa: E402
import server  # noqa: E402


class Phase2RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def test_doctor_three_tier_health_and_no_shared_folders_probe(self):
        with mock.patch.object(doctor, "check_daemon_socket", return_value={"ok": True, "path": "/tmp/bridge.sock"}), \
             mock.patch.object(doctor, "check_daemon_ping", return_value={"ok": True, "status": "ready", "ax_backoff_s": 0.0}), \
             mock.patch.object(doctor, "check_gemini_process", return_value={"running": False, "overloaded": False, "warnings": []}):
            r_unhealthy = doctor.collect_report()
        self.assertEqual(r_unhealthy["health"], "unhealthy")
        self.assertFalse(r_unhealthy["ok"])
        self.assertIn("gemini_not_running", r_unhealthy["health_reasons"])

        with mock.patch.object(doctor, "check_daemon_socket", return_value={"ok": True, "path": "/tmp/bridge.sock"}), \
             mock.patch.object(doctor, "check_daemon_ping", return_value={"ok": True, "status": "ready", "ax_backoff_s": 0.0}), \
             mock.patch.object(doctor, "check_gemini_process", return_value={"running": True, "pid": 1, "overloaded": True, "warnings": ["high_cpu"]}):
            r_overloaded = doctor.collect_report()
        self.assertEqual(r_overloaded["health"], "degraded")
        self.assertFalse(r_overloaded["ok"])
        self.assertIn("gemini_overloaded", r_overloaded["health_reasons"])

        with mock.patch.object(doctor, "check_daemon_socket", return_value={"ok": True, "path": "/tmp/bridge.sock"}), \
             mock.patch.object(doctor, "check_daemon_ping", return_value={"ok": True, "status": "ready", "ax_backoff_s": 4.5}), \
             mock.patch.object(doctor, "check_gemini_process", return_value={"running": True, "pid": 1, "overloaded": False, "warnings": []}):
            r_backoff = doctor.collect_report()
        self.assertEqual(r_backoff["health"], "degraded")
        self.assertTrue(r_backoff["ok"])
        self.assertIn("ax_backoff_active", r_backoff["health_reasons"])

        with mock.patch.object(server, "invoke", side_effect=[{"status": "ready"}, {"models": [{"id": "m1"}]}]) as inv:
            probes = doctor.check_ui_contract()
        self.assertEqual(set(probes.keys()), {"snapshot", "models"})
        self.assertEqual(inv.call_count, 2)

    def test_watchdog_defers_during_winmac_active_task_or_ax_backoff(self):
        maclator_wedged = {
            "running": True, "pid": 100, "launcher": "maclator",
            "cpu_percent": 98.0, "rss_mb": 900.0, "uptime_hours": 3.0, "overloaded": True,
        }
        wedged_ping = {"ui_busy": False, "queued": 0, "ax_consecutive_timeouts": 3, "ax_backoff_s": 0.0}

        # win-mac (maclator) with active task must NOT be killed by emergency_freeze
        r1 = wd.evaluate_watchdog(maclator_wedged, wedged_ping, 1, False, None, {}, 20000)
        r2 = wd.evaluate_watchdog(maclator_wedged, wedged_ping, 1, False, None, r1["state"], 20060)
        self.assertEqual(r2["action"], "defer")
        self.assertEqual(r2["reason"], "active_task_or_ax_backoff")

        # Any host in ax_backoff must NOT be killed by emergency_freeze
        native_wedged = dict(maclator_wedged, launcher="native")
        backoff_ping = dict(wedged_ping, ax_backoff_s=6.0)
        b1 = wd.evaluate_watchdog(native_wedged, backoff_ping, 0, False, None, {}, 30000)
        b2 = wd.evaluate_watchdog(native_wedged, backoff_ping, 0, False, None, b1["state"], 30060)
        self.assertEqual(b2["action"], "defer")
        self.assertEqual(b2["reason"], "active_task_or_ax_backoff")

        # Active EMFILE crash still allows recovery even in protected window
        emfile_ping = {"ui_busy": False, "queued": 0, "ax_consecutive_timeouts": 0, "ax_backoff_s": 6.0}
        e1 = wd.evaluate_watchdog(maclator_wedged, emfile_ping, 1, False, None, {}, 40000, open_fds=4200, emfile_errors=3)
        e2 = wd.evaluate_watchdog(maclator_wedged, emfile_ping, 1, False, None, e1["state"], 40060, open_fds=4300, emfile_errors=5)
        self.assertEqual(e2["action"], "restart")
        self.assertEqual(e2["reason"], "emergency_fd_exhaustion")

        # Sustained hard deadlock (freeze + app_unresponsive for hard_freeze_override_ticks)
        # must break out of the protected_window Catch-22 instead of deferring forever.
        deadlock_ping = dict(wedged_ping, ax_backoff_s=8.0)
        unresp_health = {"status": "app_unresponsive"}
        state = {}
        for tick in range(4):
            res = wd.evaluate_watchdog(
                maclator_wedged, deadlock_ping, 2, False, None, state, 50000 + tick * 60,
                daemon_health=unresp_health,
            )
            state = res["state"]
            if tick >= 1:
                self.assertEqual(res["action"], "defer")
                self.assertEqual(res["reason"], "active_task_or_ax_backoff")
        res5 = wd.evaluate_watchdog(
            maclator_wedged, deadlock_ping, 2, False, None, state, 50000 + 4 * 60,
            daemon_health=unresp_health,
        )
        self.assertEqual(res5["action"], "restart")
        self.assertEqual(res5["reason"], "emergency_freeze")

    def test_live_running_tracking_uses_watchhub_snapshot_without_ax_read(self):
        binding = "gemini-" + "f" * 24
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_watch1",
                "title": "WatchHub 测试",
                "messages": [{"role": "user", "text": "长任务"}],
                "sync_cursor": [{"role": "user", "text": "长任务"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            })
        server.DAEMON_SOCK.write_text("", encoding="utf-8")

        agent = acp.Agent()
        cancelled = threading.Event()
        watch_seq = [
            {"status": "ready", "version": 4, "payload": {"status": "running", "phase": "generating"}},
            {"status": "ready", "version": 5, "payload": {"status": "completed", "reply": "WatchHub 推送的最终回复"}},
        ]

        def fake_read(bid, **_kwargs):
            with server.journal() as db:
                rec = server.binding(db, bid)
                rec["messages"] = [
                    {"role": "user", "text": "长任务"},
                    {"role": "assistant", "text": "WatchHub 推送的最终回复"},
                ]
                server.save_conversation(db, rec)
            return {"status": "ready", "title": "WatchHub 测试", "messages": rec["messages"]}

        with mock.patch.object(cancelled, "wait", return_value=False), \
             mock.patch.object(server, "daemon_watch_snapshot", side_effect=watch_seq) as watch_mock, \
             mock.patch.object(server, "read_conversation", side_effect=fake_read) as read_mock:
            out = agent._track_live_running_conversation(binding, cancelled, title="WatchHub 测试")

        self.assertIn("WatchHub 推送的最终回复", out)
        # Tick 1 (running) skipped AX read; Tick 2 (completed) triggered authoritative read_conversation once.
        self.assertEqual(watch_mock.call_count, 2)
        read_mock.assert_called_once()
        with server.read_journal() as db:
            saved = server.binding(db, binding)
        self.assertEqual(len(saved.get("sync_cursor") or []), 2)

    def test_wait_for_previous_turn_enables_watch_snapshot_when_daemon_present(self):
        server.DAEMON_SOCK.write_text("", encoding="utf-8")
        frames = []
        agent = acp.Agent(frames.append)
        cancelled = threading.Event()
        with mock.patch.object(acp, "wait_to_poll", return_value=True), \
             mock.patch.object(server, "get_result", return_value={"status": "completed", "reply": ""}) as gr:
            ok = agent.wait_for_previous_turn("s1", {"toolCallId": "t1"}, "acp-prev", time.monotonic() + 10, cancelled)
        self.assertTrue(ok)
        self.assertTrue(gr.call_args.kwargs.get("use_watch_snapshot"))


if __name__ == "__main__":
    unittest.main()
