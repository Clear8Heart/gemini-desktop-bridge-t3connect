"""Tests for confirmed session config synchronization in ACP pool routing."""

from __future__ import annotations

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
import pool_config_sync  # noqa: E402
from pool_config_sync import (  # noqa: E402
    ConfigSyncError,
    PoolConfigSync,
    apply_confirmed_mutation,
    ordered_config_items,
    validate_rpc_ack,
)
from pool_state import NodeConfig, PoolConfig, PoolError, PoolStateStore  # noqa: E402


class FakeWorker:
    """In-memory worker fake that records call_sync/send calls and allows programmable replies."""

    def __init__(self, node_id: str, router: acp_pool.ACPPoolRouter | None = None):
        self.node_id = node_id
        self.router = router
        self.alive = True
        self.sync_calls: list[tuple[str, dict, float]] = []
        self.sent: list[dict] = []
        self.sync_handler = None
        self.send_handler = None

    def ensure_started(self, _init_request=None) -> None:
        self.alive = True

    def call_sync(self, method: str, params: dict, *, timeout: float = 5.0):
        self.sync_calls.append((method, dict(params), timeout))
        if self.sync_handler is not None:
            return self.sync_handler(method, params, timeout)
        return {"jsonrpc": "2.0", "result": {}}

    def send(self, payload: dict, *, track_client_id: bool = True) -> None:
        self.sent.append(dict(payload))
        if self.send_handler is not None:
            self.send_handler(payload)

    def terminate(self) -> None:
        self.alive = False


def _make_router(tmpdir: str):
    cfg = PoolConfig(
        nodes=[
            NodeConfig(id="win-mac", hosts=["win-mac"], is_local=False, label="WinMac"),
            NodeConfig(id="lamac", hosts=["local"], is_local=True, label="LAMac"),
        ],
        allow_failover=True,
        sync_on_complete=False,
        state_db=Path(tmpdir) / "pool-state.sqlite3",
    )
    store = PoolStateStore(cfg.state_db)
    probes = {
        "win-mac": {"node_id": "win-mac", "reachable": True, "ready": True, "idle": True},
        "lamac": {"node_id": "lamac", "reachable": True, "ready": True, "idle": True},
    }
    router = acp_pool.ACPPoolRouter(
        cfg,
        state_store=store,
        probe_fn=lambda node, **kw: dict(probes[node.id]),
    )
    return router, cfg, store


