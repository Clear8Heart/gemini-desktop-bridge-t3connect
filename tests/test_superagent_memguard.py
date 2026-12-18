import os
from pathlib import Path
import sys
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import superagent_contract as sc  # noqa: E402
import superagent_memguard as sm  # noqa: E402
import superagent_slash as ss  # noqa: E402


class SuperAgentMemGuardTests(unittest.TestCase):
    def test_build_low_memory_env_sets_and_clamps_heap_limits(self) -> None:
        env = sm.build_low_memory_env(
            {"NODE_OPTIONS": "--trace-warnings --max-old-space-size=4096"},
            max_memory_mb=1024,
        )
        self.assertEqual(env["SUPERAGENT_MAX_MEMORY_MB"], "1024")
        self.assertEqual(env["GOMEMLIMIT"], "768MiB")
        self.assertIn("--max-old-space-size=768", env["NODE_OPTIONS"])
        self.assertIn("--trace-warnings", env["NODE_OPTIONS"])
        self.assertEqual(env["OMP_NUM_THREADS"], "1")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

        # Existing smaller node heap cap must not be raised
        env_small = sm.build_low_memory_env({"NODE_OPTIONS": "--max-old-space-size=512"}, max_memory_mb=1024)
        self.assertIn("--max-old-space-size=512", env_small["NODE_OPTIONS"])

    def test_run_with_memory_limit_passes_env_and_succeeds(self) -> None:
        res = sm.run_with_memory_limit(
            [
                sys.executable,
                "-c",
                "import os; print(os.environ['SUPERAGENT_MAX_MEMORY_MB'], os.environ['GOMEMLIMIT'])",
            ],
            max_memory_mb=1024,
            timeout_sec=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.oom_killed)
        self.assertFalse(res.timed_out)
        self.assertIn("1024 768MiB", res.stdout)

    def test_run_with_memory_limit_hard_kills_when_rss_exceeds_1gb(self) -> None:
        # Simulate process group exceeding 1024 MB (reports 1200 MB)
        res = sm.run_with_memory_limit(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            max_memory_mb=1024,
            timeout_sec=10,
            poll_interval_sec=0.05,
            rss_reader=lambda _pgid: 1200 * 1024,
        )
        self.assertTrue(res.oom_killed)
        self.assertEqual(res.returncode, sm.OOM_EXIT_CODE)
        self.assertGreaterEqual(res.peak_rss_mb, 1200.0)
        self.assertIn("SUPERAGENT_OOM_GUARD", res.stderr)
        self.assertIn("1024 MB", res.stderr)

    def test_task_spec_default_1gb_limit_and_worker_prompt(self) -> None:
        spec = sc.TaskSpec(
            task_id="t1",
            title="Audit module",
            objective="Check parser edge cases",
            caller_thread_id="thread-parent-1",
            mode="read_only",
            role="reviewer",
        )
        self.assertEqual(spec.max_memory_mb, 1024)
        prompt = spec.render_worker_prompt()
        self.assertIn("Memory Limit: `<= 1024 MB`", prompt)
        self.assertIn("Memory Budget & Hard Limit", prompt)
        self.assertIn("superagent_memguard.py", prompt)
        self.assertIn("--limit-mb 1024", prompt)
        # Idempotent helper must not duplicate the memory section
        self.assertEqual(sm.ensure_low_memory_prompt(prompt, max_memory_mb=1024), prompt)

        with self.assertRaises(sc.ContractError):
            sc.TaskSpec(
                task_id="t-bad",
                title="Bad mem",
                objective="Invalid",
                caller_thread_id="thread-1",
                max_memory_mb=64,
            ).validate()

    def test_slash_compose_includes_1gb_hard_limit_and_override(self) -> None:
        rendered = ss.compose_slash_message(
            "/superagent audit codebase",
            discover_fn=lambda: ([], {}),
            caller_thread_id="thread-top-1",
        )
        self.assertIn("maxMemoryMb=1024", rendered)
        self.assertIn("HARD LIMIT <= 1024 MB", rendered)
        self.assertIn("superagent_memguard.py", rendered)

        rendered_custom = ss.compose_slash_message(
            "/superagent --max-memory-mb 512 audit codebase",
            discover_fn=lambda: ([], {}),
            caller_thread_id="thread-top-1",
        )
        self.assertIn("maxMemoryMb=512", rendered_custom)
        self.assertIn("HARD LIMIT <= 512 MB", rendered_custom)
        self.assertIn("--limit-mb 512", rendered_custom)


if __name__ == "__main__":
    unittest.main()
