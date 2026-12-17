"""Unit and real-Git integration tests for SuperAgent Phase 1 modules:
- bridge/superagent_contract.py
- bridge/superagent_worktree.py
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from superagent_contract import (  # noqa: E402
    ContractError,
    TaskSpec,
    check_anti_cheat_diff,
    parse_result_envelope,
    path_matches_pattern,
    patterns_overlap,
    resolve_route,
)
from superagent_worktree import (  # noqa: E402
    MergeQueue,
    PathClaimStore,
    ScopeConflictError,
    WorktreePool,
    probe_merge_tree,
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


def _init_temp_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "superagent@test.local")
    _git(repo, "config", "user.name", "SuperAgent Test")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "a.py").write_text("VAL_A = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("VAL_B = 1\n", encoding="utf-8")
    (repo / "src" / "c.py").write_text("VAL_C = 1\n", encoding="utf-8")
    (repo / "src" / "shared.py").write_text("SHARED = 'base'\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


class SuperAgentContractTests(unittest.TestCase):
    def test_path_matching_and_overlap(self):
        self.assertTrue(path_matches_pattern("src/auth/login.py", "src/auth"))
        self.assertTrue(path_matches_pattern("src/auth/login.py", "src/auth/**"))
        self.assertFalse(path_matches_pattern("src/authz/login.py", "src/auth"))
        self.assertTrue(patterns_overlap("src/auth", "src/auth/login.py"))
        self.assertTrue(patterns_overlap("src/auth/**", "src/auth/sub"))
        self.assertFalse(patterns_overlap("src/a.py", "src/b.py"))

    def test_task_spec_validation_and_prompt(self):
        spec = TaskSpec(
            task_id="BLU-101",
            title="Fix audio sync",
            objective="Fix race in audio sync handler",
            caller_thread_id="mcp:parent-1",
            mode="write_isolated",
            role="coder",
            repo_path="/tmp/repo",
            file_scope=("src/audio/**",),
            immutable_paths=(".codex/loops/**",),
            acceptance_criteria=("Unit tests pass",),
            validate_cmds=("python3 -m unittest",),
        )
        spec.validate()
        roundtrip = TaskSpec.from_dict(spec.to_dict())
        self.assertEqual(roundtrip.task_id, "BLU-101")
        prompt = spec.render_worker_prompt()
        self.assertIn("Parent Thread: `mcp:parent-1`", prompt)
        self.assertIn("```json", prompt)

        # Missing caller_thread_id must fail
        with self.assertRaises(ContractError):
            TaskSpec(
                task_id="T1",
                title="t",
                objective="o",
                caller_thread_id="",
            ).validate()

        # write_isolated without file_scope must fail
        with self.assertRaises(ContractError):
            TaskSpec(
                task_id="T2",
                title="t",
                objective="o",
                caller_thread_id="mcp:p",
                mode="write_isolated",
                repo_path="/tmp/repo",
                file_scope=(),
            ).validate()

        # file_scope directly targeting immutable path must fail
        with self.assertRaises(ContractError):
            TaskSpec(
                task_id="T3",
                title="t",
                objective="o",
                caller_thread_id="mcp:p",
                mode="write_isolated",
                repo_path="/tmp/repo",
                file_scope=(".codex/loops/e2e/objective.md",),
                immutable_paths=(".codex/loops/e2e/objective.md",),
            ).validate()

    def test_parse_result_envelope(self):
        raw = (
            "Done fixing module A.\n"
            "```json\n"
            '{"task_id": "BLU-101", "status": "completed", "summary": "Fixed race", '
            '"changed_files": ["src/a.py"], "evidence": ["pytest 12/12"], "blocker": ""}\n'
            "```\n"
        )
        env = parse_result_envelope(raw, expected_task_id="BLU-101")
        self.assertEqual(env.status, "completed")
        self.assertEqual(env.changed_files, ("src/a.py",))

        # Blocked without blocker reason fails
        with self.assertRaises(ContractError):
            parse_result_envelope({"task_id": "BLU-101", "status": "blocked", "summary": "stuck"})

        # Wrong task_id fails
        with self.assertRaises(ContractError):
            parse_result_envelope(raw, expected_task_id="BLU-999")

    def test_heterogeneous_router(self):
        # Reviewer respects REVIEW_MODEL from loop.env and forces read_only
        r1 = resolve_route("reviewer", loop_env={"REVIEW_MODEL": "claude-opus-4-6"}, override_mode="write_isolated")
        self.assertEqual(r1.provider, "claude")
        self.assertEqual(r1.model, "claude-opus-4-6")
        self.assertEqual(r1.mode, "read_only")
        self.assertEqual(r1.permission_mode, "read-only")

        # Reviewer avoids same provider as Maker when no explicit REVIEW_MODEL
        r2 = resolve_route("reviewer", maker_provider="codex")
        self.assertNotEqual(r2.provider, "codex")

    def test_anti_cheat_diff_guard(self):
        bad_diff = "\n".join(
            [
                "diff --git a/tests/test_app.py b/tests/test_app.py",
                "--- a/tests/test_app.py",
                "+++ b/tests/test_app.py",
                "@@ -1,5 +1,5 @@",
                "+    @unittest.skip('flaky')",
                "-    def test_old_check(self):",
            ]
        )
        violations = check_anti_cheat_diff(bad_diff)
        self.assertTrue(any("unittest.skip" in v for v in violations))
        self.assertTrue(any("net test cases reduced" in v for v in violations))

        good_diff = "\n".join(
            [
                "diff --git a/tests/test_app.py b/tests/test_app.py",
                "--- a/tests/test_app.py",
                "+++ b/tests/test_app.py",
                "@@ -1,3 +1,5 @@",
                "+    def test_new_case(self):",
                "+        self.assertEqual(1, 1)",
            ]
        )
        self.assertEqual(check_anti_cheat_diff(good_diff), [])


class SuperAgentWorktreeAndMergeQueueTests(unittest.TestCase):
    def test_path_claim_store_conflict_expiry_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PathClaimStore(Path(tmp) / "claims.db")
            t0 = 1000.0
            store.claim("/tmp/repo", "task-1", ["src/auth"], ttl_sec=60, now=t0)

            # Disjoint path succeeds
            store.claim("/tmp/repo", "task-2", ["src/billing"], ttl_sec=60, now=t0)

            # Overlapping child path raises ScopeConflictError
            with self.assertRaises(ScopeConflictError):
                store.claim("/tmp/repo", "task-3", ["src/auth/login.py"], ttl_sec=60, now=t0 + 10)

            # After TTL expires, claim succeeds automatically
            store.claim("/tmp/repo", "task-3", ["src/auth/login.py"], ttl_sec=60, now=t0 + 61)
            self.assertEqual(len(store.list_active_claims("/tmp/repo", now=t0 + 62)), 1)

            store.release("task-3")
            self.assertEqual(store.list_active_claims("/tmp/repo", now=t0 + 62), [])

    def test_parallel_worktrees_merge_queue_and_gate_rollback_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_temp_repo(root)
            pool = WorktreePool(root / "pool.db")
            wt_root = root / "worktrees"

            lease_a = pool.allocate(repo, "worker-a", ["src/a.py"], worktree_root=wt_root)
            lease_b = pool.allocate(repo, "worker-b", ["src/b.py"], worktree_root=wt_root)
            lease_c = pool.allocate(repo, "worker-c", ["src/c.py"], worktree_root=wt_root)

            # Worker A: valid change in scope
            wt_a = Path(lease_a.worktree_path)
            (wt_a / "src" / "a.py").write_text("VAL_A = 42\n", encoding="utf-8")
            _git(wt_a, "add", "src/a.py")
            _git(wt_a, "commit", "-m", "worker a update")

            # Worker B: valid scope, but will trigger post-merge gate failure (e.g. broken invariant)
            wt_b = Path(lease_b.worktree_path)
            (wt_b / "src" / "b.py").write_text("VAL_B = 'BROKEN'\n", encoding="utf-8")
            _git(wt_b, "add", "src/b.py")
            _git(wt_b, "commit", "-m", "worker b broken")

            # Worker C: valid change in scope
            wt_c = Path(lease_c.worktree_path)
            (wt_c / "src" / "c.py").write_text("VAL_C = 99\n", encoding="utf-8")
            _git(wt_c, "add", "src/c.py")
            _git(wt_c, "commit", "-m", "worker c update")

            def gate(repo_dir: Path) -> tuple[bool, str]:
                if "BROKEN" in (repo_dir / "src" / "b.py").read_text(encoding="utf-8"):
                    return False, "VAL_B invariant violated"
                return True, ""

            qres = MergeQueue.enqueue_and_merge(
                repo,
                "main",
                [lease_a, lease_b, lease_c],
                validate_fn=gate,
            )
            statuses = {item.task_id: item.status for item in qres.items}
            self.assertEqual(statuses, {"worker-a": "merged", "worker-b": "gate_failed", "worker-c": "merged"})

            # Worker A & C landed cleanly; Worker B was rolled back cleanly
            self.assertEqual((repo / "src" / "a.py").read_text(encoding="utf-8"), "VAL_A = 42\n")
            self.assertEqual((repo / "src" / "b.py").read_text(encoding="utf-8"), "VAL_B = 1\n")
            self.assertEqual((repo / "src" / "c.py").read_text(encoding="utf-8"), "VAL_C = 99\n")

            pool.release("worker-a", delete_branch=True)
            pool.release("worker-b", delete_branch=True)
            pool.release("worker-c", delete_branch=True)

    def test_scope_rejection_and_zero_side_effect_merge_tree_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_temp_repo(root)
            pool = WorktreePool(root / "pool.db")
            wt_root = root / "worktrees"

            # 1. Worker touches out-of-scope file -> rejected before merge
            lease_oob = pool.allocate(repo, "worker-oob", ["src/a.py"], worktree_root=wt_root)
            wt_oob = Path(lease_oob.worktree_path)
            (wt_oob / "src" / "b.py").write_text("HIJACK = True\n", encoding="utf-8")
            _git(wt_oob, "add", "src/b.py")
            _git(wt_oob, "commit", "-m", "out of scope edit")

            audit = pool.verify_worker_scope(lease_oob)
            self.assertFalse(audit.ok)
            self.assertEqual(audit.out_of_scope, ("src/b.py",))

            # 2. Conflict radar via git merge-tree --write-tree (zero side effects on main)
            lease_conf = pool.allocate(repo, "worker-conf", ["src/shared.py"], worktree_root=wt_root)
            wt_conf = Path(lease_conf.worktree_path)
            (wt_conf / "src" / "shared.py").write_text("SHARED = 'from-worker'\n", encoding="utf-8")
            _git(wt_conf, "add", "src/shared.py")
            _git(wt_conf, "commit", "-m", "worker edits shared")

            # Advance main on the same line
            (repo / "src" / "shared.py").write_text("SHARED = 'from-main'\n", encoding="utf-8")
            _git(repo, "add", "src/shared.py")
            _git(repo, "commit", "-m", "main edits shared")
            main_head_before = _git(repo, "rev-parse", "HEAD")

            probe = probe_merge_tree(repo, "main", lease_conf.branch)
            self.assertFalse(probe.clean)
            self.assertIn("src/shared.py", probe.conflict_files)
            # Zero side effects: HEAD and working tree untouched
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), main_head_before)
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            qres = MergeQueue.enqueue_and_merge(repo, "main", [lease_oob, lease_conf])
            statuses = {item.task_id: item.status for item in qres.items}
            self.assertEqual(statuses, {"worker-oob": "scope_rejected", "worker-conf": "conflict"})
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), main_head_before)

            pool.release("worker-oob", delete_branch=True)
            pool.release("worker-conf", delete_branch=True)


if __name__ == "__main__":
    unittest.main()
