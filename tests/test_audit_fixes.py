import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_pool  # noqa: E402
import acp_sync  # noqa: E402
import gemini_watchdog  # noqa: E402
import tools_server  # noqa: E402


class FakeHttpRequest:
    """Minimal in-memory HTTP request/response harness for tools_server Handler (no socket bind required)."""

    def __init__(self, method, path, headers, body=b""):
        raw_headers = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.rfile = io.BytesIO(f"{method} {path} HTTP/1.1\r\n{raw_headers}\r\n".encode("utf-8") + body)
        self.wfile = io.BytesIO()

    def makefile(self, mode, *_args, **_kwargs):
        return self.rfile if "r" in mode else self.wfile

    def sendall(self, data):
        self.wfile.write(data)

    def close(self):
        pass


class ToolsServerSecurityTests(unittest.TestCase):
    def _build_handler_cls(self, *, host="127.0.0.1", token="secret-token-123", allow_non_local=False):
        captured = {}

        class DummyServer:
            def __init__(self, addr, handler_cls):
                captured["addr"] = addr
                captured["handler_cls"] = handler_cls

        with mock.patch.object(tools_server, "ThreadingHTTPServer", DummyServer):
            srv = tools_server.create_http_server(
                host, 9333, token=token, allow_non_local=allow_non_local
            )
        return srv, captured["handler_cls"]

    def _invoke(self, handler_cls, path, headers, body=b""):
        req = FakeHttpRequest("POST", path, headers, body)
        handler_cls(req, ("127.0.0.1", 55555), mock.MagicMock())
        raw = req.wfile.getvalue().decode("utf-8", errors="replace")
        status_line = raw.splitlines()[0] if raw else ""
        code = int(status_line.split()[1]) if len(status_line.split()) >= 2 else 0
        body_part = raw.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in raw else ""
        return code, body_part

    def test_retired_task_dispatch_is_not_exposed(self):
        self.assertNotIn('task', tools_server.ALLOWED_TOOLS)
        with mock.patch.object(tools_server, 'execute_local_tool') as execute:
            result = tools_server.handle({'method':'tools/call', 'params':{'name':'task'}})
            self.assertTrue(result['isError'])
            execute.assert_not_called()

    def test_legacy_file_writes_validate_content_before_replacing_file(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {'GEMINI_TOOLS_ALLOWED_ROOTS':folder}):
            p = Path(folder) / 'test.txt'
            tools_server.execute_local_tool('write_file', {'path':str(p), 'content_b64':'aGVsbG8'})
            self.assertEqual(p.read_text(), 'hello')
            with self.assertRaises(ValueError):
                tools_server.execute_local_tool('write_file', {'path':str(p), 'content_b64':'!bad!'})
            self.assertEqual(p.read_text(), 'hello')

    def test_refuses_non_loopback_without_opt_in(self):
        with self.assertRaises(ValueError):
            self._build_handler_cls(host="0.0.0.0", token="t", allow_non_local=False)
        with self.assertRaises(ValueError):
            self._build_handler_cls(host="0.0.0.0", token="", allow_non_local=True)

    def test_blocks_unauthenticated_origin_host_and_content_type(self):
        _, handler_cls = self._build_handler_cls(token="tok-xyz")
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")

        # Missing Authorization -> 401
        code, _ = self._invoke(
            handler_cls,
            "/mcp",
            {"Host": "127.0.0.1:9333", "Content-Type": "application/json", "Content-Length": str(len(payload))},
            payload,
        )
        self.assertEqual(code, 401)

        # Browser Origin header -> 403
        code, _ = self._invoke(
            handler_cls,
            "/mcp",
            {
                "Host": "127.0.0.1:9333",
                "Origin": "https://evil.example",
                "Authorization": "Bearer tok-xyz",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
            },
            payload,
        )
        self.assertEqual(code, 403)

        # DNS rebinding Host header -> 403
        code, _ = self._invoke(
            handler_cls,
            "/mcp",
            {
                "Host": "rebind.evil.example:9333",
                "Authorization": "Bearer tok-xyz",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
            },
            payload,
        )
        self.assertEqual(code, 403)

        # CORS simple request text/plain -> 415
        code, _ = self._invoke(
            handler_cls,
            "/mcp",
            {
                "Host": "127.0.0.1:9333",
                "Authorization": "Bearer tok-xyz",
                "Content-Type": "text/plain",
                "Content-Length": str(len(payload)),
            },
            payload,
        )
        self.assertEqual(code, 415)

        # Valid authenticated JSON request -> 200
        code, resp_body = self._invoke(
            handler_cls,
            "/mcp",
            {
                "Host": "127.0.0.1:9333",
                "Authorization": "Bearer tok-xyz",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
            },
            payload,
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(resp_body)["result"], {})


