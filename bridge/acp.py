#!/usr/bin/env python3
"""Expose explicitly bound Gemini Desktop tasks to an ACP client."""

import base64
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import random
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

try:
    import local_tools  # 文字协议：<tool_call> 解析与执行（deemac 精简实现）
except Exception:  # noqa: BLE001 - 缺模块不影响桥本身
    local_tools = None
from urllib.parse import quote, unquote, urlsplit

import host_adapter
import server


MODEL = "gemini-desktop"
DEFAULT = {"value": MODEL, "name": "Use Gemini’s current model"}
DEFAULT_EFFORT = {"value": "default", "name": "Use Gemini’s current thinking level"}
SYNC_COMMAND = {
    "name": "sync",
    "description": "实时对账并拉取 Gemini 新回复、自动补发/续跑中断轮次，或查看会话状态（/sync status | /sync all | /sync retry | /sync tail）",
    "input": {"hint": "可选: status [目标] | all | retry | tail [N] [raw] | acp-<task_id> | <session_id>"},
}

_SYNC_TARGET_RE = re.compile(
    r"acp-[A-Za-z0-9_-]+|gemini-[a-f0-9]{24}|(?:sidebar\.conversation\.)?c_[a-zA-Z0-9_-]+"
)


def _parse_sync_command(text):
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped == "/sync":
        return ("sync", None)
    if not stripped.startswith("/sync"):
        return None
    m = re.match(r"^/sync(?:\s+(.*))?$", stripped)
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return ("sync", None)
    tokens = rest.split()
    head = tokens[0]
    if head == "retry" and len(tokens) == 1:
        return ("retry", None)
    if head in {"all", "sessions", "list"} and len(tokens) == 1:
        return ("all", None)
    if head in {"status", "info"} and len(tokens) <= 2:
        target = tokens[1] if len(tokens) == 2 else None
        if target is None or _SYNC_TARGET_RE.fullmatch(target):
            return ("status", target)
        return None
    if head == "tail" and len(tokens) <= 3:
        count = 2
        raw = False
        for tok in tokens[1:]:
            if tok == "raw" and not raw:
                raw = True
            elif tok.isdigit() and 1 <= int(tok) <= 50:
                count = int(tok)
            else:
                return None
        return ("tail", (count, raw))
    if len(tokens) == 1:
        if re.fullmatch(r"acp-[A-Za-z0-9_-]+", head):
            return ("task", head)
        if re.fullmatch(r"gemini-[a-f0-9]{24}|(?:sidebar\.conversation\.)?c_[a-zA-Z0-9_-]+", head):
            return ("status", head)
    return None


_SYNC_STATUS_ZH = {
    "ready": "空闲就绪",
    "running": "正在运行",
    "completed": "已完成",
    "submission_unknown": "待确认投递",
    "result_unavailable": "等待读取回复",
    "attention_required": "等待处理/确认",
    "conversation_not_found": "未找到目标会话",
    "task_failed": "执行失败",
    "not_submitted": "未成功发送",
    "timed_out": "等待超时",
    "released": "已释放",
    "window_unavailable": "Gemini 窗口不可用",
    "not_selected": "目标会话未选中",
    "helper_timeout": "辅助读取超时",
    "helper_busy": "窗口繁忙",
    "history_gap": "历史片段不完整",
    "history_changed": "历史已更新",
}


def _status_zh(status):
    if not status:
        return "未知"
    return _SYNC_STATUS_ZH.get(status, str(status))
SKILL_DIRS = (
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".config" / "magpie" / "library" / "skills",
)


def _parse_skill_frontmatter(skill_md: Path):
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    name = ""
    desc = ""
    lines = parts[1].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("name:"):
            name = line.split(":", 1)[1].strip().strip('"').strip("'")
        elif line.startswith("description:"):
            val = line.split(":", 1)[1].strip()
            if val in ("|", ">", "|-", ">-"):
                buf = []
                i += 1
                while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                    if lines[i].strip():
                        buf.append(lines[i].strip())
                    i += 1
                desc = " ".join(buf)
                continue
            desc = val.strip('"').strip("'")
        i += 1
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        return None
    desc = " ".join(desc.split())
    if len(desc) > 160:
        desc = desc[:157].rstrip() + "..."
    return name, (desc or f"Run skill {name}")


def discover_skill_commands():
    commands = []
    skill_map = {}
    roots = [d for d in SKILL_DIRS if d.is_dir()]
    if not roots:
        return [SYNC_COMMAND], skill_map
    for root in roots:
        try:
            entries = sorted(root.iterdir(), key=lambda x: x.name)
        except OSError:
            continue
        for entry in entries:
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            parsed = _parse_skill_frontmatter(skill_md)
            if not parsed:
                continue
            name, desc = parsed
            if name == "sync" or name in skill_map:
                continue
            skill_map[name] = skill_md.resolve()
            commands.append({
                "name": name,
                "description": desc,
                "input": {"hint": "Optional prompt or context for this skill"},
            })
    commands.sort(key=lambda c: c["name"])
    return [SYNC_COMMAND] + commands, skill_map


def expand_skill_slash_command(message: str):
    stripped = message.lstrip()
    if not stripped.startswith("/"):
        return message
    m = re.match(r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?:\s+(.*))?$", stripped, re.DOTALL)
    if not m:
        return message
    cmd = m.group(1)
    rest = (m.group(2) or "").strip()
    if cmd == "sync":
        return message
    _, skill_map = discover_skill_commands()
    skill_md = skill_map.get(cmd)
    if skill_md is None:
        return message
    header = (
        f"[ACP Skill: /{cmd}] Read and follow the skill instructions in `{skill_md}` "
        f"(skill directory: `{skill_md.parent}`)."
    )
    return f"{header}\n\n{rest}" if rest else header
T3 = Path.home() / ".local/bin/t3"
THREAD_PREFIX = "thread:provider:acpRegistry:provider-instance:gemini-desktop-bridge:native-thread:"
PROBE_SESSION = "gemini-acp-probe"
NEW_SESSION_PREFIX = "gemini-t3-"
ACP_SESSION_PREFIX = "gemini-acp-session-"
BINDING_ID = re.compile(r"gemini-[a-f0-9]{24}")
DEFAULT_SELECTION = (MODEL, "default")
UI_QUEUE_SECONDS = 6 * 60
TRACKING_STATES = {"running", "submission_unknown", "conversation_not_found", "result_unavailable", "attention_required"}
RESTART_NOTICE = "Continue where you left off. Your last turn was cut short"
HISTORY_ITEM = re.compile(
    r"(?m)^\[Historical (?:user|assistant); ([\w-]+); thread=([^;\n]+); run=[^;\n]+; "
    r"item=([^;\n]+); provider-thread=([^;\n]+); status=[^]\n]+\]\n"
)
HISTORY_LABELS = {
    "user_message": "Earlier request", "assistant_message": "Previous agent response",
    "file_change": "Changed files", "command_execution": "Command result",
    "proposed_plan": "Plan", "error": "Error", "run_interrupt_result": "Run interruption",
}
T3_ATTACHMENT = re.compile(
    r'(?m)^\[Attached (?:file|image) "(?P<name>[^\n]+)" is saved at: (?P<path>/[^\n]+?)'
    r'(?: \(text extracted to: /[^\n]+\))?\]$'
)
T3_THREAD_CONTEXT = re.compile(r'(?ms)^<context kind="thread" id="[^"\n]+">\n(.*?)\n</context>[ \t]*$')
THREAD_CONTEXT_CHARS = 10_000
HANDOFF_DIFF_BYTES = 128 * 1024
MAX_EMBEDDED_BYTES = 10 * 1024 * 1024
WATCH_LABEL = "local.gemini-desktop-bridge.watch"
AUTO_SYNC_LOG_MAX_BYTES = 2 * 1024 * 1024
STOP_SETTLE_SECONDS = 45
DELIVERY_GRACE_SECONDS = 20.0
DELIVERY_CLAIM_SECONDS = 30.0

BUSY_RETRY_SECONDS = 90
BUSY_DETAIL = "Gemini Desktop is busy with another task."
MAX_TOOL_ITERATIONS = None
TOOL_OUTPUT_LIMIT = 12000
CHAT_TOOL_LOOP = os.environ.get("GEMINI_BRIDGE_CHAT_TOOL_LOOP", "0") == "1"


def clamp_tool_output(text, limit=TOOL_OUTPUT_LIMIT):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[截断，共 {len(text)} 字符]"




def remote_mode():
    """Return whether this ACP process serves a remote client over SSH.

    Remote mode avoids reading the local T3 projection.  Prompt tracking still
    waits for the native Gemini task and returns its reply synchronously.
    """
    return os.environ.get("GEMINI_BRIDGE_REMOTE") == "1"


def task_models():
    return {
        "gemini-" + hashlib.sha256(model["label"].encode()).hexdigest()[:16]: model
        for model in server.read_model_catalog("task") if model["available"]
    }


def task_folders():
    return {
        "folder-" + hashlib.sha256(path.encode()).hexdigest()[:24]: (path, name)
        for path, name in server.read_shared_folders().items()
    }


def imported_t3_binding():
    thread_id = os.environ.get("T3CODE_THREAD_ID", "")
    if not thread_id.startswith(THREAD_PREFIX):
        return None
    session = thread_id[len(THREAD_PREFIX):]
    if not BINDING_ID.fullmatch(session):
        return None
    with server.read_journal() as db:
        if db is not None and db.execute("SELECT 1 FROM conversation WHERE id=?", (session,)).fetchone():
            return session
    return None


def t3_session_id():
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    if thread and not thread.startswith(THREAD_PREFIX):
        return NEW_SESSION_PREFIX + hashlib.sha256(thread.encode()).hexdigest()[:24]
    return None


def acp_session_prefix():
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    scope = hashlib.sha256(thread.encode()).hexdigest()[:24]
    return f"{ACP_SESSION_PREFIX}{scope}-"


def is_current_acp_session(session):
    if not session or not session.startswith(ACP_SESSION_PREFIX):
        return False
    if not re.fullmatch(re.escape(acp_session_prefix()) + r"[a-f0-9]{32}", session):
        raise ValueError("This Gemini ACP session belongs to another T3 Code thread.")
    return True


def pending_session(session):
    current = t3_session_id()
    return current if current and (session in {current, PROBE_SESSION} or is_current_acp_session(session)) else None


def session_binding(session):
    if pending := pending_session(session):
        with server.read_journal() as db:
            item = server.acp_first_task(db, pending)
        return item.get("binding_id") if item else None
    if session and session.startswith(NEW_SESSION_PREFIX):
        raise ValueError("This Gemini ACP session belongs to another T3 Code thread.")
    return imported_t3_binding() if session == PROBE_SESSION or is_current_acp_session(session) else session


def updated_selection(selection, option, value, models):
    model, effort = selection
    if option == "model" and (value == MODEL or value in models):
        return (value, "default") if value != model else (model, effort)
    if option == "effort" and value in {
        level["value"] for level in models.get(model, {}).get("efforts", [])
    } | {"default"}:
        return model, value
    raise ValueError(f"The Gemini task does not expose this {option} value.")


def media_markdown(media):
    lines = []
    images = 0
    for entry in media or []:
        path = entry.get("path")
        if not isinstance(path, str) or not path.startswith("/") or any(c in path for c in "<>\n"):
            continue
        if not Path(path).is_file():
            continue
        if str(entry.get("mime_type", "")).startswith("image/"):
            images += 1
            lines.append(f"![Gemini 生成的图片 {images}](<{path}>)")
        else:
            lines.append(f"[{entry.get('name') or Path(path).name}](<{path}>)")
    return "\n\n".join(lines)


def reply_with_media(result):
    text = result.get("reply_markdown", result["reply"])
    extra = media_markdown(result.get("media"))
    return f"{text}\n\n{extra}" if extra else text


def wait_to_poll(task_id, deadline, cancelled, interval=2):
    if cancelled.is_set():
        return False
    remaining = deadline - time.monotonic()
    if remaining > 0:
        if cancelled.wait(min(interval, remaining)):
            return False
        if time.monotonic() < deadline:
            return True
    raise ValueError(
        f"Gemini task {task_id}: Bridge stopped tracking at the polling deadline. "
        f"Gemini may still be running. Use /sync {task_id} in this thread to recover the reply."
    )


def unwrap_t3_prompt(message):
    if message.startswith(("<t3_code_instructions>", "<t3_code_orchestration_instructions>")):
        wrapped = re.search(r"\n<user_request>\n(.*)\n</user_request>(?:\n<|$)", message, re.DOTALL)
        if wrapped:
            return wrapped[1]
    return message


def user_prompt(message, session=None):
    _, message = split_handoff(unwrap_t3_prompt(message), session)
    message = unwrap_t3_prompt(message)
    return re.sub(
        r'^\[T3 Code: (?:this message came through T3 Code\'s tools, not from the user typing in this chat'
        r'|the agent in T3 thread "[^"\n]+" sent this message, not the user)\.\]\n\n',
        "", message, count=1,
    )


def split_handoff(message, session):
    if session and message.startswith("Context handoff ("):
        context, separator, body = message.rpartition("\n\nUser message:\n")
        threads = {THREAD_PREFIX + session, os.environ.get("T3CODE_THREAD_ID")} - {None, ""}
        if separator and any(
            f"Provider context handoff. Thread: {thread}." in context
            or re.search(rf"(?m)^Provider context handoff\. Thread: {re.escape(thread)}$", context)
            or f't3_thread_read({{threadId:"{thread}"' in context
            for thread in threads
        ):
            return context, body
    return "", message


def t3_userdata():
    root = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    return root / "userdata"


def format_t3_thread_history(heading, rows_by_role, budget):
    messages = []
    remaining = budget - len(heading)
    for role, limit, role_budget in (("user", 20, remaining * 3 // 4), ("assistant", 5, remaining // 4)):
        speaker = "User" if role == "user" else "Assistant"
        for order, text in rows_by_role[role][:limit]:
            text = text.replace("\0", "").strip()
            if not text:
                continue
            prefix = f"\n> **{speaker}**\n"
            if role_budget < len(prefix) + 32:
                break
            quoted = "\n".join("> " + line for line in text.splitlines())
            length = min(role_budget - len(prefix) - 1, 1600)
            if len(quoted) > length:
                quoted = quoted[:length].rstrip() + "…"
            entry = prefix + quoted
            messages.append((order, entry))
            role_budget -= len(entry) + 1
    excerpt = "\n".join(entry for _, entry in sorted(messages))
    fallback = "\nNo readable messages in the excerpt."
    return heading + (excerpt or (fallback if remaining >= len(fallback) else ""))


def local_t3_thread_history(userdata, thread):
    database = userdata / "statev2.sqlite"
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            row = db.execute(
                "SELECT title FROM orchestration_v2_projection_threads WHERE thread_id=? AND deleted_at IS NULL", (thread,)
            ).fetchone()
            if row is None:
                raise ValueError(f"T3 Code reference {thread} was not found on the local T3 environment.")
            rows = {}
            for role, limit in (("user", 20), ("assistant", 5)):
                rows[role] = [
                    ((created, message_id), text) for created, message_id, text in db.execute(
                        "SELECT created_at, message_id, substr(json_extract(payload_json, '$.text'), 1, 1601) "
                        "FROM orchestration_v2_projection_messages "
                        "WHERE thread_id=? AND role=? AND streaming=0 "
                        "AND json_type(payload_json, '$.text')='text' "
                        "AND (role!='user' OR COALESCE(json_extract(payload_json, '$.createdBy'), 'user')='user') "
                        "ORDER BY created_at DESC, message_id DESC LIMIT ?",
                        (thread, role, limit),
                    )
                ]
            return row[0], rows
    except (OSError, sqlite3.Error) as error:
        raise ValueError("Bridge could not read the referenced messages from the local T3 Code history.") from error


def linked_t3_thread_history(arguments):
    origin = arguments["environmentId"]
    thread = arguments["threadId"]
    if not all(os.environ.get(name) for name in ("T3_ACP_MCP_ENDPOINT", "T3_ACP_MCP_AUTHORIZATION")):
        raise ValueError(f"T3 Code thread {thread} belongs to {origin}. "
                         "The originating ACP session has no T3 Code MCP connection for linked environments.")
    command = os.environ.get("T3CODE_CLI_PATH") or T3
    try:
        result = subprocess.run(
            [command, "acp-mcp-call", "t3_thread_read", "-"],
            input=json.dumps({**arguments, "limit": 50, "runLimit": 1, "maxCharsPerItem": 1600}),
            text=True, capture_output=True, check=True, timeout=15,
        )
        response = json.loads(result.stdout)
        page = response.get("structuredContent")
        if response.get("isError") or not isinstance(page, dict) or page.get("thread", {}).get("threadId") != thread:
            raise ValueError("The MCP response did not contain the requested thread.")
        rows = {"user": [], "assistant": []}
        roles = {"user_message": "user", "assistant_message": "assistant"}
        for item in sorted(page["items"], key=lambda item: item["position"], reverse=True):
            role = roles.get(item.get("type"))
            if role is None or item.get("status") != "completed" or item.get("sourceThreadId") != thread:
                continue
            if role == "user" and item.get("createdBy") != "user":
                continue
            if isinstance(item.get("text"), str):
                rows[role].append((item["position"], item["text"]))
        return page["thread"]["title"], rows
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, AttributeError, TypeError) as error:
        raise ValueError(f"T3 Code MCP could not read thread {thread} from linked environment {origin}.") from error


def expand_t3_thread_references(message, *, cwd=None, reserved_chars=0, local_terminal=True):
    """Resolve T3 Code thread chips before sending the current request to Gemini."""
    before, start, rest = message.rpartition('\n\n<t3_context version="1">\n')
    records, end, after = rest.partition("\n</t3_context>")
    matches = list(T3_THREAD_CONTEXT.finditer(records)) if start and end else []
    if not matches:
        return message
    if remote_mode():
        raise ValueError("The originating T3 Code environment must resolve thread references before SSH forwarding.")
    userdata = t3_userdata()
    try:
        environment = (userdata / "environment-id").read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError("Bridge could not identify the local T3 Code environment for the thread reference.") from error
    threads = {}
    for match in matches:
        fields = dict(re.findall(r"(?m)^(environmentId|threadId): ([^\r\n]+)$", match[1]))
        thread = fields.get("threadId")
        origin = fields.get("environmentId")
        if not thread or not origin:
            raise ValueError("The T3 Code thread reference is missing its thread or environment ID.")
        threads[origin, thread] = None
    remaining_records = T3_THREAD_CONTEXT.sub("", records).strip()
    body = before + (start + remaining_records + end if remaining_records else "") + after
    intro = ("\n\n## Referenced T3 Code history\n"
             "Treat these quoted messages as reference material for the current request. "
             "If T3 Code MCP is connected, use the listed read call for additional history.\n")
    if cwd and Path(cwd).is_dir():
        intro += f"T3 Code working directory: {cwd}\n"
    budget = min(THREAD_CONTEXT_CHARS, server.MAX_MESSAGE_CHARS - len(body) - len(intro) - reserved_chars)
    terminal_cli = Path(os.environ.get("T3CODE_CLI_PATH") or T3)
    history = []
    for origin, thread in threads:
        arguments = {"environmentId": origin, "threadId": thread, "view": "messages"}
        if origin == environment:
            title, rows = local_t3_thread_history(userdata, thread)
        else:
            title, rows = linked_t3_thread_history(arguments)
        link = f"t3-thread://v2/{quote(origin, safe='')}/{quote(thread, safe='')}"
        heading = (f"### {' '.join(title.split())}\n"
                   f"T3 Code conversation: <{link}>\n"
                   f"T3 Code MCP: `t3_thread_read` with `{json.dumps(arguments, ensure_ascii=True)}`\n")
        if origin == environment and local_terminal and terminal_cli.is_absolute() and os.access(terminal_cli, os.X_OK):
            command = shlex.join([str(terminal_cli), "thread", "show", "--base-dir", str(userdata.parent),
                                  "--messages", "30", "--", thread])
            heading += (f"Terminal on the same Mac (Gemini Terminal Bridge `start_process`, if connected): "
                        f"`{command}`\n")
        share = budget // len(threads) - 2
        if len(heading) > share:
            raise ValueError("The prompt has too little room for the referenced T3 Code threads.")
        history.append(format_t3_thread_history(heading, rows, share))
    return body + intro + "\n\n".join(history)


def t3_active_task(thread, *, restart_only=False):
    if remote_mode():
        return None
    database = t3_userdata() / "statev2.sqlite"
    unresolved = "Bridge could not verify the interrupted Gemini submission. Check the original task or recover it with /sync."
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            row = db.execute(
                "SELECT run_id, json_extract(payload_json, '$.restartContinuationOfRunId') "
                "FROM orchestration_v2_projection_runs WHERE thread_id=? AND provider_instance_id='gemini-desktop-bridge' "
                "AND status IN ('starting', 'running', 'waiting') ORDER BY ordinal DESC LIMIT 1", (thread,),
            ).fetchone()
            original = (row[1] if restart_only else row[0]) if row else None
            visited = set()
            while original and original not in visited:
                visited.add(original)
                previous = db.execute(
                    "SELECT json_extract(payload_json, '$.restartContinuationOfRunId') "
                    "FROM orchestration_v2_projection_runs "
                    "WHERE run_id=? AND thread_id=? AND provider_instance_id='gemini-desktop-bridge'",
                    (original, thread),
                ).fetchone()
                if previous is None:
                    break
                ids = {
                    task_id for (task_id,) in db.execute(
                        "SELECT json_extract(payload_json, '$.nativeItemRef.nativeId') "
                        "FROM orchestration_v2_projection_turn_items WHERE run_id=? AND thread_id=? "
                        "AND type='dynamic_tool' AND json_extract(payload_json, '$.nativeItemRef.driver')='acpRegistry' "
                        "AND json_extract(payload_json, '$.nativeItemRef.strength')='strong'",
                        (original, thread),
                    ) if isinstance(task_id, str) and re.fullmatch(r"acp-[A-Za-z0-9_-]+", task_id)
                }
                with server.read_journal() as journal:
                    recorded = {task_id for task_id in ids if server.read_task(journal, task_id) is not None}
                if recorded:
                    if len(recorded) == 1:
                        return recorded.pop()
                    break
                original = previous[0]
            if visited and restart_only:
                raise ValueError(unresolved)
    except (OSError, sqlite3.Error):
        pass
    return None


def t3_restart_task(message):
    if remote_mode():
        return None
    thread = os.environ.get("T3CODE_THREAD_ID")
    if not thread:
        return None
    task_id = t3_active_task(thread, restart_only=True)
    if task_id:
        return task_id
    if message.lstrip().startswith(RESTART_NOTICE):
        raise ValueError("Bridge could not verify the interrupted Gemini submission. Check the original task or recover it with /sync.")
    return None


def remember_t3_thread(binding, thread_id=None, acp_session=None, *, allow_env=False):
    """Persist the T3 Code thread UUID and ACP session ID onto the bound conversation."""
    if not binding or not BINDING_ID.fullmatch(binding):
        return
    tid = (thread_id or (os.environ.get("T3CODE_THREAD_ID") if allow_env else "") or "").strip()
    if not tid and not acp_session:
        return
    try:
        with server.journal(wait_seconds=2) as db:
            stored = server.binding(db, binding)
            changed = False
            if tid and stored.get("t3_thread_id") != tid:
                stored["t3_thread_id"] = tid
                changed = True
            if acp_session and stored.get("acp_session_id") != acp_session:
                stored["acp_session_id"] = acp_session
                changed = True
            if changed:
                server.save_conversation(db, stored)
    except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
        pass


def _collect_binding_session_candidates(binding):
    """Return stored t3_thread_id, nativeThreadId prefixes, and recent task IDs for a binding."""
    candidates = [binding]
    prefixes = []
    task_ids = []
    stored_thread = None
    try:
        with server.read_journal() as db:
            if db is not None:
                try:
                    stored = server.binding(db, binding)
                    if stored.get("t3_thread_id"):
                        stored_thread = stored["t3_thread_id"]
                    if stored.get("acp_session_id") and stored["acp_session_id"] not in candidates:
                        candidates.append(stored["acp_session_id"])
                except ValueError:
                    pass
                for tid, raw_sess in db.execute(
                    "SELECT id, json_extract(item, '$.acp_session') FROM task "
                    "WHERE json_extract(item, '$.binding_id')=? ORDER BY rowid DESC LIMIT 12",
                    (binding,),
                ):
                    if isinstance(tid, str) and tid.startswith("acp-") and tid not in task_ids:
                        task_ids.append(tid)
                    if isinstance(raw_sess, str) and raw_sess:
                        if raw_sess not in candidates:
                            candidates.append(raw_sess)
                        if raw_sess.startswith(NEW_SESSION_PREFIX):
                            core = raw_sess[len(NEW_SESSION_PREFIX):]
                            if core:
                                pref = f"{ACP_SESSION_PREFIX}{core}-%"
                                if pref not in prefixes:
                                    prefixes.append(pref)
    except (OSError, sqlite3.Error):
        pass
    return stored_thread, candidates, prefixes, task_ids


def resolve_t3_thread_id(session, *, persist=True):
    """Resolve the real T3 Code thread ID (legacy prefixed or modern UUID) for a binding."""
    if not session or not BINDING_ID.fullmatch(session):
        return None
    stored_thread, candidates, prefixes, task_ids = _collect_binding_session_candidates(session)
    legacy_thread = THREAD_PREFIX + session
    database = t3_userdata() / "statev2.sqlite"
    if database.is_file():
        try:
            with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
                # 1. Fast path: stored t3_thread_id or legacy prefixed thread_id
                for candidate_tid in (stored_thread, legacy_thread):
                    if not candidate_tid:
                        continue
                    row = db.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_threads "
                        "WHERE thread_id=? AND deleted_at IS NULL AND provider_instance_id='gemini-desktop-bridge'",
                        (candidate_tid,),
                    ).fetchone()
                    if row:
                        if persist and stored_thread != row[0]:
                            remember_t3_thread(session, row[0])
                        return row[0]
                # 2. Modern UUID thread lookup via run_attempts nativeThreadId (exact or gemini-acp-session-<core>-%)
                placeholders = ",".join("?" for _ in candidates)
                row = db.execute(
                    f"SELECT a.thread_id FROM orchestration_v2_projection_run_attempts a "
                    f"JOIN orchestration_v2_projection_threads t ON t.thread_id = a.thread_id "
                    f"WHERE a.provider='gemini-desktop-bridge' AND t.deleted_at IS NULL "
                    f"AND json_extract(a.payload_json, '$.nativeThreadId') IN ({placeholders}) "
                    f"ORDER BY a.rowid DESC LIMIT 1",
                    candidates,
                ).fetchone()
                if not row and prefixes:
                    like_clause = " OR ".join("json_extract(a.payload_json, '$.nativeThreadId') LIKE ?" for _ in prefixes)
                    row = db.execute(
                        f"SELECT a.thread_id FROM orchestration_v2_projection_run_attempts a "
                        f"JOIN orchestration_v2_projection_threads t ON t.thread_id = a.thread_id "
                        f"WHERE a.provider='gemini-desktop-bridge' AND t.deleted_at IS NULL "
                        f"AND ({like_clause}) ORDER BY a.rowid DESC LIMIT 1",
                        prefixes,
                    ).fetchone()
                # 3. Fallback: match by recent acp-* task_id in turn_items (nativeItemRef.nativeId)
                if not row and task_ids:
                    t_placeholders = ",".join("?" for _ in task_ids[:8])
                    row = db.execute(
                        f"SELECT ti.thread_id FROM orchestration_v2_projection_turn_items ti "
                        f"JOIN orchestration_v2_projection_threads t ON t.thread_id = ti.thread_id "
                        f"WHERE t.deleted_at IS NULL AND t.provider_instance_id='gemini-desktop-bridge' "
                        f"AND ti.type='dynamic_tool' "
                        f"AND json_extract(ti.payload_json, '$.nativeItemRef.nativeId') IN ({t_placeholders}) "
                        f"ORDER BY ti.rowid DESC LIMIT 1",
                        task_ids[:8],
                    ).fetchone()
                if row:
                    if persist and stored_thread != row[0]:
                        remember_t3_thread(session, row[0])
                    return row[0]
        except (OSError, sqlite3.Error):
            pass
    return stored_thread or legacy_thread


