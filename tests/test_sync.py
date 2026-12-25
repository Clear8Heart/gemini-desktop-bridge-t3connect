#!/usr/bin/env python3
"""Unit tests for the redesigned /sync live reconciliation, auto-resend, and Chinese diagnostics."""

import os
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
import server  # noqa: E402


class SyncRedesignTests(unittest.TestCase):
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

    def _seed_binding(self, binding_id="gemini-" + "a" * 24, *, conv_id="sidebar.conversation.c_test1",
                      title="测试任务", messages=None, sync_cursor=None):
        item = {
            "binding_id": binding_id,
            "conversation_id": conv_id,
            "title": title,
            "messages": list(messages or []),
            "unreadable_rows": 0,
            "updated_at": time.time(),
        }
        if sync_cursor is not None:
            item["sync_cursor"] = list(sync_cursor)
        with server.journal() as db:
            server.save_conversation(db, item)
        return binding_id

    # 1. Command parser
    def test_parse_sync_command_variants(self):
        self.assertEqual(acp._parse_sync_command("/sync"), ("sync", None))
        self.assertEqual(acp._parse_sync_command("/sync retry"), ("retry", None))
        self.assertEqual(acp._parse_sync_command("/sync all"), ("all", None))
        self.assertEqual(acp._parse_sync_command("/sync status"), ("status", None))
        self.assertEqual(acp._parse_sync_command("/sync status acp-123"), ("status", "acp-123"))
        self.assertEqual(acp._parse_sync_command("/sync tail"), ("tail", (2, False)))
        self.assertEqual(acp._parse_sync_command("/sync tail 5"), ("tail", (5, False)))
        self.assertEqual(acp._parse_sync_command("/sync tail raw"), ("tail", (2, True)))
        self.assertEqual(acp._parse_sync_command("/sync tail 4 raw"), ("tail", (4, True)))
        self.assertEqual(acp._parse_sync_command("/sync tail raw 3"), ("tail", (3, True)))
        self.assertEqual(acp._parse_sync_command("/sync acp-abc_1"), ("task", "acp-abc_1"))
        self.assertIsNone(acp._parse_sync_command("/sync tail 0"))
        self.assertIsNone(acp._parse_sync_command("/sync unknown"))

    # 2. Quadrant 1: Confirmed unlanded -> auto-resend once & deliver
    def test_quadrant1_unlanded_auto_resends_and_delivers(self):
        binding = self._seed_binding(messages=[{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-lost-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "code": "window_unavailable",
                "prompt_text": "请帮我跑一下测试",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        live_snapshot = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "ready",
            "messages": [{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
        }
        submitted_calls = []

        def fake_call(name, args, **kwargs):
            submitted_calls.append((name, args))
            return {"task_id": args["task_id"], "status": "completed", "reply": "测试全部通过！", "binding_id": binding}

        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call", side_effect=fake_call):
            result = agent.sync(binding, threading.Event())

        self.assertEqual(result, "测试全部通过！")
        self.assertEqual(len(submitted_calls), 1)
        self.assertEqual(submitted_calls[0][0], "gemini_submit_task")
        self.assertEqual(submitted_calls[0][1]["message"], "请帮我跑一下测试")

    # 3. Quadrant 2: Landed & still running -> never resend
    def test_quadrant2_running_never_resends(self):
        binding = self._seed_binding(messages=[{"role": "user", "text": "长任务"}])
        live_snapshot = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "running",
            "messages": [{"role": "user", "text": "长任务"}],
        }
        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(agent, "_track_live_running_conversation", return_value="Gemini 正在运行中（测试任务），未重复发送。") as track_mock, \
             mock.patch.object(server, "call") as submit_mock:
            result = agent.sync(binding, threading.Event())

        submit_mock.assert_not_called()
        track_mock.assert_called_once()
        self.assertIn("正在运行", result)
        self.assertIn("未重复发送", result)
        self.assertNotIn("Check Gemini before retrying", result)

    # 4. Quadrant 3: Landed but interrupted/errored -> auto-continue
    def test_quadrant3_landed_interrupted_auto_continues(self):
        binding = self._seed_binding(messages=[{"role": "user", "text": "分析日志"}])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-err-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "task_failed",
                "code": "gemini_turn_error",
                "prompt_text": "分析日志",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        live_snapshot = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "ready",
            "messages": [{"role": "user", "text": "分析日志"}],
        }
        submitted_calls = []

        def fake_call(name, args, **kwargs):
            submitted_calls.append((name, args))
            return {"task_id": args["task_id"], "status": "completed", "reply": "日志分析完成。", "binding_id": binding}

        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call", side_effect=fake_call):
            result = agent.sync(binding, threading.Event())

        self.assertEqual(result, "日志分析完成。")
        self.assertEqual(len(submitted_calls), 1)
        self.assertIn("继续", submitted_calls[0][1]["message"])

    # 5. Quadrant 4: Blind state -> refuse blind-resend + Chinese diagnostic card
    def test_quadrant4_blind_state_refuses_resend(self):
        binding = self._seed_binding(messages=[{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-blind-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": "重要操作",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        blind_snapshot = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "window_unavailable",
            "detail": "Gemini window is locked",
        }
        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=blind_snapshot), \
             mock.patch.object(server, "call") as submit_mock:
            result = agent.sync(binding, threading.Event())

        submit_mock.assert_not_called()
        self.assertIn("同步诊断", result)
        self.assertIn("已拒绝盲目重发", result)
        self.assertIn("旧回复", result)
        self.assertNotIn("Check Gemini before retrying", result)

    # 6. Bounded auto-resend cap per /sync call (1 transient retry on retryable codes; 0 retries on non-retryable)
    def test_max_one_auto_resend_per_sync(self):
        binding = self._seed_binding(messages=[])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-cap-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": "只补发一次",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        live_snapshot = {"binding_id": binding, "title": "测试任务", "status": "ready", "messages": []}
        agent = acp.Agent()
        # Non-retryable code: strictly 1 attempt
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call", return_value={"status": "not_submitted", "code": "login_required", "detail": "Login required"}) as submit_mock:
            result = agent.sync(binding, threading.Event())
        self.assertEqual(submit_mock.call_count, 1)
        self.assertIn("/sync retry", result)

        # Transient retryable code: bounded at 2 attempts (1 initial + 1 retry)
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call", return_value={"status": "not_submitted", "code": "window_unavailable", "detail": "Window missing"}) as submit_mock, \
             mock.patch("threading.Event.wait", return_value=False):
            result = agent.sync(binding, threading.Event())
        self.assertEqual(submit_mock.call_count, 2)
        self.assertIn("/sync retry", result)

    # 7. /sync retry guardrails: never resends if already completed; delivers reply instead
    def test_sync_retry_guardrail_delivers_existing_reply_without_resending(self):
        binding = self._seed_binding(
            messages=[
                {"role": "user", "text": "生成报告"},
                {"role": "assistant", "text": "这是最终报告内容"},
            ],
            sync_cursor=[],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-retry-done",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "timed_out",
                "prompt_text": "生成报告",
                "cached_prior_matches": 0,
                "expires_at": time.time() - 10,
            })

        live_snapshot = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "ready",
            "messages": [
                {"role": "user", "text": "生成报告"},
                {"role": "assistant", "text": "这是最终报告内容"},
            ],
        }
        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call") as submit_mock:
            result = agent.sync_retry(binding, threading.Event())

        submit_mock.assert_not_called()
        self.assertIn("这是最终报告内容", result)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
            self.assertEqual(len(stored["sync_cursor"]), 2)

    # 8. Attachment retention on failure, cleanup on completion, and missing attachment guard
    def test_attachment_retention_cleanup_and_missing_guard(self):
        binding = self._seed_binding(messages=[])
        attach_root = self.support / "acp-attachments"
        failed_dir = attach_root / "acp-fail-att"
        failed_dir.mkdir(parents=True, exist_ok=True)
        att_file = failed_dir / "note.txt"
        att_file.write_text("hello", encoding="utf-8")

        expired_dir = attach_root / "acp-expired-old"
        expired_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - server.MAX_TRACKING_SECONDS - 100
        os.utime(expired_dir, (old_ts, old_ts))

        # Saving not_submitted / task_failed must KEEP acp-fail-att and prune expired_dir
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-fail-att",
                "binding_id": binding,
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": "看这个文件",
                "files": [str(att_file)],
                "expires_at": time.time() + 300,
            })
        self.assertTrue(failed_dir.is_dir())
        self.assertFalse(expired_dir.exists())

        # Remove the file on disk -> resend must fail cleanly in Chinese without calling server.call
        att_file.unlink()
        agent = acp.Agent()
        live_snapshot = {"binding_id": binding, "title": "测试任务", "status": "ready", "messages": []}
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call") as submit_mock:
            res = agent.sync(binding, threading.Event())
        submit_mock.assert_not_called()
        self.assertIn("附件文件已丢失", res)

        # When a subsequent turn completes for the same binding, older acp-fail-att dir is cleaned up
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-ok-2",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "completed",
                "reply": "搞定",
                "expires_at": time.time() + 300,
            })
        self.assertFalse(failed_dir.exists())

    # 9. Interactive elicitation forwarding during sync_task
    def test_sync_task_forwards_elicitation_and_completes(self):
        binding = self._seed_binding(messages=[])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-elicit-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "running",
                "expires_at": time.time() + 300,
            })

        frames = []
        agent = acp.Agent(frames.append)
        agent.elicitation_supported = True

        poll_seq = [
            {
                "task_id": "acp-elicit-1",
                "binding_id": binding,
                "status": "attention_required",
                "phase": "user_input_required",
                "input_question": "请选择部署环境",
                "input_options": ["测试环境", "生产环境"],
            },
            {
                "task_id": "acp-elicit-1",
                "binding_id": binding,
                "status": "attention_required",
                "phase": "user_input_required",
                "input_question": "请选择部署环境",
                "input_options": ["测试环境", "生产环境"],
            },
            {
                "task_id": "acp-elicit-1",
                "binding_id": binding,
                "status": "completed",
                "reply": "已部署到测试环境。",
            },
        ]
        idx = {"n": 0}

        def fake_get_result(tid, **kwargs):
            cur = poll_seq[min(idx["n"], len(poll_seq) - 1)]
            idx["n"] += 1
            # Simulate user answering the elicitation right after it's emitted
            if idx["n"] == 2:
                elicit_frames = [f for f in frames if f.get("method") == "elicitation/create"]
                self.assertEqual(len(elicit_frames), 1)
                req_id = elicit_frames[0]["id"]
                with agent.state_lock:
                    agent.elicitations[req_id] = {"result": {"action": "accept", "content": {"choice": "0"}}}
            return cur

        with mock.patch.object(server, "get_result", side_effect=fake_get_result), \
             mock.patch.object(server, "answer_task_input", return_value={"status": "input_submitted"}) as answer_mock, \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            reply = agent.sync_task(binding, "acp-elicit-1", threading.Event())

        self.assertEqual(reply, "已部署到测试环境。")
        answer_mock.assert_called_once()
        self.assertEqual(answer_mock.call_args.args[3], "测试环境")

    # 10. Sync never executes deprecated text-protocol tool_call and blocks leaked JSON at egress
    def test_sync_blocks_leaked_tool_call_without_executing_text_protocol(self):
        binding = self._seed_binding(messages=[])
        tool_result_payload = '<tool_result name="sh.exec">\nexit_code=0\n</tool_result>'
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-tool-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": tool_result_payload,
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        live_snapshot = {"binding_id": binding, "title": "测试任务", "status": "ready", "messages": []}
        tool_call_reply = '```tool_call\n{"name":"task","arguments":{"task":"sys.info"}}\n```'

        def fake_call(name, args, **kwargs):
            self.assertEqual(args["message"], tool_result_payload)
            return {"task_id": args["task_id"], "status": "running", "binding_id": binding}

        agent = acp.Agent()
        # Legacy text-protocol executor (acp.local_tools) has been retired;
        # leaked ```tool_call blocks are intercepted purely via acp_context.
        self.assertFalse(hasattr(acp, "local_tools"))
        self.assertTrue(acp.acp_context.is_leaked_text_tool_call(tool_call_reply))

        with mock.patch.object(server, "read_conversation", return_value=live_snapshot), \
             mock.patch.object(server, "call", side_effect=fake_call), \
             mock.patch.object(server, "get_result", return_value={"status": "completed", "reply": tool_call_reply, "binding_id": binding}), \
             mock.patch.object(acp, "wait_to_poll", return_value=True):
            result = agent.sync(binding, threading.Event())

        self.assertIn("已拦截原始 JSON", result)

    # 11. /sync tail [N] [raw]: filters tool messages by default, raw shows all, never advances sync_cursor
    def test_sync_tail_filtering_raw_and_cursor_invariant(self):
        msgs = [
            {"role": "user", "text": "第一个问题"},
            {"role": "assistant", "text": '```tool_call\n{"name":"task","arguments":{"task":"sys.info"}}\n```'},
            {"role": "user", "text": '<tool_result name="task">ok</tool_result>'},
            {"role": "assistant", "text": "最终答复内容"},
        ]
        binding = self._seed_binding(messages=msgs, sync_cursor=[msgs[0]])
        live_snapshot = {"binding_id": binding, "title": "测试任务", "status": "ready", "messages": msgs}

        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_snapshot):
            default_tail = agent.sync_tail(binding, count=2, raw=False)
            raw_tail = agent.sync_tail(binding, count=4, raw=True)

        self.assertIn("第一个问题", default_tail)
        self.assertIn("最终答复内容", default_tail)
        self.assertNotIn("<tool_result", default_tail)
        self.assertNotIn("```tool_call", default_tail)

        self.assertIn("<tool_result", raw_tail)
        self.assertIn("```tool_call", raw_tail)

        # sync_cursor must remain untouched (still length 1)
        with server.read_journal() as db:
            stored = server.binding(db, binding)
            self.assertEqual(len(stored["sync_cursor"]), 1)

    # 12. /sync status: live probe success vs busy cache fallback
    def test_sync_status_live_and_busy_fallback(self):
        binding = self._seed_binding(
            messages=[{"role": "user", "text": "你好"}, {"role": "assistant", "text": "你好！"}],
            sync_cursor=[{"role": "user", "text": "你好"}],
        )
        agent = acp.Agent()

        # Live probe success
        live_ok = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "ready",
            "messages": [{"role": "user", "text": "你好"}, {"role": "assistant", "text": "你好！"}],
        }
        with mock.patch.object(server, "daemon_ping", return_value={"status": "ok"}), \
             mock.patch.object(server, "read_conversation", return_value=live_ok):
            out_live = agent.sync_status(binding)
        self.assertIn("Bridge 会话状态", out_live)
        self.assertIn("空闲就绪", out_live)
        self.assertIn("未同步约 1 条", out_live)
        self.assertNotIn("当前窗口繁忙，展示缓存快照", out_live)

        # Busy fallback
        with mock.patch.object(server, "daemon_ping", return_value=None), \
             mock.patch.object(server, "read_conversation", side_effect=server.BridgeBusy("busy")):
            out_cached = agent.sync_status(binding)
        self.assertIn("当前窗口繁忙，展示缓存快照", out_cached)
        self.assertIn("Daemon=离线", out_cached)

    # 13. /sync all: strictly read-only & Chinese priority table
    def test_sync_all_readonly_and_priority_order(self):
        b1 = self._seed_binding(binding_id="gemini-" + "1" * 24, conv_id="sidebar.conversation.c_1", title="已完成会话")
        b2 = self._seed_binding(binding_id="gemini-" + "2" * 24, conv_id="sidebar.conversation.c_2", title="等待确认会话")
        b3 = self._seed_binding(binding_id="gemini-" + "3" * 24, conv_id="sidebar.conversation.c_3", title="运行中会话")
        with server.journal() as db:
            server.save(db, {"task_id": "acp-done", "binding_id": b1, "status": "completed", "reply": "ok", "acp_delivered": True})
            server.save(db, {"task_id": "acp-attn", "binding_id": b2, "status": "attention_required", "input_question": "确认吗？"})
            server.save(db, {"task_id": "acp-run", "binding_id": b3, "status": "running"})

        agent = acp.Agent()
        with mock.patch.object(server, "invoke") as invoke_mock, \
             mock.patch.object(server, "read_conversation") as read_mock, \
             mock.patch.object(server, "daemon_ping", return_value={"status": "ok"}):
            table = agent.sync_all()

        invoke_mock.assert_not_called()
        read_mock.assert_not_called()
        self.assertIn("Bridge 全部会话总览", table)
        self.assertIn("只读快照", table)
        pos_attn = table.index("等待确认会话")
        pos_run = table.index("运行中会话")
        pos_done = table.index("已完成会话")
        self.assertLess(pos_attn, pos_run)
        self.assertLess(pos_run, pos_done)

    # 14. /sync enters running state and queues on transient submission_pending / BridgeBusy, then auto-resends
    def test_sync_queues_in_running_state_on_busy_window_and_auto_resends(self):
        binding = self._seed_binding(messages=[{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-busy-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "prompt_text": "排队后补发我",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        frames = []
        agent = acp.Agent(frames.append)
        live_ready = {
            "binding_id": binding,
            "title": "测试任务",
            "status": "ready",
            "messages": [{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
        }
        read_seq = [
            {"status": "submission_pending"},
            server.BridgeBusy("window busy"),
            live_ready,
        ]
        submitted_calls = []

        def fake_read(*args, **kwargs):
            nxt = read_seq.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        def fake_call(name, args, **kwargs):
            submitted_calls.append((name, args))
            return {"task_id": args["task_id"], "status": "completed", "reply": "排队后成功执行！", "binding_id": binding}

        with mock.patch.object(server, "get_result", return_value={"status": "task_failed", "code": "submission_unconfirmed"}), \
             mock.patch.object(server, "read_conversation", side_effect=fake_read), \
             mock.patch.object(server, "call", side_effect=fake_call), \
             mock.patch("threading.Event.wait", return_value=False):
            result = agent.sync(binding, threading.Event(), acp_session="acp-sess-1")

        self.assertEqual(result, "排队后成功执行！")
        self.assertEqual(len(submitted_calls), 1)
        self.assertEqual(submitted_calls[0][1]["message"], "排队后补发我")
        updates = [f["params"]["update"] for f in frames if f.get("method") == "session/update"]
        self.assertTrue(any(u.get("sessionUpdate") == "tool_call" and u.get("status") == "in_progress" for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "tool_call_update" and u.get("status") == "completed" for u in updates))

    # 15. /sync delivers unsynced reply directly when unconfirmed_bound_failure actually landed & completed
    def test_sync_unconfirmed_failure_delivers_landed_reply_directly(self):
        msgs = [
            {"role": "user", "text": "旧消息"},
            {"role": "assistant", "text": "旧回复"},
            {"role": "user", "text": "实际已落地"},
            {"role": "assistant", "text": "Gemini 已经给出完整答复"},
        ]
        binding = self._seed_binding(messages=msgs, sync_cursor=msgs[:2])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-landed-1",
                "binding_id": binding,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "prompt_text": "实际已落地",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })

        live_ready = {"binding_id": binding, "title": "测试任务", "status": "ready", "messages": msgs}
        agent = acp.Agent()
        with mock.patch.object(server, "get_result", return_value={"status": "task_failed", "code": "submission_unconfirmed"}), \
             mock.patch.object(server, "read_conversation", return_value=live_ready), \
             mock.patch.object(server, "call") as submit_mock:
            result = agent.sync(binding, threading.Event())

        submit_mock.assert_not_called()
        self.assertIn("Gemini 已经给出完整答复", result)
        self.assertNotIn("同步诊断", result)

    # 16. Periodic watch-daemon reconciliation: recovers unconfirmed failures (bounded) & syncs WatchHub deltas
    def test_reconcile_bound_sessions_recovers_failures_and_syncs_watchhub_delta(self):
        now = time.time()
        b_fail = self._seed_binding(
            binding_id="gemini-" + "f" * 24,
            conv_id="sidebar.conversation.c_fail",
            title="失败待对齐",
            messages=[{"role": "user", "text": "old"}],
            sync_cursor=[{"role": "user", "text": "old"}],
        )
        b_delta = self._seed_binding(
            binding_id="gemini-" + "d" * 24,
            conv_id="sidebar.conversation.c_delta",
            title="有新回复",
            messages=[{"role": "user", "text": "hi"}],
            sync_cursor=[{"role": "user", "text": "hi"}],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-rec-1",
                "binding_id": b_fail,
                "conversation_id": "sidebar.conversation.c_fail",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "submitted_at": now - 60,
                "expires_at": now + 300,
            })
        server.DAEMON_SOCK.touch()

        def fake_watch_snap(cid, **kwargs):
            if cid == "sidebar.conversation.c_delta":
                return {
                    "status": "ready",
                    "payload": {
                        "status": "ready",
                        "messages": [
                            {"role": "user", "text": "hi"},
                            {"role": "assistant", "text": "WatchHub 新回复"},
                        ],
                    },
                }
            return None

        reconcile_state = {}
        with mock.patch.object(server, "invoke_daemon", return_value={"status": "ready", "queued": 0, "ax_backoff_s": 0}), \
             mock.patch.object(server, "daemon_watch_snapshot", side_effect=fake_watch_snap), \
             mock.patch.object(acp, "_bridge_locks_busy", return_value=False), \
             mock.patch.object(acp, "t3_status", return_value={"running": False, "t3_status": "idle"}), \
             mock.patch.object(acp, "run_t3_cli") as cli_mock, \
             mock.patch.object(acp, "watch_once", return_value="changed") as watch_mock:
            acp.reconcile_bound_sessions(reconcile_state, now)
            # Immediate second call within cooldown must be skipped
            acp.reconcile_bound_sessions(reconcile_state, now + 10)
            # After cooldown (attempt #2), b_fail dispatches once more; attempt #3 is capped
            acp.reconcile_bound_sessions(reconcile_state, now + 130)
            acp.reconcile_bound_sessions(reconcile_state, now + 300)

        self.assertEqual(cli_mock.call_count, 2)
        self.assertEqual(cli_mock.call_args.args, ("thread", "send", acp.THREAD_PREFIX + b_fail, "/sync"))
        self.assertGreaterEqual(watch_mock.call_count, 1)
        self.assertEqual(watch_mock.call_args_list[0].args, (b_delta,))

    # 17. history_gap with live_status=running attaches to live tracking; live_status=ready delivers new tail or aligns cleanly
    def test_history_gap_handles_running_and_ready_gracefully(self):
        msgs = [
            {"role": "user", "text": "第一轮"},
            {"role": "assistant", "text": "第一轮回复"},
        ]
        binding = self._seed_binding(messages=msgs, sync_cursor=msgs)
        agent = acp.Agent()

        # Case A: history_gap with live_status=running -> attaches via _track_live_running_conversation
        gap_running = {
            "binding_id": binding,
            "title": "长对话",
            "status": "history_gap",
            "live_status": "running",
            "live_visible_messages": [{"role": "user", "text": "最新问题"}],
            "messages": msgs,
        }
        with mock.patch.object(server, "read_conversation", return_value=gap_running), \
             mock.patch.object(agent, "_track_live_running_conversation", return_value="已接管运行中会话") as track_mock:
            out_run = agent.sync(binding, threading.Event())
        track_mock.assert_called_once()
        self.assertEqual(out_run, "已接管运行中会话")

        # Case B: history_gap with live_status=ready & new visible tail -> delivers new tail once (idempotent on repeat /sync)
        gap_ready_new = {
            "binding_id": binding,
            "title": "长对话",
            "status": "history_gap",
            "live_status": "ready",
            "live_visible_messages": [
                {"role": "user", "text": "第一轮"},
                {"role": "assistant", "text": "第一轮回复"},
                {"role": "assistant", "text": "局部尾部新回复"},
            ],
            "messages": msgs,
        }
        with mock.patch.object(server, "read_conversation", return_value=gap_ready_new):
            out_new = agent.sync(binding, threading.Event())
            out_repeat = agent.sync(binding, threading.Event())
        self.assertIn("局部尾部新回复", out_new)
        self.assertNotIn("同步诊断", out_new)
        self.assertIn("窗口已对齐", out_repeat)
        self.assertNotIn("局部尾部新回复", out_repeat)

        # Case C: history_gap with live_status=ready & no unseen tail -> clean aligned message (no 同步诊断)
        gap_ready_same = {
            "binding_id": binding,
            "title": "长对话",
            "status": "history_gap",
            "live_status": "ready",
            "live_visible_messages": [{"role": "assistant", "text": "第一轮回复"}],
            "messages": msgs,
        }
        with mock.patch.object(server, "read_conversation", return_value=gap_ready_same):
            out_same = agent.sync(binding, threading.Event())
        self.assertIn("窗口已对齐", out_same)
        self.assertNotIn("同步诊断", out_same)

        # Case D: history_changed is retried as transient instead of returning blind diagnostic
        read_seq = [
            {"binding_id": binding, "title": "长对话", "status": "history_changed", "messages": msgs},
            {"binding_id": binding, "title": "长对话", "status": "ready", "messages": msgs},
        ]
        with mock.patch.object(server, "read_conversation", side_effect=read_seq), \
             mock.patch("threading.Event.wait", return_value=False):
            out_retry = agent.sync(binding, threading.Event())
        self.assertIn("没有新的可读消息", out_retry)
        self.assertNotIn("同步诊断", out_retry)

    # 18. Periodic reconciliation skips when ui_busy/queued and caps /sync dispatch to 1 per tick
    def test_reconcile_bound_sessions_skips_when_busy_and_caps_one_per_tick(self):
        now = time.time()
        b1 = self._seed_binding(binding_id="gemini-" + "a" * 24, conv_id="sidebar.conversation.c_a", title="A")
        b2 = self._seed_binding(binding_id="gemini-" + "b" * 24, conv_id="sidebar.conversation.c_b", title="B")
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-cap-a",
                "binding_id": b1,
                "conversation_id": "sidebar.conversation.c_a",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "submitted_at": now - 60,
                "expires_at": now + 300,
            })
            server.save(db, {
                "task_id": "acp-cap-b",
                "binding_id": b2,
                "conversation_id": "sidebar.conversation.c_b",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "submitted_at": now - 60,
                "expires_at": now + 300,
            })
        server.DAEMON_SOCK.touch()

        state = {}
        # ui_busy=True -> must skip completely
        with mock.patch.object(server, "invoke_daemon", return_value={"status": "ready", "ui_busy": True, "queued": 0, "ax_backoff_s": 0}), \
             mock.patch.object(acp, "_bridge_locks_busy", return_value=False), \
             mock.patch.object(acp, "t3_status", return_value={"running": False}), \
             mock.patch.object(acp, "run_t3_cli") as cli_mock:
            acp.reconcile_bound_sessions(state, now)
        cli_mock.assert_not_called()

        # Idle -> dispatches at most 1 /sync per tick even with 2 failing bindings
        with mock.patch.object(server, "invoke_daemon", return_value={"status": "ready", "ui_busy": False, "queued": 0, "ax_backoff_s": 0}), \
             mock.patch.object(server, "daemon_watch_snapshot", return_value=None), \
             mock.patch.object(acp, "_bridge_locks_busy", return_value=False), \
             mock.patch.object(acp, "t3_status", return_value={"running": False}), \
             mock.patch.object(acp, "run_t3_cli") as cli_mock:
            acp.reconcile_bound_sessions(state, now)
        self.assertEqual(cli_mock.call_count, 1)

    def test_session_binding_falls_back_to_conversation_t3_thread_id(self):
        bid = "gemini-" + "a" * 24
        tid = "11111111-2222-3333-4444-555555555555"
        with server.journal() as db:
            server.save_conversation(db, {
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_fallback",
                "title": "Synced Cross-Host Binding",
                "messages": [],
                "unreadable_rows": 0,
                "updated_at": 1000.0,
                "t3_thread_id": tid,
            })
        with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": tid}):
            acp_sid = acp.acp_session_prefix() + "0" * 32
            self.assertEqual(acp.session_binding(acp_sid), bid)

    def test_fallback_t3_thread_history_synthesizes_handoff_and_drops_duplicate_tail(self):
        tid = "22222222-3333-4444-5555-666666666666"
        t3_home = self.support / "t3home"
        userdata = t3_home / "userdata"
        userdata.mkdir(parents=True, exist_ok=True)
        (userdata / "environment-id").write_text("env-test-1\n", encoding="utf-8")
        rows = {
            "user": [
                (("2026-12-14T10:02:00Z", "m3"), "先修复"),
                (("2026-12-14T10:00:00Z", "m1"), "排查滑块回读漏判问题"),
            ],
            "assistant": [
                (("2026-12-14T10:01:00Z", "m2"), "根因在 generic_driver.py 的 _stage_for_state"),
            ],
        }
        with mock.patch.object(acp, "t3_userdata", return_value=userdata), \
             mock.patch.object(acp, "remote_mode", return_value=False), \
             mock.patch.object(acp, "local_t3_thread_history", return_value=("完善 App Agent", rows)):
            paragraphs, ref = acp.acp_context.fallback_t3_thread_history(tid, "先修复", acp_mod=acp)
        self.assertEqual(len(paragraphs), 2)
        self.assertIn("排查滑块回读漏判问题", paragraphs[0])
        self.assertIn("generic_driver.py", paragraphs[1])
        self.assertEqual(ref, {"threadId": tid, "environmentId": "env-test-1"})

    def test_sync_delivers_completed_reply_and_continues_tracking_if_live_running(self):
        bid = self._seed_binding()
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-prev-done",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "completed",
                "reply": "上一轮已完成回复。",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })
        frames = []
        emitted = []
        agent = acp.Agent(frames.append)

        def fake_track(binding_id, cancelled, *, emit=None, acp_session=None, title=None):
            if emit:
                emit("新轮次追踪完成回复。")
            return "" if emit else "新轮次追踪完成回复。"

        with (
            mock.patch.object(agent, "_read_conversation_with_retry", return_value=({"status": "running", "title": "测试会话", "messages": []}, None)),
            mock.patch.object(agent, "_track_live_running_conversation", side_effect=fake_track) as track_mock,
        ):
            res = agent.sync(bid, threading.Event(), emit=emitted.append, acp_session=bid)

        self.assertEqual(res, "")
        self.assertEqual(emitted, ["上一轮已完成回复。", "新轮次追踪完成回复。"])
        track_mock.assert_called_once()
        thoughts = [
            f["params"]["update"]["content"]["text"]
            for f in frames
            if f.get("method") == "session/update"
            and f["params"]["update"].get("sessionUpdate") == "agent_thought_chunk"
        ]
        self.assertTrue(any("继续同步跟踪" in t for t in thoughts))

        # Idle (ready) live check after completed delivery does NOT invoke live tracking
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-prev-done-2",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "completed",
                "reply": "第二条已完成回复。",
                "acp_delivered": False,
                "updated_at": time.time() + 1,
                "expires_at": time.time() + 300,
            })
        emitted2 = []
        with (
            mock.patch.object(agent, "_read_conversation_with_retry", return_value=({"status": "ready", "title": "测试会话", "messages": []}, None)),
            mock.patch.object(agent, "_track_live_running_conversation") as track_mock2,
        ):
            res2 = agent.sync(bid, threading.Event(), emit=emitted2.append, acp_session=bid)

        self.assertEqual(res2, "")
        self.assertEqual(emitted2, ["第二条已完成回复。"])
        track_mock2.assert_not_called()

    def test_sync_never_blind_resends_not_submitted_when_landed_or_history_gap_unknown(self):
        # Case A: latest status=not_submitted, but prompt actually landed in live history -> must NOT resend!
        msgs = [
            {"role": "user", "text": "执行最终汇总"},
            {"role": "assistant", "text": "汇总已完成。"},
        ]
        bid = self._seed_binding(messages=msgs, sync_cursor=[])
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-ns-landed",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": "执行最终汇总",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })
        live_ready = {"binding_id": bid, "title": "测试任务", "status": "ready", "messages": msgs}
        agent = acp.Agent()
        with mock.patch.object(server, "read_conversation", return_value=live_ready), \
             mock.patch.object(server, "call") as submit_mock:
            out = agent.sync(bid, threading.Event())
        submit_mock.assert_not_called()
        self.assertIn("汇总已完成。", out)

        # Case B: latest status=not_submitted + history_gap where prompt scrolled out (matches=0) ->
        # _prompt_landed_in_history(partial_tail=True) MUST return None (unknown) and refuse blind resend!
        bid2 = self._seed_binding(
            binding_id="gemini-" + "c" * 24,
            messages=[{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
            sync_cursor=[{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-ns-gap",
                "binding_id": bid2,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "not_submitted",
                "prompt_text": "新请求已滚出可视窗口",
                "cached_prior_matches": 0,
                "expires_at": time.time() + 300,
            })
        gap_ready = {
            "binding_id": bid2,
            "title": "长对话",
            "status": "history_gap",
            "live_status": "ready",
            "live_visible_messages": [{"role": "assistant", "text": "旧回复"}],
            "messages": [{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
        }
        with mock.patch.object(server, "read_conversation", return_value=gap_ready), \
             mock.patch.object(server, "call") as submit_mock2:
            out2 = agent.sync(bid2, threading.Event())
        submit_mock2.assert_not_called()
        self.assertIn("已拒绝盲目重发", out2)

        # Case C: sync_task(not_submitted) under history_gap with unseen visible reply delivers reply without resending
        gap_ready_with_reply = {
            "binding_id": bid2,
            "title": "长对话",
            "status": "history_gap",
            "live_status": "ready",
            "live_visible_messages": [
                {"role": "assistant", "text": "旧回复"},
                {"role": "assistant", "text": "局部窗口里的新回复"},
            ],
            "messages": [{"role": "user", "text": "旧消息"}, {"role": "assistant", "text": "旧回复"}],
        }
        with mock.patch.object(server, "read_conversation", return_value=gap_ready_with_reply), \
             mock.patch.object(server, "call") as submit_mock3:
            out3 = agent.sync_task(bid2, "acp-ns-gap", threading.Event())
        submit_mock3.assert_not_called()
        self.assertIn("局部窗口里的新回复", out3)

    def test_sync_task_unconfirmed_bound_failure_follows_live_running_after_delivery(self):
        bid = self._seed_binding(binding_id="gemini-" + "d" * 24)
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-unc-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_test1",
                "mode": "task",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "prompt_text": "核对上一轮结果",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })
        emitted = []
        agent = acp.Agent()

        def fake_get_result(task_id, **kwargs):
            with server.journal() as db:
                rec = server.read_task(db, task_id)
                rec["status"] = "completed"
                rec["reply"] = "补回的旧轮回复。"
                server.save(db, rec)
            return {"task_id": task_id, "status": "completed", "reply": "补回的旧轮回复。", "binding_id": bid}

        def fake_track(binding_id, cancelled, *, emit=None, acp_session=None, title=None):
            if emit:
                emit("新轮追踪回复。")
            return "" if emit else "新轮追踪回复。"

        with (
            mock.patch.object(server, "get_result", side_effect=fake_get_result),
            mock.patch.object(agent, "_read_conversation_with_retry", return_value=({"status": "running", "title": "测试", "messages": []}, None)),
            mock.patch.object(agent, "_track_live_running_conversation", side_effect=fake_track) as track_mock,
        ):
            res = agent.sync(bid, threading.Event(), emit=emitted.append, acp_session=bid)
        self.assertEqual(res, "")
        self.assertEqual(emitted, ["补回的旧轮回复。", "新轮追踪回复。"])
        track_mock.assert_called_once()

    def test_sync_diagnostic_distinguishes_non_transient_read_failure_from_busy(self):
        out_not_selected = acp.Agent._format_sync_diagnostic_zh(
            task_id="acp-1",
            live_status="not_selected",
            landed="unknown",
            error_detail="Gemini switched away from the bound task while it was being read.",
            cached_fallback=True,
        )
        self.assertIn("读取受阻，缓存快照", out_not_selected)
        self.assertNotIn("窗口繁忙", out_not_selected)

        out_busy = acp.Agent._format_sync_diagnostic_zh(
            task_id="acp-2",
            live_status="helper_busy",
            landed="unknown",
            error_detail="busy",
            cached_fallback=True,
        )
        self.assertIn("窗口繁忙，缓存快照", out_busy)

    def test_sync_conversation_not_found_first_turn_rehomes_binding_verbatim(self):
        bid = self._seed_binding(
            conv_id="sidebar.conversation.c_lost_first",
            title="首轮丢失任务",
            messages=[{"role": "user", "text": "帮我排查这个日志"}],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-lost-first-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_lost_first",
                "mode": "task",
                "status": "task_failed",
                "code": "native_recovery_starved",
                "prompt_text": "帮我排查这个日志",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })

        submitted_calls = []

        def fake_call(name, args, **kwargs):
            submitted_calls.append((name, dict(args), dict(kwargs)))
            temp_bid = "gemini-" + "b" * 24
            with server.journal() as db:
                server.save_conversation(db, {
                    "binding_id": temp_bid,
                    "conversation_id": "sidebar.conversation.c_rehomed_1",
                    "title": "新排查会话",
                    "messages": [{"role": "user", "text": args["message"]}, {"role": "assistant", "text": "已排查完成"}],
                    "unreadable_rows": 0,
                    "updated_at": time.time(),
                })
                server.save(db, {
                    "task_id": args["task_id"],
                    "binding_id": temp_bid,
                    "conversation_id": "sidebar.conversation.c_rehomed_1",
                    "mode": "task",
                    "status": "completed",
                    "reply": "已排查完成",
                    "window_title": "Gemini - 新排查会话",
                    "expires_at": time.time() + 300,
                })
            return {
                "task_id": args["task_id"],
                "status": "completed",
                "reply": "已排查完成",
                "binding_id": temp_bid,
                "conversation_id": "sidebar.conversation.c_rehomed_1",
                "window_title": "Gemini - 新排查会话",
            }

        agent = acp.Agent()
        not_found = {"status": "conversation_not_found", "detail": "在侧边栏和搜索中未找到绑定的会话"}
        with (
            mock.patch.object(server, "read_conversation", return_value=not_found),
            mock.patch.object(server, "call", side_effect=fake_call),
        ):
            res = agent.sync(bid, threading.Event())

        self.assertEqual(res, "已排查完成")
        self.assertEqual(len(submitted_calls), 1)
        name, args, kwargs = submitted_calls[0]
        self.assertEqual(name, "gemini_submit_task")
        self.assertNotIn("binding_id", args)
        self.assertEqual(args["message"], "帮我排查这个日志")
        self.assertFalse(kwargs["queue_bound"])
        self.assertTrue((kwargs.get("acp_session") or "").startswith("rehome-"))

        with server.read_journal() as db:
            rehomed = server.binding(db, bid)
            self.assertEqual(rehomed["conversation_id"], "sidebar.conversation.c_rehomed_1")
            self.assertEqual(rehomed["title"], "新排查会话")
            temp_row = db.execute("SELECT id FROM conversation WHERE id=?", ("gemini-" + "b" * 24,)).fetchone()
            self.assertIsNone(temp_row)

    def test_sync_conversation_not_found_multiturn_includes_handoff_context(self):
        bid = self._seed_binding(
            conv_id="sidebar.conversation.c_lost_multi",
            title="多轮丢失任务",
            messages=[
                {"role": "user", "text": "第一步做什么"},
                {"role": "assistant", "text": "先检查配置再运行测试。"},
                {"role": "user", "text": "继续执行第二步"},
            ],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-lost-multi-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_lost_multi",
                "mode": "task",
                "status": "not_submitted",
                "code": "window_unavailable",
                "prompt_text": "继续执行第二步",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })

        submitted_calls = []

        def fake_call(name, args, **kwargs):
            submitted_calls.append((name, dict(args), dict(kwargs)))
            return {
                "task_id": args["task_id"],
                "status": "completed",
                "reply": "第二步已接续完成",
                "conversation_id": "sidebar.conversation.c_rehomed_multi",
                "window_title": "Gemini - 多轮接续",
            }

        agent = acp.Agent()
        not_found = {"status": "conversation_not_found", "detail": "missing from sidebar"}
        with (
            mock.patch.object(agent, "_probe_native_task_live", return_value=(not_found, False, None)),
            mock.patch.object(server, "read_conversation", return_value=not_found),
            mock.patch.object(server, "call", side_effect=fake_call),
        ):
            res = agent.sync(bid, threading.Event())

        self.assertEqual(res, "第二步已接续完成")
        self.assertEqual(len(submitted_calls), 1)
        msg = submitted_calls[0][1]["message"]
        self.assertIn("[会话重建接续上下文]", msg)
        self.assertIn("先检查配置再运行测试", msg)
        self.assertIn("继续执行第二步", msg)
        with server.read_journal() as db:
            self.assertEqual(server.binding(db, bid)["conversation_id"], "sidebar.conversation.c_rehomed_multi")

    def test_sync_conversation_not_found_completed_shows_accurate_hint_and_retry_rehomes(self):
        bid = self._seed_binding(
            conv_id="sidebar.conversation.c_done_lost",
            title="已完成但已删会话",
            messages=[
                {"role": "user", "text": "旧请求"},
                {"role": "assistant", "text": "旧回答"},
            ],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-done-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_done_lost",
                "mode": "task",
                "status": "completed",
                "prompt_text": "旧请求",
                "reply": "旧回答",
                "acp_delivered": True,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })

        agent = acp.Agent()
        not_found = {"status": "conversation_not_found", "detail": "在侧边栏和搜索中未找到绑定的会话"}
        with mock.patch.object(server, "read_conversation", return_value=not_found):
            diag = agent.sync(bid, threading.Event())

        self.assertIn("未找到目标会话", diag)
        self.assertIn("/sync retry", diag)
        self.assertNotIn("未锁屏", diag)

        submitted_calls = []

        def fake_call(name, args, **kwargs):
            submitted_calls.append(dict(args))
            return {
                "task_id": args["task_id"],
                "status": "completed",
                "reply": "重建后的新回复",
                "conversation_id": "sidebar.conversation.c_rehomed_retry",
            }

        with (
            mock.patch.object(server, "read_conversation", return_value=not_found),
            mock.patch.object(server, "call", side_effect=fake_call),
        ):
            retry_res = agent.sync_retry(bid, threading.Event())

        self.assertEqual(retry_res, "重建后的新回复")
        self.assertEqual(len(submitted_calls), 1)
        self.assertNotIn("binding_id", submitted_calls[0])
        with server.read_journal() as db:
            self.assertEqual(server.binding(db, bid)["conversation_id"], "sidebar.conversation.c_rehomed_retry")

    def test_sync_attention_required_bridges_elicitation_and_hard_blocks_os_dialog(self):
        bid = self._seed_binding(conv_id="sidebar.conversation.c_attn_1", title="交互卡片测试")
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-attn-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_attn_1",
                "mode": "task",
                "status": "attention_required",
                "phase": "user_input_required",
                "prompt_text": "帮我部署",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })

        agent = acp.Agent()
        agent.elicitation_supported = True
        live_card = {
            "status": "attention_required",
            "phase": "user_input_required",
            "input_question": "确认部署到生产环境？",
            "title": "交互卡片测试",
            "messages": [],
        }
        with (
            mock.patch.object(server, "read_conversation", return_value=live_card),
            mock.patch.object(agent, "_poll_task_with_elicitation", return_value=("completed", "已确认并部署完成")) as poll_mock,
        ):
            res = agent.sync(bid, threading.Event(), acp_session=bid)
        self.assertEqual(res, "已确认并部署完成")
        poll_mock.assert_called_once()

        # Non-bridgeable OS dialog (no active card, task not in TRACKING_STATES) stays Hard Blocker.
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-attn-os",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_attn_1",
                "mode": "task",
                "status": "completed",
                "acp_delivered": True,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })
        live_os = {"status": "attention_required", "detail": "macOS Keychain dialog", "messages": []}
        with (
            mock.patch.object(server, "read_conversation", return_value=live_os),
            mock.patch.object(agent, "_poll_task_with_elicitation") as poll_mock2,
        ):
            diag = agent.sync(bid, threading.Event(), acp_session=bid)
        self.assertIn("等待处理/确认", diag)
        poll_mock2.assert_not_called()

    def test_sync_first_turn_submission_unconfirmed_claims_or_resends(self):
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-first-unc-1",
                "acp_session": "pending-sess-1",
                "mode": "task",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "prompt_text": "首轮未确认消息",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })
        agent = acp.Agent()
        # Case A: force_lookup claims & completes directly
        with mock.patch.object(
            server,
            "get_result",
            return_value={"task_id": "acp-first-unc-1", "status": "completed", "reply": "首轮已认领完成"},
        ) as gr_mock:
            res = agent.sync_task(None, "acp-first-unc-1", threading.Event(), pending="pending-sess-1")
        self.assertEqual(res, "首轮已认领完成")
        gr_mock.assert_called_once()
        self.assertTrue(gr_mock.call_args.kwargs.get("force_lookup"))

        # Case B: force_lookup confirms uncaptured & failed -> auto-resend once
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-first-unc-2",
                "acp_session": "pending-sess-2",
                "mode": "task",
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "prompt_text": "首轮补发消息",
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })
        submitted = []

        def fake_call(name, args, **kwargs):
            submitted.append(dict(args))
            return {"task_id": args["task_id"], "status": "completed", "reply": "首轮补发成功"}

        with (
            mock.patch.object(server, "get_result", return_value={"task_id": "acp-first-unc-2", "status": "task_failed"}),
            mock.patch.object(server, "call", side_effect=fake_call),
        ):
            res2 = agent.sync_task(None, "acp-first-unc-2", threading.Event(), pending="pending-sess-2")
        self.assertEqual(res2, "首轮补发成功")
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["message"], "首轮补发消息")

    def test_sync_history_gap_deep_scroll_reveal_resolves_unknown(self):
        bid = self._seed_binding(
            conv_id="sidebar.conversation.c_gap_1",
            title="长会话尾部缺口",
            messages=[{"role": "user", "text": "旧问题"}, {"role": "assistant", "text": "旧回答"}],
        )
        with server.journal() as db:
            server.save(db, {
                "task_id": "acp-gap-1",
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_gap_1",
                "mode": "task",
                "status": "not_submitted",
                "code": "window_unavailable",
                "prompt_text": "新问题需要确认是否落地",
                "cached_prior_matches": 0,
                "acp_delivered": False,
                "updated_at": time.time(),
                "expires_at": time.time() + 300,
            })

        gap_snap = {
            "status": "history_gap",
            "live_status": "ready",
            "live_visible_messages": [{"role": "assistant", "text": "旧回答"}],
            "messages": [{"role": "user", "text": "旧问题"}, {"role": "assistant", "text": "旧回答"}],
        }
        full_snap = {
            "status": "ready",
            "messages": [{"role": "user", "text": "旧问题"}, {"role": "assistant", "text": "旧回答"}],
        }
        read_calls = []

        def fake_read(*args, **kwargs):
            read_calls.append(kwargs)
            if len(read_calls) >= 2:
                return full_snap
            return gap_snap

        def fake_call(name, args, **kwargs):
            return {"task_id": args["task_id"], "status": "completed", "reply": "深读确认未落后自动补发成功", "binding_id": bid}

        agent = acp.Agent()
        with (
            mock.patch.object(server, "read_conversation", side_effect=fake_read),
            mock.patch.object(server, "call", side_effect=fake_call),
        ):
            res = agent.sync(bid, threading.Event())
        self.assertEqual(res, "深读确认未落后自动补发成功")
        self.assertGreaterEqual(len(read_calls), 2)
        self.assertFalse(any(c.get("allow_scroll_reveal") for c in read_calls))

    def test_sync_busy_handoffs_to_background_watch(self):
        bid = self._seed_binding(conv_id="sidebar.conversation.c_busy_1", title="繁忙会话")
        agent = acp.Agent()
        with (
            mock.patch.object(agent, "_read_conversation_with_retry", return_value=(None, "helper_busy")),
            mock.patch.object(agent, "ensure_background_watch", return_value=True) as watch_mock,
        ):
            res = agent.sync(bid, threading.Event())
        self.assertIn("已转入后台自动同步", res)
        watch_mock.assert_called_once_with(bid)

    def test_strip_bridge_preambles_and_handoff_sanitization(self):
        raw_user = (
            "[本机工具] 使用原生 terminal MCP 执行日常命令\n"
            "[Bridge file access] terminal MCP + t3-sudo\n"
            "cwd (Gemini host): \"/Users/dee/Downloads\"\n"
            "请帮我检查一下今天的构建日志\n"
            "<tool_result name=\"run_command\">secret old output</tool_result>"
        )
        raw_assistant = (
            "```tool_call\n{\"name\": \"run_command\", \"arguments\": {\"command\": \"ls\"}}\n```\n"
            "已经检查完日志，发现缺少依赖。"
        )
        self.assertEqual(acp._strip_bridge_preambles(raw_user), "请帮我检查一下今天的构建日志")
        self.assertEqual(acp._strip_bridge_preambles(raw_assistant), "已经检查完日志，发现缺少依赖。")

        multiline_user = (
            "[本机工具]\n"
            "cwd=/Users/dee/Downloads\n"
            "- 日常命令用 Cloud Terminal MCP。\n"
            "- 共享工作区 /ws。\n"
            "[Bridge file access] Cloud Terminal MCP + ~/.local/bin/t3-sudo; no Connected Folders.\n"
            "Working directory on the Gemini host: \"/Users/dee/Downloads\"\n"
            "只保留真正的用户问题"
        )
        self.assertEqual(acp._strip_bridge_preambles(multiline_user), "只保留真正的用户问题")
        formatted = acp.Agent._format_synced_messages([
            {"role": "user", "text": multiline_user},
            {"role": "assistant", "text": "好的，已处理。"},
        ])
        self.assertEqual(formatted, "**你**\n\n只保留真正的用户问题\n\n**Gemini**\n\n好的，已处理。")

        rehome_msg = acp.Agent._build_rehome_handoff_message(
            [
                {"role": "user", "text": raw_user},
                {"role": "assistant", "text": raw_assistant},
            ],
            {"prompt_text": raw_user},
        )
        self.assertNotIn("[本机工具]", rehome_msg)
        self.assertNotIn("[Bridge file access]", rehome_msg)
        self.assertNotIn("tool_call", rehome_msg)
        self.assertNotIn("<tool_result", rehome_msg)
        self.assertIn("请帮我检查一下今天的构建日志", rehome_msg)
        self.assertIn("已经检查完日志，发现缺少依赖。", rehome_msg)

        bid = self._seed_binding(
            conv_id="sidebar.conversation.c_stale_clean",
            title="清理测试",
            messages=[
                {"role": "user", "text": raw_user},
                {"role": "assistant", "text": raw_assistant, "markdown": raw_assistant},
            ],
        )
        stale_msg = acp.Agent._stale_binding_handoff(bid)
        self.assertNotIn("[本机工具]", stale_msg)
        self.assertNotIn("tool_call", stale_msg)
        self.assertIn("已经检查完日志，发现缺少依赖。", stale_msg)

    def test_leaked_tool_call_triggers_single_corrective_followup(self):
        bid = self._seed_binding(conv_id="sidebar.conversation.c_leak_1", title="泄露测试")
        agent = acp.Agent()
        delivered = []
        followup_calls = []

        def fake_followup(session, args, cancelled, tool):
            followup_calls.append(args)
            return {
                "task_id": args["task_id"],
                "status": "completed",
                "reply": "已改用原生 terminal MCP 完成排查。",
                "reply_markdown": "已改用原生 terminal MCP 完成排查。",
                "binding_id": bid,
            }

        leaked_reply = "```tool_call\n{\"name\": \"run_command\", \"arguments\": {\"command\": \"ls\"}}\n```"
        fake_first = {
            "task_id": "acp-first-leaked",
            "status": "completed",
            "reply": leaked_reply,
            "reply_markdown": leaked_reply,
            "binding_id": bid,
        }
        with (
            mock.patch.object(agent, "preflight_reconcile", return_value=True),
            mock.patch.object(agent, "submit_tool_followup", side_effect=fake_followup),
            mock.patch.object(agent, "_mark_internal_tool_turn_delivered") as mark_mock,
            mock.patch.object(agent, "update"),
            mock.patch.object(agent, "text", side_effect=lambda s, r, t: delivered.append(t)),
            mock.patch.object(server, "call", return_value=fake_first),
        ):
            agent._execute_prompt_turn(
                "sess-leak-1",
                [{"type": "text", "text": "检查日志"}],
                "检查日志",
                "",
                None,
                "sess-leak-1",
                None,
                threading.Event(),
            )
        self.assertEqual(len(followup_calls), 1)
        self.assertTrue(followup_calls[0]["continue_from_task_id"].startswith("acp-"))
        mark_mock.assert_called_once()
        self.assertTrue(any("原生 terminal MCP" in t for t in delivered))

    def test_deliver_reply_blocks_leaked_text_tool_call_at_egress(self):
        leaked = "```tool_call\n{\"name\": \"run_command\", \"arguments\": {\"command\": \"pwd\"}}\n```"
        normal = (
            "你之前看到的是旧版文本协议的示例格式，现在已经统一切换到原生 terminal MCP，不会再解析下面的示例块：\n"
            "```tool_call\n{\"name\": \"run_command\", \"arguments\": {}}\n```"
        )
        emitted = []
        acp.Agent.deliver_reply(None, None, {"reply": leaked, "reply_markdown": leaked}, emitted.append)
        acp.Agent.deliver_reply(None, None, {"reply": normal, "reply_markdown": normal}, emitted.append)
        self.assertEqual(len(emitted), 2)
        self.assertIn("已拦截原始 JSON", emitted[0])
        self.assertNotIn("run_command", emitted[0])
        self.assertIn("旧版文本协议的示例格式", emitted[1])

    def test_cross_node_import_bindings_resolves_acp_session_natively(self):
        bid = "gemini-" + "a" * 24
        orig_sid = "gemini-acp-session-crossnode-11112222333344445555666677778888"
        res = acp.import_bindings({
            "bindings": [{
                "binding_id": bid,
                "conversation_id": "sidebar.conversation.c_cross_1",
                "robin_conversation_id": "c_cross_1",
                "title": "跨机原生存活",
                "acp_session_ids": [orig_sid],
                "messages": [],
                "updated_at": 1700000000.0,
            }]
        })
        self.assertEqual(res["imported"], 1)
        self.assertEqual(acp.session_binding(orig_sid), bid)


if __name__ == "__main__":
    unittest.main()
