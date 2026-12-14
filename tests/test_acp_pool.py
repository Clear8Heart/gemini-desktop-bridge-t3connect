import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import acp
import acp_pool
import server


class _FakePipe:
    def __init__(self, q: queue.Queue):
        self._q = q
        self.closed = False

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._q.put(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self._q.put(None)

    def __iter__(self):
        while True:
            item = self._q.get()
            if item is None:
                break
            yield item


class _FakeACPProcess:
    """In-memory mock ACP worker process for testing ACPPoolRouter."""

    def __init__(self, node_id: str, behavior=None):
        self.node_id = node_id
        self.behavior = behavior or {}
        self._in_q: queue.Queue = queue.Queue()
        self._out_q: queue.Queue = queue.Queue()
        self._err_q: queue.Queue = queue.Queue()
        self.stdin = _FakePipe(self._in_q)
        self.stdout = _FakePipe(self._out_q)
        self.stderr = _FakePipe(self._err_q)
        self.received: list[dict] = []
        self._rc = None
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def poll(self):
        return self._rc

    def terminate(self):
        self._rc = 0
        self._in_q.put(None)
        self._out_q.put(None)
        self._err_q.put(None)

    def wait(self, timeout=None):
        self._thread.join(timeout=timeout)
        return self._rc or 0

    def _emit(self, obj: dict):
        self._out_q.put((json.dumps(obj) + "\n").encode("utf-8"))

    def _loop(self):
        for raw in self.stdin:
            msg = json.loads(raw.decode("utf-8"))
            self.received.append(msg)
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "gemini-desktop-bridge"}}})
            elif method == "session/new":
                sid = f"gemini-acp-session-test-{self.node_id}-{len(self.received)}"
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid, "configOptions": []}})
            elif method == "session/load":
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}})
            elif method == "session/prompt":
                if self.behavior.get("elicit"):
                    self._emit({
                        "jsonrpc": "2.0",
                        "id": f"elicit-{self.node_id}-1",
                        "method": "elicitation/create",
                        "params": {"message": "Choose option", "requestedSchema": {}},
                    })
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn", "node": self.node_id}})
            elif method is None and req_id:
                # Elicitation response arrived!
                self.behavior["elicitation_reply"] = msg
        self._rc = 0
        self._out_q.put(None)
        self._err_q.put(None)


class ACPNodeStatusAndBindingSyncTest(unittest.TestCase):
    def test_node_status_export_and_import_bindings_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder)
            with mock.patch.object(server, "SUPPORT", support), \
                 mock.patch.object(server, "daemon_ping", return_value={"status": "ok", "queued": 0}), \
                 mock.patch.object(server, "_read_gemini_mcp_gate_state", return_value=None):
                bid = "gemini-" + "a" * 24
                with server.journal() as db:
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid,
                        "conversation_id": "sidebar.conversation.c_1234",
                        "title": "Initial Title",
                        "messages": [{"role": "user", "text": "hello"}],
                        "unreadable_rows": 0,
                        "updated_at": 1000.0,
                    })

                st = acp.node_status(with_bindings=True, find_session=bid)
                self.assertTrue(st["ready"])
                self.assertTrue(st["idle"])
                self.assertEqual(st["load_score"], 0)
                self.assertEqual(st["bindings_count"], 1)
                self.assertTrue(st["matched_session"]["found"])
                self.assertEqual(st["matched_session"]["binding_id"], bid)

                exported = acp.export_bindings(binding_id=bid)
                self.assertEqual(len(exported["bindings"]), 1)

                # Import newer update for existing binding + brand new binding
                bid2 = "gemini-" + "b" * 24
                res = acp.import_bindings({
                    "bindings": [
                        {
                            "binding_id": bid,
                            "conversation_id": "sidebar.conversation.c_1234",
                            "title": "Updated Title",
                            "messages": [
                                {"role": "user", "text": "hello"},
                                {"role": "assistant", "text": "world"},
                            ],
                            "updated_at": 2000.0,
                            "t3_thread_ids": ["t1"],
                        },
                        {
                            "binding_id": bid2,
                            "conversation_id": "sidebar.conversation.c_5678",
                            "title": "Second Conv",
                            "messages": [],
                            "updated_at": 1500.0,
                        },
                    ]
                })
                self.assertEqual(res, {"imported": 1, "updated": 1, "skipped": 0})
                after = acp.export_bindings()
                by_id = {b["binding_id"]: b for b in after["bindings"]}
                self.assertEqual(by_id[bid]["title"], "Updated Title")
                self.assertEqual(len(by_id[bid]["messages"]), 2)
                self.assertIn(bid2, by_id)


