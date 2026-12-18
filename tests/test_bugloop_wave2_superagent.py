import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import superagent_contract as sc  # noqa: E402
import superagent_gc as sg  # noqa: E402
import superagent_memguard as sm  # noqa: E402
import superagent_orchestrator as so  # noqa: E402
import superagent_slash as ss  # noqa: E402
import superagent_worktree as sw  # noqa: E402


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), check=True, capture_output=True)


class SuperAgentGcWave2Tests(unittest.TestCase):
    def test_gc_gemini_sessions_rechecks_updated_at_in_begin_immediate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sup = Path(tmp)
            db = sup / "tasks.sqlite3"
            now = 2_000_000.0
            old_ts = now - 48 * 3600.0
            fresh_ts = now - 10.0

            conn = sqlite3.connect(str(db))
            conn.executescript(
                """
                CREATE TABLE conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL);
                CREATE TABLE task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE task_events (task_id TEXT, ts REAL, actor TEXT, from_status TEXT, to_status TEXT, detail TEXT);
                CREATE TABLE watch (binding_id TEXT PRIMARY KEY);
                """
            )
            conn.execute(
                "INSERT INTO conversation (id, item) VALUES (?, ?)",
                ("gemini-resumed", json.dumps({"updated_at": old_ts, "messages": []})),
            )
            conn.execute(
                "INSERT INTO conversation (id, item) VALUES (?, ?)",
                ("gemini-stale", json.dumps({"updated_at": old_ts, "messages": []})),
            )
            conn.commit()
            conn.close()

            orig_export = sg.export_gemini_session_trace

            def _export_and_resume(tasks_db_path: Path, binding_id: str, **kwargs):
                res = orig_export(tasks_db_path, binding_id, **kwargs)
                if binding_id == "gemini-resumed":
                    c2 = sqlite3.connect(str(tasks_db_path))
                    c2.execute(
                        "UPDATE conversation SET item = ? WHERE id = ?",
                        (json.dumps({"updated_at": fresh_ts, "messages": ["hi"]}), "gemini-resumed"),
                    )
                    c2.commit()
                    c2.close()
                return res

            with mock.patch.object(sg, "export_gemini_session_trace", side_effect=_export_and_resume):
                rep = sg.gc_gemini_sessions(sup, dry_run=False, max_age_hours=24.0, now=now)

            self.assertIn("gemini-stale", rep.deleted_bindings)
            self.assertNotIn("gemini-resumed", rep.deleted_bindings)

            c3 = sqlite3.connect(str(db))
            remaining = {r[0] for r in c3.execute("SELECT id FROM conversation").fetchall()}
            c3.close()
            self.assertEqual(remaining, {"gemini-resumed"})

    def test_gc_cli_default_superagent_db_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sup = Path(tmp)
            called_dbs: list[Path] = []

            def _fake_gc(db_path: Path, **kwargs):
                called_dbs.append(Path(db_path))
                return sg.SuperAgentGcReport(True, 0, (), (), ())

            with mock.patch.object(sg, "gc_superagent", side_effect=_fake_gc):
                with mock.patch.object(
                    sg,
                    "gc_gemini_sessions",
                    return_value=sg.GeminiSessionGcReport(True, (), 0, 0, (), 0, (), 0),
                ):
                    rc = sg._cli_main(["--support-dir", str(sup)])
            self.assertEqual(rc, 0)
            self.assertEqual(called_dbs, [sup / "superagent.db"])
            self.assertEqual(ss.DEFAULT_SUPERAGENT_DB.name, "superagent.db")

    def test_gc_superagent_preserves_path_claims_for_failed_lease_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            db = Path(tmp) / "superagent.db"
            store = sw.PathClaimStore(db)
            now = 2_000_000.0
            expired = now - 600.0

            store.claim(repo, "task-stuck", ["a.py"], ttl_sec=10, now=expired - 10)
            store.save_lease(
                sw.WorktreeLease(
                    task_id="task-stuck",
                    repo_path=str(repo.resolve()),
                    worktree_path=str(Path(tmp) / "wt-stuck"),
                    branch="superagent/task-stuck",
                    base_commit="HEAD",
                    file_scope=("a.py",),
                    created_at=expired - 10,
                    expires_at=expired,
                )
            )
            store.claim(repo, "task-orphan", ["b.py"], ttl_sec=10, now=expired - 10)
            (Path(tmp) / "wt-stuck").mkdir(parents=True, exist_ok=True)

            def _fake_git(_repo: Path, args):
                if args[:2] == ["worktree", "remove"]:
                    return 1, "simulated failure"
                return 0, ""

            with mock.patch.object(sg, "_run_git_quiet", side_effect=_fake_git):
                rep = sg.gc_superagent(db, dry_run=False, now=now)

            self.assertTrue(rep.errors)
            conn = sqlite3.connect(str(db))
            claim_tasks = {r[0] for r in conn.execute("SELECT task_id FROM path_claims").fetchall()}
            lease_tasks = {r[0] for r in conn.execute("SELECT task_id FROM worktree_leases").fetchall()}
            conn.close()
            self.assertEqual(claim_tasks, {"task-stuck"})
            self.assertEqual(lease_tasks, {"task-stuck"})


