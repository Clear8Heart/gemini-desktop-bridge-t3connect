"""Regression tests for BugLoop audit & win-mac operational incident root causes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge"
for p in (str(ROOT), str(BRIDGE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from superagent_contract import (
    TaskSpec,
    normalize_rel_path,
    path_matches_pattern,
    patterns_overlap,
)
from superagent_gc import export_run_trace, gc_gemini_sessions
from superagent_orchestrator import SuperAgentOrchestrator, TaskNode
from superagent_worktree import MergeQueue, PathClaimStore, WorktreeError
import t3_adapter


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return proc.stdout.strip()


class TestBugloopRegressions(unittest.TestCase):
    def test_b1_1_delegated_children_never_evict_top_level_parent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            support = Path(td)
            t0 = time.time() - 200
            ep = "http://localhost:3773/mcp"
            state_path = support / "t3-acp-mcp.json"
            t3_adapter.save_t3_acp_mcp_context(
                support,
                state_path,
                override={
                    "endpoint": ep,
                    "authorization": "Bearer parent-token",
                    "thread_id": "parent-main-thread",
                    "environment_id": "env-1",
                    "updated_at": t0,
                },
            )
            for i in range(20):
                t3_adapter.save_t3_acp_mcp_context(
                    support,
                    state_path,
                    override={
                        "endpoint": ep,
                        "authorization": f"Bearer child-token-{i}",
                        "thread_id": f"thread:delegated-task:child-{i}",
                        "environment_id": "env-1",
                        "updated_at": t0 + 10 + i,
                    },
                )
            data = json.loads((support / "t3-acp-mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(data["thread_id"], "parent-main-thread")
            self.assertEqual(data["authorization"], "Bearer parent-token")
            tids = [s["thread_id"] for s in data["sessions"]]
            self.assertIn("parent-main-thread", tids)

    def test_b2_2_and_b2_4_path_normalization_glob_and_overlap(self) -> None:
        self.assertEqual(normalize_rel_path("src/../secrets.env"), "")
        self.assertEqual(normalize_rel_path("/etc/passwd"), "")
        self.assertFalse(path_matches_pattern("src/../secrets.env", "src/**"))
        self.assertFalse(path_matches_pattern("src/deep/sub/x.py", "src/*.py"))
        self.assertTrue(path_matches_pattern("secret.env", "**/secret.env"))
        self.assertTrue(path_matches_pattern("SRC/A.PY", "src/a.py"))
        self.assertTrue(patterns_overlap("src/f*o.py", "src/foo*.py"))
        self.assertTrue(patterns_overlap("src/a.py", "SRC/A.py"))

    def test_b2_1_merge_queue_refuses_dirty_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@e.com")
            _git(repo, "config", "user.name", "t")
            (repo / "a.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            (repo / "a.txt").write_text("dirty uncommitted\n", encoding="utf-8")
            with self.assertRaises(WorktreeError):
                MergeQueue.enqueue_and_merge(repo, "main", [])

    def test_b2_6_expired_heartbeat_cannot_resurrect_preempted_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = PathClaimStore(Path(td) / "sa.db")
            store.claim("/repo", "task-A", ["src/a.py"], ttl_sec=60, now=1000.0)
            store.claim("/repo", "task-B", ["src/a.py"], ttl_sec=60, now=1070.0)
            self.assertFalse(store.heartbeat("task-A", ttl_sec=60, now=1075.0))
            self.assertTrue(store.heartbeat("task-B", ttl_sec=60, now=1075.0))

    def test_b3_4_multi_hop_cascade_block_no_false_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sa.db"
            orch = SuperAgentOrchestrator(
                db_path=db,
                dispatcher=lambda spec, prompt: json.dumps(
                    {"task_id": spec.task_id, "status": "failed", "summary": "boom", "changed_files": [], "evidence": [], "blocker": "err"}
                ),
            )
            nodes = [
                TaskNode(spec=TaskSpec(task_id="t1", title="root", role="reviewer", mode="read_only", caller_thread_id="p1", objective="x"), max_retries=0),
                TaskNode(spec=TaskSpec(task_id="mid", title="mid", role="reviewer", mode="read_only", caller_thread_id="p1", objective="x"), depends_on=("t1",)),
                TaskNode(spec=TaskSpec(task_id="child", title="leaf", role="reviewer", mode="read_only", caller_thread_id="p1", objective="x"), depends_on=("mid",)),
            ]
            res = orch.run(nodes)
            self.assertEqual(res.tasks["t1"].status, "failed")
            self.assertEqual(res.tasks["mid"].status, "blocked")
            self.assertEqual(res.tasks["child"].status, "blocked")

    def test_b4_1_and_b4_4_watch_binding_id_protection_and_trace_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            support = Path(td) / "support"
            support.mkdir()
            now = 2_000_000.0
            db = support / "tasks.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.executescript(
                """
                CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL);
                CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL);
                CREATE TABLE watch (binding_id TEXT PRIMARY KEY, mode TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE task_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, reason TEXT);
                """
            )
            conn.execute(
                "INSERT INTO conversation VALUES (?, ?)",
                ("gemini-watched", json.dumps({"updated_at": now - 100000})),
            )
            conn.execute(
                "INSERT INTO watch VALUES (?, 'poll', ?)",
                ("gemini-watched", now - 100000),
            )
            conn.commit()
            conn.close()

            rep = gc_gemini_sessions(support, max_age_hours=1.0, dry_run=False, now=now)
            self.assertNotIn("gemini-watched", rep.deleted_bindings)
            self.assertEqual(rep.skipped_active_bindings, 1)

            sa_db = Path(td) / "sa.db"
            orch = SuperAgentOrchestrator(
                db_path=sa_db,
                dispatcher=lambda spec, prompt: json.dumps(
                    {"task_id": spec.task_id, "status": "completed", "summary": "ok", "changed_files": [], "evidence": [], "blocker": None}
                ),
            )
            orch.run(
                [TaskNode(spec=TaskSpec(task_id="t1", title="x", role="reviewer", mode="read_only", caller_thread_id="p1", objective="x"))],
                run_id="../../escape",
            )
            traces_dir = Path(td) / "traces"
            _, out_path = export_run_trace(sa_db, "../../escape", traces_dir=traces_dir)
            self.assertIsNotNone(out_path)
            assert out_path is not None
            self.assertTrue(out_path.resolve().is_relative_to((traces_dir / "runs").resolve()))
            mode = os.stat(out_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