class LockedCasualSyncContractTests(unittest.TestCase):
    def test_node_status_populates_latest_status_and_has_pending_turn_for_conversation_match(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "tasks.sqlite3"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL)")
            conn.execute("CREATE TABLE task (id TEXT PRIMARY KEY, active INTEGER NOT NULL, item TEXT NOT NULL)")
            bid = "gemini-111111111111111111111111"
            conn.execute(
                "INSERT INTO conversation (id, item) VALUES (?, ?)",
                (
                    bid,
                    json.dumps({
                        "binding_id": bid,
                        "conversation_id": "conv-1",
                        "title": "Test",
                        "updated_at": 100.0,
                        "messages": [{"role": "user", "text": "hi"}],
                        "sync_cursor": [{"role": "user", "text": "hi"}],
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO task (id, active, item) VALUES (?, 0, ?)",
                (
                    "task-1",
                    json.dumps({
                        "task_id": "task-1",
                        "binding_id": bid,
                        "conversation_id": "conv-1",
                        "status": "task_failed",
                        "acp_delivered": False,
                        "updated_at": 101.0,
                    }),
                ),
            )
            conn.commit()
            conn.close()

            with mock.patch.object(acp.server, "SUPPORT", Path(td)), \
                 mock.patch.object(acp.server, "daemon_ping", return_value={"status": "screen_locked", "pid": 1234}):
                st = acp.node_status(with_bindings=False, find_session=bid)

            matched = st["matched_session"]
            self.assertTrue(matched["found"])
            self.assertEqual(matched["latest_status"], "task_failed")
            self.assertEqual(matched["task_status"], "task_failed")
            self.assertTrue(matched["has_pending_turn"])

    def test_locked_casual_sync_does_not_short_circuit_on_failed_turn(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = acp_pool.PoolConfig(
                nodes=[
                    acp_pool.NodeConfig(id="win-mac", hosts=["winmac"]),
                    acp_pool.NodeConfig(id="lamac", hosts=["lamac"]),
                ],
                allow_failover=True,
                probe_timeout=2.0,
            )
            state = acp_pool.PoolStateStore(Path(td) / "pool-state.sqlite3")
            bid = "gemini-222222222222222222222222"
            state.record_sticky(["session:" + bid], "win-mac", binding_id=bid)

            def fake_probe(node, **_kwargs):
                return {
                    "ready": False,
                    "block_reason": "screen_locked",
                    "active_bindings": [],
                    "matched_session": {
                        "found": True,
                        "binding_id": bid,
                        "latest_status": "task_failed",
                        "task_status": "task_failed",
                        "has_pending_turn": True,
                    },
                }

            pool = acp_pool.ACPPoolRouter(cfg, state_store=state, probe_fn=fake_probe)
            short_circuited = pool._maybe_short_circuit_locked_casual_sync("req-1", bid)
            self.assertFalse(short_circuited)


class WatchdogWalRollbackTests(unittest.TestCase):
    def test_prune_rollback_removes_stale_wal_and_shm_before_restoring_backup(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ChatInfo2.store"
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("CREATE TABLE ATRANSACTION (Z_PK INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE ACHANGE (Z_PK INTEGER PRIMARY KEY, ZTRANSACTIONID INTEGER)")
            for i in range(1, 21):
                conn.execute("INSERT INTO ATRANSACTION (Z_PK) VALUES (?)", (i,))
                conn.execute("INSERT INTO ACHANGE (Z_PK, ZTRANSACTIONID) VALUES (?, ?)", (i, i))
            conn.commit()
            conn.close()

            wal_path = Path(str(db_path) + "-wal")
            shm_path = Path(str(db_path) + "-shm")

            real_connect = sqlite3.connect

            class FailingVacuumConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, *args, **kwargs):
                    if sql.strip().upper().startswith("VACUUM"):
                        # Simulate stale sidecar files present when VACUUM fails post-COMMIT
                        wal_path.write_bytes(b"corrupted-wal-frames")
                        shm_path.write_bytes(b"corrupted-shm")
                        raise sqlite3.OperationalError("simulated vacuum failure")
                    return self._inner.execute(sql, *args, **kwargs)

                def close(self):
                    return self._inner.close()

            call_count = {"n": 0}

            def patched_connect(*args, **kwargs):
                call_count["n"] += 1
                inner = real_connect(*args, **kwargs)
                if call_count["n"] == 2:
                    return FailingVacuumConn(inner)
                return inner

            with mock.patch.object(gemini_watchdog.sqlite3, "connect", side_effect=patched_connect):
                res = gemini_watchdog._prune_persistent_history_and_vacuum(
                    db_path, keep_rows=5, min_rows=10
                )

            self.assertFalse(res["pruned"])
            self.assertEqual(res["reason"], "restored_on_error")
            self.assertFalse(wal_path.exists())
            self.assertFalse(shm_path.exists())

            verify = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(verify.execute("PRAGMA quick_check(1);").fetchone()[0], "ok")
                self.assertEqual(verify.execute("SELECT count(*) FROM ATRANSACTION").fetchone()[0], 20)
            finally:
                verify.close()


class RehomeRobinIdTests(unittest.TestCase):
    def test_rehome_clears_stale_robin_conversation_id(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "tasks.sqlite3"
            old_bid = "gemini-aaaaaaaaaaaaaaaaaaaaaaaa"
            temp_bid = "gemini-bbbbbbbbbbbbbbbbbbbbbbbb"
            task_id = "task-rehome-1"

            with mock.patch.object(acp.server, "SUPPORT", Path(td)):
                with acp.server.journal() as db:
                    acp.server.save_conversation(db, {
                        "binding_id": old_bid,
                        "conversation_id": "old-conv-uuid",
                        "robin_conversation_id": "c_stale_old_cloud_id",
                        "title": "Old Title",
                        "messages": [],
                        "updated_at": 100.0,
                    })
                    acp.server.save_conversation(db, {
                        "binding_id": temp_bid,
                        "conversation_id": "new-conv-uuid",
                        "title": "New Title",
                        "messages": [],
                        "updated_at": 200.0,
                    })
                    acp.server.save(db, {
                        "task_id": task_id,
                        "binding_id": temp_bid,
                        "conversation_id": "new-conv-uuid",
                        "status": "running",
                    })

                ok = acp_sync.SyncMixin._rehome_binding_from_submission(
                    old_bid,
                    {"binding_id": temp_bid, "conversation_id": "new-conv-uuid"},
                    task_id,
                )
                self.assertTrue(ok)

                with acp.server.journal() as db:
                    updated = acp.server.binding(db, old_bid)
                    self.assertEqual(updated["conversation_id"], "new-conv-uuid")
                    self.assertNotIn("robin_conversation_id", updated)


if __name__ == "__main__":
    unittest.main()
