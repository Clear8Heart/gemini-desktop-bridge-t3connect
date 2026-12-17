#!/usr/bin/env python3
"""Phase 2 architecture & contract tests for Gemini Desktop Bridge.

Verifies:
  1. Zero circular dependencies of any length (full DFS DAG check) across all Bridge .py modules.
  2. ModelDriver protocol compliance & hot-pluggable driver registry via GEMINI_BRIDGE_DRIVER.
  3. server.py delegates driver operations cleanly through model_driver & status provider hook.
  4. policy_shim.py M7 slim preamble contract and acp_sync.py zero-cycle binding.
"""

from __future__ import annotations

import ast
import glob
import json
import os
from pathlib import Path
import sys
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
sys.path.insert(0, str(BRIDGE_DIR))

import model_driver  # noqa: E402
import policy_shim  # noqa: E402
import server  # noqa: E402
import acp  # noqa: E402
import acp_sync  # noqa: E402
import doctor  # noqa: E402


class MockDriver:
    name = "mock_phase2_driver"
    runtime_kind = "mock"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def socket_path(self) -> Path:
        return Path("/tmp/mock-phase2.sock")

    def ping(self, timeout: float = 1.5):
        self.calls.append(("ping", {"timeout": timeout}))
        return {"status": "ok", "driver": self.name}

    def watch_register(self, conv_id: str, **kwargs):
        self.calls.append(("watch_register", {"conv_id": conv_id, **kwargs}))
        return {"status": "registered", "conv_id": conv_id}

    def watch_unregister(self, conv_id: str):
        self.calls.append(("watch_unregister", {"conv_id": conv_id}))
        return {"status": "unregistered"}

    def watch_snapshot(self, conv_id: str, **kwargs):
        self.calls.append(("watch_snapshot", {"conv_id": conv_id, **kwargs}))
        return {"status": "ready", "messages": []}

    def open_watch_stream(self, conv_id: str, **kwargs):
        raise NotImplementedError

    def invoke_daemon(self, action: str, budget: float, **kwargs):
        self.calls.append(("invoke_daemon", {"action": action, "budget": budget}))
        return {"status": "ready", "driver": self.name}

    def invoke(self, action: str, budget: float, **kwargs):
        self.calls.append(("invoke", {"action": action, "budget": budget}))
        return {"status": "ready", "action": action, "driver": self.name}

    def run_helper(self, folder: Path, helper: Path) -> None:
        self.calls.append(("run_helper", {"folder": str(folder), "helper": str(helper)}))