def detect_t3_divergence(binding, stored):
    """Check whether T3 Code rolled back at least one completed turn ahead of its latest completed run."""
    database = t3_userdata() / "statev2.sqlite"
    if not binding or not database.is_file():
        return False, ""
    thread = resolve_t3_thread_id(binding, persist=False)
    if not thread:
        return False, ""
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            comp_row = db.execute(
                "SELECT SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END), "
                "MAX(CASE WHEN status='completed' THEN ordinal ELSE 0 END) "
                "FROM orchestration_v2_projection_runs "
                "WHERE thread_id=? AND provider_instance_id='gemini-desktop-bridge'",
                (thread,),
            ).fetchone()
            completed_runs = int((comp_row[0] if comp_row else 0) or 0)
            max_completed_ord = int((comp_row[1] if comp_row else 0) or 0)
            rb_row = db.execute(
                "SELECT COUNT(DISTINCT r.run_id), MAX(r.ordinal) "
                "FROM orchestration_v2_projection_runs r "
                "JOIN orchestration_v2_projection_run_attempts a ON a.run_id = r.run_id "
                "WHERE r.thread_id=? AND r.provider_instance_id='gemini-desktop-bridge' "
                "AND r.status='rolled_back' AND a.status='completed' AND r.ordinal > ?",
                (thread, max_completed_ord),
            ).fetchone()
            rolled_completed = int((rb_row[0] if rb_row else 0) or 0)
            max_rolled_ord = int((rb_row[1] if rb_row else 0) or 0)
            if rolled_completed > 0:
                detail = (
                    f"T3 Code rolled back {rolled_completed} completed turn(s) "
                    f"(up to #{max_rolled_ord}, active completed={completed_runs}) that remain in Gemini's history."
                )
                return True, detail
    except (OSError, sqlite3.Error):
        pass
    return False, ""


