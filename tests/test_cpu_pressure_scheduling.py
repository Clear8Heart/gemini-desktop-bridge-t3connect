import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import pool_state
import pool_transport


class CpuPressureSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = pool_state.PoolStateStore(Path(self.tmpdir.name) / "pool-state.sqlite3")
        acp._CPU_PROBE_CACHE = (0.0, None, False)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_probe_cpu_pressure_threshold_and_cache(self):
        with mock.patch("os.getloadavg", return_value=(12.0, 8.0, 6.0)), \
             mock.patch("os.cpu_count", return_value=8), \
             mock.patch.dict(os.environ, {"GEMINI_BRIDGE_CPU_LOAD_PER_CORE_MAX": "1.5"}, clear=False):
            load_per_core, high = acp._probe_cpu_pressure(1000.0)
            self.assertEqual(load_per_core, 1.5)
            self.assertTrue(high)
            # Cached within 5s window
            with mock.patch("os.getloadavg", return_value=(0.5, 0.5, 0.5)):
                cached_load, cached_high = acp._probe_cpu_pressure(1002.0)
                self.assertEqual(cached_load, 1.5)
                self.assertTrue(cached_high)
            # Refreshes after 5s
            with mock.patch("os.getloadavg", return_value=(4.0, 2.0, 1.0)):
                fresh_load, fresh_high = acp._probe_cpu_pressure(1006.0)
                self.assertEqual(fresh_load, 0.5)
                self.assertFalse(fresh_high)

    def test_select_idle_node_avoids_cpu_overloaded_native_node(self):
        probes = {
            "lamac": {
                "node_id": "lamac",
                "ready": True,
                "idle": True,
                "runtime_kind": "native",
                "mem_free_pct": 50,
                "mem_pressure_high": False,
                "cpu_load_per_core": 2.1,
                "cpu_pressure_high": True,
                "active_binding_count": 0,
            },
            "win-mac": {
                "node_id": "win-mac",
                "ready": True,
                "idle": True,
                "runtime_kind": "maclator",
                "mem_free_pct": 45,
                "mem_pressure_high": False,
                "cpu_load_per_core": 0.4,
                "cpu_pressure_high": False,
                "active_binding_count": 0,
            },
        }
        chosen = pool_transport.select_idle_node(probes, self.store)
        self.assertEqual(chosen["node_id"], "win-mac")

    def test_select_idle_node_keeps_native_when_cpu_normal(self):
        probes = {
            "lamac": {
                "node_id": "lamac",
                "ready": True,
                "idle": True,
                "runtime_kind": "native",
                "mem_free_pct": 50,
                "mem_pressure_high": False,
                "cpu_load_per_core": 1.2,
                "cpu_pressure_high": False,
                "active_binding_count": 0,
            },
            "win-mac": {
                "node_id": "win-mac",
                "ready": True,
                "idle": True,
                "runtime_kind": "maclator",
                "mem_free_pct": 60,
                "mem_pressure_high": False,
                "cpu_load_per_core": 0.2,
                "cpu_pressure_high": False,
                "active_binding_count": 0,
            },
        }
        chosen = pool_transport.select_idle_node(probes, self.store)
        self.assertEqual(chosen["node_id"], "lamac")

    def test_select_idle_node_soft_fallback_when_all_nodes_cpu_high(self):
        probes = {
            "lamac": {
                "node_id": "lamac",
                "ready": True,
                "idle": True,
                "runtime_kind": "native",
                "mem_free_pct": 50,
                "mem_pressure_high": False,
                "cpu_load_per_core": 1.8,
                "cpu_pressure_high": True,
                "active_binding_count": 0,
            },
            "win-mac": {
                "node_id": "win-mac",
                "ready": True,
                "idle": True,
                "runtime_kind": "maclator",
                "mem_free_pct": 50,
                "mem_pressure_high": False,
                "cpu_load_per_core": 1.9,
                "cpu_pressure_high": True,
                "active_binding_count": 0,
            },
        }
        chosen = pool_transport.select_idle_node(probes, self.store)
        self.assertEqual(chosen["node_id"], "lamac")


if __name__ == "__main__":
    unittest.main()
