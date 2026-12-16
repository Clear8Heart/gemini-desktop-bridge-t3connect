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
import os
from pathlib import Path
import sys
import unittest

BRIDGE_DIR = Path.home() / "Library/Application Support/Gemini Desktop Bridge"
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
        self.assertIsInstance(model_driver.OfficialCLIDriver(), model_driver.ModelDriver)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
