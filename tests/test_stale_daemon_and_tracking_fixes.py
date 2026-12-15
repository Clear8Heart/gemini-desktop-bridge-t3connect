"""Regression tests for stale BridgeDaemon recovery, watchdog sidebar-running guard, and /sync circuit breakers."""

import contextlib
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import acp_sync
import gemini_watchdog


class WatchdogStaleDaemonAndIdleTests(unittest.TestCase):
    def _healthy_proc(self, *, uptime_hours=20.0, rss_mb=500.0, cpu_percent=5.0, overloaded=False, launcher="maclator"):
        return {
            "running": True,
            "pid": 22413,
            "uptime_hours": uptime_hours,
            "rss_mb": rss_mb,
            "cpu_percent": cpu_percent,
            "overloaded": overloaded,
            "launcher": launcher,
        }

    def test_preventive_rotation_defers_when_sidebar_has_running_conversation(self):
        proc = self._healthy_proc(uptime_hours=20.0, rss_mb=600.0, cpu_percent=8.0)
        state = {"last_restart_at": 0.0}
        decision = gemini_watchdog.evaluate_watchdog(
            proc,
            {"status": "ready", "ui_busy": False, "queued": 0, "ax_backoff_s": 0.0},
            active_task_count=0,
            frontmost_gemini=False,
            idle_seconds=600.0,
            state=state,
            now=10000.0,
            sidebar_running_count=1,
        )
        self.assertEqual(decision["action"], "defer")
        self.assertEqual(decision["reason"], "bridge_busy")
        self.assertEqual(decision["sidebar_running"], 1)

    def test_stale_daemon_binary_triggers_restart_daemon_instead_of_killing_gemini(self):
        proc = self._healthy_proc(uptime_hours=1.5, rss_mb=800.0, cpu_percent=4.0, overloaded=False)
        state = {"consecutive_unresponsive": 2, "last_restart_at": 0.0}
        decision = gemini_watchdog.evaluate_watchdog(
            proc,
            {"status": "ready", "pid": 31235, "binary_stale": True, "ax_consecutive_timeouts": 0},
            active_task_count=0,
            frontmost_gemini=False,
            idle_seconds=600.0,
            state=state,
            now=10000.0,
            daemon_health={"status": "app_unresponsive", "ax_error": -25204},
        )
        self.assertEqual(decision["action"], "restart_daemon")
        self.assertEqual(decision["reason"], "daemon_binary_stale")
        self.assertEqual(decision["state"]["last_daemon_restart_at"], 10000.0)

    def test_repeated_non_overloaded_unresponsive_restarts_switch_to_restart_daemon(self):
        proc = self._healthy_proc(uptime_hours=0.2, rss_mb=700.0, cpu_percent=3.0, overloaded=False)
        state = {
            "consecutive_unresponsive": 2,
            "consecutive_emergency_restarts": 2,
            "last_reason": "emergency_unresponsive",
            "last_restart_at": 9500.0,
            "last_daemon_restart_at": 0.0,
        }
        decision = gemini_watchdog.evaluate_watchdog(
            proc,
            {"status": "ready", "pid": 31235, "binary_stale": False, "ax_consecutive_timeouts": 0},
            active_task_count=0,
            frontmost_gemini=False,
            idle_seconds=600.0,
            state=state,
            now=10200.0,
            daemon_health={"status": "app_unresponsive", "ax_error": -25204},
        )
        self.assertEqual(decision["action"], "restart_daemon")
        self.assertEqual(decision["reason"], "daemon_ax_broken")

    def test_count_sidebar_running_counts_running_and_generating(self):
        sb = {
            "status": "ready",
            "entries": [
                {"id": "sidebar.conversation.c_1", "status": "running"},
                {"id": "sidebar.conversation.c_2", "status": "ready"},
                {"id": "sidebar.conversation.c_3", "status": "generating"},
            ],
        }
        self.assertEqual(gemini_watchdog.count_sidebar_running(sb), 2)


class LiveTrackingCircuitBreakerTests(unittest.TestCase):
    def _make_agent(self):
        agent = acp.Agent.__new__(acp.Agent)
        agent.updates = []
        agent.watched = []
        agent.update = lambda session, payload: agent.updates.append((session, payload))
        agent.ensure_background_watch = lambda binding_id: agent.watched.append(binding_id) or True
        return agent

    def test_breaks_after_consecutive_window_unavailable_reads(self):
        agent = self._make_agent()
        cancelled = threading.Event()
        fake_now = [100.0]

        def fake_monotonic():
            return fake_now[0]

        def fake_wait(timeout):
            fake_now[0] += 30.0
            return False

        cancelled.wait = fake_wait
        reads = []

        def fake_read(*args, **kwargs):
            reads.append(1)
            return {"status": "window_unavailable", "detail": "Gemini window is not visible."}

        @contextlib.contextmanager
        def fake_read_journal():
            yield None

        with (
            mock.patch.object(acp_sync.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(acp.server, "read_journal", side_effect=fake_read_journal),
            mock.patch.object(acp.server, "read_conversation", side_effect=fake_read),
            mock.patch.object(acp.server, "daemon_socket_path", return_value=Path("/nonexistent/bridge.sock")),
        ):
            out = agent._track_live_running_conversation(
                "bind-test-unavail",
                cancelled,
                acp_session="sess-1",
                title="测试会话",
            )

        self.assertEqual(len(reads), acp_sync.LIVE_TRACK_UNAVAILABLE_LIMIT)
        self.assertEqual(agent.watched, ["bind-test-unavail"])
        self.assertIn("同步诊断", out)
        self.assertIn("已退出实时追踪", out)
        # Verify final tool_call_update marked completed
        self.assertEqual(agent.updates[-1][1]["sessionUpdate"], "tool_call_update")
        self.assertEqual(agent.updates[-1][1]["status"], "completed")

    def test_breaks_after_consecutive_transient_read_errors(self):
        agent = self._make_agent()
        cancelled = threading.Event()
        fake_now = [100.0]

        def fake_monotonic():
            return fake_now[0]

        def fake_wait(timeout):
            fake_now[0] += 120.0
            return False

        cancelled.wait = fake_wait
        reads = []

        def fake_read(*args, **kwargs):
            reads.append(1)
            return {"status": "ui_deadline", "detail": "UI deadline exceeded."}

        @contextlib.contextmanager
        def fake_read_journal():
            yield None

        with (
            mock.patch.object(acp_sync.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(acp.server, "read_journal", side_effect=fake_read_journal),
            mock.patch.object(acp.server, "read_conversation", side_effect=fake_read),
            mock.patch.object(acp.server, "daemon_socket_path", return_value=Path("/nonexistent/bridge.sock")),
        ):
            out = agent._track_live_running_conversation(
                "bind-test-transient",
                cancelled,
                acp_session="sess-2",
                title="繁忙测试会话",
            )

        self.assertEqual(len(reads), acp_sync.LIVE_TRACK_TRANSIENT_LIMIT)
        self.assertEqual(agent.watched, ["bind-test-transient"])
        self.assertIn("同步诊断", out)
        self.assertEqual(agent.updates[-1][1]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