def _wait_until(predicate, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class PoolConfigSyncUnitTests(unittest.TestCase):
    def test_ordered_config_items_places_model_before_effort(self) -> None:
        items = ordered_config_items({"custom": "1", "effort": "high", "model": "gemini-4-neon"})
        self.assertEqual(items, [("model", "gemini-4-neon"), ("effort", "high"), ("custom", "1")])

    def test_validate_rpc_ack_rejects_jsonrpc_error_and_missing_result(self) -> None:
        self.assertEqual(
            validate_rpc_ack(
                {"jsonrpc": "2.0", "id": 1, "result": {}},
                node_id="lamac",
                session_id="s1",
                config_id="model",
                value="gem-1",
                method="session/set_model",
            ),
            {},
        )
        with self.assertRaises(ConfigSyncError) as ctx:
            validate_rpc_ack(
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "unknown model"}},
                node_id="lamac",
                session_id="s1",
                config_id="model",
                value="bad-model",
                method="session/set_model",
            )
        self.assertIn("JSON-RPC error -32602: unknown model", str(ctx.exception))
        self.assertIn("lamac", str(ctx.exception))

        with self.assertRaises(ConfigSyncError):
            validate_rpc_ack(
                {"jsonrpc": "2.0", "id": 1},
                node_id="lamac",
                session_id="s1",
                config_id="model",
                value="gem-1",
                method="session/set_model",
            )

        with self.assertRaises(ConfigSyncError):
            validate_rpc_ack(
                None,
                node_id="lamac",
                session_id="s1",
                config_id="model",
                value="gem-1",
                method="session/set_model",
            )

    def test_apply_confirmed_mutation_resets_stale_effort_and_preserves_legacy_slug(self) -> None:
        legacy_slug = "gemini-3-pro-legacy-slug"
        updated = apply_confirmed_mutation({"model": "gem-1", "effort": "high"}, "model", legacy_slug)
        self.assertEqual(updated, {"model": legacy_slug})

        # Same model keeps effort
        same = apply_confirmed_mutation({"model": legacy_slug, "effort": "high"}, "model", legacy_slug)
        self.assertEqual(same, {"model": legacy_slug, "effort": "high"})

        # Explicit effort after model change is retained
        with_effort = apply_confirmed_mutation(updated, "effort", "medium")
        self.assertEqual(with_effort, {"model": legacy_slug, "effort": "medium"})

    def test_ensure_synced_jsonrpc_error_is_retryable_and_not_marked_synced(self) -> None:
        sync = PoolConfigSync()
        sync.register_pending(1, session_id="s1", node_id="win-mac", config_id="model", value="gem-pro", method="session/set_model")
        self.assertTrue(sync.handle_worker_response("win-mac", 1, {"jsonrpc": "2.0", "id": 1, "result": {}}))

        worker = FakeWorker("lamac")
        attempts = {"n": 0}

        def handler(method, params, timeout):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return {"jsonrpc": "2.0", "error": {"code": -32000, "message": "model switch failed"}}
            return {"jsonrpc": "2.0", "result": {}}

        worker.sync_handler = handler

        with self.assertRaises(ConfigSyncError) as ctx:
            sync.ensure_synced("lamac", "s1", worker)
        self.assertIn("model switch failed", str(ctx.exception))
        self.assertNotIn("lamac", sync.synced_workers["s1"])
        self.assertTrue(sync.needs_sync("s1", "lamac"))

        # Retry succeeds and marks synced
        self.assertTrue(sync.ensure_synced("lamac", "s1", worker))
        self.assertIn("lamac", sync.synced_workers["s1"])
        self.assertFalse(sync.needs_sync("s1", "lamac"))
        self.assertEqual(len(worker.sync_calls), 2)

    def test_ensure_synced_timeout_is_retryable_and_not_marked_synced(self) -> None:
        sync = PoolConfigSync()
        sync.register_pending(1, session_id="s1", node_id="win-mac", config_id="model", value="gem-pro", method="session/set_model")
        sync.handle_worker_response("win-mac", 1, {"jsonrpc": "2.0", "id": 1, "result": {}})

        worker = FakeWorker("lamac")
        should_timeout = {"flag": True}

        def handler(method, params, timeout):
            if should_timeout["flag"]:
                raise PoolError("Timed out waiting for session/set_model on node 'lamac'.")
            return {"jsonrpc": "2.0", "result": {}}

        worker.sync_handler = handler

        with self.assertRaises(ConfigSyncError) as ctx:
            sync.ensure_synced("lamac", "s1", worker)
        self.assertIn("Timed out waiting for session/set_model", str(ctx.exception))
        self.assertNotIn("lamac", sync.synced_workers["s1"])

        should_timeout["flag"] = False
        self.assertTrue(sync.ensure_synced("lamac", "s1", worker))
        self.assertIn("lamac", sync.synced_workers["s1"])


