"""Unit tests for 3-node asymmetric load scheduling, account-domain isolation,
ephemeral deemac spillover lifecycle, node-level default_model, and GC CLI.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_pool  # noqa: E402
import pool_state  # noqa: E402
import pool_transport  # noqa: E402
import superagent_gc  # noqa: E402


HYDROGEN_MODEL = "gemini-8b0ee5cabd04d5ba"
NEON_MODEL = "gemini-5fd0a487730c84de"


def _make_three_node_config(tmp_dir: Path) -> pool_state.PoolConfig:
    return pool_state.PoolConfig(
        account="winmac-lamac",
        self_node="win-mac",
        allow_failover=True,
        prefer_local=True,
        sync_on_complete=True,
        state_db=tmp_dir / "pool-state.sqlite3",
        nodes=[
            pool_state.NodeConfig(
                id="win-mac",
                hosts=["local"],
                is_local=True,
                weight=1,
                account="winmac-lamac",
                spillover_only=False,
                default_model=HYDROGEN_MODEL,
            ),
            pool_state.NodeConfig(
                id="lamac",
                hosts=["lamac"],
                is_local=False,
                weight=1,
                account="winmac-lamac",
                spillover_only=False,
                default_model=HYDROGEN_MODEL,
            ),
            pool_state.NodeConfig(
                id="deemac",
                hosts=["deemac"],
                is_local=False,
                weight=2,
                account="deemac",
                spillover_only=True,
                ephemeral_ttl_hours=24.0,
                default_model=NEON_MODEL,
            ),
        ],
    )


def _probe_dict(
    node_id: str,
    *,
    ready: bool = True,
    reachable: bool = True,
    is_local: bool = False,
    one_active_busy: bool = False,
    active_binding_count: int = 0,
    matched_session: dict | None = None,
) -> dict:
    d = {
        "node_id": node_id,
        "is_local": is_local,
        "reachable": reachable,
        "ready": ready,
        "idle": ready and not one_active_busy and active_binding_count == 0,
        "runtime_kind": "native",
        "one_active_busy": one_active_busy,
        "send_window_busy": False,
        "high_priority_depth": 0,
        "ui_busy": False,
        "active_binding_count": active_binding_count,
        "active_tasks": active_binding_count,
        "ax_consecutive_timeouts": 0,
        "latency_ms": 10.0 if is_local else 40.0,
    }
    if matched_session is not None:
        d["matched_session"] = matched_session
    return d


class FakeWorker:
    def __init__(self, node_id: str, next_sids: list[str] | None = None):
        self.node_id = node_id
        self.alive = True
        self.calls: list[tuple[str, dict]] = []
        self._next_sids = list(next_sids or [f"{node_id}-sid-1", f"{node_id}-sid-2"])

    def call_sync(self, method: str, params: dict, *, timeout: float = 20.0) -> dict:
        self.calls.append((method, dict(params)))
        if method == "session/new":
            sid = self._next_sids.pop(0) if self._next_sids else f"{self.node_id}-sid-x"
            return {
                "jsonrpc": "2.0",
                "result": {
                    "sessionId": sid,
                    "configOptions": [
                        {
                            "id": "model",
                            "name": "Model",
                            "type": "select",
                            "currentValue": HYDROGEN_MODEL,
                            "options": [
                                {"value": HYDROGEN_MODEL, "name": "4 Hydrogen"},
                                {"value": NEON_MODEL, "name": "4 Neon"},
                            ],
                        }
                    ],
                },
            }
        if method == "session/set_model":
            return {"jsonrpc": "2.0", "result": {"ok": True}}
        return {"jsonrpc": "2.0", "result": {}}

    def terminate(self) -> None:
        self.alive = False


class PoolSpilloverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.cfg = _make_three_node_config(self.tmp_path)
        self.store = pool_state.PoolStateStore(self.cfg.state_db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_pool_config_parses_spillover_fields(self) -> None:
        cfg_file = self.tmp_path / "pool.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "account": "winmac-lamac",
                    "self_node": "win-mac",
                    "nodes": [
                        {"id": "win-mac", "hosts": ["local"], "default_model": HYDROGEN_MODEL},
                        {"id": "lamac", "hosts": ["lamac"], "default_model": HYDROGEN_MODEL},
                        {
                            "id": "deemac",
                            "hosts": ["deemac"],
                            "account": "deemac",
                            "spillover_only": True,
                            "weight": 2,
                            "ephemeral_ttl_hours": 24,
                            "default_model": NEON_MODEL,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        opts = argparse.Namespace(config=str(cfg_file), state_db=str(self.tmp_path / "s.sqlite3"))
        loaded = pool_state.load_pool_config(opts)
        dm = loaded.node_by_id("deemac")
        self.assertIsNotNone(dm)
        self.assertEqual(dm.account, "deemac")
        self.assertTrue(dm.spillover_only)
        self.assertEqual(dm.weight, 2)
        self.assertEqual(dm.ephemeral_ttl_hours, 24.0)
        self.assertEqual(dm.default_model, NEON_MODEL)
        self.assertTrue(loaded.is_cross_account("win-mac", "deemac"))
        self.assertFalse(loaded.is_cross_account("win-mac", "lamac"))
        self.assertEqual([n.id for n in loaded.same_account_peers("win-mac")], ["lamac"])
        self.assertEqual(loaded.same_account_peers("deemac"), [])
        self.assertEqual(loaded.cross_account_node_ids("win-mac"), {"deemac"})
        self.assertEqual(loaded.cross_account_node_ids("deemac"), {"win-mac", "lamac"})
        self.assertTrue(loaded.is_ephemeral_node("deemac"))
        self.assertFalse(loaded.is_ephemeral_node("win-mac"))

    def test_weighted_load_and_spillover_tiebreak(self) -> None:
        # 1. All 3 idle -> primary win-mac beats spillover_only deemac
        probes_all_idle = {
            "win-mac": _probe_dict("win-mac", is_local=True),
            "lamac": _probe_dict("lamac"),
            "deemac": _probe_dict("deemac"),
        }
        chosen = pool_transport.select_idle_node(
            probes_all_idle, self.store, prefer_local=True, nodes=self.cfg.nodes
        )
        self.assertEqual(chosen["node_id"], "win-mac")

        # 2. win-mac + lamac busy, deemac idle -> spills over to deemac
        probes_burst = {
            "win-mac": _probe_dict("win-mac", is_local=True, one_active_busy=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", one_active_busy=True, active_binding_count=1),
            "deemac": _probe_dict("deemac", one_active_busy=False, active_binding_count=0),
        }
        chosen = pool_transport.select_idle_node(
            probes_burst, self.store, prefer_local=True, nodes=self.cfg.nodes
        )
        self.assertEqual(chosen["node_id"], "deemac")

        # 3. All 3 busy with 1 task each -> deemac (weight=2, load=0.5) beats win-mac/lamac (load=1.0)
        probes_all_one = {
            "win-mac": _probe_dict("win-mac", is_local=True, one_active_busy=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", one_active_busy=True, active_binding_count=1),
            "deemac": _probe_dict("deemac", one_active_busy=True, active_binding_count=1),
        }
        chosen = pool_transport.select_idle_node(
            probes_all_one, self.store, prefer_local=True, nodes=self.cfg.nodes
        )
        self.assertEqual(chosen["node_id"], "deemac")

        # 4. deemac at 2 tasks (load=1.0) vs win-mac at 1 task (load=1.0) -> win-mac wins on active_bindings tiebreak
        probes_balanced = {
            "win-mac": _probe_dict("win-mac", is_local=True, one_active_busy=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", one_active_busy=True, active_binding_count=1),
            "deemac": _probe_dict("deemac", one_active_busy=True, active_binding_count=2),
        }
        chosen = pool_transport.select_idle_node(
            probes_balanced, self.store, prefer_local=True, nodes=self.cfg.nodes
        )
        self.assertEqual(chosen["node_id"], "win-mac")

    def test_sync_all_nodes_skips_cross_account_deemac(self) -> None:
        touched_nodes: list[str] = []

        def fake_export_bindings(node, **kwargs):
            touched_nodes.append(f"export:{node.id}")
            return [{"binding_id": "gemini-abc", "conversation_id": "conv-1", "updated_at": 100.0}]

        def fake_import_bindings(node, bindings, **kwargs):
            touched_nodes.append(f"import:{node.id}")
            return {"imported": len(bindings), "updated": 0, "skipped": 0}

        with (
            mock.patch.object(pool_transport, "export_node_bindings", side_effect=fake_export_bindings),
            mock.patch.object(pool_transport, "import_node_bindings", side_effect=fake_import_bindings),
            mock.patch.object(pool_transport, "export_node_goals", return_value=[]),
        ):
            res = pool_transport.sync_all_nodes(self.cfg)

        self.assertEqual(res["skipped_cross_account_nodes"], ["deemac"])
        self.assertIn("export:win-mac", touched_nodes)
        self.assertIn("export:lamac", touched_nodes)
        self.assertNotIn("export:deemac", touched_nodes)
        self.assertNotIn("import:deemac", touched_nodes)

    def test_cross_account_failover_is_blocked_for_existing_binding(self) -> None:
        self.store.record_sticky(["session:s1", "binding:gemini-111"], "win-mac", binding_id="gemini-111")
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True, ready=False, reachable=False),
            "lamac": _probe_dict("lamac", ready=False, reachable=False),
            "deemac": _probe_dict("deemac", ready=True, reachable=True),
        }
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        with self.assertRaises(pool_state.PoolError):
            router.resolve_session_node("s1", for_new=False)

        # _failover_binding must also refuse cross-account copies
        self.assertIsNone(router._failover_binding("s1", "win-mac", "deemac", probes, {"binding_id": "gemini-111"}))

    def test_session_new_applies_node_default_model_neon_on_deemac(self) -> None:
        # Both win-mac & lamac busy -> session/new spills to deemac -> applies NEON_MODEL
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True, one_active_busy=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", one_active_busy=True, active_binding_count=1),
            "deemac": _probe_dict("deemac", one_active_busy=False, active_binding_count=0),
        }
        fake_deemac = FakeWorker("deemac", ["deemac-fresh-1"])
        sent: list[dict] = []
        done = threading.Event()

        def capture_send(payload: dict) -> None:
            sent.append(payload)
            if payload.get("id") == 101:
                done.set()

        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        with (
            mock.patch.object(router, "_get_worker", return_value=fake_deemac),
            mock.patch.object(acp_pool, "_send_json", side_effect=capture_send),
            mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-spill-1"}, clear=False),
        ):
            router.handle_request({"jsonrpc": "2.0", "id": 101, "method": "session/new", "params": {}})
            self.assertTrue(done.wait(timeout=3.0))

        # Verify worker received session/set_model with NEON_MODEL
        set_model_calls = [c for c in fake_deemac.calls if c[0] == "session/set_model"]
        self.assertEqual(len(set_model_calls), 1)
        self.assertEqual(set_model_calls[0][1]["modelId"], NEON_MODEL)
        # Verify returned configOptions reflects NEON_MODEL
        resp = next(m for m in sent if m.get("id") == 101)
        model_opt = next(o for o in resp["result"]["configOptions"] if o["id"] == "model")
        self.assertEqual(model_opt["currentValue"], NEON_MODEL)

    def test_default_alias_uses_advertised_id_only_after_worker_accepts_it(self) -> None:
        router = acp_pool.ACPPoolRouter(self.cfg, state_store=self.store)
        worker = FakeWorker("deemac")
        node = self.cfg.node_by_id("deemac")
        node.default_model = "gemini-176fec66c83cabd3"
        result = worker.call_sync("session/new", {})["result"]
        with mock.patch.object(worker, "call_sync", return_value={"error": {"code": -32000}}):
            router._apply_node_default_model(node, worker, "new", result)
        self.assertEqual(result["configOptions"][0]["currentValue"], HYDROGEN_MODEL)
        self.assertNotIn("new", router.session_non_env_configs)
        router._apply_node_default_model(node, worker, "new", result)
        self.assertEqual(worker.calls[-1][1]["modelId"], NEON_MODEL)
        self.assertEqual(result["configOptions"][0]["currentValue"], NEON_MODEL)
        self.assertEqual(router.session_non_env_configs["new"]["model"], NEON_MODEL)

    def test_ephemeral_deemac_thread_reuse_resets_after_24h_on_session_new(self) -> None:
        old_ts = time.time() - (25 * 3600)
        self.store.record_sticky(
            ["thread:thread-old-deemac", "binding:gemini-old999"],
            "deemac",
            binding_id="gemini-old999",
            conversation_id="conv-old999",
            updated_at=old_ts,
        )
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True),
            "lamac": _probe_dict("lamac"),
            "deemac": _probe_dict("deemac", matched_session={"found": True, "binding_id": "gemini-old999"}),
        }
        fake_deemac = FakeWorker("deemac", ["deemac-fresh-2"])
        done = threading.Event()

        def capture_send(payload: dict) -> None:
            if payload.get("id") == 102:
                done.set()

        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        with (
            mock.patch.object(router, "_get_worker", return_value=fake_deemac),
            mock.patch.object(acp_pool, "_send_json", side_effect=capture_send),
            mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-old-deemac"}, clear=False),
        ):
            router.handle_request({"jsonrpc": "2.0", "id": 102, "method": "session/new", "params": {}})
            self.assertTrue(done.wait(timeout=3.0))

        # Stale binding must NOT be carried over into session_bindings or sticky_routes
        self.assertNotIn("deemac-fresh-2", router.session_bindings)
        updated_sticky = self.store.lookup_sticky(["thread:thread-old-deemac"])
        self.assertEqual(updated_sticky["node_id"], "deemac")
        self.assertIsNone(updated_sticky["binding_id"])

    def test_ephemeral_deemac_deleted_binding_opens_fresh_session_on_resolve(self) -> None:
        self.store.record_sticky(
            ["session:orig-sid", "binding:gemini-gc123", "thread:thread-gc"],
            "deemac",
            binding_id="gemini-gc123",
            conversation_id="conv-gc123",
            updated_at=time.time() - 3600,
        )
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True),
            "lamac": _probe_dict("lamac"),
            "deemac": _probe_dict("deemac", matched_session={"found": False}),
        }
        fake_deemac = FakeWorker("deemac", ["deemac-rollover-1"])
        sent: list[dict] = []
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        with (
            mock.patch.object(router, "_get_worker", return_value=fake_deemac),
            mock.patch.object(acp_pool, "_send_json", side_effect=sent.append),
            mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "thread-gc"}, clear=False),
        ):
            resolved = router.resolve_session_node("orig-sid", for_new=False, emit_notices=True)

        self.assertEqual(resolved, "deemac")
        self.assertEqual(router.session_failover_aliases.get("orig-sid"), "deemac-rollover-1")
        self.assertNotIn("orig-sid", router.session_bindings)
        self.assertIsNone(self.store.lookup_sticky(["session:orig-sid"])["binding_id"])
        # Fresh session also got NEON_MODEL
        set_model_calls = [c for c in fake_deemac.calls if c[0] == "session/set_model"]
        self.assertEqual(len(set_model_calls), 1)
        self.assertEqual(set_model_calls[0][1]["modelId"], NEON_MODEL)

    def test_superagent_gc_cli_archives_and_deletes_stale_sessions(self) -> None:
        support = self.tmp_path / "support"
        support.mkdir(parents=True)
        tasks_db = support / "tasks.sqlite3"
        conn = sqlite3.connect(str(tasks_db))
        conn.execute("CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL)")
        conn.execute("CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL)")
        conn.execute(
            "CREATE TABLE task_events (task_id TEXT, ts REAL, actor TEXT, from_status TEXT, to_status TEXT, reason TEXT)"
        )
        old_ts = time.time() - (30 * 3600)
        fresh_ts = time.time() - 600
        conn.execute(
            "INSERT INTO conversation VALUES (?, ?)",
            ("gemini-stale1", json.dumps({"title": "old", "updated_at": old_ts, "messages": []})),
        )
        conn.execute(
            "INSERT INTO conversation VALUES (?, ?)",
            ("gemini-fresh1", json.dumps({"title": "new", "updated_at": fresh_ts, "messages": []})),
        )
        conn.commit()
        conn.close()

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = superagent_gc._cli_main(
                ["--support-dir", str(support), "--hours", "24", "--apply", "--skip-superagent"]
            )
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["gemini_sessions"]["deleted_bindings"], ["gemini-stale1"])
        self.assertEqual(len(report["gemini_sessions"]["archived_trace_files"]), 1)
        self.assertTrue(Path(report["gemini_sessions"]["archived_trace_files"][0]).is_file())

    def test_cli_default_node_takes_precedence_over_shared_pool_settings(self) -> None:
        self.store.set_setting("default_node", "win-mac")
        self.cfg.default_node = "deemac"
        self.cfg.default_node_from_cli = True
        router = acp_pool.ACPPoolRouter(self.cfg, state_store=self.store)
        self.assertEqual(router._effective_default_node(), "deemac")

    def test_remote_acp_hub_client_args_t3_mcp_preservation_and_fallback(self) -> None:
        import remote_acp  # noqa: E402

        opts = remote_acp.parser().parse_args(
            [
                "--host",
                "win-mac",
                "--remote-acp",
                "~/Library/Application Support/Gemini Desktop Bridge/acp_pool.py",
                "--remote-arg=--default-node",
                "--remote-arg=deemac",
            ]
        )
        cmd_str = remote_acp.remote_command(opts)
        self.assertIn("acp_pool.py", cmd_str)
        self.assertIn("--default-node", cmd_str)
        self.assertIn("deemac", cmd_str)

        # Pre-stamped _meta.t3Mcp must be preserved (win-mac hub must not overwrite lamac/deemac endpoint)
        scheme = "http" + "://"
        stamped_ep = f"{scheme}100.64.0.9:3773/mcp"
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/prompt",
            "params": {
                "sessionId": "s1",
                "_meta": {"t3Mcp": {"endpoint": stamped_ep, "source": "remote_meta"}},
            },
        }
        with mock.patch.dict(os.environ, {"T3_ACP_MCP_ENDPOINT": f"{scheme}127.0.0.1:9999/mcp"}, clear=False):
            out = remote_acp.expose_t3_mcp(req)
        self.assertEqual(out["params"]["_meta"]["t3Mcp"]["endpoint"], stamped_ep)

        # Unreachable remote hub falls back to --fallback-local-acp
        fallback_script = self.tmp_path / "local_acp.py"
        fallback_script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        fb_opts = remote_acp.parser().parse_args(
            ["--host", "win-mac", "--fallback-local-acp", str(fallback_script)]
        )
        spawned_cmds: list[list[str]] = []

        def fake_popen(cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            return mock.MagicMock()

        tunnel = remote_acp.RemoteTunnel(fb_opts, popen=fake_popen)
        with (
            mock.patch.object(remote_acp, "resolve_ssh_host", return_value=("100.126.35.46", 22, None)),
            mock.patch.object(remote_acp, "is_host_reachable", return_value=False),
        ):
            tunnel._spawn()
        self.assertEqual(len(spawned_cmds), 1)
        self.assertEqual(spawned_cmds[0][-1], str(fallback_script))

    def test_delegated_child_env_switch_to_busy_target_keeps_balanced_node_and_clears_pref(self) -> None:
        child_tid = "thread:delegated-task:command:mcp:test:delegate-task:1"
        self.store.record_sticky(
            ["session:child-s1", f"thread:{child_tid}"],
            "deemac",
            preferred_node=None,
        )
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", active_binding_count=1),
            "deemac": _probe_dict("deemac", active_binding_count=0),
        }
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        router.session_nodes["child-s1"] = "deemac"
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": child_tid}, clear=False):
            info = router._set_session_environment("child-s1", "win-mac")
            self.assertFalse(info["switched"])
            self.assertIsNone(info["preferred_node"])
            self.assertEqual(info["node_id"], "deemac")
            self.assertIsNone(router.session_preferred_nodes.get("child-s1"))
            sticky = self.store.lookup_sticky(["session:child-s1"])
            self.assertEqual(sticky["node_id"], "deemac")
            self.assertIsNone(sticky.get("preferred_node"))
            resolved = router.resolve_session_node("child-s1", for_new=False)
            self.assertEqual(resolved, "deemac")

    def test_delegated_child_resolve_does_not_pull_back_to_busy_preferred_node(self) -> None:
        child_tid = "thread:delegated-task:command:mcp:test:delegate-task:2"
        self.store.record_sticky(
            ["session:child-s2", f"thread:{child_tid}"],
            "deemac",
            preferred_node="win-mac",
        )
        probes = {
            "win-mac": _probe_dict("win-mac", is_local=True, active_binding_count=1),
            "lamac": _probe_dict("lamac", active_binding_count=0),
            "deemac": _probe_dict("deemac", active_binding_count=0),
        }
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": child_tid}, clear=False):
            resolved = router.resolve_session_node("child-s2", for_new=False)
        self.assertEqual(resolved, "deemac")

    def test_node_status_ignores_stale_stopped_and_orphaned_running_tasks(self) -> None:
        import acp  # noqa: E402
        import contextlib  # noqa: E402

        now = time.time()
        db_path = self.tmp_path / "tasks.sqlite3"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL)")
        conn.execute("CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO task VALUES (?, ?, 0)",
            (
                "acp-stale-stopped",
                json.dumps({
                    "task_id": "acp-stale-stopped",
                    "status": "running",
                    "binding_id": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
                    "stop_requested": True,
                    "last_liveness_at": now - 40000,
                    "expires_at": now + 40000,
                }),
            ),
        )
        conn.execute(
            "INSERT INTO task VALUES (?, ?, 0)",
            (
                "acp-stale-orphan",
                json.dumps({
                    "task_id": "acp-stale-orphan",
                    "status": "running",
                    "binding_id": "gemini-bbbbbbbbbbbbbbbbbbbbbbbb",
                    "acp_owner_pid": 999999,
                    "last_liveness_at": now - 7200,
                    "expires_at": now + 40000,
                }),
            ),
        )
        conn.execute(
            "INSERT INTO task VALUES (?, ?, 0)",
            (
                "acp-live-real",
                json.dumps({
                    "task_id": "acp-live-real",
                    "status": "running",
                    "binding_id": "gemini-cccccccccccccccccccccccc",
                    "acp_owner_pid": os.getpid(),
                    "last_liveness_at": now - 5,
                    "expires_at": now + 86000,
                }),
            ),
        )
        conn.commit()
        conn.close()

        @contextlib.contextmanager
        def fake_read_journal():
            c = sqlite3.connect(str(db_path))
            try:
                yield c
            finally:
                c.close()

        with (
            mock.patch.object(acp.server, "daemon_ping", return_value={"ok": True, "queued": 0}),
            mock.patch.object(acp.server, "read_journal", side_effect=fake_read_journal),
            mock.patch.object(acp.bridge_gate, "read_watchdog_restarting", return_value=None),
            mock.patch.object(acp.bridge_gate, "is_screen_locked", return_value=False),
            mock.patch.object(acp.server, "_read_gemini_mcp_gate_state", return_value=None),
            mock.patch.object(acp, "_probe_lock_busy", return_value=False),
        ):
            st = acp.node_status()
        self.assertEqual(st["active_tasks"], 1)
        self.assertEqual(st["active_binding_count"], 1)
        self.assertEqual(st["active_bindings"], ["gemini-cccccccccccccccccccccccc"])

    def test_cross_account_env_switch_opens_fresh_session_and_clears_old_binding(self) -> None:
        sid = "gemini-acp-session-cross-env-1"
        old_bid = "gemini-abe37b17bde9e40263d047dd"
        tid = "thread:project:test-cross-env"
        self.store.record_sticky(
            [f"session:{sid}", f"binding:{old_bid}", f"thread:{tid}"],
            "lamac",
            binding_id=old_bid,
            conversation_id="conv-lamac-1",
            robin_conversation_id="robin-lamac-1",
            title="Daily Archive",
            preferred_node="lamac",
        )
        probes = {
            "win-mac": _probe_dict("win-mac"),
            "lamac": _probe_dict("lamac"),
            "deemac": _probe_dict("deemac"),
        }
        deemac_worker = FakeWorker("deemac", ["deemac-cross-1"])
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        router.workers["deemac"] = deemac_worker
        router._get_worker = lambda nid: deemac_worker
        router.session_nodes[sid] = "lamac"
        router.session_bindings[sid] = old_bid
        router.session_failover_aliases[sid] = old_bid

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": tid}, clear=False):
            res = router._set_session_environment(sid, "deemac")

        self.assertTrue(res["switched"])
        self.assertTrue(res["ready"])
        self.assertTrue(res.get("cross_account"))
        self.assertEqual(res["node_id"], "deemac")
        self.assertNotIn(sid, router.session_bindings)
        fresh_sid = router.session_failover_aliases.get(sid)
        self.assertEqual(fresh_sid, "deemac-cross-1")
        self.assertNotEqual(fresh_sid, old_bid)
        self.assertTrue(any(m == "session/new" for m, _ in deemac_worker.calls))
        self.assertTrue(
            any(
                m == "session/set_model" and p.get("modelId") == self.cfg.node_by_id("deemac").default_model
                for m, p in deemac_worker.calls
            )
        )
        sticky_after = self.store.lookup_sticky([f"session:{sid}", f"thread:{tid}"])
        self.assertEqual(sticky_after["node_id"], "deemac")
        self.assertEqual(sticky_after["preferred_node"], "deemac")
        self.assertIsNone(sticky_after["binding_id"])
        self.assertIsNone(sticky_after["conversation_id"])

        # Subsequent resolve_session_node must stay on deemac without resurrecting old lamac binding_id.
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": tid}, clear=False):
            resolved = router.resolve_session_node(sid, emit_notices=False)
        self.assertEqual(resolved, "deemac")
        self.assertNotIn(sid, router.session_bindings)
        self.assertEqual(router.session_failover_aliases.get(sid), fresh_sid)

    def test_cross_account_preferred_recovery_resets_binding_instead_of_reusing(self) -> None:
        sid = "gemini-acp-session-cross-rec-1"
        old_bid = "gemini-111122223333444455556666"
        tid = "thread:project:test-cross-rec"
        self.store.record_sticky(
            [f"session:{sid}", f"thread:{tid}"],
            "lamac",
            binding_id=old_bid,
            preferred_node="deemac",
        )
        probes = {
            "win-mac": _probe_dict("win-mac"),
            "lamac": _probe_dict("lamac"),
            "deemac": _probe_dict("deemac"),
        }
        deemac_worker = FakeWorker("deemac", ["deemac-cross-rec-1"])
        router = acp_pool.ACPPoolRouter(
            self.cfg,
            state_store=self.store,
            probe_fn=lambda node, **kw: probes[node.id],
        )
        router.workers["deemac"] = deemac_worker
        router._get_worker = lambda nid: deemac_worker
        router.session_nodes[sid] = "lamac"
        router.session_bindings[sid] = old_bid

        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": tid}, clear=False):
            resolved = router.resolve_session_node(sid, emit_notices=False)

        self.assertEqual(resolved, "deemac")
        self.assertNotIn(sid, router.session_bindings)
        fresh_sid = router.session_failover_aliases.get(sid)
        self.assertEqual(fresh_sid, "deemac-cross-rec-1")
        self.assertNotEqual(fresh_sid, old_bid)
        sticky_after = self.store.lookup_sticky([f"session:{sid}", f"thread:{tid}"])
        self.assertEqual(sticky_after["node_id"], "deemac")
        self.assertIsNone(sticky_after["binding_id"])


if __name__ == "__main__":
    unittest.main()
