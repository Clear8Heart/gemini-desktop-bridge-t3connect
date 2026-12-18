#!/usr/bin/env python3
"""Unit tests for Wave-2 BugLoop 3/5 fixes across server, daemon_client, tools_server, journal_store, bridge_gate."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import types

import bridge_gate
import daemon_client
import journal_store
import server

if "policy_shim" not in sys.modules or not hasattr(sys.modules["policy_shim"], "tools"):
    _orig_policy_shim = sys.modules.get("policy_shim")
    _stub = types.ModuleType("policy_shim")
    _stub.tools = lambda: []
    _stub.decode_write_content = lambda args: str(args.get("content") or "")
    _stub.dispatch = lambda *_a, **_kw: ""
    sys.modules["policy_shim"] = _stub
    try:
        import tools_server
    finally:
        if _orig_policy_shim is not None:
            sys.modules["policy_shim"] = _orig_policy_shim
else:
    import tools_server


class TestWave2ServerFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._orig_support = server.SUPPORT
        server.SUPPORT = self.tmp_path
        journal_store._INITIALIZED_DBS.clear()
        bridge_gate.reset_caches()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        bridge_gate.reset_caches()
        self._tmp.cleanup()

    def _seed_bound_conversation(self, db, binding_id="gemini-test-bound-1", native_id="sidebar.conversation.c_abc123"):
        journal_store.save_conversation(
            db,
            {
                "binding_id": binding_id,
                "conversation_id": native_id,
                "title": "Bound Test",
                "messages": [{"role": "user", "text": "hello"}],
                "unreadable_rows": 0,
                "updated_at": time.time(),
            },
        )
        return binding_id

    def test_p1_bound_stale_task_reclaimed_when_expired_and_owner_dead(self):
        now = time.time()
        with journal_store.journal(self.tmp_path, wait_seconds=2) as db:
            binding_id = self._seed_bound_conversation(db)
            stale_task = {
                "task_id": "stale-bound-1",
                "mode": "chat",
                "binding_id": binding_id,
                "conversation_id": "sidebar.conversation.c_abc123",
                "status": "running",
                "expires_at": now - 60,
                "last_liveness_at": now - 30,
                "submitted_at": now - 120,
                "acp_owner_pid": 99999999,
            }
            with db:
                db.execute(
                    "INSERT INTO task (id, item, active) VALUES (?, ?, 1)",
                    ("stale-bound-1", json.dumps(stale_task)),
                )
            item, req = server.prepare_submission(
                db,
                "chat",
                {
                    "task_id": "new-bound-2",
                    "binding_id": binding_id,
                    "message": "next turn",
                    "timeout_seconds": 120,
                },
                [],
            )
            self.assertIsNotNone(req)
            self.assertEqual(item["task_id"], "new-bound-2")
            old = journal_store.read_task(db, "stale-bound-1")
            self.assertEqual(old["status"], "timed_out")
            self.assertEqual(old["code"], "stale_bound_task_released")

    def test_p1_bound_task_with_live_owner_and_fresh_liveness_stays_busy(self):
        now = time.time()
        with journal_store.journal(self.tmp_path, wait_seconds=2) as db:
            binding_id = self._seed_bound_conversation(db)
            live_task = {
                "task_id": "live-bound-1",
                "mode": "chat",
                "binding_id": binding_id,
                "conversation_id": "sidebar.conversation.c_abc123",
                "status": "running",
                "expires_at": now - 5,
                "last_liveness_at": now - 5,
                "submitted_at": now - 60,
                "acp_owner_pid": os.getpid(),
            }
            with db:
                db.execute(
                    "INSERT INTO task (id, item, active) VALUES (?, ?, 1)",
                    ("live-bound-1", json.dumps(live_task)),
                )
            item, req = server.prepare_submission(
                db,
                "chat",
                {
                    "task_id": "new-bound-blocked",
                    "binding_id": binding_id,
                    "message": "should block",
                    "timeout_seconds": 120,
                },
                [],
            )
            self.assertIsNone(req)
            self.assertEqual(item["status"], "busy")
            self.assertEqual(item["code"], server.BOUND_TASK_PENDING)
            self.assertEqual(item["active_task_id"], "live-bound-1")

    def test_p1_bound_stale_task_reclaimed_when_liveness_exceeds_threshold(self):
        now = time.time()
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_BOUND_STALE_SECONDS": "60"}):
            with journal_store.journal(self.tmp_path, wait_seconds=2) as db:
                binding_id = self._seed_bound_conversation(db)
                hung_task = {
                    "task_id": "hung-bound-1",
                    "mode": "chat",
                    "binding_id": binding_id,
                    "conversation_id": "sidebar.conversation.c_abc123",
                    "status": "running",
                    "expires_at": now + 600,
                    "last_liveness_at": now - 120,
                    "submitted_at": now - 120,
                    "acp_owner_pid": os.getpid(),
                }
                with db:
                    db.execute(
                        "INSERT INTO task (id, item, active) VALUES (?, ?, 1)",
                        ("hung-bound-1", json.dumps(hung_task)),
                    )
                item, req = server.prepare_submission(
                    db,
                    "chat",
                    {
                        "task_id": "new-bound-after-hung",
                        "binding_id": binding_id,
                        "message": "recover",
                        "timeout_seconds": 120,
                    },
                    [],
                )
                self.assertIsNotNone(req)
                self.assertEqual(item["task_id"], "new-bound-after-hung")
                self.assertEqual(journal_store.read_task(db, "hung-bound-1")["status"], "timed_out")

    def test_p1_submission_priority_yields_to_waiting_stop_priority(self):
        order = []
        sub_acquired = threading.Event()
        release_first = threading.Event()
        stop_waiting = threading.Event()

        def first_submission():
            with server.submission_priority(wait_seconds=5):
                order.append("sub1")
                sub_acquired.set()
                release_first.wait(timeout=5)

        def stop_call():
            stop_waiting.set()
            with server.stop_priority(wait_seconds=5):
                order.append("stop")

        def second_submission():
            with server.submission_priority(wait_seconds=5):
                order.append("sub2")

        t1 = threading.Thread(target=first_submission)
        t1.start()
        self.assertTrue(sub_acquired.wait(timeout=2))

        t_stop = threading.Thread(target=stop_call)
        t_stop.start()
        self.assertTrue(stop_waiting.wait(timeout=2))
        time.sleep(0.12)

        t2 = threading.Thread(target=second_submission)
        t2.start()
        time.sleep(0.15)
        release_first.set()

        t1.join(timeout=5)
        t_stop.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(order, ["sub1", "stop", "sub2"])


class TestWave2DaemonClientFixes(unittest.TestCase):
    def test_p1_invoke_daemon_half_packet_eof_retries_readonly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "daemon.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)
            seen = []

            def accept_loop():
                for idx in range(2):
                    conn, _ = srv.accept()
                    try:
                        conn.recv(4096)
                        seen.append(idx)
                        if idx == 0:
                            # Half packet without trailing newline, then EOF
                            conn.sendall(b'{"status":"part')
                        else:
                            conn.sendall(b'{"status":"ok","value":42}\n')
                    finally:
                        conn.close()

            th = threading.Thread(target=accept_loop, daemon=True)
            th.start()
            try:
                res = daemon_client.invoke_daemon(
                    "snapshot",
                    3.0,
                    socket_path_fn=lambda: sock_path,
                )
            finally:
                srv.close()
                th.join(timeout=2)
            self.assertEqual(seen, [0, 1])
            self.assertEqual(res, {"status": "ok", "value": 42})

    def test_p2_drain_burst_events_emits_buffer_overflow(self):
        stream = daemon_client.DaemonWatchStream("conv-1", socket_path_fn=None)
        stream.closed = False
        stream._eof = False
        stream._overflowed = False
        stream._buf = bytearray()

        payload = b"x" * 1024

        class FakeSock:
            def __init__(self):
                self.sent = False

            def recv(self, _n):
                if not self.sent:
                    self.sent = True
                    return payload
                raise BlockingIOError()

            def close(self):
                pass

        stream._sock = FakeSock()
        with mock.patch.object(stream, "_max_buffer_bytes", return_value=256):
            events = stream._drain_burst_events()
        self.assertTrue(stream.closed)
        self.assertIn({"event": "buffer_overflow"}, events)


class TestWave2ToolsServerFixes(unittest.TestCase):
    def test_p1_resolve_path_blocks_null_etc_traversal_and_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "allowed"
            root.mkdir()
            good = root / "ok.txt"
            good.write_text("ok", encoding="utf-8")
            escape_link = root / "escape"
            escape_link.symlink_to("/etc/passwd")

            resolved = tools_server.resolve_path(str(good), allowed_roots=[root])
            self.assertEqual(resolved, good.resolve())

            with self.assertRaises(ValueError):
                tools_server.resolve_path(str(root / "bad\0name"), allowed_roots=[root])
            with self.assertRaises(ValueError):
                tools_server.resolve_path("/etc/passwd", allowed_roots=[root])
            with self.assertRaises(ValueError):
                tools_server.resolve_path(str(root / "../outside"), allowed_roots=[root])
            with self.assertRaises(ValueError):
                tools_server.resolve_path(str(escape_link), allowed_roots=[root])

            with mock.patch.dict(os.environ, {"GEMINI_TOOLS_ALLOWED_ROOTS": str(root)}):
                self.assertEqual(tools_server.resolve_path(str(good)), good.resolve())
                with self.assertRaises(ValueError):
                    tools_server.resolve_path("/etc/hosts")


class TestWave2JournalStoreFixes(unittest.TestCase):
    def test_p2_read_journal_closes_conn_on_non_operational_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            support_dir = Path(tmp)
            db_path = support_dir / "tasks.sqlite3"
            conn_init = sqlite3.connect(db_path)
            conn_init.execute("CREATE TABLE t (x INTEGER)")
            conn_init.commit()
            conn_init.close()

            fake_conn = mock.MagicMock()
            fake_conn.execute.side_effect = RuntimeError("boom")
            with mock.patch.object(journal_store.sqlite3, "connect", return_value=fake_conn):
                with self.assertRaises(RuntimeError):
                    with journal_store.read_journal(support_dir):
                        pass
            fake_conn.close.assert_called_once()


class TestWave2BridgeGateFixes(unittest.TestCase):
    def tearDown(self):
        bridge_gate.reset_caches()

    def test_p2_large_log_growth_sets_gap_and_resets_stale_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            support_dir = Path(tmp) / "support"
            logs_dir = Path(tmp) / "logs"
            support_dir.mkdir()
            logs_dir.mkdir()
            log_file = logs_dir / "diagnostic-001.log"
            log_file.write_text(
                "20261218-120000.000 [RemoteControl] Registering with 12 tools\n"
                "20261218-120001.000 [RemoteControl] RegisterDevice failed: boom\n",
                encoding="utf-8",
            )
            first = bridge_gate.read_gemini_mcp_gate_state(support_dir, logs_dir=logs_dir)
            self.assertIsNotNone(first)
            self.assertGreater(first["last_err"], 0.0)
            self.assertGreater(first["last_reg_start"], 0.0)
            self.assertIsNone(first.get("log_gap"))

            # Append > DIAG_TAIL_BYTES (512KB) of unrelated filler lines
            filler = ("20261218-120500.000 [Noise] " + ("a" * 200) + "\n") * 3000
            self.assertGreater(len(filler.encode("utf-8")), bridge_gate.DIAG_TAIL_BYTES)
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(filler)

            second = bridge_gate.read_gemini_mcp_gate_state(support_dir, logs_dir=logs_dir)
            self.assertIsNotNone(second)
            self.assertTrue(second.get("log_gap"))
            self.assertEqual(second["last_err"], 0.0)
            self.assertEqual(second["last_reg_start"], 0.0)
            self.assertEqual(second["last_reg_ok"], 0.0)
            self.assertIsNone(second["last_reg_tools"])
            self.assertEqual(second["max_reg_tools"], 12)


if __name__ == "__main__":
    unittest.main()
