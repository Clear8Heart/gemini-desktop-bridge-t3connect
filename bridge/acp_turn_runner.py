"""Turn progress tracking, silent-running stall detection, and elicitation retry state helpers."""

from __future__ import annotations

import sqlite3
import time

import server

ANSWER_INPUT_DEFERRED_STATUSES = frozenset({
    "submission_pending",
    "confirmation_pending",
    "helper_busy",
})
ANSWER_INPUT_RETRYABLE_STATUSES = frozenset({
    "conversation_not_selected",
    "window_unavailable",
    "ui_deadline",
    "result_unavailable",
    "helper_timeout",
    "helper_exited_without_response",
    "helper_launch_failed",
    "helper_launch_uncertain",
    "app_starting",
})
ANSWER_INPUT_MAX_RETRIES = 4
ANSWER_INPUT_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 6.0)
ELICITATION_TRANSIENT_CODES = frozenset({
    "helper_busy",
    "helper_timeout",
    "helper_exited_without_response",
    "helper_launch_failed",
    "helper_launch_uncertain",
    "submission_pending",
    "confirmation_pending",
    "stop_pending",
})
ELICITATION_TRANSIENT_PHASES = frozenset({
    "read_yielded",
    "sidebar_not_visible",
    "awaiting_sidebar_status",
    "verifying_delivery",
    "waiting_for_input",
})


def should_reset_elicitation_state(result: dict) -> bool:
    """Return True only when the task is confirmed running or terminal, never on transient read jitter."""
    status = str(result.get("status") or "")
    if status == "attention_required":
        return False
    if status in server.TERMINAL or status in {"timed_out", "failed", "cancelled"}:
        return True
    if status == "running":
        if result.get("code") in ELICITATION_TRANSIENT_CODES:
            return False
        if result.get("phase") in ELICITATION_TRANSIENT_PHASES:
            return False
        return True
    return False

def _extract_chat_activity_sig(ev):
    """Extract monotonic ChatStore activity signature from a BridgeDaemon watch event or get_result dict."""
    if not isinstance(ev, dict):
        return None
    updated = ev.get("chat_updated_at")
    if updated is None:
        updated = ev.get("_chat_updated_at")
    if not isinstance(updated, (int, float)) or updated <= 0:
        return None
    total_bytes = ev.get("chat_total_bytes")
    if total_bytes is None:
        total_bytes = ev.get("_chat_total_bytes")
    turns = ev.get("chat_assistant_turns")
    if turns is None:
        turns = ev.get("_chat_assistant_turns")
    return (
        round(float(updated), 3),
        int(total_bytes or 0),
        int(turns or 0),
    )


def _should_probe_silent_running_stall(
    now_mono,
    last_real_activity_at,
    chat_silent_seconds,
    *,
    threshold=None,
    waiting_for_user=False,
    tool_running=False,
):
    """Return True when sidebar still says running but both local tracking and ChatStore have been silent."""
    if waiting_for_user:
        return False
    if not isinstance(chat_silent_seconds, (int, float)):
        return False
    base_threshold = float(server.SILENT_RUNNING_STALL_SECONDS if threshold is None else threshold)
    effective_threshold = base_threshold * (2.0 if tool_running else 1.0)
    if float(chat_silent_seconds) < effective_threshold:
        return False
    return (float(now_mono) - float(last_real_activity_at)) >= effective_threshold


