import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "bridge") not in sys.path:
    sys.path.insert(0, str(ROOT / "bridge"))

import acp  # noqa: E402
import server  # noqa: E402


class SilentRunningStallTests(unittest.TestCase):
    def test_extract_chat_activity_sig(self):
        self.assertIsNone(acp._extract_chat_activity_sig(None))
        self.assertIsNone(acp._extract_chat_activity_sig({}))
        self.assertIsNone(acp._extract_chat_activity_sig({"chat_updated_at": 0}))
        sig1 = acp._extract_chat_activity_sig(
            {"chat_updated_at": 1700000000.1234, "chat_total_bytes": 1200, "chat_assistant_turns": 3}
        )
        sig2 = acp._extract_chat_activity_sig(
            {"chat_updated_at": 1700000005.0, "chat_total_bytes": 1450, "chat_assistant_turns": 3}
        )
        sig3 = acp._extract_chat_activity_sig(
            {"_chat_updated_at": 1700000005.0, "_chat_total_bytes": 1450, "_chat_assistant_turns": 3}
        )
        self.assertEqual(sig1, (1700000000.123, 1200, 3))
        self.assertNotEqual(sig1, sig2)
        self.assertEqual(sig2, sig3)

    def test_should_probe_silent_running_stall_thresholds(self):
        # Neither side silent enough
        self.assertFalse(acp._should_probe_silent_running_stall(1000.0, 500.0, 400.0, threshold=900))
        # ChatStore silent, but local tracking just saw activity
        self.assertFalse(acp._should_probe_silent_running_stall(1000.0, 950.0, 1200.0, threshold=900))
        # Local tracking silent, but ChatStore recently updated
        self.assertFalse(acp._should_probe_silent_running_stall(2000.0, 1000.0, 120.0, threshold=900))
        # Missing chat_silent_seconds
        self.assertFalse(acp._should_probe_silent_running_stall(2000.0, 1000.0, None, threshold=900))
        # Both silent >= threshold
        self.assertTrue(acp._should_probe_silent_running_stall(2000.0, 1000.0, 900.0, threshold=900))

    def test_should_probe_respects_waiting_for_user_and_tool_running(self):
        # Waiting for user confirmation/elicitation never triggers silent stall
        self.assertFalse(
            acp._should_probe_silent_running_stall(
                10000.0, 1000.0, 9000.0, threshold=900, waiting_for_user=True
            )
        )
        # Active tool doubles the grace window (2x threshold)
        self.assertFalse(
            acp._should_probe_silent_running_stall(
                2200.0, 1000.0, 1200.0, threshold=900, tool_running=True
            )
        )
        self.assertTrue(
            acp._should_probe_silent_running_stall(
                2900.0, 1000.0, 1850.0, threshold=900, tool_running=True
            )
        )

    def test_mark_silent_running_stall_updates_active_task_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "SUPPORT", Path(tmp)):
                with server.journal(wait_seconds=2) as db:
                    server.save(
                        db,
                        {
                            "task_id": "acp-stall-1",
                            "status": "running",
                            "phase": "waiting_for_reply",
                        },
                    )
                    server.save(
                        db,
                        {
                            "task_id": "acp-done-1",
                            "status": "completed",
                            "phase": "done",
                        },
                    )
                res = acp._mark_silent_running_stall("acp-stall-1", 1020.0)
                self.assertEqual(res["status"], "task_failed")
                self.assertEqual(res["code"], "gemini_silent_running_stall")
                self.assertIn("17 分钟", res["detail"])

                with server.journal(wait_seconds=2) as db:
                    updated = server.read_task(db, "acp-stall-1")
                    done = server.read_task(db, "acp-done-1")
                self.assertEqual(updated["status"], "task_failed")
                self.assertEqual(updated["code"], "gemini_silent_running_stall")
                self.assertEqual(done["status"], "completed")

                # Calling on already terminal task must not overwrite it
                acp._mark_silent_running_stall("acp-done-1", 1020.0)
                with server.journal(wait_seconds=2) as db:
                    done_after = server.read_task(db, "acp-done-1")
                self.assertEqual(done_after["status"], "completed")

    def test_has_live_blocking_running_task_exempts_silent_stalled_task(self):
        now = 1700005000.0
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "SUPPORT", Path(tmp)), mock.patch.object(
                server, "daemon_socket_path", return_value=Path(tmp) / "bridge.sock"
            ):
                (Path(tmp) / "bridge.sock").write_text("")
                with server.journal(wait_seconds=2) as db:
                    server.save(
                        db,
                        {
                            "task_id": "acp-other",
                            "status": "running",
                            "conversation_id": "sidebar.conversation.c_stalled",
                            "updated_at": now - 10.0,
                            "expires_at": now + 3600.0,
                        },
                    )
                    # Stalled > threshold: should NOT block recovery
                    with mock.patch.object(
                        server,
                        "invoke_daemon",
                        return_value={
                            "status": "ready",
                            "window_found": True,
                            "age_s": 1.0,
                            "entries": [
                                {
                                    "id": "sidebar.conversation.c_stalled",
                                    "status": "running",
                                    "chat_silent_seconds": float(server.SILENT_RUNNING_STALL_SECONDS) + 60.0,
                                }
                            ],
                        },
                    ):
                        self.assertFalse(server._has_live_blocking_running_task(db, "acp-self", now))

                    # Freshly active (< threshold): MUST still block recovery
                    with mock.patch.object(
                        server,
                        "invoke_daemon",
                        return_value={
                            "status": "ready",
                            "window_found": True,
                            "age_s": 1.0,
                            "entries": [
                                {
                                    "id": "sidebar.conversation.c_stalled",
                                    "status": "running",
                                    "chat_silent_seconds": 30.0,
                                }
                            ],
                        },
                    ):
                        self.assertTrue(server._has_live_blocking_running_task(db, "acp-self", now))

    def test_get_result_force_lookup_passes_bypass_sidebar_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "SUPPORT", Path(tmp)):
                with server.journal(wait_seconds=2) as db:
                    server.save(
                        db,
                        {
                            "task_id": "acp-probe-1",
                            "status": "running",
                            "mode": "task",
                            "marker": "m-1",
                            "conversation_id": "sidebar.conversation.c_probe",
                            "turn_observed": True,
                            "expires_at": 2000000000.0,
                        },
                    )
                captured = {}

                def fake_invoke(action, budget, **kwargs):
                    captured["action"] = action
                    captured["kwargs"] = kwargs
                    return {"status": "running", "turn_observed": True}

                with mock.patch.object(server, "invoke", side_effect=fake_invoke):
                    server.get_result("acp-probe-1", force_lookup=True, use_watch_snapshot=False)
                self.assertEqual(captured.get("action"), "query")
                self.assertTrue(captured.get("kwargs", {}).get("bypassSidebarCache"))

    def test_mark_silent_running_stall_includes_partial_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "SUPPORT", Path(tmp)):
                res = acp._mark_silent_running_stall(
                    "acp-sample-1", 960.0, partial_sample="已完成调研票 01-03，正在汇总 PRD 章节。"
                )
                self.assertIn("停滞前最后可读进展", res["detail"])
                self.assertIn("已完成调研票 01-03", res["detail"])

    def test_maybe_auto_stop_stale_composer_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "bridge.sock"
            sock.write_text("")
            with mock.patch.object(server, "daemon_socket_path", return_value=sock):
                # Truly busy (silent 15s) -> must NOT stop
                with mock.patch.object(
                    server, "daemon_watch_snapshot", return_value={"chat_silent_seconds": 15.0}
                ), mock.patch.object(server, "invoke") as m_invoke:
                    stopped, silent_s = acp._maybe_auto_stop_stale_composer_busy(
                        "b-1", conv_id="sidebar.conversation.c_live", threshold=900
                    )
                    self.assertFalse(stopped)
                    self.assertEqual(silent_s, 15.0)
                    m_invoke.assert_not_called()

                # Stale (silent 1200s) -> MUST stop and return True
                with mock.patch.object(
                    server, "daemon_watch_snapshot", return_value={"chat_silent_seconds": 1200.0}
                ), mock.patch.object(
                    server, "invoke", return_value={"status": "stopped"}
                ) as m_invoke:
                    stopped, silent_s = acp._maybe_auto_stop_stale_composer_busy(
                        "b-1", conv_id="sidebar.conversation.c_stale", threshold=900
                    )
                    self.assertTrue(stopped)
                    self.assertEqual(silent_s, 1200.0)
                    m_invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
