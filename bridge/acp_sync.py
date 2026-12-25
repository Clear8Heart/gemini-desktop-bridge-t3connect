"""Sync, live-tracking, auto-retry, and status/diagnostic mixin for ACP Agent."""

import contextlib
import json
import os
from pathlib import Path
import random
import sqlite3
import sys
import threading
import subprocess
import time
import uuid

import chatstore
import delivery_receipts


_ACP_MODULE = None

TRANSIENT_SYNC_STATUSES = frozenset({
    "helper_busy",
    "window_busy",
    "submission_pending",
    "confirmation_pending",
    "helper_timeout",
    "history_read_timeout",
    "read_yielded",
    "ui_deadline",
    "history_changed",
    "ax_control_unavailable",
    "ax_press_failed",
})
SYNC_QUEUE_WAIT_SECONDS = 120.0
SYNC_RACE_WAIT_SECONDS = 6.0
UNAVAILABLE_TRACKING_STATUSES = frozenset({
    "window_unavailable",
    "app_not_running",
    "app_unresponsive",
    "accessibility_required",
    "bridge_unreachable",
    "conversation_not_found",
})
LIVE_TRACK_UNAVAILABLE_LIMIT = 4
LIVE_TRACK_TRANSIENT_LIMIT = 8


def bind_acp_module(mod):
    """Bind the live acp module so tests monkeypatching acp.* take effect."""
    global _ACP_MODULE
    _ACP_MODULE = mod


def _acp():
    if _ACP_MODULE is not None:
        return _ACP_MODULE
    mod = sys.modules.get("acp")
    if mod is not None:
        return mod
    raise RuntimeError("acp_sync requires acp_sync.bind_acp_module(acp_mod) before use")


def _set_watch_cooldown(binding_id, seconds):
    if not binding_id or seconds <= 0:
        return
    acp_watch_mod = getattr(_acp(), "acp_watch", None)
    fn = getattr(acp_watch_mod, "set_watch_cooldown", None)
    if callable(fn):
        with contextlib.suppress(Exception):
            fn(binding_id, seconds)


