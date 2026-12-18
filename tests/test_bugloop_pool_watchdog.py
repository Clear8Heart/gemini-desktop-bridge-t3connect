import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_pool  # noqa: E402
import daemon_client  # noqa: E402
import doctor  # noqa: E402
import gemini_watchdog  # noqa: E402
import peer_lease  # noqa: E402
import pool_state  # noqa: E402
import pool_transport  # noqa: E402
import state_machine  # noqa: E402


class TestBugloopPoolWatchdog(unittest.TestCase):
    def test_push_sticky_passes_robin_conversation_id_and_cli_records_it(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return mock.Mock(returncode=0, stdout="", stderr="")

        peer = pool_state.NodeConfig(
            id="lamac",
            hosts=["lamac.local"],
            is_local=False,
            remote_acp="/ws/code/bridge/remote_acp.py",
            remote_python="/usr/bin/python3",
        )
        pool_transport.push_sticky_to_peer(
            peer,
            "win-mac",
            ["k1"],
            binding_id="b1",
            conversation_id="conv-1",
            robin_conversation_id="robin-99",
            title="Test",
            run_fn=fake_run,
        )
        joined = " ".join(captured["cmd"])
        self.assertIn("--robin-conversation-id", joined)
        self.assertIn("robin-99", joined)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "pool.sqlite3"
            rc = acp_pool.main([
                "--state-db", str(db_path),
                "--record-sticky", "win-mac", "k1",
                "--binding-id", "b1",
                "--conversation-id", "conv-1",
                "--robin-conversation-id", "robin-99",
            ])
            self.assertEqual(rc, 0)
            row = pool_state.PoolStateStore(db_path).lookup_sticky(["k1"])
            self.assertEqual(row["robin_conversation_id"], "robin-99")

    def test_watchdog_load_state_preserves_last_relaunch_at(self):
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state.json"
            self.assertEqual(gemini_watchdog.load_state(st)["last_relaunch_at"], 0.0)
            st.write_text(json.dumps({"last_relaunch_at": 12345.5}), encoding="utf-8")
            self.assertEqual(gemini_watchdog.load_state(st)["last_relaunch_at"], 12345.5)

    def test_lookup_sticky_prefers_newer_row_outside_tie_window(self):
        with tempfile.TemporaryDirectory() as td:
            store = pool_state.PoolStateStore(Path(td) / "pool.sqlite3")
            store.record_sticky(["preferred_key"], "win-mac", updated_at=100.0)
            store.record_sticky(["fallback_key"], "lamac", updated_at=105.0)
            chosen = store.lookup_sticky(["preferred_key", "fallback_key"])
            self.assertEqual(chosen["node_id"], "lamac")

            store.record_sticky(["tie_pref"], "win-mac", updated_at=100.0)
            store.record_sticky(["tie_fall"], "lamac", updated_at=100.5)
            chosen_tie = store.lookup_sticky(["tie_pref", "tie_fall"])
            self.assertEqual(chosen_tie["node_id"], "win-mac")

    def test_server_request_id_namespacing_and_exit_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = acp_pool.PoolConfig(
                nodes=[
                    pool_state.NodeConfig(id="win-mac", hosts=["local"], is_local=True),
                    pool_state.NodeConfig(id="lamac", hosts=["local"], is_local=True),
                ],
                state_db=Path(td) / "pool.sqlite3",
                self_node="win-mac",
            )
            router = acp_pool.ACPPoolRouter(cfg, state_store=pool_state.PoolStateStore(cfg.state_db))
            sent_to_client = []
            w1 = mock.Mock()
            w2 = mock.Mock()
            router.workers["win-mac"] = w1
            router.workers["lamac"] = w2
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent_to_client.append):
                router._handle_worker_message("win-mac", {"jsonrpc": "2.0", "id": 7, "method": "elicitation/create", "params": {}})
                router._handle_worker_message("lamac", {"jsonrpc": "2.0", "id": 7, "method": "elicitation/create", "params": {}})

            self.assertEqual(len(sent_to_client), 2)
            id1, id2 = sent_to_client[0]["id"], sent_to_client[1]["id"]
            self.assertNotEqual(id1, id2)

            router.handle_request({"jsonrpc": "2.0", "id": id2, "result": {"action": "accept"}})
            w2.send.assert_called_once_with({"jsonrpc": "2.0", "id": 7, "result": {"action": "accept"}}, track_client_id=False)
            self.assertIn(id1, router.pending_server_requests)

            router._on_worker_exit("win-mac", w1, orphaned_ids=[])
            self.assertNotIn(id1, router.pending_server_requests)

    def test_doctor_uptime_seconds_and_watchdog_startup_grace(self):
        ps_out = "1234 5.0 102400 02:30 /Applications/Gemini.app/Contents/MacOS/Gemini\n"
        info = doctor.check_gemini_process(ps_output=ps_out)
        self.assertEqual(info["uptime_seconds"], 150.0)
        self.assertEqual(info["uptime_hours"], 0.0)

        decision = gemini_watchdog.evaluate_watchdog(
            {"running": True, "pid": 1234, "overloaded": True, "uptime_seconds": 60.0, "uptime_hours": 0.0},
            {"ax_consecutive_timeouts": 5},
            0, False, 100.0, {}, time.time(),
            policy={"startup_grace_seconds": 120.0},
        )
        self.assertEqual(decision["reason"], "startup_grace")

        decision_after = gemini_watchdog.evaluate_watchdog(
            {"running": True, "pid": 1234, "overloaded": True, "uptime_seconds": 180.0, "uptime_hours": 0.0},
            {"ax_consecutive_timeouts": 5},
            0, False, 100.0, {}, time.time(),
            policy={"startup_grace_seconds": 120.0},
        )
        self.assertNotEqual(decision_after["reason"], "startup_grace")

    def test_peer_lease_dot_tmp_and_minor_negative_clock_skew(self):
        with tempfile.TemporaryDirectory() as td:
            support = Path(td) / "support"
            leases = Path(td) / "leases"
            support.mkdir()
            (support / "pool.json").write_text(
                json.dumps({
                    "account": "acct",
                    "self_node": "win-mac",
                    "nodes": [{"id": "win-mac"}, {"id": "lamac"}],
                }),
                encoding="utf-8",
            )
            with mock.patch.object(peer_lease, "lease_dir", return_value=leases):
                original_replace = Path.replace
                seen_names = []

                def spy_replace(self_path, dst):
                    seen_names.append(self_path.name)
                    return original_replace(self_path, dst)

                with mock.patch.object(Path, "replace", spy_replace):
                    out = peer_lease.publish_active_run(
                        support,
                        {"task_id": "t1", "conversation_id": "c_abc123", "title": "hi"},
                        now=1000.0,
                    )
                self.assertIsNotNone(out)
                self.assertTrue(seen_names[0].startswith("."))
                self.assertTrue(seen_names[0].endswith(".tmp"))

                # Peer lease slightly in the future (-30s skew) should be tolerated (not skipped by age < -60)
                peer_file = leases / "acct__lamac__c_xyz.json"
                peer_file.write_text(json.dumps({
                    "account": "acct",
                    "owner_node": "lamac",
                    "key": "c_xyz",
                    "conversation_id": "c_xyz",
                    "status": "running",
                    "updated_at": 1030.0,
                    "lease_ttl_s": 5.0,
                }), encoding="utf-8")
                res = peer_lease.reconcile_peer_takeovers(
                    support,
                    sidebar_status={},
                    pin_fn=lambda *a, **k: True,
                    now=1000.0,
                    probe_host_fn=lambda *a, **k: False,
                )
                self.assertEqual(len(res["taken_over"]), 0)  # TTL still fresh
                # Skew beyond -60s ignored even with expired TTL
                peer_file.write_text(json.dumps({
                    "account": "acct",
                    "owner_node": "lamac",
                    "key": "c_xyz",
                    "conversation_id": "c_xyz",
                    "status": "running",
                    "updated_at": 1100.0,
                    "lease_ttl_s": 1.0,
                }), encoding="utf-8")
                res_far = peer_lease.reconcile_peer_takeovers(
                    support,
                    sidebar_status={},
                    pin_fn=lambda *a, **k: True,
                    now=1000.0,
                    probe_host_fn=lambda *a, **k: False,
                )
                self.assertEqual(res_far["taken_over"], [])

    def test_daemon_client_retries_blocking_io_error_on_send(self):
        fake_sock = mock.Mock()
        fake_sock.send.side_effect = [BlockingIOError(), 5, 1000]
        fake_sock.recv.side_effect = [json.dumps({"status": "ready"}).encode() + b"\n", b""]
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "bridge.sock"
            sock_path.write_text("", encoding="utf-8")
            with mock.patch.object(daemon_client.socket, "socket", return_value=fake_sock), \
                 mock.patch.object(daemon_client.select, "select", return_value=([fake_sock], [fake_sock], [])):
                res = daemon_client.invoke_daemon("ping", 5.0, socket_path_fn=lambda: sock_path)
        self.assertEqual(res.get("status"), "ready")
        self.assertGreaterEqual(fake_sock.send.call_count, 2)

    def test_watchdog_restart_refreshes_marker_around_offline_maintenance(self):
        calls = []
        with mock.patch.object(gemini_watchdog.subprocess, "run", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(gemini_watchdog.os, "kill", side_effect=ProcessLookupError()), \
             mock.patch.object(gemini_watchdog.time, "sleep"), \
             mock.patch.object(gemini_watchdog, "write_restarting_marker", side_effect=lambda *a, **k: calls.append(("marker", k.get("phase")))), \
             mock.patch.object(gemini_watchdog, "maintain_offline_chat_store", side_effect=lambda: calls.append(("maintain", None))):
            gemini_watchdog.restart_gemini(99999, launcher="native", reason="freeze")
        self.assertEqual(calls, [("marker", "maintaining_store"), ("maintain", None), ("marker", "restarting")])

    def test_state_machine_conversation_not_found_converges_without_unlabelled_lookup(self):
        item = {"conversation_id": "c_bound", "status": "running"}
        target = {"allowUnlabelledLookup": False}
        t0 = 1000.0
        obs = state_machine.apply_convergence(
            item, target, {"status": "conversation_not_found"},
            raw_status="conversation_not_found", status="conversation_not_found", now=t0,
        )
        self.assertEqual(obs["status"], "conversation_not_found")
        self.assertEqual(item.get("not_found_checks", 0), 0)

        t_late = t0 + state_machine.CONVERSATION_NOT_FOUND_SECONDS + 1.0
        for _ in range(state_machine.CONVERSATION_NOT_FOUND_MAX_CHECKS):
            obs = state_machine.apply_convergence(
                item, target, {"status": "conversation_not_found"},
                raw_status="conversation_not_found", status="conversation_not_found", now=t_late,
            )
        self.assertEqual(obs["status"], "task_failed")
        self.assertEqual(obs["code"], "conversation_not_found")

    def test_probe_node_retries_transient_ssh_timeout_and_formats_error_cleanly(self):
        import subprocess
        node = pool_state.NodeConfig(
            id="deemac",
            hosts=["deemac"],
            remote_acp="~/acp.py",
            remote_python="python3",
            is_local=False,
        )
        # 1. Transient first timeout -> retries once and succeeds
        attempts = []

        def fake_run_retry(cmd, **kw):
            attempts.append(kw.get("timeout"))
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired(cmd, 4.0)
            return mock.Mock(returncode=0, stdout='{"ready": true, "idle": true}\n', stderr="")

        res = pool_transport.probe_node(node, timeout=4.0, run_fn=fake_run_retry)
        self.assertTrue(res["reachable"])
        self.assertTrue(res["ready"])
        self.assertEqual(len(attempts), 2)
        self.assertGreaterEqual(attempts[1], 8.0)

        # 2. Persistent timeout -> formatted concisely as ssh_probe_timeout without raw Command array leak
        def fake_run_always_timeout(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 4.0))

        res_fail = pool_transport.probe_node(node, timeout=4.0, run_fn=fake_run_always_timeout)
        self.assertFalse(res_fail["reachable"])
        self.assertIn("ssh_probe_timeout", res_fail["error"])
        self.assertNotIn("ControlMaster=no", res_fail["error"])

    def test_sticky_deemac_transient_probe_timeout_uses_live_worker_or_reprobe(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "pool.sqlite3"
            store = pool_state.PoolStateStore(db_path)
            cfg = pool_state.PoolConfig(
                account="winmac-lamac",
                self_node="win-mac",
                allow_failover=True,
                probe_timeout=4.0,
                nodes=[
                    pool_state.NodeConfig(id="win-mac", hosts=["local"], is_local=True, account="winmac-lamac"),
                    pool_state.NodeConfig(id="lamac", hosts=["lamac"], is_local=False, account="winmac-lamac"),
                    pool_state.NodeConfig(id="deemac", hosts=["deemac"], is_local=False, account="deemac", spillover_only=True),
                ],
            )
            sid = "gemini-acp-session-deemac-timeout-1"
            store.record_sticky([f"session:{sid}"], "deemac", binding_id="gemini-aaaaaaaaaaaaaaaaaaaaaaaa")

            # Case 1: Live persistent worker on deemac survives transient SSH probe timeout
            probes_timeout = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True},
                "deemac": {"node_id": "deemac", "reachable": False, "ready": False, "error": "ssh_probe_timeout (4s)"},
            }
            router = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda n, **kw: dict(probes_timeout[n.id]),
            )
            fake_worker = mock.Mock(alive=True)
            router.workers["deemac"] = fake_worker
            chosen = router.resolve_session_node(sid, emit_notices=False)
            self.assertEqual(chosen, "deemac")

            # Case 2: No live worker yet -> targeted re-probe recovers deemac instead of failing
            router2_calls = {"deemac": 0}

            def flaky_probe(n, **kw):
                if n.id == "deemac":
                    router2_calls["deemac"] += 1
                    if router2_calls["deemac"] == 1:
                        return {"node_id": "deemac", "reachable": False, "ready": False, "error": "ssh_probe_timeout (4s)"}
                    return {"node_id": "deemac", "reachable": True, "ready": True, "idle": True}
                return {"node_id": n.id, "reachable": True, "ready": True, "idle": True}

            router2 = acp_pool.ACPPoolRouter(cfg, state_store=store, probe_fn=flaky_probe)
            chosen2 = router2.resolve_session_node(sid, emit_notices=False)
            self.assertEqual(chosen2, "deemac")
            self.assertEqual(router2_calls["deemac"], 2)

            # Case 3: Explicit block_reason='screen_locked' must NOT be bypassed by live worker
            probes_locked = {
                "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True},
                "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True},
                "deemac": {"node_id": "deemac", "reachable": True, "ready": False, "block_reason": "screen_locked"},
            }
            router3 = acp_pool.ACPPoolRouter(
                cfg,
                state_store=store,
                probe_fn=lambda n, **kw: dict(probes_locked[n.id]),
            )
            router3.workers["deemac"] = mock.Mock(alive=True)
            with self.assertRaises(pool_state.PoolError) as ctx:
                router3.resolve_session_node(sid, emit_notices=False)
            self.assertIn("screen_locked", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
