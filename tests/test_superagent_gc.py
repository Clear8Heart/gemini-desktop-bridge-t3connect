"""Unit and real-Git integration tests for SuperAgent GC, discarded Gemini session deletion,
and Agent Trace archival/Markdown rendering (bridge/superagent_gc.py).
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from superagent_gc import (  # noqa: E402
    export_gemini_session_trace,
    export_run_trace,
    format_trace_markdown,
    gc_gemini_sessions,
    gc_superagent,
)
from superagent_orchestrator import OrchestrationLedger, TaskRunRecord  # noqa: E402
import superagent_slash  # noqa: E402
from superagent_worktree import WorktreePool  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "gc@test.local")
    _git(repo, "config", "user.name", "GC Test")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _init_tasks_db(support: Path, now: float) -> Path:
    db = support / "tasks.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL);
        CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL);
        CREATE TABLE watch (binding_id TEXT PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'poll', created_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE task_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            ts REAL NOT NULL,
            actor TEXT NOT NULL,
            from_status TEXT,
            to_status TEXT NOT NULL,
            reason TEXT
        );
        """
    )
    # 1. Old abandoned binding (48h old, inactive) -> MUST be archived + deleted
    conn.execute(
        "INSERT INTO conversation VALUES (?, ?)",
        (
            "gemini-old111",
            json.dumps({
                "binding_id": "gemini-old111",
                "conversation_id": "sidebar.conversation.c_old1",
                "title": "Abandoned child run",
                "updated_at": now - 48 * 3600,
                "messages": [{"role": "user", "text": "hello"}],
            }),
        ),
    )
    conn.execute(
        "INSERT INTO task VALUES (?, ?, 0)",
        (
            "acp-old-1",
            json.dumps({"binding_id": "gemini-old111", "status": "completed", "prompt": "hello"}),
        ),
    )
    conn.execute(
        "INSERT INTO task_events (task_id, ts, actor, from_status, to_status, reason) VALUES (?, ?, ?, ?, ?, ?)",
        ("acp-old-1", now - 48 * 3600, "server", "running", "completed", "done"),
    )

    # 2. Active binding (active=1 task) -> MUST be protected
    conn.execute(
        "INSERT INTO conversation VALUES (?, ?)",
        (
            "gemini-active222",
            json.dumps({
                "binding_id": "gemini-active222",
                "title": "Running session",
                "updated_at": now - 72 * 3600,
                "messages": [],
            }),
        ),
    )
    conn.execute(
        "INSERT INTO task VALUES (?, ?, 1)",
        (
            "acp-live-2",
            json.dumps({"binding_id": "gemini-active222", "status": "running", "prompt": "busy"}),
        ),
    )

    # 3. Protected current binding (old timestamp, but explicitly in protected_bindings) -> MUST be protected
    conn.execute(
        "INSERT INTO conversation VALUES (?, ?)",
        (
            "gemini-current333",
            json.dumps({
                "binding_id": "gemini-current333",
                "title": "Current thread",
                "updated_at": now - 72 * 3600,
                "messages": [],
            }),
        ),
    )
    conn.commit()
    conn.close()
    return db