class PoolRouterConfigSyncIntegrationTests(unittest.TestCase):
    def test_set_model_and_config_option_only_cache_on_success_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            router, _cfg, _store = _make_router(tmpdir)
            sid = "sess-ack-only"
            win_worker = FakeWorker("win-mac", router)
            router.workers["win-mac"] = win_worker
            router.session_nodes[sid] = "win-mac"
            router._config_sync.mark_node_seeded(sid, "win-mac")

            sent_out: list[dict] = []
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent_out.append):
                # 1. Failed session/set_model must NOT be cached
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": "invalid-model"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 1))
                # Before ack: nothing cached yet
                self.assertNotIn(sid, router.session_non_env_configs)
                self.assertFalse(router.is_idle())

                router._handle_worker_message("win-mac", {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "error": {"code": -32602, "message": "invalid model"},
                })
                self.assertNotIn(sid, router.session_non_env_configs)
                self.assertTrue(router.is_idle())

                # 2. Succeeded session/set_model with legacy slug IS cached after ack
                legacy_slug = "legacy-gemini-pro"
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": legacy_slug},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 2))
                self.assertNotIn(sid, router.session_non_env_configs)

                router._handle_worker_message("win-mac", {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "result": {},
                })
                self.assertEqual(router.session_non_env_configs[sid], {"model": legacy_slug})

                # 3. Failed session/set_config_option(effort) must NOT overwrite or cache
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "effort", "value": "extreme"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 3))
                self.assertNotIn("effort", router.session_non_env_configs[sid])

                router._handle_worker_message("win-mac", {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "error": {"code": -32602, "message": "unsupported effort"},
                })
                self.assertEqual(router.session_non_env_configs[sid], {"model": legacy_slug})

    def test_switch_back_to_previously_used_node_replays_updated_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            router, _cfg, _store = _make_router(tmpdir)
            sid = "sess-switch-back"
            win_worker = FakeWorker("win-mac", router)
            la_worker = FakeWorker("lamac", router)
            router.workers["win-mac"] = win_worker
            router.workers["lamac"] = la_worker
            router.session_nodes[sid] = "win-mac"
            router._config_sync.mark_node_seeded(sid, "win-mac")

            sent_out: list[dict] = []
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent_out.append):
                # Step 1: set model-a on win-mac and acknowledge
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": "model-a"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 1))
                router._handle_worker_message("win-mac", {"jsonrpc": "2.0", "id": 1, "result": {}})
                self.assertEqual(router.session_synced_workers[sid], {"win-mac"})

                # Step 2: switch session to lamac and send prompt -> lamac replays model-a
                router.session_nodes[sid] = "lamac"
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "turn 1"}]},
                })
                self.assertTrue(_wait_until(lambda: len(la_worker.sent) == 1))
                self.assertEqual(
                    [(m, p) for m, p, _ in la_worker.sync_calls],
                    [("session/set_model", {"sessionId": sid, "modelId": "model-a"})],
                )
                router._handle_worker_message("lamac", {"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "end_turn"}})
                self.assertEqual(router.session_synced_workers[sid], {"win-mac", "lamac"})

                # Step 3: update model to model-b on lamac -> must invalidate win-mac!
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": "model-b"},
                })
                self.assertTrue(_wait_until(lambda: len(la_worker.sent) == 2))
                router._handle_worker_message("lamac", {"jsonrpc": "2.0", "id": 3, "result": {}})
                self.assertEqual(router.session_synced_workers[sid], {"lamac"})

                # Step 4: switch BACK to previously used node win-mac -> MUST replay model-b!
                router.session_nodes[sid] = "win-mac"
                router.handle_request({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "turn 2"}]},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 2))
                self.assertEqual(
                    [(m, p) for m, p, _ in win_worker.sync_calls],
                    [("session/set_model", {"sessionId": sid, "modelId": "model-b"})],
                )
                self.assertEqual(win_worker.sent[-1]["method"], "session/prompt")

    def test_effort_after_model_change_clears_stale_and_replays_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            router, _cfg, _store = _make_router(tmpdir)
            sid = "sess-effort-order"
            win_worker = FakeWorker("win-mac", router)
            la_worker = FakeWorker("lamac", router)
            router.workers["win-mac"] = win_worker
            router.workers["lamac"] = la_worker
            router.session_nodes[sid] = "win-mac"

            sent_out: list[dict] = []
            with mock.patch.object(acp_pool, "_send_json", side_effect=sent_out.append):
                # 1. Set model-1 and effort=low on win-mac
                router.handle_request({
                    "jsonrpc": "2.0", "id": 1, "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": "model-1"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 1))
                router._handle_worker_message("win-mac", {"jsonrpc": "2.0", "id": 1, "result": {}})

                router.handle_request({
                    "jsonrpc": "2.0", "id": 2, "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "effort", "value": "low"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 2))
                router._handle_worker_message("win-mac", {
                    "jsonrpc": "2.0", "id": 2,
                    "result": {"configOptions": [{"id": "model", "currentValue": "model-1"}, {"id": "effort", "currentValue": "low"}]},
                })
                self.assertEqual(router.session_non_env_configs[sid], {"model": "model-1", "effort": "low"})

                # 2. Change model to model-2 -> stale effort=low must be cleared
                router.handle_request({
                    "jsonrpc": "2.0", "id": 3, "method": "session/set_model",
                    "params": {"sessionId": sid, "modelId": "model-2"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 3))
                router._handle_worker_message("win-mac", {"jsonrpc": "2.0", "id": 3, "result": {}})
                self.assertEqual(router.session_non_env_configs[sid], {"model": "model-2"})

                # 3. Set new effort=high after model change
                router.handle_request({
                    "jsonrpc": "2.0", "id": 4, "method": "session/set_config_option",
                    "params": {"sessionId": sid, "configId": "effort", "value": "high"},
                })
                self.assertTrue(_wait_until(lambda: len(win_worker.sent) == 4))
                router._handle_worker_message("win-mac", {
                    "jsonrpc": "2.0", "id": 4,
                    "result": {"configOptions": [{"id": "model", "currentValue": "model-2"}, {"id": "effort", "currentValue": "high"}]},
                })
                self.assertEqual(router.session_non_env_configs[sid], {"model": "model-2", "effort": "high"})

                # 4. Switch to lamac and send prompt -> model-2 MUST replay before effort=high
                router.session_nodes[sid] = "lamac"
                router.handle_request({
                    "jsonrpc": "2.0", "id": 5, "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hello"}]},
                })
                self.assertTrue(_wait_until(lambda: len(la_worker.sent) == 1))
                self.assertEqual(
                    [(m, p) for m, p, _ in la_worker.sync_calls],
                    [
                        ("session/set_model", {"sessionId": sid, "modelId": "model-2"}),
                        ("session/set_config_option", {"sessionId": sid, "configId": "effort", "value": "high"}),
                    ],
                )

    def test_sync_failure_blocks_user_prompt_returns_error_and_allows_retry(self) -> None:
        for failure_mode in ("jsonrpc_error", "timeout"):
            with self.subTest(failure_mode=failure_mode), tempfile.TemporaryDirectory() as tmpdir:
                router, _cfg, _store = _make_router(tmpdir)
                sid = f"sess-block-{failure_mode}"
                la_worker = FakeWorker("lamac", router)
                router.workers["lamac"] = la_worker
                router.session_nodes[sid] = "lamac"
                router._config_sync.register_pending(
                    1, session_id=sid, node_id="win-mac", config_id="model", value="gem-pro", method="session/set_model"
                )
                router._config_sync.handle_worker_response("win-mac", 1, {"jsonrpc": "2.0", "id": 1, "result": {}})

                fail_first = {"flag": True}

                def handler(method, params, timeout):
                    if fail_first["flag"]:
                        if failure_mode == "jsonrpc_error":
                            return {"jsonrpc": "2.0", "error": {"code": -32001, "message": "model rejected"}}
                        raise PoolError("Timed out waiting for session/set_model on node 'lamac'.")
                    return {"jsonrpc": "2.0", "result": {}}

                la_worker.sync_handler = handler

                sent_out: list[dict] = []
                with mock.patch.object(acp_pool, "_send_json", side_effect=sent_out.append):
                    # First prompt attempt: config sync fails -> user prompt MUST NOT be sent!
                    router.handle_request({
                        "jsonrpc": "2.0",
                        "id": 100,
                        "method": "session/prompt",
                        "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "do not send on wrong model"}]},
                    })
                    self.assertTrue(_wait_until(lambda: len(sent_out) == 1))
                    self.assertEqual(la_worker.sent, [])
                    self.assertEqual(sent_out[0]["id"], 100)
                    self.assertIn("error", sent_out[0])
                    err_msg = sent_out[0]["error"]["message"]
                    self.assertIn("lamac", err_msg)
                    if failure_mode == "jsonrpc_error":
                        self.assertIn("model rejected", err_msg)
                    else:
                        self.assertIn("Timed out", err_msg)
                    self.assertNotIn("lamac", router.session_synced_workers.get(sid, set()))

                    # Second prompt attempt after worker recovers: retries sync and sends prompt!
                    fail_first["flag"] = False
                    router.handle_request({
                        "jsonrpc": "2.0",
                        "id": 101,
                        "method": "session/prompt",
                        "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "retry prompt"}]},
                    })
                    self.assertTrue(_wait_until(lambda: len(la_worker.sent) == 1))
                    self.assertEqual(len(la_worker.sync_calls), 2)
                    self.assertEqual(la_worker.sent[0]["method"], "session/prompt")
                    self.assertIn("lamac", router.session_synced_workers[sid])

    def test_worker_exit_invalidates_synced_node_for_future_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            router, _cfg, _store = _make_router(tmpdir)
            sid = "sess-exit-invalidate"
            win_worker = FakeWorker("win-mac", router)
            router.workers["win-mac"] = win_worker
            router.session_nodes[sid] = "win-mac"
            router._config_sync.register_pending(
                1, session_id=sid, node_id="win-mac", config_id="model", value="gem-pro", method="session/set_model"
            )
            router._config_sync.handle_worker_response("win-mac", 1, {"jsonrpc": "2.0", "id": 1, "result": {}})
            self.assertIn("win-mac", router.session_synced_workers[sid])

            router._on_worker_exit("win-mac", win_worker, orphaned_ids=[])
            self.assertNotIn("win-mac", router.session_synced_workers[sid])
            self.assertTrue(router._config_sync.needs_sync(sid, "win-mac"))


if __name__ == "__main__":
    unittest.main()
