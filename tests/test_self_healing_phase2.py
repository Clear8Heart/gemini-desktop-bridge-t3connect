"""Phase 2 self-healing tests: retryable submit backoff, BridgeGate watchdog-restarting, tiered cooldowns, nudge, and screen-lock wake."""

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

import bridge_gate
import gemini_watchdog
import server


class Phase2SelfHealingTests(unittest.TestCase):
    def setUp(self):
        bridge_gate.reset_caches()

    def test_watchdog_restarting_marker_blocks_gate_until_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            self.assertIsNone(bridge_gate.read_watchdog_restarting(support))
            gemini_watchdog.write_restarting_marker("emergency_freeze", phase="restarting", expected_seconds=25.0, support_dir=support)
            info = bridge_gate.read_watchdog_restarting(support)
            self.assertIsNotNone(info)
            self.assertEqual(info["phase"], "restarting")
            self.assertEqual(info["reason"], "emergency_freeze")
            # Stale marker (>90s old) is ignored
            self.assertIsNone(bridge_gate.read_watchdog_restarting(support, now=info["started_at"] + 100.0))
            gemini_watchdog.clear_restarting_marker(support_dir=support)
            self.assertIsNone(bridge_gate.read_watchdog_restarting(support))

    def test_watchdog_tiered_cooldowns_and_nudge(self):
        proc = {"running": True, "pid": 1234, "cpu_percent": 150.0, "rss_mb": 900.0, "uptime_hours": 5.0, "overloaded": True}
        ping = {"ax_consecutive_timeouts": 4, "ax_backoff_s": 0.0}
        # First emergency restart at t=1000
        state = {"consecutive_freeze": 1, "last_restart_at": 0.0, "consecutive_emergency_restarts": 0}
        dec1 = gemini_watchdog.evaluate_watchdog(proc, ping, 0, False, 300, state, 1000.0)
        self.assertEqual(dec1["action"], "restart")
        self.assertEqual(dec1["state"]["consecutive_emergency_restarts"], 1)

        # At t=1100 (100s < 180s emergency cooldown): blocked by cooldown
        st2 = dict(dec1["state"], consecutive_freeze=2)
        dec_cd = gemini_watchdog.evaluate_watchdog(proc, ping, 0, False, 300, st2, 1100.0)
        self.assertEqual(dec_cd["action"], "noop")
        self.assertEqual(dec_cd["reason"], "cooldown")

        # At t=1200 (200s >= 180s emergency cooldown): allowed for 2nd emergency restart
        dec2 = gemini_watchdog.evaluate_watchdog(proc, ping, 0, False, 300, st2, 1200.0)
        self.assertEqual(dec2["action"], "restart")
        self.assertEqual(dec2["state"]["consecutive_emergency_restarts"], 2)

        # After 2 consecutive emergency restarts, emergency cooldown backs off to 600s
        st3 = dict(dec2["state"], consecutive_freeze=2)
        dec3_cd = gemini_watchdog.evaluate_watchdog(proc, ping, 0, False, 300, st3, 1500.0)
        self.assertEqual(dec3_cd["action"], "noop")
        self.assertEqual(dec3_cd["reason"], "cooldown")

        # Nudge triggers emergency restart once cooldown elapsed
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            bridge_gate.write_watchdog_nudge(support, reason="window_unavailable")
            nudge = gemini_watchdog.read_and_consume_nudge(support_dir=support)
            self.assertIsNotNone(nudge)
            self.assertEqual(nudge["reason"], "window_unavailable")
            self.assertIsNone(gemini_watchdog.read_and_consume_nudge(support_dir=support))
            dec_nudge = gemini_watchdog.evaluate_watchdog(
                {"running": True, "pid": 1234, "cpu_percent": 5.0, "rss_mb": 300.0, "uptime_hours": 1.0, "overloaded": False},
                {}, 1, False, 0, {"last_restart_at": 0.0}, 2000.0, nudge=nudge,
            )
            self.assertEqual(dec_nudge["action"], "restart")
            self.assertEqual(dec_nudge["reason"], "emergency_nudge")

    def test_pre_submit_retry_4x_backoff_and_screen_lock_short_circuit(self):
        calls = []

        def fake_invoke(action, budget, **kwargs):
            calls.append(action)
            if len(calls) < 4:
                return {"status": "mode_missing", "may_have_submitted": False}
            return {"status": "running", "turn_observed": True}

        with mock.patch.object(server, "invoke", side_effect=fake_invoke), \
             mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(server.time, "sleep"):
            res = server.invoke_with_foreground_recovery("submit", 60, mode="task", message="hi")
        self.assertEqual(res["status"], "running")
        self.assertEqual(len(calls), 4)

        # Screen lock short-circuit on window_unavailable
        with mock.patch.object(server, "invoke", return_value={"status": "window_unavailable", "may_have_submitted": False}), \
             mock.patch.object(bridge_gate, "wake_display_and_app", return_value={"woke": True, "opened": False, "screen_locked": True}):
            res_locked = server.invoke_with_foreground_recovery("submit", 60, mode="task", message="hi")
        self.assertEqual(res_locked["status"], "screen_locked")
        self.assertIs(res_locked["may_have_submitted"], False)

    def test_wait_for_mcp_registration_ready_respects_watchdog_marker_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            gemini_watchdog.write_restarting_marker("emergency_freeze", phase="restarting", expected_seconds=25.0, support_dir=support)
            cancel = threading.Event()
            cancel.set()
            with mock.patch.object(server, "SUPPORT", support), \
                 mock.patch.object(server, "_has_custom_local_mcp_servers", return_value=False):
                waited_ms = server.wait_for_mcp_registration_ready(cancelled=cancel)
            self.assertLess(waited_ms, 1000)

    def test_app_unresponsive_and_watchdog_restarting_retried_and_files_default_unsafe(self):
        # app_unresponsive must be in PRE_SUBMIT_RETRYABLE_STATUSES and trigger wake + retry
        self.assertIn("app_unresponsive", server.PRE_SUBMIT_RETRYABLE_STATUSES)
        self.assertIn("watchdog_restarting", server.PRE_SUBMIT_RETRYABLE_STATUSES)
        calls = []

        def fake_invoke(action, budget, **kwargs):
            calls.append(action)
            if len(calls) == 1:
                return {"status": "app_unresponsive", "may_have_submitted": False}
            return {"status": "running", "turn_observed": True}

        with mock.patch.object(server, "invoke", side_effect=fake_invoke), \
             mock.patch.object(bridge_gate, "wake_display_and_app", return_value={"woke": True, "opened": True, "screen_locked": False}), \
             mock.patch.object(server.time, "sleep"):
            res = server.invoke_with_foreground_recovery("submit", 60, mode="task", message="hi")
        self.assertEqual(res["status"], "running")
        self.assertEqual(len(calls), 2)

        # When files are present and retry_safe is omitted, do not blindly replay submission
        file_calls = []

        def fake_file_invoke(action, budget, **kwargs):
            file_calls.append(action)
            return {"status": "composer_changed", "may_have_submitted": False}

        with mock.patch.object(server, "invoke", side_effect=fake_file_invoke), \
             mock.patch.object(server.time, "sleep"):
            res_files = server.invoke_with_foreground_recovery(
                "submit", 60, mode="task", message="hi", files=["/tmp/example.txt"]
            )
        self.assertEqual(res_files["status"], "composer_changed")
        self.assertEqual(len(file_calls), 1)

    def test_wake_display_uses_1s_caffeinate_and_respects_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        with mock.patch("subprocess.run") as run_mock:
            res = bridge_gate.wake_display_and_app(cancelled=cancel)
        self.assertEqual(res, {"woke": False, "opened": False, "screen_locked": False})
        run_mock.assert_not_called()

        seen_cmds = []

        def fake_run(cmd, **_kwargs):
            seen_cmds.append(cmd)
            return mock.Mock(returncode=0, stdout="")

        with mock.patch("subprocess.run", side_effect=fake_run), \
             mock.patch.object(bridge_gate, "is_screen_locked", return_value=False):
            blocked = bridge_gate.wake_display_and_app(timeout=3.0)
            self.assertEqual(blocked, {"woke": False, "opened": False, "screen_locked": False})
            self.assertEqual(seen_cmds, [])
            res_ok = bridge_gate.wake_display_and_app(timeout=3.0, allow_foreground=True)
        self.assertTrue(res_ok["woke"])
        self.assertTrue(res_ok["opened"])
        self.assertIn(["/usr/bin/caffeinate", "-u", "-t", "1"], seen_cmds)

    def test_watchdog_startup_grace_and_proactive_fd_rotation(self):
        # Cold-start uptime=0.0h should enter startup_grace instead of counting toward emergency_freeze
        proc_cold = {"running": True, "pid": 1234, "overloaded": True, "cpu_percent": 105.0, "rss_mb": 600.0, "uptime_hours": 0.0, "launcher": "maclator"}
        ping_wedged = {"ax_consecutive_timeouts": 5, "ui_busy": False, "queued": 0}
        d_cold = gemini_watchdog.evaluate_watchdog(
            proc_cold, ping_wedged, 0, False, 300.0, {"consecutive_freeze": 1}, now=1000.0,
            daemon_health={"status": "app_unresponsive"},
        )
        self.assertEqual(d_cold["action"], "noop")
        self.assertEqual(d_cold["reason"], "startup_grace")
        self.assertEqual(d_cold["state"]["consecutive_freeze"], 0)

        # Idle proactive FD rotation triggers at 1500 FDs (before 3500 emergency kill)
        proc_fd = {"running": True, "pid": 1234, "overloaded": False, "cpu_percent": 5.0, "rss_mb": 700.0, "uptime_hours": 1.5, "launcher": "maclator"}
        d_fd = gemini_watchdog.evaluate_watchdog(
            proc_fd, {"ax_consecutive_timeouts": 0, "ui_busy": False, "queued": 0},
            0, False, 300.0, {}, now=5000.0, open_fds=1600,
        )
        self.assertEqual(d_fd["action"], "restart")
        self.assertEqual(d_fd["reason"], "idle_rotation_fd_leak")

    def test_watchdog_maclator_rss_baseline_and_override(self):
        idle_ping = {"ax_consecutive_timeouts": 0, "ui_busy": False, "queued": 0}
        # 1600MB on maclator is normal baseline -> healthy, no rotation
        proc_maclator_normal = {
            "running": True, "pid": 1234, "overloaded": False,
            "cpu_percent": 5.0, "rss_mb": 1600.0, "uptime_hours": 3.0, "launcher": "maclator",
        }
        d_normal = gemini_watchdog.evaluate_watchdog(
            proc_maclator_normal, idle_ping, 0, False, 300.0, {}, now=5000.0,
        )
        self.assertEqual(d_normal["action"], "noop")
        self.assertEqual(d_normal["reason"], "healthy")

        # 2500MB on maclator exceeds maclator_rss_rotate_mb (2400MB) -> idle_rotation_memory
        proc_maclator_high = dict(proc_maclator_normal, rss_mb=2500.0)
        d_high = gemini_watchdog.evaluate_watchdog(
            proc_maclator_high, idle_ping, 0, False, 300.0, {}, now=5000.0,
        )
        self.assertEqual(d_high["action"], "restart")
        self.assertEqual(d_high["reason"], "idle_rotation_memory")

        # Explicit policy override on rss_rotate_mb still applies to maclator
        d_override = gemini_watchdog.evaluate_watchdog(
            proc_maclator_normal, idle_ping, 0, False, 300.0, {}, now=5000.0,
            policy={"rss_rotate_mb": 1500.0},
        )
        self.assertEqual(d_override["action"], "restart")
        self.assertEqual(d_override["reason"], "idle_rotation_memory")

        # Native launcher keeps 1200MB threshold
        proc_native_high = dict(proc_maclator_normal, launcher="native", rss_mb=1300.0)
        d_native = gemini_watchdog.evaluate_watchdog(
            proc_native_high, idle_ping, 0, False, 300.0, {}, now=5000.0,
        )
        self.assertEqual(d_native["action"], "restart")
        self.assertEqual(d_native["reason"], "idle_rotation_memory")

    def test_trim_maclator_log_trims_both_stdout_and_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_log = Path(tmp) / "maclator-gemini.log"
            err_log = Path(tmp) / "maclator-gemini.stderr.log"
            out_log.write_bytes(b"a" * 2048)
            err_log.write_bytes(b"b" * 2048)
            with (
                mock.patch.object(gemini_watchdog, "MACLATOR_LOG_PATH", out_log),
                mock.patch.object(gemini_watchdog, "MACLATOR_STDERR_LOG_PATH", err_log),
                mock.patch.object(gemini_watchdog, "log_line"),
            ):
                gemini_watchdog.trim_maclator_log(max_bytes=1024)
            self.assertEqual(out_log.stat().st_size, 0)
            self.assertEqual(err_log.stat().st_size, 0)

    def test_restart_gemini_maclator_bootouts_before_offline_maintenance(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            res = mock.Mock()
            res.returncode = 0
            return res

        def fake_kill(pid, sig):
            calls.append(("kill", pid, sig))
            if sig == 0:
                raise ProcessLookupError()

        with (
            mock.patch.object(gemini_watchdog.subprocess, "run", side_effect=fake_run),
            mock.patch.object(gemini_watchdog.os, "kill", side_effect=fake_kill),
            mock.patch.object(gemini_watchdog, "maintain_offline_chat_store", side_effect=lambda: calls.append("maintain")),
            mock.patch.object(gemini_watchdog.time, "sleep"),
        ):
            gemini_watchdog.restart_gemini(12345, launcher="maclator")

        self.assertEqual(calls[0][:2], ["/bin/launchctl", "bootout"])
        self.assertIn("maintain", calls)
        maintain_idx = calls.index("maintain")
        self.assertLess(0, maintain_idx)
        self.assertEqual(calls[-1][:2], ["/bin/launchctl", "bootstrap"])

    def test_watchdog_breaks_deadlock_on_overloaded_unresponsive_and_ui_deadline(self):
        maclator_wedged = {
            "running": True, "pid": 36902, "launcher": "maclator",
            "cpu_percent": 103.5, "rss_mb": 940.0, "uptime_hours": 1.4, "overloaded": True,
        }
        # 1) ui_deadline counts as stalled_busy and breaks protected_window at hard_freeze_override_ticks
        deadline_ping = {
            "ui_busy": True, "queued": 2, "ax_consecutive_timeouts": 0, "ax_backoff_s": 0.0,
            "last_action_status": "ui_deadline", "last_action_ms": 12974,
        }
        state = {}
        for tick in range(4):
            res = gemini_watchdog.evaluate_watchdog(
                maclator_wedged, deadline_ping, 3, False, None, state, 60000 + tick * 60,
                daemon_health={"status": "ready"},
            )
            state = res["state"]
            if tick >= 2:
                self.assertEqual(res["action"], "defer")
                self.assertEqual(res["reason"], "active_task_or_ax_backoff")
        res5 = gemini_watchdog.evaluate_watchdog(
            maclator_wedged, deadline_ping, 3, False, None, state, 60000 + 4 * 60,
            daemon_health={"status": "ready"},
        )
        self.assertEqual(res5["action"], "restart")
        self.assertEqual(res5["reason"], "emergency_stalled_ui")

        # 2) Single lucky 'ready' probe during overloaded ui_deadline storm decays unresponsive by 1, not 0,
        #    and sustained overloaded app_unresponsive breaks protected_window even when consecutive_freeze == 0.
        unresp = {"status": "app_unresponsive"}
        ready = {"status": "ready"}
        mild_ping = {
            "ui_busy": True, "queued": 1, "ax_consecutive_timeouts": 0, "ax_backoff_s": 0.0,
            "last_action_status": "ui_deadline", "last_action_ms": 4000,  # below stalled_busy_action_ms
        }
        st = {}
        for tick in range(3):
            r = gemini_watchdog.evaluate_watchdog(maclator_wedged, mild_ping, 3, False, None, st, 70000 + tick * 60, daemon_health=unresp)
            st = r["state"]
        self.assertEqual(st["consecutive_unresponsive"], 3)
        # Lucky single ready probe during overloaded ui_deadline storm decays 3 -> 2
        r_lucky = gemini_watchdog.evaluate_watchdog(maclator_wedged, mild_ping, 3, False, None, st, 70180, daemon_health=ready)
        self.assertEqual(r_lucky["state"]["consecutive_unresponsive"], 2)
        st = r_lucky["state"]
        # 3 more unresponsive ticks reach 5 -> breaks protected_window via emergency_unresponsive
        for i in range(2):
            r = gemini_watchdog.evaluate_watchdog(maclator_wedged, mild_ping, 3, False, None, st, 70240 + i * 60, daemon_health=unresp)
            st = r["state"]
            self.assertEqual(r["action"], "defer")
        r_break = gemini_watchdog.evaluate_watchdog(maclator_wedged, mild_ping, 3, False, None, st, 70360, daemon_health=unresp)
        self.assertEqual(r_break["action"], "restart")
        self.assertEqual(r_break["reason"], "emergency_unresponsive")

        # 3) If freeze_ticks >= 2 AND unresponsive_ticks >= 5 while overloaded, Trigger B1 must NOT
        #    shadow Trigger B3 with defer (caught in live win-mac log at freeze=2, unresponsive=6).
        freeze_ping = {"ui_busy": True, "queued": 1, "ax_consecutive_timeouts": 3, "ax_backoff_s": 2.0}
        r_shadow = gemini_watchdog.evaluate_watchdog(
            maclator_wedged, freeze_ping, 3, False, None,
            {"consecutive_freeze": 1, "consecutive_unresponsive": 5}, 80000, daemon_health=unresp,
        )
        self.assertEqual(r_shadow["action"], "restart")
        self.assertEqual(r_shadow["reason"], "emergency_freeze")

    def test_maintain_offline_chat_store_vacuums_bloated_db_with_cadence_and_disk_guard(self):
        import sqlite3
        from collections import namedtuple
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Gemini"
            user_dir = root / "user1"
            user_dir.mkdir(parents=True)
            db_path = user_dir / "ChatInfo2.store"
            stamp_path = Path(tmp) / "watchdog-vacuum.json"
            logs = []

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("CREATE TABLE blob_t (id INTEGER PRIMARY KEY, payload BLOB);")
            payload = b"x" * 65536
            conn.executemany("INSERT INTO blob_t (payload) VALUES (?);", [(payload,) for _ in range(30)])
            conn.commit()
            conn.execute("DELETE FROM blob_t WHERE id > 1;")
            conn.commit()
            conn.close()

            bloated_size = db_path.stat().st_size
            self.assertGreater(bloated_size, 500_000)

            # 1) Low disk space skips VACUUM safely.
            with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append), \
                 mock.patch.object(gemini_watchdog.shutil, "disk_usage", return_value=DiskUsage(10**9, 10**9 - 1000, 1000)):
                gemini_watchdog.maintain_offline_chat_store(
                    min_wal_bytes=10**9, cache_root=root,
                    policy={"vacuum_min_mb": 0.1, "vacuum_interval_days": 7.0},
                    now=1_000_000.0, stamp_path=stamp_path,
                )
            self.assertTrue(any("SQLITE_VACUUM_SKIP" in l and "low_disk_space" in l for l in logs))
            self.assertFalse(stamp_path.exists())

            # 2) Sufficient free space runs VACUUM, shrinks DB, and writes timestamp stamp.
            logs.clear()
            with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append), \
                 mock.patch.object(gemini_watchdog.shutil, "disk_usage", return_value=DiskUsage(10**10, 10**9, 9 * 10**9)):
                gemini_watchdog.maintain_offline_chat_store(
                    min_wal_bytes=10**9, cache_root=root,
                    policy={"vacuum_min_mb": 0.1, "vacuum_interval_days": 7.0},
                    now=1_000_000.0, stamp_path=stamp_path,
                )
            self.assertTrue(any("SQLITE_VACUUM " in l for l in logs))
            self.assertLess(db_path.stat().st_size, bloated_size // 2)
            self.assertTrue(stamp_path.is_file())

            # 3) Second run within 7 days is rate-limited (no VACUUM).
            logs.clear()
            with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append), \
                 mock.patch.object(gemini_watchdog.shutil, "disk_usage", return_value=DiskUsage(10**10, 10**9, 9 * 10**9)):
                gemini_watchdog.maintain_offline_chat_store(
                    min_wal_bytes=10**9, cache_root=root,
                    policy={"vacuum_min_mb": 0.01, "vacuum_interval_days": 7.0},
                    now=1_000_000.0 + 3 * 86400.0, stamp_path=stamp_path,
                )
            self.assertFalse(any("SQLITE_VACUUM " in l for l in logs))

    def test_maintain_offline_chat_store_prunes_coredata_history_and_rolls_back_on_error(self):
        import sqlite3
        from collections import namedtuple
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Gemini"
            user_dir = root / "user1"
            user_dir.mkdir(parents=True)
            db_path = user_dir / "ChatInfo2.store"
            stamp_path = Path(tmp) / "watchdog-vacuum.json"
            logs = []

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("CREATE TABLE ZCHATMESSAGESTOREDMODEL (Z_PK INTEGER PRIMARY KEY, ZTEXT TEXT);")
            conn.execute("CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME VARCHAR, Z_MAX INTEGER);")
            conn.execute("CREATE TABLE ATRANSACTION (Z_PK INTEGER PRIMARY KEY, ZTIMESTAMP FLOAT, ZAUTHOR VARCHAR);")
            conn.execute("CREATE TABLE ACHANGE (Z_PK INTEGER PRIMARY KEY, ZTRANSACTIONID INTEGER, ZCOLUMNS BLOB);")
            conn.execute("CREATE INDEX ACHANGE_ZTRANSACTIONID_INDEX ON ACHANGE (ZTRANSACTIONID);")
            conn.execute("INSERT INTO ZCHATMESSAGESTOREDMODEL VALUES (1, 'hello'), (2, 'world');")
            conn.execute("INSERT INTO Z_PRIMARYKEY VALUES (16002, 'TRANSACTION', 600);")
            blob = b"y" * 2048
            conn.executemany("INSERT INTO ATRANSACTION VALUES (?, ?, NULL);", [(i, float(i)) for i in range(1, 601)])
            conn.executemany("INSERT INTO ACHANGE VALUES (?, ?, ?);", [(i, i, blob) for i in range(1, 601)])
            conn.commit()
            conn.close()

            orig_size = db_path.stat().st_size
            self.assertGreater(orig_size, 1_000_000)

            with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append), \
                 mock.patch.object(gemini_watchdog.shutil, "disk_usage", return_value=DiskUsage(10**10, 10**9, 9 * 10**9)):
                gemini_watchdog.maintain_offline_chat_store(
                    min_wal_bytes=10**9, cache_root=root,
                    policy={
                        "history_prune_min_rows": 100,
                        "history_keep_rows": 20,
                        "history_prune_interval_days": 1.0,
                        "vacuum_min_mb": 200.0,
                    },
                    now=2_000_000.0, stamp_path=stamp_path,
                )

            self.assertTrue(any("SQLITE_HISTORY_PRUNE " in l and "deleted_tx=580" in l for l in logs))
            self.assertLess(db_path.stat().st_size, orig_size // 4)
            self.assertFalse(db_path.with_name("ChatInfo2.store.pre-prune.bak").exists())

            conn = sqlite3.connect(str(db_path))
            self.assertEqual(conn.execute("SELECT count(*) FROM ATRANSACTION").fetchone()[0], 20)
            self.assertEqual(conn.execute("SELECT count(*) FROM ACHANGE").fetchone()[0], 20)
            self.assertEqual(conn.execute("SELECT count(*) FROM ZCHATMESSAGESTOREDMODEL").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_ENT=16002").fetchone()[0], 600)
            conn.close()

            # Second pass within cooldown does not prune again
            logs.clear()
            with mock.patch.object(gemini_watchdog, "log_line", side_effect=logs.append), \
                 mock.patch.object(gemini_watchdog.shutil, "disk_usage", return_value=DiskUsage(10**10, 10**9, 9 * 10**9)):
                gemini_watchdog.maintain_offline_chat_store(
                    min_wal_bytes=10**9, cache_root=root,
                    policy={"history_prune_min_rows": 10, "history_keep_rows": 5, "history_prune_interval_days": 1.0},
                    now=2_000_000.0 + 3600.0, stamp_path=stamp_path,
                )
            self.assertFalse(any("SQLITE_HISTORY_PRUNE " in l for l in logs))

    def test_cleanup_gemini_caches_respects_age_keep_count_and_installed_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            caches = Path(tmp) / "Caches"
            support = Path(tmp) / "Support"
            perf = caches / "PerformanceLogs"
            crash = support / "Crashpad" / "completed"
            upd_old = caches / "Updates" / "1.153.4.1690"
            upd_cur = caches / "Updates" / "1.156.8.1774"
            upd_new = caches / "Updates" / "1.160.0.1800"
            for d in (perf, crash, upd_old, upd_cur, upd_new):
                d.mkdir(parents=True)

            now = 1_800_000_000.0
            old_ts = now - 10 * 86400.0
            fresh_ts = now - 1 * 86400.0

            # 7 old perf logs: newest 5 kept, oldest 2 deleted
            for i in range(7):
                f = perf / f"diagnostic_{i}.json"
                f.write_bytes(b"a" * 1000)
                os.utime(f, (old_ts + i * 10, old_ts + i * 10))
            old_dmp = crash / "old.dmp"
            old_dmp.write_bytes(b"d" * 2000)
            os.utime(old_dmp, (old_ts, old_ts))
            fresh_dmp = crash / "fresh.dmp"
            fresh_dmp.write_bytes(b"d" * 2000)
            os.utime(fresh_dmp, (fresh_ts, fresh_ts))

            for d in (upd_old, upd_cur, upd_new):
                (d / "update.dmg").write_bytes(b"u" * 4096)

            with mock.patch.object(gemini_watchdog, "log_line"):
                res = gemini_watchdog.cleanup_gemini_caches(
                    caches_root=caches,
                    support_root=support,
                    installed_version="1.156.8.1774",
                    policy={"cache_cleanup_max_age_days": 7.0, "cache_cleanup_keep_perf_logs": 5},
                    now=now,
                )

            self.assertEqual(res["removed_files"], 5)  # 2 perf + 1 old dmp + 2 dmgs (old & cur)
            self.assertEqual(len(list(perf.glob("*.json"))), 5)
            self.assertFalse(old_dmp.exists())
            self.assertTrue(fresh_dmp.exists())
            self.assertFalse((upd_old / "update.dmg").exists())
            self.assertFalse((upd_cur / "update.dmg").exists())
            self.assertTrue((upd_new / "update.dmg").exists())

    def test_watchdog_load_policy_honors_maclator_rss_and_scans_stderr_log(self):
        idle_ping = {"ax_consecutive_timeouts": 0, "ui_busy": False, "queued": 0}
        proc_maclator = {
            "running": True, "pid": 28042, "overloaded": False,
            "cpu_percent": 5.0, "rss_mb": 1466.1, "uptime_hours": 1.5, "launcher": "maclator",
        }
        with mock.patch.dict(os.environ, {"GEMINI_WATCHDOG_MACLATOR_RSS_ROTATE_MB": "1800", "GEMINI_WATCHDOG_RSS_MIN_UPTIME_HOURS": "1.0"}, clear=False):
            os.environ.pop("GEMINI_WATCHDOG_RSS_ROTATE_MB", None)
            pol = gemini_watchdog.load_policy()
            d_ok = gemini_watchdog.evaluate_watchdog(proc_maclator, idle_ping, 0, False, 300.0, {}, now=5000.0, policy=pol)
            self.assertEqual(d_ok["action"], "noop")
            self.assertEqual(d_ok["reason"], "healthy")

            d_high = gemini_watchdog.evaluate_watchdog(
                dict(proc_maclator, rss_mb=1850.0), idle_ping, 0, False, 300.0, {}, now=5000.0, policy=pol,
            )
            self.assertEqual(d_high["action"], "restart")
            self.assertEqual(d_high["reason"], "idle_rotation_memory")

        with tempfile.TemporaryDirectory() as tmp:
            stdout_log = Path(tmp) / "maclator-gemini.log"
            stderr_log = Path(tmp) / "maclator-gemini.stderr.log"
            stdout_log.write_text("clean stdout\n", encoding="utf-8")
            stderr_log.write_text(
                "=== AttributeGraph: cycle detected through attribute 1 ===\n"
                "=== AttributeGraph: cycle detected through attribute 2 ===\n"
                "Too many open files\n",
                encoding="utf-8",
            )
            with mock.patch.object(gemini_watchdog, "MACLATOR_LOG_PATH", stdout_log), \
                 mock.patch.object(gemini_watchdog, "MACLATOR_STDERR_LOG_PATH", stderr_log):
                cycles, emfile, offset = gemini_watchdog.scan_maclator_log_signals(0)
            self.assertEqual(cycles, 2)
            self.assertEqual(emfile, 1)
            self.assertGreater(offset, 0)

    def test_t3_adapter_resolve_thread_id_uses_indexed_gemini_threads_and_ttl_cache(self):
        import sqlite3
        import t3_adapter

        t3_adapter.reset_resolve_cache()
        with tempfile.TemporaryDirectory() as tmp:
            userdata = Path(tmp)
            db_path = userdata / "statev2.sqlite"
            con = sqlite3.connect(str(db_path))
            con.execute(
                "CREATE TABLE orchestration_v2_projection_threads "
                "(thread_id TEXT PRIMARY KEY, provider_instance_id TEXT, deleted_at TEXT)"
            )
            con.execute(
                "CREATE TABLE orchestration_v2_projection_run_attempts "
                "(thread_id TEXT, provider TEXT, payload_json TEXT)"
            )
            con.execute(
                "CREATE TABLE orchestration_v2_projection_turn_items "
                "(thread_id TEXT, type TEXT, payload_json TEXT)"
            )
            con.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES "
                "('t-gem-1', 'gemini-desktop-bridge', NULL), ('t-other', 'codex', NULL)"
            )
            con.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES "
                "('t-gem-1', 'dynamic_tool', '{\"nativeItemRef\":{\"nativeId\":\"acp-hit-1\"}}'), "
                "('t-other', 'dynamic_tool', '{\"nativeItemRef\":{\"nativeId\":\"acp-other\"}}')"
            )
            con.commit()
            con.close()

            binding = "gemini-111111111111111111111111"
            remembered = []

            def collect_hit(_s):
                return (None, ["c_nomatch"], [], ["acp-hit-1"])

            tid = t3_adapter.resolve_t3_thread_id(
                binding, persist=True, userdata=userdata,
                collect_candidates_fn=collect_hit,
                remember_fn=lambda s, t: remembered.append((s, t)),
            )
            self.assertEqual(tid, "t-gem-1")
            self.assertEqual(remembered, [(binding, "t-gem-1")])

            # Miss is cached in-process so repeated watch-daemon polls do not re-open SQLite
            binding_miss = "gemini-222222222222222222222222"

            def collect_miss(_s):
                return (None, ["c_none"], [], ["acp-missing"])

            with mock.patch.object(t3_adapter.sqlite3, "connect", wraps=sqlite3.connect) as conn_spy:
                r1 = t3_adapter.resolve_t3_thread_id(
                    binding_miss, persist=False, userdata=userdata, collect_candidates_fn=collect_miss,
                )
                r2 = t3_adapter.resolve_t3_thread_id(
                    binding_miss, persist=False, userdata=userdata, collect_candidates_fn=collect_miss,
                )
            self.assertEqual(r1, t3_adapter.THREAD_PREFIX + binding_miss)
            self.assertEqual(r2, r1)
            self.assertEqual(conn_spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