class ACPPoolSchedulerAndStickinessTest(unittest.TestCase):
    def _make_config(self, folder: str, *, allow_failover: bool = True) -> acp_pool.PoolConfig:
        return acp_pool.PoolConfig(
            nodes=[
                acp_pool.NodeConfig(id="win-mac", hosts=["win-mac"], is_local=False),
                acp_pool.NodeConfig(id="lamac", hosts=["local"], is_local=True),
            ],
            self_node="lamac",
            allow_failover=allow_failover,
            sync_on_complete=False,
            state_db=Path(folder) / "pool-state.sqlite3",
        )

    def test_select_idle_node_prefers_idle_and_spreads_with_leases(self):
        with tempfile.TemporaryDirectory() as folder:
            store = acp_pool.PoolStateStore(Path(folder) / "pool-state.sqlite3")
            # win-mac busy, lamac idle -> picks lamac
            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": False, "load_score": 100, "latency_ms": 20.0},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "load_score": 0, "latency_ms": 5.0},
            }
            chosen = acp_pool.select_idle_node(probes, store)
            self.assertEqual(chosen["node_id"], "lamac")

            # Both idle, lease on lamac -> concurrent session spreads to win-mac
            probes["win-mac"]["idle"] = True
            probes["win-mac"]["load_score"] = 0
            lease = store.acquire_lease("lamac", "sess-1", ttl=30.0)
            chosen2 = acp_pool.select_idle_node(probes, store)
            self.assertEqual(chosen2["node_id"], "win-mac")
            store.release_lease(lease)

            # Both idle, no leases -> LRU spreads to win-mac if lamac was assigned more recently
            store.record_sticky(["session:x"], "lamac")
            chosen3 = acp_pool.select_idle_node(probes, store)
            self.assertEqual(chosen3["node_id"], "win-mac")

    def test_router_idle_allocation_stickiness_and_elicitation(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            workers_by_node: dict[str, _FakeACPProcess] = {}
            emitted: list[dict] = []

            def fake_popen(cmd, **kwargs):
                node_id = "lamac" if cmd[0] != "/usr/bin/ssh" else "win-mac"
                proc = _FakeACPProcess(node_id, behavior={"elicit": True})
                workers_by_node[node_id] = proc
                return proc

            probe_state = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": False, "load_score": 100, "latency_ms": 15.0, "matched_session": {"found": False}},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "load_score": 0, "latency_ms": 5.0, "matched_session": {"found": False}},
            }

            def fake_probe(node, **kwargs):
                return dict(probe_state[node.id])

            router = acp_pool.ACPPoolRouter(cfg, state_store=store, popen=fake_popen, probe_fn=fake_probe)
            with mock.patch.object(acp_pool, "_send_json", side_effect=emitted.append):
                router.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
                self.assertEqual(emitted[-1]["result"]["agentInfo"]["name"], "gemini-desktop-bridge")

                # session/new should pick idle lamac
                router.handle_request({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/tmp"}})
                deadline = time.monotonic() + 3.0
                while len(emitted) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(emitted[-1]["id"], 2)
                session_id = emitted[-1]["result"]["sessionId"]
                self.assertIn("lamac", session_id)

                # Even if lamac becomes busy and win-mac becomes idle, sticky session MUST stay on lamac!
                probe_state["lamac"]["idle"] = False
                probe_state["lamac"]["load_score"] = 100
                probe_state["win-mac"]["idle"] = True
                probe_state["win-mac"]["load_score"] = 0

                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
                })
                deadline = time.monotonic() + 3.0
                while not any(m.get("id") == 3 for m in emitted) and time.monotonic() < deadline:
                    time.sleep(0.02)
                prompt_resp = next(m for m in emitted if m.get("id") == 3)
                self.assertEqual(prompt_resp["result"]["node"], "lamac")

                # Elicitation request from lamac should route client reply back to lamac
                elicit_req = next(m for m in emitted if m.get("method") == "elicitation/create")
                router.handle_request({"jsonrpc": "2.0", "id": elicit_req["id"], "result": {"action": "accept"}})
                time.sleep(0.05)
                self.assertEqual(workers_by_node["lamac"].behavior.get("elicitation_reply", {}).get("id"), elicit_req["id"])
                router.shutdown()

    def test_router_failover_when_sticky_node_offline_and_strict_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            bid = "gemini-" + "c" * 24
            cfg = self._make_config(folder, allow_failover=True)
            store = acp_pool.PoolStateStore(cfg.state_db)
            store.record_sticky([f"binding:{bid}", f"session:{bid}"], "win-mac", binding_id=bid, conversation_id="sidebar.conversation.c_999")

            probe_state = {
                "win-mac": {"node_id": "win-mac", "reachable": False, "ready": False, "idle": False, "load_score": None, "error": "connection refused"},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "load_score": 0, "latency_ms": 4.0, "matched_session": {"found": True, "binding_id": bid}},
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda node, **kw: dict(probe_state[node.id]),
            )
            chosen = router.resolve_session_node(bid)
            self.assertEqual(chosen, "lamac")
            # Sticky store updated to lamac after failover
            self.assertEqual(store.lookup_sticky([f"binding:{bid}"])["node_id"], "lamac")

            # Now test strict sticky mode: win-mac offline -> raises PoolError
            cfg_strict = self._make_config(folder, allow_failover=False)
            store.record_sticky([f"binding:{bid}"], "win-mac", binding_id=bid)
            router_strict = acp_pool.ACPPoolRouter(
                cfg_strict,
                state_store=store,
                probe_fn=lambda node, **kw: dict(probe_state[node.id]),
            )
            with self.assertRaises(acp_pool.PoolError):
                router_strict.resolve_session_node(bid)

    def test_session_list_merges_and_deduplicates_across_nodes(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            b1 = "gemini-" + "1" * 24
            b2 = "gemini-" + "2" * 24
            probes = {
                "win-mac": {
                    "node_id": "win-mac",
                    "reachable": True,
                    "ready": True,
                    "idle": True,
                    "bindings": [
                        {"binding_id": b1, "conversation_id": "c_1", "title": "Old on win-mac", "updated_at": 100.0},
                        {"binding_id": b2, "conversation_id": "c_2", "title": "Only win-mac", "updated_at": 200.0},
                    ],
                },
                "lamac": {
                    "node_id": "lamac",
                    "reachable": True,
                    "ready": True,
                    "idle": True,
                    "bindings": [
                        {"binding_id": b1, "conversation_id": "c_1", "title": "Newer on lamac", "updated_at": 300.0},
                    ],
                },
            }
            emitted = []
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=lambda node, **kw: dict(probes[node.id]))
            with mock.patch.object(acp_pool, "_send_json", side_effect=emitted.append):
                router.handle_request({"jsonrpc": "2.0", "id": 10, "method": "session/list", "params": {"cwd": "/tmp"}})
                deadline = time.monotonic() + 3.0
                while not emitted and time.monotonic() < deadline:
                    time.sleep(0.02)
            sessions = emitted[0]["result"]["sessions"]
            self.assertEqual([s["sessionId"] for s in sessions], [b1, b2])
            self.assertEqual(sessions[0]["title"], "Newer on lamac")
            # Sticky owner hints recorded
            self.assertEqual(store.lookup_sticky([f"binding:{b1}"])["node_id"], "lamac")
            self.assertEqual(store.lookup_sticky([f"binding:{b2}"])["node_id"], "win-mac")


if __name__ == "__main__":
    unittest.main()
