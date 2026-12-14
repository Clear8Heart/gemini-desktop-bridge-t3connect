#!/usr/bin/env python3
"""Unit tests for /goal slash command, SQLite GoalStore, and ACP autonomous continuation loop."""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp  # noqa: E402
import acp_goal  # noqa: E402
import acp_skills  # noqa: E402
import server  # noqa: E402


class AcpGoalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.support = Path(self.tmp.name) / "support"
        self.support.mkdir(parents=True, exist_ok=True)
        self._orig_support = server.SUPPORT
        self._orig_daemon_sock = server.DAEMON_SOCK
        server.SUPPORT = self.support
        server.DAEMON_SOCK = self.support / "bridge.sock"
        server._INITIALIZED_DBS.clear()

    def tearDown(self):
        server.SUPPORT = self._orig_support
        server.DAEMON_SOCK = self._orig_daemon_sock
        server._INITIALIZED_DBS.clear()
        self.tmp.cleanup()

    def _seed_binding(self, binding_id="gemini-" + "b" * 24):
        item = {
            "binding_id": binding_id,
            "conversation_id": "sidebar.conversation.c_goal1",
            "title": "Goal 测试会话",
            "messages": [],
            "unreadable_rows": 0,
            "updated_at": time.time(),
        }
        with server.journal() as db:
            server.save_conversation(db, item)
        return binding_id

    def test_parse_goal_command_variants(self):
        self.assertEqual(acp_goal.parse_goal_command("/goal"), ("status", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal   "), ("status", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal status"), ("status", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal PAUSE"), ("pause", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal resume"), ("resume", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal clear"), ("clear", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal complete"), ("complete", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal done"), ("complete", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal max 25"), ("max", 25))
        self.assertEqual(
            acp_goal.parse_goal_command("/goal 修复所有单元测试并验证通过"),
            ("set", "修复所有单元测试并验证通过"),
        )
        # "stop ..." must be treated as an objective, not a control command
        self.assertEqual(
            acp_goal.parse_goal_command("/goal stop the flaky server and fix tests"),
            ("set", "stop the flaky server and fix tests"),
        )
        # Non-matching slash commands
        self.assertIsNone(acp_goal.parse_goal_command("/goals"))
        self.assertIsNone(acp_goal.parse_goal_command("/goal-helper test"))
        self.assertIsNone(acp_goal.parse_goal_command("hello /goal"))

        self.assertEqual(acp_goal.parse_goal_command("/goal max 5000"), ("max", 5000))
        with self.assertRaises(ValueError):
            acp_goal.parse_goal_command("/goal max 0")
        with self.assertRaises(ValueError):
            acp_goal.parse_goal_command("/goal max 5001")
        with self.assertRaises(ValueError):
            acp_goal.parse_goal_command("/goal " + "x" * (acp_goal.MAX_OBJECTIVE_CHARS + 1))

    def test_discover_skill_commands_exposes_goal_and_skips_duplicate_skill(self):
        skills_root = Path(self.tmp.name) / "skills"
        (skills_root / "goal").mkdir(parents=True)
        (skills_root / "goal" / "SKILL.md").write_text(
            "---\nname: goal\ndescription: duplicate\n---\n", encoding="utf-8"
        )
        (skills_root / "my-skill").mkdir(parents=True)
        (skills_root / "my-skill" / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: Custom skill\n---\n", encoding="utf-8"
        )
        commands, skill_map = acp_skills.discover_skill_commands(skill_dirs=(skills_root,))
        names = [c["name"] for c in commands]
        self.assertEqual(names[:2], ["sync", "goal"])
        self.assertIn("my-skill", names)
        self.assertEqual(names.count("goal"), 1)
        self.assertNotIn("goal", skill_map)
        self.assertEqual(acp_skills.expand_skill_slash_command("/goal do X"), "/goal do X")

    def test_evaluate_and_strip_goal_status_tags(self):
        self.assertEqual(
            acp_goal.evaluate_turn_reply("已完成第 1 步。\n\n[GOAL_STATUS: CONTINUE]"),
            ("continue", ""),
        )
        self.assertEqual(
            acp_goal.evaluate_turn_reply("所有测试通过。\n[GOAL_STATUS: COMPLETE]"),
            ("complete", ""),
        )
        self.assertEqual(
            acp_goal.evaluate_turn_reply("缺少生产 API Key。\n[GOAL_STATUS: BLOCKED: 缺少生产 API Key]"),
            ("blocked", "缺少生产 API Key"),
        )
        self.assertEqual(acp_goal.evaluate_turn_reply("普通回复没有标记"), ("unmarked", ""))
        self.assertEqual(
            acp_goal.strip_goal_status_tag("已完成第 1 步。\n\n[GOAL_STATUS: CONTINUE]"),
            "已完成第 1 步。",
        )

    def test_goal_store_lifecycle_and_scope_migration(self):
        store = acp_goal.GoalStore(self.support)
        default_goal = store.set_goal("gemini-t3-default", "默认轮次检查")
        self.assertEqual(default_goal["max_turns"], 5000)
        store.clear(["gemini-t3-default"])

        g = store.set_goal("gemini-t3-pending", "跑通全量测试", max_turns=3)
        self.assertEqual(g["status"], "active")
        self.assertEqual(g["iterations"], 0)
        self.assertEqual(g["max_turns"], 3)

        binding = "gemini-" + "c" * 24
        migrated = store.bind_scope(["gemini-t3-pending"], binding)
        self.assertIsNotNone(migrated)
        self.assertEqual(migrated["scope"], binding)
        self.assertIsNone(store.get(["gemini-t3-pending"]))
        self.assertEqual(store.get([binding])["objective"], "跑通全量测试")

        store.record_turn([binding], elapsed_delta=1.5, reply_text="Step 1")
        store.record_turn([binding], elapsed_delta=2.0, reply_text="Step 2")
        g3 = store.record_turn([binding], elapsed_delta=1.0, reply_text="Step 3")
        self.assertEqual(g3["iterations"], 3)
        self.assertGreaterEqual(g3["elapsed_seconds"], 4.5)

        resumed = store.update_status([binding], "active", reset_limit=True)
        self.assertGreater(resumed["max_turns"], 3)
        self.assertTrue(store.clear([binding]))
        self.assertIsNone(store.get([binding]))

    def test_prompt_goal_multi_turn_continue_until_complete(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        submitted_messages = []
        replies = [
            "第 1 步完成：已定位问题。\n[GOAL_STATUS: CONTINUE]",
            "第 2 步完成：已修改代码。\n[GOAL_STATUS: CONTINUE]",
            "第 3 步完成：所有测试通过。\n[GOAL_STATUS: COMPLETE]",
        ]

        def fake_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            submitted_messages.append((message, goal_mode))
            raw = replies.pop(0)
            agent.text(session, "assistant", acp_goal.strip_goal_status_tag(raw) if goal_mode else raw)
            return ("completed", cur_binding or binding, raw)

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=fake_turn):
            agent.prompt("req-1", binding, [{"type": "text", "text": "/goal 修复测试并全部通过"}], threading.Event())

        self.assertEqual(len(submitted_messages), 3)
        self.assertIn("<objective>", submitted_messages[0][0])
        self.assertTrue(all(gm for _, gm in submitted_messages))
        self.assertIn("Goal Mode Continuation", submitted_messages[1][0])

        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["status"], "completed")
        self.assertEqual(goal["iterations"], 3)

        assistant_texts = [
            f["params"]["update"]["content"]["text"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        joined = "\n".join(assistant_texts)
        self.assertNotIn("[GOAL_STATUS:", joined)
        self.assertIn("Goal 已达成", joined)
        self.assertEqual(frames[-1]["result"], {"stopReason": "end_turn"})

    def test_prompt_goal_blocked_and_resume(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)

        def blocked_turn(*args, **kwargs):
            return ("completed", binding, "需要确认生产域名。\n[GOAL_STATUS: BLOCKED: 需要确认生产域名]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=blocked_turn):
            agent.prompt("req-b1", binding, [{"type": "text", "text": "/goal 部署服务"}], threading.Event())

        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["status"], "blocked")
        self.assertEqual(goal["last_reason"], "需要确认生产域名")

        def resume_turn(*args, **kwargs):
            return ("completed", binding, "已部署并验收通过。\n[GOAL_STATUS: COMPLETE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=resume_turn):
            agent.prompt("req-b2", binding, [{"type": "text", "text": "/goal resume"}], threading.Event())

        goal_after = agent.goal_store.get([binding])
        self.assertEqual(goal_after["status"], "completed")
        self.assertEqual(goal_after["iterations"], 2)

    def test_prompt_goal_stagnation_and_max_turns_guards(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)

        # Stagnation guard: same reply repeated 3 times -> pauses after streak reaches 2
        call_count = {"n": 0}

        def stagnant_turn(*args, **kwargs):
            call_count["n"] += 1
            return ("completed", binding, "正在检查中，暂无变化。\n[GOAL_STATUS: CONTINUE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=stagnant_turn):
            agent.prompt("req-s1", binding, [{"type": "text", "text": "/goal 检查死循环保护"}], threading.Event())

        self.assertEqual(call_count["n"], 3)
        self.assertEqual(agent.goal_store.get([binding])["status"], "paused")

        # Max turns guard
        agent.prompt("req-m0", binding, [{"type": "text", "text": "/goal max 2"}], threading.Event())
        self.assertEqual(agent.goal_store.get([binding])["max_turns"], 2)

        turn_idx = {"n": 0}

        def distinct_turn(*args, **kwargs):
            turn_idx["n"] += 1
            return ("completed", binding, f"进展 #{turn_idx['n']}\n[GOAL_STATUS: CONTINUE]")

        agent.goal_store.set_goal(binding, "有限轮次测试", max_turns=2)
        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=distinct_turn):
            agent.prompt("req-m1", binding, [{"type": "text", "text": "/goal resume"}], threading.Event())

        self.assertEqual(turn_idx["n"], 2)
        self.assertEqual(agent.goal_store.get([binding])["status"], "paused")

    def test_prompt_goal_cancel_pauses_goal(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)

        def cancelled_turn(*args, **kwargs):
            return ("cancelled", binding, None)

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=cancelled_turn):
            agent.prompt("req-c1", binding, [{"type": "text", "text": "/goal 长时间任务"}], threading.Event())

        self.assertEqual(agent.goal_store.get([binding])["status"], "paused")
        self.assertEqual(frames[-1]["result"], {"stopReason": "cancelled"})

    def test_control_subcommands_do_not_submit_turns(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.object(agent, "_execute_prompt_turn") as turn_mock:
            agent.prompt("r1", binding, [{"type": "text", "text": "/goal"}], threading.Event())
            agent.goal_store.set_goal(binding, "重构模块", max_turns=5)
            agent.prompt("r2", binding, [{"type": "text", "text": "/goal status"}], threading.Event())
            agent.prompt("r3", binding, [{"type": "text", "text": "/goal pause"}], threading.Event())
            self.assertEqual(agent.goal_store.get([binding])["status"], "paused")
            agent.prompt("r4", binding, [{"type": "text", "text": "/goal complete"}], threading.Event())
            self.assertEqual(agent.goal_store.get([binding])["status"], "completed")
            agent.prompt("r5", binding, [{"type": "text", "text": "/goal clear"}], threading.Event())
            self.assertIsNone(agent.goal_store.get([binding]))
        turn_mock.assert_not_called()

    def test_normal_steering_message_injects_active_goal_reminder(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        agent.goal_store.set_goal(binding, "修复登录 Bug", max_turns=5)
        captured = []

        def single_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            captured.append(message)
            return ("completed", cur_binding, "好的，我先优先修 OAuth 回调。\n[GOAL_STATUS: CONTINUE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=single_turn):
            agent.prompt("r-steer", binding, [{"type": "text", "text": "先看 OAuth 回调"}], threading.Event())

        # Steering message runs exactly 1 turn (does not hijack into auto-loop) and includes <active_goal>
        self.assertEqual(len(captured), 1)
        self.assertIn("<active_goal", captured[0])
        self.assertIn("修复登录 Bug", captured[0])
        self.assertIn("先看 OAuth 回调", captured[0])
        self.assertEqual(agent.goal_store.get([binding])["iterations"], 1)

    def test_goal_with_attachments_strips_objective_and_keeps_turn1_context(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        captured = []

        def fake_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            captured.append((parts, message))
            return ("completed", cur_binding, "已分析截图并修复。\n[GOAL_STATUS: COMPLETE]")

        t3_msg = (
            "/goal 修复截图里的登录弹窗错位\n"
            "[Attached image: /tmp/login.png]\n"
            "<t3_context version=\"1\"><context kind=\"image\" id=\"img-1\">name: login.png</context></t3_context>"
        )
        parts = [
            {"type": "text", "text": t3_msg},
            {"type": "resource_link", "uri": "file:///tmp/login.png", "name": "login.png"},
        ]
        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=fake_turn):
            agent.prompt("req-att", binding, parts, threading.Event())

        self.assertEqual(len(captured), 1)
        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["objective"], "修复截图里的登录弹窗错位")
        self.assertNotIn("<t3_context", goal["objective"])
        self.assertIn("<t3_context", captured[0][1])
        self.assertEqual(len(captured[0][0]), 2)

    def test_unmarked_reply_nudges_once_then_auto_pauses(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        prompts = []

        def unmarked_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            prompts.append(message)
            return ("completed", cur_binding, f"我做了一些修改（第 {len(prompts)} 次），但忘记加标记。")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=unmarked_turn):
            agent.prompt("req-unmarked", binding, [{"type": "text", "text": "/goal 清理死代码"}], threading.Event())

        self.assertEqual(len(prompts), acp_goal.UNMARKED_RETRY_LIMIT)
        self.assertIn("[GOAL_STATUS:", prompts[1])
        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["status"], "paused")
        self.assertEqual(goal["unmarked_streak"], acp_goal.UNMARKED_RETRY_LIMIT)

    def test_fuzzy_stagnation_and_compact_continuation_prompt(self):
        # Fuzzy stagnation: near-identical text differing only in timestamps/turn counters
        store = acp_goal.GoalStore(support_dir=self.support)
        store.set_goal("scope-fuzzy", "排查网络抖动问题", max_turns=20)
        g1 = store.record_turn(["scope-fuzzy"], elapsed_delta=1.0, reply_text="2026-12-14 10:00:01 第 1 轮：正在等待服务响应，暂无新增日志。")
        self.assertEqual(g1["stagnant_streak"], 0)
        g2 = store.record_turn(["scope-fuzzy"], elapsed_delta=1.0, reply_text="2026-12-14 10:01:02 第 2 轮：正在等待服务响应，暂无新增日志。")
        self.assertEqual(g2["stagnant_streak"], 1)
        g3 = store.record_turn(["scope-fuzzy"], elapsed_delta=1.0, reply_text="2026-12-14 10:02:03 第 3 轮：正在等待服务响应，暂无新增日志。")
        self.assertEqual(g3["stagnant_streak"], 2)

        # Compact continuation prompt on intermediate turns vs full on turn <= 2 / resume / multiple of 10
        long_obj = "重构整个后端架构并完成端到端回归测试。" * 25
        g_long = store.set_goal("scope-compact", long_obj, max_turns=50)
        g_long["iterations"] = 3
        compact_prompt = acp_goal.build_continuation_prompt(g_long, is_resume=False)
        resume_prompt = acp_goal.build_continuation_prompt(g_long, is_resume=True)
        self.assertIn("…", compact_prompt)
        self.assertNotIn(long_obj, compact_prompt)
        self.assertLess(len(compact_prompt), len(resume_prompt))
        self.assertIn(long_obj, resume_prompt)

        g_long["iterations"] = 9
        tenth_prompt = acp_goal.build_continuation_prompt(g_long, is_resume=False)
        self.assertIn(long_obj, tenth_prompt)

    def test_restart_notice_auto_resumes_active_goal_and_load_notifies(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        agent.goal_store.set_goal(binding, "跑完长耗时数据迁移", max_turns=50)
        agent.goal_store.record_turn([binding], elapsed_delta=5.0, reply_text="完成第 1 批")

        # reconcile_on_load emits an interrupted Goal thought chunk
        agent.reconcile_on_load(binding, binding, replayed=False)
        thoughts = [
            f["params"]["update"]["content"]["text"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "agent_thought_chunk"
        ]
        self.assertTrue(any("检测到未完成的 Goal" in t for t in thoughts))

        # RESTART_NOTICE auto-resumes goal_drive without raising even when no T3 task exists
        turns = {"n": 0}

        def resume_after_restart(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            turns["n"] += 1
            if turns["n"] == 1:
                return ("completed", cur_binding, "完成第 2 批。\n[GOAL_STATUS: CONTINUE]")
            return ("completed", cur_binding, "全部迁移完成。\n[GOAL_STATUS: COMPLETE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=resume_after_restart):
            agent.prompt(
                "req-restart",
                binding,
                [{"type": "text", "text": acp.RESTART_NOTICE + " after server restart."}],
                threading.Event(),
            )

        self.assertEqual(turns["n"], 2)
        self.assertEqual(agent.goal_store.get([binding])["status"], "completed")

    def test_export_and_import_goals_merge_and_pool_disconnect_resume(self):
        import acp_pool

        dir_a = self.support / "node-a"
        dir_b = self.support / "node-b"
        store_a = acp_goal.GoalStore(support_dir=dir_a)
        store_b = acp_goal.GoalStore(support_dir=dir_b)

        store_a.set_goal("gemini-aaaaaaaaaaaaaaaaaaaaaaaa", "跨机同步目标", max_turns=5000)
        store_a.record_turn(["gemini-aaaaaaaaaaaaaaaaaaaaaaaa"], elapsed_delta=2.0, reply_text="步 1")
        exported = acp.export_goals(scope="gemini-aaaaaaaaaaaaaaaaaaaaaaaa", support_dir=dir_a)
        self.assertEqual(len(exported["goals"]), 1)

        res1 = acp.import_goals(exported, support_dir=dir_b)
        self.assertEqual(res1["imported"], 1)
        synced = store_b.get(["gemini-aaaaaaaaaaaaaaaaaaaaaaaa"])
        self.assertEqual(synced["objective"], "跨机同步目标")
        self.assertEqual(synced["iterations"], 1)

        # Older record does not overwrite newer record
        res2 = acp.import_goals(exported, support_dir=dir_b)
        self.assertEqual(res2["skipped"], 1)

        # Pool disconnect auto-resume triggers for is_goal prompts up to MAX_GOAL_DISCONNECT_RETRIES
        cfg = acp_pool.PoolConfig(
            nodes=[acp_pool.NodeConfig(id="win-mac", hosts=["local"], is_local=True)],
            state_db=self.support / "pool-state.sqlite3",
        )
        router = acp_pool.ACPPoolRouter(cfg)
        router.inflight_prompts["req-g1"] = ("win-mac", "gemini-aaaaaaaaaaaaaaaaaaaaaaaa", "gemini-aaaaaaaaaaaaaaaaaaaaaaaa")
        router.inflight_goal_meta["req-g1"] = {
            "session_id": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
            "node_id": "win-mac",
            "binding_id": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
            "is_goal": True,
            "retries": 0,
        }
        resumed = []
        errors = []
        with (
            mock.patch.object(router, "_auto_resume_goal_after_disconnect", side_effect=lambda *a: resumed.append(a)),
            mock.patch.object(acp_pool, "_send_error", side_effect=lambda *a: errors.append(a)),
        ):
            router._on_worker_exit("win-mac", mock.MagicMock(), orphaned_ids=["req-g1"])
            # Wait briefly for daemon thread
            import time as _time
            _time.sleep(0.05)

        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0][0], "req-g1")
        self.assertEqual(errors, [])

    def test_evaluate_turn_reply_parses_markdown_escaped_status_tags(self):
        reply_blocked = "当前缺少本地访问权限。\n\n\\[GOAL\\_STATUS: BLOCKED: 缺少 t3\\_thread\\_read 权限\\]"
        self.assertEqual(
            acp_goal.evaluate_turn_reply(reply_blocked),
            ("blocked", "缺少 t3_thread_read 权限"),
        )
        self.assertEqual(acp_goal.strip_goal_status_tag(reply_blocked), "当前缺少本地访问权限。")

        reply_done = "全部任务完成。\n`\\[GOAL\\_STATUS: COMPLETE\\]`"
        self.assertEqual(acp_goal.evaluate_turn_reply(reply_done), ("complete", ""))
        self.assertEqual(acp_goal.strip_goal_status_tag(reply_done), "全部任务完成。")

        reply_inline = "本轮进展正常，\\[GOAL\\_STATUS: CONTINUE: 下轮继续核验\\]"
        self.assertEqual(
            acp_goal.evaluate_turn_reply(reply_inline),
            ("continue", "下轮继续核验"),
        )


if __name__ == "__main__":
    unittest.main()
