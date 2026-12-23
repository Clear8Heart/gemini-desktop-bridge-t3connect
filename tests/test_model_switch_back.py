import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_context  # noqa: E402
import acp_pool  # noqa: E402
import remote_acp  # noqa: E402
import t3_adapter  # noqa: E402


class ModelSwitchBackTests(unittest.TestCase):
    def test_has_intervening_other_provider_run(self):
        with tempfile.TemporaryDirectory() as td:
            userdata = Path(td)
            db = sqlite3.connect(str(userdata / "statev2.sqlite"))
            db.execute(
                "CREATE TABLE orchestration_v2_projection_runs "
                "(run_id TEXT, thread_id TEXT, ordinal INTEGER, provider_instance_id TEXT, status TEXT, payload_json TEXT)"
            )
            # Case 1: Gemini -> Claude -> current running Gemini => True
            db.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("r1", "t-switch", 1, "gemini-desktop-bridge", "completed", "{}"),
                    ("r2", "t-switch", 2, "claude-code", "completed", "{}"),
                    ("r3", "t-switch", 3, "gemini-desktop-bridge", "running", "{}"),
                ],
            )
            # Case 2: Gemini -> Gemini -> current running Gemini => False
            db.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("r4", "t-same", 1, "gemini-desktop-bridge", "completed", "{}"),
                    ("r5", "t-same", 2, "gemini-desktop-bridge", "completed", "{}"),
                    ("r6", "t-same", 3, "gemini-desktop-bridge", "running", "{}"),
                ],
            )
            db.commit()
            db.close()

            self.assertTrue(t3_adapter.has_intervening_other_provider_run(userdata, "t-switch"))
            self.assertFalse(t3_adapter.has_intervening_other_provider_run(userdata, "t-same"))

    def test_bridge_prompt_injects_t3_mcp_switch_back_notice_only_when_requested(self):
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td) / "staging"
            ref = {"threadId": "thread-abc-123", "environmentId": "env-deemac-1"}
            prompt_with_switch = acp_context.bridge_prompt(
                "继续帮我改这个 PR",
                [],
                [],
                [],
                "/Users/dee/src/demo",
                staging,
                compact=True,
                handoff_thread=None,
                switch_back_thread=ref,
                acp_mod=acp,
            )
            self.assertIn("[T3 Code 模型切回上下文]", prompt_with_switch)
            self.assertIn('t3_thread_read({"threadId":"thread-abc-123","environmentId":"env-deemac-1","view":"messages"})', prompt_with_switch)
            self.assertIn("继续帮我改这个 PR", prompt_with_switch)

            prompt_normal = acp_context.bridge_prompt(
                "下一轮普通追问",
                [],
                [],
                [],
                "/Users/dee/src/demo",
                staging,
                compact=True,
                handoff_thread=None,
                switch_back_thread=None,
                acp_mod=acp,
            )
            self.assertNotIn("[T3 Code 模型切回上下文]", prompt_normal)
            self.assertNotIn("t3_thread_read(", prompt_normal)

    def test_remote_command_forwards_t3_environment_id(self):
        opts = types.SimpleNamespace(remote_python="python3", remote_acp="~/acp.py")
        with mock.patch.dict(
            os.environ,
            {"T3CODE_THREAD_ID": "thread-xyz", "T3CODE_ENVIRONMENT_ID": "env-origin-1"},
            clear=False,
        ):
            cmd = remote_acp.remote_command(opts)
        self.assertIn("T3CODE_THREAD_ID=thread-xyz", cmd)
        self.assertIn("T3CODE_ENVIRONMENT_ID=env-origin-1", cmd)

    def test_pool_session_new_reuses_sticky_node_and_preserves_binding_for_same_t3_thread(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = acp_pool.PoolConfig(
                nodes=[
                    acp_pool.NodeConfig(id="win-mac", hosts=["winmac"]),
                    acp_pool.NodeConfig(id="lamac", hosts=["lamac"]),
                ],
                default_node="lamac",
                allow_failover=True,
                sync_on_complete=False,
                probe_timeout=2.0,
            )
            state = acp_pool.PoolStateStore(Path(td) / "pool-state.sqlite3")
            thread_id = "t3-thread-switch-back-1"
            old_bid = "gemini-333333333333333333333333"
            state.record_sticky(
                [f"thread:{thread_id}", f"binding:{old_bid}"],
                "win-mac",
                binding_id=old_bid,
                conversation_id="conv-orig-uuid",
                robin_conversation_id="c_robin_orig",
                title="Orig Chat",
                preferred_node="win-mac",
            )

            def fake_probe(node, **_kwargs):
                return {
                    "ready": True,
                    "idle": True,
                    "load_score": 0,
                    "reachable": True,
                    "runtime_kind": "native",
                }

            pool = acp_pool.ACPPoolRouter(cfg, state_store=state, probe_fn=fake_probe)
            allocated_node, fallback_reason, probes = pool._allocate_new_session_node(
                "lamac", sticky_node_id="win-mac"
            )
            self.assertTrue(probes[allocated_node]["ready"])
            self.assertEqual(allocated_node, "win-mac")
            self.assertIsNone(fallback_reason)

            # End-to-end session/new handler verification
            sent_messages = []
            fake_worker = mock.MagicMock()
            fake_worker.call_sync.return_value = {
                "result": {
                    "sessionId": "gemini-acp-session-new-after-switch",
                    "configOptions": [],
                }
            }
            with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": thread_id}, clear=False), \
                 mock.patch.object(pool, "_get_worker", return_value=fake_worker) as mock_get_worker, \
                 mock.patch.object(acp_pool, "_send_json", side_effect=sent_messages.append):
                pool.handle_request({"jsonrpc": "2.0", "id": 99, "method": "session/new", "params": {"cwd": "/tmp"}})
                # Wait briefly for daemon worker thread to complete
                import time
                deadline = time.time() + 3.0
                while not sent_messages and time.time() < deadline:
                    time.sleep(0.02)

            mock_get_worker.assert_called_once_with("win-mac")
            self.assertTrue(sent_messages)
            new_sticky = state.lookup_sticky(["session:gemini-acp-session-new-after-switch"])
            self.assertIsNotNone(new_sticky)
            self.assertEqual(new_sticky["node_id"], "win-mac")
            self.assertEqual(new_sticky["binding_id"], old_bid)
            self.assertEqual(new_sticky["conversation_id"], "conv-orig-uuid")
            self.assertEqual(new_sticky["robin_conversation_id"], "c_robin_orig")


if __name__ == "__main__":
    unittest.main()