class SuperAgentWorktreeWave2Tests(unittest.TestCase):
    def test_allocate_rejects_existing_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            pool = sw.WorktreePool(Path(tmp) / "sa.db")
            slug = sw._safe_slug("dup-task")
            subprocess.run(["git", "branch", f"superagent/{slug}"], cwd=str(repo), check=True)
            with self.assertRaises(sw.WorktreeError) as ctx:
                pool.allocate(repo, "dup-task", ["README.md"], worktree_root=Path(tmp) / "wts")
            self.assertIn("already exists", str(ctx.exception))

    def test_release_marks_lease_stale_when_git_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            db = Path(tmp) / "sa.db"
            pool = sw.WorktreePool(db)
            lease = pool.allocate(repo, "t-fail-rel", ["README.md"], worktree_root=Path(tmp) / "wts")

            orig_run_git = sw._run_git

            def _fail_remove(rp, args, **kwargs):
                if args[:2] == ["worktree", "remove"]:
                    return subprocess.CompletedProcess(["git", *args], 1, "", "locked")
                return orig_run_git(rp, args, **kwargs)

            with mock.patch.object(sw, "_run_git", side_effect=_fail_remove):
                pool.release(lease.task_id, delete_branch=True)

            conn = sqlite3.connect(str(db))
            row = conn.execute(
                "SELECT status FROM worktree_leases WHERE task_id = ?",
                (lease.task_id,),
            ).fetchone()
            conn.close()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "stale")

    def test_merge_queue_restores_original_branch_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            subprocess.run(["git", "checkout", "-b", "feature/work"], cwd=str(repo), check=True, capture_output=True)
            res = sw.MergeQueue.enqueue_and_merge(repo, "main", [])
            self.assertEqual(res.target_branch, "main")
            cur = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(repo),
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(cur, "feature/work")

    def test_probe_merge_tree_conflict_regexes(self) -> None:
        fake_stdout = "\n".join(
            [
                "0123456789abcdef0123456789abcdef01234567",
                "CONFLICT (content): Merge conflict in a.py",
                "CONFLICT (rename/delete): old.py deleted in main and renamed to new.py in worker.",
                'CONFLICT (rename/rename): Rename "x.py"->"x1.py" in main rename "x.py"->"x2.py" in worker.',
                "CONFLICT (rename/rename): y.py renamed to y1.py in main and to y2.py in worker.",
                "CONFLICT (file/directory): There is a directory with name dirpath in main.",
            ]
        )
        fake_proc = subprocess.CompletedProcess(["git", "merge-tree"], 1, fake_stdout, "")
        with mock.patch.object(sw, "_run_git", return_value=fake_proc):
            res = sw.probe_merge_tree(".", "main", "worker")
        self.assertFalse(res.clean)
        self.assertIn("a.py", res.conflict_files)
        self.assertIn("old.py", res.conflict_files)
        self.assertIn("x.py", res.conflict_files)
        self.assertIn("y.py", res.conflict_files)
        self.assertIn("dirpath", res.conflict_files)