class SyncMixin:
    @staticmethod
    def _effective_live_state(live, cached_msgs):
        """Unwrap live status & messages, including partial-tail history_gap snapshots."""
        if not isinstance(live, dict):
            return None, cached_msgs, False
        st = live.get("status")
        if st == "history_gap" and live.get("live_status") in {"ready", "running", "task_failed"}:
            visible = live.get("live_visible_messages")
            msgs = visible if isinstance(visible, list) and visible else (live.get("messages") or cached_msgs)
            return live["live_status"], msgs, True
        return st, (live.get("messages") or cached_msgs), False

    @staticmethod
    def _unmatched_visible_tail(cached_msgs, visible_msgs, delivered_keys=None):
        if not isinstance(visible_msgs, list) or not visible_msgs:
            return []
        known_ids = {
            _acp().server.message_identity(m)
            for m in (cached_msgs or [])
            if isinstance(m, dict) and m.get("text")
        }
        delivered_set = {tuple(k) for k in (delivered_keys or []) if isinstance(k, (list, tuple)) and len(k) == 2}
        new_tail = []
        for msg in reversed(visible_msgs):
            if not isinstance(msg, dict) or not msg.get("text"):
                continue
            ident = _acp().server.message_identity(msg)
            if ident in known_ids or ident in delivered_set:
                break
            new_tail.append(msg)
        new_tail.reverse()
        filtered = []
        for idx, msg in enumerate(new_tail):
            nxt = new_tail[idx + 1] if idx + 1 < len(new_tail) else None
            if _acp()._is_internal_tool_message(msg, nxt):
                continue
            filtered.append(msg)
        return filtered

    @staticmethod
    def _prompt_landed_in_history(item, messages, *, partial_tail=False):
        if not item:
            return None
        if item.get("turn_observed"):
            return True
        prompt = item.get("prompt_text") or item.get("acp_first_prompt") or ""
        if not prompt or not isinstance(messages, list):
            return None
        prior = item.get("prior_matches")
        if prior is None:
            prior = item.get("cached_prior_matches", 0)
        prior = int(prior or 0)
        matches = _acp().server.prompt_matches(messages, prompt)
        if matches > prior:
            return True
        if partial_tail:
            return None
        return False

    @staticmethod
    def _is_interrupted_error_turn(item, live_messages=None):
        if item:
            if item.get("status") == "task_failed" and item.get("code") in {
                "gemini_turn_error",
                "gemini_turn_stopped",
                "idle_without_reply",
                "native_recovery_exhausted",
                "native_recovery_starved",
            }:
                return True
            if item.get("phase") == "idle_without_reply":
                return True
        if isinstance(live_messages, list) and live_messages and item:
            prompt = item.get("prompt_text") or item.get("acp_first_prompt") or ""
            if prompt and live_messages[-1].get("role") == "user":
                if _acp().server.message_identity(live_messages[-1]) == _acp().server.message_identity({"role": "user", "text": prompt}):
                    return True
        return False

    @staticmethod
    def _has_reply_after_prompt(item, live_messages):
        if not item or not isinstance(live_messages, list) or not live_messages:
            return False
        if SyncMixin._is_interrupted_error_turn(item, live_messages):
            return False
        prompt = item.get("prompt_text") or item.get("acp_first_prompt") or ""
        if not prompt:
            return live_messages[-1].get("role") == "assistant" and bool((live_messages[-1].get("text") or "").strip())
        target_id = _acp().server.message_identity({"role": "user", "text": prompt})
        last_pos = -1
        for idx, msg in enumerate(live_messages):
            if msg.get("role") == "user" and _acp().server.message_identity(msg) == target_id:
                last_pos = idx
        if last_pos < 0:
            return False
        return any(
            msg.get("role") == "assistant" and bool((msg.get("markdown") or msg.get("text") or "").strip())
            for msg in live_messages[last_pos + 1:]
        )

    @staticmethod
    def _tail_preview_from_messages(messages, *, max_chars=200):
        if not isinstance(messages, list) or not messages:
            return None
        visible = []
        for idx, msg in enumerate(messages):
            nxt = messages[idx + 1] if idx + 1 < len(messages) else None
            if _acp()._is_internal_tool_message(msg, nxt):
                continue
            visible.append(msg)
        if not visible:
            return None
        last = visible[-1]
        role = "Gemini" if last.get("role") == "assistant" else "你"
        raw_body = str(last.get("markdown") or last.get("text") or "")
        if last.get("role") == "user":
            raw_body = _acp()._strip_bridge_preambles(raw_body) or raw_body
        body = " ".join(raw_body.split())
        if not body:
            return None
        if len(body) > max_chars:
            body = body[:max_chars] + "…"
        return f"[{role}] {body}"

    @staticmethod
    def _format_synced_messages(messages, *, raw=False):
        """Format synced Gemini/user messages with unified concise role headers and stripped preambles."""
        acp_mod = _acp()
        blocks = []
        for m in messages:
            role = m.get("role")
            label = "Gemini" if role == "assistant" else "你"
            body = acp_mod.server.best_message_text(m)
            if not raw and role == "user":
                cleaned = acp_mod._strip_bridge_preambles(body)
                if cleaned:
                    body = cleaned
            blocks.append(f"**{label}**\n\n{body}")
        return "\n\n".join(blocks)

    @staticmethod
    def _format_sync_diagnostic_zh(
        *,
        title=None,
        task_id=None,
        live_status=None,
        landed=None,
        tail_preview=None,
        error_detail=None,
        next_cmd=None,
        cached_fallback=False,
    ):
        header = f"### 同步诊断（{title}）" if title else "### 同步诊断"
        lines = [header]
        status_text = _acp()._status_zh(live_status) if live_status else "无法读取"
        if cached_fallback:
            status_text += "（窗口繁忙，缓存快照）" if (not live_status or live_status in TRANSIENT_SYNC_STATUSES) else "（读取受阻，缓存快照）"
        lines.append(f"- **状态**：{status_text}")
        if task_id:
            lines.append(f"- **轮次**：`{task_id}`")
        if landed is True:
            lines.append("- **落地**：已落地")
        elif landed is False:
            lines.append("- **落地**：未落地")
        elif landed == "unknown":
            lines.append("- **落地**：无法确认（已拒绝盲目重发）")
        if tail_preview:
            lines.append(f"- **最新**：{tail_preview}")
        if error_detail:
            lines.append(f"- **原因**：{_acp().localize_error_zh(str(error_detail))}")
        if next_cmd:
            lines.append(f"- **建议**：{next_cmd}")
        return "\n".join(lines)

    @staticmethod
    def _delivered_turn_messages(item=None, result=None):
        prompt = ""
        if isinstance(item, dict):
            prompt = str(item.get("prompt_text") or item.get("acp_first_prompt") or "").strip()
        reply = ""
        if isinstance(result, dict):
            reply = str(result.get("reply") or result.get("reply_markdown") or "").strip()
        if not reply and isinstance(item, dict):
            reply = str(item.get("reply") or item.get("reply_markdown") or "").strip()
        if prompt and reply:
            return [{"role": "user", "text": prompt}, {"role": "assistant", "text": reply}]
        return None

    @staticmethod
    def _advance_sync_cursor(
        binding_id,
        *,
        delivered_turns_count=2,
        delivered_messages=None,
        delivered_uuids=None,
    ):
        if not binding_id:
            return
        try:
            with _acp().server.journal(wait_seconds=4) as db:
                stored = _acp().server.binding(db, binding_id)
                cs = chatstore.read_chatstore_turns(stored.get("conversation_id"))
                turns = cs.get("turns") if cs and cs.get("turns") else []
                delivery_receipts.apply_delivery_receipt(
                    stored,
                    turns,
                    delivered_messages=delivered_messages,
                    delivered_uuids=delivered_uuids,
                    delivered_turns_count=delivered_turns_count,
                    identity_fn=getattr(_acp().server, "message_identity", None),
                )
                _acp().server.save_conversation(db, stored)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            pass

    def _probe_native_task_live(
        self,
        binding_id,
        *,
        budget=2.0,
        use_watch_first=True,
        follow_sidebar=False,
        select_bound=False,
        queue_wait_seconds=0.0,
        cancelled=None,
        acp_session=None,
    ):
        with _acp().server.read_journal() as db:
            try:
                conv = _acp().server.binding(db, binding_id)
            except ValueError as err:
                return None, True, str(err)
        if use_watch_first and conv.get("conversation_id") and _acp().server.daemon_socket_path().exists():
            snap = _acp().server.daemon_watch_snapshot(
                conv["conversation_id"],
                since_version=0,
                long_poll_ms=int(min(float(budget), 1.5) * 1000),
            )
            if isinstance(snap, dict):
                payload = snap.get("payload")
                if snap.get("status") == "ready" and isinstance(payload, dict) and payload.get("status") in {"ready", "running"}:
                    msgs = (
                        _acp().server.visible_messages(payload)
                        if isinstance(payload.get("messages"), list)
                        else conv.get("messages", [])
                    )
                    live = {
                        **_acp().server.expose_conversation(conv, payload["status"]),
                        "title": payload.get("title") or conv.get("title"),
                        "messages": msgs,
                        "unreadable_rows": payload.get("unreadable_rows", 0),
                    }
                    return live, False, None
                if snap.get("sidebar_status") in {"running", "generating"}:
                    chat_silent = snap.get("chat_silent_seconds")
                    if not (
                        isinstance(chat_silent, (int, float))
                        and float(chat_silent) >= float(_acp().server.SILENT_RUNNING_STALL_SECONDS)
                    ):
                        return {**_acp().server.expose_conversation(conv, "running"), "messages": conv.get("messages", [])}, False, None
        deadline = time.monotonic() + max(0.0, float(queue_wait_seconds or 0.0))
        wait_tool = None
        last_live = None
        last_detail = "helper_timeout"
        try:
            while True:
                if cancelled and cancelled.is_set():
                    return None, True, "cancelled"
                try:
                    live = _acp().server.read_conversation(
                        binding_id,
                        follow_sidebar=follow_sidebar,
                        select_bound=select_bound,
                        budget=budget,
                        wait_seconds=4 if queue_wait_seconds > 0 else 1,
                    )
                    last_live = live
                    st = live.get("status") if isinstance(live, dict) else None
                    if st in {"ready", "running", "task_failed"}:
                        return live, False, None
                    if st == "history_gap" and live.get("live_status") in {"ready", "running", "task_failed"}:
                        visible = live.get("live_visible_messages")
                        unwrapped = {
                            **live,
                            "status": live["live_status"],
                            "messages": visible if isinstance(visible, list) and visible else (live.get("messages") or []),
                            "history_gap": True,
                        }
                        return unwrapped, False, None
                    last_detail = (live.get("detail") or st) if isinstance(live, dict) else "helper_timeout"
                    is_transient = st in TRANSIENT_SYNC_STATUSES
                except _acp().server.BridgeBusy as err:
                    last_live = None
                    last_detail = str(err)
                    is_transient = True
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                    return None, True, str(err)
                if not is_transient or queue_wait_seconds <= 0 or time.monotonic() >= deadline:
                    return last_live, True, last_detail
                if acp_session and wait_tool is None:
                    wait_tool = {"toolCallId": f"sync-queue-{uuid.uuid4().hex[:12]}", "kind": "other"}
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call",
                        **wait_tool,
                        "title": "窗口繁忙，正在排队核验并对齐 Gemini 会话…",
                        "status": "in_progress",
                    })
                delay = min(2.5, max(0.2, deadline - time.monotonic()))
                if cancelled:
                    if cancelled.wait(delay):
                        return None, True, "cancelled"
                else:
                    time.sleep(delay)
        finally:
            if acp_session and wait_tool is not None:
                self.update(acp_session, {
                    "sessionUpdate": "tool_call_update",
                    **wait_tool,
                    "title": "已完成 Gemini 窗口排队核验",
                    "status": "completed",
                })

    def _poll_task_with_elicitation(self, session, task_id, cancelled, *, emit=None, binding=None, cwd=None):
        deadline = time.monotonic() + _acp().server.MAX_TRACKING_SECONDS
        interval = 0
        yielded_streak = 0
        input_request = None
        asked_card = None
        answer = None
        answer_retry_count = 0
        answer_next_retry_at = 0.0
        target_session = session or binding
        network_notice = False
        try:
            while _acp().wait_to_poll(task_id, deadline, cancelled, interval):
                use_long_poll = _acp().server.daemon_socket_path().exists()
                poll_started = time.monotonic()
                try:
                    if use_long_poll:
                        lp_ms = 350 if (input_request is not None or answer is not None) else 5000
                        result = _acp().server.get_result(task_id, cancelled=cancelled, long_poll_ms=lp_ms)
                    else:
                        result = _acp().server.get_result(task_id, cancelled=cancelled)
                    binding = binding or result.get("binding_id")
                    target_session = target_session or binding
                    result = _acp().recover_after_reopen(os.environ.get("T3CODE_THREAD_ID"), binding, task_id, result, cancelled)
                except _acp().server.BridgeBusy:
                    interval = 0.5
                    continue
                elapsed = time.monotonic() - poll_started
                if result.get("code") == "helper_busy" and result.get("phase") == "read_yielded":
                    yielded_streak += 1
                    interval = min(5.0, 1.5 * (2 ** min(yielded_streak - 1, 2))) + random.uniform(0.1, 0.6)
                else:
                    yielded_streak = 0
                    if input_request is not None or answer is not None:
                        interval = 0.2
                    else:
                        interval = max(0.2, 5.0 - elapsed) if use_long_poll else 2
                if (target_session and result.get("status") == "running"
                        and result.get("phase") != "waiting_for_input" and not input_request):
                    interrupted = _acp().server.network_interrupted(wake=True)
                    if interrupted != network_notice:
                        network_notice = interrupted
                        message = _acp().NETWORK_WAIT_TITLE if interrupted else "正在同步原任务…"
                        self.update(target_session, {"sessionUpdate": "agent_thought_chunk",
                                                     "content": {"type": "text", "text": message + "\n"}})
                if result.get("phase") == "user_input_required" and result.get("status") == "attention_required":
                    options = tuple(result.get("input_options", ()))
                    question = result.get("input_question")
                    multi_select = bool(result.get("input_multi_select"))
                    text_mode = bool(result.get("input_text_mode"))
                    allows_custom_text = bool(result.get("input_allows_custom_text"))
                    can_skip = bool(result.get("input_can_skip"))
                    card = (question, options, multi_select, text_mode, allows_custom_text, can_skip)
                    if self.elicitation_supported and question and (len(options) >= 2 or text_mode) and not cancelled.is_set():
                        if input_request is None and card != asked_card:
                            input_request = self.ask_task_input(
                                target_session,
                                task_id,
                                question,
                                options,
                                multi_select=multi_select,
                                text_mode=text_mode,
                                allows_custom_text=allows_custom_text,
                                can_skip=can_skip,
                            )
                            asked_card = card
                        if input_request is not None:
                            with self.state_lock:
                                response = self.elicitations.get(input_request)
                                if response is not None:
                                    del self.elicitations[input_request]
                                    input_request = None
                            if response is not None and card == asked_card:
                                value = response.get("result") or {}
                                content = value.get("content") or {}
                                index = content.get("choice")
                                custom_text = content.get("custom_text")
                                valid_indices = {str(i) for i in range(len(options))}
                                if value.get("action") == "accept":
                                    if allows_custom_text and isinstance(custom_text, str) and custom_text.strip():
                                        answer = (card, custom_text.strip())
                                    elif text_mode and not options and isinstance(index, str) and index.strip():
                                        answer = (card, index.strip())
                                    elif multi_select:
                                        raw_list = index if isinstance(index, list) else ([index] if index is not None else [])
                                        norm_list = [str(i) for i in raw_list if isinstance(i, (str, int)) and not isinstance(i, bool)]
                                        picked = [options[int(i)] for i in dict.fromkeys(norm_list) if i in valid_indices]
                                        if picked:
                                            answer = (card, picked)
                                    else:
                                        norm_idx = str(index) if isinstance(index, (str, int)) and not isinstance(index, bool) else None
                                        if norm_idx is not None and norm_idx in valid_indices:
                                            answer = (card, options[int(norm_idx)])
                                    if answer is None:
                                        asked_card = None
                                elif value.get("action") in {"decline", "cancel"} and can_skip:
                                    answer = (card, "__skip__")
                                if answer is not None:
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                        if answer is not None:
                            acp_mod = _acp()
                            if answer[0] != card:
                                answer = None
                                answer_retry_count = 0
                                answer_next_retry_at = 0.0
                            elif time.monotonic() < answer_next_retry_at:
                                pass
                            else:
                                outcome = acp_mod.server.answer_task_input(
                                    task_id, question, options, answer[1], cancelled=cancelled
                                )
                                outcome_status = str(outcome.get("status") or "")
                                if outcome_status in acp_mod.ANSWER_INPUT_DEFERRED_STATUSES:
                                    continue
                                if outcome_status in {"input_selected", "input_submitted", "input_skipped", "task_input_changed", "submission_cancelled"}:
                                    answer = None
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                                elif (
                                    outcome_status in acp_mod.ANSWER_INPUT_RETRYABLE_STATUSES
                                    and answer_retry_count < acp_mod.ANSWER_INPUT_MAX_RETRIES
                                    and not cancelled.is_set()
                                ):
                                    answer_retry_count += 1
                                    backoff = acp_mod.ANSWER_INPUT_RETRY_BACKOFF_SECONDS[
                                        min(answer_retry_count - 1, len(acp_mod.ANSWER_INPUT_RETRY_BACKOFF_SECONDS) - 1)
                                    ]
                                    answer_next_retry_at = time.monotonic() + backoff
                                    interval = min(interval, max(0.2, backoff))
                                else:
                                    detail = str(outcome.get("detail") or outcome_status or "unknown_error")
                                    acp_mod.acp_errors.record_diagnostic(
                                        task_id=task_id,
                                        phase="answer_input_failed",
                                        code=outcome_status or "unknown_error",
                                        recovery_action="reset_asked_card",
                                    )
                                    print(
                                        f"Failed to submit Gemini Desktop answer for {task_id} "
                                        f"({outcome_status or 'unknown_error'}): {detail}",
                                        file=sys.stderr,
                                    )
                                    answer = None
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                                    asked_card = None
                    elif not self.elicitation_supported and question:
                        opt_text = " / ".join(map(str, options[:6])) if options else "（自由文本输入）"
                        return (
                            "failed",
                            {
                                "status": "attention_required",
                                "phase": "user_input_required",
                                "detail": f"Gemini 正在等待交互输入：{question}（选项：{opt_text}）",
                            },
                        )
                elif _acp().should_reset_elicitation_state(result):
                    asked_card = None
                    answer = None
                    answer_retry_count = 0
                    answer_next_retry_at = 0.0
                    if input_request is not None:
                        with self.state_lock:
                            self.elicitations.pop(input_request, None)
                        input_request = None
                if result["status"] == "completed" and not cancelled.is_set():
                    with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
                        item = _acp().server.read_task(db, task_id)
                        delivered = self.deliver_reply(db, item, result, emit)
                    self._advance_sync_cursor(
                        binding,
                        delivered_messages=self._delivered_turn_messages(item, result),
                    )
                    return ("completed", delivered)
                if cancelled.is_set():
                    return ("cancelled", None)
                if result["status"] not in _acp().TRACKING_STATES:
                    return ("failed", result)
            return ("cancelled", None)
        finally:
            if input_request is not None:
                with self.state_lock:
                    self.elicitations.pop(input_request, None)

    def _read_conversation_with_retry(
        self,
        session,
        *,
        cancelled=None,
        budget=None,
        wait_seconds=4,
        retries=2,
        queue_wait_seconds=0.0,
        acp_session=None,
    ):
        """Read live Gemini conversation state, queuing in running state when the window is transiently busy."""
        last_live = None
        last_err = None
        use_queue = float(queue_wait_seconds or 0.0) > 0.0
        deadline = time.monotonic() + max(0.0, float(queue_wait_seconds or 0.0))
        wait_tool = None
        attempt = 0
        try:
            while True:
                if cancelled and cancelled.is_set():
                    return last_live, last_err
                try:
                    live = _acp().server.read_conversation(
                        session,
                        follow_sidebar=True,
                        select_bound=True,
                        budget=budget or _acp().server.BOUND_READ_SECONDS,
                        wait_seconds=wait_seconds,
                    )
                    last_live = live
                    last_err = None
                    st = live.get("status") if isinstance(live, dict) else None
                    if st not in TRANSIENT_SYNC_STATUSES:
                        return live, None
                    is_transient = True
                except _acp().server.BridgeBusy as err:
                    last_err = str(err)
                    st = None
                    is_transient = True
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                    last_err = str(err)
                    st = None
                    is_transient = False
                if not is_transient:
                    if not use_queue and attempt < retries:
                        pass
                    else:
                        return last_live, last_err
                if use_queue:
                    if time.monotonic() >= deadline:
                        return last_live, last_err
                    if acp_session and wait_tool is None:
                        wait_tool = {"toolCallId": f"sync-queue-{uuid.uuid4().hex[:12]}", "kind": "other"}
                        self.update(acp_session, {
                            "sessionUpdate": "tool_call",
                            **wait_tool,
                            "title": "窗口繁忙，正在排队读取并对齐 Gemini 会话…",
                            "status": "in_progress",
                        })
                    delay = min(2.5, max(0.2, deadline - time.monotonic()))
                else:
                    if attempt >= retries:
                        return last_live, last_err
                    base_delay = 3.0 if st == "submission_pending" else 2.0
                    delay = base_delay * (attempt + 1)
                attempt += 1
                if cancelled:
                    if cancelled.wait(delay):
                        return last_live, last_err
                else:
                    time.sleep(delay)
        finally:
            if acp_session and wait_tool is not None:
                self.update(acp_session, {
                    "sessionUpdate": "tool_call_update",
                    **wait_tool,
                    "title": "已完成 Gemini 窗口排队读取",
                    "status": "completed",
                })

    @staticmethod
    def _deliver_stored_delta(
        session,
        *,
        emit=None,
        empty_message="当前 Gemini 任务没有新的可读消息。",
        live_messages=None,
        is_history_gap=False,
        allow_scroll_reveal=True,
        cancelled=None,
    ):
        if not session:
            return empty_message
        acp_mod = _acp()
        t3_adapter_mod = getattr(acp_mod, "t3_adapter", None)
        t3_userdata_fn = getattr(acp_mod, "t3_userdata", None)
        t3_userdata_val = (
            t3_userdata_fn()
            if callable(t3_userdata_fn)
            else getattr(acp_mod, "T3_USERDATA", None)
        )
        resolve_fn = getattr(acp_mod, "resolve_t3_thread_id", None)
        resolved_t3_thread = None
        if t3_adapter_mod is not None and t3_userdata_val is not None and resolve_fn is not None:
            try:
                resolved_t3_thread = resolve_fn(session, persist=False)
            except Exception:  # noqa: BLE001
                resolved_t3_thread = None

        def _evaluate_once(cur_live_messages, cur_is_gap):
            with acp_mod.server.read_journal() as rdb:
                if rdb is None:
                    return ("legacy", ([], False), 0, 0)
                raw_stored = acp_mod.server.binding(rdb, session)
                stored = dict(raw_stored)
                if isinstance(raw_stored.get("synced_uuids"), dict):
                    stored["synced_uuids"] = dict(raw_stored["synced_uuids"])
                previous = list(stored.get("sync_cursor", []))
                messages = list(stored["messages"])
                had_recovered_tail = bool(stored.pop("sync_tail_recovered", False))
                delta = acp_mod.unsynced_messages(
                    rdb,
                    session,
                    previous,
                    messages,
                    recovered_tail=had_recovered_tail,
                )
            used_gap_tail = False
            if not delta and cur_is_gap and cur_live_messages:
                delta = SyncMixin._unmatched_visible_tail(
                    messages, cur_live_messages, stored.get("sync_gap_delivered")
                )
                used_gap_tail = bool(delta)

            # Read ChatStore and reconcile against T3 statev2.sqlite outside the tasks.sqlite3 write lock.
            cs = chatstore.read_chatstore_turns(stored.get("conversation_id"))
            if cs and cs.get("turns"):
                turns = cs["turns"]
                dirty = False
                if "synced_uuids" not in stored:
                    stored["synced_uuids"] = chatstore.bootstrap_synced_uuids(stored, turns)
                    dirty = True
                pruned = []
                if t3_adapter_mod is not None and t3_userdata_val is not None and resolved_t3_thread:
                    pruned = t3_adapter_mod.reconcile_synced_uuids_with_t3(
                        session,
                        stored,
                        userdata=t3_userdata_val,
                        thread_id=resolved_t3_thread,
                    )
                    if pruned:
                        dirty = True
                missing_turns = chatstore.compute_unsynced_turns(stored, turns)
                if not missing_turns:
                    with acp_mod.server.journal(wait_seconds=4) as db:
                        cur_stored = acp_mod.server.binding(db, session)
                        if had_recovered_tail:
                            cur_stored.pop("sync_tail_recovered", None)
                        if dirty and "synced_uuids" in stored:
                            cur_stored["synced_uuids"] = stored["synced_uuids"]
                        cur_stored["sync_cursor"] = messages
                        acp_mod.server.save_conversation(db, cur_stored)
                    return ("done", empty_message, 0, 0)
                if dirty:
                    with acp_mod.server.journal(wait_seconds=4) as db:
                        cur_stored = acp_mod.server.binding(db, session)
                        if had_recovered_tail:
                            cur_stored.pop("sync_tail_recovered", None)
                        cur_stored["synced_uuids"] = stored["synced_uuids"]
                        acp_mod.server.save_conversation(db, cur_stored)
                candidates = delta if delta else (
                    SyncMixin._unmatched_visible_tail(
                        messages, cur_live_messages, stored.get("sync_gap_delivered")
                    )
                    if cur_live_messages
                    else []
                )
                if not candidates and pruned and messages:
                    candidates = list(messages)
                matched_turns, matched_msgs = chatstore.match_tail_messages_for_turns(
                    missing_turns,
                    candidates,
                    is_internal_fn=acp_mod._is_internal_tool_message,
                )
                if not matched_msgs:
                    synced_map = stored.get("synced_uuids") or {}
                    max_synced_idx = max(
                        (
                            int(v.get("index", -1))
                            for v in synced_map.values()
                            if isinstance(v, dict)
                        ),
                        default=-1,
                    )
                    tail_confirmed_unchanged = (
                        not cur_is_gap
                        and bool(cur_live_messages)
                        and bool(messages)
                        and acp_mod.server.message_identity(cur_live_messages[-1])
                        == acp_mod.server.message_identity(messages[-1])
                    )
                    all_stale_metadata_or_holes = all(
                        (
                            (tail_confirmed_unchanged and t.get("uuid") in synced_map)
                            or (max_synced_idx >= 0 and int(t.get("index", 0)) < max_synced_idx)
                        )
                        for t in missing_turns
                    )
                    if all_stale_metadata_or_holes:
                        chatstore.record_synced_turns(stored, missing_turns)
                        with acp_mod.server.journal(wait_seconds=4) as db:
                            cur_stored = acp_mod.server.binding(db, session)
                            if had_recovered_tail:
                                cur_stored.pop("sync_tail_recovered", None)
                            cur_stored["synced_uuids"] = stored["synced_uuids"]
                            cur_stored["sync_cursor"] = messages
                            acp_mod.server.save_conversation(db, cur_stored)
                        return ("done", empty_message, 0, 0)
                return (
                    "chatstore",
                    (missing_turns, matched_turns, matched_msgs, used_gap_tail),
                    len(missing_turns),
                    len(matched_turns),
                )
            return ("legacy", (delta, used_gap_tail), len(delta), len(delta))

        mode, payload, missing_count, matched_count = _evaluate_once(live_messages, is_history_gap)
        if mode == "done":
            _set_watch_cooldown(session, 180.0)
            return payload

        if (
            mode == "chatstore"
            and missing_count > matched_count
            and allow_scroll_reveal
            and not (cancelled and cancelled.is_set())
        ):
            # Non-scrolling native display fusion:
            # 1) Prefer live WatchHub snapshot from BridgeDaemon (zero UI scrolling).
            # 2) Fall back to a non-scrolling native tail read (copy-button + visible rows).
            native_live = None
            try:
                with acp_mod.server.read_journal() as rdb:
                    conv_snap = acp_mod.server.binding(rdb, session)
                conv_id = conv_snap.get("conversation_id")
                if conv_id and acp_mod.server.daemon_socket_path().exists():
                    watch_snap = acp_mod.server.daemon_watch_snapshot(
                        conv_id, since_version=0, long_poll_ms=250
                    )
                    if isinstance(watch_snap, dict) and watch_snap.get("status") == "ready":
                        wp = watch_snap.get("payload")
                        if isinstance(wp, dict) and wp.get("status") in {"ready", "running"} and isinstance(wp.get("messages"), list):
                            native_live = {
                                "status": wp.get("status"),
                                "messages": acp_mod.server.visible_messages(wp),
                            }
            except Exception:  # noqa: BLE001
                native_live = None
            if isinstance(native_live, dict):
                n_status, n_msgs, n_gap = SyncMixin._effective_live_state(native_live, live_messages or [])
                if n_status in {"ready", "running", "task_failed"}:
                    mode, payload, missing_count, matched_count = _evaluate_once(n_msgs, n_gap)
                    if mode == "done":
                        _set_watch_cooldown(session, 180.0)
                        return payload
            if mode == "chatstore" and missing_count > matched_count:
                refreshed_live = None
                try:
                    refreshed_live = acp_mod.server.read_conversation(
                        session,
                        follow_sidebar=True,
                        select_bound=True,
                        budget=acp_mod.server.BOUND_READ_SECONDS,
                        wait_seconds=4,
                        allow_scroll_reveal=False,
                    )
                except TypeError:
                    try:
                        refreshed_live = acp_mod.server.read_conversation(
                            session,
                            follow_sidebar=True,
                            select_bound=True,
                            budget=acp_mod.server.BOUND_READ_SECONDS,
                            wait_seconds=4,
                        )
                    except Exception:  # noqa: BLE001
                        refreshed_live = None
                except Exception:  # noqa: BLE001
                    refreshed_live = None
                if isinstance(refreshed_live, dict):
                    r_status, r_msgs, r_gap = SyncMixin._effective_live_state(refreshed_live, live_messages or [])
                    if r_status in {"ready", "running", "task_failed"}:
                        mode, payload, missing_count, matched_count = _evaluate_once(r_msgs, r_gap)
                        if mode == "done":
                            _set_watch_cooldown(session, 180.0)
                            return payload

        with acp_mod.server.journal(wait_seconds=4) as db:
            stored = acp_mod.server.binding(db, session)
            messages = stored["messages"]
            if mode == "chatstore":
                missing_turns, matched_turns, matched_msgs, used_gap_tail = payload
                synced_map = stored.get("synced_uuids") or {}
                prior_max_synced_idx = max(
                    (
                        int(v.get("index", -1))
                        for v in synced_map.values()
                        if isinstance(v, dict)
                    ),
                    default=-1,
                )
                if not matched_msgs:
                    if (
                        prior_max_synced_idx >= 0
                        and int(missing_turns[-1].get("index", 0)) < prior_max_synced_idx
                    ):
                        chatstore.record_synced_turns(stored, missing_turns)
                        stored["sync_cursor"] = messages
                        acp_mod.server.save_conversation(db, stored)
                        _set_watch_cooldown(session, 180.0)
                        return empty_message
                    acp_mod.server.save_conversation(db, stored)
                    max_idx = missing_turns[-1]["index"]
                    gap_msg = (
                        f"检测到 Gemini App 中有 {len(missing_turns)} 条新消息尚未同步（最新索引 #{max_idx}），"
                        "当前原生展示区尚未渲染对应正文（未推进同步水位）。请确认 Gemini 窗口已打开该会话且未锁屏后重试 `/sync`。"
                    )
                    if emit:
                        emit(gap_msg)
                        return ""
                    return gap_msg
                reply = SyncMixin._format_synced_messages(matched_msgs)
                matched_uuids = {t.get("uuid") for t in matched_turns}
                unmatched_turns = [t for t in missing_turns if t.get("uuid") not in matched_uuids]
                stale_holes = [
                    t for t in unmatched_turns
                    if prior_max_synced_idx >= 0 and int(t.get("index", 0)) < prior_max_synced_idx
                ]
                genuine_remaining = [
                    t for t in unmatched_turns
                    if not (prior_max_synced_idx >= 0 and int(t.get("index", 0)) < prior_max_synced_idx)
                ]
                if genuine_remaining:
                    reply += (
                        f"\n\n> 仍有 {len(genuine_remaining)} 条更早未同步消息不在可见视口"
                        f"（最新 #{missing_turns[-1]['index']}，未推进水位）。"
                    )
                if emit and reply:
                    emit(reply)
                chatstore.record_synced_turns(stored, [*stale_holes, *matched_turns])
                if not genuine_remaining:
                    stored["sync_cursor"] = messages
                if used_gap_tail:
                    delivered = list(stored.get("sync_gap_delivered") or [])
                    for m in matched_msgs:
                        key = list(acp_mod.server.message_identity(m))
                        if key not in delivered:
                            delivered.append(key)
                    stored["sync_gap_delivered"] = delivered[-20:]
                acp_mod.server.save_conversation(db, stored)
                _set_watch_cooldown(session, 20.0)
                return "" if emit else reply

            delta, used_gap_tail = payload
            if not delta:
                _set_watch_cooldown(session, 180.0)
                return empty_message
            reply = SyncMixin._format_synced_messages(delta)
            if emit and reply:
                emit(reply)
            if used_gap_tail:
                delivered = list(stored.get("sync_gap_delivered") or [])
                for m in delta:
                    key = list(acp_mod.server.message_identity(m))
                    if key not in delivered:
                        delivered.append(key)
                stored["sync_gap_delivered"] = delivered[-20:]
            stored["sync_cursor"] = messages
            acp_mod.server.save_conversation(db, stored)
        _set_watch_cooldown(session, 20.0)
        return "" if emit else reply

    @staticmethod
    def _flush_completed_history_before_running(
        session,
        *,
        live_messages=None,
        is_history_gap=False,
        emit=None,
    ):
        """Emit any completed historical turns missed before the currently running Gemini turn."""
        if not session or emit is None:
            return False
        acp_mod = _acp()
        with acp_mod.server.journal(wait_seconds=4) as db:
            stored = acp_mod.server.binding(db, session)
            cs = chatstore.read_chatstore_turns(stored.get("conversation_id"))
            if not cs or not cs.get("turns"):
                return False
            turns = cs["turns"]
            if "synced_uuids" not in stored:
                stored["synced_uuids"] = chatstore.bootstrap_synced_uuids(stored, turns)
            missing_turns = chatstore.compute_unsynced_turns(stored, turns)
            if len(missing_turns) < 2:
                return False
            # Exclude the actively running tail turn (or active [user, assistant] pair).
            if (
                len(missing_turns) >= 2
                and missing_turns[-1].get("role") == "assistant"
                and missing_turns[-2].get("role") == "user"
            ):
                completed_missing = missing_turns[:-2]
            else:
                completed_missing = missing_turns[:-1]
            if not completed_missing:
                return False
            messages = stored["messages"]
            candidates = acp_mod.unsynced_messages(
                db,
                session,
                stored.get("sync_cursor", []),
                messages,
                recovered_tail=False,
            )
            if not candidates and live_messages:
                candidates = SyncMixin._unmatched_visible_tail(
                    messages, live_messages, stored.get("sync_gap_delivered")
                )
            if not candidates:
                return False
            # Trim active trailing message(s) from candidates if they correspond to the running turn
            active_tail = missing_turns[len(completed_missing) :]
            trimmed = list(candidates)
            for active_turn in reversed(active_tail):
                if trimmed and trimmed[-1].get("role") == active_turn.get("role"):
                    trimmed.pop()
            matched_turns, matched_msgs = chatstore.match_tail_messages_for_turns(
                completed_missing,
                trimmed,
                is_internal_fn=acp_mod._is_internal_tool_message,
            )
            if not matched_msgs:
                return False
            reply = SyncMixin._format_synced_messages(matched_msgs)
            emit(reply)
            chatstore.record_synced_turns(stored, matched_turns)
            acp_mod.server.save_conversation(db, stored)
            return True

    def _recover_failed_live_turn(
        self,
        session,
        item,
        live_messages,
        *,
        cancelled,
        emit=None,
        acp_session=None,
        title=None,
        auto_resend_used=False,
        is_history_gap=False,
    ):
        """Automatically recover a conversation whose live Gemini state is task_failed."""
        rec = item if isinstance(item, dict) else {"task_id": None, "mode": "task"}
        landed = self._prompt_landed_in_history(rec, live_messages, partial_tail=is_history_gap) if item else None
        has_payload = bool((rec.get("prompt_text") or rec.get("acp_first_prompt") or "").strip())
        mode = "resend" if (landed is False and has_payload) else "continue"
        return self._auto_resend_or_continue(
            acp_session or session,
            session,
            rec,
            mode=mode,
            cancelled=cancelled,
            emit=emit,
            auto_resend_used=auto_resend_used,
            title=title,
            tail_preview=self._tail_preview_from_messages(live_messages),
        )

    @staticmethod
    def _build_rehome_handoff_message(cached_messages, item):
        strip_fn = _acp()._strip_bridge_preambles
        original = strip_fn(((item or {}).get("prompt_text") or (item or {}).get("acp_first_prompt") or "").strip())
        history = [
            m for m in (cached_messages or [])
            if isinstance(m, dict)
            and m.get("role") in {"user", "assistant"}
            and strip_fn(m.get("text") or m.get("markdown") or "")
        ]
        has_assistant = any(m.get("role") == "assistant" for m in history)
        if not has_assistant:
            return original
        lines = []
        budget = 2400
        for msg in history[-6:]:
            role_label = "助手" if msg.get("role") == "assistant" else "用户"
            text = " ".join(strip_fn(msg.get("text") or msg.get("markdown") or "").split())
            if not text:
                continue
            if len(text) > 450:
                text = text[:447] + "..."
            entry = f"- {role_label}：{text}"
            if budget - len(entry) < 0 and lines:
                break
            lines.append(entry)
            budget -= len(entry)
        tail_request = original or "请基于上述上下文继续完成上一轮未完成的任务。"
        return (
            "[会话重建接续上下文] 原 Gemini 会话已从侧边栏/搜索中丢失，以下为最近对话摘要，请在此上下文基础上继续：\n"
            + "\n".join(lines)
            + "\n\n[待继续/补发的当前请求]\n"
            + tail_request
        )

    @staticmethod
    def _rehome_binding_from_submission(old_binding_id, submitted, new_task_id):
        if not old_binding_id:
            return False
        with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
            try:
                stored = _acp().server.binding(db, old_binding_id)
            except ValueError:
                return False
            rec = _acp().server.read_task(db, new_task_id) if new_task_id else None
            sub_dict = submitted if isinstance(submitted, dict) else {}
            temp_binding_id = (rec or {}).get("binding_id") or sub_dict.get("binding_id")
            new_conv_id = (rec or {}).get("conversation_id") or sub_dict.get("conversation_id")
            new_robin_id = (rec or {}).get("robin_conversation_id") or sub_dict.get("robin_conversation_id")
            new_title = (
                (rec or {}).get("window_title")
                or sub_dict.get("window_title")
                or sub_dict.get("title")
                or ""
            ).removeprefix("Gemini - ").strip()
            if temp_binding_id and temp_binding_id != old_binding_id:
                try:
                    temp_conv = _acp().server.binding(db, temp_binding_id)
                except ValueError:
                    temp_conv = None
                if temp_conv:
                    new_conv_id = new_conv_id or temp_conv.get("conversation_id")
                    new_robin_id = new_robin_id or temp_conv.get("robin_conversation_id")
                    if not new_title:
                        new_title = (temp_conv.get("title") or "").strip()
            if new_conv_id and new_conv_id != stored.get("conversation_id"):
                stored["conversation_id"] = new_conv_id
                if new_robin_id and new_robin_id != stored.get("robin_conversation_id"):
                    stored["robin_conversation_id"] = new_robin_id
                else:
                    stored.pop("robin_conversation_id", None)
                if new_title and new_title != "Gemini Task":
                    stored["title"] = new_title
                for stale_key in (
                    "synced_uuids",
                    "sync_cursor",
                    "sync_gap_delivered",
                    "sync_tail_recovered",
                    "reconciled_rolled_back_ordinal",
                    "reconciled_zero_asst_thread",
                    "diverged_from_t3",
                    "diverged_detail",
                ):
                    stored.pop(stale_key, None)
                stored["messages"] = []
                stored["updated_at"] = time.time()
                _acp().server.save_conversation(db, stored)
            if rec and (rec.get("binding_id") != old_binding_id or (new_conv_id and rec.get("conversation_id") != new_conv_id)):
                rec["binding_id"] = old_binding_id
                if new_conv_id:
                    rec["conversation_id"] = new_conv_id
                rec.pop("acp_session", None)
                _acp().server.save(db, rec)
            if temp_binding_id and temp_binding_id != old_binding_id:
                with db:
                    db.execute("DELETE FROM conversation WHERE id=?", (temp_binding_id,))
            return bool(new_conv_id)

    def _handle_missing_conversation(
        self,
        session,
        latest,
        cached_msgs,
        *,
        live,
        read_err,
        live_title,
        cancelled,
        emit=None,
        acp_session=None,
        force_retry=False,
    ):
        has_assistant = any(
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and (m.get("text") or m.get("markdown") or "").strip()
            for m in (cached_msgs or [])
        )
        has_payload = bool(latest and (latest.get("prompt_text") or latest.get("acp_first_prompt") or "").strip())
        latest_recoverable = bool(
            latest
            and (
                force_retry
                or (
                    not latest.get("acp_delivered")
                    and latest.get("status") in {"task_failed", "not_submitted", "timed_out", "submission_unknown"}
                )
            )
        )
        if latest_recoverable and (has_payload or has_assistant):
            return self._auto_resend_or_continue(
                session,
                session,
                latest,
                mode="resend",
                cancelled=cancelled,
                emit=emit,
                title=live_title,
                tail_preview=self._tail_preview_from_messages(cached_msgs),
                rehome_missing_conversation=True,
                cached_messages=cached_msgs,
                acp_session=acp_session,
            )
        return self._format_sync_diagnostic_zh(
            title=live_title,
            task_id=latest.get("task_id") if latest else None,
            live_status="conversation_not_found",
            landed="unknown",
            tail_preview=self._tail_preview_from_messages(cached_msgs),
            error_detail=(
                (live.get("detail") if isinstance(live, dict) else None)
                or read_err
                or "在 Gemini 侧边栏和搜索中均未找到原绑定会话（可能已被删除或首轮未能创建会话）。"
            ),
            next_cmd="原 Gemini 会话已无法在侧边栏/搜索中定位。请发送 `/sync retry` 在新会话中重建并接续，或直接发送新消息。",
        )

    def _bridge_live_attention_required(
        self,
        session,
        latest,
        live,
        *,
        cancelled,
        emit=None,
        acp_session=None,
        title=None,
        cached_msgs=None,
    ):
        live_dict = live if isinstance(live, dict) else {}
        live_msgs = live_dict.get("messages") or cached_msgs or []
        has_bridgeable_card = bool(
            live_dict.get("phase") == "user_input_required"
            or live_dict.get("input_question")
            or (latest and latest.get("phase") == "user_input_required")
            or (latest and latest.get("status") in _acp().TRACKING_STATES)
        )
        if latest and latest.get("task_id") and getattr(self, "elicitation_supported", False) and has_bridgeable_card:
            outcome, payload = self._poll_task_with_elicitation(
                acp_session or session,
                latest["task_id"],
                cancelled,
                emit=emit,
                binding=session,
            )
            if outcome == "completed":
                return payload
            if outcome == "cancelled":
                return None
            if isinstance(payload, dict) and payload.get("detail"):
                return self._format_sync_diagnostic_zh(
                    title=title,
                    task_id=latest.get("task_id"),
                    live_status=payload.get("status") or "attention_required",
                    landed="unknown",
                    tail_preview=self._tail_preview_from_messages(live_msgs),
                    error_detail=payload.get("detail"),
                    next_cmd="请在 Gemini 窗口处理确认/输入卡片后再发 `/sync`。",
                )
        return self._format_sync_diagnostic_zh(
            title=title,
            task_id=latest.get("task_id") if latest else None,
            live_status="attention_required",
            landed="unknown",
            tail_preview=self._tail_preview_from_messages(live_msgs),
            error_detail=live_dict.get("detail") or "Gemini 当前正在等待系统或窗口确认。",
            next_cmd="请在 Gemini 窗口处理确认/输入卡片后再发 `/sync`。",
        )

    def _deep_read_history_gap(self, session, item, live_messages, is_history_gap, *, cancelled):
        landed = self._prompt_landed_in_history(item, live_messages, partial_tail=is_history_gap)
        if landed is not None or not is_history_gap or not session:
            return landed, live_messages, is_history_gap
        if cancelled and cancelled.is_set():
            return landed, live_messages, is_history_gap
        deep_live = None
        try:
            with _acp().server.read_journal() as rdb:
                conv_snap = _acp().server.binding(rdb, session)
            conv_id = conv_snap.get("conversation_id")
            if conv_id and _acp().server.daemon_socket_path().exists():
                watch_snap = _acp().server.daemon_watch_snapshot(
                    conv_id, since_version=0, long_poll_ms=250
                )
                if isinstance(watch_snap, dict) and watch_snap.get("status") == "ready":
                    wp = watch_snap.get("payload")
                    if isinstance(wp, dict) and wp.get("status") in {"ready", "running"} and isinstance(wp.get("messages"), list):
                        deep_live = {
                            "status": wp.get("status"),
                            "messages": _acp().server.visible_messages(wp),
                        }
        except Exception:  # noqa: BLE001
            deep_live = None
        if not isinstance(deep_live, dict):
            try:
                deep_live = _acp().server.read_conversation(
                    session,
                    follow_sidebar=True,
                    select_bound=True,
                    budget=_acp().server.BOUND_READ_SECONDS,
                    wait_seconds=4,
                    allow_scroll_reveal=False,
                )
            except TypeError:
                try:
                    deep_live = _acp().server.read_conversation(
                        session,
                        follow_sidebar=True,
                        select_bound=True,
                        budget=_acp().server.BOUND_READ_SECONDS,
                        wait_seconds=4,
                    )
                except Exception:  # noqa: BLE001
                    deep_live = None
            except Exception:  # noqa: BLE001
                deep_live = None
        if isinstance(deep_live, dict):
            deep_status, deep_msgs, deep_gap = self._effective_live_state(deep_live, live_messages)
            if deep_status in {"ready", "running", "task_failed"}:
                live_messages = deep_msgs
                is_history_gap = deep_gap
                landed = self._prompt_landed_in_history(item, live_messages, partial_tail=is_history_gap)
        if landed is None and item and live_messages:
            prompt_norm = " ".join(((item.get("prompt_text") or item.get("acp_first_prompt") or "")).split())
            if len(prompt_norm) >= 60:
                head = prompt_norm[:40]
                tail = prompt_norm[-40:]
                for msg in live_messages:
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        norm_msg = " ".join((msg.get("text") or "").split())
                        if head in norm_msg and tail in norm_msg:
                            landed = True
                            break
        return landed, live_messages, is_history_gap

    def _handoff_busy_sync_to_watch(self, session, latest, *, title=None, cached_msgs=None, error_detail=None, is_retry=False):
        if session and self.ensure_background_watch(session):
            return "Gemini 窗口当前繁忙，已转入后台自动同步，窗口空闲后会自动推送最新结果。"
        return self._format_sync_diagnostic_zh(
            title=title,
            task_id=latest.get("task_id") if latest else None,
            live_status="helper_busy",
            landed="unknown",
            tail_preview=self._tail_preview_from_messages(cached_msgs or []),
            error_detail=error_detail,
            next_cmd=(
                "已自动重试 2 次读取仍受阻。请稍后再试 `/sync retry` 或 `/sync status`。"
                if is_retry
                else "已自动重试 2 次读取仍受阻。请稍后再试 `/sync` 或发送 `/sync status`。"
            ),
            cached_fallback=True,
        )

    def _claim_or_resend_unconfirmed_first_turn(self, task_id, item, cancelled, *, pending=None, emit=None, acp_session=None):
        result = None
        try:
            result = _acp().server.get_result(task_id, force_lookup=True, cancelled=cancelled, budget=20)
        except (_acp().server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error):
            result = None
        if cancelled and cancelled.is_set():
            return None
        if isinstance(result, dict) and result.get("status") == "completed":
            with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
                rec = _acp().server.read_task(db, task_id) or dict(item)
                delivered = self.deliver_reply(db, rec, result, emit)
            self._advance_sync_cursor(
                rec.get("binding_id") or result.get("binding_id"),
                delivered_messages=self._delivered_turn_messages(rec, result),
            )
            return delivered
        with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
            rec = _acp().server.read_task(db, task_id) or dict(item)
            claimed_binding = rec.get("binding_id") or (result.get("binding_id") if isinstance(result, dict) else None)
            claimed_conv = rec.get("conversation_id") or (result.get("conversation_id") if isinstance(result, dict) else None)
        if claimed_binding or claimed_conv:
            outcome, payload = self._poll_task_with_elicitation(
                acp_session or claimed_binding or pending,
                task_id,
                cancelled,
                emit=emit,
                binding=claimed_binding,
            )
            if outcome == "completed":
                return payload
            if outcome == "cancelled":
                return None
            return self._format_sync_diagnostic_zh(
                task_id=task_id,
                live_status=payload.get("status") if isinstance(payload, dict) else "task_failed",
                landed=True,
                error_detail=(payload.get("detail") or payload.get("code")) if isinstance(payload, dict) else str(payload),
                next_cmd="已认领首轮会话但尚未完成，可发送 `/sync` 或 `/sync retry` 继续。",
            )
        has_payload = bool((item.get("prompt_text") or item.get("acp_first_prompt") or "").strip())
        res_status = result.get("status") if isinstance(result, dict) else None
        if has_payload and res_status in {"task_failed", "not_submitted"}:
            return self._auto_resend_or_continue(
                None,
                None,
                item,
                mode="resend",
                cancelled=cancelled,
                emit=emit,
                pending=pending,
                title=item.get("window_title"),
                acp_session=acp_session,
            )
        return self._format_sync_diagnostic_zh(
            task_id=task_id,
            live_status="conversation_not_found",
            landed="unknown",
            error_detail="未能确认首轮消息是否落地，且尚未识别出对应会话。",
            next_cmd="可发送 `/sync retry` 重新发送首轮消息，或直接发送新的完整请求。",
        )

    def _auto_resend_or_continue(
        self,
        session,
        binding,
        item,
        *,
        mode,
        cancelled,
        emit=None,
        pending=None,
        auto_resend_used=False,
        title=None,
        tail_preview=None,
        rehome_missing_conversation=False,
        cached_messages=None,
        acp_session=None,
    ):
        if item.get('image_route') == 'terminal':
            return '这轮任务使用了临时图片路径，未自动重发。请先核对原任务，如需重试请重新附图。'
        if auto_resend_used:
            return self._format_sync_diagnostic_zh(
                title=title,
                task_id=item.get("task_id"),
                live_status="task_failed",
                landed=(mode == "continue"),
                tail_preview=tail_preview,
                error_detail="本次 /sync 已执行过 1 次自动补发/续跑，未再重复发送。",
                next_cmd="请发送 `/sync retry` 手动重试，或发送 `/sync tail` 查看最新输出。",
            )
        task_mode = item.get("mode") or "task"
        submit_args = {
            "task_id": "acp-" + uuid.uuid4().hex,
            "timeout_seconds": _acp().server.MAX_TRACKING_SECONDS,
        }
        if binding and not rehome_missing_conversation:
            submit_args["binding_id"] = binding
        if item.get("model"):
            submit_args["model"] = item["model"]
        if item.get("effort"):
            submit_args["effort"] = item["effort"]
        if mode == "resend":
            files = list(item.get("files") or [])
            missing = [p for p in files if not Path(p).is_file()]
            if missing:
                return self._format_sync_diagnostic_zh(
                    title=title,
                    task_id=item.get("task_id"),
                    live_status="not_submitted",
                    landed=False,
                    tail_preview=tail_preview,
                    error_detail=f"附件文件已丢失，已中止补发：{', '.join(missing)}",
                    next_cmd="请重新上传附件后再发送，或发送 `/sync status` 查看当前状态。",
                )
            original_text = item.get("prompt_text") or item.get("acp_first_prompt") or ""
            payload_text = (
                self._build_rehome_handoff_message(cached_messages, item)
                if rehome_missing_conversation
                else original_text
            )
            if not payload_text.strip():
                return self._format_sync_diagnostic_zh(
                    title=title,
                    task_id=item.get("task_id"),
                    live_status="not_submitted",
                    landed=False,
                    tail_preview=tail_preview,
                    error_detail="未找到可补发的原始消息内容。",
                    next_cmd="请重新发送消息，或发送 `/sync status` 查看会话状态。",
                )
            submit_args["message"] = payload_text
            already_prefixed = item.get("files_via_bridge") and original_text.startswith(
                (_acp().server.BRIDGE_FILE_HEADER, _acp().server.BRIDGE_FILE_HEADER_COMPACT)
            )
            if files:
                if not already_prefixed:
                    submit_args["files"] = files
                else:
                    native_images, _ = _acp().server.split_bridge_and_native_files(files)
                    if native_images:
                        submit_args["files"] = native_images
        else:
            submit_args["message"] = "请继续完成上一轮未完成的任务。如已有部分进展请直接接续，不要重复已完成的操作。"
        if rehome_missing_conversation and acp_session:
            self.update(acp_session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {
                    "type": "text",
                    "text": "原 Gemini 会话在侧边栏和搜索中均未找到，正在自动新建会话并重新绑定当前线程…",
                },
            })
        rehome_session = (
            f"rehome-{binding or 'unbound'}-{uuid.uuid4().hex[:8]}"
            if rehome_missing_conversation
            else None
        )
        submitted = None
        last_submit_err = None
        for submit_attempt in range(2):
            if cancelled and cancelled.is_set():
                return None
            if submit_attempt > 0:
                submit_args["task_id"] = "acp-" + uuid.uuid4().hex
            try:
                submitted = _acp().server.call(
                    f"gemini_submit_{task_mode}",
                    submit_args,
                    cancelled=cancelled,
                    acp_session=rehome_session if rehome_missing_conversation else (pending if not binding else None),
                    queue_bound=bool(binding) and not rehome_missing_conversation,
                )
                last_submit_err = None
                retryable = (
                    submitted.get("status") == "busy"
                    or (
                        submitted.get("status") == "not_submitted"
                        and not submitted.get("may_have_submitted")
                        and submitted.get("code") in _acp().RETRYABLE_NOT_SUBMITTED_CODES
                    )
                )
                if not retryable or submit_attempt == 1:
                    break
            except (_acp().server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                last_submit_err = err
                submitted = None
                if submit_attempt == 1:
                    break
            if cancelled and cancelled.wait(3.0):
                return None
            if not cancelled:
                time.sleep(3.0)
        if last_submit_err is not None or not isinstance(submitted, dict):
            return self._format_sync_diagnostic_zh(
                title=title,
                task_id=item.get("task_id"),
                live_status="not_submitted",
                landed=(mode == "continue"),
                tail_preview=tail_preview,
                error_detail=str(last_submit_err) if last_submit_err is not None else "提交失败",
                next_cmd="发送 `/sync retry` 手动重试，或 `/sync status` 查看窗口状态。",
            )
        new_task_id = submit_args["task_id"]
        st = submitted.get("status")
        if rehome_missing_conversation and binding and st not in {"not_submitted", "busy", "task_failed"}:
            self._rehome_binding_from_submission(binding, submitted, new_task_id)
        if st == "completed":
            with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
                rec = _acp().server.read_task(db, new_task_id)
                delivered = self.deliver_reply(db, rec, submitted, emit)
            self._advance_sync_cursor(
                binding or submitted.get("binding_id"),
                delivered_messages=self._delivered_turn_messages(rec, submitted),
            )
            return delivered
        if st in {"not_submitted", "busy", "task_failed"}:
            return self._format_sync_diagnostic_zh(
                title=title,
                task_id=new_task_id,
                live_status=st,
                landed=(mode == "continue"),
                tail_preview=tail_preview,
                error_detail=submitted.get("detail") or submitted.get("code") or st,
                next_cmd="自动补发未成功。请发送 `/sync retry` 手动重试，或 `/sync status` 检查状态。",
            )
        outcome, payload = self._poll_task_with_elicitation(
            acp_session or session or binding,
            new_task_id,
            cancelled,
            emit=emit,
            binding=binding or submitted.get("binding_id"),
        )
        if rehome_missing_conversation and binding:
            self._rehome_binding_from_submission(
                binding,
                payload if isinstance(payload, dict) else submitted,
                new_task_id,
            )
        if outcome == "completed":
            return payload
        if outcome == "cancelled":
            return None
        return self._format_sync_diagnostic_zh(
            title=title,
            task_id=new_task_id,
            live_status=payload.get("status") if isinstance(payload, dict) else "task_failed",
            landed=(mode == "continue"),
            tail_preview=tail_preview,
            error_detail=(payload.get("detail") or payload.get("code") or payload.get("status")) if isinstance(payload, dict) else str(payload),
            next_cmd="自动补发/续跑未能完成。请发送 `/sync retry` 再次重试，或 `/sync tail` 查看最新输出。",
        )

    def _track_live_running_conversation(self, binding_id, cancelled, *, emit=None, acp_session=None, title=None):
        """Attach an active T3 turn to an already-running Native Task until it settles or T3 cancels.

        Pins the conversation locally so AutomaticConfirmation.swift can keep clicking Allow on
        this host (critical for win-mac trackedOnly mode and fast 4s failover takeover).
        """
        conv_id = None
        with _acp().server.read_journal() as db:
            if db is not None:
                with contextlib.suppress(ValueError):
                    conv_id = _acp().server.binding(db, binding_id).get("conversation_id")
        pin_task_id = f"sync-live-{binding_id}"
        if conv_id:
            with contextlib.suppress(Exception):
                _acp().server.pin_conversation({
                    "task_id": pin_task_id,
                    "conversation_id": conv_id,
                    "binding_id": binding_id,
                    "title": title or "",
                    "expires_at": time.time() + _acp().server.MAX_TRACKING_SECONDS,
                })
        try:
            return self._track_live_running_conversation_loop(
                binding_id,
                cancelled,
                emit=emit,
                acp_session=acp_session,
                title=title,
                conv_id=conv_id,
            )
        finally:
            if conv_id:
                if cancelled.is_set():
                    with contextlib.suppress(Exception):
                        _acp().server.pin_conversation({
                            "task_id": pin_task_id,
                            "conversation_id": conv_id,
                            "binding_id": binding_id,
                            "title": title or "",
                            "expires_at": time.time() + 900.0,
                        })
                else:
                    with contextlib.suppress(OSError):
                        (_acp().server.SUPPORT / "conversation-pins" / (pin_task_id + ".json")).unlink(missing_ok=True)
                    peer_mod = getattr(_acp().server, "peer_lease", None)
                    if peer_mod is not None:
                        with contextlib.suppress(Exception):
                            peer_mod.clear_active_run(
                                _acp().server.SUPPORT,
                                {"task_id": pin_task_id, "binding_id": binding_id, "conversation_id": conv_id},
                            )

    def _track_live_running_conversation_loop(
        self, binding_id, cancelled, *, emit=None, acp_session=None, title=None, conv_id=None
    ):
        tool = {"toolCallId": f"sync-live-{binding_id}", "kind": "other"}
        if acp_session:
            self.update(acp_session, {
                "sessionUpdate": "tool_call",
                **tool,
                "title": f"Gemini 正在运行中（{title or binding_id}），正在同步进度",
                "status": "in_progress",
            })
        if not conv_id:
            with _acp().server.read_journal() as db:
                if db is not None:
                    with contextlib.suppress(ValueError):
                        conv_id = _acp().server.binding(db, binding_id).get("conversation_id")
        canon_conv = conv_id.split("sidebar.conversation.", 1)[-1] if isinstance(conv_id, str) else None
        deadline = time.monotonic() + _acp().server.MAX_TRACKING_SECONDS
        last_full_read = time.monotonic()
        last_preview = ""
        interval = 0.5
        watch_version = 0
        progress_version = 0
        live_progress = (
            _acp().LiveProgressTracker(
                f"sync-live-{binding_id}",
                lambda update: self.update(acp_session, update),
            )
            if acp_session
            else None
        )
        transient_read_streak = 0
        unavailable_streak = 0
        last_real_activity_at = time.monotonic()
        last_chat_sig = None
        last_thought_seq = 0
        last_thought_text = ""
        snap_tool_running = False
        snap_waiting_for_user = False
        saw_activity_since_attach = False
        silent_stall_probed = False
        network_down = False
        while time.monotonic() < deadline:
            if cancelled.wait(interval):
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "已退出 T3 追踪（Gemini 后台继续运行）",
                        "status": "completed",
                    })
                self.ensure_background_watch(binding_id)
                return None
            need_full_read = False
            sidebar_confirms_running = False
            snap_silent_seconds = None
            if conv_id and _acp().server.daemon_socket_path().exists():
                try:
                    snap = _acp().server.daemon_watch_snapshot(
                        conv_id,
                        since_version=watch_version,
                        long_poll_ms=2000,
                        since_progress_version=progress_version,
                    )
                except TypeError:
                    snap = _acp().server.daemon_watch_snapshot(
                        conv_id,
                        since_version=watch_version,
                        long_poll_ms=2000,
                    )
                checked_sidebar = False
                if isinstance(snap, dict):
                    snap_progress_ver = int(snap.get("progress_version") or 0)
                    if snap_progress_ver > progress_version:
                        progress_version = snap_progress_ver
                    snap_progress = snap.get("progress")
                    if isinstance(snap_progress, dict):
                        if live_progress is not None:
                            live_progress.consume(snap_progress)
                        thought_text = str(snap_progress.get("thought_text") or "").strip()
                        try:
                            thought_seq = int(snap_progress.get("thought_seq") or 0)
                        except (TypeError, ValueError):
                            thought_seq = 0
                        if thought_text and (thought_seq > last_thought_seq or thought_text != last_thought_text):
                            last_thought_seq = max(last_thought_seq, thought_seq)
                            last_thought_text = thought_text
                            last_real_activity_at = time.monotonic()
                            saw_activity_since_attach = True
                            silent_stall_probed = False
                        if "tool_running" in snap_progress:
                            snap_tool_running = bool(snap_progress.get("tool_running"))
                        elif snap_progress.get("tool") and snap_progress.get("tool_phase") in {"start", "started", "running", "in_progress"}:
                            snap_tool_running = True
                        elif snap_progress.get("tool_phase") in {"end", "ended", "done", "completed", "error", "failed"}:
                            snap_tool_running = False
                        if "waiting_for_user" in snap_progress:
                            snap_waiting_for_user = bool(snap_progress.get("waiting_for_user"))
                        elif str(snap_progress.get("stage") or "").lower() in {"waiting_for_user", "approval", "elicitation"}:
                            snap_waiting_for_user = True
                        elif str(snap_progress.get("stage") or "").lower() in {"thinking", "responding", "tool", "running"}:
                            snap_waiting_for_user = False
                    chat_sig = _acp()._extract_chat_activity_sig(snap)
                    if chat_sig is not None:
                        if last_chat_sig is not None and chat_sig != last_chat_sig:
                            last_real_activity_at = time.monotonic()
                            saw_activity_since_attach = True
                            silent_stall_probed = False
                        last_chat_sig = chat_sig
                    if isinstance(snap.get("chat_silent_seconds"), (int, float)):
                        snap_silent_seconds = float(snap["chat_silent_seconds"])
                    if snap.get("status") in {"ready", "ok"}:
                        watch_version = max(watch_version, int(snap.get("version") or 0))
                        payload = (
                            snap.get("payload")
                            if isinstance(snap.get("payload"), dict)
                            else (snap.get("result") if isinstance(snap.get("result"), dict) else None)
                        )
                        if payload:
                            pst = str(payload.get("status") or "")
                            # WatchHub snapshots are wake-up hints, not sync_cursor authority:
                            # any non-running status triggers authoritative read_conversation().
                            if pst and pst not in {"running", "generating"}:
                                need_full_read = True
                                checked_sidebar = True
                            elif pst in {"running", "generating"}:
                                sidebar_confirms_running = True
                                checked_sidebar = True
                    sb_status = str(snap.get("sidebar_status") or "")
                    if not need_full_read and sb_status:
                        checked_sidebar = True
                        if sb_status in {"running", "generating"}:
                            sidebar_confirms_running = True
                        else:
                            need_full_read = True
                if not checked_sidebar and canon_conv:
                    sb = _acp().server.invoke_daemon("sidebar-status", 2)
                    if isinstance(sb, dict) and sb.get("status") == "ready":
                        entries = sb.get("entries") or []
                        matched = None
                        for e in entries:
                            eid = str(e.get("id") or "")
                            if eid == conv_id or eid.split("sidebar.conversation.", 1)[-1] == canon_conv:
                                matched = e
                                break
                        if matched is not None:
                            st = str(matched.get("status") or "")
                            if isinstance(matched.get("chat_silent_seconds"), (int, float)):
                                snap_silent_seconds = float(matched["chat_silent_seconds"])
                            if st in {"running", "generating"}:
                                sidebar_confirms_running = True
                            elif st:
                                need_full_read = True
            interrupted = _acp().server.network_interrupted(wake=True)
            if interrupted != network_down:
                network_down = interrupted
                silent_stall_probed = False
                last_real_activity_at = time.monotonic()
                if acp_session and not snap_waiting_for_user:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update", **tool, "status": "in_progress",
                        "title": _acp().NETWORK_WAIT_TITLE if network_down else "正在同步原任务…",
                    })
            if (
                sidebar_confirms_running and not network_down
                and snap_silent_seconds is not None
                and _acp()._should_probe_silent_running_stall(
                    time.monotonic(),
                    last_real_activity_at,
                    snap_silent_seconds,
                    tool_running=snap_tool_running,
                    waiting_for_user=snap_waiting_for_user,
                )
            ):
                if silent_stall_probed:
                    minutes = max(1, int(round(snap_silent_seconds / 60.0)))
                    if acp_session:
                        self.update(acp_session, {
                            "sessionUpdate": "tool_call_update",
                            **tool,
                            "title": f"Gemini 侧栏持续运行但已静默约 {minutes} 分钟，已退出实时追踪",
                            "status": "completed",
                        })
                    return self._format_sync_diagnostic_zh(
                        title=title,
                        live_status="running",
                        landed="unknown",
                        error_detail=f"Gemini 侧栏仍显示运行中，但 ChatStore 已连续静默约 {minutes} 分钟（疑似原生 subagent 丢唤醒或静默断流）。",
                        next_cmd="已自动结束等待，可直接重试或发送新消息。",
                    )
                silent_stall_probed = True
                need_full_read = True
            if not need_full_read:
                if sidebar_confirms_running:
                    full_read_cadence = min(120.0, 60.0 + min(transient_read_streak, 4) * 30.0)
                else:
                    full_read_cadence = min(60.0, 15.0 * (2 ** min(transient_read_streak, 2)))
                if (time.monotonic() - last_full_read) >= full_read_cadence:
                    need_full_read = True
            if not need_full_read:
                interval = min(5.0, interval + 0.5)
                continue
            last_full_read = time.monotonic()
            try:
                live = _acp().server.read_conversation(
                    binding_id,
                    follow_sidebar=True,
                    select_bound=True,
                    budget=_acp().server.BOUND_READ_SECONDS,
                    wait_seconds=2,
                )
            except (_acp().server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                transient_read_streak += 1
                if transient_read_streak >= LIVE_TRACK_TRANSIENT_LIMIT:
                    if acp_session:
                        self.update(acp_session, {
                            "sessionUpdate": "tool_call_update",
                            **tool,
                            "title": "实时追踪读取连续受阻，已转入后台自动同步",
                            "status": "completed",
                        })
                    self.ensure_background_watch(binding_id)
                    return self._format_sync_diagnostic_zh(
                        title=title,
                        live_status="helper_busy",
                        landed="unknown",
                        error_detail=str(err),
                        next_cmd="已转入后台自动同步；请确认 Gemini 窗口恢复后重试 `/sync`。",
                    )
                interval = 5.0
                continue
            if cancelled.is_set():
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "已退出 T3 追踪（Gemini 后台继续运行）",
                        "status": "completed",
                    })
                self.ensure_background_watch(binding_id)
                return None
            live_status, live_msgs, is_history_gap = self._effective_live_state(live, [])
            if live_status in TRANSIENT_SYNC_STATUSES:
                unavailable_streak = 0
                transient_read_streak += 1
                if transient_read_streak >= LIVE_TRACK_TRANSIENT_LIMIT:
                    if acp_session:
                        self.update(acp_session, {
                            "sessionUpdate": "tool_call_update",
                            **tool,
                            "title": "实时追踪读取连续繁忙，已转入后台自动同步",
                            "status": "completed",
                        })
                    self.ensure_background_watch(binding_id)
                    return self._format_sync_diagnostic_zh(
                        title=(live.get("title") if isinstance(live, dict) else None) or title,
                        live_status=live_status,
                        landed="unknown",
                        error_detail=(live.get("detail") if isinstance(live, dict) else None) or f"连续 {transient_read_streak} 次读取繁忙（{live_status}）。",
                        next_cmd="已转入后台自动同步；请稍后再试 `/sync` 或 `/sync status`。",
                    )
                interval = 5.0
                continue
            if live_status in UNAVAILABLE_TRACKING_STATUSES or not live_status:
                unavailable_streak += 1
                if unavailable_streak == 1 and acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": f"Gemini 窗口暂不可用（{_acp()._status_zh(live_status)}），正在重试（{unavailable_streak}/{LIVE_TRACK_UNAVAILABLE_LIMIT}）",
                        "status": "in_progress",
                    })
                if unavailable_streak >= LIVE_TRACK_UNAVAILABLE_LIMIT:
                    if acp_session:
                        self.update(acp_session, {
                            "sessionUpdate": "tool_call_update",
                            **tool,
                            "title": "Gemini 窗口连续不可用，已退出实时追踪并转入后台监控",
                            "status": "completed",
                        })
                    self.ensure_background_watch(binding_id)
                    return self._format_sync_diagnostic_zh(
                        title=(live.get("title") if isinstance(live, dict) else None) or title,
                        live_status=live_status or "window_unavailable",
                        landed="unknown",
                        error_detail=(live.get("detail") if isinstance(live, dict) else None) or f"连续 {unavailable_streak} 次实时读取不可用（{live_status or 'window_unavailable'}）。",
                        next_cmd="已退出实时追踪并转入后台监控。请检查 Gemini 窗口与 Bridge Daemon 状态后重试 `/sync`。",
                    )
                interval = 5.0
                continue
            transient_read_streak = 0
            unavailable_streak = 0
            if live_status == "running":
                preview = self._tail_preview_from_messages(live_msgs or [])
                if acp_session and preview and preview != last_preview and not network_down:
                    last_preview = preview
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": f"Gemini 正在生成中（{live.get('title') or title or binding_id}）",
                        "status": "in_progress",
                        "content": [{"type": "content", "content": {"type": "text", "text": preview[:500]}}],
                    })
                interval = 3.5
                continue
            if live_status == "ready":
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "Gemini 已完成，正在同步最新回复",
                        "status": "completed",
                    })
                return self._deliver_stored_delta(
                    binding_id,
                    emit=emit,
                    empty_message="Gemini 已完成运行，当前没有新的可读消息。",
                    live_messages=live_msgs,
                    is_history_gap=is_history_gap,
                )
            if live_status == "task_failed":
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "Gemini 遇到错误，正在自动续跑恢复",
                        "status": "completed",
                    })
                with _acp().server.read_journal() as db:
                    latest = _acp().latest_acp_task(db, binding_id) if db is not None else None
                return self._recover_failed_live_turn(
                    binding_id,
                    latest,
                    (live.get("messages") or []) if isinstance(live, dict) else [],
                    cancelled=cancelled,
                    emit=emit,
                    acp_session=acp_session,
                    title=(live.get("title") if isinstance(live, dict) else None) or title,
                )
            if live_status == "attention_required":
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "Gemini 正在等待确认或输入",
                        "status": "completed",
                    })
                with _acp().server.read_journal() as db:
                    latest_rec = _acp().latest_acp_task(db, binding_id)
                return self._bridge_live_attention_required(
                    binding_id,
                    latest_rec,
                    live,
                    cancelled=cancelled,
                    emit=emit,
                    acp_session=acp_session,
                    title=(live.get("title") if isinstance(live, dict) else None) or title,
                )
            interval = 5.0
        if acp_session:
            self.update(acp_session, {
                "sessionUpdate": "tool_call_update",
                **tool,
                "title": "同步追踪已达上限（Gemini 后台继续运行）",
                "status": "completed",
            })
        self.ensure_background_watch(binding_id)
        return "Gemini 仍在运行中，已转入后台自动同步，完成后会自动推送到当前对话。"

    def _maybe_follow_live_running_after_delivery(
        self,
        session,
        *,
        cancelled,
        emit=None,
        acp_session=None,
        stored_snapshot=None,
    ):
        """After delivering an unsynced completed reply, stay attached if Gemini is already running a newer turn."""
        if not session or (cancelled and cancelled.is_set()) or _acp().remote_mode():
            return None
        cached_msgs = (stored_snapshot or {}).get("messages") or []
        title = (stored_snapshot or {}).get("title")
        try:
            live, _ = self._read_conversation_with_retry(
                session,
                cancelled=cancelled,
                budget=6,
                wait_seconds=1,
                retries=0,
                queue_wait_seconds=0.0,
                acp_session=acp_session,
            )
        except Exception:  # noqa: BLE001
            return None
        if (cancelled and cancelled.is_set()) or not isinstance(live, dict):
            return None
        live_status, _, _ = self._effective_live_state(live, cached_msgs)
        if live_status != "running":
            return None
        live_title = live.get("title") or title
        if acp_session:
            self.update(acp_session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {
                    "type": "text",
                    "text": "已投递前一条已完成回复，检测到 Gemini 当前仍在运行新轮次，继续同步跟踪…",
                },
            })
        return self._track_live_running_conversation(
            session,
            cancelled,
            emit=emit,
            acp_session=acp_session,
            title=live_title,
        )

    def sync(self, session, cancelled=None, *, emit=None, acp_session=None):
        if cancelled is None:
            with self.state_lock:
                active = self.active.get(session)
                cancelled = active[0] if active else threading.Event()
        claimed_wait_seconds = 0.0
        with _acp().server.read_journal() as db:
            latest = _acp().latest_acp_task(db, session)
            pending_reply = _acp().detached_task(db, session)
            try:
                stored_snapshot = _acp().server.binding(db, session)
            except ValueError:
                stored_snapshot = None
            if latest and _acp().server.unconfirmed_bound_failure(latest):
                pending_reply = latest
            if not pending_reply and latest and latest["status"] == "completed" and not latest.get("acp_delivered"):
                claimed_at = latest.get("delivery_claimed_at")
                if claimed_at and time.time() - claimed_at < _acp().DELIVERY_CLAIM_SECONDS:
                    claimed_wait_seconds = min(
                        SYNC_RACE_WAIT_SECONDS,
                        max(0.0, _acp().DELIVERY_CLAIM_SECONDS - (time.time() - claimed_at)),
                    )
                else:
                    pending_reply = latest
        if claimed_wait_seconds > 0.0 and latest:
            wait_deadline = time.monotonic() + claimed_wait_seconds
            while time.monotonic() < wait_deadline:
                if cancelled and cancelled.is_set():
                    return None
                if cancelled:
                    if cancelled.wait(0.5):
                        return None
                else:
                    time.sleep(0.5)
                try:
                    with _acp().server.read_journal() as poll_db:
                        refreshed = _acp().server.read_task(poll_db, latest["task_id"])
                except (OSError, sqlite3.Error, ValueError):
                    continue
                if not refreshed or refreshed.get("acp_delivered"):
                    return "当前 Gemini 任务没有新的可读消息。"
                ref_claim = refreshed.get("delivery_claimed_at")
                if not ref_claim or time.time() - ref_claim >= _acp().DELIVERY_CLAIM_SECONDS:
                    pending_reply = refreshed
                    break
            else:
                return "最新 Gemini 回复正在投递中，请稍后再试 `/sync`。"
        if pending_reply:
            was_completed = pending_reply.get("status") == "completed"
            delivered = self.sync_task(session, pending_reply["task_id"], cancelled, emit=emit, acp_session=acp_session)
            if not was_completed or (cancelled and cancelled.is_set()) or delivered is None:
                return delivered
            follow_up = self._maybe_follow_live_running_after_delivery(
                session,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                stored_snapshot=stored_snapshot,
            )
            if follow_up is None:
                return None if (cancelled and cancelled.is_set()) else delivered
            if emit:
                return follow_up
            if delivered and follow_up:
                return f"{delivered}\n\n{follow_up}"
            return follow_up or delivered
        if latest and latest["status"] == "not_submitted" and not (latest.get("prompt_text") or latest.get("acp_first_prompt")):
            return self.report_failure(session, latest["task_id"], emit)
        if latest and latest["status"] in _acp().TRACKING_STATES and not latest.get("acp_track_detached") and _acp()._pid_alive(latest.get("acp_owner_pid")):
            owner_pid = latest.get("acp_owner_pid")
            can_takeover = False
            if owner_pid and owner_pid != os.getpid():
                # Take over immediately if owner was reparented to PID 1 (dead sshd)
                # OR if an explicit remote SSH /sync arrived on a new connection after disconnect.
                ppid_dead = False
                try:
                    out = subprocess.check_output(
                        ["/bin/ps", "-o", "ppid=", "-p", str(int(owner_pid))],
                        stderr=subprocess.DEVNULL,
                        timeout=2,
                        text=True,
                    ).strip()
                    if out.isdigit() and int(out) <= 1:
                        ppid_dead = True
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                if ppid_dead or os.environ.get("GEMINI_BRIDGE_REMOTE") == "1":
                    can_takeover = True
            if can_takeover:
                try:
                    with _acp().server.journal(wait_seconds=4) as db:
                        rec = _acp().server.read_task(db, latest["task_id"])
                        if rec and rec.get("status") in _acp().TRACKING_STATES and not rec.get("acp_delivered"):
                            rec["acp_track_detached"] = True
                            rec["acp_owner_pid"] = os.getpid()
                            rec["acp_takeover_by"] = os.getpid()
                            _acp().server.save(db, rec)
                except (OSError, ValueError, sqlite3.Error, _acp().server.BridgeBusy):
                    pass
                return self.sync_task(session, latest["task_id"], cancelled, emit=emit, acp_session=acp_session)
            wait_deadline = time.monotonic() + SYNC_RACE_WAIT_SECONDS
            while time.monotonic() < wait_deadline:
                if cancelled and cancelled.is_set():
                    return None
                if cancelled:
                    if cancelled.wait(0.5):
                        return None
                else:
                    time.sleep(0.5)
                try:
                    with _acp().server.read_journal() as poll_db:
                        refreshed = _acp().server.read_task(poll_db, latest["task_id"])
                except (OSError, sqlite3.Error, ValueError):
                    continue
                if not refreshed or refreshed.get("acp_delivered"):
                    return "当前 Gemini 任务没有新的可读消息。"
                if refreshed.get("status") not in _acp().TRACKING_STATES or not _acp()._pid_alive(refreshed.get("acp_owner_pid")):
                    return self.sync_task(session, latest["task_id"], cancelled, emit=emit, acp_session=acp_session)
            return f"另一个进程仍在处理 `{latest['task_id']}`，请稍后再试 `/sync`。"
        title = (stored_snapshot or {}).get("title")
        cached_msgs = (stored_snapshot or {}).get("messages") or []
        live, read_err = self._read_conversation_with_retry(
            session,
            cancelled=cancelled,
            budget=_acp().server.BOUND_READ_SECONDS,
            wait_seconds=4,
            retries=2,
            queue_wait_seconds=SYNC_QUEUE_WAIT_SECONDS,
            acp_session=acp_session,
        )
        if cancelled and cancelled.is_set():
            return None
        if read_err is not None and not isinstance(live, dict):
            return self._handoff_busy_sync_to_watch(
                session,
                latest,
                title=title,
                cached_msgs=cached_msgs,
                error_detail=read_err,
                is_retry=False,
            )
        live_status, live_messages, is_history_gap = self._effective_live_state(live, cached_msgs)
        live_title = (live.get("title") if isinstance(live, dict) else None) or title
        if live_status == "attention_required":
            return self._bridge_live_attention_required(
                session,
                latest,
                live,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                title=live_title,
                cached_msgs=cached_msgs,
            )
        if live_status == "conversation_not_found":
            return self._handle_missing_conversation(
                session,
                latest,
                cached_msgs,
                live=live,
                read_err=read_err,
                live_title=live_title,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                force_retry=False,
            )
        if live_status not in {"ready", "running", "task_failed"}:
            return self._format_sync_diagnostic_zh(
                title=live_title,
                task_id=latest.get("task_id") if latest else None,
                live_status=live_status,
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(cached_msgs),
                error_detail=(live.get("detail") if isinstance(live, dict) else None) or read_err or "未能读取 Gemini 窗口实时状态。",
                next_cmd="已自动重试 2 次仍无法读取 Gemini 实时窗口。请确认 Mac 未锁屏且 Gemini 窗口可用后重试 `/sync`。",
            )
        if live_status == "running":
            self._flush_completed_history_before_running(
                session,
                live_messages=live_messages,
                is_history_gap=is_history_gap,
                emit=emit,
            )
            if latest and latest["status"] in _acp().TRACKING_STATES:
                return self.sync_task(session, latest["task_id"], cancelled, emit=emit, acp_session=acp_session)
            return self._track_live_running_conversation(
                session, cancelled, emit=emit, acp_session=acp_session, title=live_title
            )
        if live_status == "task_failed":
            return self._recover_failed_live_turn(
                session,
                latest,
                live_messages,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                title=live_title,
                is_history_gap=is_history_gap,
            )
        if latest and not latest.get("acp_delivered") and latest.get("status") != "released":
            landed, live_messages, is_history_gap = self._deep_read_history_gap(
                session, latest, live_messages, is_history_gap, cancelled=cancelled
            )
            has_payload = bool((latest.get("prompt_text") or latest.get("acp_first_prompt") or "").strip())
            if latest["status"] in {"not_submitted", "task_failed", "submission_unknown", "timed_out"} and landed is False and has_payload:
                return self._auto_resend_or_continue(
                    session,
                    session,
                    latest,
                    mode="resend",
                    cancelled=cancelled,
                    emit=emit,
                    title=live_title,
                    tail_preview=self._tail_preview_from_messages(live_messages),
                )
            if landed is True and self._is_interrupted_error_turn(latest, live_messages):
                return self._auto_resend_or_continue(
                    session,
                    session,
                    latest,
                    mode="continue",
                    cancelled=cancelled,
                    emit=emit,
                    title=live_title,
                    tail_preview=self._tail_preview_from_messages(live_messages),
                )
            if latest["status"] == "not_submitted" and landed is None and has_payload:
                delivered_delta = self._deliver_stored_delta(
                    session,
                    emit=emit,
                    empty_message=None,
                    live_messages=live_messages,
                    is_history_gap=is_history_gap,
                    cancelled=cancelled,
                )
                if delivered_delta is not None:
                    return delivered_delta
                return self._format_sync_diagnostic_zh(
                    title=live_title,
                    task_id=latest.get("task_id"),
                    live_status="history_gap" if is_history_gap else live_status,
                    landed="unknown",
                    tail_preview=self._tail_preview_from_messages(live_messages),
                    error_detail=(live.get("detail") if isinstance(live, dict) else None) or "历史片段不完整，无法确认未提交轮次是否已落地。",
                    next_cmd="已拒绝盲目重发。请发送 `/sync tail` 查看最新内容，或确认未发送后执行 `/sync retry`。",
                )
        empty_msg = "当前 Gemini 任务没有新的可读消息（窗口已对齐）。" if is_history_gap else "当前 Gemini 任务没有新的可读消息。"
        return self._deliver_stored_delta(
            session,
            emit=emit,
            empty_message=empty_msg,
            live_messages=live_messages,
            is_history_gap=is_history_gap,
            cancelled=cancelled,
        )

    def sync_retry(self, session, cancelled, *, pending=None, emit=None, acp_session=None):
        with _acp().server.read_journal() as db:
            latest = _acp().latest_acp_task(db, session if session else pending, pending=not bool(session))
            try:
                stored_snapshot = _acp().server.binding(db, session) if session else None
            except ValueError:
                stored_snapshot = None
        if not latest:
            return "当前会话还没有可重试的 Gemini 任务记录。"
        title = (stored_snapshot or {}).get("title") or latest.get("window_title")
        if not session:
            if latest["status"] in {"not_submitted", "task_failed", "timed_out"}:
                return self._auto_resend_or_continue(
                    None,
                    None,
                    latest,
                    mode="resend",
                    cancelled=cancelled,
                    emit=emit,
                    pending=pending,
                    title=title,
                )
            return self.sync_task(None, latest["task_id"], cancelled, pending=pending, emit=emit)
        cached_msgs = (stored_snapshot or {}).get("messages") or []
        live, read_err = self._read_conversation_with_retry(
            session,
            cancelled=cancelled,
            budget=30,
            wait_seconds=4,
            retries=2,
            queue_wait_seconds=SYNC_QUEUE_WAIT_SECONDS,
            acp_session=acp_session,
        )
        if cancelled and cancelled.is_set():
            return None
        if read_err is not None and not isinstance(live, dict):
            return self._handoff_busy_sync_to_watch(
                session,
                latest,
                title=title,
                cached_msgs=cached_msgs,
                error_detail=read_err,
                is_retry=True,
            )
        live_status, live_messages, is_history_gap = self._effective_live_state(live, cached_msgs)
        live_title = (live.get("title") if isinstance(live, dict) else None) or title
        if live_status == "attention_required":
            return self._bridge_live_attention_required(
                session,
                latest,
                live,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                title=live_title,
                cached_msgs=cached_msgs,
            )
        if live_status == "conversation_not_found":
            return self._handle_missing_conversation(
                session,
                latest,
                cached_msgs,
                live=live,
                read_err=read_err,
                live_title=live_title,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                force_retry=True,
            )
        if live_status not in {"ready", "running", "task_failed"}:
            return self._format_sync_diagnostic_zh(
                title=live_title,
                task_id=latest.get("task_id"),
                live_status=live_status,
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(cached_msgs),
                error_detail=(live.get("detail") if isinstance(live, dict) else None) or read_err or "无法读取 Gemini 实时状态。",
                next_cmd="已自动重试 2 次仍无法读取 Gemini 窗口。请检查 Gemini 窗口后再试 `/sync retry`。",
            )
        if live_status == "running":
            if latest["status"] in _acp().TRACKING_STATES:
                return self.sync_task(session, latest["task_id"], cancelled, emit=emit, acp_session=acp_session)
            return self._track_live_running_conversation(
                session, cancelled, emit=emit, acp_session=acp_session, title=live_title
            )
        if live_status == "task_failed":
            return self._recover_failed_live_turn(
                session,
                latest,
                live_messages,
                cancelled=cancelled,
                emit=emit,
                acp_session=acp_session,
                title=live_title,
                is_history_gap=is_history_gap,
            )
        landed = self._prompt_landed_in_history(latest, live_messages, partial_tail=is_history_gap)
        if landed is True and self._has_reply_after_prompt(latest, live_messages):
            if latest["status"] == "completed" and not latest.get("acp_delivered"):
                with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
                    rec = _acp().server.read_task(db, latest["task_id"])
                    exposed = _acp().server.expose(rec)
                    delivered = self.deliver_reply(db, rec, exposed, emit)
                self._advance_sync_cursor(
                    session,
                    delivered_messages=self._delivered_turn_messages(rec, exposed),
                )
                return delivered
            delivered_delta = self._deliver_stored_delta(
                session,
                emit=emit,
                empty_message=None,
                live_messages=live_messages,
                is_history_gap=is_history_gap,
            )
            if delivered_delta is not None:
                return delivered_delta
            return "Gemini 已经完成了上一轮回复，未重复发送。如需查看最新消息可发 `/sync tail`。"
        mode = "continue" if landed is True else "resend"
        return self._auto_resend_or_continue(
            session,
            session,
            latest,
            mode=mode,
            cancelled=cancelled,
            emit=emit,
            title=live_title,
            tail_preview=self._tail_preview_from_messages(live_messages),
        )

    def sync_tail(self, session, *, count=2, raw=False, pending=None):
        if not session:
            return "当前会话尚未绑定 Gemini 任务，暂无可查看的历史消息。"
        live, is_cached, probe_error = self._probe_native_task_live(session, budget=2.0, use_watch_first=True)
        with _acp().server.read_journal() as db:
            try:
                stored = _acp().server.binding(db, session)
            except ValueError:
                return f"未找到绑定会话 `{session}` 的历史记录。"
        messages = (live.get("messages") if isinstance(live, dict) and live.get("messages") else stored.get("messages")) or []
        title = (live.get("title") if isinstance(live, dict) and live.get("title") else stored.get("title")) or "未命名任务"
        live_status = live.get("status") if isinstance(live, dict) else None
        filtered = []
        for idx, msg in enumerate(messages):
            nxt = messages[idx + 1] if idx + 1 < len(messages) else None
            if not raw and _acp()._is_internal_tool_message(msg, nxt):
                continue
            filtered.append(msg)
        tail = filtered[-max(1, int(count)):]
        mode_note = "原始" if raw else "已清理"
        cached_suffix = ""
        if is_cached:
            cached_suffix = (
                "（窗口繁忙，缓存快照）"
                if (not live_status or live_status in TRANSIENT_SYNC_STATUSES)
                else "（读取受阻，缓存快照）"
            )
        lines = [
            f"### 最近消息：{title}（{len(tail)} 条，{mode_note}，不推进游标）",
            f"- **状态**：{_acp()._status_zh(live_status)}{cached_suffix}",
        ]
        if is_cached and probe_error:
            lines.append(f"- **提示**：{_acp().localize_error_zh(str(probe_error))}")
        if not tail:
            lines.append("\n暂无可读消息。")
            return "\n".join(lines)
        lines.append("\n" + self._format_synced_messages(tail, raw=raw))
        return "\n".join(lines)

    @staticmethod
    def _bridge_runtime_summary():
        daemon_state = "在线" if _acp().server.daemon_ping(timeout=0.8) else "离线"
        allow_state = "未知"
        allow_pid = None
        try:
            data = json.loads((_acp().server.SUPPORT / "allow-state.json").read_text(encoding="utf-8"))
            allow_state = data.get("status", "未知")
            allow_pid = data.get("pid")
        except (OSError, ValueError):
            pass
        pins = 0
        now = time.time()
        try:
            for pin_file in (_acp().server.SUPPORT / "conversation-pins").glob("*.json"):
                try:
                    pin = json.loads(pin_file.read_text(encoding="utf-8"))
                    if pin.get("expires_at", 0) > now:
                        pins += 1
                except (OSError, ValueError):
                    pass
        except OSError:
            pass
        watchdog_paused = (Path.home() / ".gemini-watchdog.STOP").exists()
        pid_part = f" (pid={allow_pid})" if allow_pid else ""
        return f"Daemon={daemon_state} | Allow={allow_state}{pid_part} | 活跃固定={pins} | Watchdog={'已暂停' if watchdog_paused else '运行中'}"

    @staticmethod
    def _format_task_inline(item):
        parts = [f"状态={_acp()._status_zh(item.get('status'))} (`{item.get('status')}`)"]
        if item.get("phase"):
            parts.append(f"阶段=`{item['phase']}`")
        if item.get("code"):
            parts.append(f"错误码=`{item['code']}`")
        if item.get("native_recovery_attempts"):
            parts.append(f"自动恢复次数={item['native_recovery_attempts']}")
        if item.get("acp_track_detached"):
            parts.append("后台追踪=是")
        lines = ["- " + " | ".join(parts)]
        if item.get("detail"):
            lines.append(f"- 说明：{_acp().localize_error_zh(str(item['detail'])[:240])}")
        if item.get("input_question"):
            opts = item.get("input_options") or []
            opt_text = f"（选项：{', '.join(map(str, opts[:5]))}）" if opts else ""
            lines.append(f"- 等待交互输入：{str(item['input_question'])[:200]}{opt_text}")
        sample = item.get("stream_sample") or item.get("native_stream_sample")
        if sample:
            snippet = " ".join(str(sample).split())[:180]
            lines.append(f"- 输出片段：{snippet}")
        return "\n".join(lines)

    def sync_status(self, session, *, pending=None, target=None):
        now = time.time()
        with _acp().server.read_journal() as db:
            resolved_binding = session
            conv_row = None
            latest = None
            if target:
                if target.startswith("acp-"):
                    latest = _acp().server.read_task(db, target)
                    if latest:
                        resolved_binding = latest.get("binding_id")
                        if resolved_binding:
                            try:
                                conv_row = _acp().server.binding(db, resolved_binding)
                            except ValueError:
                                conv_row = None
                elif _acp().BINDING_ID.fullmatch(target):
                    resolved_binding = target
                    try:
                        conv_row = _acp().server.binding(db, target)
                    except ValueError:
                        conv_row = None
                else:
                    norm = target if target.startswith("sidebar.conversation.") else f"sidebar.conversation.{target}"
                    for row in db.execute("SELECT id, item FROM conversation ORDER BY rowid DESC"):
                        c = json.loads(row[1])
                        cid = c.get("conversation_id") or ""
                        if cid in {target, norm} or cid.endswith(target):
                            resolved_binding = row[0]
                            conv_row = c
                            break
                    if not conv_row:
                        for row in db.execute("SELECT item FROM task ORDER BY rowid DESC LIMIT 100"):
                            t = json.loads(row[0])
                            cid = t.get("conversation_id") or ""
                            if cid in {target, norm} or cid.endswith(target):
                                latest = t
                                resolved_binding = t.get("binding_id")
                                if resolved_binding:
                                    try:
                                        conv_row = _acp().server.binding(db, resolved_binding)
                                    except ValueError:
                                        conv_row = None
                                break
            elif resolved_binding:
                try:
                    conv_row = _acp().server.binding(db, resolved_binding)
                except ValueError:
                    conv_row = None

            if latest is None:
                if resolved_binding:
                    latest = _acp().latest_acp_task(db, resolved_binding)
                elif pending:
                    latest = _acp().latest_acp_task(db, pending, pending=True)

        if not conv_row and not latest:
            target_desc = target or resolved_binding or pending or "当前会话"
            return (
                f"### Bridge 会话状态\n"
                f"- **目标**：`{target_desc}`（尚未绑定 Gemini 会话或任务记录）\n"
                f"- **运行环境**：{self._bridge_runtime_summary()}"
            )

        live_item = None
        is_cached = False
        probe_error = None
        if resolved_binding and conv_row:
            live_item, is_cached, probe_error = self._probe_native_task_live(
                resolved_binding, budget=2.0, use_watch_first=True
            )

        lines = ["### Bridge 会话状态"]
        if is_cached:
            lines.append("- **快照来源**：当前窗口繁忙，展示缓存快照")
        title = (
            (live_item.get("title") if isinstance(live_item, dict) and live_item.get("title") else None)
            or (conv_row or {}).get("title")
            or (latest or {}).get("window_title")
            or "（未命名）"
        )
        conv_id = (conv_row or {}).get("conversation_id") or (latest or {}).get("conversation_id") or "-"
        live_status = live_item.get("status") if isinstance(live_item, dict) else None
        lines.append(f"- **标题**：{title}")
        if live_status:
            lines.append(f"- **实时状态**：{_acp()._status_zh(live_status)} (`{live_status}`)")
        elif probe_error:
            lines.append(f"- **实时探活**：失败（{_acp().localize_error_zh(str(probe_error))}）")
        lines.append(f"- **绑定 ID**：`{resolved_binding or '-'}` | **原生会话**：`{conv_id}`")
        if conv_row:
            msgs = (live_item.get("messages") if isinstance(live_item, dict) and live_item.get("messages") else conv_row.get("messages")) or []
            cursor = conv_row.get("sync_cursor") or []
            unsynced = max(0, len(msgs) - len(cursor))
            auto_sync = "开" if _acp().is_watched(resolved_binding) else "关"
            lines.append(f"- **历史与游标**：共 {len(msgs)} 条消息（未同步约 {unsynced} 条）| **自动同步**：{auto_sync}")
            preview = self._tail_preview_from_messages(msgs, max_chars=160)
            if preview:
                lines.append(f"- **最新可见内容**：{preview}")
        if latest:
            exp = latest.get("expires_at")
            rem = f"{max(0, int(exp - now))}s" if isinstance(exp, (int, float)) else "-"
            submitted_at = latest.get("submitted_at")
            elapsed_str = f"{max(0, int(now - submitted_at))}s" if isinstance(submitted_at, (int, float)) else "-"
            model = latest.get("model") or latest.get("selected_model") or "-"
            effort = latest.get("effort") or "-"
            delivered_zh = "是" if latest.get("acp_delivered") else "否"
            lines.append(
                f"- **最近轮次**：`{latest['task_id']}` | **模型**：`{model}` (`{effort}`) | "
                f"**已投递**：{delivered_zh} | **已耗时**：{elapsed_str} | **剩余 TTL**：{rem}"
            )
            lines.append(self._format_task_inline(latest))
        else:
            lines.append("- **最近轮次**：无")
        lines.append(f"- **运行环境**：{self._bridge_runtime_summary()}")
        return "\n".join(lines)

    def sync_all(self, *, limit=15):
        with _acp().server.read_journal() as db:
            convs = {}
            if db is not None:
                for row in db.execute("SELECT id, item FROM conversation"):
                    convs[row[0]] = json.loads(row[1])
                seen = {}
                order = []
                for row in db.execute("SELECT id, active, item FROM task ORDER BY rowid DESC LIMIT 200"):
                    t = json.loads(row[2])
                    key = t.get("binding_id") or t.get("conversation_id") or t.get("acp_session") or row[0]
                    if key in seen:
                        continue
                    seen[key] = (bool(row[1]), t)
                    order.append(key)
            else:
                seen = {}
                order = []

        priority_rank = {
            "attention_required": 0,
            "running": 1,
            "submission_unknown": 2,
            "result_unavailable": 3,
            "conversation_not_found": 4,
            "task_failed": 5,
            "not_submitted": 6,
            "timed_out": 7,
            "completed": 8,
        }
        ranked = sorted(
            order,
            key=lambda k: (
                0 if seen[k][0] else 1,
                priority_rank.get(seen[k][1].get("status", ""), 9),
                order.index(k),
            ),
        )[:limit]

        counts = {}
        for k in order:
            st = seen[k][1].get("status", "unknown")
            counts[st] = counts.get(st, 0) + 1
        summary_bits = [f"{_acp()._status_zh(k)}={v}" for k, v in sorted(counts.items())]

        lines = [
            f"### Bridge 全部会话总览（共追踪 {len(order)} 个，展示前 {len(ranked)} 个，只读快照）",
            f"- **运行环境**：{self._bridge_runtime_summary()}",
            f"- **状态统计**：{', '.join(summary_bits) if summary_bits else '暂无记录'}",
            "",
            "| 会话 | 状态 | 阶段 / 错误码 | 任务 ID | 已投递 |",
            "|---|---|---|---|---|",
        ]
        highlights = []
        for k in ranked:
            is_active, t = seen[k]
            bid = t.get("binding_id")
            conv = convs.get(bid) if bid else None
            title = (conv or {}).get("title") or t.get("window_title") or t.get("conversation_id") or k
            title = " ".join(str(title).split())[:32].replace("|", "/")
            st_raw = t.get("status", "?")
            st = f"{_acp()._status_zh(st_raw)}*" if is_active else _acp()._status_zh(st_raw)
            phase_code = "/".join(x for x in (t.get("phase"), t.get("code")) if x) or "-"
            delivered = "是" if t.get("acp_delivered") else ("后台追踪" if t.get("acp_track_detached") else "否")
            lines.append(f"| {title} | `{st}` | `{phase_code}` | `{t.get('task_id', '-')}` | {delivered} |")
            if st_raw in (_acp().TRACKING_STATES | {"task_failed", "not_submitted"}):
                detail = t.get("input_question") or t.get("detail") or t.get("stream_sample") or ""
                if detail:
                    snippet = " ".join(str(detail).split())[:140]
                    highlights.append(f"- `{t.get('task_id')}`（{_acp()._status_zh(st_raw)}）：{_acp().localize_error_zh(snippet)}")
        if highlights:
            lines.append("")
            lines.append("**活跃 / 异常详情**")
            lines.extend(highlights[:6])
        return "\n".join(lines)

    @staticmethod
    def failure_message(item):
        detail = _acp().localize_error_zh(item.get("detail") or item.get("code") or "提交失败。")
        if item.get("code") == "submission_not_observed" and "press" in (item.get("submission_timings_ms") or {}):
            return (
                f"Bridge 已尝试发送 `{item['task_id']}`，但未能确认是否落地。"
                "请发送 `/sync` 进行实时对账，或发送 `/sync tail` 查看最新对话内容。"
            )
        return f"Gemini 未收到任务 `{item['task_id']}`：{detail} 本轮尚未生成回复。可发送 `/sync retry` 重试。"

    @staticmethod
    def report_failure(session, task_id, emit, *, pending=None):
        with _acp().server.read_journal() as db:
            item = _acp().server.read_task(db, task_id)
            if not item or item["status"] != "not_submitted" or not (
                (session and item.get("binding_id") == session) or (pending and item.get("acp_session") == pending)
            ):
                raise ValueError("该失败任务不属于当前会话。")
            message = SyncMixin.failure_message(item)
        if emit:
            emit(message)
        return "" if emit else message

    @staticmethod
    def deliver_reply(db, item, result, emit):
        if item and item.get("acp_delivered"):
            return "这条 Gemini 回复已经投递过了。"
        if item:
            takeover_pid = item.get("acp_takeover_by")
            if takeover_pid and takeover_pid != os.getpid() and _acp()._pid_alive(takeover_pid):
                return "" if emit else "这条 Gemini 回复已由新的 `/sync` 会话接管投递。"
            now = time.time()
            claimed_at = item.get("delivery_claimed_at")
            if claimed_at and now - claimed_at < _acp().DELIVERY_CLAIM_SECONDS:
                return "这条 Gemini 回复正在投递中，请稍候。"
            item["delivery_claimed_at"] = now
            item["delivery_claimed_pid"] = os.getpid()
            _acp().server.save(db, item)
        try:
            text = _acp().reply_with_media(result)
            if _acp().acp_context.is_leaked_text_tool_call(
                text, local_tools_mod=None
            ):
                text = (
                    "⚠️ 本轮 Gemini 输出了已停用的文本协议 `tool_call` 代码块而未调用原生 `terminal` MCP，"
                    "Bridge 已拦截原始 JSON。请直接重试或继续发送指令。"
                )
            if emit:
                emit(text)
        except BaseException:
            if item:
                item["acp_track_detached"] = True
                item.pop("delivery_claimed_at", None)
                item.pop("delivery_claimed_pid", None)
                _acp().server.save(db, item)
            raise
        if item:
            item["acp_delivered"] = True
            item.pop("acp_track_detached", None)
            item.pop("delivery_claimed_at", None)
            item.pop("delivery_claimed_pid", None)
            _acp().server.save(db, item)
        return "" if emit else text

    def sync_task(self, session, task_id, cancelled, *, pending=None, emit=None, acp_session=None):
        with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
            item = _acp().server.read_task(db, task_id)
            if not item or not (
                (session and item.get("binding_id") == session)
                or (pending and item.get("acp_session") == pending)
            ):
                raise ValueError("该任务 ID 不属于当前 Gemini 会话。")
            if cancelled.is_set():
                return None
            prev_status = item.get("status")
            _acp().server.normalize_failed_reply(item)
            if item.get("status") != prev_status:
                _acp().server.save(db, item)
            if item.get("acp_delivered"):
                return "这条 Gemini 回复已经投递过了。"
            if item["status"] == "completed":
                exposed = _acp().server.expose(item)
                delivered = self.deliver_reply(db, item, exposed, emit)
                if session:
                    stored = _acp().server.binding(db, session) if db.execute("SELECT 1 FROM conversation WHERE id=?", (session,)).fetchone() else None
                    if stored is not None:
                        cs = chatstore.read_chatstore_turns(stored.get("conversation_id"))
                        turns = cs.get("turns") if cs and cs.get("turns") else []
                        delivery_receipts.apply_delivery_receipt(
                            stored,
                            turns,
                            delivered_messages=self._delivered_turn_messages(item, exposed),
                            delivered_turns_count=2,
                            identity_fn=getattr(_acp().server, "message_identity", None),
                        )
                        _acp().server.save_conversation(db, stored)
                return delivered
            if item["status"] == "not_submitted":
                has_payload = bool((item.get("prompt_text") or item.get("acp_first_prompt") or "").strip())
                if not has_payload:
                    return self.failure_message(item)
            elif (
                item["status"] == "task_failed"
                and item.get("code") == "submission_unconfirmed"
                and not item.get("binding_id")
                and not item.get("conversation_id")
            ):
                unconfirmed_first_turn = True
            elif not _acp().server.unconfirmed_bound_failure(item):
                _acp().server.resume_tracking(db, item, recheck_failure=True)

        if locals().get("unconfirmed_first_turn"):
            return self._claim_or_resend_unconfirmed_first_turn(
                task_id, item, cancelled, pending=pending, emit=emit, acp_session=acp_session
            )

        if item["status"] == "not_submitted":
            if session:
                live, is_cached, probe_error = self._probe_native_task_live(
                    session,
                    budget=35,
                    use_watch_first=False,
                    follow_sidebar=True,
                    select_bound=True,
                    queue_wait_seconds=SYNC_QUEUE_WAIT_SECONDS,
                    cancelled=cancelled,
                    acp_session=acp_session,
                )
                if cancelled and cancelled.is_set():
                    return None
                if not is_cached and isinstance(live, dict) and live.get("status") == "conversation_not_found":
                    with _acp().server.read_journal() as db:
                        try:
                            stored_snap = _acp().server.binding(db, session)
                        except ValueError:
                            stored_snap = None
                    return self._handle_missing_conversation(
                        session,
                        item,
                        (stored_snap or {}).get("messages") or [],
                        live=live,
                        read_err=probe_error,
                        live_title=live.get("title") or (stored_snap or {}).get("title") or item.get("window_title"),
                        cancelled=cancelled,
                        emit=emit,
                        acp_session=acp_session,
                        force_retry=False,
                    )
                if is_cached or not isinstance(live, dict) or live.get("status") not in {"ready", "running", "task_failed"}:
                    failed_status = live.get("status") if isinstance(live, dict) else "helper_timeout"
                    busy_wait = not failed_status or failed_status in TRANSIENT_SYNC_STATUSES
                    return self._format_sync_diagnostic_zh(
                        task_id=task_id,
                        live_status=failed_status,
                        landed="unknown",
                        error_detail=probe_error or (live.get("detail") if isinstance(live, dict) else None) or "无法读取 Gemini 实时状态。",
                        next_cmd=(
                            "排队等待后实时读取仍受阻，已拒绝盲目重发。请稍后重试 `/sync` 或 `/sync retry`。"
                            if busy_wait
                            else "实时读取受阻，已拒绝盲目重发。请检查 Gemini 窗口后重试 `/sync` 或 `/sync retry`。"
                        ),
                        cached_fallback=is_cached,
                    )
                if live["status"] == "running":
                    return self._track_live_running_conversation(
                        session, cancelled, emit=emit, acp_session=acp_session, title=live.get("title")
                    )
                if live["status"] == "task_failed":
                    return self._recover_failed_live_turn(
                        session,
                        item,
                        live.get("messages") or [],
                        cancelled=cancelled,
                        emit=emit,
                        acp_session=acp_session,
                        title=live.get("title"),
                        is_history_gap=bool(live.get("history_gap")),
                    )
                is_gap = bool(live.get("history_gap"))
                live_msgs = live.get("messages") or []
                landed, live_msgs, is_gap = self._deep_read_history_gap(
                    session, item, live_msgs, is_gap, cancelled=cancelled
                )
                if landed is True:
                    if self._is_interrupted_error_turn(item, live_msgs):
                        return self._auto_resend_or_continue(
                            session,
                            session,
                            item,
                            mode="continue",
                            cancelled=cancelled,
                            emit=emit,
                            title=live.get("title"),
                            tail_preview=self._tail_preview_from_messages(live_msgs),
                        )
                    return self._deliver_stored_delta(
                        session,
                        emit=emit,
                        empty_message="消息已落地，当前 Gemini 没有新的未同步回复。",
                        live_messages=live_msgs,
                        is_history_gap=is_gap,
                    )
                if landed is None:
                    delivered_delta = self._deliver_stored_delta(
                        session,
                        emit=emit,
                        empty_message=None,
                        live_messages=live_msgs,
                        is_history_gap=is_gap,
                    )
                    if delivered_delta is not None:
                        return delivered_delta
                    return self._format_sync_diagnostic_zh(
                        title=live.get("title"),
                        task_id=task_id,
                        live_status="history_gap" if is_gap else "ready",
                        landed="unknown",
                        tail_preview=self._tail_preview_from_messages(live_msgs),
                        error_detail=live.get("detail") or "历史片段不完整，无法确认未提交轮次是否已落地。",
                        next_cmd="已拒绝盲目重发。请发送 `/sync tail` 查看最新内容，或确认未发送后执行 `/sync retry`。",
                    )
            return self._auto_resend_or_continue(
                session,
                session,
                item,
                mode="resend",
                cancelled=cancelled,
                emit=emit,
                pending=pending,
            )

        if _acp().server.unconfirmed_bound_failure(item):
            result = None
            try:
                result = _acp().server.get_result(task_id, cancelled=cancelled, recheck_delivery=True, budget=30)
            except _acp().server.BridgeBusy:
                result = None
            if cancelled.is_set():
                return None
            if isinstance(result, dict) and result.get("status") == "completed":
                with _acp().server.journal(wait_seconds=_acp().UI_QUEUE_SECONDS) as db:
                    rec = _acp().server.read_task(db, task_id)
                    delivered = self.deliver_reply(db, rec, result, emit)
                self._advance_sync_cursor(
                    session,
                    delivered_messages=self._delivered_turn_messages(rec, result),
                )
                if cancelled.is_set() or delivered is None:
                    return delivered
                follow_up = self._maybe_follow_live_running_after_delivery(
                    session,
                    cancelled=cancelled,
                    emit=emit,
                    acp_session=acp_session,
                )
                if follow_up is None:
                    return None if cancelled.is_set() else delivered
                if emit:
                    return follow_up
                if delivered and follow_up:
                    return f"{delivered}\n\n{follow_up}"
                return follow_up or delivered
            live, is_cached, probe_error = self._probe_native_task_live(
                session,
                budget=35,
                use_watch_first=False,
                follow_sidebar=True,
                select_bound=True,
                queue_wait_seconds=SYNC_QUEUE_WAIT_SECONDS,
                cancelled=cancelled,
                acp_session=acp_session,
            )
            if cancelled and cancelled.is_set():
                return None
            if not is_cached and isinstance(live, dict) and live.get("status") == "conversation_not_found":
                with _acp().server.read_journal() as db:
                    try:
                        stored_snap = _acp().server.binding(db, session)
                    except ValueError:
                        stored_snap = None
                return self._handle_missing_conversation(
                    session,
                    item,
                    (stored_snap or {}).get("messages") or [],
                    live=live,
                    read_err=probe_error,
                    live_title=live.get("title") or (stored_snap or {}).get("title") or item.get("window_title"),
                    cancelled=cancelled,
                    emit=emit,
                    acp_session=acp_session,
                    force_retry=False,
                )
            if is_cached or not isinstance(live, dict) or live.get("status") not in {"ready", "running", "task_failed"}:
                failed_status = live.get("status") if isinstance(live, dict) else "helper_timeout"
                busy_wait = not failed_status or failed_status in TRANSIENT_SYNC_STATUSES
                return self._format_sync_diagnostic_zh(
                    task_id=task_id,
                    live_status=failed_status,
                    landed="unknown",
                    error_detail=probe_error or (live.get("detail") if isinstance(live, dict) else None) or "无法核验该轮消息是否落地。",
                    next_cmd=(
                        "排队等待后实时读取仍受阻，已拒绝盲目重发。请检查 Gemini 窗口后重试 `/sync` 或发送 `/sync status`。"
                        if busy_wait
                        else "实时读取受阻，已拒绝盲目重发。请检查 Gemini 窗口后重试 `/sync` 或发送 `/sync status`。"
                    ),
                    cached_fallback=is_cached,
                )
            live_messages = live.get("messages") or []
            is_gap = bool(live.get("history_gap"))
            if live["status"] == "running":
                return self._track_live_running_conversation(
                    session, cancelled, emit=emit, acp_session=acp_session, title=live.get("title")
                )
            if live["status"] == "task_failed":
                return self._recover_failed_live_turn(
                    session,
                    item,
                    live_messages,
                    cancelled=cancelled,
                    emit=emit,
                    acp_session=acp_session,
                    title=live.get("title"),
                    is_history_gap=is_gap,
                )
            landed = self._prompt_landed_in_history(item, live_messages, partial_tail=is_gap)
            if landed is False:
                return self._auto_resend_or_continue(
                    session,
                    session,
                    item,
                    mode="resend",
                    cancelled=cancelled,
                    emit=emit,
                    title=live.get("title"),
                    tail_preview=self._tail_preview_from_messages(live_messages),
                )
            if landed is True and self._is_interrupted_error_turn(item, live_messages):
                return self._auto_resend_or_continue(
                    session,
                    session,
                    item,
                    mode="continue",
                    cancelled=cancelled,
                    emit=emit,
                    title=live.get("title"),
                    tail_preview=self._tail_preview_from_messages(live_messages),
                )
            delivered_delta = self._deliver_stored_delta(
                session,
                emit=emit,
                empty_message=None,
                live_messages=live_messages,
                is_history_gap=is_gap,
            )
            if delivered_delta is not None:
                return delivered_delta
            if landed is True:
                return "上一轮消息已落地，Gemini 回复已同步（暂无新的未读消息）。"
            return self._format_sync_diagnostic_zh(
                title=live.get("title"),
                task_id=task_id,
                live_status="history_gap" if is_gap else "ready",
                landed="unknown" if landed is None else landed,
                tail_preview=self._tail_preview_from_messages(live_messages),
                next_cmd="可发送 `/sync tail` 查看最新对话内容，或发送 `/sync retry` 手动重试。",
            )

        outcome, payload = self._poll_task_with_elicitation(
            acp_session or session,
            task_id,
            cancelled,
            emit=emit,
            binding=session or item.get("binding_id"),
        )
        if outcome == "completed":
            return payload
        if outcome == "cancelled":
            return None
        if isinstance(payload, dict) and payload.get("status") == "task_failed" and session:
            if self._is_interrupted_error_turn(payload):
                return self._auto_resend_or_continue(
                    session,
                    session,
                    item,
                    mode="continue",
                    cancelled=cancelled,
                    emit=emit,
                )
        return self._format_sync_diagnostic_zh(
            task_id=task_id,
            live_status=payload.get("status") if isinstance(payload, dict) else "task_failed",
            error_detail=(payload.get("detail") or payload.get("code") or payload.get("status")) if isinstance(payload, dict) else str(payload),
            next_cmd="可发送 `/sync retry` 手动重试，或发送 `/sync tail` 查看最新输出。",
        )