def _mark_silent_running_stall(task_id, silent_seconds, *, detail=None, partial_sample=None):
    """Persist a terminal task_failed record and stop Gemini's stuck composer when sidebar stays silently stuck in running."""
    minutes = max(1, int(round(float(silent_seconds) / 60.0)))
    conv_id = None
    mode = "task"
    is_terminal = False
    try:
        with server.read_journal() as db:
            if db is not None:
                item = server.read_task(db, task_id)
                if item:
                    is_terminal = item.get("status") in server.TERMINAL
                    if not is_terminal:
                        conv_id = item.get("conversation_id")
                        mode = item.get("mode") or "task"
    except (OSError, RuntimeError, sqlite3.Error):
        pass
    stopped = False
    if conv_id and server.daemon_socket_path().exists():
        try:
            stop_res = server.invoke("stop", 15, conversationID=conv_id, mode=mode)
            stopped = isinstance(stop_res, dict) and stop_res.get("status") in {"stopped", "not_running"}
        except Exception:
            stopped = False
    if detail:
        msg = detail
    elif stopped:
        msg = (
            f"Gemini 侧栏虽仍显示运行中，但会话已连续约 {minutes} 分钟无任何流式写入或工具活动"
            "（常见于原生 subagent 丢唤醒或服务端静默断流）。Bridge 已确认停止该轮次并释放会话锁，可直接重试或发送新消息。"
        )
    else:
        msg = (
            f"Gemini 侧栏虽仍显示运行中，但会话已连续约 {minutes} 分钟无任何流式写入或工具活动"
            "（常见于原生 subagent 丢唤醒或服务端静默断流）。Bridge 尝试自动停止该轮次未获确认，请先在 Gemini 客户端确认状态后再重试或发送新消息。"
        )
    snippet = str(partial_sample or "").strip()
    if snippet and "停滞前最后可读进展" not in msg:
        if len(snippet) > 600:
            snippet = "…" + snippet[-600:].lstrip()
        msg = f"{msg}\n\n停滞前最后可读进展：\n{snippet}"
    try:
        with server.journal(wait_seconds=6) as db:
            item = server.read_task(db, task_id)
            if item and item.get("status") not in server.TERMINAL:
                item.update(
                    status="task_failed",
                    code="gemini_silent_running_stall",
                    phase="silent_running_stall",
                    detail=msg,
                )
                server.save(db, item)
    except (OSError, RuntimeError, sqlite3.Error):
        pass
    return {
        "task_id": task_id,
        "status": "task_failed",
        "code": "gemini_silent_running_stall",
        "phase": "silent_running_stall",
        "detail": msg,
    }


def _maybe_auto_stop_stale_composer_busy(binding_id, *, conv_id=None, mode="task", threshold=None):
    """When submit hits composer_busy, auto-stop only if ChatStore has been silent >= threshold."""
    if not server.daemon_socket_path().exists():
        return False, None
    target_conv = conv_id
    if not target_conv and binding_id:
        try:
            with server.read_journal() as db:
                rec = server.binding(db, binding_id)
                if rec:
                    target_conv = rec.get("conversation_id")
        except (OSError, ValueError, sqlite3.Error):
            target_conv = None
    if not target_conv:
        return False, None
    try:
        snap = server.daemon_watch_snapshot(target_conv, since_version=0, long_poll_ms=0)
    except Exception:
        return False, None
    chat_silent = snap.get("chat_silent_seconds") if isinstance(snap, dict) else None
    limit = float(server.SILENT_RUNNING_STALL_SECONDS if threshold is None else threshold)
    if not isinstance(chat_silent, (int, float)) or float(chat_silent) < limit:
        return False, (float(chat_silent) if isinstance(chat_silent, (int, float)) else None)
    try:
        stop_res = server.invoke("stop", 15, conversationID=target_conv, mode=mode or "task")
    except Exception:
        return False, float(chat_silent)
    stopped = isinstance(stop_res, dict) and stop_res.get("status") in {"stopped", "not_running"}
    return stopped, float(chat_silent)



def _tool_kind_for_name(tool_name):
    low = str(tool_name or "").lower()
    if any(k in low for k in ("read", "view", "list", "search", "grep", "find", "status", "guide", "info", "get_")):
        return "read"
    if any(k in low for k in ("write", "edit", "move", "create", "delete", "replace", "patch")):
        return "edit"
    if any(k in low for k in ("command", "process", "exec", "task", "ego_run", "run", "shell")):
        return "execute"
    return "other"


_THOUGHT_NOISE_EXACT = frozenset({
    "allow", "allow once", "allow always", "allow for this session", "allowed",
    "deny", "denied", "cancel", "continue", "reject", "rejected", "stop", "skip",
    "confirm", "approve", "approved", "decline",
    "允许", "允许一次", "始终允许", "本次会话允许", "已允许", "拒绝", "已拒绝",
    "取消", "继续", "停止", "跳过", "确认", "同意",
    "已收起", "已展开", "collapsed", "expanded",
    "正在深入思考", "正在思考", "深度思考", "思考中", "思考过程",
    "显示思路", "隐藏思路", "查看思路", "收起思路", "展开思路",
    "thinking", "deep thinking", "show thinking", "hide thinking",
    "thought process", "thinking process", "reasoning",
    "working", "loading", "running", "processing",
    "运行命令", "执行命令", "调用工具", "工具调用", "等待确认", "需要确认",
    "run command", "running command", "tool call", "calling tool",
    "waiting for confirmation", "waiting for approval",
    "gemini cloud terminal mesh", "cloud terminal", "desktop commander",
    "整理您的研究步骤", "整理你的研究步骤",
})
_THOUGHT_NOISE_PREFIXES = (
    "正在核对", "核对你的", "核对您的", "整理你的", "整理您的",
)
_THOUGHT_STATUS_SUFFIXES = frozenset({
    "允许", "已允许", "允许一次", "始终允许", "拒绝", "已拒绝", "取消", "确认", "等待确认",
    "allow", "allowed", "allow once", "allow always", "deny", "denied",
    "approved", "rejected", "pending", "confirm", "cancelled", "canceled",
})


