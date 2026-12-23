"""Unit tests for /superagent slash command registration and command/skill composition."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp_goal  # noqa: E402
import acp_skills  # noqa: E402
from superagent_orchestrator import OrchestrationLedger, TaskRunRecord  # noqa: E402
import superagent_slash  # noqa: E402
from superagent_worktree import PathClaimStore  # noqa: E402


class SuperAgentSlashTests(unittest.TestCase):
    def _make_fake_discover(self, root: Path):
        skills_dir = root / "skills"
        for name in ("find-bugs", "apple-design", "code-simplifier"):
            d = skills_dir / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Skill {name}\n---\n# {name}\n", encoding="utf-8")
        return lambda: acp_skills.discover_skill_commands(skill_dirs=(skills_dir,))

    def test_superagent_registered_in_available_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmds, _ = self._make_fake_discover(Path(tmp))()
            names = [c["name"] for c in cmds]
            self.assertIn("superagent", names)
            self.assertIn("goal", names)
            self.assertIn("sync", names)
            self.assertIn("handoff", names)
            self.assertIn("find-bugs", names)

    def test_control_commands_help_list_status_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sa.db"
            self.assertEqual(superagent_slash.parse_superagent_control("/superagent"), ("help", ""))
            self.assertEqual(superagent_slash.parse_superagent_control("/superagent list 5"), ("list", "5"))
            self.assertEqual(superagent_slash.parse_superagent_control("/superagent status run-1"), ("status", "run-1"))
            self.assertEqual(superagent_slash.parse_superagent_control("/superagent claims"), ("claims", ""))
            self.assertIsNone(superagent_slash.parse_superagent_control("/superagent +find-bugs fix bugs"))

            help_txt = superagent_slash.handle_superagent_control("help", "", db_path=db)
            self.assertIn("-> ", help_txt)

            ledger = OrchestrationLedger(db)
            ledger.start_run("run-42", "mcp:parent", "/tmp/repo")
            ledger.record_task(
                "run-42",
                TaskRunRecord("t1", "completed", 1, "codex", "gpt-5.4", "write_isolated", 1.2, merged_commit="abcdef1234"),
            )
            ledger.finish_run("run-42", "completed", 1, "abcdef1234")

            list_txt = superagent_slash.handle_superagent_control("list", "5", db_path=db)
            self.assertIn("run-42", list_txt)
            stat_txt = superagent_slash.handle_superagent_control("status", "run-42", db_path=db)
            self.assertIn("codex/gpt-5.4", stat_txt)
            self.assertIn("abcdef12", stat_txt)

            PathClaimStore(db).claim("/tmp/repo", "t-lock", ["src/auth"])
            claims_txt = superagent_slash.handle_superagent_control("claims", "", db_path=db)
            self.assertIn("src/auth", claims_txt)

    def test_compose_superagent_with_skills_and_goal_both_directions(self):
        with tempfile.TemporaryDirectory() as tmp:
            discover = self._make_fake_discover(Path(tmp))

            # Direction 1: /superagent +goal --verify "..." +find-bugs +apple-design <obj>
            out1 = superagent_slash.compose_slash_message(
                '/superagent +goal --verify "pytest -q" --mode write_isolated --concurrency 3 --checker +find-bugs +apple-design 修复课堂页',
                discover_fn=discover,
                caller_thread_id="thread-parent-1",
            )
            self.assertTrue(out1.startswith('/goal --verify "pytest -q" '))
            gparsed = acp_goal.parse_goal_command(out1)
            self.assertIsNotNone(gparsed)
            self.assertEqual(gparsed[0], "set")
            self.assertIn("thread-parent-1", out1)
            self.assertIn("maxConcurrency=3", out1)
            self.assertIn("Independent Checker Gate: ENABLED", out1)
            self.assertIn("find-bugs/SKILL.md", out1)
            self.assertIn("apple-design/SKILL.md", out1)
            self.assertIn("修复课堂页", out1)

            # Direction 2: /goal --verify "..." /superagent +find-bugs <obj>
            out2 = superagent_slash.compose_slash_message(
                '/goal --verify "npm test" /superagent +find-bugs 排查状态机',
                discover_fn=discover,
                caller_thread_id="thread-parent-2",
            )
            self.assertTrue(out2.startswith('/goal --verify "npm test" '))
            self.assertIn("[SuperAgent Orchestration Mode]", out2)
            self.assertIn("find-bugs/SKILL.md", out2)
            self.assertIn("排查状态机", out2)

            # Direction 3: /goal --verify "..." /find-bugs +apple-design <obj> (goal + multi-skill)
            out3 = superagent_slash.compose_slash_message(
                '/goal --verify "npm test" /find-bugs +apple-design 优化动画',
                discover_fn=discover,
            )
            self.assertTrue(out3.startswith('/goal --verify "npm test" '))
            self.assertIn("[ACP Composed Skills]", out3)
            self.assertIn("find-bugs/SKILL.md", out3)
            self.assertIn("apple-design/SKILL.md", out3)

    def test_compose_pipeline_handoff_and_multi_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            discover = self._make_fake_discover(Path(tmp))

            # Pipeline `->`
            pipe = superagent_slash.compose_slash_message(
                "/superagent /find-bugs -> /code-simplifier -> --checker 审查并精简 bridge 模块",
                discover_fn=discover,
                caller_thread_id="thread-pipe",
            )
            self.assertIn("Wave 1: Skills: `/find-bugs`", pipe)
            self.assertIn("Wave 2: Skills: `/code-simplifier`", pipe)
            self.assertIn("Wave 3: Independent Read-Only Checker", pipe)
            self.assertIn("审查并精简 bridge 模块", pipe)

            # Handoff + SuperAgent
            ho = superagent_slash.compose_slash_message(
                "/superagent +handoff deemac +find-bugs 继续排查",
                discover_fn=discover,
                caller_thread_id="thread-ho",
            )
            self.assertTrue(ho.startswith("/handoff deemac [SuperAgent Orchestration Mode]"))
            self.assertIn("find-bugs/SKILL.md", ho)

            # Standalone multi-skill without /superagent
            ms = superagent_slash.compose_slash_message(
                "/find-bugs +apple-design 审查动效",
                discover_fn=discover,
            )
            self.assertIn("[ACP Composed Skills]", ms)
            self.assertIn("find-bugs/SKILL.md", ms)
            self.assertIn("apple-design/SKILL.md", ms)

            # Plain /sync untouched
            self.assertEqual(
                superagent_slash.compose_slash_message("/sync status", discover_fn=discover),
                "/sync status",
            )

    def test_default_hydrogen_worker_and_optional_astra_high_checker(self):
        with tempfile.TemporaryDirectory() as tmp:
            discover = self._make_fake_discover(Path(tmp))

            from superagent_contract import resolve_gemini_tier_model, resolve_route
            fast_slug, fast_label = resolve_gemini_tier_model("fast")
            deep_slug, deep_label = resolve_gemini_tier_model("deep")

            # 1. Without --model or --checker on win-mac/lamac: defaults to fast tier, no checker gate
            out_default = superagent_slash.compose_slash_message(
                "/superagent 批量扫描仓库文档",
                discover_fn=discover,
                caller_thread_id="thread-def",
                node="win-mac",
            )
            self.assertIn('"providerInstanceId": "gemini-desktop-bridge"', out_default)
            self.assertIn(f'"model": "{fast_slug}"', out_default)
            self.assertIn(fast_label, out_default)
            self.assertNotIn("Independent Checker Gate: ENABLED", out_default)
            self.assertNotIn("gpt-6.3-astra", out_default)

            # 1b. On or targeting deemac: defaults to deep tier (Neon)
            out_deemac = superagent_slash.compose_slash_message(
                "/superagent 批量扫描仓库文档",
                discover_fn=discover,
                caller_thread_id="thread-dee",
                node="deemac",
            )
            self.assertIn(f'"model": "{deep_slug}"', out_deemac)
            self.assertIn(deep_label, out_deemac)

            out_ho_deemac = superagent_slash.compose_slash_message(
                "/superagent +handoff deemac 审查核心模块",
                discover_fn=discover,
                caller_thread_id="thread-ho-dee",
                node="win-mac",
            )
            self.assertIn(f'"model": "{deep_slug}"', out_ho_deemac)
            self.assertIn(deep_label, out_ho_deemac)

            out_ho_prefix = superagent_slash.compose_slash_message(
                "/handoff deemac /superagent 审查核心模块",
                discover_fn=discover,
                caller_thread_id="thread-ho-pre",
                node="win-mac",
            )
            self.assertIn(f'"model": "{deep_slug}"', out_ho_prefix)
            self.assertIn(deep_label, out_ho_prefix)

            self.assertEqual(resolve_route("coder", node="deemac").model, deep_slug)
            self.assertEqual(resolve_route("planner", node="deemac").model, deep_slug)
            self.assertEqual(resolve_route("coder", node="win-mac").model, fast_slug)

            # 2. With --checker: enables GPT-6.3 Astra High independent reviewer
            out_chk = superagent_slash.compose_slash_message(
                "/superagent --checker 修复并发竞态",
                discover_fn=discover,
                caller_thread_id="thread-chk",
                node="win-mac",
            )
            self.assertIn(f'"model": "{fast_slug}"', out_chk)
            self.assertIn("Independent Checker Gate: ENABLED", out_chk)
            self.assertIn('"providerInstanceId": "magpie-codex"', out_chk)
            self.assertIn('"model": "vps/codex/gpt-6.3-astra"', out_chk)
            self.assertIn('"reasoningEffort": "high"', out_chk)

            # 3. With explicit --model: overrides default worker model cleanly
            out_override = superagent_slash.compose_slash_message(
                "/superagent --model gemini-4bb5948c97f86429 复杂重构",
                discover_fn=discover,
                caller_thread_id="thread-ovr",
            )
            self.assertIn("Worker Target Model Override: `gemini-4bb5948c97f86429`", out_override)
            self.assertNotIn("Default Worker Target:", out_override)

            # 4. Pipeline `-> --checker` also carries Astra High reviewer metadata
            out_pipe = superagent_slash.compose_slash_message(
                "/superagent /find-bugs -> --checker 审计状态机",
                discover_fn=discover,
                caller_thread_id="thread-pipe-chk",
            )
            self.assertIn('"model": "vps/codex/gpt-6.3-astra"', out_pipe)
            self.assertIn('"reasoningEffort": "high"', out_pipe)
            self.assertIn("Wave 2: Independent Read-Only Checker (`magpie-codex` / `vps/codex/gpt-6.3-astra` · `high`)", out_pipe)

            # 5. Help text documents both Hydrogen default and Astra High checker
            help_txt = superagent_slash.handle_superagent_control("help", "", db_path=Path(tmp) / "sa.db")
            self.assertIn(fast_label, help_txt)
            self.assertIn("GPT-6.3 Astra (high)", help_txt)
            self.assertIn("/superagent uiloop", help_txt)
            self.assertIn("/superagent bugloop", help_txt)
            self.assertIn("/superagent e2eloop", help_txt)

    def test_loop_preset_subcommands_uiloop_bugloop_e2eloop(self):
        with tempfile.TemporaryDirectory() as tmp:
            discover = self._make_fake_discover(Path(tmp))

            # 1. /superagent uiloop unified single loop + 4-layer checklist + visual acceptance goal
            ui_loop = superagent_slash.compose_slash_message(
                "/superagent uiloop 打磨课程市场卡片",
                discover_fn=discover,
                caller_thread_id="thread-ui-1",
            )
            self.assertTrue(
                ui_loop.startswith(
                    '/goal --verify "node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-preflight.mjs . --mode operate --with-skills && node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-gate.mjs ." '
                )
            )
            self.assertIn("maxConcurrency=3", ui_loop)
            self.assertIn("Isolation Mode: `write_isolated`", ui_loop)
            self.assertIn("Independent Checker Gate: ENABLED", ui_loop)
            self.assertIn("[Loop Preset Contract: uiloop]", ui_loop)
            self.assertIn("max_iterations=10", ui_loop)
            self.assertIn("uiloop-checklist.md", ui_loop)
            self.assertIn("每一个页面和每一个最小组件", ui_loop)
            self.assertIn("uiloop-gate.mjs", ui_loop)
            self.assertIsNotNone(acp_goal.parse_goal_command(ui_loop))
            self.assertIn("打磨课程市场卡片", ui_loop)

            # 2. /superagent uiloop supports --concurrency override without proto/prod split
            ui_override = superagent_slash.compose_slash_message(
                "/superagent uiloop --concurrency 2 审查全部页面和最小组件",
                discover_fn=discover,
                caller_thread_id="thread-ui-2",
            )
            self.assertIn("maxConcurrency=2", ui_override)
            self.assertIn("[Loop Preset Contract: uiloop]", ui_override)
            self.assertIn("审查全部页面和最小组件", ui_override)

            # 3. /superagent bugloop defaults to concurrency=3 + find-bugs skill, and auto-detects verify_cmd from cwd (never hardcoding qilaoshi template)
            bug = superagent_slash.compose_slash_message(
                "/superagent bugloop 修复课堂刷新后状态丢失",
                discover_fn=discover,
                caller_thread_id="thread-bug-1",
            )
            self.assertTrue(bug.startswith("/goal "))
            self.assertFalse(bug.startswith("/goal --verify "))
            self.assertIn("maxConcurrency=3", bug)
            self.assertIn("[Loop Preset Contract: bugloop]", bug)
            self.assertIn("find-bugs/SKILL.md", bug)
            self.assertIn("修复课堂刷新后状态丢失", bug)

            # 3b. bugloop auto-detects verify_cmd for a local Node + Go repo, frontend-only repo, and respects --no-verify / remote paths
            with tempfile.TemporaryDirectory() as repo_td:
                repo_root = Path(repo_td)
                node_go_repo = repo_root / "node_go_repo"
                (node_go_repo / "server" / "internal" / "app").mkdir(parents=True)
                (node_go_repo / "package.json").write_text('{"scripts":{"test":"vitest","typecheck":"tsc"}}', encoding="utf-8")
                (node_go_repo / "server" / "go.mod").write_text("module example.com/app\n", encoding="utf-8")
                bug_ng = superagent_slash.compose_slash_message(
                    "/superagent bugloop 修复课堂刷新后状态丢失",
                    discover_fn=discover,
                    caller_thread_id="thread-bug-ng",
                    cwd=str(node_go_repo),
                )
                self.assertTrue(
                    bug_ng.startswith(
                        '/goal --verify "npm run test && npm run typecheck && (cd server && go test ./internal/app/...)" '
                    )
                )

                fe_repo = repo_root / "fe_repo"
                (fe_repo / "frontend").mkdir(parents=True)
                (fe_repo / "frontend" / "package.json").write_text('{"scripts":{"test":"vitest","typecheck":"tsc"}}', encoding="utf-8")
                bug_fe = superagent_slash.compose_slash_message(
                    "/superagent bugloop 修复前端表单校验",
                    discover_fn=discover,
                    caller_thread_id="thread-bug-fe",
                    cwd=str(fe_repo),
                )
                self.assertTrue(
                    bug_fe.startswith('/goal --verify "(cd frontend && npm run test) && (cd frontend && npm run typecheck)" ')
                )

                bug_nov = superagent_slash.compose_slash_message(
                    "/superagent bugloop --no-verify 修复前端表单校验",
                    discover_fn=discover,
                    caller_thread_id="thread-bug-nov",
                    cwd=str(node_go_repo),
                )
                self.assertFalse(bug_nov.startswith("/goal --verify "))

                bug_off = superagent_slash.compose_slash_message(
                    "/superagent bugloop --verify off 修复前端表单校验",
                    discover_fn=discover,
                    caller_thread_id="thread-bug-off",
                    cwd=str(node_go_repo),
                )
                self.assertFalse(bug_off.startswith("/goal --verify "))

                bug_remote = superagent_slash.compose_slash_message(
                    "/superagent bugloop 修复 win-mac:/Users/layuncheng/Workspace/code/zhipilot 里的 bug",
                    discover_fn=discover,
                    caller_thread_id="thread-bug-remote",
                    cwd=str(node_go_repo),
                )
                self.assertFalse(bug_remote.startswith("/goal --verify "))

            # 4. /superagent e2eloop defaults to smoke + concurrency=3 + loop-e2e-gate.py; supports bare invocation & full
            e2e_bare = superagent_slash.compose_slash_message(
                "/superagent e2eloop",
                discover_fn=discover,
                caller_thread_id="thread-e2e-1",
            )
            self.assertTrue(
                e2e_bare.startswith(
                    '/goal --verify "npm run test && npm run typecheck && (cd server && go test ./internal/app/...) && QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py" '
                )
            )
            self.assertIn("maxConcurrency=3", e2e_bare)
            self.assertIn("[Loop Preset Contract: e2eloop:smoke]", e2e_bare)
            self.assertIn("scope: smoke", e2e_bare)

            e2e_full = superagent_slash.compose_slash_message(
                "/superagent e2eloop full +handoff deemac 发版前全量回归",
                discover_fn=discover,
                caller_thread_id="thread-e2e-2",
            )
            self.assertTrue(e2e_full.startswith('/handoff deemac /goal --verify "npm run test'))
            self.assertIn("[Loop Preset Contract: e2eloop:full]", e2e_full)
            self.assertIn("scope: full | 发版前全量回归", e2e_full)
            self.assertIn("maxConcurrency=3", e2e_full)


if __name__ == "__main__":
    unittest.main()
