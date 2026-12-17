import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_pool  # noqa: E402
import peer_lease  # noqa: E402


class PeerLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.support = self.root / "support"
        self.support.mkdir()
        self.leases = self.root / "leases"
        self.leases.mkdir()
        (self.support / "pool.json").write_text(
            json.dumps({
                "account": "winmac-lamac",
                "self_node": "win-mac",
                "nodes": [
                    {"id": "win-mac", "hosts": ["local"]},
                    {"id": "lamac", "hosts": ["lamac"]},
                ],
            }),
            encoding="utf-8",
        )
        self._env = mock.patch.dict("os.environ", {"GEMINI_BRIDGE_LEASE_DIR": str(self.leases)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_publish_and_clear_active_run(self):
        item = {
            "task_id": "t-1",
            "binding_id": "gemini-abcdef0123456789abcdef01",
            "conversation_id": "sidebar.conversation.c_123",
            "title": "Test",
        }
        p = peer_lease.publish_active_run(self.support, item, now=1000.0)
        self.assertIsNotNone(p)
        self.assertTrue(p.exists())
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["owner_node"], "win-mac")
        self.assertEqual(data["robin_conversation_id"], "c_123")
        removed = peer_lease.clear_active_run(self.support, item)
        self.assertEqual(removed, 1)
        self.assertFalse(p.exists())

    def test_reconcile_takes_over_when_peer_offline_and_releases_when_done(self):
        lease_file = self.leases / "winmac-lamac__lamac__gemini-111111111111111111111111.json"
        lease_file.write_text(
            json.dumps({
                "account": "winmac-lamac",
                "owner_node": "lamac",
                "key": "gemini-111111111111111111111111",
                "task_id": "t-peer",
                "binding_id": "gemini-111111111111111111111111",
                "conversation_id": "sidebar.conversation.c_999",
                "status": "running",
                "updated_at": 1000.0,
                "lease_ttl_s": 90.0,
            }),
            encoding="utf-8",
        )
        pinned = []

        def fake_pin(item):
            pinned.append(item)
            pins = self.support / "conversation-pins"
            pins.mkdir(exist_ok=True)
            (pins / f"{item['task_id']}.json").write_text(json.dumps(item), encoding="utf-8")

        res = peer_lease.reconcile_peer_takeovers(
            self.support,
            sidebar_status={"status": "ready", "entries": [{"id": "sidebar.conversation.c_999", "status": "running"}]},
            probe_host_fn=lambda host, timeout: False,
            pin_fn=fake_pin,
            now=1050.0,
        )
        self.assertEqual(len(res["taken_over"]), 1)
        self.assertEqual(res["offline_peers"], ["lamac"])
        self.assertEqual(pinned[0]["task_id"], "peer-takeover-gemini-111111111111111111111111")

        res2 = peer_lease.reconcile_peer_takeovers(
            self.support,
            sidebar_status={"status": "ready", "entries": [{"id": "sidebar.conversation.c_999", "status": "ready"}]},
            probe_host_fn=lambda host, timeout: False,
            pin_fn=fake_pin,
            now=1080.0,
        )
        self.assertEqual(res2["taken_over"], [])
        self.assertEqual(res2["released"], ["peer-takeover-gemini-111111111111111111111111"])


class PoolMidTurnTakeoverTests(unittest.TestCase):
    def test_worker_exit_dispatches_running_takeover_for_submitted_prompt(self):
        cfg = acp_pool.PoolConfig(
            account="winmac-lamac",
            self_node="win-mac",
            nodes=[
                acp_pool.NodeConfig(id="win-mac", hosts=["local"]),
                acp_pool.NodeConfig(id="lamac", hosts=["lamac"]),
            ],
            allow_failover=True,
            prefer_local=False,
            sync_on_complete=True,
        )
        with tempfile.TemporaryDirectory() as td:
            state = acp_pool.PoolStateStore(Path(td) / "pool.sqlite3")
            router = acp_pool.ACPPoolRouter(cfg, state_store=state)
            router.inflight_prompts[7] = ("lamac", "sess-1", "gemini-111111111111111111111111")
            router.inflight_failover_meta[7] = {
                "request": {"jsonrpc": "2.0", "id": 7, "method": "session/prompt"},
                "session_id": "sess-1",
                "node_id": "lamac",
                "binding_id": "gemini-111111111111111111111111",
                "tried_nodes": ["lamac"],
                "submitted_progress": True,
                "takeover_retries": 0,
            }
            called = []
            with mock.patch.object(
                router,
                "_auto_takeover_running_after_disconnect",
                side_effect=lambda req_id, fmeta, nid: called.append((req_id, nid)),
            ), mock.patch.object(acp_pool, "_send_error") as send_err:
                router._on_worker_exit("lamac", object(), orphaned_ids=[7])
                for _ in range(20):
                    if called:
                        break
                    time.sleep(0.02)
                self.assertEqual(called, [(7, "lamac")])
                send_err.assert_not_called()


if __name__ == "__main__":
    unittest.main()
