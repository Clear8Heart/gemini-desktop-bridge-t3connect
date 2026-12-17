"""Unit tests for scripts/superagent_run.py CLI."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "scripts" / "superagent_run.py"


class SuperAgentCliTests(unittest.TestCase):
    def test_validate_dry_run_status_and_list_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "sa.db"
            plan = root / "plan.json"
            plan.write_text(
                json.dumps(
                    {
                        "run_id": "cli-test-1",
                        "caller_thread_id": "mcp:parent-cli",
                        "require_checker": True,
                        "tasks": [
                            {"task_id": "t1", "title": "Audit A", "objective": "Check A", "role": "auditor"},
                            {
                                "task_id": "t2",
                                "title": "Audit B",
                                "objective": "Check B",
                                "role": "qa",
                                "depends_on": ["t1"],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # 1. validate
            v = subprocess.run(
                [sys.executable, str(CLI_PATH), "--db", str(db), "validate", "--plan", str(plan)],
                text=True,
                capture_output=True,
                check=True,
            )
            vdata = json.loads(v.stdout)
            self.assertTrue(vdata["ok"])
            self.assertEqual(vdata["task_ids"], ["t1", "t2"])

            # 2. dry-run
            r = subprocess.run(
                [sys.executable, str(CLI_PATH), "--db", str(db), "run", "--plan", str(plan), "--dry-run"],
                text=True,
                capture_output=True,
                check=True,
            )
            rdata = json.loads(r.stdout)
            self.assertEqual(rdata["status"], "completed")
            self.assertEqual(rdata["run_id"], "cli-test-1")
            self.assertEqual(rdata["checker"]["status"], "completed")

            # 3. status
            s = subprocess.run(
                [sys.executable, str(CLI_PATH), "--db", str(db), "status", "--run-id", "cli-test-1"],
                text=True,
                capture_output=True,
                check=True,
            )
            sdata = json.loads(s.stdout)
            self.assertEqual(sdata["status"], "completed")
            self.assertEqual(len(sdata["tasks"]), 3)

            # 4. list-runs & claims
            lr = subprocess.run(
                [sys.executable, str(CLI_PATH), "--db", str(db), "list-runs"],
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(len(json.loads(lr.stdout)["runs"]), 1)

            cl = subprocess.run(
                [sys.executable, str(CLI_PATH), "--db", str(db), "claims"],
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(cl.stdout)["claims"], [])


if __name__ == "__main__":
    unittest.main()