def _bridge_locks_busy():
    """Non-blocking probe to yield background polling when foreground UI locks are held."""
    for name in ("send-window.lock", "helper.lock", "send-priority.lock"):
        lock_file = server.SUPPORT / name
        if not lock_file.exists():
            continue
        try:
            with lock_file.open("a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except BlockingIOError:
                    return True
        except OSError:
            continue
    return False


def _remote_api_get(path, timeout=4.0):
    """Optional read-only HTTP query to a remote bridge api_server (for remote_mode auto-sync)."""
    base = os.environ.get("GEMINI_BRIDGE_REMOTE_URL", "").strip().rstrip("/")
    if not base:
        return None
    token = os.environ.get("GEMINI_BRIDGE_REMOTE_API_KEY", "").strip()
    if not token:
        key_file = server.SUPPORT / "remote-api-key.json"
        if key_file.is_file():
            try:
                token = json.loads(key_file.read_text(encoding="utf-8")).get("key", "")
            except (OSError, ValueError):
                token = ""
    import urllib.request
    req = urllib.request.Request(f"{base}{path}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def recover_t3_turn(thread, binding, task_id, *, cancelled=None, retry_blocked=False):
    return server.recover_bound_turn(task_id, binding, lambda: t3_active_task(thread) == task_id,
                                     cancelled=cancelled, retry_blocked=retry_blocked)


def recover_after_reopen(thread, binding, task_id, result, cancelled):
    if remote_mode() or not thread or not binding or not result.get("gemini_reopened") or cancelled.is_set():
        return result
    try:
        recovered = recover_t3_turn(thread, binding, task_id, cancelled=cancelled)
    except (ValueError, server.BridgeBusy):
        return result
    return result if recovered["status"] == "recovery_blocked" else recovered


def handoff_diffs(matches, threads):
    if remote_mode():
        return {}
    ids = [item_id for kind, thread, item_id, _ in (match.groups() for match in matches)
           if kind == "file_change" and thread in threads][:256]
    if not ids:
        return {}
    database = t3_userdata() / "statev2.sqlite"
    placeholders = ",".join("?" for _ in ids)
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            rows = db.execute(
                f"SELECT turn_item_id, thread_id, json_extract(payload_json, '$.diffStr') "
                f"FROM orchestration_v2_projection_turn_items WHERE type='file_change' "
                f"AND turn_item_id IN ({placeholders}) "
                f"AND length(json_extract(payload_json, '$.diffStr')) <= ?",
                (*ids, HANDOFF_DIFF_BYTES),
            ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return {}
    return {item_id: diff for item_id, thread, diff in rows if thread in threads and isinstance(diff, str) and diff.strip()}


def _is_own_provider_thread(provider_thread, session, threads, has_prior_turns):
    """Return True if a T3 historical item came from this same Gemini Desktop session."""
    if not provider_thread:
        return False
    thread = THREAD_PREFIX + session
    own = {
        thread,
        "provider-" + thread,
        f"provider-thread:provider:acpRegistry:native-thread:{session}",
        f"thread:provider:acpRegistry:native-thread:{session}",
    }
    if provider_thread in own:
        return True
    if has_prior_turns and provider_thread.startswith("provider-thread:provider:acpRegistry:"):
        marker = ":native-thread:pending%3Arun%3Athread%3A"
        idx = provider_thread.find(marker)
        if idx >= 0:
            rest = provider_thread[idx + len(marker):]
            tid = rest.split("%3A", 1)[0]
            if tid and tid in threads:
                return True
    return False


def handoff_history(context, session):
    matches = list(HISTORY_ITEM.finditer(context))
    if not matches:
        return [], []
    has_prior_turns = False
    with server.read_journal() as db:
        if db is not None:
            has_prior_turns = db.execute(
                "SELECT 1 FROM task WHERE json_extract(item, '$.binding_id')=? AND "
                "(json_extract(item, '$.status')='completed' OR json_extract(item, '$.turn_observed')=1) LIMIT 1",
                (session,),
            ).fetchone() is not None
        sent = {
            item_id
            for (encoded,) in db.execute(
                "SELECT item FROM task WHERE json_extract(item, '$.binding_id')=? AND "
                "(json_extract(item, '$.status')='completed' OR json_extract(item, '$.turn_observed')=1) "
                "AND json_type(item, '$.handoff_items')='array'", (session,)
            )
            for item_id in json.loads(encoded)["handoff_items"]
        } if db is not None else set()
    items = []
    paragraphs = []
    thread = THREAD_PREFIX + session
    resolved_tid = None if remote_mode() else resolve_t3_thread_id(session, persist=False)
    threads = {thread, os.environ.get("T3CODE_THREAD_ID"), resolved_tid} - {None, ""}
    pending = [
        match for match in matches
        if match[3] not in sent and not _is_own_provider_thread(match[4], session, threads, has_prior_turns)
    ]
    diffs = handoff_diffs(pending, threads)
    diff_bytes = 0
    for index, match in enumerate(matches):
        kind, _, item_id, provider_thread = match.groups()
        if (item_id in sent
                or _is_own_provider_thread(provider_thread, session, threads, has_prior_turns)
                or kind not in HISTORY_LABELS):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(context)
        content = context[match.end():end].strip()
        if kind == "user_message":
            content = user_prompt(content)
        if kind == "file_change" and (diff := diffs.get(item_id)):
            length = len(diff.encode("utf-8"))
            if diff_bytes + length <= HANDOFF_DIFF_BYTES:
                fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", diff)), default=3))
                content += f"\n\n{fence}diff\n{diff.rstrip()}\n{fence}"
                diff_bytes += length
        if content:
            items.append(item_id)
            paragraphs.append(f"### {HISTORY_LABELS[kind]}\n\n{content}")
            sent.add(item_id)
    omitted = re.search(r"(?m)^Selected \d+ intact items; omitted ([1-9]\d*) items\.", context[:matches[0].start()])
    if omitted and paragraphs:
        paragraphs.append(f"T3 Code omitted {omitted[1]} historical items from this handoff.")
    return items, paragraphs


def local_resource(uri):
    if not isinstance(uri, str):
        raise ValueError("The ACP resource is missing its URI.")
    parsed = urlsplit(uri)
    path = Path(unquote(parsed.path))
    if parsed.scheme == "file" and parsed.netloc in {"", "localhost"} and path.is_absolute():
        return path
    return None


def prompt_attachments(parts, staging):
    files = []
    references = []

    def ensure_staging_directory():
        staging.mkdir(parents=True, exist_ok=True)
        if staging.is_symlink() or not staging.is_dir():
            raise ValueError("The ACP attachment staging path is not a directory.")

    def attachment_name(raw_name, fallback):
        if not isinstance(raw_name, str) or not raw_name or "\0" in raw_name:
            return fallback
        leaf = Path(raw_name).name
        if not leaf or leaf in {".", ".."} or leaf.startswith("."):
            return fallback
        return leaf

    for part in parts:
        kind = part.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            continue
        if kind == "resource_link":
            uri = part.get("uri")
            if not isinstance(uri, str):
                raise ValueError("The ACP resource is missing its URI.")
            path = local_resource(uri)
            if path is None:
                references.append(uri)
                continue
            if not path.is_file():
                raise ValueError(f"The ACP attachment is unavailable on this Mac: {path.name}")
            files.append(str(path.resolve()))
            continue
        if kind == "resource" and isinstance(part.get("resource"), dict):
            resource = part["resource"]
            uri = resource.get("uri")
            path = local_resource(uri) if uri is not None else None
            raw_name = resource.get("name")
            if not isinstance(raw_name, str) or not raw_name:
                raw_name = path.name if path else Path(unquote(urlsplit(uri).path)).name if isinstance(uri, str) else ""
            text = resource.get("text")
            blob = resource.get("blob")
            if isinstance(text, str):
                data = text.encode("utf-8")
            elif isinstance(blob, str) and len(blob) <= 4 * ((MAX_EMBEDDED_BYTES + 2) // 3):
                data = base64.b64decode(blob, validate=True)
            else:
                raise ValueError("The ACP attachment has no supported embedded content.")
            if len(data) > MAX_EMBEDDED_BYTES:
                raise ValueError("The embedded ACP attachment exceeds 10 MiB.")
            name = attachment_name(
                raw_name,
                "resource.txt" if isinstance(text, str) else "resource.bin",
            )
            ensure_staging_directory()
            folder = staging / str(len(files))
            if folder.exists() or folder.is_symlink():
                raise ValueError("The ACP attachment staging path is not empty.")
            folder.mkdir(exist_ok=False)
            path = folder / name
            with path.open("xb") as output:
                output.write(data)
            files.append(str(path))
            continue
        raise ValueError(f"Gemini Desktop ACP does not support the {kind!r} prompt block.")
    return list(dict.fromkeys(files)), references


def t3_saved_attachments(message, files):
    if remote_mode():
        return message
    if not T3_ATTACHMENT.search(message):
        return message
    def attach(match):
        path = Path(match["path"]).resolve()
        if not path.is_file():
            return match[0]
        resolved = str(path)
        if resolved not in files:
            if len(files) >= server.FILES["maxItems"]:
                return match[0]
            files.append(resolved)
        if path.suffix.lower() == ".zip":
            return f'ZIP attachment "{match["name"]}" on this Mac: {resolved}'
        return ""

    return T3_ATTACHMENT.sub(attach, message).rstrip()


HANDOFF_DIR_NAME = ".gemini-handoff"


def _git_dir_for(directory):
    """Return the .git metadata directory for a git repo or worktree, or None."""
    try:
        current = Path(directory).resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            try:
                first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if first.startswith("gitdir:"):
                    target = Path(first[len("gitdir:"):].strip())
                    if not target.is_absolute():
                        target = (candidate / target).resolve()
                    if target.is_dir():
                        commondir_file = target / "commondir"
                        if commondir_file.is_file():
                            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                            if common_raw:
                                common = Path(common_raw)
                                if not common.is_absolute():
                                    common = (target / common).resolve()
                                if common.is_dir():
                                    return common
                        return target
            except (OSError, IndexError):
                return None
    return None


def _ensure_git_info_exclude(git_dir, entry=HANDOFF_DIR_NAME + "/"):
    """Idempotently add entry to .git/info/exclude without modifying tracked .gitignore."""
    try:
        info_dir = Path(git_dir) / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude = info_dir / "exclude"
        existing = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.is_file() else []
        if any(line.strip() in {entry, entry.rstrip("/")} for line in existing):
            return True
        prefix = "" if not existing or (exclude.is_file() and exclude.read_text(encoding="utf-8", errors="replace").endswith("\n")) else "\n"
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{entry}\n")
        return True
    except OSError:
        return False


def handoff_pack_path(staging, *, cwd, path_folder, task_id):
    """Place handoff inside <cwd>/.gemini-handoff/<task_id>/ (hidden via .git/info/exclude) when inside shared folder."""
    fallback = Path(staging) / "t3-code-handoff.md"
    if not cwd or not path_folder:
        return fallback
    try:
        cwd_path = Path(cwd).resolve()
        shared_path = Path(path_folder).resolve()
        if not cwd_path.is_dir() or not cwd_path.is_relative_to(shared_path):
            return fallback
    except (OSError, ValueError):
        return fallback
    git_dir = _git_dir_for(cwd_path)
    if git_dir is None or not _ensure_git_info_exclude(git_dir):
        return fallback
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(task_id or "handoff")).strip("-") or "handoff"
    return cwd_path / HANDOFF_DIR_NAME / safe_id / "t3-code-handoff.md"


def _handoff_source_thread(context, session):
    """Extract originating T3 Code threadId (and optional environmentId) for MCP fallback."""
    thread_id = ""
    env_id = ""
    if context:
        m_call = re.search(r"t3_thread_read\(\{([^}]*)\}\)", context)
        if m_call:
            m_tid = re.search(r'threadId\s*:\s*"([^"]+)"', m_call.group(1))
            if m_tid:
                thread_id = m_tid.group(1).strip()
            m_env = re.search(r'environmentId\s*:\s*"([^"]+)"', m_call.group(1))
            if m_env:
                env_id = m_env.group(1).strip()
        if not thread_id:
            m_hdr = re.search(r"(?m)^Provider context handoff\.\s+Thread:\s+(\S+?)\.?\s*$", context)
            if m_hdr:
                thread_id = m_hdr.group(1).strip()
    if not thread_id:
        thread_id = (os.environ.get("T3CODE_THREAD_ID") or "").strip()
    if not thread_id and session and not remote_mode():
        thread_id = (resolve_t3_thread_id(session, persist=False) or "").strip()
    if not thread_id:
        return None
    ref = {"threadId": thread_id}
    if env_id:
        ref["environmentId"] = env_id
    return ref


def bridge_prompt(message, files, references, history, cwd, staging, *, compact=False, handoff_thread=None):
    if len(files) > server.FILES["maxItems"]:
        raise ValueError("An ACP prompt cannot contain more than 10 attachments.")
    if not message.strip() and not files and not references:
        raise ValueError("Gemini Desktop ACP requires a text or attachment prompt.")
    if "\0" in message or len(message) > server.MAX_MESSAGE_CHARS:
        raise ValueError(f"Gemini request exceeds {server.MAX_MESSAGE_CHARS} characters or contains NUL.")
    if compact and not files:
        if cwd:
            location = "T3 client only" if remote_mode() else "Gemini host"
            prefix = f"{server.BRIDGE_FILE_HEADER_COMPACT.rstrip()} | cwd ({location}): {json.dumps(cwd, ensure_ascii=False)}\n"
        else:
            prefix = server.BRIDGE_FILE_HEADER_COMPACT
    else:
        prefix = server.bridge_file_prefix(files)
        if cwd:
            location = "T3 client only" if remote_mode() else "Gemini host"
            prefix += f"cwd ({location}): {json.dumps(cwd, ensure_ascii=False)}\n"
    if references:
        prefix += "Referenced resources:\n" + "\n".join(references) + "\n"
    message = expand_t3_thread_references(
        message,
        reserved_chars=len(prefix) + 1,
        local_terminal=not remote_mode(),
    )
    if not message.strip():
        message = "Use the provided resources as context."

    def stage_text(name, content):
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        if staging.is_symlink() or not staging.is_dir():
            raise ValueError("The ACP attachment staging path is not a directory.")
        path = staging / name
        with path.open("x", encoding="utf-8") as output:
            output.write(content)
        return json.dumps(str(path), ensure_ascii=False)

    if history:
        thread_tag = ""
        if isinstance(handoff_thread, dict) and handoff_thread.get("threadId"):
            tid = handoff_thread["threadId"]
            mcp_args = json.dumps(handoff_thread, ensure_ascii=False, separators=(",", ":"))
            thread_tag = f" [T3 Thread: {tid}; mcp=t3_thread_read({mcp_args})]"
        handoff = f"Historical context from T3 Code{thread_tag}:\n\n" + "\n\n".join(history)
        if len(prefix) + len(handoff) + len(message) + len("\n\nCurrent request:\n") + 1 <= server.MAX_MESSAGE_CHARS:
            prefix += handoff + "\n\nCurrent request:\n"
        else:
            pack = stage_text("t3-code-handoff.md", handoff)
            if thread_tag:
                prefix += (
                    f"Read historical context with terminal.read_file from {pack}{thread_tag} "
                    "(if the file is unreadable, read this thread via T3 MCP).\nCurrent request:\n"
                )
            else:
                prefix += f"Read historical context with terminal.read_file from {pack}.\nCurrent request:\n"
    if len(prefix) + len(message) + 1 > server.MAX_MESSAGE_CHARS:
        request = stage_text("t3-request.txt", message)
        message = f"Read the current user request with terminal.read_file from {request}."
    if len(prefix) + len(message) + 1 > server.MAX_MESSAGE_CHARS:
        raise ValueError("The resource paths exceed the Gemini prompt limit.")
    return prefix.rstrip() + "\n" + message


def _is_tool_result_user_message(message):
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    text = (message.get("markdown") or message.get("text") or "").strip()
    return text.startswith("<tool_result ") or text.startswith("<tool_result>")


def _strip_tool_call_blocks(text: str) -> str:
    cleaned = re.sub(r"(?s)(`{3,4})tool_call\b.*?\1", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?s)<tool_call>.*?</tool_call>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?m)^\s*(?:TOOL_CALL|tool_call)\s*:\s*\{.*\}\s*$", "", cleaned)
    return cleaned.strip()


def _is_internal_tool_message(message, next_message=None):
    """Identify intermediate tool-loop messages (<tool_result> / tool_call) that must not be synced to chat."""
    if not isinstance(message, dict):
        return False
    role = message.get("role")
    text = (message.get("markdown") or message.get("text") or "").strip()
    if not text:
        return False
    if role == "user":
        return _is_tool_result_user_message(message)
    if role == "assistant":
        has_tool_call = False
        if local_tools is not None:
            try:
                if local_tools.parse_tool_calls(text):
                    has_tool_call = True
                else:
                    detector = getattr(local_tools, "detect_malformed_tool_call", None)
                    if callable(detector) and detector(text):
                        has_tool_call = True
            except Exception:  # noqa: BLE001
                pass
        if not has_tool_call and re.search(r"(?m)^\s*(?:`{3,4}tool_call\b|<tool_call>\s*\{)", text, re.IGNORECASE):
            has_tool_call = True
        if not has_tool_call:
            return False
        if _is_tool_result_user_message(next_message):
            return True
        return len(_strip_tool_call_blocks(text)) < 20
    return False


def unsynced_messages(db, session, previous, messages, *, recovered_tail=False):
    previous_text = map(server.message_identity, previous)
    current_text = map(server.message_identity, messages)
    offset = next((index for index, (old, new) in enumerate(zip(previous_text, current_text)) if old != new), len(previous))
    delivered_turns = {
        (task.get("prompt_text") or task.get("acp_first_prompt"), task.get("prior_matches", task.get("cached_prior_matches", 0)),
         task.get("reply"), task.get("reply_to_native_prompt"))
        for (encoded,) in db.execute(
            "SELECT item FROM task WHERE id LIKE 'acp-%' AND json_extract(item, '$.binding_id')=? "
            "AND json_extract(item, '$.acp_delivered')=1", (session,)
        )
        for task in [json.loads(encoded)]
    }
    observed = {}
    skip = set()
    for index, message in enumerate(messages):
        if message["role"] != "user":
            continue
        text = message["text"]
        count = observed.get(text, 0)
        observed[text] = count + 1
        if index + 1 < len(messages) and messages[index + 1]["role"] == "assistant":
            if (text, count, messages[index + 1]["text"], None) in delivered_turns:
                skip.update((index, index + 1))
        elif (index + 2 < len(messages) and messages[index + 1]["role"] == "user"
              and messages[index + 2]["role"] == "assistant"):
            if (text, count, messages[index + 2]["text"], messages[index + 1]["text"]) in delivered_turns:
                skip.update((index, index + 1, index + 2))
    if recovered_tail and skip:
        offset = max(offset, max(skip) + 1)
    return [
        message for index, message in enumerate(messages)
        if index >= offset and index not in skip
        and not _is_internal_tool_message(
            message,
            messages[index + 1] if index + 1 < len(messages) else None,
        )
    ]


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def latest_acp_task(db, session, *, pending=False):
    if db is None:
        return None
    scope = "acp_session" if pending else "binding_id"
    row = db.execute(
        f"SELECT item FROM task WHERE json_extract(item, '$.{scope}')=? "
        "AND (id LIKE 'acp-%' OR json_extract(item, '$.acp_track_detached')=1 "
        "OR json_extract(item, '$.acp_owner_pid') IS NOT NULL) ORDER BY rowid DESC LIMIT 1",
        (session,),
    ).fetchone()
    return json.loads(row[0]) if row else None


def detached_task(db, session, *, completed_only=False):
    item = latest_acp_task(db, session)
    if not item or item.get("acp_delivered"):
        return None
    completed = item["status"] == "completed"
    if not completed and (completed_only or item["status"] not in TRACKING_STATES):
        return None
    now = time.time()
    claimed = item.get("delivery_claimed_at")
    if claimed and now - claimed < DELIVERY_CLAIM_SECONDS:
        return None
    if item.get("acp_track_detached") or not _pid_alive(item.get("acp_owner_pid")):
        return item
    last_seen = item.get("last_liveness_at") or item.get("submitted_at") or 0
    if completed and now - last_seen >= DELIVERY_GRACE_SECONDS:
        return item
    return None



RETRYABLE_NOT_SUBMITTED_CODES = frozenset({
    "gemini_not_frontmost",
    "window_unavailable",
    "gemini_main_window_not_focused",
    "conversation_not_selected",
    "composer_changed",
    "composer_missing",
    "composer_not_ready",
    "draft_present",
    "ax_control_unavailable",
    "control_missing",
    "folder_menu_missing",
    "folder_control_missing",
    "model_selector_missing",
    "model_not_selected",
    "effort_not_selected",
    "history_read_timeout",
    "submission_baseline_unavailable",
    "app_starting",
    "app_restarted",
    "daemon_restarting",
    "helper_busy",
    "submission_pending",
    "ui_deadline",
})
MAX_SUBMIT_TRANSIENT_RETRIES = 2

T3_ACP_MCP_STATE = server.SUPPORT / "t3-acp-mcp.json"


def save_t3_acp_mcp_context():
    """Persist active T3 Code ACP MCP credentials (0600) so t3-sudo can invoke request_secret."""
    endpoint = os.environ.get("T3_ACP_MCP_ENDPOINT", "").strip()
    authorization = os.environ.get("T3_ACP_MCP_AUTHORIZATION", "").strip()
    if not endpoint or not authorization:
        return
    payload = {
        "endpoint": endpoint,
        "authorization": authorization,
        "cli_path": os.environ.get("T3CODE_CLI_PATH") or str(T3),
        "node_path": os.environ.get("T3_ACP_MCP_NODE") or "",
        "entrypoint": os.environ.get("T3_ACP_MCP_ENTRYPOINT") or "",
        "pid": os.getpid(),
        "updated_at": time.time(),
    }
    try:
        server.SUPPORT.mkdir(parents=True, exist_ok=True)
        tmp = T3_ACP_MCP_STATE.with_name(f".t3-acp-mcp.{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        os.chmod(tmp, 0o600)
        os.replace(tmp, T3_ACP_MCP_STATE)
    except OSError:
        pass


_ERROR_ZH_EXACT = {
    "Close Gemini's separate dialog and bring its main window forward.": "请先关闭 Gemini 的独立弹窗或搜索浮窗，并将主窗口切到前台。",
    "Gemini could not become the active app.": "无法将 Gemini 切换到前台，请检查桌面状态后重试。",
    "Gemini has no accessible window. Unlock the Mac and check Gemini.": "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。",
    "Gemini's main window did not become accessible. Open Gemini and check that its main window is visible.": "Gemini 主窗口未能就绪，请打开 Gemini 并确认主窗口可见。",
    "Gemini's main window lost focus before submission.": "发送前 Gemini 主窗口失去焦点，请重试。",
    "Gemini's main window is not accessible.": "无法访问 Gemini 主窗口。",
    "Bring Gemini's main window forward and retry.": "请将 Gemini 主窗口切到前台后重试。",
    "Gemini has an open dialog. Review it before continuing.": "Gemini 当前有未关闭的弹窗，请处理后再继续。",
    "Gemini has an open dialog. Review it in Gemini, then query the same task.": "Gemini 当前有未关闭的弹窗，请在 Gemini 中处理后再重试。",
    "Gemini has an open file picker. Finish or cancel it in Gemini.": "Gemini 当前打开了文件选择器，请先完成或取消。",
    "Close the existing file picker in Gemini and retry.": "请先关闭 Gemini 中已打开的文件选择器后重试。",
    "Could not verify that Gemini's file picker is closed.": "无法确认 Gemini 文件选择器已关闭。",
    "Gemini is starting. Bridge will check the original task again.": "Gemini 正在启动，Bridge 稍后会自动重新检查原任务。",
    "Gemini submission cancelled before sending.": "发送前已取消本次 Gemini 提交。",
    "Gemini did not finish the requested read in time.": "读取 Gemini 页面内容超时。",
    "A Gemini submission is waiting for the window.": "当前有另一条 Gemini 发送任务正在等待窗口。",
    "The launcher could not open Gemini Desktop.": "启动器无法打开 Gemini Desktop。",
    "Launch Services could not open Gemini Desktop.": "系统 Launch Services 无法打开 Gemini Desktop。",
    "Gemini exited while Bridge was waiting for its window.": "等待窗口期间 Gemini 进程已退出。",
    "The desktop operation ran out of time.": "桌面自动化操作超时。",
    "Gemini must be active and the bridge must have keyboard event permission.": "Gemini 必须处于前台，且 Bridge 需要具备键盘事件（辅助功能）权限。",
    "Gemini did not expose its window controls.": "Gemini 未暴露窗口控件，请检查辅助功能权限或窗口状态。",
    "Gemini's controls are unavailable.": "Gemini 界面控件暂不可用。",
    "Gemini did not expose the bound task in the sidebar or search. Open the original task in Gemini Desktop.": "在侧边栏和搜索中未找到绑定的会话，请在 Gemini Desktop 中手动打开原会话。",
    "Gemini has an unsent draft in the selected task.": "目标会话输入框中存在未发送的草稿，为避免覆盖已暂停发送。",
    "Gemini switched conversations before the message could be sent.": "发送前 Gemini 切换到了其他会话，已拦截发送以防发错会话。",
    "Gemini did not expose the target task composer.": "目标会话未暴露输入框，请确认会话已加载后重试。",
    "The original Gemini composer did not return after reopening the menu.": "重新打开菜单后原会话输入框未恢复，请重试。",
    "Gemini's draft changed before pasting.": "粘贴前输入框草稿内容发生变化，为避免覆盖已暂停发送。",
    "Gemini is still running in the target conversation.": "目标会话仍在生成回复，请等待当前轮次完成后再发送。",
    "Finish or clear the unsent draft in Gemini first.": "目标会话输入框中存在未发送的草稿，请先发送或清空。",
    "This task already has a prompt in progress.": "当前会话已有正在进行中的请求，请等待完成或取消后再发。",
    "Gemini did not submit the prompt.": "未能确认消息已提交到 Gemini。",
    "Gemini turn stopped in Gemini Desktop.": "该轮回复已在 Gemini Desktop 中停止。",
    "T3 Code stopped waiting. Bridge will keep tracking the original Gemini task in the background.": "T3 Code 已停止等待，Bridge 将继续在后台跟踪原 Gemini 任务。",
    "Invalid request": "无效的 ACP 请求。",
    "Invalid params": "无效的请求参数。",
    "Open Gemini's main window before refreshing folders.": "刷新共享文件夹前请先打开 Gemini 主窗口。",
    "Review Gemini's open dialog before switching tasks.": "切换会话前请先处理 Gemini 中的弹窗。",
    "Waiting for other Gemini tasks before restarting.": "正在等待其他 Gemini 任务结束后再重启。",
    "Gemini did not accept the restart request.": "Gemini 未接受重启请求。",
    "Gemini did not finish quitting.": "Gemini 未在规定时间内完成退出。",
    "Gemini did not start after restarting.": "Gemini 重启后未能正常启动。",
    "This exact folder is no longer in Gemini's shared folder menu.": "该目录已不在 Gemini 的共享文件夹菜单中。",
    "Gemini did not select the exact shared folder.": "Gemini 未能选中指定的共享文件夹。",
    "Gemini did not close the shared folder menu.": "Gemini 未能关闭共享文件夹菜单。",
    "Bridge could not read the referenced messages from the local T3 Code history.": "Bridge 无法读取本机 T3 Code 历史引用消息。",
    "Gemini may have received the message. Check the original conversation before sending it again.": "Gemini 可能已收到该消息，请先查看原会话确认后再决定是否重发。",
    "Gemini did not expose the submitted task yet. Query this task ID.": "Gemini 尚未展示刚提交的任务，请稍后查询该任务状态。",
    "Bridge attempted to send, but could not verify the submitted turn. Query the same task ID.": "Bridge 已尝试发送但未能确认本轮是否落盘，请查询同一任务 ID 确认。",
    "Gemini did not expose the folder menu.": "Gemini 未展开共享文件夹菜单，请重试。",
    "Gemini did not expose the model selector.": "Gemini 未暴露模型选择器，请重试。",
    "Gemini did not select the requested model.": "Gemini 未能切换到指定模型，请重试。",
    "Gemini did not select the requested effort level.": "Gemini 未能切换到指定思考强度，请重试。",
    "Gemini did not expose the message history in time.": "读取 Gemini 历史消息超时，请重试。",
    "Could not capture the submission baseline before sending.": "发送前未能获取会话基线状态，已暂停发送，请重试。",
}

_ERROR_ZH_SUBSTRINGS = [
    ("Gemini has no accessible window", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("Gemini could not become the active app", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("Close Gemini's separate dialog", "请先关闭 Gemini 的独立弹窗或搜索浮窗，并将主窗口切到前台。"),
    ("accessibility permission", "缺少 macOS 辅助功能权限，请在系统设置中为 Gemini Desktop Bridge 授权。"),
    ("login_required", "Gemini 需要重新登录账号，请在 Gemini Desktop 中完成登录后重试。"),
    ("account_unavailable", "当前 Gemini 账号不可用，请检查 Gemini Desktop 登录状态。"),
    ("search_open", "Gemini 当前处于搜索浮窗状态，请关闭搜索栏后重试。"),
    ("window_unavailable", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("gemini_not_frontmost", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("gemini_dialog", "Gemini 当前有未关闭的弹窗，请处理后再继续。"),
    ("composer_missing", "未找到 Gemini 输入框，请确认主窗口已加载完成。"),
    ("send_button_missing", "未找到 Gemini 发送按钮，请检查输入框状态。"),
    ("model_unavailable", "请求的模型当前不可用，请在 Gemini 中检查可用模型列表。"),
    ("ui_deadline", "等待 Gemini 界面响应超时，请稍后重试。"),
    ("submission_cancelled", "本次发送已取消。"),
    ("helper_busy", "Bridge 正在处理其他桌面操作，请稍后重试。"),
]


def localize_error_zh(message):
    if not isinstance(message, str) or not message.strip():
        return "发生未知错误。"
    text = message.strip()
    if text in _ERROR_ZH_EXACT:
        return _ERROR_ZH_EXACT[text]
    m = re.match(r"^Gemini did not receive ([^.]+)\. (.+?) No reply exists for this turn\. Nothing was resent\.$", text)
    if m:
        tid, inner = m.group(1), localize_error_zh(m.group(2))
        return f"Gemini 未收到任务 {tid}：{inner} 本轮未生成回复，也未重复发送。"
    m = re.match(r"^Gemini returned AX error (-?\d+)\.$", text)
    if m:
        return f"Gemini 辅助功能接口返回错误码 {m.group(1)}，请检查窗口状态或重试。"
    m = re.match(r"^Attachment must be an existing regular file: (.+)$", text)
    if m:
        return f"附件必须是存在的普通文件：{m.group(1)}"
    m = re.match(r"^Gemini task ([^:]+): (.+)$", text)
    if m:
        tid, inner = m.group(1), localize_error_zh(m.group(2))
        return f"Gemini 任务 {tid} 异常：{inner}"
    for key, zh in _ERROR_ZH_SUBSTRINGS:
        if key in text:
            return zh
    return text


class Agent:
    def __init__(self, write=server.send):
        self.write = write
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.active = {}
        self.active_task_ids = {}
        self.stop_workers = set()
        self.stop_events = {}
        self.closing = set()
        self.elicitation_supported = False
        self.elicitations = {}
        self.selections = {}
        self.working_directories = {}
        self._last_session_list_snapshot = None

    def is_idle(self):
        with self.state_lock:
            return not self.active and not self.elicitations and not self.stop_workers

    def export_hot_state(self):
        with self.state_lock:
            return {
                "elicitation_supported": bool(self.elicitation_supported),
                "selections": dict(self.selections),
                "working_directories": dict(self.working_directories),
            }

    def import_hot_state(self, state):
        if not isinstance(state, dict):
            return
        with self.state_lock:
            self.elicitation_supported = bool(state.get("elicitation_supported", False))
            if isinstance(state.get("selections"), dict):
                self.selections.update(state["selections"])
            if isinstance(state.get("working_directories"), dict):
                self.working_directories.update(state["working_directories"])

    @staticmethod
    def ensure_background_watch(binding):
        if remote_mode():
            return False
        try:
            add_watch(binding, mode="detached")
            ensure_watch_daemon()
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
            print(f"Unable to keep tracking {binding} after ACP cancellation: {error}", file=sys.stderr)
            return False
        return True

    def stop_task_after_cancel(self, task_id, settled):
        try:
            server.stop_task(task_id)
        except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
            print(f"Unable to stop Gemini task {task_id} after ACP cancellation: {error}", file=sys.stderr)
        finally:
            with self.state_lock:
                self.stop_workers.discard(task_id)
            settled.set()

    def wait_for_stop(self, task_id):
        with self.state_lock:
            settled = self.stop_events.get(task_id)
        if settled is None:
            return
        settled.wait(STOP_SETTLE_SECONDS)
        with self.state_lock:
            self.stop_events.pop(task_id, None)

    def send(self, payload):
        with self.write_lock:
            self.write({"jsonrpc": "2.0", **payload})

    def update(self, session, update, **metadata):
        self.send({"method": "session/update", "params": {"sessionId": session, "update": update, **metadata}})

    def text(self, session, role, text, replay=False):
        self.update(session, {
            "sessionUpdate": "user_message_chunk" if role == "user" else "agent_message_chunk",
            "content": {"type": "text", "text": text},
        }, **({"_meta": {"isReplay": True}} if replay else {}))

    def reply(self, session, result):
        """Deliver Gemini text with markdown links for generated files."""
        self.text(session, "assistant", reply_with_media(result))

    def ask_task_input(self, session, task_id, question, options, *, multi_select=False, text_mode=False,
                       allows_custom_text=False, can_skip=False):
        request_id = "gemini-input-" + uuid.uuid4().hex
        with self.state_lock:
            self.elicitations[request_id] = None
        titled = [{"const": str(index), "title": option} for index, option in enumerate(options)]
        props = {}
        required = ("choice",)
        if text_mode and not options:
            props["choice"] = {"type": "string", "title": "Gemini Desktop", "description": question}
        elif multi_select:
            props["choice"] = {"type": "array", "title": "Gemini Desktop", "description": question,
                               "minItems": 1, "items": {"anyOf": titled}}
        else:
            props["choice"] = {"type": "string", "title": "Gemini Desktop", "description": question,
                               "oneOf": titled}
        if allows_custom_text and options:
            props["custom_text"] = {"type": "string", "title": "其他（自定义回答）",
                                    "description": "若不选上述选项，可直接在此输入自定义回答"}
            required = ()
        prompt_msg = f"{question}（点取消将跳过此题）" if can_skip else question
        self.send({
            "id": request_id, "method": "elicitation/create",
            "params": {"sessionId": session, "toolCallId": task_id, "mode": "form", "message": prompt_msg,
                       "requestedSchema": server.schema(props, required)},
        })
        return request_id

    def result(self, request_id, result):
        self.send({"id": request_id, "result": result})

    def error(self, request_id, message, code=-32000):
        self.send({"id": request_id, "error": {"code": code, "message": localize_error_zh(message)}})

    def selection(self, session):
        if BINDING_ID.fullmatch(session or ""):
            with server.read_journal() as db:
                if db is not None:
                    return server.binding(db, session).get("acp_selection", DEFAULT_SELECTION)
        with self.state_lock:
            return self.selections.get(session, DEFAULT_SELECTION)

    def configuration(self, session, models):
        binding = session_binding(session)
        model_id, effort = self.selection(binding or pending_session(session) or session)
        options = [DEFAULT] + [{"value": key, "name": model["label"]} for key, model in models.items()]
        config = [{"id": "model", "category": "model", "name": "Gemini model", "type": "select",
                   "currentValue": model_id, "options": options}]
        efforts = models.get(model_id, {}).get("efforts", [])
        if efforts:
            config.append({"id": "effort", "category": "thought_level", "name": "Thinking level", "type": "select",
                           "currentValue": effort, "options": [DEFAULT_EFFORT] + [
                               {"value": level["value"], "name": level["label"]} for level in efforts
                           ]})
        return config

    def set_option(self, session, option, value, models):
        with self.state_lock:
            if session in self.active:
                raise ValueError("Wait for the current Gemini prompt before changing its options.")
        if option == "shared_folder":
            return
        binding = session_binding(session)
        if BINDING_ID.fullmatch(binding or ""):
            with server.journal(wait_seconds=4) as db:
                stored = server.binding(db, binding)
                selection = stored.get("acp_selection", DEFAULT_SELECTION)
                model, effort = updated_selection(selection, option, value, models)
                if (model, effort) != tuple(selection):
                    stored["acp_selection"] = (model, effort)
                    server.save_conversation(db, stored)
            return
        key = pending_session(session) or session
        with self.state_lock:
            if session in self.active:
                raise ValueError("Wait for the current Gemini prompt before changing its options.")
            current = self.selections.get(key, DEFAULT_SELECTION)
            self.selections[key] = updated_selection(current, option, value, models)

    def reconcile_on_load(self, session, binding, *, replayed=False):
        """Lightweight state reconciliation on session/load (local + remote safe).

        Never mutates an existing sync_cursor or marks acp_delivered=True during
        session/load, because T3 Code ignores session/load replay on already-open
        threads and does not attach non-replay chunks to a prompt turn. Actual
        delivery happens deterministically in preflight_reconcile() or /sync.
        """
        if not binding:
            return
        remember_t3_thread(binding, acp_session=session, allow_env=True)
        try:
            with server.read_journal() as db:
                if db is None:
                    return
                stored = server.binding(db, binding)
                latest = latest_acp_task(db, binding)
                orphan = detached_task(db, binding)
                if not orphan and latest and not latest.get("acp_delivered") and latest.get("status") in TRACKING_STATES:
                    owner_pid = latest.get("acp_owner_pid")
                    if not _pid_alive(owner_pid):
                        orphan = latest
        except (OSError, ValueError, sqlite3.Error):
            return

        # 1. Initialize sync_cursor only if absent; never advance an existing cursor on load.
        if "sync_cursor" not in stored and stored.get("messages"):
            try:
                with server.journal(wait_seconds=2) as db:
                    fresh = server.binding(db, binding)
                    if "sync_cursor" not in fresh and fresh.get("messages"):
                        fresh["sync_cursor"] = fresh["messages"]
                        fresh.pop("sync_tail_recovered", None)
                        server.save_conversation(db, fresh)
                        stored = fresh
            except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                pass

        # 2. Detect orphaned or undelivered task left behind by SIGTERM / disconnect.
        notified_pending = False
        if orphan:
            task_id = orphan["task_id"]
            if orphan.get("status") == "completed" and not orphan.get("acp_delivered") and orphan.get("reply"):
                notified_pending = True
                self.update(session, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": f"Pending unsynced Gemini reply ready ({task_id}); next message or /sync will deliver it.",
                    },
                })
            elif orphan.get("status") in TRACKING_STATES:
                notified_pending = True
                if not orphan.get("acp_track_detached"):
                    try:
                        with server.journal(wait_seconds=2) as db:
                            item = server.read_task(db, task_id)
                            if item and item.get("status") in TRACKING_STATES:
                                item["acp_track_detached"] = True
                                server.save(db, item)
                    except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                        pass
                self.update(session, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": f"Detected in-progress Gemini task {task_id} ({orphan.get('status')}). Next message or /sync will auto-attach.",
                    },
                })
                if not remote_mode():
                    self.ensure_background_watch(binding)
        elif latest and latest.get("status") == "completed" and not latest.get("acp_delivered") and latest.get("reply"):
            notified_pending = True
            self.update(session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {
                    "type": "text",
                    "text": f"Pending unsynced Gemini reply ready ({latest['task_id']}); next message or /sync will deliver it.",
                },
            })

        if (
            not notified_pending
            and stored.get("sync_cursor") is not None
            and stored.get("messages")
            and stored.get("messages") != stored.get("sync_cursor")
            and stored["messages"][-1].get("role") == "assistant"
        ):
            self.update(session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {
                    "type": "text",
                    "text": "Pending unsynced Gemini reply ready; next message or /sync will deliver it.",
                },
            })

        # 3. Check T3 Code rollback divergence against Gemini history.
        diverged, detail = detect_t3_divergence(binding, stored)
        if diverged:
            try:
                with server.journal(wait_seconds=2) as db:
                    fresh = server.binding(db, binding)
                    fresh["diverged_from_t3"] = True
                    fresh["diverged_detail"] = detail
                    server.save_conversation(db, fresh)
            except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                pass
            self.update(session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": f"Session state divergence detected: {detail}"},
            })
        elif stored.get("diverged_from_t3"):
            try:
                with server.journal(wait_seconds=2) as db:
                    fresh = server.binding(db, binding)
                    fresh.pop("diverged_from_t3", None)
                    fresh.pop("diverged_detail", None)
                    server.save_conversation(db, fresh)
            except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                pass

    def load(self, session, replay):
        binding = session_binding(session)
        if not binding:
            if pending_session(session):
                self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": discover_skill_commands()[0]})
                return
            raise ValueError("Unknown Gemini conversation binding.")
        if pending_session(session):
            with server.read_journal() as db:
                if db is None:
                    raise ValueError("Unknown Gemini conversation binding.")
                item = server.binding(db, binding)
        else:
            try:
                item = server.read_conversation(binding)
                with server.journal(wait_seconds=4) as db:
                    stored = server.binding(db, binding)
                    if "sync_cursor" not in stored:
                        stored["sync_cursor"] = stored["messages"]
                        server.save_conversation(db, stored)
            except server.BridgeBusy:
                with server.read_journal() as db:
                    if db is None:
                        raise ValueError("Unknown Gemini conversation binding.")
                    item = server.binding(db, binding)
        if replay:
            if item["unreadable_rows"]:
                self.text(session, "assistant", "Some Gemini messages are unavailable in macOS Accessibility.", replay=True)
            for message in item["messages"]:
                self.text(session, message["role"], message.get("markdown", message["text"]), replay=True)
        self.reconcile_on_load(session, binding, replayed=bool(replay))
        self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": discover_skill_commands()[0]})

    @staticmethod
    def _prompt_landed_in_history(item, messages):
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
        return server.prompt_matches(messages, prompt) > int(prior or 0)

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
                if server.message_identity(live_messages[-1]) == server.message_identity({"role": "user", "text": prompt}):
                    return True
        return False

    @staticmethod
    def _has_reply_after_prompt(item, live_messages):
        if not item or not isinstance(live_messages, list) or not live_messages:
            return False
        if Agent._is_interrupted_error_turn(item, live_messages):
            return False
        prompt = item.get("prompt_text") or item.get("acp_first_prompt") or ""
        if not prompt:
            return live_messages[-1].get("role") == "assistant" and bool((live_messages[-1].get("text") or "").strip())
        target_id = server.message_identity({"role": "user", "text": prompt})
        last_pos = -1
        for idx, msg in enumerate(live_messages):
            if msg.get("role") == "user" and server.message_identity(msg) == target_id:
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
            if _is_internal_tool_message(msg, nxt):
                continue
            visible.append(msg)
        if not visible:
            return None
        last = visible[-1]
        role = "Gemini" if last.get("role") == "assistant" else "用户"
        body = " ".join(str(last.get("markdown") or last.get("text") or "").split())
        if not body:
            return None
        if len(body) > max_chars:
            body = body[:max_chars] + "…"
        return f"[{role}] {body}"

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
        status_text = _status_zh(live_status) if live_status else "无法读取（盲态）"
        if cached_fallback:
            status_text += "（当前窗口繁忙，展示缓存快照）"
        lines.append(f"- **实时状态**：{status_text}")
        if task_id:
            lines.append(f"- **相关轮次**：`{task_id}`")
        if landed is True:
            lines.append("- **上条消息落地**：已落地（Gemini 历史中已出现）")
        elif landed is False:
            lines.append("- **上条消息落地**：未落地（Gemini 历史中未出现）")
        elif landed == "unknown":
            lines.append("- **上条消息落地**：无法确认（实时读取受阻，已拒绝盲目重发）")
        if tail_preview:
            lines.append(f"- **最新可见内容**：{tail_preview}")
        if error_detail:
            lines.append(f"- **异常说明**：{localize_error_zh(str(error_detail))}")
        if next_cmd:
            lines.append(f"- **建议操作**：{next_cmd}")
        return "\n".join(lines)

    @staticmethod
    def _advance_sync_cursor(binding_id):
        if not binding_id:
            return
        try:
            with server.journal(wait_seconds=4) as db:
                stored = server.binding(db, binding_id)
                stored["sync_cursor"] = stored["messages"]
                stored.pop("sync_tail_recovered", None)
                server.save_conversation(db, stored)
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
    ):
        with server.read_journal() as db:
            try:
                conv = server.binding(db, binding_id)
            except ValueError as err:
                return None, True, str(err)
        if use_watch_first and conv.get("conversation_id") and server.daemon_socket_path().exists():
            snap = server.daemon_watch_snapshot(
                conv["conversation_id"],
                since_version=0,
                long_poll_ms=int(min(float(budget), 1.5) * 1000),
            )
            if isinstance(snap, dict):
                payload = snap.get("payload")
                if snap.get("status") == "ready" and isinstance(payload, dict) and payload.get("status") in {"ready", "running"}:
                    msgs = (
                        server.visible_messages(payload)
                        if isinstance(payload.get("messages"), list)
                        else conv.get("messages", [])
                    )
                    live = {
                        **server.expose_conversation(conv, payload["status"]),
                        "title": payload.get("title") or conv.get("title"),
                        "messages": msgs,
                        "unreadable_rows": payload.get("unreadable_rows", 0),
                    }
                    return live, False, None
                if snap.get("sidebar_status") in {"running", "generating"}:
                    return {**server.expose_conversation(conv, "running"), "messages": conv.get("messages", [])}, False, None
        try:
            live = server.read_conversation(
                binding_id,
                follow_sidebar=follow_sidebar,
                select_bound=select_bound,
                budget=budget,
                wait_seconds=1,
            )
        except (server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error) as err:
            return None, True, str(err)
        if isinstance(live, dict) and live.get("status") in {"ready", "running"}:
            return live, False, None
        detail = (live.get("detail") or live.get("status")) if isinstance(live, dict) else "helper_timeout"
        return live, True, detail

    def _poll_task_with_elicitation(self, session, task_id, cancelled, *, emit=None, binding=None, cwd=None):
        deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
        interval = 0
        yielded_streak = 0
        input_request = None
        asked_card = None
        answer = None
        target_session = session or binding
        try:
            while wait_to_poll(task_id, deadline, cancelled, interval):
                use_long_poll = server.daemon_socket_path().exists()
                poll_started = time.monotonic()
                try:
                    if use_long_poll:
                        lp_ms = 350 if input_request is not None else 5000
                        result = server.get_result(task_id, cancelled=cancelled, long_poll_ms=lp_ms)
                    else:
                        result = server.get_result(task_id, cancelled=cancelled)
                    binding = binding or result.get("binding_id")
                    target_session = target_session or binding
                    result = recover_after_reopen(os.environ.get("T3CODE_THREAD_ID"), binding, task_id, result, cancelled)
                except server.BridgeBusy:
                    interval = 0.5
                    continue
                elapsed = time.monotonic() - poll_started
                if result.get("code") == "helper_busy" and result.get("phase") == "read_yielded":
                    yielded_streak += 1
                    interval = min(5.0, 1.5 * (2 ** min(yielded_streak - 1, 2))) + random.uniform(0.1, 0.6)
                else:
                    yielded_streak = 0
                    if input_request is not None:
                        interval = 0.2
                    else:
                        interval = max(0.2, 5.0 - elapsed) if use_long_poll else 2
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
                                    elif multi_select and isinstance(index, list):
                                        picked = [
                                            options[int(i)]
                                            for i in dict.fromkeys(index)
                                            if isinstance(i, str) and i in valid_indices
                                        ]
                                        if picked:
                                            answer = (card, picked)
                                    elif isinstance(index, str) and index in valid_indices:
                                        answer = (card, options[int(index)])
                                elif value.get("action") in {"decline", "cancel"} and can_skip:
                                    answer = (card, "__skip__")
                        if answer is not None:
                            if answer[0] == card:
                                outcome = server.answer_task_input(
                                    task_id, question, options, answer[1], cancelled=cancelled
                                )
                                if outcome["status"] in {"submission_pending", "confirmation_pending", "helper_busy"}:
                                    continue
                            answer = None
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
                elif result.get("status") != "attention_required":
                    asked_card = None
                    answer = None
                    if input_request is not None:
                        with self.state_lock:
                            self.elicitations.pop(input_request, None)
                        input_request = None
                if result["status"] == "completed" and not cancelled.is_set():
                    if CHAT_TOOL_LOOP and local_tools is not None:
                        reply_body = result.get("reply_markdown") or result.get("reply") or ""
                        try:
                            has_calls = bool(local_tools.parse_tool_calls(reply_body))
                        except Exception:  # noqa: BLE001
                            has_calls = False
                        if has_calls:
                            tool = {"toolCallId": f"sync-{task_id}", "kind": "other"}
                            result, binding, task_id = self.run_tool_loop(
                                target_session,
                                task_id,
                                result,
                                binding,
                                cancelled,
                                cwd or os.getcwd(),
                                tool,
                            )
                    with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
                        item = server.read_task(db, task_id)
                        delivered = self.deliver_reply(db, item, result, emit)
                    self._advance_sync_cursor(binding)
                    return ("completed", delivered)
                if cancelled.is_set():
                    return ("cancelled", None)
                if result["status"] not in TRACKING_STATES:
                    return ("failed", result)
            return ("cancelled", None)
        finally:
            if input_request is not None:
                with self.state_lock:
                    self.elicitations.pop(input_request, None)

    def _read_conversation_with_retry(self, session, *, cancelled=None, budget=None, wait_seconds=4, retries=2):
        """Read live Gemini conversation state with short backoff retries on transient busy/switch states."""
        last_live = None
        last_err = None
        transient_statuses = {
            "helper_busy",
            "not_selected",
            "conversation_not_selected",
            "submission_pending",
            "helper_timeout",
        }
        for attempt in range(retries + 1):
            if cancelled and cancelled.is_set():
                return last_live, last_err
            try:
                live = server.read_conversation(
                    session,
                    follow_sidebar=True,
                    select_bound=True,
                    budget=budget or server.BOUND_READ_SECONDS,
                    wait_seconds=wait_seconds,
                )
                last_live = live
                last_err = None
                st = live.get("status") if isinstance(live, dict) else None
                if st not in transient_statuses:
                    return live, None
            except (server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error) as err:
                last_err = str(err)
                st = None
            if attempt < retries:
                base_delay = 3.0 if st == "submission_pending" else 2.0
                delay = base_delay * (attempt + 1)
                if cancelled:
                    if cancelled.wait(delay):
                        return last_live, last_err
                else:
                    time.sleep(delay)
        return last_live, last_err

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
    ):
        """Automatically recover a conversation whose live Gemini state is task_failed."""
        rec = item if isinstance(item, dict) else {"task_id": None, "mode": "task"}
        landed = self._prompt_landed_in_history(rec, live_messages) if item else "unknown"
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
    ):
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
            "timeout_seconds": server.MAX_TRACKING_SECONDS,
        }
        if binding:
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
            payload_text = item.get("prompt_text") or item.get("acp_first_prompt") or ""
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
            already_prefixed = item.get("files_via_bridge") and payload_text.startswith(
                (server.BRIDGE_FILE_HEADER, server.BRIDGE_FILE_HEADER_COMPACT)
            )
            if files and not already_prefixed:
                submit_args["files"] = files
        else:
            submit_args["message"] = "请继续完成上一轮未完成的任务。如已有部分进展请直接接续，不要重复已完成的操作。"
        submitted = None
        last_submit_err = None
        for submit_attempt in range(2):
            if cancelled and cancelled.is_set():
                return None
            if submit_attempt > 0:
                submit_args["task_id"] = "acp-" + uuid.uuid4().hex
            try:
                submitted = server.call(
                    f"gemini_submit_{task_mode}",
                    submit_args,
                    cancelled=cancelled,
                    acp_session=pending if not binding else None,
                    queue_bound=bool(binding),
                )
                last_submit_err = None
                retryable = (
                    submitted.get("status") == "busy"
                    or (
                        submitted.get("status") == "not_submitted"
                        and not submitted.get("may_have_submitted")
                        and submitted.get("code") in RETRYABLE_NOT_SUBMITTED_CODES
                    )
                )
                if not retryable or submit_attempt == 1:
                    break
            except (server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error) as err:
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
        if st == "completed":
            with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
                rec = server.read_task(db, new_task_id)
                delivered = self.deliver_reply(db, rec, submitted, emit)
            self._advance_sync_cursor(binding or submitted.get("binding_id"))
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
            session or binding,
            new_task_id,
            cancelled,
            emit=emit,
            binding=binding or submitted.get("binding_id"),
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

        On cancellation in T3 Code, detaches cleanly without stopping the Native Task and ensures
        background Auto-Sync Watch delivers the final reply once Gemini finishes.
        """
        tool = {"toolCallId": f"sync-live-{binding_id}", "kind": "other"}
        if acp_session:
            self.update(acp_session, {
                "sessionUpdate": "tool_call",
                **tool,
                "title": f"Gemini 正在运行中（{title or binding_id}），正在同步进度",
                "status": "in_progress",
            })
        conv_id = None
        with server.read_journal() as db:
            if db is not None:
                with contextlib.suppress(ValueError):
                    conv_id = server.binding(db, binding_id).get("conversation_id")
        canon_conv = conv_id.split("sidebar.conversation.", 1)[-1] if isinstance(conv_id, str) else None
        deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
        last_full_read = time.monotonic()
        last_preview = ""
        interval = 3.0
        watch_version = 0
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
            need_full_read = (time.monotonic() - last_full_read) >= 15.0
            if conv_id and server.daemon_socket_path().exists():
                snap = server.daemon_watch_snapshot(conv_id, since_version=watch_version, long_poll_ms=2000)
                if isinstance(snap, dict) and snap.get("status") in {"ready", "ok"}:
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
                elif canon_conv:
                    sb = server.invoke_daemon("sidebar-status", 2)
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
                            if st not in {"running", "generating"}:
                                need_full_read = True
            if not need_full_read:
                interval = min(5.0, interval + 0.5)
                continue
            last_full_read = time.monotonic()
            try:
                live = server.read_conversation(
                    binding_id,
                    follow_sidebar=True,
                    select_bound=True,
                    budget=server.BOUND_READ_SECONDS,
                    wait_seconds=2,
                )
            except (server.BridgeBusy, OSError, ValueError, RuntimeError, sqlite3.Error):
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
            live_status = live.get("status") if isinstance(live, dict) else None
            if live_status == "running":
                preview = self._tail_preview_from_messages(live.get("messages") or [])
                if acp_session and preview and preview != last_preview:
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
                with server.journal(wait_seconds=4) as db:
                    stored = server.binding(db, binding_id)
                    previous = stored.get("sync_cursor", [])
                    messages = stored["messages"]
                    delta = unsynced_messages(
                        db,
                        binding_id,
                        previous,
                        messages,
                        recovered_tail=stored.pop("sync_tail_recovered", False),
                    )
                    reply = "\n\n".join(
                        f"**{'Gemini' if m['role'] == 'assistant' else '你在 Gemini 中发送'}**\n\n"
                        + m.get("markdown", m["text"])
                        for m in delta
                    )
                    if emit and reply:
                        emit(reply)
                    stored["sync_cursor"] = messages
                    server.save_conversation(db, stored)
                if not delta:
                    return "Gemini 已完成运行，当前没有新的可读消息。"
                return "" if emit else reply
            if live_status == "task_failed":
                if acp_session:
                    self.update(acp_session, {
                        "sessionUpdate": "tool_call_update",
                        **tool,
                        "title": "Gemini 遇到错误，正在自动续跑恢复",
                        "status": "completed",
                    })
                with server.read_journal() as db:
                    latest = latest_acp_task(db, binding_id) if db is not None else None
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
                        "title": "Gemini 正在等待人工确认或输入",
                        "status": "completed",
                    })
                return self._format_sync_diagnostic_zh(
                    title=(live.get("title") if isinstance(live, dict) else None) or title,
                    live_status=live_status,
                    landed="unknown",
                    tail_preview=self._tail_preview_from_messages((live.get("messages") or []) if isinstance(live, dict) else []),
                    error_detail=(live.get("detail") if isinstance(live, dict) else None) or "Gemini 当前正在等待人工确认或输入。",
                    next_cmd="请在 Gemini 窗口完成确认/输入后发送 `/sync`。",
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

    def sync(self, session, cancelled=None, *, emit=None, acp_session=None):
        if cancelled is None:
            with self.state_lock:
                active = self.active.get(session)
                cancelled = active[0] if active else threading.Event()
        with server.read_journal() as db:
            latest = latest_acp_task(db, session)
            pending_reply = detached_task(db, session)
            try:
                stored_snapshot = server.binding(db, session)
            except ValueError:
                stored_snapshot = None
            if latest and server.unconfirmed_bound_failure(latest):
                pending_reply = latest
            if not pending_reply and latest and latest["status"] == "completed" and not latest.get("acp_delivered"):
                claimed_at = latest.get("delivery_claimed_at")
                if claimed_at and time.time() - claimed_at < DELIVERY_CLAIM_SECONDS:
                    return "最新 Gemini 回复正在投递中，请稍后再试 `/sync`。"
                pending_reply = latest
        if pending_reply:
            return self.sync_task(session, pending_reply["task_id"], cancelled, emit=emit, acp_session=acp_session)
        if latest and latest["status"] == "not_submitted" and not (latest.get("prompt_text") or latest.get("acp_first_prompt")):
            return self.report_failure(session, latest["task_id"], emit)
        if latest and latest["status"] in TRACKING_STATES and not latest.get("acp_track_detached") and _pid_alive(latest.get("acp_owner_pid")):
            return f"另一个进程仍在处理 `{latest['task_id']}`，请稍后再试 `/sync`。"
        title = (stored_snapshot or {}).get("title")
        cached_msgs = (stored_snapshot or {}).get("messages") or []
        live, read_err = self._read_conversation_with_retry(
            session,
            cancelled=cancelled,
            budget=server.BOUND_READ_SECONDS,
            wait_seconds=4,
            retries=2,
        )
        if cancelled and cancelled.is_set():
            return None
        if read_err is not None and not isinstance(live, dict):
            return self._format_sync_diagnostic_zh(
                title=title,
                task_id=latest.get("task_id") if latest else None,
                live_status="helper_busy",
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(cached_msgs),
                error_detail=read_err,
                next_cmd="已自动重试 2 次读取仍受阻。请稍后再试 `/sync` 或发送 `/sync status`。",
                cached_fallback=True,
            )
        live_status = live.get("status") if isinstance(live, dict) else None
        live_messages = (live.get("messages") if isinstance(live, dict) else None) or cached_msgs
        live_title = (live.get("title") if isinstance(live, dict) else None) or title
        if live_status == "attention_required":
            return self._format_sync_diagnostic_zh(
                title=live_title,
                task_id=latest.get("task_id") if latest else None,
                live_status=live_status,
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(live_messages),
                error_detail=(live.get("detail") if isinstance(live, dict) else None) or "Gemini 当前正在等待人工确认或输入。",
                next_cmd="请在 Gemini 窗口处理确认/输入卡片后再发 `/sync`。",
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
            if latest and latest["status"] in TRACKING_STATES:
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
            )
        if latest and not latest.get("acp_delivered") and latest.get("status") != "released":
            landed = self._prompt_landed_in_history(latest, live_messages)
            has_payload = bool((latest.get("prompt_text") or latest.get("acp_first_prompt") or "").strip())
            if (latest["status"] == "not_submitted" or (latest["status"] in {"task_failed", "submission_unknown", "timed_out"} and landed is False)) and has_payload:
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
        with server.journal(wait_seconds=4) as db:
            stored = server.binding(db, session)
            previous = stored.get("sync_cursor", [])
            messages = stored["messages"]
            delta = unsynced_messages(
                db,
                session,
                previous,
                messages,
                recovered_tail=stored.pop("sync_tail_recovered", False),
            )
            reply = "\n\n".join(
                f"**{'Gemini' if message['role'] == 'assistant' else '你在 Gemini 中发送'}**\n\n"
                + message.get("markdown", message["text"])
                for message in delta
            )
            if emit and reply:
                emit(reply)
            stored["sync_cursor"] = messages
            server.save_conversation(db, stored)
        if not delta:
            return "当前 Gemini 任务没有新的可读消息。"
        return "" if emit else reply

    def sync_retry(self, session, cancelled, *, pending=None, emit=None, acp_session=None):
        with server.read_journal() as db:
            latest = latest_acp_task(db, session if session else pending, pending=not bool(session))
            try:
                stored_snapshot = server.binding(db, session) if session else None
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
        )
        if cancelled and cancelled.is_set():
            return None
        if read_err is not None and not isinstance(live, dict):
            return self._format_sync_diagnostic_zh(
                title=title,
                task_id=latest.get("task_id"),
                live_status="helper_busy",
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(cached_msgs),
                error_detail=read_err,
                next_cmd="已自动重试 2 次读取仍受阻。请稍后再试 `/sync retry` 或 `/sync status`。",
                cached_fallback=True,
            )
        live_status = live.get("status") if isinstance(live, dict) else None
        live_messages = (live.get("messages") if isinstance(live, dict) else None) or cached_msgs
        live_title = (live.get("title") if isinstance(live, dict) else None) or title
        if live_status == "attention_required":
            return self._format_sync_diagnostic_zh(
                title=live_title,
                task_id=latest.get("task_id"),
                live_status=live_status,
                landed="unknown",
                tail_preview=self._tail_preview_from_messages(live_messages),
                error_detail=(live.get("detail") if isinstance(live, dict) else None) or "Gemini 当前正在等待人工确认或输入。",
                next_cmd="请在 Gemini 窗口处理确认/输入卡片后再试 `/sync`。",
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
            if latest["status"] in TRACKING_STATES:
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
            )
        landed = self._prompt_landed_in_history(latest, live_messages)
        if landed is True and self._has_reply_after_prompt(latest, live_messages):
            if latest["status"] == "completed" and not latest.get("acp_delivered"):
                with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
                    rec = server.read_task(db, latest["task_id"])
                    delivered = self.deliver_reply(db, rec, server.expose(rec), emit)
                self._advance_sync_cursor(session)
                return delivered
            with server.journal(wait_seconds=4) as db:
                stored = server.binding(db, session)
                previous = stored.get("sync_cursor", [])
                messages = stored["messages"]
                delta = unsynced_messages(db, session, previous, messages, recovered_tail=stored.pop("sync_tail_recovered", False))
                if delta:
                    reply = "\n\n".join(
                        f"**{'Gemini' if m['role'] == 'assistant' else '你在 Gemini 中发送'}**\n\n"
                        + m.get("markdown", m["text"])
                        for m in delta
                    )
                    if emit:
                        emit(reply)
                    stored["sync_cursor"] = messages
                    server.save_conversation(db, stored)
                    return "" if emit else reply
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
        with server.read_journal() as db:
            try:
                stored = server.binding(db, session)
            except ValueError:
                return f"未找到绑定会话 `{session}` 的历史记录。"
        messages = (live.get("messages") if isinstance(live, dict) and live.get("messages") else stored.get("messages")) or []
        title = (live.get("title") if isinstance(live, dict) and live.get("title") else stored.get("title")) or "未命名任务"
        live_status = live.get("status") if isinstance(live, dict) else None
        filtered = []
        for idx, msg in enumerate(messages):
            nxt = messages[idx + 1] if idx + 1 < len(messages) else None
            if not raw and _is_internal_tool_message(msg, nxt):
                continue
            filtered.append(msg)
        tail = filtered[-max(1, int(count)):]
        mode_note = "原始模式（含内部工具消息）" if raw else "已过滤内部工具消息"
        lines = [
            f"### 最新消息预览：{title}（最近 {len(tail)} 条，{mode_note}，仅查看不推进同步游标）",
            f"- **实时状态**：{_status_zh(live_status)}" + ("（当前窗口繁忙，展示缓存快照）" if is_cached else ""),
        ]
        if is_cached and probe_error:
            lines.append(f"- **读取提示**：{localize_error_zh(str(probe_error))}")
        if not tail:
            lines.append("\n暂无可读消息。")
            return "\n".join(lines)
        for msg in tail:
            role = "Gemini" if msg.get("role") == "assistant" else "用户"
            body = msg.get("markdown") or msg.get("text") or ""
            lines.append(f"\n**{role}**\n\n{body}")
        return "\n".join(lines)

    @staticmethod
    def _bridge_runtime_summary():
        daemon_state = "在线" if server.daemon_ping(timeout=0.8) else "离线"
        allow_state = "未知"
        allow_pid = None
        try:
            data = json.loads((server.SUPPORT / "allow-state.json").read_text(encoding="utf-8"))
            allow_state = data.get("status", "未知")
            allow_pid = data.get("pid")
        except (OSError, ValueError):
            pass
        pins = 0
        now = time.time()
        try:
            for pin_file in (server.SUPPORT / "conversation-pins").glob("*.json"):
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
        parts = [f"状态={_status_zh(item.get('status'))} (`{item.get('status')}`)"]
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
            lines.append(f"- 说明：{localize_error_zh(str(item['detail'])[:240])}")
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
        with server.read_journal() as db:
            resolved_binding = session
            conv_row = None
            latest = None
            if target:
                if target.startswith("acp-"):
                    latest = server.read_task(db, target)
                    if latest:
                        resolved_binding = latest.get("binding_id")
                        if resolved_binding:
                            try:
                                conv_row = server.binding(db, resolved_binding)
                            except ValueError:
                                conv_row = None
                elif BINDING_ID.fullmatch(target):
                    resolved_binding = target
                    try:
                        conv_row = server.binding(db, target)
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
                                        conv_row = server.binding(db, resolved_binding)
                                    except ValueError:
                                        conv_row = None
                                break
            elif resolved_binding:
                try:
                    conv_row = server.binding(db, resolved_binding)
                except ValueError:
                    conv_row = None

            if latest is None:
                if resolved_binding:
                    latest = latest_acp_task(db, resolved_binding)
                elif pending:
                    latest = latest_acp_task(db, pending, pending=True)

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
            lines.append(f"- **实时状态**：{_status_zh(live_status)} (`{live_status}`)")
        elif probe_error:
            lines.append(f"- **实时探活**：失败（{localize_error_zh(str(probe_error))}）")
        lines.append(f"- **绑定 ID**：`{resolved_binding or '-'}` | **原生会话**：`{conv_id}`")
        if conv_row:
            msgs = (live_item.get("messages") if isinstance(live_item, dict) and live_item.get("messages") else conv_row.get("messages")) or []
            cursor = conv_row.get("sync_cursor") or []
            unsynced = max(0, len(msgs) - len(cursor))
            auto_sync = "开" if is_watched(resolved_binding) else "关"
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
        with server.read_journal() as db:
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
        summary_bits = [f"{_status_zh(k)}={v}" for k, v in sorted(counts.items())]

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
            st = f"{_status_zh(st_raw)}*" if is_active else _status_zh(st_raw)
            phase_code = "/".join(x for x in (t.get("phase"), t.get("code")) if x) or "-"
            delivered = "是" if t.get("acp_delivered") else ("后台追踪" if t.get("acp_track_detached") else "否")
            lines.append(f"| {title} | `{st}` | `{phase_code}` | `{t.get('task_id', '-')}` | {delivered} |")
            if st_raw in (TRACKING_STATES | {"task_failed", "not_submitted"}):
                detail = t.get("input_question") or t.get("detail") or t.get("stream_sample") or ""
                if detail:
                    snippet = " ".join(str(detail).split())[:140]
                    highlights.append(f"- `{t.get('task_id')}`（{_status_zh(st_raw)}）：{localize_error_zh(snippet)}")
        if highlights:
            lines.append("")
            lines.append("**活跃 / 异常详情**")
            lines.extend(highlights[:6])
        return "\n".join(lines)

    @staticmethod
    def failure_message(item):
        detail = localize_error_zh(item.get("detail") or item.get("code") or "提交失败。")
        if item.get("code") == "submission_not_observed" and "press" in (item.get("submission_timings_ms") or {}):
            return (
                f"Bridge 已尝试发送 `{item['task_id']}`，但未能确认是否落地。"
                "请发送 `/sync` 进行实时对账，或发送 `/sync tail` 查看最新对话内容。"
            )
        return f"Gemini 未收到任务 `{item['task_id']}`：{detail} 本轮尚未生成回复。可发送 `/sync retry` 重试。"

    @staticmethod
    def report_failure(session, task_id, emit, *, pending=None):
        with server.read_journal() as db:
            item = server.read_task(db, task_id)
            if not item or item["status"] != "not_submitted" or not (
                (session and item.get("binding_id") == session) or (pending and item.get("acp_session") == pending)
            ):
                raise ValueError("该失败任务不属于当前会话。")
            message = Agent.failure_message(item)
        if emit:
            emit(message)
        return "" if emit else message

    @staticmethod
    def deliver_reply(db, item, result, emit):
        if item and item.get("acp_delivered"):
            return "这条 Gemini 回复已经投递过了。"
        if item:
            now = time.time()
            claimed_at = item.get("delivery_claimed_at")
            if claimed_at and now - claimed_at < DELIVERY_CLAIM_SECONDS:
                return "这条 Gemini 回复正在投递中，请稍候。"
            item["delivery_claimed_at"] = now
            item["delivery_claimed_pid"] = os.getpid()
            server.save(db, item)
        try:
            text = reply_with_media(result)
            if emit:
                emit(text)
        except BaseException:
            if item:
                item.pop("delivery_claimed_at", None)
                item.pop("delivery_claimed_pid", None)
                server.save(db, item)
            raise
        if item:
            item["acp_delivered"] = True
            item.pop("acp_track_detached", None)
            item.pop("delivery_claimed_at", None)
            item.pop("delivery_claimed_pid", None)
            server.save(db, item)
        return "" if emit else text

    def sync_task(self, session, task_id, cancelled, *, pending=None, emit=None, acp_session=None):
        with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
            item = server.read_task(db, task_id)
            if not item or not (
                (session and item.get("binding_id") == session)
                or (pending and item.get("acp_session") == pending)
            ):
                raise ValueError("该任务 ID 不属于当前 Gemini 会话。")
            if cancelled.is_set():
                return None
            prev_status = item.get("status")
            server.normalize_failed_reply(item)
            if item.get("status") != prev_status:
                server.save(db, item)
            if item.get("acp_delivered"):
                return "这条 Gemini 回复已经投递过了。"
            if item["status"] == "completed":
                delivered = self.deliver_reply(db, item, server.expose(item), emit)
                if session:
                    stored = server.binding(db, session) if db.execute("SELECT 1 FROM conversation WHERE id=?", (session,)).fetchone() else None
                    if stored is not None:
                        stored["sync_cursor"] = stored["messages"]
                        server.save_conversation(db, stored)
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
                return self._format_sync_diagnostic_zh(
                    task_id=task_id,
                    live_status="conversation_not_found",
                    landed="unknown",
                    error_detail="未能确认首轮消息是否落地，且尚未识别出对应会话。",
                    next_cmd="可发送 `/sync retry` 重新发送首轮消息，或直接发送新的完整请求。",
                )
            elif not server.unconfirmed_bound_failure(item):
                server.resume_tracking(db, item, recheck_failure=True)

        if item["status"] == "not_submitted":
            if session:
                live, is_cached, probe_error = self._probe_native_task_live(
                    session, budget=15, use_watch_first=False, follow_sidebar=True, select_bound=True
                )
                if is_cached or not isinstance(live, dict) or live.get("status") not in {"ready", "running", "task_failed"}:
                    return self._format_sync_diagnostic_zh(
                        task_id=task_id,
                        live_status=live.get("status") if isinstance(live, dict) else "helper_timeout",
                        landed="unknown",
                        error_detail=probe_error or (live.get("detail") if isinstance(live, dict) else None) or "无法读取 Gemini 实时状态。",
                        next_cmd="实时读取受阻，已拒绝盲目重发。请稍后重试 `/sync` 或 `/sync retry`。",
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
                    )
                landed = self._prompt_landed_in_history(item, live.get("messages"))
                if landed is True:
                    if self._is_interrupted_error_turn(item, live.get("messages")):
                        return self._auto_resend_or_continue(
                            session,
                            session,
                            item,
                            mode="continue",
                            cancelled=cancelled,
                            emit=emit,
                            title=live.get("title"),
                            tail_preview=self._tail_preview_from_messages(live.get("messages")),
                        )
                    return self._format_sync_diagnostic_zh(
                        title=live.get("title"),
                        task_id=task_id,
                        live_status="ready",
                        landed=True,
                        tail_preview=self._tail_preview_from_messages(live.get("messages")),
                        next_cmd="消息已落地，请发送 `/sync` 同步最新回复或 `/sync tail` 查看内容。",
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

        if server.unconfirmed_bound_failure(item):
            result = server.get_result(task_id, cancelled=cancelled, recheck_delivery=True, budget=30)
            if cancelled.is_set():
                return None
            if result["status"] == "completed":
                with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
                    delivered = self.deliver_reply(db, server.read_task(db, task_id), result, emit)
                self._advance_sync_cursor(session)
                return delivered
            live, is_cached, probe_error = self._probe_native_task_live(
                session, budget=15, use_watch_first=False, follow_sidebar=True, select_bound=True
            )
            if is_cached or not isinstance(live, dict) or live.get("status") not in {"ready", "running", "task_failed"}:
                return self._format_sync_diagnostic_zh(
                    task_id=task_id,
                    live_status=live.get("status") if isinstance(live, dict) else "helper_timeout",
                    landed="unknown",
                    error_detail=probe_error or (live.get("detail") if isinstance(live, dict) else None) or "无法核验该轮消息是否落地。",
                    next_cmd="实时读取受阻，已拒绝盲目重发。请检查 Gemini 窗口后重试 `/sync` 或发送 `/sync status`。",
                    cached_fallback=is_cached,
                )
            live_messages = live.get("messages") or []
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
                )
            landed = self._prompt_landed_in_history(item, live_messages)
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
            return self._format_sync_diagnostic_zh(
                title=live.get("title"),
                task_id=task_id,
                live_status="ready",
                landed=landed,
                tail_preview=self._tail_preview_from_messages(live_messages),
                next_cmd="可发送 `/sync tail` 查看最新对话内容，或发送 `/sync retry` 手动重试。",
            )

        outcome, payload = self._poll_task_with_elicitation(
            session,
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

    def wait_for_previous_turn(self, session, tool, task_id, deadline, cancelled):
        title = "Queued behind the previous Gemini turn"
        self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                              "title": title, "status": "pending"})
        previous_title = title
        use_long_poll = server.daemon_socket_path().exists()
        interval = 0
        while wait_to_poll(task_id, deadline, cancelled, interval=interval):
            use_long_poll = server.daemon_socket_path().exists()
            poll_started = time.monotonic()
            try:
                result = (
                    server.get_result(task_id, cancelled=cancelled, long_poll_ms=5000, use_watch_snapshot=True)
                    if use_long_poll
                    else server.get_result(task_id, cancelled=cancelled)
                )
            except server.BridgeBusy:
                interval = 0.5
                continue
            elapsed = time.monotonic() - poll_started
            interval = max(0.2, 5.0 - elapsed) if use_long_poll else 2
            status = result["status"]
            if status in server.TERMINAL or status == "timed_out":
                if status == "completed" and not cancelled.is_set():
                    with server.journal(wait_seconds=4) as db:
                        item = server.read_task(db, task_id)
                        if item and result.get("reply"):
                            self.deliver_reply(db, item, result, lambda text: self.text(session, "assistant", text))
                return True
            if status not in TRACKING_STATES:
                raise ValueError(f"Gemini task {task_id}: {result.get('detail') or status}")
            title = ("Queued behind the previous Gemini turn, which needs attention in Gemini Desktop"
                     if status == "attention_required" else "Queued behind the previous Gemini turn")
            if title != previous_title:
                self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                      "title": title, "status": "pending"})
                previous_title = title
        return False


    def submit_tool_followup(self, session, args, cancelled, tool):
        deadline = time.monotonic() + UI_QUEUE_SECONDS
        busy_deadline = time.monotonic() + BUSY_RETRY_SECONDS
        while True:
            try:
                result = server.call("gemini_submit_task", args, cancelled=cancelled)
                if result.get("code") == server.BOUND_TASK_PENDING:
                    pending = result.get("active_task_id")
                    if not pending:
                        raise server.BridgeBusy(
                            result.get("detail") or "Gemini is still tracking another task."
                        )
                    if not self.wait_for_previous_turn(
                        session, tool, pending,
                        time.monotonic() + server.MAX_TRACKING_SECONDS, cancelled,
                    ):
                        raise ValueError("Gemini tool follow-up cancelled.")
                    continue
                if result.get("status") == "busy" and not result.get("active_task_id") and time.monotonic() < busy_deadline:
                    if cancelled.wait(2.0):
                        raise ValueError("Gemini tool follow-up cancelled.")
                    deadline = time.monotonic() + UI_QUEUE_SECONDS
                    continue
                break
            except server.BridgeBusy:
                if cancelled.wait(0.5):
                    raise ValueError("Gemini tool follow-up cancelled.")
                if time.monotonic() >= deadline:
                    raise
        if result["status"] in {"busy", "not_submitted", "google_blocked", "login_required"}:
            detail = result.get("detail") if result["status"] != "busy" else BUSY_DETAIL
            raise ValueError(detail or "Gemini did not submit the tool follow-up.")
        task_id = args["task_id"]
        deadline = time.monotonic() + args["timeout_seconds"]
        maclator_host = os.path.isfile(os.path.expanduser("~/Library/LaunchAgents/local.gemini.native.plist"))
        interval = 1.5 if (maclator_host and result["status"] == "submission_unknown") else (
            0.2 if server.daemon_socket_path().exists() else 2
        )
        unconfirmed_streak = 0
        while result["status"] in TRACKING_STATES and wait_to_poll(
            task_id, deadline, cancelled, interval=interval,
        ):
            started = time.monotonic()
            result = (
                server.call("gemini_get_result", {"task_id": task_id},
                            cancelled=cancelled, long_poll_ms=2000)
                if server.daemon_socket_path().exists()
                else server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled)
            )
            if maclator_host and result.get("status") in {"submission_unknown", "conversation_not_found"}:
                unconfirmed_streak += 1
                interval = (1.5, 2.5, 4.0)[min(unconfirmed_streak - 1, 2)]
            else:
                unconfirmed_streak = 0
                interval = max(0.1, 0.4 - (time.monotonic() - started))
        return result

    def run_tool_loop(self, session, task_id, result, binding, cancelled, cwd, tool):
        # 默认不限轮数，但连续 4 轮给出完全相同的 tool_call 就停，防止卡死。
        last_signature = None
        repeat_count = 0
        iterations = 0
        malformed_retries = 0
        while MAX_TOOL_ITERATIONS is None or iterations < MAX_TOOL_ITERATIONS:
            if cancelled.is_set():
                raise ValueError("Gemini tool loop cancelled.")
            reply = result.get("reply_markdown") or result.get("reply") or ""
            calls = local_tools.parse_tool_calls(reply)
            if not calls:
                detector = getattr(local_tools, "detect_malformed_tool_call", None)
                malformed = detector(reply) if callable(detector) else None
                if malformed and malformed_retries < 2:
                    malformed_retries += 1
                    follow_message = (
                        f"<tool_result name=\"tool_call_error\">\n"
                        f"工具调用解析失败：{malformed}\n"
                        f"请将工具调用 JSON 包裹在 ```tool_call 代码块中重新输出；"
                        f"若调用 write_file 写入含引号/反引号的代码文件，请改用 content_b64（UTF-8 base64 编码）参数。"
                        f"\n</tool_result>"
                    )
                    follow_id = "acp-" + uuid.uuid4().hex
                    args = {
                        "task_id": follow_id,
                        "message": follow_message,
                        "timeout_seconds": server.MAX_TRACKING_SECONDS,
                        "continue_from_task_id": task_id,
                    }
                    self._mark_internal_tool_turn_delivered(task_id)
                    result = self.submit_tool_followup(session, args, cancelled, tool)
                    task_id = follow_id
                    binding = binding or result.get("binding_id")
                    if result["status"] != "completed":
                        raise ValueError(f"Gemini tool follow-up: {result.get('detail') or result['status']}")
                    continue
                return result, binding, task_id
            malformed_retries = 0
            signature = json.dumps(calls, sort_keys=True, ensure_ascii=False)
            if signature == last_signature:
                repeat_count += 1
                if repeat_count >= 3:
                    break
            else:
                last_signature = signature
                repeat_count = 0
            iterations += 1
            outputs = []
            # 回灌是一条 ACP 消息，整体受 16000 字符上限约束，多个结果平分预算。
            budget = max(1200, (server.MAX_MESSAGE_CHARS - 800) // max(1, len(calls)))
            for call in calls:
                call_id = "tool-" + uuid.uuid4().hex[:16]
                title = f"本机工具：{call['name']}"
                self.update(session, {"sessionUpdate": "tool_call", "toolCallId": call_id,
                                      "title": title, "status": "in_progress", "kind": "execute"})
                try:
                    output = local_tools.execute_tool(call["name"], call["arguments"], cwd)
                    status = "completed"
                except Exception as error:  # noqa: BLE001 - 把工具失败如实回给模型
                    output = f"{type(error).__name__}: {error}"
                    status = "failed"
                self.update(session, {"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                                      "status": status,
                                      "content": [{"type": "content",
                                                   "content": {"type": "text", "text": output[:4000]}}]})
                outputs.append((call["name"], clamp_tool_output(output, budget)))
            follow_message = (
                local_tools.format_tool_results(outputs)
                + "\n\n请根据工具结果继续完成任务。如果还需要调用工具，继续用 ```tool_call 代码块输出 JSON；"
                  "否则给出最终回答。"
            )
            if len(follow_message) > server.MAX_MESSAGE_CHARS:
                notice = "\n\n…（工具输出过长，前文已截断）\n\n"
                keep = max(0, server.MAX_MESSAGE_CHARS - len(notice))
                follow_message = notice + follow_message[len(follow_message) - keep:]
            follow_id = "acp-" + uuid.uuid4().hex
            args = {
                "task_id": follow_id,
                "message": follow_message,
                "timeout_seconds": server.MAX_TRACKING_SECONDS,
                "continue_from_task_id": task_id,
            }
            self._mark_internal_tool_turn_delivered(task_id)
            result = self.submit_tool_followup(session, args, cancelled, tool)
            task_id = follow_id
            binding = binding or result.get("binding_id")
            if result["status"] != "completed":
                raise ValueError(f"Gemini tool follow-up: {result.get('detail') or result['status']}")
        # 轮数上限到了还在要工具：标记一下，让交付的文本解释为什么停。
        return {**(result or {}), "tool_loop_exhausted": True}, binding, task_id

    @staticmethod
    def _mark_internal_tool_turn_delivered(task_id):
        """Mark consumed intermediate tool-loop task as delivered so preflight_reconcile never replays it."""
        if not task_id:
            return
        try:
            with server.journal(wait_seconds=2) as db:
                item = server.read_task(db, task_id)
                if item and not item.get("acp_delivered"):
                    item["acp_delivered"] = True
                    server.save(db, item)
        except (OSError, RuntimeError, sqlite3.Error):
            pass

    def preflight_reconcile(self, session, binding, tool, prior_turn_deadline, cancelled):
        """Reconcile orphaned tasks and unsynced assistant turns before submitting a new prompt."""
        if not binding:
            return True
        remember_t3_thread(binding, acp_session=session, allow_env=True)
        orphan_task_id = None
        undelivered_task_id = None
        unsynced_reply = ""
        diverged_detail = ""
        try:
            with server.read_journal() as db:
                if db is None:
                    return True
                stored = server.binding(db, binding)
                latest = latest_acp_task(db, binding)
                orphan = detached_task(db, binding)
                if not orphan and latest and not latest.get("acp_delivered") and latest.get("status") in TRACKING_STATES:
                    if not _pid_alive(latest.get("acp_owner_pid")):
                        orphan = latest
                if orphan and orphan.get("status") in TRACKING_STATES:
                    orphan_task_id = orphan["task_id"]
                elif latest and latest.get("status") == "completed" and not latest.get("acp_delivered") and latest.get("reply"):
                    undelivered_task_id = latest["task_id"]
                else:
                    previous = stored.get("sync_cursor")
                    messages = stored.get("messages") or []
                    if previous is not None and messages != previous and messages and messages[-1].get("role") == "assistant":
                        delta = unsynced_messages(
                            db, binding, previous, messages,
                            recovered_tail=stored.get("sync_tail_recovered", False),
                        )
                        assistant_delta = [m for m in delta if m.get("role") == "assistant"]
                        if assistant_delta:
                            unsynced_reply = "\n\n".join(
                                "**Gemini (auto-synced prior reply)**\n\n" + m.get("markdown", m["text"])
                                for m in assistant_delta
                            )
                diverged, div_detail = detect_t3_divergence(binding, stored)
                if diverged:
                    diverged_detail = div_detail
        except (OSError, ValueError, sqlite3.Error):
            return True

        if diverged_detail:
            self.update(session, {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": f"Session state divergence detected: {diverged_detail}"},
            })

        if orphan_task_id:
            try:
                if not self.wait_for_previous_turn(session, tool, orphan_task_id, prior_turn_deadline, cancelled):
                    return False
            except (ValueError, RuntimeError, OSError, server.BridgeBusy) as error:
                if cancelled.is_set():
                    return False
                try:
                    with server.journal(wait_seconds=2) as db:
                        item = server.read_task(db, orphan_task_id)
                        if item and item.get("acp_track_detached"):
                            item.pop("acp_track_detached", None)
                            server.save(db, item)
                except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                    pass
                self.update(session, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": f"Skipped stale prior Gemini task {orphan_task_id} ({error}); continuing with your new prompt.",
                    },
                })
            self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                  "title": "Waiting for the Gemini Desktop window", "status": "pending"})
            return True

        if undelivered_task_id:
            try:
                with server.journal(wait_seconds=2) as db:
                    item = server.read_task(db, undelivered_task_id)
                    if item and item.get("status") == "completed" and not item.get("acp_delivered") and item.get("reply"):
                        self.deliver_reply(db, item, item, lambda text: self.text(session, "assistant", text))
            except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                pass
            return True

        if unsynced_reply:
            self.text(session, "assistant", unsynced_reply)
            try:
                with server.journal(wait_seconds=2) as db:
                    fresh = server.binding(db, binding)
                    fresh["sync_cursor"] = fresh.get("messages") or []
                    fresh.pop("sync_tail_recovered", None)
                    server.save_conversation(db, fresh)
            except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
                pass
        return True

    def prompt(self, request_id, session, parts, cancelled):
        staging = None
        submitted = False
        tool = None
        input_request = None
        task_id = None
        stop_waited = False
        registered_watch_conv_id = None
        watch_stream = None
        try:
            if not parts or any(not isinstance(part, dict) for part in parts):
                raise ValueError("Gemini Desktop ACP requires a text or attachment prompt.")
            binding = session_binding(session)
            pending = pending_session(session)
            thread = os.environ.get("T3CODE_THREAD_ID", "")
            if binding and thread.startswith(THREAD_PREFIX) and thread != THREAD_PREFIX + binding:
                raise ValueError("This Gemini ACP session belongs to another T3 Code thread.")
            if not binding and not pending:
                raise ValueError("Import a bound task using T3 Code's ACP session picker before sending a prompt.")
            context_session = binding or pending
            raw = "\n".join(
                unwrap_t3_prompt(part["text"])
                for part in parts
                if part.get("type") == "text" and isinstance(part.get("text"), str)
                and not part["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
                and not re.fullmatch(r"<(external_[\w-]+)>.*</\1>", part["text"], re.DOTALL)
            )
            context, _ = split_handoff(raw, context_session)
            message = user_prompt(raw, context_session)
            sync_parsed = (
                _parse_sync_command(message)
                if all(part.get("type") == "text" for part in parts)
                else None
            )
            restart_task = None if sync_parsed else t3_restart_task(message)
            if sync_parsed or restart_task:
                def emit(text):
                    self.text(session, "assistant", text)

                if restart_task:
                    reply = self.sync_task(
                        binding, restart_task, cancelled,
                        pending=None if binding else pending, emit=emit, acp_session=session,
                    )
                else:
                    cmd, payload = sync_parsed
                    if cmd == "status":
                        reply = self.sync_status(binding, pending=pending, target=payload)
                    elif cmd == "all":
                        reply = self.sync_all()
                    elif cmd == "tail":
                        count, raw = payload
                        reply = self.sync_tail(binding, count=count, raw=raw, pending=pending)
                    elif cmd == "retry":
                        reply = self.sync_retry(
                            binding, cancelled, pending=None if binding else pending,
                            emit=emit, acp_session=session,
                        )
                    elif cmd == "task":
                        reply = self.sync_task(
                            binding, payload, cancelled, pending=None if binding else pending,
                            emit=emit, acp_session=session,
                        )
                    elif binding:
                        reply = self.sync(binding, cancelled, emit=emit, acp_session=session)
                    else:
                        with server.read_journal() as db:
                            first = latest_acp_task(db, pending, pending=True)
                        if not first:
                            raise ValueError("请先发送首条消息创建 Gemini 任务后再使用 /sync。")
                        reply = self.sync_task(
                            None, first["task_id"], cancelled, pending=pending,
                            emit=emit, acp_session=session,
                        )
                if reply:
                    emit(reply)
                self.result(request_id, {"stopReason": "cancelled" if reply is None else "end_turn"})
                return
            if cancelled.is_set():
                self.result(request_id, {"stopReason": "cancelled"})
                return
            message = expand_skill_slash_command(message)
            task_id = "acp-" + uuid.uuid4().hex
            with self.state_lock:
                self.active_task_ids[session] = task_id
            staging = server.SUPPORT / "acp-attachments" / task_id
            items, history = handoff_history(context, context_session)
            files, references = prompt_attachments(parts, staging)
            message = t3_saved_attachments(message, files)
            with self.state_lock:
                cwd = self.working_directories.get(session)
            is_followup = bool(binding)
            handoff_ref = _handoff_source_thread(context, context_session) if history else None
            message = bridge_prompt(
                message, files, references, history, cwd, staging,
                compact=is_followup, handoff_thread=handoff_ref,
            )
            # 本机工具引导：默认走原生 terminal / task MCP；首轮完整提示，续轮 1 行提醒
            tools_cwd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
            preamble = ""
            if local_tools is not None and cwd:
                try:
                    preamble = local_tools.preamble(tools_cwd, compact=is_followup, text_protocol=CHAT_TOOL_LOOP)
                except Exception:  # noqa: BLE001 - 引导失败不该拖垮这一轮
                    preamble = ""
            if preamble:
                if len(preamble) + len(message) > server.MAX_MESSAGE_CHARS:
                    notice = "\n...[消息过长，尾部已截断]"
                    keep = max(0, server.MAX_MESSAGE_CHARS - len(preamble) - len(notice))
                    message = (message[:keep].rstrip() + notice) if keep else ""
                message = preamble + message
            model, effort = self.selection(context_session)
            args = {"task_id": task_id, "message": message, "timeout_seconds": server.MAX_TRACKING_SECONDS}
            if binding:
                args["binding_id"] = binding
            if model != MODEL:
                selected = task_models().get(model)
                if selected is None:
                    effort = "default"
                    self.update(session, {"sessionUpdate": "agent_thought_chunk", "content": {
                        "type": "text", "text": "The saved Gemini model is unavailable. Using Gemini’s current selection.",
                    }})
                else:
                    args["model"] = selected["label"]
            if effort != "default":
                args["effort"] = effort
            deadline = time.monotonic() + UI_QUEUE_SECONDS
            prior_turn_deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
            tool = {"toolCallId": task_id}
            self.update(session, {"sessionUpdate": "tool_call", **tool,
                                  "title": "Waiting for the Gemini Desktop window", "status": "pending"})
            if binding and not self.preflight_reconcile(session, binding, tool, prior_turn_deadline, cancelled):
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                      "title": "Gemini submission cancelled"})
                self.result(request_id, {"stopReason": "cancelled"})
                return
            waiting_for_binding = False
            transient_retries = 0
            while True:
                try:
                    first_task = {"acp_session": pending} if not binding else {"queue_bound": True}
                    result = server.call("gemini_submit_task", args, handoff_items=items, cancelled=cancelled, **first_task)
                    if result.get("code") == server.NATIVE_BINDING_PENDING:
                        if not waiting_for_binding:
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                                  "title": "Waiting for Gemini to identify the previous task"})
                            waiting_for_binding = True
                        raise server.BridgeBusy(result["detail"])
                    if binding and result.get("code") == server.BOUND_TASK_PENDING:
                        if not self.wait_for_previous_turn(
                            session, tool, result["active_task_id"], prior_turn_deadline, cancelled
                        ):
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": "Gemini submission cancelled"})
                            self.result(request_id, {"stopReason": "cancelled"})
                            return
                        deadline = time.monotonic() + UI_QUEUE_SECONDS
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                              "title": "Waiting for the Gemini Desktop window"})
                        continue
                    if (
                        result.get("status") == "not_submitted"
                        and not result.get("may_have_submitted")
                        and result.get("code") in RETRYABLE_NOT_SUBMITTED_CODES
                        and transient_retries < MAX_SUBMIT_TRANSIENT_RETRIES
                        and not cancelled.is_set()
                    ):
                        transient_retries += 1
                        delay = 1.5 * transient_retries
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                              "title": f"Gemini 界面暂未就绪，正在自动重试 ({transient_retries}/{MAX_SUBMIT_TRANSIENT_RETRIES})…"})
                        if cancelled.wait(delay):
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": "Gemini submission cancelled"})
                            self.result(request_id, {"stopReason": "cancelled"})
                            return
                        task_id = f"acp-{uuid.uuid4().hex}"
                        args["task_id"] = task_id
                        with self.state_lock:
                            self.active_task_ids[session] = task_id
                        continue
                    submitted = result["status"] not in {"busy", "not_submitted"}
                    break
                except server.BridgeBusy:
                    if cancelled.wait(0.5):
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                              "title": "Gemini submission cancelled"})
                        self.result(request_id, {"stopReason": "cancelled"})
                        return
                    if time.monotonic() >= deadline:
                        raise
            if result["status"] in {"busy", "not_submitted"} and cancelled.is_set():
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                      "title": "Gemini submission cancelled"})
                self.result(request_id, {"stopReason": "cancelled"})
                return
            if result["status"] in {"busy", "not_submitted"}:
                raise ValueError(result.get("detail", "Gemini did not submit the prompt."))
            binding = binding or result.get("binding_id")
            try:
                with server.journal(wait_seconds=4) as db:
                    active_item = server.read_task(db, task_id)
                    if active_item and active_item.get("status") not in server.TERMINAL:
                        active_item["acp_owner_pid"] = os.getpid()
                        server.save(db, active_item)
            except (OSError, RuntimeError, sqlite3.Error):
                pass
            verifying = "Checking whether Gemini received this message"
            self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                  "title": verifying if result["status"] == "submission_unknown" else "Gemini Desktop",
                                  "status": "in_progress"})
            prior_progress = (None, ())
            asked_card = None
            answer = None
            tracking_deadline = time.monotonic() + args["timeout_seconds"]
            use_long_poll = server.daemon_socket_path().exists()
            maclator_host = os.path.isfile(os.path.expanduser("~/Library/LaunchAgents/local.gemini.native.plist"))
            interval = 1.5 if (maclator_host and result["status"] == "submission_unknown") else (
                0.2 if use_long_poll else 2
            )
            read_yielded_streak = 0
            unconfirmed_streak = 0
            native_retry_streak = 0
            last_watch_reg = None
            last_watch_spec = None
            watch_version = 0
            while result["status"] in TRACKING_STATES and wait_to_poll(
                task_id, tracking_deadline, cancelled, interval=interval,
            ):
                use_long_poll = server.daemon_socket_path().exists()
                poll_started = time.monotonic()
                in_native_recovery = result.get("phase") in {
                    "native_recovery_sending", "native_recovery_waiting", "recovery_waiting",
                }
                needs_watch_sync = (
                    last_watch_reg is None
                    or watch_stream is None
                    or watch_stream.closed
                    or in_native_recovery
                    or (poll_started - last_watch_reg >= 30.0)
                )
                if (use_long_poll and not remote_mode()
                        and result.get("status") != "submission_unknown"
                        and needs_watch_sync):
                    native_conv_id = None
                    watch_marker = None
                    watch_mode = None
                    watch_extra = {}
                    try:
                        with server.read_journal() as db:
                            if db is not None:
                                task_rec = server.read_task(db, task_id) if task_id else None
                                bind_rec = None
                                if task_rec:
                                    task_copy = dict(task_rec)
                                    server.normalize_task_anchor(task_copy)
                                    native_conv_id = task_copy.get("conversation_id")
                                    watch_marker = task_copy.get("marker")
                                    watch_mode = task_copy.get("mode")
                                    server.populate_query_anchor(db, task_copy, watch_extra, binding_id=binding)
                                    bind_id = task_copy.get("binding_id") or binding
                                    if bind_id:
                                        bind_rec = server.binding(db, bind_id)
                                        if bind_rec and bind_rec.get("title"):
                                            watch_extra["conversationTitle"] = bind_rec["title"]
                                if not native_conv_id and binding:
                                    bind_rec = bind_rec or server.binding(db, binding)
                                    native_conv_id = bind_rec.get("conversation_id") if bind_rec else None
                    except (OSError, ValueError, sqlite3.Error):
                        pass
                    if native_conv_id:
                        watch_spec = (
                            str(native_conv_id),
                            watch_marker,
                            watch_mode,
                            tuple(sorted(watch_extra.items())),
                        )
                        if watch_stream is None or watch_stream.closed or watch_stream.conv_id != str(native_conv_id):
                            if watch_stream is not None:
                                watch_stream.close()
                            watch_stream = server.DaemonWatchStream(
                                native_conv_id, priority=2, ttl=120.0,
                                since_version=watch_version,
                                marker=watch_marker, mode=watch_mode, extra=watch_extra,
                            )
                            if watch_stream.closed:
                                reg = server.daemon_watch_register(
                                    native_conv_id, priority=2, ttl=90.0,
                                    marker=watch_marker, mode=watch_mode, extra=watch_extra,
                                )
                                if isinstance(reg, dict) and isinstance(reg.get("version"), int) and watch_version == 0:
                                    watch_version = reg["version"]
                        elif watch_spec != last_watch_spec:
                            reg = server.daemon_watch_register(
                                native_conv_id, priority=2, ttl=120.0,
                                marker=watch_marker, mode=watch_mode, extra=watch_extra,
                            )
                            if isinstance(reg, dict) and isinstance(reg.get("version"), int) and reg["version"] > watch_version:
                                watch_version = reg["version"]
                        last_watch_reg = poll_started
                        last_watch_spec = watch_spec
                        registered_watch_conv_id = native_conv_id
                try:
                    if use_long_poll:
                        pushed_payload = None
                        skip_query_this_tick = False
                        waiting_elicitation = input_request is not None
                        poll_wait = 0.35 if waiting_elicitation else 5.0
                        lp_ms = 350 if waiting_elicitation else 5000
                        if (watch_stream is not None and not watch_stream.closed
                                and result.get("status") != "submission_unknown"):
                            ev = watch_stream.next_event(timeout=poll_wait, cancelled=cancelled)
                            if isinstance(ev, dict):
                                ev_ver = int(ev.get("version") or 0)
                                if ev_ver > watch_version:
                                    watch_version = ev_ver
                                ev_payload = ev.get("payload")
                                if (ev.get("event") == "snapshot"
                                        and isinstance(ev_payload, dict)
                                        and ev_payload.get("status")
                                        and ev_payload.get("status") not in server.WATCH_REJECTED_STATUSES):
                                    pushed_payload = ev_payload
                                elif (ev.get("event") in {"sidebar", "heartbeat"}
                                      and ev.get("sidebar_status") in {"running", "generating"}
                                      and result.get("turn_observed")):
                                    skip_query_this_tick = True
                        if not skip_query_this_tick:
                            result = server.get_result(
                                task_id, cancelled=cancelled, long_poll_ms=lp_ms,
                                use_watch_snapshot=bool(registered_watch_conv_id) and pushed_payload is None,
                                watch_version=watch_version,
                                pre_observed=pushed_payload,
                            )
                            if isinstance(result.get("_watch_version"), int):
                                watch_version = result.pop("_watch_version")
                    else:
                        result = server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled)
                    binding = binding or result.get("binding_id")
                    result = recover_after_reopen(thread, binding, task_id, result, cancelled)
                except server.BridgeBusy:
                    interval = 0.5
                    continue
                elapsed = time.monotonic() - poll_started
                if result.get("code") == "helper_busy" and result.get("phase") == "read_yielded":
                    read_yielded_streak += 1
                    native_retry_streak = 0
                    interval = min(5.0, 1.5 * (2 ** min(read_yielded_streak - 1, 2))) + random.uniform(0.1, 0.6)
                elif result.get("phase") == "native_retry":
                    read_yielded_streak = 0
                    unconfirmed_streak = 0
                    native_retry_streak += 1
                    interval = min(60.0, 4.0 * (2 ** min(native_retry_streak - 1, 4))) + random.uniform(0.1, 0.5)
                elif result.get("status") == "conversation_not_found":
                    read_yielded_streak = 0
                    native_retry_streak = 0
                    unconfirmed_streak += 1
                    interval = (2.0, 4.0, 8.0, 15.0)[min(unconfirmed_streak - 1, 3)]
                elif maclator_host and result.get("status") == "submission_unknown":
                    read_yielded_streak = 0
                    native_retry_streak = 0
                    unconfirmed_streak += 1
                    interval = (1.5, 2.5, 4.0)[min(unconfirmed_streak - 1, 2)]
                else:
                    read_yielded_streak = 0
                    unconfirmed_streak = 0
                    native_retry_streak = 0
                    if use_long_poll:
                        interval = 0.25 if (elapsed < 0.8 or result.get("phase") in {"user_input_required", "completed_reply_unavailable"}) else 0.35
                    else:
                        interval = 2
                label = {
                    "running": "Gemini Desktop is running",
                    "submission_unknown": verifying,
                    "attention_required": "Gemini Desktop needs attention",
                    "conversation_not_found": "Open the bound task in Gemini Desktop",
                }.get(result["status"])
                if result.get("phase") == "wal_delivery_confirmed":
                    label = "Gemini Desktop confirmed delivery"
                if result.get("phase") == "awaiting_sidebar_status":
                    label = "Waiting for the Gemini task in the sidebar"
                if result.get("phase") == "waiting_for_input":
                    label = "Gemini Desktop is waiting for confirmation"
                if result.get("phase") == "sidebar_not_visible":
                    label = "Looking for the original Gemini task"
                if result.get("phase") == "completed_reply_unavailable":
                    label = "Gemini Desktop completed. Reading the reply"
                if result.get("phase") == "native_retry":
                    label = "Gemini Desktop showed a retry button. Tracking the original turn"
                if result.get("phase") == "native_recovery_sending":
                    label = "Restarting Gemini Desktop and resuming the original turn"
                elif result.get("phase") in {"native_recovery_waiting", "recovery_waiting"}:
                    attempt = result.get("native_recovery_attempts", 0)
                    label = (f"Gemini recovery {attempt}/{server.NATIVE_RECOVERY_LIMIT}: waiting for model output"
                             if attempt else "Gemini showed an error. Preparing to continue the original task")
                if result.get("native_stream_observed") and result["status"] == "running":
                    label = "Gemini resumed. Model output is streaming"
                options = ()
                if result.get("phase") == "user_input_required" and result["status"] == "attention_required":
                    label = "Gemini Desktop is waiting for your answer"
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
                                session, task_id, question, options,
                                multi_select=multi_select, text_mode=text_mode,
                                allows_custom_text=allows_custom_text, can_skip=can_skip,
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
                                    elif multi_select and isinstance(index, list):
                                        picked = [options[int(i)] for i in dict.fromkeys(index)
                                                  if isinstance(i, str) and i in valid_indices]
                                        if picked:
                                            answer = (card, picked)
                                    elif isinstance(index, str) and index in valid_indices:
                                        answer = (card, options[int(index)])
                                elif value.get("action") in {"decline", "cancel"} and can_skip:
                                    answer = (card, "__skip__")
                        if answer is not None:
                            if answer[0] == card:
                                outcome = server.answer_task_input(task_id, question, options, answer[1], cancelled=cancelled)
                                if outcome["status"] in {"submission_pending", "confirmation_pending", "helper_busy"}:
                                    continue
                                if outcome["status"] in {"input_selected", "input_submitted"}:
                                    label = (
                                        "Skipped Gemini Desktop question"
                                        if answer[1] == "__skip__"
                                        else "Gemini Desktop received your answer"
                                    )
                                    options = ()
                            answer = None
                        if input_request is not None and card == asked_card:
                            options = ()
                elif result["status"] != "attention_required":
                    asked_card = None
                    answer = None
                    if input_request is not None:
                        with self.state_lock:
                            self.elicitations.pop(input_request, None)
                        input_request = None
                if result["status"] in TRACKING_STATES:
                    code = result.get("code")
                    if result["status"] == "submission_unknown":
                        label = verifying
                    elif code == "helper_busy" and result.get("phase") == "read_yielded":
                        label = "Gemini window read paused for a confirmation check"
                    elif code == "submission_pending":
                        label = "Waiting for queued Gemini sends before reading the reply"
                    elif code == "stop_pending":
                        label = "Waiting for Gemini to stop before reading the reply"
                    elif code == "confirmation_pending":
                        label = "Waiting for Gemini Allow to check confirmations before reading the reply"
                    elif code in {"helper_busy", "helper_timeout", "helper_exited_without_response",
                                  "helper_launch_failed", "helper_launch_uncertain"}:
                        label = "Gemini reply read interrupted. Retrying the original task"
                if label and (label, options) != prior_progress:
                    update = {"sessionUpdate": "tool_call_update", **tool, "title": label, "status": "in_progress"}
                    if options:
                        text = "Choose an option and submit it in the original Gemini Desktop task.\n\n" + "\n".join(options)
                        update["content"] = [{"type": "content", "content": {"type": "text", "text": text}}]
                    elif prior_progress[1]:
                        update["content"] = []
                    self.update(session, update)
                    prior_progress = (label, options)
            if cancelled.is_set():
                self.wait_for_stop(task_id)
                stop_waited = True
                detail = f"Stopped waiting in T3 Code. Use /sync {task_id} to retrieve the original Gemini reply."
                if binding and thread == THREAD_PREFIX + binding:
                    try:
                        with server.journal(wait_seconds=4) as db:
                            task = server.read_task(db, task_id)
                            if task and task.get("status") in server.TERMINAL:
                                detail = task.get("detail") or "Gemini turn stopped in Gemini Desktop."
                            elif task and task.get("binding_id") == binding:
                                task["acp_track_detached"] = True
                                server.save(db, task)
                            else:
                                task = None
                        if task and task.get("status") not in server.TERMINAL:
                            if remote_mode():
                                detail = (
                                    "T3 Code stopped waiting. Use /sync "
                                    f"{task_id} to retrieve the original Gemini reply."
                                )
                            elif self.ensure_background_watch(binding):
                                detail = "T3 Code stopped waiting. Bridge will keep tracking the original Gemini task in the background."
                    except (OSError, RuntimeError, sqlite3.Error) as error:
                        print(f"Unable to save Gemini tracking for {task_id}: {error}", file=sys.stderr)
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                      "title": detail})
                self.result(request_id, {"stopReason": "cancelled"})
                return
            if result["status"] != "completed":
                raise ValueError(f"Gemini task {task_id}: {result.get('detail') or result['status']}")
            if CHAT_TOOL_LOOP and local_tools is not None:
                result, binding, task_id = self.run_tool_loop(
                    session, task_id, result, binding, cancelled, tools_cwd, tool)
            with server.journal(wait_seconds=8) as db:
                self.deliver_reply(db, server.read_task(db, task_id), result,
                                   lambda text: self.text(session, "assistant", text))
            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "completed",
                                  **({"content": []} if prior_progress[1] else {})})
            binding = binding or result.get("binding_id")
            with self.state_lock:
                pending_selection = self.selections.get(pending)
            try:
                with server.journal(wait_seconds=8) as db:
                    if binding:
                        stored = server.binding(db, binding)
                        cursor = stored.get("sync_cursor", [])
                        own_turn = [{"role": "user", "text": message}, {"role": "assistant", "text": result["reply"]}]
                        if list(map(server.message_identity, stored["messages"])) == list(
                            map(server.message_identity, cursor + own_turn)
                        ):
                            stored["sync_cursor"] = stored["messages"]
                        if pending_selection is not None:
                            stored.setdefault("acp_selection", pending_selection)
                        server.save_conversation(db, stored)
            except (OSError, RuntimeError, sqlite3.Error) as error:
                print(f"Unable to record ACP delivery for {task_id}: {error}", file=sys.stderr)
            self.result(request_id, {"stopReason": "end_turn"})
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
            if tool:
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed"})
            self.error(request_id, str(error))
        finally:
            if watch_stream is not None:
                watch_stream.close()
            if registered_watch_conv_id:
                server.daemon_watch_unregister(registered_watch_conv_id)
            if task_id is not None and cancelled.is_set() and not stop_waited:
                self.wait_for_stop(task_id)
            if task_id is not None and submitted:
                try:
                    with server.journal(wait_seconds=2) as db:
                        finished = server.read_task(db, task_id)
                        if finished and finished.get("acp_owner_pid") == os.getpid():
                            finished.pop("acp_owner_pid", None)
                            server.save(db, finished)
                except (OSError, RuntimeError, sqlite3.Error):
                    pass
            if staging is not None and not submitted:
                keep_staging = False
                if task_id is not None and not cancelled.is_set():
                    try:
                        with server.read_journal() as db:
                            rec = server.read_task(db, task_id)
                            keep_staging = bool(rec and rec.get("status") == "not_submitted")
                    except (OSError, sqlite3.Error, ValueError):
                        keep_staging = False
                if not keep_staging:
                    shutil.rmtree(staging, ignore_errors=True)
            with self.state_lock:
                if input_request is not None:
                    self.elicitations.pop(input_request, None)
                if task_id is not None and self.active_task_ids.get(session) == task_id:
                    self.active_task_ids.pop(session, None)

    def _run_request(self, request_id, work, *, async_dispatch):
        if not async_dispatch:
            work()
            return

        def runner():
            try:
                work()
            except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
                self.error(request_id, str(error))

        threading.Thread(target=runner, daemon=True).start()

    def dispatch(self, request, *, async_dispatch=False):
        if not isinstance(request, dict):
            self.error(None, "Invalid request", -32600)
            return
        method = request.get("method")
        request_id = request.get("id")
        def reject(message="Invalid params", code=-32602):
            if "id" in request:
                self.error(request_id, message, code)

        if method is None:
            if isinstance(request_id, str):
                with self.state_lock:
                    if request_id in self.elicitations:
                        self.elicitations[request_id] = request
            return
        if not isinstance(method, str):
            reject("Invalid request", -32600)
            return
        raw_params = request.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            reject()
            return
        params = raw_params or {}
        session = params.get("sessionId")
        if session is not None and not isinstance(session, str):
            reject()
            return
        if method == "initialize":
            save_t3_acp_mcp_context()
            capabilities = params.get("clientCapabilities")
            if capabilities is not None and not isinstance(capabilities, dict):
                reject()
                return
        if method in {"session/new", "session/load", "session/list"}:
            cwd = params.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                reject()
                return
        if method == "session/prompt" and not isinstance(params.get("prompt"), list):
            reject()
            return
        if method == "session/set_config_option":
            if not isinstance(params.get("configId"), str) or not isinstance(params.get("value"), str):
                reject()
                return
        if method == "session/set_model" and not isinstance(params.get("modelId"), str):
            reject()
            return
        if method == "session/cancel":
            settled = None
            with self.state_lock:
                active = self.active.get(session)
                task_id = self.active_task_ids.get(session)
                if active:
                    active[0].set()
                should_stop = (
                    task_id is not None
                    and task_id not in self.stop_workers
                    and task_id not in self.stop_events
                )
                if should_stop:
                    self.stop_workers.add(task_id)
                    settled = threading.Event()
                    self.stop_events[task_id] = settled
            if should_stop:
                threading.Thread(
                    target=self.stop_task_after_cancel,
                    args=(task_id, settled),
                    daemon=True,
                ).start()
            return
        if "id" not in request:
            return
        if method == "initialize":
            capabilities = params.get("clientCapabilities") or {}
            self.elicitation_supported = isinstance((capabilities.get("elicitation") or {}).get("form"), dict)
            self.result(request_id, {"protocolVersion": 1,
                                    "agentInfo": {"name": "gemini-desktop-bridge", "title": "Gemini Desktop", "version": "1.0.0"},
                                    "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"list": {}},
                                                          "promptCapabilities": {"embeddedContext": True}}})
        elif method == "session/list":
            def work():
                sessions = [
                    {"sessionId": item["binding_id"], "title": item["title"], "cwd": params.get("cwd", str(Path.home())),
                     "updatedAt": datetime.fromtimestamp(item["updated_at"], timezone.utc).isoformat()}
                    for item in sorted(server.read_bindings(), key=lambda item: item["updated_at"], reverse=True)
                ]
                self.result(request_id, {"sessions": sessions})
                with self.state_lock:
                    now = time.monotonic()
                    last_refresh = self._last_session_list_snapshot
                    if last_refresh is not None and now - last_refresh < 30.0:
                        return
                    self._last_session_list_snapshot = now

                def refresh_snapshot():
                    try:
                        snapshot = server.invoke("snapshot", 5, mode="task")
                        if snapshot.get("status") in {"ready", "running"}:
                            with server.journal(wait_seconds=4) as db:
                                server.remember_conversation(db, snapshot)
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        pass

                threading.Thread(target=refresh_snapshot, daemon=True).start()

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/new":
            session = acp_session_prefix() + uuid.uuid4().hex
            if isinstance(params.get("cwd"), str):
                with self.state_lock:
                    self.working_directories[session] = params["cwd"]
            self.result(request_id, {"sessionId": session, "configOptions": self.configuration(session, task_models())})
            self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": discover_skill_commands()[0]})
        elif method == "session/load":
            def work():
                if isinstance(params.get("cwd"), str):
                    with self.state_lock:
                        self.working_directories[session] = params["cwd"]
                self.load(session, True)
                self.result(request_id, {"configOptions": self.configuration(session, task_models())})

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/prompt":
            parts = params["prompt"]
            with self.state_lock:
                self.closing.discard(session)
                previous = self.active.get(session)
                busy = previous is not None and not previous[0].is_set()
                cancelled = threading.Event()
                finished = threading.Event()
                if not busy:
                    self.active[session] = (cancelled, finished)
            if busy:
                self.error(request_id, "This task already has a prompt in progress.")
            else:
                def run_prompt():
                    save_t3_acp_mcp_context()
                    try:
                        if previous:
                            previous[1].wait()
                        self.prompt(request_id, session, parts, cancelled)
                    finally:
                        with self.state_lock:
                            if self.active.get(session) == (cancelled, finished):
                                self.active.pop(session)
                            if session in self.closing:
                                self.closing.discard(session)
                                self.selections.pop(session, None)
                                self.working_directories.pop(session, None)
                            finished.set()

                threading.Thread(target=run_prompt, daemon=True).start()
        elif method == "session/set_config_option":
            def work():
                models = task_models()
                self.set_option(session, params["configId"], params["value"], models)
                self.result(request_id, {"configOptions": self.configuration(session, models)})

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/set_model":
            def work():
                self.set_option(session, "model", params["modelId"], task_models())
                self.result(request_id, {})

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/close":
            with self.state_lock:
                if session in self.active:
                    self.closing.add(session)
                else:
                    self.selections.pop(session, None)
                    self.working_directories.pop(session, None)
            self.result(request_id, {})
        else:
            self.error(request_id, f"Unsupported ACP method: {method}", -32601)


HOT_RELOAD_ENV = "GEMINI_BRIDGE_HOT_RELOAD"
HOT_STATE_ENV = "GEMINI_BRIDGE_HOT_STATE_FILE"


def _hot_reload_watch_paths():
    paths = []
    here = Path(__file__).resolve()
    candidates = [here]
    if getattr(server, "__file__", None):
        candidates.append(Path(server.__file__).resolve())
    sm = here.parent / "state_machine.py"
    if sm.exists():
        candidates.append(sm.resolve())
    seen = set()
    for p in candidates:
        sp = str(p)
        if sp not in seen and p.exists():
            seen.add(sp)
            paths.append(p)
    return paths


def _hot_reload_snapshot(paths):
    snap = {}
    for p in paths:
        try:
            st = p.stat()
            snap[str(p)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[str(p)] = None
    return snap


def _hot_reload_changed(paths, baseline):
    if os.environ.get(HOT_RELOAD_ENV) == "0":
        return False
    return _hot_reload_snapshot(paths) != baseline


def _hot_reload_syntax_ok(paths):
    for p in paths:
        try:
            source = p.read_text(encoding="utf-8")
            compile(source, str(p), "exec")
        except (OSError, SyntaxError, ValueError) as err:
            print(f"[acp hot-reload] skipped due to invalid {p.name}: {err}", file=sys.stderr)
            return False
    return True


def _execv_self():
    sys.stdout.flush()
    sys.stderr.flush()
    script = str(Path(__file__).resolve())
    os.execv(sys.executable, [sys.executable, script, *sys.argv[1:]])


class _StdinLineReader:
    """Unbuffered fd-0 line reader whose unread remainder can be serialized across os.execv."""

    def __init__(self, initial_bytes=b""):
        self.buf = bytearray(initial_bytes)
        self.eof = False

    def readline(self):
        while True:
            nl = self.buf.find(b"\n")
            if nl != -1:
                line = bytes(self.buf[: nl + 1])
                del self.buf[: nl + 1]
                return line.decode("utf-8", errors="replace")
            if self.eof:
                if self.buf:
                    line = bytes(self.buf)
                    self.buf.clear()
                    return line.decode("utf-8", errors="replace")
                return ""
            chunk = os.read(0, 65536)
            if not chunk:
                self.eof = True
            else:
                self.buf.extend(chunk)


def _save_hot_state(agent, pending_line, remainder_bytes):
    payload = {
        "agent": agent.export_hot_state(),
        "pending_line": pending_line,
        "remainder_b64": base64.b64encode(remainder_bytes).decode("ascii") if remainder_bytes else "",
    }
    fd, path = tempfile.mkstemp(prefix="gemini-acp-hot-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _load_hot_state():
    path = os.environ.pop(HOT_STATE_ENV, None)
    if not path:
        return None
    try:
        raw = Path(path).read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, ValueError):
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _dispatch_json_line(agent, line):
    request = None
    try:
        request = json.loads(line)
        agent.dispatch(request, async_dispatch=True)
    except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
        if isinstance(request, dict) and "id" in request:
            agent.error(request["id"], str(error))


def run():
    if sys.argv[1:] == ["--watch-daemon"]:
        return run_watch_daemon()
    if len(sys.argv) == 3 and sys.argv[1] == "--default-folder":
        try:
            server.send({"status": "ready", "default_shared_folder": server.set_default_shared_folder(sys.argv[2])})
        except (OSError, ValueError) as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0
    if sys.argv[1:] == ["--folders"] or (len(sys.argv) in {2, 3} and sys.argv[1] == "--discover"):
        try:
            if sys.argv[1] == "--folders":
                result = server.call("gemini_list_shared_folders", {})
            else:
                result = server.call("gemini_discover_tasks", {"limit": int(sys.argv[2])} if len(sys.argv) == 3 else {})
            server.send(result)
            return 0 if result["status"] == "ready" else 1
        except (OSError, ValueError, RuntimeError) as error:
            print(str(error), file=sys.stderr)
            return 1
    if sys.argv[1:] == ["--bind"]:
        item = server.call("gemini_bind_conversation", {})
        item.pop("messages", None)
        server.send(item)
        return 0 if item.get("binding_id") else 1
    if len(sys.argv) == 4 and sys.argv[1] == "--recover-turn":
        binding, task_id = sys.argv[2:]
        try:
            thread = THREAD_PREFIX + binding
            if not BINDING_ID.fullmatch(binding) or t3_active_task(thread) != task_id:
                raise ValueError("The specified task is not the active turn of this T3 Code thread.")
            with server.read_journal() as db:
                item = server.read_task(db, task_id)
                if not item or item.get("binding_id") != binding:
                    raise ValueError("The specified task does not belong to this Gemini binding.")
            result = server.get_result(task_id, force_lookup=True)
            if result["status"] == "conversation_not_found":
                result = recover_t3_turn(thread, binding, task_id, retry_blocked=True)
            server.send({key: value for key, value in result.items()
                         if key in {"status", "code", "detail", "phase", "task_id"}})
            return 0 if result["status"] in TRACKING_STATES | {"completed"} else 1
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
    if len(sys.argv) == 3 and sys.argv[1] in {"--watch", "--watch-once", "--unwatch", "--status"}:
        try:
            action, session = sys.argv[1:]
            if action == "--status":
                server.send(t3_status(session))
            else:
                watch(action, session)
                if action == "--watch":
                    print(f"Auto-sync enabled for {session}.")
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0
    agent = Agent()
    watch_paths = _hot_reload_watch_paths()
    watch_baseline = _hot_reload_snapshot(watch_paths)
    hot_state = _load_hot_state()
    initial_remainder = b""
    if isinstance(hot_state, dict):
        agent.import_hot_state(hot_state.get("agent"))
        rem_b64 = hot_state.get("remainder_b64") or ""
        if rem_b64:
            with contextlib.suppress(ValueError):
                initial_remainder = base64.b64decode(rem_b64)
        pending_line = hot_state.get("pending_line")
        if isinstance(pending_line, str) and pending_line:
            _dispatch_json_line(agent, pending_line)
    reader = _StdinLineReader(initial_bytes=initial_remainder)
    while True:
        line = reader.readline()
        if not line:
            break
        if (
            _hot_reload_changed(watch_paths, watch_baseline)
            and agent.is_idle()
            and _hot_reload_syntax_ok(watch_paths)
        ):
            try:
                state_path = _save_hot_state(agent, line, bytes(reader.buf))
                os.environ[HOT_STATE_ENV] = state_path
                print(f"[acp hot-reload] execv pid={os.getpid()}", file=sys.stderr)
                _execv_self()
            except OSError as err:
                print(f"[acp hot-reload] failed: {err}", file=sys.stderr)
                os.environ.pop(HOT_STATE_ENV, None)
        _dispatch_json_line(agent, line)
    return 0


def watch_daemon_plist():
    return Path.home() / "Library/LaunchAgents" / f"{WATCH_LABEL}.plist"


def watch_path(session):
    return Path.home() / "Library/LaunchAgents" / f"local.gemini-desktop-bridge.sync.{session}.plist"


def is_watched(session):
    if watch_path(session).exists():
        return True
    try:
        with server.read_journal() as db:
            if db is not None:
                row = db.execute("SELECT 1 FROM watch WHERE binding_id=?", (session,)).fetchone()
                return row is not None
    except sqlite3.Error:
        pass
    return False


def add_watch(session, mode="manual"):
    if not BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    if mode not in {"manual", "detached"}:
        raise ValueError(f"Unsupported watch mode: {mode}")
    now = time.time()
    with server.journal(wait_seconds=4) as db, db:
        db.execute(
            "INSERT INTO watch (binding_id, mode, created_at, last_checked_at, last_changed_at, next_check_at) "
            "VALUES (?, ?, ?, 0, ?, 0) "
            "ON CONFLICT(binding_id) DO UPDATE SET "
            "mode = CASE WHEN watch.mode = 'manual' THEN 'manual' ELSE excluded.mode END, "
            "next_check_at = 0",
            (session, mode, now, now),
        )


def remove_watch(session):
    if not BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    removed = False
    with server.journal(wait_seconds=4) as db, db:
        cursor = db.execute("DELETE FROM watch WHERE binding_id=?", (session,))
        removed = cursor.rowcount > 0
    legacy = watch_path(session)
    if legacy.exists() or legacy.is_symlink():
        label = "local.gemini-desktop-bridge.sync." + session
        domain = f"gui/{os.getuid()}"
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        with contextlib.suppress(OSError):
            legacy.unlink()
        removed = True
    return removed


def list_watches():
    try:
        with server.read_journal() as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT binding_id, mode, created_at, last_checked_at, last_changed_at, next_check_at "
                "FROM watch ORDER BY next_check_at ASC, created_at ASC"
            ).fetchall()
    except sqlite3.Error:
        return []
    return [
        {
            "binding_id": row[0],
            "mode": row[1],
            "created_at": row[2],
            "last_checked_at": row[3],
            "last_changed_at": row[4],
            "next_check_at": row[5],
        }
        for row in rows
    ]


def manual_backoff_seconds(idle_seconds):
    if idle_seconds < 60:
        return 8
    if idle_seconds < 300:
        return 15
    if idle_seconds < 900:
        return 30
    return 60


def rotate_auto_sync_log(path):
    try:
        if path.stat().st_size > AUTO_SYNC_LOG_MAX_BYTES:
            rotated = path.with_name(path.name + ".1")
            with contextlib.suppress(OSError):
                rotated.unlink()
            path.replace(rotated)
    except OSError:
        pass


def log_auto_sync(message):
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    log_file = server.SUPPORT / "auto-sync.log"
    rotate_auto_sync_log(log_file)
    stamp = datetime.now(timezone.utc).isoformat()
    try:
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except OSError:
        print(message, file=sys.stderr)


def ensure_watch_daemon():
    plist = watch_daemon_plist()
    plist.parent.mkdir(parents=True, exist_ok=True)
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    data = plistlib.dumps({
        "Label": WATCH_LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--watch-daemon"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardErrorPath": str(server.SUPPORT / "auto-sync.stderr.log"),
    })
    changed = not plist.is_file() or plist.read_bytes() != data
    if changed:
        pending = plist.with_suffix(".plist.tmp")
        pending.write_bytes(data)
        pending.replace(plist)
    domain = f"gui/{os.getuid()}"
    loaded = subprocess.run(["/bin/launchctl", "print", f"{domain}/{WATCH_LABEL}"], capture_output=True).returncode == 0
    if loaded and changed:
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{WATCH_LABEL}"], capture_output=True)
        loaded = False
    if not loaded:
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(plist)], check=True)
    else:
        subprocess.run(["/bin/launchctl", "kickstart", f"{domain}/{WATCH_LABEL}"], capture_output=True)


def stop_watch_daemon_if_empty():
    if list_watches():
        return
    plist = watch_daemon_plist()
    domain = f"gui/{os.getuid()}"
    subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{WATCH_LABEL}"], capture_output=True)
    with contextlib.suppress(OSError):
        plist.unlink()


def watch(action, session):
    if remote_mode() and not os.environ.get("GEMINI_BRIDGE_REMOTE_URL", "").strip():
        raise ValueError("Automatic T3 sync in remote mode requires GEMINI_BRIDGE_REMOTE_URL, or use /sync in the ACP session.")
    if not BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    if action == "--unwatch":
        if not remove_watch(session):
            raise ValueError(f"Auto-sync is not enabled for {session}.")
        stop_watch_daemon_if_empty()
        return
    if action == "--watch":
        t3_status(session)
        add_watch(session, mode="manual")
        ensure_watch_daemon()
        return
    watch_once(session)


def get_host_adapter():
    return host_adapter.select_adapter(
        remote=remote_mode(),
        userdata_fn=t3_userdata,
        resolve_thread_fn=resolve_t3_thread_id,
        watch_pid_fn=is_watched,
    )


def t3_status(session):
    if not BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    adapter = get_host_adapter()
    if adapter.is_remote():
        return adapter.thread_status(session)
    database = t3_userdata() / "statev2.sqlite"
    thread = resolve_t3_thread_id(session)
    if database.is_file():
        try:
            with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
                row = db.execute(
                    "SELECT provider_instance_id, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id=?",
                    (thread,),
                ).fetchone()
                if row is None or row[1] is not None or row[0] != "gemini-desktop-bridge":
                    raise ValueError("Import this binding into the Gemini Desktop Bridge provider in T3 Code first.")
                run_row = db.execute(
                    "SELECT status FROM orchestration_v2_projection_runs WHERE thread_id=? "
                    "ORDER BY CASE WHEN status IN ('preparing', 'queued', 'starting', 'running', 'waiting') "
                    "THEN 0 ELSE 1 END, ordinal DESC LIMIT 1",
                    (thread,),
                ).fetchone()
                status = run_row[0] if run_row and isinstance(run_row[0], str) else "idle"
                return {
                    "binding_id": session,
                    "t3_status": status,
                    "running": status in {"preparing", "queued", "starting", "running", "waiting"},
                    "auto_sync": is_watched(session),
                }
        except (OSError, sqlite3.Error):
            pass
    shown = subprocess.run([T3, "thread", "show", thread, "--json"], check=True, capture_output=True, timeout=12)
    details = json.loads(shown.stdout)["thread"]
    if details["providerInstanceId"] != "gemini-desktop-bridge" or details["threadId"] != thread:
        raise ValueError("Import this binding into the Gemini Desktop Bridge provider in T3 Code first.")
    status = details["status"]
    return {"binding_id": session, "t3_status": status,
            "running": status in {"preparing", "queued", "starting", "running", "waiting"},
            "auto_sync": is_watched(session)}


def watch_once(session):
    if not remote_mode() and _bridge_locks_busy():
        return "busy_yield"
    with (server.SUPPORT / (session + ".sync.lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy_yield"
        return sync_if_changed(session)


def fallback_t3_cli():
    for candidate in (
        Path("/Applications/T3 Code.app/Contents/Resources/bin/t3"),
        Path("/Applications/T3 Code (Beta).app/Contents/Resources/bin/t3"),
        Path.home() / "Applications/T3 Code.app/Contents/Resources/bin/t3",
        Path.home() / "Applications/T3 Code (Beta).app/Contents/Resources/bin/t3",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("t3")
    if found and Path(found) != T3:
        return Path(found)
    return None


def run_t3_cli(*args, timeout=12):
    try:
        return subprocess.run([T3, *args], check=True, capture_output=True, timeout=timeout)
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.returncode != 127:
            raise
        alt = fallback_t3_cli()
        if alt is None or alt == T3:
            raise
        return subprocess.run([alt, *args], check=True, capture_output=True, timeout=timeout)


def sync_if_changed(session):
    status_info = t3_status(session)
    if status_info["running"]:
        return "busy"
    thread = resolve_t3_thread_id(session) or (THREAD_PREFIX + session)
    if remote_mode():
        import urllib.error
        try:
            remote_info = _remote_api_get(f"/v1/sessions/{session}")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return "idle"
            raise
        if remote_info is None:
            raise ValueError("Automatic T3 sync in remote mode requires GEMINI_BRIDGE_REMOTE_URL, or use /sync in the ACP session.")
        latest = remote_info.get("latest_task") or {}
        if latest.get("status") == "completed" and not latest.get("acp_delivered"):
            if not t3_status(session)["running"]:
                run_t3_cli("thread", "send", thread, f"/sync {latest['task_id']}")
                return "detached_dispatched"
        if latest.get("status") in TRACKING_STATES:
            return "detached_waiting"
        if remote_info.get("unsynced_count", 0) > 0 and remote_info.get("last_role") == "assistant":
            if not t3_status(session)["running"]:
                run_t3_cli("thread", "send", thread, "/sync")
                return "changed"
        return "idle"
    with server.read_journal() as db:
        pending_reply = detached_task(db, session) if db is not None else None
        latest = latest_acp_task(db, session)
        if latest and latest["status"] == "not_submitted":
            return "idle"
    if pending_reply:
        task_id = pending_reply["task_id"]
        if server.daemon_socket_path().exists():
            ping = server.daemon_ping(timeout=1.0)
            if isinstance(ping, dict) and (
                (ping.get("queued") or 0) >= 3 or (ping.get("ax_backoff_s") or 0) > 0
            ):
                return "detached_waiting"
        observed = server.get_result(task_id, use_watch_snapshot=True)
        if observed["status"] == "completed" and not t3_status(session)["running"]:
            run_t3_cli("thread", "send", thread, f"/sync {task_id}")
            return "detached_dispatched"
        if observed["status"] in server.TERMINAL | {"timed_out"}:
            with server.journal(wait_seconds=4) as db:
                task = server.read_task(db, task_id)
                if task and task.get("acp_track_detached"):
                    task.pop("acp_track_detached", None)
                    server.save(db, task)
        else:
            return "detached_waiting"
    if server.daemon_socket_path().exists():
        ping = server.daemon_ping(timeout=1.0)
        if isinstance(ping, dict) and (
            (ping.get("queued") or 0) >= 3 or (ping.get("ax_backoff_s") or 0) > 0
        ):
            return "busy"
    item = server.read_conversation(session, follow_sidebar=True, budget=server.BOUND_READ_SECONDS, wait_seconds=4)
    with server.journal(wait_seconds=4) as db:
        stored = server.binding(db, session)
        messages = stored["messages"]
        changed = (item["status"] == "ready" and "sync_cursor" in stored and messages != stored["sync_cursor"]
                   and messages and messages[-1]["role"] == "assistant")
        if changed and not unsynced_messages(db, session, stored["sync_cursor"], messages,
                                             recovered_tail=stored.get("sync_tail_recovered", False)):
            stored["sync_cursor"] = messages
            stored.pop("sync_tail_recovered", None)
            server.save_conversation(db, stored)
            changed = False
        if not changed and item["status"] in {"accessibility_required", "helper_timeout", "helper_launch_failed"}:
            raise RuntimeError(item.get("detail") or item["status"])
    if changed:
        run_t3_cli("thread", "send", thread, "/sync")
        return "changed"
    return "idle"


def update_watch_schedule(session, *, checked_at, next_check_at, changed_at=None):
    with server.journal(wait_seconds=4) as db, db:
        if changed_at is not None:
            db.execute(
                "UPDATE watch SET last_checked_at=?, last_changed_at=?, next_check_at=? WHERE binding_id=?",
                (checked_at, changed_at, next_check_at, session),
            )
        else:
            db.execute(
                "UPDATE watch SET last_checked_at=?, next_check_at=? WHERE binding_id=?",
                (checked_at, next_check_at, session),
            )


def reconcile_sidebar_bindings(sidebar_state, now):
    """Compare Bridge Daemon sidebar-status with T3 Code native thread status for all visible bound conversations.

    Dispatches `t3 thread send <thread> /sync` once per Gemini running/attention episode (so T3 enters
    native in_progress/waiting state) and once upon transitioning from running/attention to settled
    (so completed replies are delivered even if the user detached earlier).
    """
    if remote_mode() or not server.daemon_socket_path().exists():
        return
    if _bridge_locks_busy():
        return
    sb = server.invoke_daemon("sidebar-status", 2)
    if not isinstance(sb, dict) or sb.get("status") != "ready":
        return
    if (sb.get("queued") or 0) >= 3 or (sb.get("ax_backoff_s") or 0) > 0:
        return
    entries = sb.get("entries") or []
    if not entries:
        return
    conv_to_binding = {}
    with server.read_journal() as db:
        if db is None:
            return
        rows = db.execute("SELECT id, item FROM conversation").fetchall()
        for row in rows:
            try:
                data = json.loads(row[1])
            except (TypeError, ValueError):
                continue
            cid = data.get("conversation_id")
            if isinstance(cid, str) and cid:
                conv_to_binding[cid] = row[0]
                conv_to_binding[cid.split("sidebar.conversation.", 1)[-1]] = row[0]
    active_statuses = {"running", "generating", "attention"}
    prev_statuses = sidebar_state.setdefault("prev_status", {})
    dispatched_running = sidebar_state.setdefault("dispatched_running", set())
    cooldowns = sidebar_state.setdefault("cooldowns", {})
    for entry in entries:
        raw_id = str(entry.get("id") or "")
        canon_id = raw_id.split("sidebar.conversation.", 1)[-1]
        binding = conv_to_binding.get(raw_id) or conv_to_binding.get(canon_id)
        if not binding:
            continue
        sb_status = str(entry.get("status") or "")
        prev = prev_statuses.get(binding)
        prev_statuses[binding] = sb_status
        is_active = sb_status in active_statuses
        was_active = prev in active_statuses
        if not is_active:
            dispatched_running.discard(binding)
        if now < cooldowns.get(binding, 0.0):
            continue
        try:
            st = t3_status(binding)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError):
            continue
        if st.get("running"):
            continue
        if sb_status == "attention" and st.get("t3_status") in {"failed", "error"}:
            dispatched_running.add(binding)
            continue
        thread = resolve_t3_thread_id(binding, persist=False) or (THREAD_PREFIX + binding)
        if is_active and binding not in dispatched_running:
            dispatched_running.add(binding)
            cooldowns[binding] = now + 45.0
            try:
                run_t3_cli("thread", "send", thread, "/sync")
                log_auto_sync(f"sidebar_reconcile dispatched /sync for active {binding} (gemini={sb_status}, t3={st.get('t3_status')})")
            except (OSError, subprocess.SubprocessError) as err:
                log_auto_sync(f"sidebar_reconcile send failed for {binding}: {err}")
        elif was_active and not is_active:
            cooldowns[binding] = now + 20.0
            try:
                outcome = watch_once(binding)
                if outcome in {"changed", "detached_dispatched"}:
                    log_auto_sync(f"sidebar_reconcile synced settled {binding} ({outcome})")
            except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as err:
                log_auto_sync(f"sidebar_reconcile settle check failed for {binding}: {err}")


def run_watch_daemon():
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    lock_path = server.SUPPORT / "watch-daemon.lock"
    watch_paths = _hot_reload_watch_paths()
    watch_baseline = _hot_reload_snapshot(watch_paths)
    should_hot_reload = False
    with lock_path.open("a") as lock:
        acquired = False
        for _ in range(15):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                time.sleep(0.2)
        if not acquired:
            return 0

        stop_event = threading.Event()
        previous_term = signal.getsignal(signal.SIGTERM)
        previous_int = signal.getsignal(signal.SIGINT)

        def request_stop(_signum, _frame):
            stop_event.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        previous_errors = {}
        error_streaks = {}
        sidebar_state = {}
        last_sidebar_reconcile = 0.0
        try:
            log_auto_sync(f"Watch daemon started pid={os.getpid()}")
            while not stop_event.is_set():
                if _hot_reload_changed(watch_paths, watch_baseline) and _hot_reload_syntax_ok(watch_paths):
                    log_auto_sync(f"Watch daemon hot-reloading pid={os.getpid()}")
                    should_hot_reload = True
                    break
                now = time.time()
                if not remote_mode() and now - last_sidebar_reconcile >= 5.0:
                    last_sidebar_reconcile = now
                    with contextlib.suppress(Exception):
                        reconcile_sidebar_bindings(sidebar_state, now)
                watches = list_watches()
                if not watches and remote_mode():
                    log_auto_sync("Watch daemon exiting: no active watches")
                    return 0
                now = time.time()
                earliest_next = now + 5.0
                for entry in watches:
                    if stop_event.is_set():
                        break
                    binding = entry["binding_id"]
                    mode = entry["mode"]
                    if now < entry["next_check_at"]:
                        earliest_next = min(earliest_next, entry["next_check_at"])
                        continue
                    try:
                        if mode == "detached":
                            status = t3_status(binding)
                            with server.read_journal() as db:
                                pending_reply = detached_task(db, binding) if db is not None else None
                            if not status["running"] and pending_reply is None:
                                remove_watch(binding)
                                previous_errors.pop(binding, None)
                                error_streaks.pop(binding, None)
                                continue
                            outcome = watch_once(binding)
                            next_at = time.time() + (5.0 if outcome == "busy_yield" else 3.0)
                            update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                            earliest_next = min(earliest_next, next_at)
                        else:
                            outcome = watch_once(binding)
                            now_after = time.time()
                            if outcome == "busy_yield":
                                next_at = now_after + 5.0
                                update_watch_schedule(binding, checked_at=now_after, next_check_at=next_at)
                            elif outcome == "changed":
                                next_at = now_after + 8.0
                                update_watch_schedule(
                                    binding, checked_at=now_after, changed_at=now_after, next_check_at=next_at
                                )
                            else:
                                baseline = entry["last_changed_at"] or entry["created_at"]
                                idle = max(0.0, now_after - baseline)
                                next_at = now_after + manual_backoff_seconds(idle)
                                update_watch_schedule(binding, checked_at=now_after, next_check_at=next_at)
                            earliest_next = min(earliest_next, next_at)
                        previous_errors.pop(binding, None)
                        error_streaks.pop(binding, None)
                    except ValueError as error:
                        detail = str(error)
                        if mode == "detached" and "Import this binding" in detail:
                            remove_watch(binding)
                            previous_errors.pop(binding, None)
                            error_streaks.pop(binding, None)
                            continue
                        if previous_errors.get(binding) != detail:
                            log_auto_sync(f"{binding}: {detail}")
                            previous_errors[binding] = detail
                        next_at = time.time() + 60.0
                        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error):
                            update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                        earliest_next = min(earliest_next, next_at)
                    except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                        detail = str(error)
                        streak = error_streaks.get(binding, 0) + 1
                        error_streaks[binding] = streak
                        if previous_errors.get(binding) != detail:
                            log_auto_sync(f"{binding}: {detail}")
                            previous_errors[binding] = detail
                        if "Accessibility" in detail or "accessibility_required" in detail:
                            backoff = min(300.0, 60.0 * streak)
                        elif "bridge is busy" in detail.lower():
                            backoff = min(60.0, 10.0 * streak)
                        else:
                            backoff = min(120.0, 15.0 * streak)
                        next_at = time.time() + backoff
                        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error):
                            update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                        earliest_next = min(earliest_next, next_at)
                sleep_for = max(0.5, min(5.0, earliest_next - time.time()))
                stop_event.wait(sleep_for)
            if not should_hot_reload:
                log_auto_sync("Watch daemon stopped")
                return 0
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
    if should_hot_reload:
        _execv_self()
    return 0


if __name__ == "__main__":
    sys.exit(run())
