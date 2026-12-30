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

                # Regression: importing newer messages from peer must also advance sync_cursor
                # so preflight_reconcile never replays stale historical replies after failover.
                bid3 = "gemini-" + "c" * 24
                old_msgs = [
                    {"role": "user", "text": "q1"},
                    {"role": "assistant", "text": "a1"},
                ]
                with server.journal() as db:
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid3,
                        "conversation_id": "sidebar.conversation.c_9999",
                        "title": "Cross-node Cursor Test",
                        "messages": old_msgs,
                        "sync_cursor": old_msgs,
                        "unreadable_rows": 0,
                        "updated_at": 1000.0,
                    })
                new_msgs = [
                    *old_msgs,
                    {"role": "user", "text": "q2"},
                    {"role": "assistant", "text": "a2"},
                    {"role": "user", "text": "q3"},
                    {"role": "assistant", "text": "a3"},
                ]
                # Case A: peer exports explicit sync_cursor (e.g. delivered through q2/a2, q3/a3 still pending)
                res_a = acp.import_bindings({
                    "bindings": [{
                        "binding_id": bid3,
                        "conversation_id": "sidebar.conversation.c_9999",
                        "title": "Cross-node Cursor Test",
                        "messages": new_msgs,
                        "sync_cursor": new_msgs[:4],
                        "updated_at": 2000.0,
                    }]
                })
                self.assertEqual(res_a["updated"], 1)
                with server.read_journal() as db:
                    stored_a = server.binding(db, bid3)
                self.assertEqual(len(stored_a["messages"]), 6)
                self.assertEqual(len(stored_a["sync_cursor"]), 4)

                # Case B: peer later delivers q3/a3 (messages unchanged, sync_cursor advances to 6)
                res_b = acp.import_bindings({
                    "bindings": [{
                        "binding_id": bid3,
                        "conversation_id": "sidebar.conversation.c_9999",
                        "title": "Cross-node Cursor Test",
                        "messages": new_msgs,
                        "sync_cursor": new_msgs,
                        "updated_at": 2500.0,
                    }]
                })
                self.assertEqual(res_b["updated"], 1)
                with server.read_journal() as db:
                    stored_b = server.binding(db, bid3)
                self.assertEqual(len(stored_b["sync_cursor"]), 6)

                # Case C: peer sends newer messages without explicit sync_cursor -> cursor advances with messages
                newer_msgs = [*new_msgs, {"role": "user", "text": "q4"}, {"role": "assistant", "text": "a4"}]
                res_c = acp.import_bindings({
                    "bindings": [{
                        "binding_id": bid3,
                        "conversation_id": "sidebar.conversation.c_9999",
                        "title": "Cross-node Cursor Test",
                        "messages": newer_msgs,
                        "updated_at": 3000.0,
                    }]
                })
                self.assertEqual(res_c["updated"], 1)
                with server.read_journal() as db:
                    stored_c = server.binding(db, bid3)
                self.assertEqual(len(stored_c["sync_cursor"]), 8)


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
                self.assertEqual(elicit_req["id"], "pool_sreq:lamac:elicit-lamac-1")
                self.assertEqual(workers_by_node["lamac"].behavior.get("elicitation_reply", {}).get("id"), "elicit-lamac-1")
                router.shutdown()

    def test_forced_task_node_overrides_old_sticky_for_new_session(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"GEMINI_BRIDGE_TASK_NODE": "lamac"}, clear=False):
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            store.record_sticky(["thread:old"], "win-mac", preferred_node="win-mac")
            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True},
            }
            router = acp_pool.ACPPoolRouter(
                cfg, state_store=store, probe_fn=lambda node, **kwargs: dict(probes[node.id])
            )
            try:
                self.assertEqual(
                    router._allocate_new_session_node("win-mac", sticky_node_id="win-mac")[0],
                    "lamac",
                )
                self.assertEqual(
                    router._allocate_new_session_node("win-mac", sticky_node_id="win-mac", preserve_binding=True)[0],
                    "lamac",
                )
            finally:
                router.shutdown()


        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            bid = 'gemini-' + 'a' * 24
            store.record_sticky([f'binding:{bid}', f'session:{bid}'], 'lamac', binding_id=bid)
            def probe(node, **kwargs):
                reason = 'login_required' if node.id == 'lamac' else None
                return dict(node_id=node.id, reachable=True, daemon_alive=True, ready=not reason,
                            idle=not reason, admission_block=reason, block_reason=reason)
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=probe)
            try:
                for preferred in (None, 'lamac'):
                    chosen, _, _ = router._allocate_new_session_node(preferred, sticky_node_id='lamac')
                    self.assertEqual(chosen, 'win-mac')
                self.assertEqual(router._allocate_new_session_node(None, sticky_node_id='lamac', preserve_binding=True)[0], 'lamac')
                self.assertEqual(router.resolve_session_node(bid), 'lamac')
                self.assertEqual(store.lookup_sticky([f'binding:{bid}'])['node_id'], 'lamac')
            finally:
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

    def test_robin_conversation_id_canonicalization_and_empty_filter(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src_support = root / "winmac_sup"
            dst_support = root / "lamac_sup"
            src_store = root / "winmac_ChatInfo2.store"
            dst_store = root / "lamac_ChatInfo2.store"

            # win-mac has local ZCHATUUID != cloud ZROBINCONVERSATIONID
            con = sqlite3.connect(src_store)
            con.execute(
                "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
            )
            con.execute(
                "INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('c_local_uuid_1', 'c_cloud_robin_1', 100.0)"
            )
            con.commit()
            con.close()

            # lamac has cloud-synced ZCHATUUID == ZROBINCONVERSATIONID
            con2 = sqlite3.connect(dst_store)
            con2.execute(
                "CREATE TABLE ZCHATINFOSTOREDMODEL (ZCHATUUID TEXT, ZROBINCONVERSATIONID TEXT, ZLASTUPDATEDTIME REAL)"
            )
            con2.execute(
                "INSERT INTO ZCHATINFOSTOREDMODEL VALUES ('c_cloud_robin_1', 'c_cloud_robin_1', 100.0)"
            )
            con2.commit()
            con2.close()

            bid_valid = "gemini-" + "d" * 24
            bid_empty = "gemini-" + "e" * 24
            with mock.patch.object(server, "SUPPORT", src_support):
                with server.journal() as db:
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid_valid,
                        "conversation_id": "sidebar.conversation.c_local_uuid_1",
                        "title": "Split ID Chat",
                        "updated_at": 1000.0,
                    })
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid_empty,
                        "conversation_id": "",
                        "title": "Empty Junk",
                        "updated_at": 900.0,
                    })
                exported = acp.export_bindings(chat_store_path=src_store)
                # Empty conversation_id must be filtered out; valid one carries canonical robin_conversation_id
                self.assertEqual(len(exported["bindings"]), 1)
                self.assertEqual(exported["bindings"][0]["binding_id"], bid_valid)
                self.assertEqual(exported["bindings"][0]["robin_conversation_id"], "c_cloud_robin_1")

            # Seed stale local UUID on lamac first, then verify import_bindings heals it to c_cloud_robin_1!
            with mock.patch.object(server, "SUPPORT", dst_support):
                with server.journal() as db:
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid_valid,
                        "conversation_id": "sidebar.conversation.c_local_uuid_1",
                        "title": "Split ID Chat",
                        "updated_at": 1000.0,
                    })
                res = acp.import_bindings(exported, chat_store_path=dst_store)
                self.assertEqual(res, {"imported": 0, "updated": 1, "skipped": 0})
                healed = acp.export_bindings(chat_store_path=dst_store)["bindings"][0]
                self.assertEqual(healed["conversation_id"], "sidebar.conversation.c_cloud_robin_1")
                self.assertEqual(healed["robin_conversation_id"], "c_cloud_robin_1")

    def test_select_idle_node_4d_priority_and_hard_ready_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            store = acp_pool.PoolStateStore(Path(folder) / "pool-state.sqlite3")
            # 1. one_active_busy=False with 3 active bindings MUST beat one_active_busy=True with 0 bindings!
            probes = {
                "win-mac": {
                    "node_id": "win-mac", "reachable": True, "ready": True, "runtime_kind": "maclator",
                    "one_active_busy": True, "send_window_busy": False, "active_binding_count": 0, "latency_ms": 10.0,
                },
                "lamac": {
                    "node_id": "lamac", "reachable": True, "ready": True, "runtime_kind": "native",
                    "one_active_busy": False, "send_window_busy": False, "active_binding_count": 3, "latency_ms": 10.0,
                },
            }
            self.assertEqual(acp_pool.select_idle_node(probes, store)["node_id"], "lamac")

            # 2. Both one_active free & send_window free -> native beats maclator
            probes["win-mac"]["one_active_busy"] = False
            probes["lamac"]["active_binding_count"] = 0
            self.assertEqual(acp_pool.select_idle_node(probes, store)["node_id"], "lamac")

            # 3. Hard ready gate: reachable=True but ready=False must NEVER be selected -> PoolError
            unready_probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": False, "block_reason": "ax_timeouts:3"},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": False, "block_reason": "daemon_down"},
            }
            with self.assertRaises(acp_pool.PoolError) as ctx:
                acp_pool.select_idle_node(unready_probes, store)
            self.assertIn("ax_timeouts:3", str(ctx.exception))
            self.assertIn("daemon_down", str(ctx.exception))

    def test_single_writer_binding_lease_and_failover_session_id_rewrite(self):
        with tempfile.TemporaryDirectory() as folder:
            bid = "gemini-" + "f" * 24
            ephemeral_sid = "gemini-acp-session-ephemeral-1"
            cfg = self._make_config(folder, allow_failover=True)
            store = acp_pool.PoolStateStore(cfg.state_db)
            store.record_sticky([f"session:{ephemeral_sid}", f"binding:{bid}"], "lamac", binding_id=bid)

            # Case A: live active_bindings reports bid running on win-mac -> must route to win-mac
            probes_live = {
                "win-mac": {
                    "node_id": "win-mac", "reachable": True, "ready": True, "runtime_kind": "maclator",
                    "active_bindings": [bid], "active_binding_count": 1, "matched_session": {"found": True, "binding_id": bid},
                },
                "lamac": {
                    "node_id": "lamac", "reachable": True, "ready": True, "runtime_kind": "native",
                    "active_bindings": [], "active_binding_count": 0, "matched_session": {"found": True, "binding_id": bid},
                },
            }
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=lambda node, **kw: dict(probes_live[node.id]))
            self.assertEqual(router.resolve_session_node(ephemeral_sid), "win-mac")

            # Case B: failover from offline lamac -> win-mac rewrites ephemeral sessionId to canonical binding_id
            store2 = acp_pool.PoolStateStore(Path(folder) / "pool-state-2.sqlite3")
            store2.record_sticky([f"session:{ephemeral_sid}", f"binding:{bid}"], "lamac", binding_id=bid)
            probes_failover = {
                "win-mac": {
                    "node_id": "win-mac", "reachable": True, "ready": True, "runtime_kind": "maclator",
                    "one_active_busy": False, "active_bindings": [], "matched_session": {"found": True, "binding_id": bid},
                },
                "lamac": {
                    "node_id": "lamac", "reachable": False, "ready": False, "error": "offline",
                },
            }
            router2 = acp_pool.ACPPoolRouter(cfg, state_store=store2, probe_fn=lambda node, **kw: dict(probes_failover[node.id]))
            new_owner = router2.resolve_session_node(ephemeral_sid)
            self.assertEqual(new_owner, "win-mac")
            prepared = router2._prepare_request_for_node(
                cfg.node_by_id("win-mac"),
                {"jsonrpc": "2.0", "id": 99, "method": "session/prompt", "params": {"sessionId": ephemeral_sid, "prompt": []}},
            )
            self.assertEqual(prepared["params"]["sessionId"], bid)

    def test_enrich_model_config_options_backfills_when_peer_catalog_empty(self):
        result = {
            "sessionId": "gemini-acp-session-test",
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "name": "Gemini model",
                    "type": "select",
                    "currentValue": "gemini-desktop",
                    "options": [{"value": "gemini-desktop", "name": "Use Gemini’s current model"}],
                }
            ],
        }
        fake_models = {
            "gemini-8b0ee5cabd04d5ba": {"label": "日常帮助、4 Hydrogen", "available": True},
            "gemini-5fd0a487730c84de": {"label": "更深入的分析、4 Neon", "available": True},
        }
        with mock.patch.object(acp, "task_models", return_value=fake_models):
            acp_pool._enrich_model_config_options(result)
        opts = result["configOptions"][0]["options"]
        self.assertEqual(
            [o["value"] for o in opts],
            ["gemini-desktop", "gemini-8b0ee5cabd04d5ba", "gemini-5fd0a487730c84de"],
        )

    def test_node_status_finds_acp_session_prefix_mismatch_and_null_updated_at(self):
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder)
            with mock.patch.object(server, "SUPPORT", support), \
                 mock.patch.object(server, "daemon_ping", return_value={"status": "ok", "queued": 0}), \
                 mock.patch.object(server, "_read_gemini_mcp_gate_state", return_value=None), \
                 mock.patch.object(acp, "_chat_store_id_maps", return_value=({}, {})):
                bid = "gemini-8bd171e933de887983d56462"
                with server.journal() as db:
                    server.journal_store.save_conversation(db, {
                        "binding_id": bid,
                        "conversation_id": "c_3e5a655bc878a53d",
                        "title": "Prefix Match Test",
                        "messages": [],
                        "unreadable_rows": 0,
                        "updated_at": 1700000100.0,
                    })
                    # Two tasks with NULL updated_at; second row has the newer binding_id
                    db.execute(
                        "INSERT INTO task(id, item, active) VALUES (?, ?, 0)",
                        ("acp-old", json.dumps({
                            "task_id": "acp-old",
                            "acp_session": "gemini-t3-1e0445e6b5e0ec3968b21202",
                            "binding_id": "gemini-000000000000000000000000",
                            "conversation_id": "c_old",
                            "status": "completed",
                            "updated_at": None,
                        })),
                    )
                    db.execute(
                        "INSERT INTO task(id, item, active) VALUES (?, ?, 0)",
                        ("acp-new", json.dumps({
                            "task_id": "acp-new",
                            "acp_session": "gemini-t3-1e0445e6b5e0ec3968b21202",
                            "binding_id": bid,
                            "conversation_id": "c_3e5a655bc878a53d",
                            "status": "completed",
                            "updated_at": None,
                        })),
                    )
                    db.commit()
                st = acp.node_status(
                    find_session="gemini-acp-session-1e0445e6b5e0ec3968b21202-d0919dc9b24244acaa2312fd6b3226a1"
                )
                matched = st["matched_session"]
                self.assertIsNotNone(matched)
                self.assertTrue(matched["found"])
                self.assertEqual(matched["binding_id"], bid)
                self.assertEqual(matched["conversation_id"], "c_3e5a655bc878a53d")
                self.assertEqual(matched["acp_session"], "gemini-t3-1e0445e6b5e0ec3968b21202")
                self.assertEqual(matched["updated_at"], 1700000100.0)

    def test_probe_session_new_does_not_leak_lease_or_pollute_sticky_and_purges_old_probes(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            # Pre-seed stale probe sticky row and expired lease
            store.record_sticky([f"session:{acp_pool.EMPTY_PROBE_SESSION_PREFIX}stale"], "win-mac")
            store.acquire_lease("win-mac", session_key="stale", ttl=-10.0)
            # Re-init should purge both
            store2 = acp_pool.PoolStateStore(cfg.state_db)
            self.assertEqual(store2.list_sticky(), [])
            self.assertEqual(store2.active_lease_counts(), {})

            probe_sid = f"{acp_pool.EMPTY_PROBE_SESSION_PREFIX}11112222333344445555666677778888"
            fake_worker = mock.MagicMock()
            fake_worker.alive = True
            fake_worker.call_sync.return_value = {"jsonrpc": "2.0", "id": 1, "result": {"sessionId": probe_sid}}

            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "runtime_kind": "maclator", "one_active_busy": False},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "runtime_kind": "native", "one_active_busy": False},
            }
            router = acp_pool.ACPPoolRouter(cfg, state_store=store2, probe_fn=lambda node, **kw: dict(probes[node.id]))
            router.workers["lamac"] = fake_worker

            sent = []
            done = threading.Event()

            def _capture(payload):
                sent.append(payload)
                done.set()

            with mock.patch.object(acp_pool, "_send_json", side_effect=_capture), \
                 mock.patch.object(acp_pool, "_enrich_model_config_options"):
                router.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}})
                self.assertTrue(done.wait(timeout=3.0))

            self.assertEqual(sent[0]["result"]["sessionId"], probe_sid)
            # Atomic 15s alloc reservation lease may still be active right after session/new,
            # while no prompt/session lease or sticky record is created for probe sessions.
            self.assertEqual(store2.active_lease_counts(), {"lamac": 1})
            self.assertEqual(store2.list_sticky(), [])
            self.assertEqual(router.session_leases, {})

    def test_real_session_prompt_acquires_and_releases_lease_and_mirrors_thread_sticky(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            cfg.sync_on_complete = True
            store = acp_pool.PoolStateStore(cfg.state_db)
            real_sid = "gemini-acp-session-1e0445e6b5e0ec3968b21202-abcdef0123456789abcdef0123456789"
            fake_worker = mock.MagicMock()
            fake_worker.alive = True
            fake_worker.call_sync.return_value = {"jsonrpc": "2.0", "id": 1, "result": {"sessionId": real_sid}}

            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "runtime_kind": "maclator", "one_active_busy": False},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "runtime_kind": "native", "one_active_busy": False},
            }
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=lambda node, **kw: dict(probes[node.id]))
            router.workers["lamac"] = fake_worker

            mirror_called = threading.Event()
            mirrored = []

            def _fake_push(peer, owner_node_id, keys, **kw):
                mirrored.append((peer.id, owner_node_id, list(keys)))
                mirror_called.set()
                return True

            done_new = threading.Event()
            prompt_sent = threading.Event()
            fake_worker.send.side_effect = lambda msg, **kw: prompt_sent.set()

            with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-mirror-1"}), \
                 mock.patch.object(acp_pool, "_send_json", side_effect=lambda p: done_new.set()), \
                 mock.patch.object(acp_pool, "_enrich_model_config_options"), \
                 mock.patch.object(acp_pool, "push_sticky_to_peer", side_effect=_fake_push):
                router.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}})
                self.assertTrue(done_new.wait(timeout=3.0))
                self.assertTrue(mirror_called.wait(timeout=3.0))
                # Only the short atomic alloc reservation lease is held on session/new (no prompt lease)
                self.assertEqual(store.active_lease_counts(), {"lamac": 1})
                self.assertEqual(router.session_leases, {})
                self.assertEqual(mirrored[0][0], "win-mac")
                self.assertEqual(mirrored[0][1], "lamac")
                self.assertIn("thread:thread-mirror-1", mirrored[0][2])

                # Sending session/prompt acquires prompt lease; worker response releases it
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/prompt",
                    "params": {"sessionId": real_sid, "prompt": [{"type": "text", "text": "hi"}]},
                })
                self.assertTrue(prompt_sent.wait(timeout=3.0))
                self.assertEqual(store.active_lease_counts(), {"lamac": 2})
                self.assertEqual(len(router.session_leases), 1)

                router._handle_worker_message("lamac", {"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "end_turn"}})
                self.assertEqual(store.active_lease_counts(), {"lamac": 1})
                self.assertEqual(router.session_leases, {})


class ACPPoolTargetEnvironmentTest(unittest.TestCase):
    def _make_config(self, folder: str, *, default_node=None) -> acp_pool.PoolConfig:
        return acp_pool.PoolConfig(
            nodes=[
                acp_pool.NodeConfig(id="win-mac", hosts=["win-mac"], is_local=False, label="WinMac 主力机"),
                acp_pool.NodeConfig(id="lamac", hosts=["local"], is_local=True, label="LAMac 备机"),
            ],
            self_node="lamac",
            default_node=default_node,
            state_db=Path(folder) / "pool-state.sqlite3",
            sync_on_complete=False,
        )

    def test_web_ready_preferred_node_survives_native_window_block(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            probes = {
                "win-mac": {
                    "node_id": "win-mac", "reachable": True, "ready": True,
                    "idle": True, "load_score": 0,
                },
                "lamac": {
                    "node_id": "lamac", "reachable": True, "ready": False,
                    "web_ready": True, "block_reason": "window_not_ready",
                    "idle": True, "load_score": 0,
                },
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda node, **_kw: dict(probes[node.id]),
            )
            router.session_preferred_nodes["s1"] = "lamac"
            self.assertEqual(router.resolve_session_node("s1"), "lamac")

    def test_pool_config_labels_default_node_and_resolve_target(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg_file = Path(folder) / "pool.json"
            cfg_file.write_text(
                json.dumps({
                    "self_node": "lamac",
                    "default_node": "win-mac",
                    "nodes": [
                        {"id": "win-mac", "hosts": ["win-mac"], "label": "WinMac 主力机"},
                        {"id": "lamac", "hosts": ["local"], "label": "LAMac"},
                    ],
                }),
                encoding="utf-8",
            )
            opts = acp_pool.build_parser().parse_args(["--config", str(cfg_file)])
            cfg = acp_pool.load_pool_config(opts)
            self.assertEqual(cfg.default_node, "win-mac")
            self.assertEqual(cfg.node_by_id("win-mac").display_name(), "WinMac 主力机 (win-mac)")
            self.assertEqual(cfg.resolve_node_target("auto"), None)
            self.assertEqual(cfg.resolve_node_target("自动调度"), None)
            self.assertEqual(cfg.resolve_node_target("WIN-MAC"), "win-mac")
            self.assertEqual(cfg.resolve_node_target("WinMac 主力机"), "win-mac")
            with self.assertRaises(acp_pool.PoolError):
                cfg.resolve_node_target("nonexistent-box")

    def test_environment_config_option_injection_hot_switch_and_inflight_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            bid = "gemini-" + "d" * 24
            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "maclator"},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "native"},
            }
            workers: dict[str, _FakeACPProcess] = {}

            def fake_popen(cmd, **kwargs):
                nid = "lamac" if cmd[0] == acp_pool.DEFAULT_REMOTE_PYTHON else "win-mac"
                proc = _FakeACPProcess(nid)
                workers[nid] = proc
                return proc

            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                popen=fake_popen,
                probe_fn=lambda node, **kw: dict(probes[node.id]),
            )

            out: list[dict] = []
            ev = threading.Event()

            def _capture(msg):
                out.append(msg)
                if "id" in msg and ("result" in msg or "error" in msg):
                    ev.set()

            with mock.patch.object(acp_pool, "_send_json", side_effect=_capture), \
                 mock.patch.object(acp_pool, "_enrich_model_config_options"), \
                 mock.patch.object(router, "_failover_binding", return_value=bid) as mock_sync:
                router.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                out.clear()
                ev.clear()

                # 1. session/new injects environment configOption (defaults to auto, allocated to native lamac)
                router.handle_request({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}})
                self.assertTrue(ev.wait(timeout=3.0))
                new_res = next(m for m in out if m.get("id") == 2)["result"]
                sid = new_res["sessionId"]
                env_opt = next(o for o in new_res["configOptions"] if o["id"] == acp_pool.ENV_CONFIG_ID)
                self.assertEqual(env_opt["currentValue"], "auto")
                self.assertEqual([o["value"] for o in env_opt["options"]], ["auto", "win-mac", "lamac"])
                self.assertEqual(router.session_nodes[sid], "lamac")

                # 2. Hot-switch via session/set_config_option(configId="environment") -> win-mac
                out.clear()
                ev.clear()
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "environment", "value": "win-mac"},
                })
                self.assertTrue(ev.wait(timeout=3.0))
                set_res = next(m for m in out if m.get("id") == 3)["result"]
                env_opt2 = next(o for o in set_res["configOptions"] if o["id"] == acp_pool.ENV_CONFIG_ID)
                self.assertEqual(env_opt2["currentValue"], "win-mac")
                self.assertEqual(router.session_nodes[sid], "win-mac")
                self.assertEqual(store.lookup_sticky([f"session:{sid}"])["preferred_node"], "win-mac")
                mock_sync.assert_called_once()
                # Downstream worker never receives environment set_config_option
                for proc in workers.values():
                    self.assertFalse(any(m.get("method") == "session/set_config_option" for m in proc.received))

                # 3. Guard: reject environment switch while a prompt is in-flight
                router.inflight_prompts[999] = ("win-mac", sid, bid)
                out.clear()
                ev.clear()
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "environment", "value": "lamac"},
                })
                self.assertTrue(ev.wait(timeout=3.0))
                err_msg = next(m for m in out if m.get("id") == 4)
                self.assertIn("error", err_msg)
                self.assertIn("等待本轮完成", err_msg["error"]["message"])
                router.inflight_prompts.pop(999, None)
            router.shutdown()

    def test_env_slash_commands_and_global_default_persistence(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "maclator"},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "native"},
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda node, **kw: dict(probes[node.id]),
            )
            fake_win = mock.MagicMock()
            fake_win.alive = True
            fake_win.call_sync.return_value = {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"sessionId": "gemini-acp-session-new-default-1", "configOptions": []},
            }
            router.workers["win-mac"] = fake_win

            out: list[dict] = []
            ev = threading.Event()

            def _capture(msg):
                out.append(msg)
                if "id" in msg and ("result" in msg or "error" in msg):
                    ev.set()

            sid = "gemini-acp-session-env-cmd-1"
            store.record_sticky([f"session:{sid}"], "lamac")

            with mock.patch.object(acp_pool, "_send_json", side_effect=_capture), \
                 mock.patch.object(acp_pool, "_enrich_model_config_options"):
                # 1. /env default win-mac persists global default
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "/env default win-mac"}]},
                })
                self.assertTrue(ev.wait(timeout=3.0))
                self.assertEqual(store.get_setting("default_node"), "win-mac")
                self.assertTrue(any("全局默认工作环境" in (m.get("params", {}).get("update", {}).get("content", {}).get("text", "")) for m in out))

                # 2. Next session/new honors persisted global default (win-mac)
                out.clear()
                ev.clear()
                router.handle_request({"jsonrpc": "2.0", "id": 11, "method": "session/new", "params": {}})
                self.assertTrue(ev.wait(timeout=3.0))
                res_new = next(m for m in out if m.get("id") == 11)["result"]
                self.assertEqual(router.session_nodes["gemini-acp-session-new-default-1"], "win-mac")
                env_opt = next(o for o in res_new["configOptions"] if o["id"] == acp_pool.ENV_CONFIG_ID)
                self.assertEqual(env_opt["currentValue"], "win-mac")

                # 3. /env status displays current session + default + node health
                out.clear()
                ev.clear()
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "/env"}]},
                })
                self.assertTrue(ev.wait(timeout=3.0))
                status_texts = [
                    m.get("params", {}).get("update", {}).get("content", {}).get("text", "")
                    for m in out
                    if m.get("method") == "session/update"
                ]
                self.assertTrue(any("当前会话偏好" in t and "WinMac 主力机" in t for t in status_texts))

                # 4. available_commands_update injects /env command
                out.clear()
                router._handle_worker_message("lamac", {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "available_commands_update", "availableCommands": [{"name": "sync"}]},
                    },
                })
                cmds = out[0]["params"]["update"]["availableCommands"]
                self.assertTrue(any(c.get("name") == "env" for c in cmds))

    def test_soft_preference_fallback_and_auto_recovery_on_next_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            bid = "gemini-" + "e" * 24
            sid = "gemini-acp-session-soft-pref-1"
            store.record_sticky([f"session:{sid}", f"binding:{bid}"], "win-mac", binding_id=bid, preferred_node="win-mac")

            probe_state = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": False, "block_reason": "screen_locked"},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "native"},
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda node, **kw: dict(probe_state[node.id]),
            )
            fake_lamac = mock.MagicMock()
            fake_lamac.alive = True
            router.workers["lamac"] = fake_lamac
            fake_win = mock.MagicMock()
            fake_win.alive = True
            router.workers["win-mac"] = fake_win

            thoughts: list[str] = []

            def _capture(msg):
                if msg.get("method") == "session/update":
                    upd = msg.get("params", {}).get("update", {})
                    if upd.get("sessionUpdate") == "agent_thought_chunk":
                        thoughts.append(upd.get("content", {}).get("text", ""))

            with mock.patch.object(acp_pool, "_send_json", side_effect=_capture), \
                 mock.patch.object(router, "_failover_binding", return_value=bid) as mock_sync:
                # Turn 1: win-mac locked -> soft fallback to lamac, preserve preferred_node='win-mac'
                chosen1 = router.resolve_session_node(sid, for_new=False)
                self.assertEqual(chosen1, "lamac")
                sticky_after_fallback = store.lookup_sticky([f"session:{sid}"])
                self.assertEqual(sticky_after_fallback["node_id"], "lamac")
                self.assertEqual(sticky_after_fallback["preferred_node"], "win-mac")
                self.assertTrue(any("自动降级" in t and "screen_locked" in t for t in thoughts))
                self.assertEqual(mock_sync.call_count, 1)

                # Turn 2: win-mac recovers -> bypass stale cache to lamac, auto-switch back to win-mac
                thoughts.clear()
                probe_state["win-mac"] = {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True, "runtime_kind": "maclator"}
                chosen2 = router.resolve_session_node(sid, for_new=False)
                self.assertEqual(chosen2, "win-mac")
                sticky_after_recover = store.lookup_sticky([f"session:{sid}"])
                self.assertEqual(sticky_after_recover["node_id"], "win-mac")
                self.assertEqual(sticky_after_recover["preferred_node"], "win-mac")
                self.assertTrue(any("已恢复就绪" in t for t in thoughts))
                self.assertEqual(mock_sync.call_count, 2)

                # Single-writer protection: active binding_lease on lamac still wins over preference
                store.acquire_binding_lease(bid, "lamac", session_key=sid)
                router.session_nodes.pop(sid, None)
                chosen3 = router.resolve_session_node(sid, for_new=False)
                self.assertEqual(chosen3, "lamac")

    def test_hot_switch_syncs_from_online_old_node_emits_config_update_and_replays_state(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            bid = "gemini-" + "f" * 24
            sid = "gemini-acp-session-review-fixes"
            store.record_sticky([f"session:{sid}", f"binding:{bid}"], "win-mac", binding_id=bid)

            probes = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True, "matched_session": {"found": True, "binding_id": bid}},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True, "matched_session": {"found": False}},
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda node, **kw: dict(probes[node.id]),
            )
            router._last_base_config_options = [{"id": "model", "category": "model", "type": "select", "currentValue": "gem-1", "options": [{"value": "gem-1", "name": "Gem 1"}]}]
            router.session_init_params[sid] = {"cwd": "/Users/dee/work/demo"}
            router.session_non_env_configs[sid] = {"model": "gem-1"}
            router.session_synced_workers[sid] = {"win-mac"}

            # 1. _failover_binding pulls binding from online old_node_id in 2-node pool
            exported_from: list[str] = []
            imported_to: list[str] = []
            with mock.patch.object(acp_pool, "export_node_bindings", side_effect=lambda node, **kw: exported_from.append(node.id) or [{"binding_id": bid}]), \
                 mock.patch.object(acp_pool, "import_node_bindings", side_effect=lambda node, rows, **kw: imported_to.append(node.id)), \
                 mock.patch.object(acp_pool, "export_node_goals", return_value=[]):
                out_bid = router._failover_binding(sid, "win-mac", "lamac", probes, {"binding_id": bid})
                self.assertEqual(out_bid, bid)
                self.assertEqual(exported_from, ["win-mac"])
                self.assertEqual(imported_to, ["lamac"])

            # 2. /env set emits config_option_update with fallback base_opts
            sent_msgs: list[dict] = []
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent_msgs.append), \
                 mock.patch.object(router, "_failover_binding", return_value=bid), \
                 mock.patch.object(router, "_mirror_sticky_async"):
                router._handle_env_command(99, sid, "set", "lamac")
            cfg_updates = [
                m for m in sent_msgs
                if m.get("method") == "session/update"
                and m.get("params", {}).get("update", {}).get("sessionUpdate") == "config_option_update"
            ]
            self.assertEqual(len(cfg_updates), 1)
            opt_ids = [o["id"] for o in cfg_updates[0]["params"]["update"]["configOptions"]]
            self.assertIn("model", opt_ids)
            self.assertIn("environment", opt_ids)

            # 3. _ensure_worker_session_state replays model and _prepare_request_for_node attaches cwd
            fake_worker = mock.MagicMock()
            fake_worker.call_sync.return_value = {"jsonrpc": "2.0", "id": 1, "result": {}}
            router._ensure_worker_session_state("lamac", sid, fake_worker)
            fake_worker.call_sync.assert_called_once_with(
                "session/set_model", {"sessionId": bid, "modelId": "gem-1"}, timeout=5.0
            )
            prepared = router._prepare_request_for_node(
                cfg.node_by_id("lamac"),
                {"jsonrpc": "2.0", "id": 100, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}},
            )
            self.assertEqual(prepared["params"].get("cwd"), "/Users/dee/work/demo")

    def test_pool_hot_reload_state_roundtrip_and_idle_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = self._make_config(folder)
            store = acp_pool.PoolStateStore(cfg.state_db)
            router = acp_pool.ACPPoolRouter(cfg, state_store=store)
            router.init_request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
            router.session_nodes["s1"] = "win-mac"
            router.session_bindings["s1"] = "gemini-" + "a" * 24
            router.session_preferred_nodes["s1"] = "win-mac"
            router.session_init_params["s1"] = {"cwd": "/tmp/demo"}
            router.session_non_env_configs["s1"] = {"model": "gem-pro"}
            router.session_synced_workers["s1"] = {"win-mac"}
            router._last_base_config_options = [{"id": "model", "type": "select", "currentValue": "gem-pro", "options": []}]

            # Idle gate checks
            self.assertTrue(router.is_idle())
            router._active_guarded_tasks = 1
            self.assertFalse(router.is_idle())
            router._active_guarded_tasks = 0
            router.inflight_prompts[42] = ("win-mac", "s1", None)
            self.assertFalse(router.is_idle())
            router.inflight_prompts.clear()
            self.assertTrue(router.is_idle())

            # Save & load hot state roundtrip + file cleanup
            state_path = acp_pool._save_pool_hot_state(router, '{"jsonrpc":"2.0","id":2,"method":"session/list"}\n', b"rem")
            self.assertTrue(Path(state_path).exists())
            os.environ[acp_pool.POOL_HOT_STATE_ENV] = state_path
            loaded = acp_pool._load_pool_hot_state()
            self.assertFalse(Path(state_path).exists())
            self.assertEqual(loaded["pending_line"], '{"jsonrpc":"2.0","id":2,"method":"session/list"}\n')

            restored = acp_pool.ACPPoolRouter(cfg, state_store=store)
            restored.import_hot_state(loaded["router"])
            self.assertEqual(restored.init_request["method"], "initialize")
            self.assertEqual(restored.session_nodes["s1"], "win-mac")
            self.assertEqual(restored.session_preferred_nodes["s1"], "win-mac")
            self.assertEqual(restored.session_init_params["s1"]["cwd"], "/tmp/demo")
            self.assertEqual(restored.session_non_env_configs["s1"]["model"], "gem-pro")
            # Workers are freshly spawned after execv, so synced set must be cleared
            self.assertEqual(restored.session_synced_workers, {})

            # Syntax gate rejects broken py/json and accepts valid files
            good_py = Path(folder) / "good.py"
            good_py.write_text("x = 1\n", encoding="utf-8")
            good_json = Path(folder) / "pool.json"
            good_json.write_text('{"nodes":[]}\n', encoding="utf-8")
            self.assertTrue(acp_pool._pool_hot_reload_syntax_ok([good_py, good_json]))
            bad_py = Path(folder) / "bad.py"
            bad_py.write_text("def broken(:\n", encoding="utf-8")
            self.assertFalse(acp_pool._pool_hot_reload_syntax_ok([good_py, bad_py]))
            bad_json = Path(folder) / "bad.json"
            bad_json.write_text("{broken", encoding="utf-8")
            self.assertFalse(acp_pool._pool_hot_reload_syntax_ok([good_py, bad_json]))

    def test_casual_sync_on_screen_locked_node_skips_unnecessary_failover_but_pending_allows_it(self):
        with tempfile.TemporaryDirectory() as folder:
            store = acp_pool.PoolStateStore(Path(folder) / "state.sqlite3")
            cfg = acp_pool.PoolConfig(
                nodes=[
                    acp_pool.NodeConfig(id="win-mac", hosts=["win-mac"], is_local=False, label="WinMac 主力机"),
                    acp_pool.NodeConfig(id="lamac", hosts=["local"], is_local=True, label="LAMac 备机"),
                ],
                allow_failover=True,
            )
            sid = "gemini-acp-session-locked-sync-1"
            bid = "gemini-" + "c" * 24
            store.record_sticky(acp_pool._sticky_keys_for(sid, binding_id=bid), "win-mac", binding_id=bid)

            # Case 1: locked node with NO pending/failed turn -> short-circuit bare /sync without cloning
            def probe_locked_clean(node, **_kw):
                return {
                    "node_id": node.id,
                    "reachable": True,
                    "ready": False,
                    "block_reason": "screen_locked",
                    "active_bindings": [],
                    "matched_session": {"found": True, "binding_id": bid, "latest_status": "completed"},
                }

            sent = []
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=probe_locked_clean)
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent.append):
                self.assertTrue(router._maybe_short_circuit_locked_casual_sync(99, sid))
            self.assertTrue(any(m.get("id") == 99 and m.get("result", {}).get("stopReason") == "end_turn" for m in sent))
            self.assertTrue(any("锁屏" in str(m) and "/sync retry" in str(m) for m in sent))

            # Case 2: locked node WITH a failed/pending turn -> allow cross-node failover
            def probe_locked_pending(node, **_kw):
                return {
                    "node_id": node.id,
                    "reachable": True,
                    "ready": False,
                    "block_reason": "screen_locked",
                    "active_bindings": [],
                    "matched_session": {"found": True, "binding_id": bid, "latest_status": "task_failed"},
                }

            router2 = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=probe_locked_pending)
            self.assertFalse(router2._maybe_short_circuit_locked_casual_sync(100, sid))

    def test_handle_worker_message_rewrites_failover_alias_session_id(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(td)
            cfg.sync_on_complete = False
            store = acp_pool.PoolStateStore(cfg.state_db)
            router = acp_pool.ACPPoolRouter(cfg, state_store=store)
            orig_sid = "12bed13a-805a-4e47-ab91-d14633a2a9b4"
            alias_bid = "gemini-9155bbe610e5683d03d0386f"
            router.session_failover_aliases[orig_sid] = alias_bid
            router.session_bindings[orig_sid] = alias_bid
            router.inflight_prompts[7] = ("lamac", orig_sid, alias_bid)
            router.inflight_failover_meta[7] = {
                "request": {},
                "session_id": orig_sid,
                "node_id": "lamac",
                "binding_id": alias_bid,
                "tried_nodes": ["lamac"],
                "submitted_progress": False,
            }
            sent = []
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent.append):
                router._handle_worker_message("lamac", {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": alias_bid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "hello after failover"},
                        },
                    },
                })
                router._handle_worker_message("lamac", {
                    "jsonrpc": "2.0",
                    "id": 999,
                    "method": "elicitation/create",
                    "params": {"sessionId": alias_bid, "message": "confirm"},
                })
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["params"]["sessionId"], orig_sid)
            self.assertEqual(sent[1]["params"]["sessionId"], orig_sid)
            self.assertTrue(router.inflight_failover_meta[7]["submitted_progress"])

    def test_post_prompt_sync_probes_failover_alias_binding(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(td)
            cfg.sync_on_complete = True
            store = acp_pool.PoolStateStore(cfg.state_db)
            orig_sid = "12bed13a-805a-4e47-ab91-d14633a2a9b4"
            alias_bid = "gemini-9155bbe610e5683d03d0386f"
            probed_sessions = []

            def fake_probe(node, **kw):
                probed_sessions.append(kw.get("find_session"))
                return {
                    "node_id": node.id,
                    "reachable": True,
                    "ready": True,
                    "matched_session": {
                        "found": True,
                        "binding_id": alias_bid,
                        "conversation_id": "sidebar.conversation.c_alias",
                        "robin_conversation_id": "c_alias",
                        "title": "Alias Session",
                    },
                }

            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=fake_probe)
            router.session_failover_aliases[orig_sid] = alias_bid
            router._post_prompt_sync("lamac", orig_sid)
            self.assertEqual(probed_sessions, [alias_bid])
            sticky = store.lookup_sticky(acp_pool._sticky_keys_for(orig_sid))
            self.assertIsNotNone(sticky)
            self.assertEqual(sticky["binding_id"], alias_bid)
            self.assertEqual(sticky["robin_conversation_id"], "c_alias")

    def test_soft_fallback_notice_deduplicated_and_prompt_only(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(td)
            store = acp_pool.PoolStateStore(cfg.state_db)
            sid = "sess-dedup-1"
            store.record_sticky(
                acp_pool._sticky_keys_for(sid),
                "win-mac",
                preferred_node="win-mac",
            )
            win_ready = {"value": False}

            def fake_probe(node, **_kw):
                if node.id == "win-mac":
                    return {
                        "node_id": "win-mac",
                        "reachable": True,
                        "ready": win_ready["value"],
                        "block_reason": None if win_ready["value"] else "screen_locked",
                        "active_bindings": [],
                    }
                return {"node_id": "lamac", "reachable": True, "ready": True, "active_bindings": []}

            thoughts = []
            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=fake_probe)
            with mock.patch.object(router, "_emit_thought", side_effect=lambda _s, t: thoughts.append(t)):
                # Non-prompt RPCs (emit_notices=False) stay silent
                self.assertEqual(router.resolve_session_node(sid, emit_notices=False), "lamac")
                self.assertEqual(thoughts, [])
                # First prompt turn emits fallback notice once
                self.assertEqual(router.resolve_session_node(sid, emit_notices=True), "lamac")
                self.assertEqual(len(thoughts), 1)
                self.assertIn("首选工作环境", thoughts[0])
                # Second prompt turn while still degraded suppresses duplicate notice
                self.assertEqual(router.resolve_session_node(sid, emit_notices=True), "lamac")
                self.assertEqual(len(thoughts), 1)
                # Preferred node recovers -> emits recovery notice and clears dedup state
                win_ready["value"] = True
                self.assertEqual(router.resolve_session_node(sid, emit_notices=True), "win-mac")
                self.assertEqual(len(thoughts), 2)
                self.assertIn("已恢复就绪", thoughts[1])
                # Later degradation emits again
                win_ready["value"] = False
                self.assertEqual(router.resolve_session_node(sid, emit_notices=True), "lamac")
                self.assertEqual(len(thoughts), 3)

    def test_control_plane_rpc_and_cooldown_skip_ssh_probes(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._make_config(td)
            store = acp_pool.PoolStateStore(cfg.state_db)
            sid = "sess-control-fastpath-1"
            store.record_sticky(acp_pool._sticky_keys_for(sid), "lamac", preferred_node="win-mac")
            probe_calls = []

            def fail_if_probed(node, **_kw):
                probe_calls.append(node.id)
                return {"node_id": node.id, "reachable": True, "ready": node.id == "lamac", "active_bindings": []}

            router = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=fail_if_probed)
            fake_lamac = mock.MagicMock()
            fake_lamac.alive = True
            router.workers["lamac"] = fake_lamac
            router.session_nodes[sid] = "lamac"

            # Control-plane RPC (allow_failover=False) returns immediately with 0 probes
            self.assertEqual(router.resolve_session_node(sid, allow_failover=False, emit_notices=False), "lamac")
            self.assertEqual(probe_calls, [])

            # Turn-boundary RPC while preferred_node is in circuit-breaker cooldown also skips probes
            router._degraded_until["win-mac"] = acp_pool.time.monotonic() + 60.0
            self.assertEqual(router.resolve_session_node(sid, allow_failover=True, emit_notices=True), "lamac")
            self.assertEqual(probe_calls, [])


if __name__ == "__main__":
    unittest.main()
