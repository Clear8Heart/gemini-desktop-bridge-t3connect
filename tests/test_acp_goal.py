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
        self.assertEqual(acp_goal.parse_goal_command("/goal list"), ("list", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal PAUSE"), ("pause", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal resume"), ("resume", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal resume 环境已恢复"), ("resume", "环境已恢复"))
        self.assertEqual(acp_goal.parse_goal_command("/goal steer 先修 win-mac"), ("steer", "先修 win-mac"))
        with self.assertRaises(ValueError):
            acp_goal.parse_goal_command("/goal steer")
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
        self.assertEqual(default_goal["max_turns"], acp_goal.DEFAULT_MAX_TURNS)
        self.assertEqual(acp_goal.DEFAULT_MAX_TURNS, 500)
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
        # Inline status tag is also stripped cleanly (P2-6)
        self.assertEqual(
            acp_goal.strip_goal_status_tag(reply_inline),
            "本轮进展正常，",
        )
        self.assertEqual(
            acp_goal.strip_goal_status_tag("已确认完成 [GOAL_STATUS: COMPLETE]"),
            "已确认完成",
        )

    def test_goal_steer_and_resume_with_note_keep_autonomous_loop(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        agent.goal_store.set_goal(binding, "完善投递工作台", max_turns=10)
        submitted = []

        def steer_turns(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            submitted.append((message, goal_mode))
            if len(submitted) == 1:
                return ("completed", cur_binding, "已按纠偏优先修 OAuth。\n[GOAL_STATUS: CONTINUE]")
            return ("completed", cur_binding, "所有链路验收通过。\n[GOAL_STATUS: COMPLETE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=steer_turns):
            agent.prompt("req-st1", binding, [{"type": "text", "text": "/goal steer 先修 OAuth 回调"}], threading.Event())

        self.assertEqual(len(submitted), 2)
        self.assertIn("先修 OAuth 回调", submitted[0][0])
        self.assertTrue(all(gm for _, gm in submitted))
        self.assertEqual(agent.goal_store.get([binding])["status"], "completed")

        # Pause then /goal resume <note>
        agent.goal_store.set_goal(binding, "部署三机", max_turns=10)
        agent.goal_store.update_status([binding], "paused")
        resumed_msgs = []

        def resume_note_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            resumed_msgs.append(message)
            return ("completed", cur_binding, "三机部署完成。\n[GOAL_STATUS: COMPLETE]")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=resume_note_turn):
            agent.prompt("req-rn1", binding, [{"type": "text", "text": "/goal resume 网络已恢复"}], threading.Event())

        self.assertEqual(len(resumed_msgs), 1)
        self.assertIn("网络已恢复", resumed_msgs[0])
        self.assertEqual(agent.goal_store.get([binding])["status"], "completed")

    def test_goal_turn_exception_retries_once_and_pauses_cleanly_on_fatal(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        attempts = {"n": 0}

        def flaky_then_ok(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("bridge socket connection reset by peer")
            return ("completed", cur_binding or binding, "重试后完成。\n[GOAL_STATUS: COMPLETE]")

        with (
            mock.patch.object(agent, "_execute_prompt_turn", side_effect=flaky_then_ok),
            mock.patch.object(acp.time, "sleep", return_value=None),
        ):
            agent.prompt("req-retry", binding, [{"type": "text", "text": "/goal 验证瞬时重试"}], threading.Event())

        self.assertEqual(attempts["n"], 2)
        self.assertEqual(agent.goal_store.get([binding])["status"], "completed")

        # Non-retryable error pauses cleanly with last_reason instead of leaving Goal active
        frames.clear()
        agent.goal_store.set_goal(binding, "验证致命异常暂停", max_turns=5)

        def fatal_turn(*args, **kwargs):
            raise ValueError("invalid payload schema")

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=fatal_turn):
            agent.prompt("req-fatal", binding, [{"type": "text", "text": "/goal resume"}], threading.Event())

        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["status"], "paused")
        self.assertIn("invalid payload schema", goal["last_reason"])
        self.assertEqual(frames[-1]["result"], {"stopReason": "end_turn"})

    def test_transient_tool_disconnect_retries_without_false_stagnation(self):
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        prompts = []
        replies = [
            "执行命令失败：REMOTE_TOOL_DEVICE_UNREACHABLE，终端暂不可达。",
            "执行命令仍失败：REMOTE_TOOL_DEVICE_UNREACHABLE，终端暂不可达。",
            "终端已恢复，全部验证通过。\n[GOAL_STATUS: COMPLETE]",
        ]

        def tool_flaky_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            prompts.append(message)
            return ("completed", cur_binding or binding, replies.pop(0))

        with (
            mock.patch.object(agent, "_execute_prompt_turn", side_effect=tool_flaky_turn),
            mock.patch.object(acp.time, "sleep", return_value=None),
        ):
            agent.prompt("req-tool", binding, [{"type": "text", "text": "/goal 跑完远程检查"}], threading.Event())

        self.assertEqual(len(prompts), 3)
        self.assertIn("transient tool/device connection error", prompts[1].lower())
        self.assertIn("transient tool/device connection error", prompts[2].lower())
        goal = agent.goal_store.get([binding])
        self.assertEqual(goal["status"], "completed")
        self.assertEqual(goal["stagnant_streak"], 0)
        self.assertEqual(goal["unmarked_streak"], 0)

    def test_goal_list_and_doctor_check_goals(self):
        import doctor

        store = acp_goal.GoalStore(self.support)
        store.set_goal("gemini-111111111111111111111111", "未完成目标 A", max_turns=20)
        store.set_goal("gemini-222222222222222222222222", "暂停目标 B", max_turns=20)
        store.update_status(["gemini-222222222222222222222222"], "paused", reason="等待网络")

        goals = store.list_goals()
        self.assertEqual(len(goals), 2)
        formatted = acp_goal.format_goal_list(goals)
        self.assertIn("未完成目标 A", formatted)
        self.assertIn("暂停目标 B", formatted)

        doc_goals = doctor.check_goals(support_dir=self.support)
        self.assertEqual(doc_goals["total"], 2)
        self.assertEqual(doc_goals["active"], 1)
        self.assertEqual(doc_goals["paused"], 1)

        # /goal list control command does not invoke _execute_prompt_turn
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        with mock.patch.object(agent, "_execute_prompt_turn") as turn_mock:
            agent.prompt("req-list", binding, [{"type": "text", "text": "/goal list"}], threading.Event())
        turn_mock.assert_not_called()
        texts = [
            f["params"]["update"]["content"]["text"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertTrue(any("未完成目标 A" in t for t in texts))

    def test_pool_goal_thought_strict_matching_and_mid_goal_sync(self):
        import acp_pool

        self.assertTrue(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": "/goal steer 先修 A"}]}))
        self.assertTrue(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": "/goal resume 继续"}]}))
        self.assertFalse(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": "/goal list"}]}))

        cfg = acp_pool.PoolConfig(
            nodes=[acp_pool.NodeConfig(id="win-mac", hosts=["local"], is_local=True)],
            state_db=self.support / "pool-strict.sqlite3",
        )
        router = acp_pool.ACPPoolRouter(cfg)
        router.inflight_prompts["req-p1"] = ("win-mac", "gemini-aaaaaaaaaaaaaaaaaaaaaaaa", "gemini-aaaaaaaaaaaaaaaaaaaaaaaa")
        router.inflight_goal_meta["req-p1"] = {
            "session_id": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
            "node_id": "win-mac",
            "binding_id": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
            "is_goal": False,
            "retries": 0,
        }

        sync_calls = []
        with (
            mock.patch.object(acp_pool, "_send_json", return_value=None),
            mock.patch.object(router, "_post_prompt_sync", side_effect=lambda *a: sync_calls.append(a)),
        ):
            # Non-goal thought merely mentioning "/goal" must NOT flip is_goal
            router._handle_worker_message("win-mac", {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "用户提到了 /goal 命令，但这是普通问答。"},
                    },
                },
            })
            self.assertFalse(router.inflight_goal_meta["req-p1"]["is_goal"])

            # Structured Goal thought prefix flips is_goal and triggers mid-Goal sync
            router._handle_worker_message("win-mac", {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "gemini-aaaaaaaaaaaaaaaaaaaaaaaa",
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "🎯 Goal 第 1/20 轮完成，自动继续第 2 轮…"},
                    },
                },
            })
            import time as _time
            _time.sleep(0.05)
            self.assertTrue(router.inflight_goal_meta["req-p1"]["is_goal"])
            self.assertEqual(len(sync_calls), 1)
            self.assertEqual(sync_calls[0], ("win-mac", "gemini-aaaaaaaaaaaaaaaaaaaaaaaa"))

    def test_goal_live_badge_turn1_header_and_acp_plan_updates(self):
        self.assertEqual(acp_goal.format_goal_turn_badge(1, 20, 0.0), "[Goal 第 1/20 轮]")
        self.assertIn("2m 5s", acp_goal.format_goal_turn_badge(3, 20, 125.0))
        self.assertTrue(
            acp_goal.format_goal_turn_header(1, 20, 0.0, first_in_request=True).startswith("**🎯 Goal 第 1/20 轮**")
        )
        self.assertIn("累计耗时", acp_goal.format_goal_turn_header(2, 20, 75.0, first_in_request=False))

        emitted = []
        stages = []
        tracker = acp.LiveProgressTracker(
            "acp-live-1",
            emitted.append,
            title_prefix="[Goal 第 2/20 轮 · 01m10s]",
            on_stage=stages.append,
        )
        t1 = tracker.consume({"stage": "thinking"})
        t2 = tracker.consume({"stage": "thinking", "tool": "task", "tool_phase": "running", "tool_detail": "sh.exec", "tool_seq": 1})
        t3 = tracker.consume({"stage": "responding", "bytes": 4096})
        self.assertEqual(t1, "[Goal 第 2/20 轮 · 01m10s] Gemini is thinking...")
        self.assertEqual(t2, "[Goal 第 2/20 轮 · 01m10s] Gemini running task (sh.exec)")
        self.assertEqual(t3, "[Goal 第 2/20 轮 · 01m10s] Gemini is writing response (4.0 KB)")
        self.assertGreaterEqual(len(stages), 3)
        self.assertEqual(stages[0], "思考中")

        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        seen_prefixes = []
        seen_badges = []
        replies = [
            "第 1 轮已定位根因。\n[GOAL_STATUS: CONTINUE]",
            "第 2 轮已修复并验证。\n[GOAL_STATUS: COMPLETE]",
        ]

        def fake_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, *, goal_mode=False):
            seen_prefixes.append(agent._pending_goal_turn_prefix.get(session, ""))
            seen_badges.append((agent._active_goal_turn_meta.get(session) or {}).get("badge", ""))
            prefix = agent._pending_goal_turn_prefix.pop(session, "") if goal_mode else ""
            raw = replies.pop(0)
            agent.text(session, "assistant", prefix + (acp_goal.strip_goal_status_tag(raw) if goal_mode else raw))
            return ("completed", cur_binding or binding, raw)

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=fake_turn):
            agent.prompt("req-plan", binding, [{"type": "text", "text": "/goal 补齐实时进度"}], threading.Event())

        self.assertEqual(len(seen_prefixes), 2)
        self.assertIn("Goal 第 1/500 轮", seen_prefixes[0])
        self.assertIn("Goal 第 2/500 轮", seen_prefixes[1])
        self.assertTrue(seen_badges[0].startswith("[Goal 第 1/500 轮"))
        self.assertTrue(seen_badges[1].startswith("[Goal 第 2/500 轮"))

        plan_updates = [
            f["params"]["update"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "plan"
        ]
        self.assertGreaterEqual(len(plan_updates), 3)
        self.assertEqual(plan_updates[0]["entries"][0]["status"], "in_progress")
        self.assertEqual(plan_updates[-1]["entries"][0]["status"], "completed")
        self.assertIn("2/500", plan_updates[-1]["entries"][1]["content"])

    def test_remote_tool_timeout_transient_retry_and_pool_t3_unwrap_and_preamble(self):
        import acp_context
        import acp_pool
        import os
        import policy_shim

        self.assertTrue(
            acp_goal.is_transient_tool_disconnect_reply(
                "现在 terminal-7f4e91 的 task 工具连本地 echo ok 也触发了 1m 超时（REMOTE_TOOL_TIMEOUT）。"
            )
        )
        self.assertTrue(
            acp_goal.is_transient_tool_disconnect_reply("调用 terminal-a1b2c3 断连了，请稍后重试")
        )

        # T3-wrapped /goal prompt must be recognized by acp_pool._is_goal_prompt_request
        wrapped = (
            "<t3_code_instructions>\n## T3 Code interaction mode: Default\n</t3_code_instructions>\n\n"
            "<user_request>\n/goal 修复投递工作台链路\n</user_request>"
            "<runtime_info>In case you're asked: you are running in T3 Code</runtime_info>"
        )
        self.assertTrue(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": wrapped}]}))
        wrapped_resume = (
            "<t3_code_instructions>\n## Mode\n</t3_code_instructions>\n"
            "<user_request>\n/goal resume 继续修\n</user_request>"
        )
        self.assertTrue(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": wrapped_resume}]}))
        wrapped_status = (
            "<t3_code_instructions>\n## Mode\n</t3_code_instructions>\n"
            "<user_request>\n/goal status\n</user_request>"
        )
        self.assertFalse(acp_pool._is_goal_prompt_request({"prompt": [{"type": "text", "text": wrapped_status}]}))

        # Pool hot-reload watch paths must include acp.py and acp_goal.py
        watch_names = {p.name for p in acp_pool._pool_hot_reload_watch_paths()}
        self.assertIn("acp.py", watch_names)
        self.assertIn("acp_goal.py", watch_names)
        self.assertIn("policy_shim.py", watch_names)

        # policy_shim.preamble injects Cloud Terminal MCP guidance cleanly and remains single-line strippable in compact mode
        with mock.patch.dict(os.environ, {"GEMINI_LOCAL_TERMINAL_MCP_ID": "terminal-a1b2c3"}):
            compact = policy_shim.preamble(cwd="/tmp", compact=True)
            full = policy_shim.preamble(cwd="/tmp", compact=False)
        self.assertIn("Cloud Terminal MCP", compact)
        self.assertEqual(compact.strip().count("\n"), 0)
        self.assertEqual(acp_context.sanitize_conversation_text(compact + "真实用户消息"), "真实用户消息")
        self.assertIn("Cloud Terminal MCP", full)
        self.assertIn("ConnectTimeout=8", full)

    def test_verify_missing_cwd_fails_fast_and_flags_host_config_error(self):
        missing_dir = "/tmp/nonexistent-zhipilot-verify-dir-99999"
        with mock.patch.object(acp_goal, "_probe_remote_dir", return_value=False):
            passed, rc, out = acp_goal.run_verify_command("npm run test", cwd=missing_dir)
        self.assertFalse(passed)
        self.assertEqual(rc, 2)
        self.assertIn("HOST_VERIFY_CWD_MISSING", out)
        self.assertTrue(acp_goal.is_host_verify_config_error(rc, out, missing_dir))

        # Peer routing: when cwd exists on win-mac, resolve_verify_host_and_cwd returns ("win-mac", path)
        remote_repo = "/Users/layuncheng/Workspace/code/zhipilot"
        with mock.patch.object(acp_goal.os.path, "isdir", return_value=False), \
             mock.patch.object(acp_goal, "_local_verify_node_id", return_value="deemac"), \
             mock.patch.object(acp_goal, "_probe_remote_dir", side_effect=lambda h, p, timeout=5.0: h == "win-mac" and p == remote_repo):
            host, resolved = acp_goal.resolve_verify_host_and_cwd(remote_repo)
        self.assertEqual(host, "win-mac")
        self.assertEqual(resolved, remote_repo)

        # Explicit host prefix parsing
        self.assertEqual(
            acp_goal.parse_remote_cwd("win-mac:/Users/layuncheng/Workspace/code/zhipilot"),
            ("win-mac", "/Users/layuncheng/Workspace/code/zhipilot"),
        )

        home_err = "npm error ENOENT: no such file or directory, open '/Users/dee/package.json'"
        self.assertTrue(acp_goal.is_host_verify_config_error(254, home_err, str(Path.home())))
        self.assertTrue(acp_goal.is_host_verify_config_error(254, home_err, None))
        # Real test failure inside a valid repo directory should NOT be classified as host config error
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(acp_goal.is_host_verify_config_error(1, "FAIL src/app.test.ts: expected 1 to be 2", td))

    def test_goal_flags_off_aliases_verify_cwd_and_checkpoint_signal(self):
        # 1. off/stop/cancel aliases map to clear instead of overwriting objective
        for alias in ("/goal off", "/goal stop", "/goal cancel", "/goal OFF"):
            self.assertEqual(acp_goal.parse_goal_command(alias), ("clear", None))
        # 2. bare /goal verify returns verify_status instead of raising
        self.assertEqual(acp_goal.parse_goal_command("/goal verify"), ("verify_status", None))
        # 3. extract_goal_flags handles --max, --cwd, --verify in any order
        opts, obj = acp_goal.extract_goal_flags(
            '--max 25 --cwd win-mac:/Users/layuncheng/Workspace/code/zhipilot --verify "pytest -q" 修复回归测试'
        )
        self.assertEqual(opts["max_turns"], 25)
        self.assertEqual(opts["verify_cwd"], "win-mac:/Users/layuncheng/Workspace/code/zhipilot")
        self.assertEqual(opts["verify_cmd"], "pytest -q")
        self.assertEqual(obj, "修复回归测试")
        # 4. GoalStore persists verify_cwd and format_goal_status displays it
        with tempfile.TemporaryDirectory() as td:
            store = acp_goal.GoalStore(support_dir=Path(td))
            g = store.set_goal(
                "s1",
                "修复回归测试",
                max_turns=25,
                verify_cmd="pytest -q",
                verify_cwd="win-mac:/repo",
            )
            self.assertEqual(g["verify_cwd"], "win-mac:/repo")
            status_md = acp_goal.format_goal_status(g)
            self.assertIn("pytest -q", status_md)
            self.assertIn("win-mac:/repo", status_md)
            exported = store.export_goals()
            store2 = acp_goal.GoalStore(support_dir=Path(td) / "mirror")
            store2.import_goals(exported)
            self.assertEqual(store2.get(["s1"])["verify_cwd"], "win-mac:/repo")
        # 5. extract_checkpoint_excerpt prefers high-signal lines over generic tail lines
        reply = (
            "已完成：修复了登录校验逻辑。\n"
            "下一步：补充单元测试并跑全量回归。\n"
            "```bash\necho ok\n```\n"
            "好的，下面继续执行。\n"
            "[GOAL_STATUS: CONTINUE]"
        )
        excerpt = acp_goal.extract_checkpoint_excerpt(reply)
        self.assertIn("已完成：修复了登录校验逻辑", excerpt)
        self.assertIn("下一步：补充单元测试并跑全量回归", excerpt)

    def test_tool_budget_rollover_and_live_progress_tool_count(self):
        # 1. Text detection (ZH + EN + negative)
        self.assertTrue(acp_goal.is_tool_budget_exhausted_reply("本轮已达到工具调用上限，无法继续执行。"))
        self.assertTrue(acp_goal.is_tool_budget_exhausted_reply("Reached the maximum tool call limit for this turn."))
        self.assertFalse(acp_goal.is_tool_budget_exhausted_reply("已完成所有单元测试，等待人工确认上线。"))

        # 2. Prompt pacing & budget_rollover continuation
        g = {"objective": "完成三端重构并验证", "max_turns": 20, "iterations": 1, "elapsed_seconds": 45.0}
        init_p = acp_goal.build_initial_prompt(g)
        self.assertIn("tool-budget pacing", init_p)
        rollover_p = acp_goal.build_continuation_prompt(
            g,
            budget_rollover=True,
            prev_tool_calls=18,
            last_checkpoint="已完成: 改完核心逻辑 | 下一步: 跑回归测试",
        )
        self.assertIn("18 tool calls observed", rollover_p)
        self.assertIn("your tool budget is now refreshed", rollover_p)
        self.assertIn("<previous_checkpoint>", rollover_p)

        # 3. LiveProgressTracker.tool_call_count
        import acp_turn_runner
        tracker = acp_turn_runner.LiveProgressTracker("t1", lambda _u: None)
        tracker.consume({"tool": "read_file", "tool_phase": "running", "tool_seq": 1})
        self.assertEqual(tracker.tool_call_count, 1)
        tracker.consume({"tool": "read_file", "tool_phase": "completed", "tool_seq": 1, "tool_ok": True})
        tracker.consume({"tool": "start_process", "tool_phase": "running", "tool_seq": 2})
        self.assertEqual(tracker.tool_call_count, 2)

        # 4. End-to-end Goal loop rollover on BLOCKED(tool limit) + high tool_call_count
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        sent_prompts = []
        replies = [
            ("completed", binding, "已完成：修改了 A 文件。\n[GOAL_STATUS: BLOCKED: 已达到工具调用上限]", 12),
            ("completed", binding, "已完成：修改了 B 文件，正在准备测试。", 18),
            ("completed", binding, "全部测试通过。\n[GOAL_STATUS: COMPLETE]", 2),
        ]
        idx = {"i": 0}

        def fake_turn(session, parts, message, context, cur_binding, pending, thread, cancelled, **_kw):
            sent_prompts.append(message)
            outcome, b, reply, tc = replies[idx["i"]]
            idx["i"] += 1
            with agent.state_lock:
                agent._last_turn_tool_calls[session] = tc
            return (outcome, b, reply)

        with mock.patch.object(agent, "_execute_prompt_turn", side_effect=fake_turn):
            agent.prompt("r-roll", binding, [{"type": "text", "text": "/goal 完成重构"}], threading.Event())
        self.assertEqual(len(sent_prompts), 3)
        self.assertIn("your tool budget is now refreshed", sent_prompts[1])
        self.assertIn("18 tool calls observed", sent_prompts[2])
        final_goal = agent.goal_store.get([binding])
        self.assertEqual(final_goal["status"], "completed")
        self.assertEqual(final_goal["iterations"], 3)
        self.assertEqual(final_goal["total_tool_calls"], 32)
        self.assertEqual(final_goal["rollover_count"], 2)
        self.assertEqual(len(final_goal["turn_history"]), 3)
        # Rollover thought chunks must use the canonical "🎯 Goal 第 " prefix for pool_router mid-goal sync
        thought_texts = [
            f.get("params", {}).get("update", {}).get("content", {}).get("text", "")
            for f in frames
            if f.get("method") == "session/update"
            and f.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_thought_chunk"
        ]
        self.assertTrue(any(t.startswith("🎯 Goal 第 1/") and "工具配额" in t for t in thought_texts))

    def test_turn_history_log_command_recent_progress_and_sync(self):
        self.assertEqual(acp_goal.parse_goal_command("/goal log"), ("history", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal history"), ("history", None))

        with tempfile.TemporaryDirectory() as td:
            store = acp_goal.GoalStore(support_dir=Path(td) / "src")
            store.set_goal("s-hist", "重构鉴权模块并补齐测试")
            store.record_turn(
                ["s-hist"],
                elapsed_delta=12.5,
                reply_text="已完成：梳理现有 token 校验。\n[GOAL_STATUS: CONTINUE]",
                tool_calls=6,
                outcome="continue",
            )
            g2 = store.record_turn(
                ["s-hist"],
                elapsed_delta=35.0,
                reply_text="已完成：重写 refresh 逻辑，本轮工具调用次数已满。\n[GOAL_STATUS: CONTINUE]",
                tool_calls=17,
                outcome="rollover",
                is_rollover=True,
            )
            self.assertEqual(g2["total_tool_calls"], 23)
            self.assertEqual(g2["rollover_count"], 1)
            self.assertEqual(len(g2["turn_history"]), 2)

            # format_goal_status + format_goal_history
            status_md = acp_goal.format_goal_status(g2)
            self.assertIn("工具调用 23 次", status_md)
            self.assertIn("自动续杯 1 次", status_md)
            hist_md = acp_goal.format_goal_history(g2)
            self.assertIn("第 1 轮", hist_md)
            self.assertIn("⚡ 配额续杯", hist_md)
            self.assertIn("17 次工具", hist_md)

            # build_continuation_prompt injects <recent_progress> on rollover / resume
            cont = acp_goal.build_continuation_prompt(g2, budget_rollover=True, prev_tool_calls=17)
            self.assertIn("<recent_progress>", cont)
            self.assertIn("Turn 1 [continue]", cont)
            self.assertIn("Turn 2 [rollover]", cont)

            # export_goals / import_goals preserves turn_history + telemetry
            exported = store.export_goals()
            mirror = acp_goal.GoalStore(support_dir=Path(td) / "mirror")
            mirror.import_goals(exported)
            synced = mirror.get(["s-hist"])
            self.assertEqual(synced["total_tool_calls"], 23)
            self.assertEqual(synced["rollover_count"], 1)
            self.assertEqual(len(synced["turn_history"]), 2)

        # End-to-end /goal log command via Agent
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        agent.goal_store.set_goal(binding, "端到端日志测试")
        agent.goal_store.record_turn(
            [binding],
            elapsed_delta=8.0,
            reply_text="已完成：初始化脚手架。\n[GOAL_STATUS: CONTINUE]",
            tool_calls=4,
            outcome="continue",
        )
        agent.prompt("r-log", binding, [{"type": "text", "text": "/goal log"}], threading.Event())
        chunks = [
            f.get("params", {}).get("update", {}).get("content", {}).get("text", "")
            for f in frames
            if f.get("method") == "session/update"
            and f.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk"
        ]
        joined = "".join(chunks)
        self.assertIn("Goal 推进日志", joined)
        self.assertIn("第 1 轮", joined)
        self.assertIn("4 次工具", joined)

    def test_stage_milestones_plan_command_and_silent_auto_remediation(self):
        # 1. --plan flag & /goal plan command parsing
        opts, rem = acp_goal.extract_goal_flags("--plan --max 12 完成三端升级")
        self.assertTrue(opts["plan_mode"])
        self.assertEqual(opts["max_turns"], 12)
        self.assertEqual(rem, "完成三端升级")
        self.assertEqual(acp_goal.parse_goal_command("/goal plan"), ("plan", None))
        self.assertEqual(acp_goal.parse_goal_command("/goal plan 调研; 实现; 验收"), ("plan", "调研; 实现; 验收"))

        # 2. Extract milestones from [GOAL_PLAN] block + clean display stripping
        reply = (
            "已完成阶段 1。\n"
            "[GOAL_PLAN]\n"
            "- [x] 阶段1：排查根因\n"
            "- [/] 阶段2：核心代码修复\n"
            "- [ ] 阶段3：回归测试与部署\n"
            "[/GOAL_PLAN]\n"
            "[GOAL_STATUS: CONTINUE]"
        )
        ms = acp_goal.extract_goal_milestones(reply)
        self.assertEqual(len(ms), 3)
        self.assertEqual(ms[0], {"title": "阶段1：排查根因", "status": "completed"})
        self.assertEqual(ms[1], {"title": "阶段2：核心代码修复", "status": "in_progress"})
        self.assertEqual(ms[2], {"title": "阶段3：回归测试与部署", "status": "pending"})
        stripped = acp_goal.strip_goal_status_tag(reply)
        self.assertNotIn("[GOAL_PLAN]", stripped)
        self.assertNotIn("[/GOAL_PLAN]", stripped)
        self.assertIn("阶段1：排查根因", stripped)

        # 3. Persistence, ACP plan entries, status summary, and cross-Mac sync
        with tempfile.TemporaryDirectory() as td:
            store = acp_goal.GoalStore(support_dir=Path(td) / "src")
            store.set_goal("s-ms", "完成重构")
            g1 = store.record_turn(
                ["s-ms"],
                elapsed_delta=210.0,
                reply_text=reply,
                tool_calls=16,
                outcome="rollover",
                is_rollover=True,
            )
            self.assertEqual(len(g1["milestones"]), 3)
            plan_entries = acp_goal.build_goal_plan_entries(g1, current_turn=2)
            self.assertTrue(any(e["content"] == "M1：阶段1：排查根因" and e["status"] == "completed" for e in plan_entries))
            self.assertTrue(any(e["content"] == "M2：阶段2：核心代码修复" and e["status"] == "in_progress" for e in plan_entries))
            status_md = acp_goal.format_goal_status(g1)
            self.assertIn("阶段检查点", status_md)
            self.assertIn("1/3", status_md)

            # Second consecutive high-burn turn triggers BOTH slow-turn & budget auto-remediation hints
            g2 = store.record_turn(
                ["s-ms"],
                elapsed_delta=200.0,
                reply_text="已完成阶段 2。\n[GOAL_STATUS: CONTINUE]",
                tool_calls=18,
                outcome="rollover",
                is_rollover=True,
            )
            hints = acp_goal.detect_turn_pacing_remediation(g2, turn_elapsed=200.0, turn_tool_calls=18, budget_rollover=True)
            self.assertEqual(len(hints), 2)
            cont = acp_goal.build_continuation_prompt(g2, budget_rollover=True, prev_tool_calls=18, auto_pace_hints=hints)
            self.assertIn("<milestones>", cont)
            self.assertIn("<auto_pace>", cont)
            self.assertIn("slow-turn auto-remediation", cont)
            self.assertIn("budget auto-remediation", cont)

            # Sync preserves milestones
            mirror = acp_goal.GoalStore(support_dir=Path(td) / "mirror")
            mirror.import_goals(store.export_goals())
            self.assertEqual(len(mirror.get(["s-ms"])["milestones"]), 3)

        # 4. End-to-end /goal plan manual set + view
        binding = self._seed_binding()
        frames = []
        agent = acp.Agent(frames.append)
        agent.goal_store.set_goal(binding, "端到端里程碑测试")
        agent.prompt("r-plan", binding, [{"type": "text", "text": "/goal plan 拆解需求; 写代码; 跑测试"}], threading.Event())
        chunks = [
            f.get("params", {}).get("update", {}).get("content", {}).get("text", "")
            for f in frames
            if f.get("method") == "session/update"
            and f.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertIn("Goal 阶段检查点", "".join(chunks))
        self.assertIn("拆解需求", "".join(chunks))
        plan_updates = [
            f.get("params", {}).get("update", {}).get("entries", [])
            for f in frames
            if f.get("method") == "session/update"
            and f.get("params", {}).get("update", {}).get("sessionUpdate") == "plan"
        ]
        self.assertTrue(plan_updates and any("M1：拆解需求" in e.get("content", "") for e in plan_updates[-1]))


if __name__ == "__main__":
    unittest.main()