class SuperAgentOrchestratorAndContractWave2Tests(unittest.TestCase):
    def test_resolve_route_anti_self_review_overrides_same_family_env_review(self) -> None:
        route = sc.resolve_route(
            "reviewer",
            loop_env={"REVIEW_MODEL": "vps/codex/gpt-6.3-astra"},
            maker_provider="magpie-codex",
            maker_model="vps/codex/gpt-6.3-astra",
        )
        self.assertNotEqual(sc._provider_family(route.provider), "codex")
        self.assertEqual(route.provider, "claude")

        route2 = sc.resolve_route(
            "reviewer",
            loop_env={"REVIEW_MODEL": "claude-opus-4-6"},
            maker_provider="",
            maker_model="claude-sonnet-4-6",
        )
        self.assertNotEqual(sc._provider_family(route2.provider), "claude")
        self.assertEqual(route2.provider, "magpie-codex")

    def test_anti_cheat_go_rust_swift_and_quoted_paths(self) -> None:
        diff_text = "\n".join(
            [
                'diff --git "a/pkg/my tests/foo_test.go" "b/pkg/my tests/foo_test.go"',
                "index 111..222 100644",
                '--- "a/pkg/my tests/foo_test.go"',
                '+++ "b/pkg/my tests/foo_test.go"',
                "-func TestAlpha(t *testing.T) {",
                "diff --git a/src/lib_test.rs b/src/lib_test.rs",
                "index 111..222 100644",
                "--- a/src/lib_test.rs",
                "+++ a/src/lib_test.rs",
                "-fn test_beta() {",
                "diff --git a/Tests/AppTests.swift b/Tests/AppTests.swift",
                "index 111..222 100644",
                "--- a/Tests/AppTests.swift",
                "+++ a/Tests/AppTests.swift",
                "-    func testGamma() {",
            ]
        )
        violations = sc.check_anti_cheat_diff(diff_text)
        self.assertEqual(len(violations), 3)
        self.assertTrue(any("pkg/my tests/foo_test.go" in v for v in violations))
        self.assertTrue(any("src/lib_test.rs" in v for v in violations))
        self.assertTrue(any("Tests/AppTests.swift" in v for v in violations))

    def test_merge_candidates_grouped_by_repo_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo1 = Path(tmp) / "repo1"
            repo2 = Path(tmp) / "repo2"
            _init_git_repo(repo1)
            _init_git_repo(repo2)
            db = Path(tmp) / "sa.db"

            def _dispatcher(spec: sc.TaskSpec, _prompt: str) -> str:
                wt = Path(spec.worktree_path)
                (wt / "README.md").write_text(f"updated by {spec.task_id}\n", encoding="utf-8")
                subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True)
                subprocess.run(["git", "commit", "-m", spec.task_id], cwd=str(wt), check=True, capture_output=True)
                return json.dumps(
                    {
                        "task_id": spec.task_id,
                        "status": "completed",
                        "summary": "done",
                        "changed_files": ["README.md"],
                        "evidence": ["ok"],
                    }
                )

            orch = so.SuperAgentOrchestrator(_dispatcher, db_path=db, worktree_root=Path(tmp) / "wts")
            n1 = so.TaskNode(
                spec=sc.TaskSpec(
                    task_id="r1",
                    title="Repo 1 task",
                    objective="Update repo1",
                    caller_thread_id="caller-1",
                    mode="write_isolated",
                    role="coder",
                    repo_path=str(repo1),
                    file_scope=("README.md",),
                )
            )
            n2 = so.TaskNode(
                spec=sc.TaskSpec(
                    task_id="r2",
                    title="Repo 2 task",
                    objective="Update repo2",
                    caller_thread_id="caller-1",
                    mode="write_isolated",
                    role="coder",
                    repo_path=str(repo2),
                    file_scope=("README.md",),
                )
            )

            seen_repos: list[str] = []
            orig_enqueue = sw.MergeQueue.enqueue_and_merge

            def _spy_enqueue(repo_path, target_branch, leases, **kwargs):
                seen_repos.append(str(Path(repo_path).resolve()))
                return orig_enqueue(repo_path, target_branch, leases, **kwargs)

            with mock.patch.object(sw.MergeQueue, "enqueue_and_merge", side_effect=_spy_enqueue):
                res = orch.run([n1, n2], repo_path=str(repo1), target_branch="main")

            self.assertEqual(res.status, "completed")
            self.assertEqual(set(seen_repos), {str(repo1.resolve()), str(repo2.resolve())})

    def test_orchestrator_passes_maker_model_to_resolve_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sa.db"

            def _dispatcher(spec: sc.TaskSpec, _prompt: str) -> str:
                return json.dumps(
                    {
                        "task_id": spec.task_id,
                        "status": "completed",
                        "summary": "ok",
                        "changed_files": [],
                        "evidence": ["ok"],
                    }
                )

            orch = so.SuperAgentOrchestrator(
                _dispatcher,
                db_path=db,
                loop_env={"REVIEW_MODEL": "vps/codex/gpt-6.3-astra"},
            )
            node = so.TaskNode(
                spec=sc.TaskSpec(
                    task_id="m1",
                    title="Maker task",
                    objective="Plan something",
                    caller_thread_id="caller-1",
                    mode="read_only",
                    role="coder",
                    provider="magpie-codex",
                    model="vps/codex/gpt-6.3-astra",
                )
            )
            res = orch.run([node], require_checker=True)
            self.assertEqual(res.status, "completed")
            self.assertIsNotNone(res.checker)
            self.assertEqual(res.checker.provider, "claude")

    def test_t3_mcp_dispatcher_raises_on_failed_with_nonempty_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "t3-acp-mcp.json"
            state.write_text(
                json.dumps(
                    {
                        "sessions": [
                            {
                                "thread_id": "caller-1",
                                "endpoint": "mock://mcp",
                                "authorization": "Bearer tok",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            disp = so.T3McpDispatcher(state_path=state)
            spec = sc.TaskSpec(
                task_id="t-fail",
                title="Fail test",
                objective="Fail",
                caller_thread_id="caller-1",
                mode="read_only",
                role="planner",
                timeout_sec=30,
            )

            class _FakeResp:
                def __init__(self, body: str, headers=None):
                    self._body = body.encode("utf-8")
                    self.headers = headers or {}

                def read(self):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            responses = [
                _FakeResp("{}", {"Mcp-Session-Id": "s1"}),
                _FakeResp(
                    json.dumps(
                        {
                            "result": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(
                                            {
                                                "taskId": "child-1",
                                                "status": "failed",
                                                "summary": "boom detail",
                                            }
                                        ),
                                    }
                                ]
                            }
                        }
                    )
                ),
            ]
            with mock.patch("urllib.request.urlopen", side_effect=responses):
                with self.assertRaises(so.OrchestrationError) as ctx:
                    disp(spec, "hello")
            self.assertIn("failed", str(ctx.exception))
            self.assertIn("boom detail", str(ctx.exception))

    def test_heartbeat_false_defers_on_scope_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            db = Path(tmp) / "sa.db"
            call_count = {"a": 0}

            def _dispatcher(spec: sc.TaskSpec, _prompt: str) -> str:
                call_count[spec.task_id] += 1
                if call_count[spec.task_id] == 1:
                    return json.dumps(
                        {
                            "task_id": spec.task_id,
                            "status": "failed",
                            "summary": "retry once",
                            "changed_files": [],
                            "evidence": [],
                        }
                    )
                return json.dumps(
                    {
                        "task_id": spec.task_id,
                        "status": "completed",
                        "summary": "ok",
                        "changed_files": [],
                        "evidence": ["ok"],
                    }
                )

            orch = so.SuperAgentOrchestrator(_dispatcher, db_path=db, worktree_root=Path(tmp) / "wts")
            node = so.TaskNode(
                spec=sc.TaskSpec(
                    task_id="a",
                    title="Retry hb test",
                    objective="Test heartbeat recovery",
                    caller_thread_id="caller-1",
                    mode="write_isolated",
                    role="coder",
                    repo_path=str(repo),
                    file_scope=("README.md",),
                ),
                max_retries=1,
            )

            orig_hb = orch.pool.heartbeat
            first_false = {"done": False}

            def _hb_once_false(tid: str, **kwargs):
                if call_count["a"] == 1 and not first_false["done"]:
                    first_false["done"] = True
                    return False
                return orig_hb(tid, **kwargs)

            with mock.patch.object(orch.pool, "heartbeat", side_effect=_hb_once_false):
                with mock.patch.object(
                    orch.pool.store,
                    "claim",
                    side_effect=[
                        ("README.md",),
                        sw.ScopeConflictError("a", [("README.md", "other", "README.md")]),
                    ],
                ):
                    with self.assertRaises(so.OrchestrationError) as ctx:
                        orch.run([node], repo_path=str(repo), target_branch="main")
            self.assertIn("scope conflicts", str(ctx.exception))


class SuperAgentMemGuardWave2Tests(unittest.TestCase):
    def test_memguard_restores_signal_handlers(self) -> None:
        prev_term = signal.getsignal(signal.SIGTERM)
        prev_int = signal.getsignal(signal.SIGINT)
        res = sm.run_with_memory_limit([sys.executable, "-c", "print('ok')"], max_memory_mb=1024)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(signal.getsignal(signal.SIGTERM), prev_term)
        self.assertEqual(signal.getsignal(signal.SIGINT), prev_int)

    def test_memguard_consecutive_sample_failures_fail_closed(self) -> None:
        def _bad_reader(_pgid: int) -> int:
            raise RuntimeError("ps failed")

        res = sm.run_with_memory_limit(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            max_memory_mb=1024,
            timeout_sec=10,
            poll_interval_sec=0.05,
            rss_reader=_bad_reader,
        )
        self.assertEqual(res.returncode, sm.OOM_EXIT_CODE)
        self.assertIn("consecutive RSS sampling failures", res.stderr)


class SuperAgentSlashWave2Tests(unittest.TestCase):
    def _discover(self):
        sm_map = {
            "find-bugs": Path("/tmp/skills/find-bugs/SKILL.md"),
            "code-simplifier": Path("/tmp/skills/code-simplifier/SKILL.md"),
        }
        return ([], sm_map)

    def test_slash_arrow_only_splits_leading_valid_stages(self) -> None:
        out = ss.compose_slash_message(
            "/superagent /find-bugs -> /code-simplifier fix a -> b",
            discover_fn=self._discover,
            caller_thread_id="caller-1",
        )
        self.assertIn("Wave 1:", out)
        self.assertIn("Wave 2:", out)
        self.assertNotIn("Wave 3:", out)
        self.assertIn("fix a -> b", out)

    def test_slash_case2_and_case3_bidirectional_passthrough(self) -> None:
        out_case2 = ss.compose_slash_message(
            '/goal --verify "pytest -q" /superagent +handoff deemac fix stuff',
            discover_fn=self._discover,
            caller_thread_id="caller-1",
        )
        self.assertTrue(out_case2.startswith('/handoff deemac /goal --verify "pytest -q" '))

        out_case3 = ss.compose_slash_message(
            '/handoff win-mac /superagent +goal --verify "pytest -q" fix stuff',
            discover_fn=self._discover,
            caller_thread_id="caller-1",
        )
        self.assertTrue(out_case3.startswith('/handoff win-mac /goal --verify "pytest -q" '))

    def test_slash_verify_escaped_double_quotes(self) -> None:
        out = ss.compose_slash_message(
            r'/superagent +goal --verify "echo \"hi\"" run check',
            discover_fn=self._discover,
            caller_thread_id="caller-1",
        )
        self.assertTrue(out.startswith("/goal --verify 'echo \"hi\"' "))


if __name__ == "__main__":
    unittest.main()