def _is_thought_boilerplate(line):
    low = str(line or "").strip().lower()
    stripped = low.strip("·•….:。 ")
    if len(stripped) < 2:
        return True
    if low in _THOUGHT_NOISE_EXACT or stripped in _THOUGHT_NOISE_EXACT:
        return True
    if any(stripped.startswith(p) for p in _THOUGHT_NOISE_PREFIXES):
        return True
    for sep in ("·", "•"):
        if sep in low:
            tail = low.rsplit(sep, 1)[-1].strip("·•….:。 ")
            if tail in _THOUGHT_STATUS_SUFFIXES:
                return True
    if (low.startswith("thought for ") or low.startswith("已思考") or low.startswith("思考了")) and len(low) <= 24:
        return True
    return False


class LiveProgressTracker:
    """Translates BridgeDaemon zero-AX progress events into deduplicated ACP thoughts & tool calls."""

    def __init__(self, task_id, emit, *, title_prefix="", on_stage=None):
        self.task_id = str(task_id)
        self.emit = emit
        self.title_prefix = str(title_prefix or "").strip()
        self.on_stage = on_stage
        self.last_stage = ""
        self.last_app_flow = ""
        self.last_thought_bytes = 0
        self.last_thought_seq = 0
        self.last_thought_text = ""
        self.has_native_thought = False
        self.emitted_thought_lines = set()
        self.last_plan_stage = ""
        self.last_plan_bytes = 0
        self.active_tool_seq = None
        self.active_tool_id = None
        self.active_tool_title = ""
        self.completed_tool_seqs = set()
        self.latest_title = None

    @property
    def tool_call_count(self) -> int:
        total = len(self.completed_tool_seqs)
        if self.active_tool_seq is not None and self.active_tool_seq not in self.completed_tool_seqs:
            total += 1
        return total

    def _format_title(self, raw_title):
        if not raw_title:
            return raw_title
        if not self.title_prefix or raw_title.startswith(self.title_prefix):
            return raw_title
        return f"{self.title_prefix} {raw_title}"

    def _notify_stage(self, stage_label, *, stage_kind="", bytes_val=0):
        if self.on_stage is None or not stage_label:
            return
        if stage_kind == "responding":
            if self.last_plan_stage == "responding" and (bytes_val - self.last_plan_bytes) < 16384:
                return
            self.last_plan_stage = "responding"
            self.last_plan_bytes = bytes_val
        else:
            if stage_label == self.last_plan_stage:
                return
            self.last_plan_stage = stage_label
            self.last_plan_bytes = 0
        try:
            self.on_stage(stage_label)
        except Exception:
            pass

    def _emit_thought(self, text):
        self.emit({
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": text},
        })

    def consume(self, progress):
        if not isinstance(progress, dict):
            return self.latest_title
        stage = str(progress.get("stage") or "")
        bytes_val = int(progress.get("bytes") or 0)
        app_flow = str(progress.get("app_flow") or "")
        tool_name = str(progress.get("tool") or "")
        tool_phase = str(progress.get("tool_phase") or "")
        tool_detail = str(progress.get("tool_detail") or "")
        tool_seq = int(progress.get("tool_seq") or 0)
        tool_ms = int(progress.get("tool_ms") or 0)
        tool_ok = bool(progress.get("tool_ok", True))
        thought_text = str(progress.get("thought_text") or "").strip()
        thought_seq = int(progress.get("thought_seq") or 0)

        if thought_text and (thought_seq > self.last_thought_seq or thought_text != self.last_thought_text):
            new_lines = []
            for raw_line in thought_text.splitlines():
                line = raw_line.strip()
                if not line or _is_thought_boilerplate(line) or line in self.emitted_thought_lines:
                    continue
                self.emitted_thought_lines.add(line)
                new_lines.append(line)
            if thought_seq > self.last_thought_seq:
                self.last_thought_seq = thought_seq
            self.last_thought_text = thought_text
            if new_lines:
                self.has_native_thought = True
                self._emit_thought("\n".join(new_lines) + "\n")

        if app_flow == "plan_received" and app_flow != self.last_app_flow:
            self.last_app_flow = app_flow

        if stage == "thinking" and self.last_stage != "thinking":
            self.last_stage = "thinking"
            if not self.has_native_thought:
                self._emit_thought("Gemini is thinking...\n")
        elif stage == "responding":
            if self.last_stage != "responding":
                self.last_stage = "responding"
                self.last_thought_bytes = bytes_val
                suffix = f" ({bytes_val / 1024:.1f} KB)" if bytes_val >= 1024 else ""
                self._emit_thought(f"Gemini is writing response{suffix}...\n")
            elif bytes_val - self.last_thought_bytes >= 4096:
                self.last_thought_bytes = bytes_val
                self._emit_thought(f"Gemini streaming response ({bytes_val / 1024:.1f} KB)...\n")

        if tool_name and tool_seq > 0:
            base_title = f"{tool_name}: {tool_detail}" if tool_detail else tool_name
            if tool_phase == "running":
                if self.active_tool_seq != tool_seq:
                    if self.active_tool_id is not None:
                        self.emit({
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": self.active_tool_id,
                            "title": self.active_tool_title,
                            "status": "completed",
                        })
                    call_id = f"{self.task_id}:tool:{tool_seq}"
                    self.active_tool_seq = tool_seq
                    self.active_tool_id = call_id
                    self.active_tool_title = base_title
                    self.emit({
                        "sessionUpdate": "tool_call",
                        "toolCallId": call_id,
                        "title": base_title,
                        "status": "in_progress",
                        "kind": _tool_kind_for_name(tool_name),
                    })
                elif base_title != self.active_tool_title and self.active_tool_id is not None:
                    self.active_tool_title = base_title
                    self.emit({
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": self.active_tool_id,
                        "title": base_title,
                        "status": "in_progress",
                    })
            elif tool_phase in {"completed", "timeout"} and tool_seq not in self.completed_tool_seqs:
                self.completed_tool_seqs.add(tool_seq)
                dur = f" ({tool_ms / 1000:.1f}s)" if tool_ms >= 100 else ""
                done_title = f"{base_title}{dur}"
                done_status = "completed" if (tool_phase == "completed" and tool_ok) else "failed"
                if self.active_tool_seq == tool_seq and self.active_tool_id is not None:
                    self.emit({
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": self.active_tool_id,
                        "title": done_title,
                        "status": done_status,
                    })
                    self.active_tool_seq = None
                    self.active_tool_id = None
                    self.active_tool_title = ""
                else:
                    call_id = f"{self.task_id}:tool:{tool_seq}"
                    self.emit({
                        "sessionUpdate": "tool_call",
                        "toolCallId": call_id,
                        "title": base_title,
                        "status": "in_progress",
                        "kind": _tool_kind_for_name(tool_name),
                    })
                    self.emit({
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": call_id,
                        "title": done_title,
                        "status": done_status,
                    })

        if tool_phase == "running" and tool_name:
            raw_title = f"Gemini running {tool_name} ({tool_detail})" if tool_detail else f"Gemini running {tool_name}"
            self._notify_stage(raw_title, stage_kind="tool")
        elif stage == "thinking":
            raw_title = "Gemini is thinking..."
            self._notify_stage("思考中", stage_kind="thinking")
        elif stage == "responding":
            raw_title = (
                f"Gemini is writing response ({bytes_val / 1024:.1f} KB)"
                if bytes_val >= 1024
                else "Gemini is writing response..."
            )
            stage_text = f"正在输出回复 ({bytes_val / 1024:.1f} KB)" if bytes_val >= 1024 else "正在输出回复"
            self._notify_stage(stage_text, stage_kind="responding", bytes_val=bytes_val)
        elif app_flow == "plan_received":
            raw_title = "Gemini received execution plan"
            self._notify_stage("已生成执行计划", stage_kind="plan")
        elif stage == "submitted":
            raw_title = "Gemini received message, starting..."
            self._notify_stage("已送达 Gemini，等待响应", stage_kind="submitted")
        else:
            raw_title = None
        title = self._format_title(raw_title) if raw_title else self.latest_title
        self.latest_title = title
        return title

    def close_open(self, status="completed"):
        if self.active_tool_id is not None:
            self.emit({
                "sessionUpdate": "tool_call_update",
                "toolCallId": self.active_tool_id,
                "title": self.active_tool_title,
                "status": status,
            })
            self.active_tool_seq = None
            self.active_tool_id = None
            self.active_tool_title = ""