class Phase2ArchitectureTests(unittest.TestCase):
    def test_zero_circular_imports_full_dag(self):
        files = {
            os.path.splitext(os.path.basename(p))[0]: p
            for p in glob.glob(str(BRIDGE_DIR / "*.py"))
        }
        self.assertGreaterEqual(len(files), 20)
        graph: dict[str, list[str]] = {}
        for name, p in files.items():
            tree = ast.parse(Path(p).read_text(encoding="utf-8"))
            deps: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name.split(".")[0]
                        if mod in files and mod != name:
                            deps.add(mod)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mod = node.module.split(".")[0]
                    if mod in files and mod != name:
                        deps.add(mod)
            graph[name] = sorted(deps)

        # Full DFS 3-color cycle detection (catches 2-cycles AND arbitrary N-cycles)
        color: dict[str, int] = {k: 0 for k in graph}
        cycles: list[list[str]] = []

        def dfs(u: str, stack: list[str]) -> None:
            color[u] = 1
            stack.append(u)
            for v in graph[u]:
                if color[v] == 1:
                    idx = stack.index(v)
                    cycles.append(stack[idx:] + [v])
                elif color[v] == 0:
                    dfs(v, stack)
            stack.pop()
            color[u] = 2

        for node in sorted(graph):
            if color[node] == 0:
                dfs(node, [])

        self.assertEqual(cycles, [], f"Circular dependencies detected: {cycles}")
        self.assertEqual(graph["policy_shim"], [])
        self.assertNotIn("acp", graph["server"])
        self.assertNotIn("acp", graph["acp_sync"])

    def test_model_driver_protocol_and_pluggable_switching(self):
        self.assertIsInstance(server.active_driver(), model_driver.ModelDriver)
        self.assertEqual(server.active_driver().name, "macos_ax")

        mock = MockDriver()
        self.assertIsInstance(mock, model_driver.ModelDriver)
        model_driver.register_driver(mock)
        prev = os.environ.get("GEMINI_BRIDGE_DRIVER")
        try:
            os.environ["GEMINI_BRIDGE_DRIVER"] = mock.name
            self.assertEqual(server.daemon_socket_path(), Path("/tmp/mock-phase2.sock"))
            self.assertEqual(server.daemon_ping(timeout=0.5)["driver"], mock.name)
            self.assertEqual(server.invoke("health", 5.0)["driver"], mock.name)
            self.assertEqual(server.daemon_watch_register("conv-1")["status"], "registered")
            actions = [c[0] for c in mock.calls]
            self.assertEqual(actions, ["ping", "invoke", "watch_register"])
        finally:
            if prev is None:
                os.environ.pop("GEMINI_BRIDGE_DRIVER", None)
            else:
                os.environ["GEMINI_BRIDGE_DRIVER"] = prev

    def test_status_provider_decoupled_hook_and_doctor(self):
        called = []
        old_provider = server._STATUS_PROVIDER
        try:
            server.register_status_provider(lambda bid: (called.append(bid) or {"status": "ok", "binding": bid}))
            res = server.call("gemini_get_conversation_status", {"binding_id": "b-123"})
            self.assertEqual(res["status"], "ok")
            self.assertEqual(called, ["b-123"])
        finally:
            server.register_status_provider(old_provider)

        self.assertTrue(doctor.check_local_tools(BRIDGE_DIR)["ok"])
        self.assertIn("model_driver.py", doctor.TRACKED_FILES)

    def test_acp_sync_bound_and_preamble_clean(self):
        self.assertIs(acp_sync._acp(), acp)
        full = policy_shim.preamble(cwd="/ws/shared", compact=False)
        comp = policy_shim.preamble(cwd="/ws/shared", compact=True)
        self.assertIn("Cloud Terminal", full)
        self.assertIn("/ws/shared", comp)
        self.assertNotIn("terminal-7f4e91", full)

    def test_r1_adversarial_fixes_regressions(self):
        import tempfile
        import acp_pool
        import acp_t3_bridge
        import acp_turn_runner
        import gemini_watchdog
        import hot_reload
        import pool_failover
        import state_machine

        # 1. hot_reload signatures align with acp.py & acp_pool.py
        with tempfile.TemporaryDirectory() as tmp:
            py_file = Path(tmp) / "ok.py"
            py_file.write_text("x = 1\n", encoding="utf-8")
            js_file = Path(tmp) / "cfg.json"
            js_file.write_text('{"a": 1}\n', encoding="utf-8")
            snap = hot_reload.snapshot_paths([py_file, js_file])
            self.assertFalse(hot_reload.paths_changed([py_file, js_file], snap, env_vars=("NONEXISTENT_ENV_FLAG",)))
            self.assertTrue(hot_reload.syntax_ok([py_file, js_file], self_path=py_file, check_json=True))
            py_file.unlink()
            self.assertFalse(hot_reload.syntax_ok([py_file, js_file], require_all_exist=True, check_json=True))
            state_path = hot_reload.save_hot_state("router", {"k": 1}, "line\n", b"rem", prefix="test-hot-")
            try:
                os.environ["TEST_HOT_STATE_PATH"] = state_path
                loaded = hot_reload.load_hot_state("TEST_HOT_STATE_PATH")
                self.assertEqual(loaded["router"], {"k": 1})
                self.assertEqual(loaded["pending_line"], "line\n")
            finally:
                os.environ.pop("TEST_HOT_STATE_PATH", None)
                Path(state_path).unlink(missing_ok=True)

        # 2. acp_t3_bridge imports and save_t3_acp_mcp_context work without NameError
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "t3-acp-mcp.json"
            res = acp_t3_bridge.save_t3_acp_mcp_context(
                override={"endpoint": "local-test-endpoint", "authorization": "Bearer tok"},
                thread_id="t-1",
                support_dir=Path(tmp),
                state_path=state_file,
                t3_cli="t3",
            )
            self.assertTrue(state_file.is_file() or res is None or isinstance(res, dict))

        # 3. acp_turn_runner dynamically honors server.SILENT_RUNNING_STALL_SECONDS
        old_stall = server.SILENT_RUNNING_STALL_SECONDS
        try:
            server.SILENT_RUNNING_STALL_SECONDS = 120
            self.assertTrue(acp_turn_runner._should_probe_silent_running_stall(200.0, 50.0, 125.0))
            server.SILENT_RUNNING_STALL_SECONDS = 600
            self.assertFalse(acp_turn_runner._should_probe_silent_running_stall(200.0, 50.0, 125.0))
        finally:
            server.SILENT_RUNNING_STALL_SECONDS = old_stall

        # 4. state_machine checks observed chat_silent_seconds and item native_stream_observed
        self.assertTrue(state_machine._has_recent_gemini_stream_activity(now=100.0, observed={"chat_silent_seconds": 3.0}, item={}))
        self.assertTrue(state_machine._has_recent_gemini_stream_activity(now=100.0, observed={}, item={"native_stream_observed": True}))
        self.assertFalse(state_machine._has_recent_gemini_stream_activity(now=100.0, observed={"chat_silent_seconds": 30.0}, item={"last_liveness_at": 10.0}))

        # 5. gemini_watchdog load_policy rejects bool/invalid types and loads profile overrides
        with tempfile.TemporaryDirectory() as tmp:
            bad_prof = Path(tmp) / "host.json"
            bad_prof.write_text('{"watchdog": {"rss_rotate_mb": true, "fd_rotate_threshold": "not_int", "rss_rotate_min_uptime_hours": 3.5}}', encoding="utf-8")
            prev_prof = os.environ.get("GEMINI_BRIDGE_HOST_PROFILE")
            try:
                os.environ["GEMINI_BRIDGE_HOST_PROFILE"] = str(bad_prof)
                pol = gemini_watchdog.load_policy()
                self.assertEqual(pol["rss_rotate_mb"], gemini_watchdog.DEFAULT_POLICY["rss_rotate_mb"])
                self.assertEqual(pol["fd_rotate_threshold"], gemini_watchdog.DEFAULT_POLICY["fd_rotate_threshold"])
                self.assertEqual(pol["rss_rotate_min_uptime_hours"], 3.5)
            finally:
                if prev_prof is None:
                    os.environ.pop("GEMINI_BRIDGE_HOST_PROFILE", None)
                else:
                    os.environ["GEMINI_BRIDGE_HOST_PROFILE"] = prev_prof

        # 6. pool_failover origin verification skips failover when origin is running or completed
        self.assertTrue(pool_failover.verify_origin_before_goal_failover(lambda sid: {"status": "running", "active": True}, "s1")["skip_failover"])
        self.assertTrue(pool_failover.verify_origin_before_goal_failover(lambda sid: {"status": "completed", "active": False}, "s1")["skip_failover"])
        self.assertFalse(pool_failover.verify_origin_before_goal_failover(lambda sid: {"status": "failed", "active": False}, "s1")["skip_failover"])

        # 7. acp_pool exports all pool_router constants cleanly
        self.assertTrue(hasattr(acp_pool, "MAX_GOAL_DISCONNECT_RETRIES"))
        self.assertTrue(hasattr(acp_pool, "_GOAL_BADGE_PREFIX_RE"))
        self.assertIn("hot_reload.py", doctor.TRACKED_FILES)
        self.assertIn("pool_failover.py", doctor.TRACKED_FILES)

        # 8. server.call('gemini_list_shared_folders') works locally without Swift shared-folders
        sf = server.call("gemini_list_shared_folders", {})
        self.assertEqual(sf["status"], "ready")
        self.assertIsInstance(sf["folders"], list)

        # 9. Round 2 regressions: win-mac profile budgets + detached ignore_cooldown
        win_prof = json.loads((BRIDGE_DIR.parent / "profiles" / "win-mac.json").read_text(encoding="utf-8"))
        self.assertEqual(win_prof["launcher"]["native_launcher_path"], "~/bin/launch-gemini-native")
        self.assertEqual(win_prof["swift_budgets"]["root_ax_timeout_s"], 8.0)
        self.assertEqual(win_prof["swift_budgets"]["window_lease_base_ms"], 26000)
        self.assertTrue(win_prof["swift_budgets"]["confirmation_tracked_only"])
        self.assertEqual(win_prof["swift_budgets"]["confirmation_retry_delays_s"], [1.5, 2.5, 4.0, 6.0, 8.0])

        import acp_watch
        with tempfile.TemporaryDirectory() as tmp_w:
            old_sup = server.SUPPORT
            server.SUPPORT = Path(tmp_w)
            try:
                acp_watch.release_watch_lease("b-cool", "owner-a", cooldown_seconds=120.0, now=1000.0)
                self.assertFalse(acp_watch.acquire_watch_lease("b-cool", "owner-b", now=1010.0))
                self.assertTrue(acp_watch.acquire_watch_lease("b-cool", "owner-b", now=1010.0, ignore_cooldown=True))
            finally:
                server.SUPPORT = old_sup


if __name__ == "__main__":
    unittest.main(verbosity=2)
