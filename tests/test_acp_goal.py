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


if __name__ == "__main__":
    unittest.main()
