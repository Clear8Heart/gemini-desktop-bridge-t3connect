"""Regression tests for Bugloop Fix Shard 3/4 (SuperAgent worktree, contract, gc, orchestrator, slash)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_goal  # noqa: E402
import acp_skills  # noqa: E402
from superagent_contract import TaskSpec, check_anti_cheat_diff  # noqa: E402
from superagent_gc import gc_gemini_sessions  # noqa: E402
from superagent_orchestrator import (  # noqa: E402
    OrchestrationLedger,
    SuperAgentOrchestrator,
    TaskNode,
)
import superagent_slash  # noqa: E402
from superagent_worktree import (  # noqa: E402
    MergeQueue,
    PathClaimStore,
    WorktreeError,
    WorktreeLease,
    WorktreePool,
    _safe_slug,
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


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class _ClosingSpyConnection:
    """Thin proxy around sqlite3.Connection that records close() calls."""

    def __init__(self, real_conn: sqlite3.Connection) -> None:
        self._real = real_conn
        self.closed = False

    def __getattr__(self, name: str):
        return getattr(self._real, name)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._real.__exit__(exc_type, exc, tb)

    def close(self) -> None:
        self.closed = True
        self._real.close()


class BugloopSuperAgentTests(unittest.TestCase):
    def test_bug1_safe_slug_no_collision_and_refuse_active_rmtree(self):
        s1 = _safe_slug("feat:a")
        s2 = _safe_slug("feat-a")
        self.assertNotEqual(s1, s2)
        self.assertEqual(s1, _safe_slug("feat:a"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            wt_root = root / "wts"
            pool = WorktreePool(root / "sa.db")

            # Pre-create a worktree directory and record an active lease for it
            slug = _safe_slug("task-collide")
            wt_path = wt_root / slug
            wt_path.mkdir(parents=True, exist_ok=True)
            sentinel = wt_path / "KEEP.txt"
            sentinel.write_text("alive", encoding="utf-8")

            now = time.time()
            active_lease = WorktreeLease(
                task_id="existing-holder",
                repo_path=str(repo.resolve()),
                worktree_path=str(wt_path.resolve()),
                branch=f"superagent/{slug}",
                base_commit=_git(repo, "rev-parse", "HEAD"),
                file_scope=("other/",),
                created_at=now,
                expires_at=now + 1800,
            )
            pool.store.save_lease(active_lease)

            with self.assertRaises(WorktreeError):
                pool.allocate(
                    repo,
                    "task-collide",
                    ["src/"],
                    worktree_root=wt_root,
                )
            self.assertTrue(sentinel.exists(), "Active worktree must NOT be deleted")

    def test_bug2_anti_cheat_separate_diffs_and_rename_test_to_nontest(self):
        rename_diff = (
            "diff --git a/tests/test_auth.py b/docs/auth_notes.txt\n"
            "similarity index 100%\n"
            "rename from tests/test_auth.py\n"
            "rename to docs/auth_notes.txt\n"
        )
        violations = check_anti_cheat_diff(rename_diff)
        self.assertTrue(
            any("renamed test file to non-test path" in v for v in violations),
            f"Expected rename violation, got: {violations}",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            pool = WorktreePool(root / "sa.db")
            lease = pool.allocate(
                repo,
                "t-cheat",
                ["tests/"],
                worktree_root=root / "wts",
            )
            wt = Path(lease.worktree_path)
            test_file = wt / "tests" / "test_app.py"

            # Commit removing test_two
            test_file.write_text("def test_one():\n    assert True\n", encoding="utf-8")
            _git(wt, "add", "tests/test_app.py")
            _git(wt, "commit", "-m", "drop test_two")

            # Stage adding test_three (must NOT mask the committed drop!)
            test_file.write_text(
                "def test_one():\n    assert True\n\ndef test_three():\n    assert True\n",
                encoding="utf-8",
            )
            _git(wt, "add", "tests/test_app.py")

            audit = WorktreePool.verify_worker_scope(lease)
            self.assertFalse(audit.ok)
            self.assertTrue(
                any("net test cases reduced" in v for v in audit.anti_cheat_violations),
                f"Expected committed test reduction to be flagged separately, got: {audit.anti_cheat_violations}",
            )

            # Also verify staged-only skip is caught
            _git(wt, "reset", "--hard", lease.base_commit)
            test_file.write_text(
                "@unittest.skip('flaky')\ndef test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
                encoding="utf-8",
            )
            _git(wt, "add", "tests/test_app.py")
            audit_staged = WorktreePool.verify_worker_scope(lease)
            self.assertFalse(audit_staged.ok)
            self.assertTrue(
                any("added test skip" in v for v in audit_staged.anti_cheat_violations),
                f"Expected staged skip violation, got: {audit_staged.anti_cheat_violations}",
            )

    def test_bug3_merge_queue_rollback_on_validate_exception_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base_head = _init_repo(repo)
            pool = WorktreePool(root / "sa.db")

            lease1 = pool.allocate(repo, "t-exc", ["src/"], worktree_root=root / "wts")
            wt1 = Path(lease1.worktree_path)
            (wt1 / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(wt1, "add", "src/app.py")
            _git(wt1, "commit", "-m", "change value to 2")

            def _boom(_repo: Path) -> tuple[bool, str]:
                raise RuntimeError("gate exploded")

            res1 = MergeQueue.enqueue_and_merge(
                repo,
                "main",
                [lease1],
                validate_fn=_boom,
            )
            self.assertEqual(res1.items[0].status, "gate_failed")
            self.assertIn("gate exploded", res1.items[0].reasons[0])
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), base_head)

            res2 = MergeQueue.enqueue_and_merge(
                repo,
                "main",
                [lease1],
                validate_cmd=[sys.executable, "-c", "import time; time.sleep(2)"],
                timeout_sec=0.1,
            )
            self.assertEqual(res2.items[0].status, "gate_failed")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), base_head)

    def test_bug4_gc_active_lock_skipped_and_invalid_updated_at_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            sup = Path(tmp)
            now = time.time()
            old_ts = now - 48 * 3600

            db = sup / "tasks.sqlite3"
            conn = sqlite3.connect(str(db))
            conn.executescript(
                """
                CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL);
                CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE task_events (task_id TEXT, ts REAL, actor TEXT, from_status TEXT, to_status TEXT, phase TEXT, detail TEXT);
                CREATE TABLE watch (id TEXT PRIMARY KEY);
                """
            )
            # Active task protects gemini-active
            conn.execute(
                "INSERT INTO conversation VALUES (?, ?)",
                ("gemini-active", json.dumps({"updated_at": old_ts})),
            )
            conn.execute(
                "INSERT INTO task VALUES (?, ?, 1)",
                ("task-1", json.dumps({"binding_id": "gemini-active"})),
            )
            # Watch table protects gemini-watched
            conn.execute(
                "INSERT INTO conversation VALUES (?, ?)",
                ("gemini-watched", json.dumps({"updated_at": old_ts})),
            )
            conn.execute("INSERT INTO watch VALUES (?)", ("gemini-watched",))
            # Missing / invalid / <= 0 updated_at must be skipped (never treated as 0.0)
            conn.execute("INSERT INTO conversation VALUES (?, ?)", ("gemini-missing", json.dumps({})))
            conn.execute("INSERT INTO conversation VALUES (?, ?)", ("gemini-invalid", json.dumps({"updated_at": "bad"})))
            conn.execute("INSERT INTO conversation VALUES (?, ?)", ("gemini-zero", json.dumps({"updated_at": 0})))
            conn.execute("INSERT INTO conversation VALUES (?, ?)", ("gemini-neg", json.dumps({"updated_at": -10})))
            # Stale valid binding should be deleted
            conn.execute(
                "INSERT INTO conversation VALUES (?, ?)",
                ("gemini-stale", json.dumps({"updated_at": old_ts})),
            )
            conn.commit()
            conn.close()

            # Create stale mtime lock files for active, watched, and stale bindings
            for name in ("gemini-active.sync.lock", "gemini-watched.sync.lock", "gemini-stale.sync.lock"):
                lf = sup / name
                lf.write_text("", encoding="utf-8")
                import os
                os.utime(lf, (old_ts, old_ts))

            rep = gc_gemini_sessions(sup, dry_run=False, max_age_hours=24.0, now=now)
            self.assertEqual(rep.deleted_bindings, ("gemini-stale",))
            self.assertIn("gemini-stale.sync.lock", rep.deleted_lock_files)
            self.assertNotIn("gemini-active.sync.lock", rep.deleted_lock_files)
            self.assertNotIn("gemini-watched.sync.lock", rep.deleted_lock_files)
            self.assertTrue((sup / "gemini-active.sync.lock").exists())
            self.assertTrue((sup / "gemini-watched.sync.lock").exists())
            self.assertFalse((sup / "gemini-stale.sync.lock").exists())

    def test_bug5_heartbeat_wired_during_orchestrator_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            db = root / "sa.db"

            def _dispatcher(spec: TaskSpec, _prompt: str) -> str:
                wt = Path(spec.worktree_path)
                (wt / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                _git(wt, "add", "src/app.py")
                _git(wt, "commit", "-m", "update app")
                return json.dumps({
                    "task_id": spec.task_id,
                    "status": "completed",
                    "summary": "updated",
                    "changed_files": ["src/app.py"],
                    "evidence": ["ok"],
                })

            orch = SuperAgentOrchestrator(
                _dispatcher,
                db_path=db,
                worktree_root=root / "wts",
            )
            hb_calls: list[str] = []
            orig_hb = orch.pool.heartbeat

            def _spy_hb(task_id: str, **kwargs):
                hb_calls.append(task_id)
                return orig_hb(task_id, **kwargs)

            with mock.patch.object(orch.pool, "heartbeat", side_effect=_spy_hb):
                node = TaskNode(
                    spec=TaskSpec(
                        task_id="t-hb",
                        title="Update app",
                        objective="Set VALUE = 42",
                        caller_thread_id="thread-parent",
                        mode="write_isolated",
                        role="coder",
                        repo_path=str(repo),
                        file_scope=("src/",),
                    )
                )
                res = orch.run([node], repo_path=str(repo), target_branch="main")

            self.assertEqual(res.status, "completed")
            self.assertIn("t-hb", hb_calls)

    def test_bug6_sqlite_connections_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sa.db"
            spies: list[_ClosingSpyConnection] = []

            real_connect = PathClaimStore._connect

            def _wrap_store_connect(self_store):
                spy = _ClosingSpyConnection(real_connect(self_store))
                spies.append(spy)
                return spy

            with mock.patch.object(PathClaimStore, "_connect", _wrap_store_connect):
                PathClaimStore(db)
            self.assertGreaterEqual(len(spies), 1)
            self.assertTrue(all(s.closed for s in spies), "PathClaimStore._init_db leaked a connection")

            spies.clear()
            real_ledger_connect = OrchestrationLedger._connect

            def _wrap_ledger_connect(self_ledger):
                spy = _ClosingSpyConnection(real_ledger_connect(self_ledger))
                spies.append(spy)
                return spy

            with mock.patch.object(OrchestrationLedger, "_connect", _wrap_ledger_connect):
                ledger = OrchestrationLedger(db)
                ledger.start_run("r1", "caller", "/tmp/repo")
                from superagent_orchestrator import TaskRunRecord
                ledger.record_task("r1", TaskRunRecord("t1", "completed", 1, "codex", "gpt-5.4", "read_only", 0.1))
                ledger.finish_run("r1", "completed", 1, "abc")
                ledger.get_run("r1")
            self.assertGreaterEqual(len(spies), 5)
            self.assertTrue(all(s.closed for s in spies), "OrchestrationLedger leaked a connection")

    def test_bug7_maker_provider_inferred_for_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "sa.db"
            seen_providers: dict[str, str] = {}

            def _dispatcher(spec: TaskSpec, _prompt: str) -> str:
                seen_providers[spec.role] = spec.provider
                return json.dumps({
                    "task_id": spec.task_id,
                    "status": "completed",
                    "summary": "done",
                    "changed_files": [],
                    "evidence": ["ok"],
                })

            orch = SuperAgentOrchestrator(_dispatcher, db_path=db)
            node = TaskNode(
                spec=TaskSpec(
                    task_id="t-coder",
                    title="Implement feature",
                    objective="Do work",
                    caller_thread_id="thread-parent",
                    mode="read_only",
                    role="coder",
                )
            )
            res = orch.run([node], require_checker=True)
            self.assertEqual(res.status, "completed")
            self.assertEqual(seen_providers.get("coder"), "gemini-desktop-bridge")
            self.assertEqual(seen_providers.get("reviewer"), "magpie-codex")
            self.assertNotEqual(
                seen_providers.get("reviewer"),
                seen_providers.get("coder"),
                "Independent checker must not use the same provider as the coder",
            )

            # Also verify when coder explicitly uses codex, checker switches away from codex
            seen_providers.clear()
            codex_node = TaskNode(
                spec=TaskSpec(
                    task_id="t-coder-codex",
                    title="Implement feature with codex",
                    objective="Do work",
                    caller_thread_id="thread-parent",
                    mode="read_only",
                    role="coder",
                    provider="codex",
                    model="vps/codex/gpt-6.3-astra",
                )
            )
            res2 = orch.run([codex_node], require_checker=True)
            self.assertEqual(res2.status, "completed")
            self.assertEqual(seen_providers.get("coder"), "codex")
            self.assertEqual(seen_providers.get("reviewer"), "claude")

    def test_bug8_verify_flag_double_quotes_survive_reparse(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            d = skills_dir / "find-bugs"
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text("---\nname: find-bugs\ndescription: find\n---\n", encoding="utf-8")
            discover = lambda: acp_skills.discover_skill_commands(skill_dirs=(skills_dir,))

            cmd = 'python3 -c "print(123)"'
            for msg in (
                f"/superagent +goal --verify '{cmd}' fix bug",
                f"/goal --verify '{cmd}' /superagent fix bug",
            ):
                composed = superagent_slash.compose_slash_message(msg, discover_fn=discover)
                parsed = acp_goal.parse_goal_command(composed)
                self.assertIsNotNone(parsed, f"Failed to parse composed goal: {composed}")
                vcmd, _ = acp_goal.extract_verify_flag(parsed[1])
                self.assertEqual(vcmd, cmd)

    def test_bug9_leading_modifiers_before_pipeline_and_no_prose_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            for name in ("find-bugs", "code-simplifier"):
                d = skills_dir / name
                d.mkdir(parents=True, exist_ok=True)
                (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}\n---\n", encoding="utf-8")
            discover = lambda: acp_skills.discover_skill_commands(skill_dirs=(skills_dir,))

            # Leading modifiers BEFORE `->` pipeline must be parsed
            out_pipe = superagent_slash.compose_slash_message(
                "/superagent +goal --mode write_isolated /find-bugs -> /code-simplifier -> --checker refactor module",
                discover_fn=discover,
            )
            self.assertTrue(out_pipe.startswith("/goal "))
            self.assertIn("Isolation Mode: `write_isolated`", out_pipe)
            self.assertIn("Wave 1: Skills: `/find-bugs`", out_pipe)
            self.assertIn("Wave 2: Skills: `/code-simplifier`", out_pipe)
            self.assertIn("Wave 3: Independent Read-Only Checker", out_pipe)
            self.assertIn("refactor module", out_pipe)

            # Plain prose containing `->` must NOT be split into pipeline stages
            out_prose = superagent_slash.compose_slash_message(
                "/superagent fix redirect login -> dashboard",
                discover_fn=discover,
            )
            self.assertNotIn("Composed Multi-Stage DAG Pipeline", out_prose)
            self.assertIn("fix redirect login -> dashboard", out_prose)


if __name__ == "__main__":
    unittest.main()
