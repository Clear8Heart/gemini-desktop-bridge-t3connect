#!/usr/bin/env python3
"""Phase 3 regression tests for state_machine convergence, unbound reveal, host_adapter, bridge_gate, and rollback."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import bridge_gate  # noqa: E402
import t3_adapter  # noqa: E402
import policy_shim  # noqa: E402
import server  # noqa: E402
import state_machine  # noqa: E402


class Phase3RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def test_alternating_transient_banners_do_not_reset_and_converge_to_failure(self):
        item = {"task_id": "acp-alt-1", "status": "running"}
        banners = ["Thinking...", "Waiting for input..."]
        now = 1_000_000.0
        result = None
        for i in range(state_machine.TRANSIENT_REPLY_MAX_OBSERVATIONS):
            now += 15.0
            result = state_machine.evaluate_transient_reply(item, {"reply": banners[i % 2]}, now)
        self.assertEqual(result["status"], "task_failed")
        self.assertEqual(result["code"], "gemini_transient_reply_stuck")
        self.assertNotIn("transient_reply_since", item)
        self.assertNotIn("transient_reply_count", item)

    def test_native_stream_observed_does_not_pollute_liveness_on_idle_without_reply(self):
        item = {
            "task_id": "acp-live-1",
            "status": "running",
            "native_stream_observed": True,
            "last_liveness_at": 500.0,
        }
        observed = {"status": "running", "phase": "idle_without_reply"}
        state_machine.apply_convergence(
            item, {}, observed, raw_status="running", status="running", now=600.0
        )
        self.assertEqual(item["last_liveness_at"], 500.0)

    def test_unbound_acp_session_passes_allow_scroll_reveal_when_due(self):
        now = time.time()
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-unbound-reveal",
                "acp_session": "pending-sess-1",
                "mode": "task",
                "marker": "[Gemini Bridge unbound]",
                "status": "running",
                "idle_without_reply_since": now - 20.0,
                "expires_at": now + 300,
            })

        captured = {}

        def fake_invoke(action, budget, **kwargs):
            captured.update(kwargs)
            return {"status": "running", "phase": "idle_without_reply"}

        with mock.patch.object(server, "invoke", side_effect=fake_invoke):
            server.get_result("acp-unbound-reveal")

        self.assertTrue(captured.get("captureConversation"))
        self.assertTrue(captured.get("allowScrollReveal"))

    def test_host_adapter_selects_null_in_remote_and_local_otherwise(self):
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_REMOTE": "1"}, clear=False):
            adapter = acp.get_host_adapter()
            self.assertIsInstance(adapter, t3_adapter.NullAdapter)
            self.assertTrue(adapter.is_remote())
            self.assertFalse(adapter.supports_local_watch())

        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_REMOTE": "0"}, clear=False):
            adapter = acp.get_host_adapter()
            self.assertIsInstance(adapter, t3_adapter.T3LocalAdapter)
            self.assertFalse(adapter.is_remote())
            self.assertTrue(adapter.supports_local_watch())

    def test_tasks_json_cleanup_and_audit_clean(self):
        reg = json.loads(policy_shim.TASKS_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("apk.miui14", reg.get("targets") or {})
        self.assertNotIn("rom.dtbo", reg.get("targets") or {})
        self.assertNotIn("lab.dd_backup", reg.get("tasks") or {})
        self.assertIn("sh.exec", reg.get("tasks") or {})
        self.assertIn("sys.info", reg.get("tasks") or {})
        task_ids, targets = policy_shim._load_registry_summary()
        self.assertEqual(len(task_ids), 8)
        self.assertIn("sh.exec", task_ids)
        self.assertIn("sys.info", task_ids)
        self.assertEqual(targets, ["selftest.local"])
        preamble = policy_shim.preamble("/tmp", compact=False)
        self.assertIn(f"登记任务：{'/'.join(task_ids)}", preamble)
        self.assertIn("目标：selftest.local", preamble)

    def test_install_python_rollback_restores_previous_module(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1", T3CODE_THREAD_ID="rollback-test")
            support = Path(home) / "Library/Application Support/Gemini Desktop Bridge"
            r1 = subprocess.run(
                ["/bin/bash", str(REPO_ROOT / "scripts/install_python.sh")],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue((support / "t3_adapter.py").is_file())
            self.assertTrue((support / "bridge_gate.py").is_file())
            # Mutate installed tasks.json, reinstall to create backup with mutated content, then rollback
            sentinel = support / "tasks.json"
            sentinel.write_text('{"version": 1, "targets": {}, "tasks": {}}\n', encoding="utf-8")
            r2 = subprocess.run(
                ["/bin/bash", str(REPO_ROOT / "scripts/install_python.sh")],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("sh.exec", sentinel.read_text(encoding="utf-8"))
            r3 = subprocess.run(
                ["/bin/bash", str(REPO_ROOT / "scripts/install_python.sh"), "--rollback"],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), '{"version": 1, "targets": {}, "tasks": {}}\n')


if __name__ == "__main__":
    unittest.main()
