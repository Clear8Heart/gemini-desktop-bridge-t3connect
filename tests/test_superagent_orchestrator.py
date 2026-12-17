"""End-to-end tests for SuperAgent Phase 2 Orchestrator (DAG waves, worktree fan-out,
automatic scope deferral, retry-with-feedback, cascade blocking, ledger, and Checker).
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from superagent_contract import TaskSpec  # noqa: E402
from superagent_orchestrator import (  # noqa: E402
    OrchestrationError,
    SuperAgentOrchestrator,
    TaskNode,
    validate_dag,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "orch@test.local")
    _git(repo, "config", "user.name", "Orch Test")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 0\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("B = 0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _envelope_json(task_id: str, status: str = "completed", summary: str = "ok", changed=(), blocker: str = "") -> str:
    payload = {
        "task_id": task_id,
        "status": status,
        "summary": summary,
        "changed_files": list(changed),
        "evidence": ["verified"],
        "blocker": blocker,
    }
    return f"Done.\n```json\n{json.dumps(payload)}\n```\n"


class SuperAgentOrchestratorTests(unittest.TestCase):
    def test_validate_dag_detects_cycles_and_missing_deps(self):
        s1 = TaskSpec(task_id="t1", title="1", objective="o", caller_thread_id="mcp:p")
        s2 = TaskSpec(task_id="t2", title="2", objective="o", caller_thread_id="mcp:p")

        with self.assertRaises(OrchestrationError):
            validate_dag([TaskNode(s1, depends_on=("t2",)), TaskNode(s2, depends_on=("t1",))])

        with self.assertRaises(OrchestrationError):
            validate_dag([TaskNode(s1, depends_on=("missing",))])

        with self.assertRaises(OrchestrationError):
            validate_dag([TaskNode(s1, depends_on=("t1",))])

    def test_multi_wave_fanout_scope_deferral_and_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            db = root / "orch.db"
            dispatched: list[tuple[str, str, str]] = []
            lock = threading.Lock()

            def mock_dispatcher(spec: TaskSpec, prompt: str) -> str:
                with lock:
                    dispatched.append((spec.task_id, spec.mode, spec.worktree_path))
                if spec.task_id == "w-a1":
                    wt = Path(spec.worktree_path)
                    (wt / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
                    _git(wt, "add", "src/a.py")
                    _git(wt, "commit", "-m", "a1")
                    return _envelope_json("w-a1", summary="updated A=1", changed=["src/a.py"])
                if spec.task_id == "w-b1":
                    wt = Path(spec.worktree_path)
                    (wt / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
                    _git(wt, "add", "src/b.py")
                    _git(wt, "commit", "-m", "b1")
                    return _envelope_json("w-b1", summary="updated B=2", changed=["src/b.py"])
                if spec.task_id == "w-a2":
                    # Deferred to wave 2 because its file_scope overlaps w-a1; sees A = 1!
                    wt = Path(spec.worktree_path)
                    prev = (wt / "src" / "a.py").read_text(encoding="utf-8")
                    self.assertEqual(prev, "A = 1\n")
                    (wt / "src" / "a.py").write_text("A = 10\n", encoding="utf-8")
                    _git(wt, "add", "src/a.py")
                    _git(wt, "commit", "-m", "a2")
                    return _envelope_json("w-a2", summary="updated A=10", changed=["src/a.py"])
                if spec.task_id == "audit-final":
                    self.assertEqual(spec.mode, "read_only")
                    self.assertEqual(spec.worktree_path, "")
                    return _envelope_json("audit-final", summary="all modules verified")
                if spec.task_id.endswith(":checker"):
                    self.assertEqual(spec.mode, "read_only")
                    self.assertNotEqual(spec.provider, "gemini")
                    return _envelope_json(spec.task_id, summary="LGTM")
                raise AssertionError(f"Unexpected task {spec.task_id}")

            orch = SuperAgentOrchestrator(
                mock_dispatcher,
                db_path=db,
                max_concurrency=4,
                worktree_root=root / "wts",
            )
            nodes = [
                TaskNode(
                    TaskSpec(
                        task_id="w-a1",
                        title="Update A first",
                        objective="Set A=1",
                        caller_thread_id="mcp:parent",
                        mode="write_isolated",
                        role="coder",
                        repo_path=str(repo),
                        file_scope=("src/a.py",),
                    )
                ),
                TaskNode(
                    TaskSpec(
                        task_id="w-b1",
                        title="Update B in parallel",
                        objective="Set B=2",
                        caller_thread_id="mcp:parent",
                        mode="write_isolated",
                        role="coder",
                        repo_path=str(repo),
                        file_scope=("src/b.py",),
                    )
                ),
                TaskNode(
                    TaskSpec(
                        task_id="w-a2",
                        title="Update A second (auto-deferred by scope)",
                        objective="Set A=10",
                        caller_thread_id="mcp:parent",
                        mode="write_isolated",
                        role="coder",
                        repo_path=str(repo),
                        file_scope=("src/a.py",),
                    )
                ),
                TaskNode(
                    TaskSpec(
                        task_id="audit-final",
                        title="Final read-only audit",
                        objective="Audit A and B",
                        caller_thread_id="mcp:parent",
                        mode="read_only",
                        role="auditor",
                        repo_path=str(repo),
                    ),
                    depends_on=("w-a1", "w-b1", "w-a2"),
                ),
            ]

            res = orch.run(
                nodes,
                run_id="run-e2e-1",
                repo_path=str(repo),
                require_checker=True,
                maker_provider="gemini",
            )
            self.assertEqual(res.status, "completed")
            self.assertGreaterEqual(res.waves_executed, 3)
            self.assertEqual((repo / "src" / "a.py").read_text(encoding="utf-8"), "A = 10\n")
            self.assertEqual((repo / "src" / "b.py").read_text(encoding="utf-8"), "B = 2\n")
            self.assertIsNotNone(res.checker)
            self.assertEqual(res.checker.status, "completed")

            # Ledger recorded run + all 4 tasks + checker
            saved = orch.ledger.get_run("run-e2e-1")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["status"], "completed")
            self.assertEqual(len(saved["tasks"]), 5)

    def test_retry_with_feedback_cascade_block_and_checker_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "orch.db"
            seen_attempts: dict[str, int] = {}

            def mock_dispatcher(spec: TaskSpec, prompt: str) -> str:
                cnt = seen_attempts.get(spec.task_id, 0) + 1
                seen_attempts[spec.task_id] = cnt
                if spec.task_id == "flaky":
                    if cnt == 1:
                        return "forgot json envelope!"
                    self.assertIn("Feedback From Previous Attempt", prompt)
                    return _envelope_json("flaky", summary="fixed on retry")
                if spec.task_id == "always-fails":
                    return _envelope_json("always-fails", status="failed", summary="boom")
                if spec.task_id == "downstream":
                    raise AssertionError("downstream must be cascade-blocked, never dispatched")
                raise AssertionError(f"Unexpected {spec.task_id}")

            orch = SuperAgentOrchestrator(mock_dispatcher, db_path=db, max_concurrency=2)
            nodes = [
                TaskNode(
                    TaskSpec(task_id="flaky", title="Flaky", objective="o", caller_thread_id="mcp:p", role="qa"),
                    max_retries=1,
                ),
                TaskNode(
                    TaskSpec(task_id="always-fails", title="Fail", objective="o", caller_thread_id="mcp:p", role="qa"),
                    max_retries=0,
                ),
                TaskNode(
                    TaskSpec(task_id="downstream", title="Down", objective="o", caller_thread_id="mcp:p", role="qa"),
                    depends_on=("always-fails",),
                ),
            ]
            res = orch.run(nodes, run_id="run-cascade")
            self.assertEqual(res.status, "failed")
            self.assertEqual(res.tasks["flaky"].status, "completed")
            self.assertEqual(res.tasks["flaky"].attempts, 2)
            self.assertEqual(res.tasks["always-fails"].status, "failed")
            self.assertEqual(res.tasks["downstream"].status, "blocked")
            self.assertNotIn("downstream", seen_attempts)

            # Checker rejection flips overall run status to 'rejected'
            def reject_dispatcher(spec: TaskSpec, prompt: str) -> str:
                if spec.task_id.endswith(":checker"):
                    return _envelope_json(spec.task_id, status="rejected", summary="missing regression test")
                return _envelope_json(spec.task_id, summary="done")

            orch2 = SuperAgentOrchestrator(reject_dispatcher, db_path=db)
            res2 = orch2.run(
                [TaskNode(TaskSpec(task_id="solo", title="Solo", objective="o", caller_thread_id="mcp:p", role="qa"))],
                run_id="run-reject",
                require_checker=True,
            )
            self.assertEqual(res2.status, "rejected")
            self.assertEqual(res2.checker.status, "rejected")


if __name__ == "__main__":
    unittest.main()
