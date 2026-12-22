import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import acp_pool
import acp_skills
import pool_state
import pool_transport
import server


class KeepSessionTests(unittest.TestCase):
    def test_parse_keep_command_and_discovery(self):
        self.assertEqual(acp_skills.parse_keep_command("/keep"), ("keep", True))
        self.assertEqual(acp_skills.parse_keep_command("  /KEEP on  "), ("keep", True))
        self.assertEqual(acp_skills.parse_keep_command("/keep off"), ("keep", False))
        self.assertEqual(acp_skills.parse_keep_command("/unkeep"), ("keep", False))
        self.assertEqual(acp_skills.parse_keep_command("/keep status"), ("status", None))
        self.assertIsNone(acp_skills.parse_keep_command("/keeping"))
        self.assertIsNone(acp_skills.parse_keep_command("/keep extra args"))
        cmds, _ = acp_skills.discover_skill_commands(skill_dirs=())
        names = [c["name"] for c in cmds]
        self.assertIn("keep", names)
        self.assertIn("unkeep", names)

    def test_pool_state_keep_persists_across_record_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = pool_state.PoolStateStore(Path(tmp) / "pool-state.sqlite3")
            keys = ["thread:t-keep-1", "session:s-1"]
            self.assertFalse(store.is_keep_session(keys))
            # Enable before sticky_routes row exists
            store.set_keep_session(keys, True)
            self.assertTrue(store.is_keep_session(["thread:t-keep-1"]))
            # Subsequent record_sticky should inherit and preserve keep_session=True
            store.record_sticky(keys, "deemac", binding_id="gemini-aaaaaaaaaaaaaaaaaaaaaaaa")
            sticky = store.lookup_sticky(keys)
            self.assertIsNotNone(sticky)
            self.assertTrue(sticky["keep_session"])
            # clear_sticky_binding must not clear keep_session
            store.clear_sticky_binding(keys)
            sticky2 = store.lookup_sticky(keys)
            self.assertTrue(sticky2["keep_session"])
            # Disable via unkeep
            store.set_keep_session(keys, False)
            self.assertFalse(store.is_keep_session(keys))
            sticky3 = store.lookup_sticky(keys)
            self.assertFalse(sticky3["keep_session"])

    def test_ephemeral_stale_skipped_when_keep_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pool_state.PoolConfig(
                nodes=[
                    pool_state.NodeConfig(
                        id="deemac",
                        hosts=["deemac"],
                        account="deemac",
                        spillover_only=True,
                        ephemeral_ttl_hours=24.0,
                    )
                ]
            )
            store = pool_state.PoolStateStore(Path(tmp) / "pool-state.sqlite3")
            pool = acp_pool.ACPPoolRouter(cfg, state_store=store)
            old_ts = time.time() - 48 * 3600.0
            # Without keep_session -> expired
            stale, reason = pool._is_ephemeral_sticky_stale(
                "deemac",
                {"node_id": "deemac", "updated_at": old_ts, "keep_session": False},
            )
            self.assertTrue(stale)
            self.assertIn("ttl_expired", reason)
            # With keep_session -> NOT expired
            stale_kept, reason_kept = pool._is_ephemeral_sticky_stale(
                "deemac",
                {"node_id": "deemac", "updated_at": old_ts, "keep_session": True},
            )
            self.assertFalse(stale_kept)
            self.assertEqual(reason_kept, "")
            # If physically GC'd on server -> still recovers
            stale_gc, reason_gc = pool._is_ephemeral_sticky_stale(
                "deemac",
                {"node_id": "deemac", "updated_at": old_ts, "keep_session": True, "binding_id": "gemini-bbbbbbbbbbbbbbbbbbbbbbbb"},
                probe={"reachable": True, "matched_session": {"found": False}},
            )
            self.assertTrue(stale_gc)
            self.assertEqual(reason_gc, "binding_deleted_by_gc")

    def test_select_idle_node_prefers_native_for_keep_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = pool_state.PoolStateStore(Path(tmp) / "pool-state.sqlite3")
            nodes = [
                pool_state.NodeConfig(id="win-mac", hosts=[], is_local=True, weight=1),
                pool_state.NodeConfig(id="deemac", hosts=["deemac"], weight=2, spillover_only=True),
            ]
            probes = {
                "win-mac": {
                    "node_id": "win-mac",
                    "ready": True,
                    "idle": True,
                    "is_local": True,
                    "runtime_kind": "maclator",
                    "one_active_busy": False,
                    "send_window_busy": False,
                    "active_binding_count": 0,
                    "mem_free_pct": 50,
                },
                "deemac": {
                    "node_id": "deemac",
                    "ready": True,
                    "idle": False,
                    "is_local": False,
                    "runtime_kind": "native",
                    "one_active_busy": True,
                    "send_window_busy": False,
                    "active_binding_count": 1,
                    "mem_free_pct": 55,
                },
            }
            # Default: idle win-mac wins because deemac has one_active_busy=True
            normal = pool_transport.select_idle_node(probes, store, nodes=nodes, prefer_native=False)
            self.assertEqual(normal["node_id"], "win-mac")
            # Kept session: native deemac wins over maclator win-mac
            kept = pool_transport.select_idle_node(probes, store, nodes=nodes, prefer_native=True)
            self.assertEqual(kept["node_id"], "deemac")

    def test_prepare_request_injects_bridge_keep_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = pool_state.NodeConfig(id="win-mac", hosts=[], is_local=True)
            cfg = pool_state.PoolConfig(nodes=[node])
            store = pool_state.PoolStateStore(Path(tmp) / "pool-state.sqlite3")
            pool = acp_pool.ACPPoolRouter(cfg, state_store=store)
            req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/prompt",
                "params": {"sessionId": "gemini-t3-keep1", "prompt": [{"type": "text", "text": "hello"}]},
            }
            # Not kept -> no bridgeKeepSession
            out_normal = pool._prepare_request_for_node(node, req)
            self.assertFalse((out_normal["params"].get("_meta") or {}).get("bridgeKeepSession"))
            # Kept -> bridgeKeepSession=True
            store.set_keep_session(["session:gemini-t3-keep1"], True)
            out_kept = pool._prepare_request_for_node(node, req)
            self.assertTrue((out_kept["params"].get("_meta") or {}).get("bridgeKeepSession"))

    def test_local_keep_sessions_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(server, "SUPPORT", Path(tmp)):
                scopes = ["t3:thread-abc", "gemini-cccccccccccccccccccccccc"]
                self.assertFalse(acp._is_local_keep_session(scopes))
                acp._set_local_keep_session(scopes, True)
                self.assertTrue(acp._is_local_keep_session(["t3:thread-abc"]))
                acp._set_local_keep_session(scopes, False)
                self.assertFalse(acp._is_local_keep_session(scopes))


if __name__ == "__main__":
    unittest.main()