class SuperAgentGcTests(unittest.TestCase):
    def test_gc_superagent_reclaims_expired_worktree_branch_and_old_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            db = root / "sa.db"
            traces = root / "traces"
            pool = WorktreePool(db)
            lease = pool.allocate(repo, "stale-worker", ["a.txt"], worktree_root=root / "wts", ttl_sec=10)
            self.assertTrue(Path(lease.worktree_path).exists())

            ledger = OrchestrationLedger(db)
            ledger.start_run("old-run-1", "mcp:parent", str(repo))
            ledger.record_task(
                "old-run-1",
                TaskRunRecord("t1", "completed", 1, "codex", "gpt-5.4", "write_isolated", 2.0, merged_commit="12345678"),
            )
            ledger.finish_run("old-run-1", "completed", 1, "12345678")

            future = time.time() + 30 * 86400
            dry = gc_superagent(db, dry_run=True, keep_runs=0, max_run_age_days=14, traces_dir=traces, now=future)
            self.assertEqual(len(dry.worktrees_removed), 1)
            self.assertEqual(dry.runs_archived_and_pruned, ("old-run-1",))
            # Dry-run must NOT mutate disk
            self.assertTrue(Path(lease.worktree_path).exists())

            applied = gc_superagent(db, dry_run=False, keep_runs=0, max_run_age_days=14, traces_dir=traces, now=future)
            self.assertEqual(len(applied.worktrees_removed), 1)
            self.assertFalse(Path(lease.worktree_path).exists())
            self.assertTrue((traces / "runs" / "old-run-1.json").is_file())
            self.assertIsNone(ledger.get_run("old-run-1"))

    def test_gc_gemini_sessions_archives_trace_deletes_abandoned_and_protects_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            now = time.time()
            tasks_db = _init_tasks_db(support, now)
            (support / "gemini-old111.sync.lock").write_text("", encoding="utf-8")
            (support / "gemini-current333.sync.lock").write_text("", encoding="utf-8")
            (support / "t3-acp-mcp.json").write_text(
                json.dumps({
                    "endpoint": "http://127.0.0.1:3773/mcp",
                    "authorization": "Bearer parent",
                    "thread_id": "mcp:parent",
                    "updated_at": now,
                    "sessions": [
                        {"endpoint": "http://127.0.0.1:3773/mcp", "authorization": "Bearer parent", "thread_id": "mcp:parent", "updated_at": now},
                        {"endpoint": "http://127.0.0.1:3773/mcp", "authorization": "Bearer child", "thread_id": "thread:delegated-task:old", "updated_at": now - 48 * 3600},
                    ],
                }),
                encoding="utf-8",
            )

            dry = gc_gemini_sessions(
                support,
                dry_run=True,
                max_age_hours=24,
                protected_bindings=("gemini-current333",),
                now=now,
            )
            self.assertEqual(dry.deleted_bindings, ("gemini-old111",))
            self.assertEqual(dry.deleted_tasks, 1)
            self.assertEqual(dry.deleted_events, 1)
            self.assertEqual(dry.pruned_delegated_mcp_tokens, 1)
            self.assertEqual(dry.skipped_active_bindings, 2)

            applied = gc_gemini_sessions(
                support,
                dry_run=False,
                max_age_hours=24,
                protected_bindings=("gemini-current333",),
                now=now,
            )
            self.assertEqual(applied.deleted_bindings, ("gemini-old111",))
            self.assertEqual(len(applied.archived_trace_files), 1)
            trace_file = Path(applied.archived_trace_files[0])
            self.assertTrue(trace_file.is_file())
            archived = json.loads(trace_file.read_text(encoding="utf-8"))
            self.assertEqual(archived["binding_id"], "gemini-old111")
            self.assertEqual(len(archived["events"]), 1)

            # Abandoned lock removed; protected lock kept
            self.assertFalse((support / "gemini-old111.sync.lock").exists())
            self.assertTrue((support / "gemini-current333.sync.lock").exists())

            # Active + protected bindings remain intact in SQLite
            conn = sqlite3.connect(str(tasks_db))
            remaining = {r[0] for r in conn.execute("SELECT id FROM conversation").fetchall()}
            conn.close()
            self.assertEqual(remaining, {"gemini-active222", "gemini-current333"})

            # Delegated child token pruned; top-level parent kept
            mcp = json.loads((support / "t3-acp-mcp.json").read_text(encoding="utf-8"))
            self.assertEqual([s["thread_id"] for s in mcp["sessions"]], ["mcp:parent"])

    def test_slash_gc_and_trace_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            support = Path(tmp)
            db = support / "superagent.db"
            now = time.time()
            _init_tasks_db(support, now)

            ledger = OrchestrationLedger(db)
            ledger.start_run("run-tr-1", "mcp:p", "/tmp/repo")
            ledger.record_task(
                "run-tr-1",
                TaskRunRecord("t1", "completed", 1, "codex", "gpt-5.4", "read_only", 1.5),
            )
            ledger.finish_run("run-tr-1", "completed", 1, "")

            tr_md = superagent_slash.handle_superagent_control("trace", "run-tr-1", db_path=db, support_dir=support)
            self.assertIn("Agent Trace · `run-tr-1`", tr_md)
            self.assertIn("codex/gpt-5.4", tr_md)

            sess_md = superagent_slash.handle_superagent_control("trace", "gemini-old111", db_path=db, support_dir=support)
            self.assertIn("Gemini Session Trace · `gemini-old111`", sess_md)

            gc_preview = superagent_slash.handle_superagent_control(
                "gc",
                "--hours 24",
                db_path=db,
                support_dir=support,
                protected_bindings=("gemini-current333",),
            )
            self.assertIn("预览", gc_preview)
            self.assertIn("1", gc_preview)


if __name__ == "__main__":
    unittest.main()
