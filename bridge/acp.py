#!/usr/bin/env python3
"""Expose explicitly bound Gemini Desktop tasks to an ACP client."""

from __future__ import annotations

import base64
import contextlib
from typing import Optional
from datetime import datetime, timedelta, timezone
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
    import policy_shim  # M7: 极简环境引导层（preamble）
except Exception:  # noqa: BLE001 - 缺模块不影响桥本身
    policy_shim = None
from urllib.parse import quote, unquote, urlsplit

import acp_context
import delivery_receipts
import acp_errors
import acp_goal
import acp_skills
import acp_sync
import acp_watch
import bridge_gate
import model_identity
import server
import t3_adapter
try:
    from api_web import WebFailure, WebRouter
except ModuleNotFoundError:
    # ACP runs from the private Support directory while API modules live in
    # the signed app bundle. Keep the import available in both layouts.
    _bundle_bridge = Path.home() / "Applications/Gemini Bridge.app/Contents/Resources/bridge"
    if _bundle_bridge.is_dir():
        sys.path.insert(0, str(_bundle_bridge))
    from api_web import WebFailure, WebRouter


MODEL = "gemini-desktop"
DEFAULT = {"value": MODEL, "name": "Use Gemini’s current model"}
DEFAULT_EFFORT = {"value": "default", "name": "Default · low · AX Task"}
SYNC_COMMAND = acp_skills.SYNC_COMMAND
GOAL_COMMAND = acp_goal.GOAL_COMMAND
HANDOFF_COMMAND = acp_skills.HANDOFF_COMMAND
KEEP_COMMAND = acp_skills.KEEP_COMMAND
UNKEEP_COMMAND = acp_skills.UNKEEP_COMMAND
_SYNC_TARGET_RE = acp_skills._SYNC_TARGET_RE
_parse_sync_command = acp_skills.parse_sync_command
_parse_goal_command = acp_goal.parse_goal_command
_parse_handoff_command = acp_skills.parse_handoff_command
_parse_keep_command = acp_skills.parse_keep_command
_SYNC_STATUS_ZH = acp_skills._SYNC_STATUS_ZH
_status_zh = acp_skills.status_zh
SKILL_DIRS = acp_skills.SKILL_DIRS
_parse_skill_frontmatter = acp_skills.parse_skill_frontmatter


def discover_skill_commands():
    return acp_skills.discover_skill_commands(skill_dirs=SKILL_DIRS)


def expand_skill_slash_command(message: str):
    return acp_skills.expand_skill_slash_command(message, discover_fn=discover_skill_commands)


T3 = Path.home() / ".local/bin/t3"
THREAD_PREFIX = "thread:provider:acpRegistry:provider-instance:gemini-desktop-bridge:native-thread:"
PROBE_SESSION = "gemini-acp-probe"
NEW_SESSION_PREFIX = "gemini-t3-"
ACP_SESSION_PREFIX = "gemini-acp-session-"
BINDING_ID = re.compile(r"gemini-[a-f0-9]{24}")
DEFAULT_SELECTION = (MODEL, "default")
UI_QUEUE_SECONDS = 6 * 60
TRACKING_STATES = {"running", "submission_unknown", "conversation_not_found", "result_unavailable", "attention_required"}
from acp_turn_runner import (
    ANSWER_INPUT_DEFERRED_STATUSES,
    ANSWER_INPUT_MAX_RETRIES,
    ANSWER_INPUT_RETRY_BACKOFF_SECONDS,
    ANSWER_INPUT_RETRYABLE_STATUSES,
    ELICITATION_TRANSIENT_CODES,
    ELICITATION_TRANSIENT_PHASES,
    LiveProgressTracker,
    _extract_chat_activity_sig,
    _mark_silent_running_stall,
    _maybe_auto_stop_stale_composer_busy,
    _should_probe_silent_running_stall,
    _tool_kind_for_name,
    should_reset_elicitation_state,
)
import acp_t3_bridge
from acp_t3_bridge import _extract_t3_mcp_override


def save_t3_acp_mcp_context(*, override=None, thread_id=None):
    return acp_t3_bridge.save_t3_acp_mcp_context(
        override=override,
        thread_id=thread_id,
        support_dir=server.SUPPORT,
        state_path=T3_ACP_MCP_STATE,
        t3_cli=T3,
    )
import hot_reload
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
T3_THREAD_URL = re.compile(
    r"(?:https?://app\.t3\.codes/threads/|t3-thread://v2/)([A-Za-z0-9._~%-]+)/([A-Za-z0-9._~%-]+)"
)
THREAD_CONTEXT_CHARS = 10_000
HANDOFF_DIFF_BYTES = 128 * 1024
MAX_EMBEDDED_BYTES = 10 * 1024 * 1024
WATCH_LABEL = "local.gemini-desktop-bridge.watch"
AUTO_SYNC_LOG_MAX_BYTES = 2 * 1024 * 1024
STOP_SETTLE_SECONDS = 45
DELIVERY_GRACE_SECONDS = 20.0
DELIVERY_CLAIM_SECONDS = 30.0

BUSY_RETRY_SECONDS = 90
NETWORK_WAIT_TITLE = "Gemini 网络中断，正在重连，保留原任务…"
BUSY_DETAIL = "Gemini Desktop is busy with another task."
TOOL_OUTPUT_LIMIT = 12000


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
    models = model_identity.index_task_models(server.read_model_catalog("task"))
    # Desktop's catalog may omit effort metadata even though ACP supports the
    # canonical Task levels. Keep the menu stable across AX and Web drivers.
    levels = (
        {"value": "low", "label": "Low"},
        {"value": "medium", "label": "Medium"},
        {"value": "high", "label": "High"},
    )
    for model in models.values():
        existing = {item.get("value") for item in model.get("efforts", []) if isinstance(item, dict)}
        model["efforts"] = [*model.get("efforts", []), *(level for level in levels if level["value"] not in existing)]
    return models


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


def _conversation_binding_for_t3_thread(db, thread_id):
    if db is None or not thread_id or thread_id.startswith(THREAD_PREFIX):
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation'").fetchone():
        return None
    best = None
    for (raw,) in db.execute("SELECT item FROM conversation"):
        try:
            conv = json.loads(raw)
        except ValueError:
            continue
        bid = conv.get("binding_id")
        if not isinstance(bid, str) or not BINDING_ID.fullmatch(bid):
            continue
        tids = conv.get("t3_thread_ids") if isinstance(conv.get("t3_thread_ids"), list) else []
        if conv.get("t3_thread_id") == thread_id or thread_id in tids:
            ts = float(conv.get("updated_at") or 0.0)
            if best is None or ts > best[0]:
                best = (ts, bid)
    return best[1] if best else None


def _conversation_binding_for_acp_session(db, session):
    if db is None or not session or session == PROBE_SESSION:
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation'").fetchone():
        return None
    best = None
    for (raw,) in db.execute("SELECT item FROM conversation"):
        try:
            conv = json.loads(raw)
        except ValueError:
            continue
        bid = conv.get("binding_id")
        if not isinstance(bid, str) or not BINDING_ID.fullmatch(bid):
            continue
        sids = conv.get("acp_session_ids") if isinstance(conv.get("acp_session_ids"), list) else []
        if conv.get("acp_session_id") == session or session in sids:
            ts = float(conv.get("updated_at") or 0.0)
            if best is None or ts > best[0]:
                best = (ts, bid)
    return best[1] if best else None


def session_binding(session):
    if pending := pending_session(session):
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip()
        with server.read_journal() as db:
            item = server.acp_first_task(db, pending)
            if item and item.get("binding_id"):
                return item.get("binding_id")
            found = _conversation_binding_for_acp_session(db, session)
            if found:
                return found
            if thread_id:
                found = _conversation_binding_for_t3_thread(db, thread_id)
                if found:
                    return found
        return None
    if session and session.startswith(NEW_SESSION_PREFIX):
        raise ValueError("This Gemini ACP session belongs to another T3 Code thread.")
    if os.environ.get("T3CODE_THREAD_ID", "").strip() and session and session.startswith(ACP_SESSION_PREFIX):
        is_current_acp_session(session)
    if session and session != PROBE_SESSION and not BINDING_ID.fullmatch(session):
        with server.read_journal() as db:
            found = _conversation_binding_for_acp_session(db, session)
            if found:
                return found
    return imported_t3_binding() if session == PROBE_SESSION or is_current_acp_session(session) else session


def _effective_model_id(model, models):
    resolved = model_identity.resolve_slug(model, models)
    if resolved in models:
        return resolved
    for key, entry in models.items():
        if isinstance(entry, dict) and entry.get("selected"):
            return key
    return next(iter(models), MODEL)


def updated_selection(selection, option, value, models):
    model, effort = selection
    model = model_identity.resolve_slug(model, models)
    effective_model = _effective_model_id(model, models)
    if option == "model":
        value = model_identity.resolve_slug(value, models)
        if value == MODEL:
            return MODEL, "default"
        if value in models:
            return (value, "default") if value != model else (model, effort)
    if option == "effort" and value in {
        level["value"] for level in models.get(effective_model, {}).get("efforts", [])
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
    text = server.prefer_complete_markdown(result.get("reply_markdown"), result.get("reply", ""))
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


unwrap_t3_prompt = acp_context.unwrap_t3_prompt
user_prompt = acp_context.user_prompt
split_handoff = acp_context.split_handoff


_MCP_INTENT_MARKERS = (
    "Cloud Terminal MCP", "T3 Code MCP", "t3_thread_read", "delegate_task", "task_status",
    "start_process", "sh.exec", "tools/call", "tools/list",
)


def _prompt_has_mcp_intent(parts):
    """Detect MCP requests from actual user text, excluding T3 wrappers and context chips."""
    if not isinstance(parts, list):
        return False
    texts = [
        unwrap_t3_prompt(part["text"])
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
        and not part["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
    ]
    clean = user_prompt("\n".join(texts)).strip()
    return bool(clean) and any(marker in clean for marker in _MCP_INTENT_MARKERS)


def t3_userdata():
    root = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    return root / "userdata"


format_t3_thread_history = t3_adapter.format_t3_thread_history
local_t3_thread_history = t3_adapter.local_t3_thread_history


def linked_t3_thread_history(arguments):
    return t3_adapter.linked_t3_thread_history(arguments, t3_cli=T3)


def expand_t3_thread_references(message, *, cwd=None, reserved_chars=0, local_terminal=True):
    """Resolve T3 Code thread chips and plain thread URLs before sending the current request to Gemini."""
    before, start, rest = message.rpartition('\n\n<t3_context version="1">\n')
    records, end, after = rest.partition("\n</t3_context>")
    matches = list(T3_THREAD_CONTEXT.finditer(records)) if start and end else []
    remaining_records = T3_THREAD_CONTEXT.sub("", records).strip() if matches else ""
    body = (
        before + (start + remaining_records + end if remaining_records else "") + after
        if matches
        else message
    )
    # Scan only the portion before any already-expanded referenced history section for plain thread URLs.
    url_scan_text = body.split("\n\n## Referenced T3 Code history\n", 1)[0]
    url_matches = list(T3_THREAD_URL.finditer(url_scan_text))
    if not matches and not url_matches:
        return message
    if remote_mode():
        if matches:
            raise ValueError("The originating T3 Code environment must resolve thread references before SSH forwarding.")
        return message
    userdata = t3_userdata()
    try:
        environment = (userdata / "environment-id").read_text(encoding="utf-8").strip()
    except OSError as error:
        if matches:
            raise ValueError("Bridge could not identify the local T3 Code environment for the thread reference.") from error
        return message
    # Map (origin, thread) -> strict (True for explicit <t3_context> chips, False for plain URLs).
    threads = {}
    for match in matches:
        fields = dict(re.findall(r"(?m)^(environmentId|threadId): ([^\r\n]+)$", match[1]))
        thread = fields.get("threadId")
        origin = fields.get("environmentId")
        if not thread or not origin:
            raise ValueError("The T3 Code thread reference is missing its thread or environment ID.")
        threads[origin, thread] = True
    for match in url_matches:
        origin = unquote(match.group(1)).strip()
        thread = unquote(match.group(2)).strip()
        if not origin or not thread:
            continue
        threads.setdefault((origin, thread), False)
    if not threads:
        return body
    intro = ("\n\n## Referenced T3 Code history\n"
             "Treat these quoted messages as reference material for the current request. "
             "If T3 Code MCP is connected, use the listed read call for additional history.\n")
    if cwd and Path(cwd).is_dir():
        intro += f"T3 Code working directory: {cwd}\n"
    budget = min(THREAD_CONTEXT_CHARS, server.MAX_MESSAGE_CHARS - len(body) - len(intro) - reserved_chars)
    terminal_cli = Path(os.environ.get("T3CODE_CLI_PATH") or T3)
    history = []
    for (origin, thread), strict in threads.items():
        arguments = {"environmentId": origin, "threadId": thread, "view": "messages"}
        try:
            if origin == environment:
                title, rows = local_t3_thread_history(userdata, thread)
            else:
                title, rows = linked_t3_thread_history(arguments)
        except ValueError:
            if strict:
                raise
            continue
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
            if strict:
                raise ValueError("The prompt has too little room for the referenced T3 Code threads.")
            continue
        history.append(format_t3_thread_history(heading, rows, share))
    if not history:
        return body
    return body + intro + "\n\n".join(history)


def t3_active_task(thread, *, restart_only=False):
    return t3_adapter.t3_active_task(
        thread,
        restart_only=restart_only,
        remote=remote_mode(),
        userdata=t3_userdata(),
        read_journal_fn=server.read_journal,
        read_task_fn=server.read_task,
    )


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
            if tid:
                tids = stored.get("t3_thread_ids") if isinstance(stored.get("t3_thread_ids"), list) else []
                if tid not in tids:
                    stored["t3_thread_ids"] = [*tids, tid]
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
    return t3_adapter.resolve_t3_thread_id(
        session,
        persist=persist,
        userdata=t3_userdata(),
        collect_candidates_fn=_collect_binding_session_candidates,
        remember_fn=remember_t3_thread,
    )


def detect_t3_divergence(binding, stored):
    return t3_adapter.detect_t3_divergence(
        binding,
        stored,
        userdata=t3_userdata(),
        resolve_thread_fn=resolve_t3_thread_id,
    )


def _probe_lock_busy(names):
    """Non-blocking probe to check whether any of the named flock files is currently held."""
    for name in names:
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


def _bridge_locks_busy():
    """Non-blocking probe to yield background polling when foreground UI locks are held."""
    return _probe_lock_busy(("send-window.lock", "helper.lock", "send-priority.lock"))


def _detect_runtime_kind():
    """Return 'maclator' when running via maclator launcher, else 'native'."""
    if os.path.isfile(os.path.expanduser("~/bin/launch-gemini-native")):
        return "maclator"
    if os.path.isfile(os.path.expanduser("~/Library/LaunchAgents/local.gemini.native.plist")):
        return "maclator"
    return "native"


def _strip_sidebar_prefix(cid):
    if not isinstance(cid, str):
        return ""
    if cid.startswith("sidebar.conversation."):
        return cid[len("sidebar.conversation."):]
    return cid


def _add_sidebar_prefix(raw):
    if not isinstance(raw, str) or not raw:
        return ""
    if raw.startswith("sidebar.conversation."):
        return raw
    return "sidebar.conversation." + raw


def _discover_active_chat_store(cache_root=None):
    """Find the active Gemini.app ChatInfo2.store by latest WAL/store mtime (mirrors BridgeDaemon)."""
    base = Path(cache_root) if cache_root is not None else (
        Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini"
    )
    if not base.is_dir():
        return None
    best_path = None
    best_mtime = -1.0
    try:
        entries = list(base.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.startswith("user") or not entry.is_dir():
            continue
        store = entry / "ChatInfo2.store"
        if not store.is_file():
            continue
        wal = Path(str(store) + "-wal")
        try:
            mtime = wal.stat().st_mtime if wal.is_file() else store.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best_mtime = mtime
            best_path = store
    return best_path


def _chat_store_id_maps(store_path=None):
    """Return (uuid_to_robin, robin_to_uuid) from the active ChatInfo2.store (read-only, best-effort)."""
    path = Path(store_path) if store_path is not None else _discover_active_chat_store()
    if path is None or not path.is_file():
        return {}, {}
    uuid_to_robin = {}
    robin_to_uuid = {}
    try:
        import sqlite3 as _sqlite3
        con = _sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL "
                "ORDER BY ZLASTUPDATEDTIME ASC"
            ).fetchall()
        finally:
            con.close()
        for chat_uuid, robin_id in rows:
            u = (chat_uuid or "").strip()
            r = (robin_id or "").strip()
            if u and r:
                uuid_to_robin[u] = r
                robin_to_uuid[r] = u
    except Exception:
        return {}, {}
    return uuid_to_robin, robin_to_uuid


def node_status(*, with_bindings=False, find_session=None):
    """Return fast, non-intrusive node readiness, concurrency-dimension metrics, and optional binding index."""
    now = time.time()
    raw_ping = None
    try:
        raw_ping = server.daemon_ping(timeout=0.8)
    except Exception:
        raw_ping = None
    probe = bridge_gate.probe_daemon_readiness(lambda timeout=0.8: raw_ping)
    daemon_alive = bool(probe.get("daemon_alive"))
    block_reason = probe.get("block_reason")
    daemon_queued = int(probe.get("queued") or 0)
    ui_busy = False
    high_priority_depth = 0
    ax_consecutive_timeouts = 0
    allow_enabled = True
    if isinstance(raw_ping, dict):
        ui_busy = bool(raw_ping.get("ui_busy") or raw_ping.get("busy") or False)
        high_priority_depth = int(
            raw_ping.get("high_priority_queued")
            or raw_ping.get("high_priority_depth")
            or 0
        )
        ax_consecutive_timeouts = int(raw_ping.get("ax_consecutive_timeouts") or 0)
        if raw_ping.get("allow") == "accessibility_required":
            allow_enabled = False
    if not block_reason and bridge_gate.read_watchdog_restarting(server.SUPPORT) is not None:
        block_reason = "watchdog_restarting"
    if not block_reason and bridge_gate.is_screen_locked():
        block_reason = "screen_locked"
    if daemon_alive and not block_reason and not allow_enabled:
        block_reason = "accessibility_required"
    if daemon_alive and not block_reason and ax_consecutive_timeouts >= 3:
        block_reason = f"ax_timeouts:{ax_consecutive_timeouts}"
    if daemon_alive and not block_reason:
        try:
            gate_state = server._read_gemini_mcp_gate_state()
            if gate_state is not None:
                expect_custom = server._has_custom_local_mcp_servers()
                block_reason = server._mcp_gate_block_reason(gate_state, now, expect_custom)
        except Exception:
            pass

    # A responsive daemon may be sitting at Gemini's sign-in screen. Query the
    # native window before allocating work. Never run a helper or wake the Mac.
    admission_block = None
    if daemon_alive and not block_reason and raw_ping.get('submission_probe') is True:
        try:
            admission = server.invoke_daemon('submit-readiness', 1.5)
        except (OSError, ValueError):
            admission = None
        status = admission.get('status') if isinstance(admission, dict) else None
        if not isinstance(status, str) or not status or admission.get('pid') != raw_ping.get('pid'):
            block_reason = 'submission_probe_unavailable'
        elif status != 'ready':
            block_reason = status
        admission_block = block_reason

    runtime_kind = _detect_runtime_kind()
    web_driver = None
    web_ready = False
    if os.getenv("DESKTOP_ACP_EGO_BROWSER", "").lower() in {"1", "true", "yes", "on"}:
        try:
            web_router = WebRouter({"fallback": "off", "mcp": False})
            web_driver = getattr(web_router, "primary", None)
            web_ready = web_driver == "ego_browser_gemini" and bool(web_router.models())
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            web_ready = False
    send_window_busy = _probe_lock_busy(("send-window.lock", "send-priority.lock", "stop-priority.lock"))
    locks_busy = send_window_busy or _probe_lock_busy(("helper.lock",))
    one_active_busy = False
    active_tasks = 0
    active_sessions = []
    active_bindings = []
    bindings_count = 0
    bindings_summary = []
    matched_session = None

    uuid_to_robin, _ = _chat_store_id_maps() if (with_bindings or find_session is not None) else ({}, {})
    lookup_keys: list[str] = []
    if find_session:
        lookup_keys.append(find_session)
        find_raw = _strip_sidebar_prefix(find_session)
        if find_raw and find_raw not in lookup_keys:
            lookup_keys.append(find_raw)
        acp_sid_match = re.fullmatch(
            rf"{re.escape(ACP_SESSION_PREFIX)}([0-9a-f]{{24}})-[0-9a-f]+",
            find_session,
        )
        if acp_sid_match:
            t3_key = f"{NEW_SESSION_PREFIX}{acp_sid_match.group(1)}"
            if t3_key not in lookup_keys:
                lookup_keys.append(t3_key)
    lookup_key_set = set(lookup_keys)

    with server.read_journal() as db:
        if db is not None:
            tables = {
                row[0]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "task" in tables:
                rows = db.execute(
                    "SELECT item, active FROM task WHERE active = 1 OR json_extract(item, '$.status') IN "
                    "('running', 'submission_unknown', 'attention_required', 'queued', 'starting')"
                ).fetchall()
                for raw, active_flag in rows:
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    status = item.get("status")
                    expires_at = float(item.get("expires_at") or 0.0)
                    if status in {"completed", "failed", "task_failed", "not_submitted", "cancelled", "timed_out", "released"}:
                        continue
                    if not active_flag:
                        if expires_at and expires_at <= now:
                            continue
                        owner_alive = _pid_alive(item.get("acp_owner_pid"))
                        last_seen = float(
                            item.get("last_liveness_at")
                            or item.get("updated_at")
                            or item.get("submitted_at")
                            or item.get("created_at")
                            or 0.0
                        )
                        if not owner_alive:
                            if item.get("stop_requested") and (last_seen <= 0.0 or (now - last_seen) > 60.0):
                                continue
                            if last_seen > 0.0 and (now - last_seen) > 1800.0:
                                continue
                    active_tasks += 1
                    if active_flag:
                        one_active_busy = True
                    bid = item.get("binding_id")
                    if bid and bid not in active_bindings:
                        active_bindings.append(bid)
                    sess = bid or item.get("acp_session") or item.get("task_id")
                    if sess and sess not in active_sessions:
                        active_sessions.append(sess)
            if "conversation" in tables:
                conv_rows = db.execute("SELECT item FROM conversation").fetchall()
                bindings_count = len(conv_rows)
                for (raw,) in conv_rows:
                    try:
                        conv = json.loads(raw)
                    except ValueError:
                        continue
                    bid = conv.get("binding_id")
                    cid = conv.get("conversation_id")
                    raw_cid = _strip_sidebar_prefix(cid)
                    robin_id = (
                        conv.get("robin_conversation_id")
                        or uuid_to_robin.get(raw_cid)
                        or raw_cid
                        or None
                    )
                    if with_bindings and bid and cid:
                        bindings_summary.append({
                            "binding_id": bid,
                            "conversation_id": cid,
                            "robin_conversation_id": robin_id,
                            "title": conv.get("title") or "",
                            "updated_at": float(conv.get("updated_at") or 0.0),
                            "t3_thread_id": conv.get("t3_thread_id"),
                        })
                    if find_session and matched_session is None:
                        match_set = {bid, cid, raw_cid, robin_id, conv.get("t3_thread_id")}
                        t3_ids = conv.get("t3_thread_ids")
                        if isinstance(t3_ids, list):
                            match_set.update(x for x in t3_ids if isinstance(x, str))
                        if robin_id:
                            match_set.add(_add_sidebar_prefix(robin_id))
                        if lookup_key_set & match_set:
                            latest_task_status = None
                            has_pending_turn = len(conv.get("messages") or []) > len(conv.get("sync_cursor") or [])
                            if bid and "task" in tables:
                                trow = db.execute(
                                    "SELECT item FROM task WHERE json_extract(item, '$.binding_id')=? "
                                    "ORDER BY COALESCE(json_extract(item, '$.updated_at'), json_extract(item, '$.created_at'), 0) DESC, rowid DESC LIMIT 1",
                                    (bid,),
                                ).fetchone()
                                if trow is not None:
                                    try:
                                        titem = json.loads(trow[0])
                                        latest_task_status = titem.get("status")
                                        if latest_task_status in {
                                            "running", "task_failed", "not_submitted",
                                            "timed_out", "submission_unknown", "attention_required",
                                        }:
                                            has_pending_turn = True
                                        elif latest_task_status and not titem.get("acp_delivered"):
                                            has_pending_turn = True
                                    except ValueError:
                                        pass
                            matched_session = {
                                "found": True,
                                "binding_id": bid,
                                "conversation_id": cid,
                                "robin_conversation_id": robin_id,
                                "title": conv.get("title") or "",
                                "updated_at": float(conv.get("updated_at") or 0.0),
                                "acp_session": None,
                                "task_status": latest_task_status,
                                "latest_status": latest_task_status,
                                "has_pending_turn": has_pending_turn,
                            }
            if find_session and matched_session is None and "task" in tables and lookup_keys:
                placeholders = ",".join("?" for _ in lookup_keys)
                row = db.execute(
                    f"SELECT item FROM task WHERE json_extract(item, '$.acp_session') IN ({placeholders}) "
                    f"OR json_extract(item, '$.binding_id') IN ({placeholders}) "
                    f"OR json_extract(item, '$.conversation_id') IN ({placeholders}) "
                    "ORDER BY COALESCE(json_extract(item, '$.updated_at'), json_extract(item, '$.created_at'), 0) DESC, rowid DESC LIMIT 1",
                    (*lookup_keys, *lookup_keys, *lookup_keys),
                ).fetchone()
                if row is not None:
                    try:
                        task_item = json.loads(row[0])
                        bid = task_item.get("binding_id")
                        cid = task_item.get("conversation_id")
                        raw_cid = _strip_sidebar_prefix(cid)
                        robin_id = uuid_to_robin.get(raw_cid) or raw_cid or None
                        title = ""
                        conv_updated = 0.0
                        unsynced_msgs = False
                        if bid and "conversation" in tables:
                            crow = db.execute("SELECT item FROM conversation WHERE id=?", (bid,)).fetchone()
                            if crow:
                                cdata = json.loads(crow[0])
                                title = cdata.get("title") or ""
                                robin_id = cdata.get("robin_conversation_id") or robin_id
                                conv_updated = float(cdata.get("updated_at") or 0.0)
                                unsynced_msgs = len(cdata.get("messages") or []) > len(cdata.get("sync_cursor") or [])
                        latest_task_status = task_item.get("status")
                        has_pending_turn = bool(
                            unsynced_msgs
                            or latest_task_status in {
                                "running", "task_failed", "not_submitted",
                                "timed_out", "submission_unknown", "attention_required",
                            }
                            or (latest_task_status and not task_item.get("acp_delivered"))
                        )
                        matched_session = {
                            "found": True,
                            "binding_id": bid,
                            "conversation_id": cid,
                            "robin_conversation_id": robin_id,
                            "title": title,
                            "updated_at": float(
                                task_item.get("updated_at")
                                or task_item.get("created_at")
                                or conv_updated
                                or 0.0
                            ),
                            "acp_session": task_item.get("acp_session"),
                            "task_status": latest_task_status,
                            "latest_status": latest_task_status,
                            "has_pending_turn": has_pending_turn,
                        }
                    except ValueError:
                        pass

    mem_free_pct, mem_pressure_high = _probe_memory_pressure(now)
    cpu_load_per_core, cpu_pressure_high = _probe_cpu_pressure(now)
    ready = bool(daemon_alive and not block_reason)
    idle = bool(
        ready
        and not one_active_busy
        and active_tasks == 0
        and not send_window_busy
        and not locks_busy
        and not ui_busy
        and daemon_queued == 0
        and high_priority_depth == 0
    )
    load_score = None if not ready else (
        0 if idle else (
            (200 if one_active_busy else 0)
            + (80 if send_window_busy or high_priority_depth > 0 else 0)
            + len(active_bindings) * 40
            + (20 if ui_busy or locks_busy else 0)
            + daemon_queued * 10
        )
    )
    payload = {
        "hostname": os.uname().nodename,
        "timestamp": now,
        "runtime_kind": runtime_kind,
        "web_driver": web_driver,
        "web_ready": web_ready,
        "daemon_alive": daemon_alive,
        "allow_enabled": allow_enabled,
        "block_reason": block_reason,
        "admission_block": admission_block,
        "ready": ready,
        "idle": idle,
        "one_active_busy": one_active_busy,
        "send_window_busy": send_window_busy,
        "high_priority_depth": high_priority_depth,
        "ui_busy": ui_busy,
        "ax_consecutive_timeouts": ax_consecutive_timeouts,
        "active_tasks": active_tasks,
        "active_bindings": active_bindings,
        "active_binding_count": len(active_bindings),
        "active_sessions": active_sessions,
        "locks_busy": locks_busy,
        "daemon_queued": daemon_queued,
        "load_score": load_score,
        "bindings_count": bindings_count,
        "mem_free_pct": mem_free_pct,
        "mem_pressure_high": mem_pressure_high,
        "cpu_load_per_core": cpu_load_per_core,
        "cpu_pressure_high": cpu_pressure_high,
    }
    if with_bindings:
        bindings_summary.sort(key=lambda entry: entry.get("updated_at", 0.0), reverse=True)
        payload["bindings"] = bindings_summary
    if find_session is not None:
        payload["matched_session"] = matched_session or {"found": False}
    return payload


def export_bindings(*, since=0.0, binding_id=None, chat_store_path=None):
    """Export valid conversation bindings from local tasks.sqlite3 with canonical robin_conversation_id."""
    items = []
    uuid_to_robin, _ = _chat_store_id_maps(store_path=chat_store_path)
    with server.read_journal() as db:
        if db is None:
            return {"bindings": []}
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation'").fetchone():
            return {"bindings": []}
        if binding_id:
            row = db.execute("SELECT item FROM conversation WHERE id=?", (binding_id,)).fetchone()
            rows = [row] if row else []
        else:
            rows = db.execute("SELECT item FROM conversation").fetchall()
        for (raw,) in rows:
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            cid = item.get("conversation_id")
            if not isinstance(cid, str) or not cid.strip():
                continue
            if since and float(item.get("updated_at") or 0.0) < since:
                continue
            raw_cid = _strip_sidebar_prefix(cid.strip())
            resolved_robin = uuid_to_robin.get(raw_cid)
            robin_id = resolved_robin or item.get("robin_conversation_id") or raw_cid
            enriched = dict(item)
            if robin_id:
                enriched["robin_conversation_id"] = robin_id
            enriched["robin_resolved"] = bool(resolved_robin)
            bid_val = enriched.get("binding_id")
            if isinstance(bid_val, str) and bid_val:
                cur_sids = list(enriched.get("acp_session_ids") or []) if isinstance(enriched.get("acp_session_ids"), list) else []
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task'").fetchone():
                    for (task_sid,) in db.execute(
                        "SELECT DISTINCT json_extract(item, '$.acp_session') FROM task "
                        "WHERE json_extract(item, '$.binding_id')=? AND json_extract(item, '$.acp_session') IS NOT NULL",
                        (bid_val,),
                    ):
                        if isinstance(task_sid, str) and task_sid and task_sid != PROBE_SESSION and task_sid not in cur_sids:
                            cur_sids.append(task_sid)
                if cur_sids:
                    enriched["acp_session_ids"] = cur_sids
            items.append(enriched)
    items.sort(key=lambda entry: float(entry.get("updated_at") or 0.0), reverse=True)
    return {"bindings": items}


def import_bindings(payload, *, chat_store_path=None):
    """Idempotently merge synced conversation bindings into local tasks.sqlite3, mapping robin_id -> local ZCHATUUID."""
    if isinstance(payload, dict) and isinstance(payload.get("bindings"), list):
        incoming_list = payload["bindings"]
    elif isinstance(payload, dict) and payload.get("binding_id"):
        incoming_list = [payload]
    elif isinstance(payload, list):
        incoming_list = payload
    else:
        raise ValueError("Invalid bindings payload; expected {'bindings': [...]}.")

    _, robin_to_uuid = _chat_store_id_maps(store_path=chat_store_path)
    imported = 0
    updated = 0
    skipped = 0
    with server.journal(wait_seconds=4) as db:
        for entry in incoming_list:
            if not isinstance(entry, dict):
                skipped += 1
                continue
            bid = entry.get("binding_id")
            cid = entry.get("conversation_id")
            if not isinstance(bid, str) or not BINDING_ID.fullmatch(bid) or not isinstance(cid, str) or not cid.strip():
                skipped += 1
                continue
            raw_cid = _strip_sidebar_prefix(cid.strip())
            robin_id = (entry.get("robin_conversation_id") or "").strip() or raw_cid
            if robin_id in robin_to_uuid:
                local_cid = _add_sidebar_prefix(robin_to_uuid[robin_id])
            elif robin_id.startswith("c_"):
                local_cid = _add_sidebar_prefix(robin_id)
            else:
                local_cid = cid.strip()

            row = db.execute("SELECT item FROM conversation WHERE id=?", (bid,)).fetchone()
            if row is None:
                normalized = dict(entry)
                normalized["conversation_id"] = local_cid
                if robin_id:
                    normalized["robin_conversation_id"] = robin_id
                normalized.setdefault("title", "")
                normalized.setdefault("messages", [])
                if "sync_cursor" not in normalized and normalized["messages"]:
                    normalized["sync_cursor"] = list(normalized["messages"])
                normalized.setdefault("unreadable_rows", 0)
                normalized.setdefault("updated_at", time.time())
                server.journal_store.save_conversation(db, normalized)
                imported += 1
                continue
            existing = json.loads(row[0])
            merged = dict(existing)
            changed = False
            inc_updated = float(entry.get("updated_at") or 0.0)
            cur_updated = float(existing.get("updated_at") or 0.0)
            if entry.get("title") and (not existing.get("title") or inc_updated > cur_updated):
                if merged.get("title") != entry["title"]:
                    merged["title"] = entry["title"]
                    changed = True
            if local_cid and local_cid.startswith("sidebar.conversation.") and merged.get("conversation_id") != local_cid:
                merged["conversation_id"] = local_cid
                changed = True
            if robin_id and merged.get("robin_conversation_id") != robin_id:
                merged["robin_conversation_id"] = robin_id
                changed = True
            inc_msgs = entry.get("messages") if isinstance(entry.get("messages"), list) else []
            cur_msgs = existing.get("messages") if isinstance(existing.get("messages"), list) else []
            msgs_updated = False
            if inc_msgs and (len(inc_msgs) > len(cur_msgs) or (inc_updated > cur_updated and len(inc_msgs) >= len(cur_msgs))):
                merged["messages"] = inc_msgs
                msgs_updated = True
                changed = True
            inc_cursor = entry.get("sync_cursor") if isinstance(entry.get("sync_cursor"), list) else None
            cur_cursor = existing.get("sync_cursor") if isinstance(existing.get("sync_cursor"), list) else None
            if inc_cursor is not None:
                if (
                    cur_cursor is None
                    or len(inc_cursor) > len(cur_cursor)
                    or (inc_updated > cur_updated and len(inc_cursor) >= len(cur_cursor) and inc_cursor != cur_cursor)
                ):
                    merged["sync_cursor"] = inc_cursor
                    if merged.get("sync_cursor") == merged.get("messages"):
                        merged.pop("sync_tail_recovered", None)
                    changed = True
            elif msgs_updated and cur_cursor is not None:
                # Peer synced newer messages without an explicit sync_cursor: advance local cursor
                # so preflight_reconcile does not replay hours-old delivered replies from another node.
                merged["sync_cursor"] = list(inc_msgs)
                merged.pop("sync_tail_recovered", None)
                changed = True
            inc_uuids = entry.get("synced_uuids") if isinstance(entry.get("synced_uuids"), dict) else None
            if inc_uuids:
                cur_uuids = dict(merged.get("synced_uuids") or {})
                uuids_changed = False
                for uid, meta in inc_uuids.items():
                    if not isinstance(meta, dict):
                        continue
                    prev_meta = cur_uuids.get(uid)
                    if (
                        not isinstance(prev_meta, dict)
                        or int(meta.get("opt", 0)) > int(prev_meta.get("opt", 0))
                        or int(meta.get("bytes", 0)) > int(prev_meta.get("bytes", 0))
                    ):
                        cur_uuids[uid] = meta
                        uuids_changed = True
                if uuids_changed:
                    merged["synced_uuids"] = cur_uuids
                    changed = True
            for thread_key in ("t3_thread_id",):
                if entry.get(thread_key) and not merged.get(thread_key):
                    merged[thread_key] = entry[thread_key]
                    changed = True
            inc_threads = entry.get("t3_thread_ids") if isinstance(entry.get("t3_thread_ids"), list) else []
            cur_threads = merged.get("t3_thread_ids") if isinstance(merged.get("t3_thread_ids"), list) else []
            combined_threads = list(dict.fromkeys([*cur_threads, *inc_threads]))
            if combined_threads != cur_threads and combined_threads:
                merged["t3_thread_ids"] = combined_threads
                changed = True
            inc_sids = entry.get("acp_session_ids") if isinstance(entry.get("acp_session_ids"), list) else []
            cur_sids = merged.get("acp_session_ids") if isinstance(merged.get("acp_session_ids"), list) else []
            combined_sids = list(dict.fromkeys([s for s in [*cur_sids, *inc_sids] if isinstance(s, str) and s and s != PROBE_SESSION]))
            if combined_sids != cur_sids and combined_sids:
                merged["acp_session_ids"] = combined_sids
                changed = True
            if inc_updated > cur_updated:
                merged["updated_at"] = inc_updated
                changed = True
            if changed:
                server.journal_store.save_conversation(db, merged)
                updated += 1
            else:
                skipped += 1
    return {"imported": imported, "updated": updated, "skipped": skipped}


def export_goals(*, scope=None, support_dir=None):
    """Export Goal records from acp-goals.sqlite3 for cross-host pool sync."""
    store = acp_goal.GoalStore(support_dir=support_dir)
    return {"goals": store.export_goals(scope=scope)}


def import_goals(payload, *, support_dir=None):
    """Idempotently merge synced Goal records into local acp-goals.sqlite3."""
    if isinstance(payload, dict) and isinstance(payload.get("goals"), list):
        incoming = payload["goals"]
    elif isinstance(payload, dict) and payload.get("scope"):
        incoming = [payload]
    elif isinstance(payload, list):
        incoming = payload
    else:
        raise ValueError("Invalid goals payload; expected {'goals': [...]}.")
    store = acp_goal.GoalStore(support_dir=support_dir)
    return store.import_goals(incoming)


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
    return t3_adapter.handoff_diffs(
        matches,
        threads,
        remote=remote_mode(),
        userdata=t3_userdata(),
        max_bytes=HANDOFF_DIFF_BYTES,
    )


_is_own_provider_thread = acp_context._is_own_provider_thread
local_resource = acp_context.local_resource
prompt_attachments = acp_context.prompt_attachments
HANDOFF_DIR_NAME = acp_context.HANDOFF_DIR_NAME
_git_dir_for = acp_context._git_dir_for
_ensure_git_info_exclude = acp_context._ensure_git_info_exclude
handoff_pack_path = acp_context.handoff_pack_path
_is_tool_result_user_message = acp_context._is_tool_result_user_message
_strip_tool_call_blocks = acp_context._strip_tool_call_blocks
_strip_bridge_preambles = acp_context.sanitize_conversation_text


def handoff_history(context, session):
    return acp_context.handoff_history(context, session, acp_mod=sys.modules[__name__])


def t3_saved_attachments(message, files):
    return acp_context.t3_saved_attachments(message, files, remote=remote_mode())


def _handoff_source_thread(context, session):
    return acp_context._handoff_source_thread(context, session, acp_mod=sys.modules[__name__])


def bridge_prompt(message, files, references, history, cwd, staging, *, compact=False, steer=False, handoff_thread=None, switch_back_thread=None):
    return acp_context.bridge_prompt(
        message,
        files,
        references,
        history,
        cwd,
        staging,
        compact=compact,
        steer=steer,
        handoff_thread=handoff_thread,
        switch_back_thread=switch_back_thread,
        acp_mod=sys.modules[__name__],
    )


def _is_internal_tool_message(message, next_message=None):
    return acp_context._is_internal_tool_message(message, next_message, local_tools_mod=None)


def unsynced_messages(db, session, previous, messages, *, recovered_tail=False):
    return acp_context.unsynced_messages(
        db,
        session,
        previous,
        messages,
        recovered_tail=recovered_tail,
        local_tools_mod=None,
    )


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



class ACPBridgeError(ValueError):
    """Structured bridge error carrying optional machine-readable bridge_code and task_id."""

    def __init__(self, message: str, *, bridge_code: Optional[str] = None, task_id: str = ""):
        super().__init__(message)
        self.bridge_code = (str(bridge_code).strip() or None) if bridge_code is not None else None
        self.task_id = str(task_id or "")


RETRYABLE_NOT_SUBMITTED_CODES = acp_errors.RETRYABLE_NOT_SUBMITTED_CODES


def _is_non_retryable_user_draft(result: dict) -> bool:
    """User drafts are intentionally never auto-cleared by Swift; fail fast so pool can failover."""
    if not isinstance(result, dict) or result.get("code") != "draft_present":
        return False
    detail = str(result.get("detail") or "").lower()
    return "clear the existing draft" in detail and "could not clear" not in detail
MAX_SUBMIT_TRANSIENT_RETRIES = acp_errors.MAX_SUBMIT_TRANSIENT_RETRIES
_ERROR_ZH_EXACT = acp_errors._ERROR_ZH_EXACT
_ERROR_ZH_SUBSTRINGS = acp_errors._ERROR_ZH_SUBSTRINGS
localize_error_zh = acp_errors.localize_error_zh

T3_ACP_MCP_STATE = server.SUPPORT / "t3-acp-mcp.json"

SILENT_RUNNING_STALL_SECONDS = server.SILENT_RUNNING_STALL_SECONDS



acp_sync.bind_acp_module(sys.modules[__name__])

server.register_status_provider(lambda binding_id: t3_status(binding_id))

_MEM_PROBE_CACHE = (0.0, None, False)


def _probe_memory_pressure(now):
    """Fast macOS memory free percentage check (cached 5s) for pool scheduling."""
    global _MEM_PROBE_CACHE
    cached_at, cached_pct, cached_high = _MEM_PROBE_CACHE
    if now - cached_at < 5.0 and cached_pct is not None:
        return cached_pct, cached_high
    try:
        mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=1.5).strip())
        vm_out = subprocess.check_output(["vm_stat"], timeout=1.5, text=True)
        page_size = 4096
        m_ps = re.search(r"page size of (\d+) bytes", vm_out)
        if m_ps:
            page_size = int(m_ps.group(1))
        counts = {}
        for line in vm_out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                v = v.strip().rstrip(".")
                if v.isdigit():
                    counts[k.strip()] = int(v)
        total_pages = max(1, mem_bytes // page_size)
        used_pages = (
            counts.get("Pages active", 0)
            + counts.get("Pages wired down", 0)
            + counts.get("Pages occupied by compressor", 0)
        )
        free_pct = max(0, min(100, int(round((1.0 - used_pages / total_pages) * 100))))
        min_free = int(os.environ.get("GEMINI_BRIDGE_MEM_PRESSURE_MIN_FREE_PCT", "20") or 20)
        high = free_pct < min_free
        _MEM_PROBE_CACHE = (now, free_pct, high)
        return free_pct, high
    except Exception:
        return cached_pct, cached_high


_CPU_PROBE_CACHE = (0.0, None, False)


def _probe_cpu_pressure(now):
    """Fast macOS 1-minute load-per-core check (cached 5s) for soft CPU circuit-breaking."""
    global _CPU_PROBE_CACHE
    cached_at, cached_load, cached_high = _CPU_PROBE_CACHE
    if now - cached_at < 5.0 and cached_load is not None:
        return cached_load, cached_high
    try:
        load1 = float(os.getloadavg()[0])
        cores = max(1, int(os.cpu_count() or 1))
        load_per_core = round(load1 / cores, 2)
        try:
            max_load = float(os.environ.get("GEMINI_BRIDGE_CPU_LOAD_PER_CORE_MAX", "1.5") or 1.5)
        except (TypeError, ValueError):
            max_load = 1.5
        high = load_per_core >= max_load
        _CPU_PROBE_CACHE = (now, load_per_core, high)
        return load_per_core, high
    except Exception:
        return cached_load, cached_high


_KEEP_SESSIONS_LOCK = threading.Lock()


def _keep_sessions_path() -> Path:
    return server.SUPPORT / "keep-sessions.json"


def _load_local_keep_sessions() -> set:
    path = _keep_sessions_path()
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {str(x) for x in raw if isinstance(x, str) and x}
        if isinstance(raw, dict):
            return {str(k) for k, v in raw.items() if isinstance(k, str) and k and v}
    except (OSError, ValueError, TypeError):
        pass
    return set()


def _is_local_keep_session(scopes) -> bool:
    clean = [s for s in (scopes or ()) if isinstance(s, str) and s]
    if not clean:
        return False
    with _KEEP_SESSIONS_LOCK:
        kept = _load_local_keep_sessions()
    return any(s in kept for s in clean)


def _set_local_keep_session(scopes, enabled: bool) -> None:
    clean = [s for s in (scopes or ()) if isinstance(s, str) and s]
    if not clean:
        return
    path = _keep_sessions_path()
    with _KEEP_SESSIONS_LOCK:
        kept = _load_local_keep_sessions()
        if enabled:
            kept.update(clean)
        else:
            kept.difference_update(clean)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(sorted(kept), ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def _auto_handoff_config():
    """Return auto-handoff config dict (turns, bytes, idle & quiet-window gates)."""
    is_maclator = os.access(Path.home() / "bin" / "launch-gemini-native", os.X_OK)
    cfg_out = {
        "max_turns": 24 if is_maclator else 60,
        "max_bytes": 320_000 if is_maclator else 1_024_000,
        "min_idle_seconds": 3600,
        "quiet_window_start_hour": 1,
        "quiet_window_end_hour": 7,
        "quiet_window_min_idle_seconds": 900,
    }
    if is_maclator:
        for prof_dir in (
            Path(__file__).resolve().parent / "profiles",
            server.SUPPORT / "profiles",
            Path(__file__).resolve().parents[1] / "profiles",
        ):
            prof_path = prof_dir / "win-mac.json"
            if prof_path.is_file():
                try:
                    raw = json.loads(prof_path.read_text(encoding="utf-8"))
                    cfg = raw.get("auto_handoff") if isinstance(raw, dict) else None
                    if isinstance(cfg, dict):
                        for key in cfg_out:
                            if cfg.get(key) is not None:
                                cfg_out[key] = int(cfg[key])
                except (OSError, ValueError, TypeError):
                    pass
                break
    env_map = (
        ("GEMINI_AUTO_HANDOFF_MAX_TURNS", "max_turns"),
        ("GEMINI_AUTO_HANDOFF_MAX_BYTES", "max_bytes"),
        ("GEMINI_AUTO_HANDOFF_MIN_IDLE_SECONDS", "min_idle_seconds"),
        ("GEMINI_AUTO_HANDOFF_QUIET_START_HOUR", "quiet_window_start_hour"),
        ("GEMINI_AUTO_HANDOFF_QUIET_END_HOUR", "quiet_window_end_hour"),
        ("GEMINI_AUTO_HANDOFF_QUIET_MIN_IDLE_SECONDS", "quiet_window_min_idle_seconds"),
    )
    for env_key, cfg_key in env_map:
        raw_val = (os.environ.get(env_key) or "").strip()
        if raw_val:
            try:
                cfg_out[cfg_key] = int(raw_val)
            except ValueError:
                pass
    cfg_out["max_turns"] = max(0, cfg_out["max_turns"])
    cfg_out["max_bytes"] = max(0, cfg_out["max_bytes"])
    cfg_out["min_idle_seconds"] = max(0, cfg_out["min_idle_seconds"])
    cfg_out["quiet_window_min_idle_seconds"] = max(0, cfg_out["quiet_window_min_idle_seconds"])
    return cfg_out


def _auto_handoff_limits():
    """Return (max_turns, max_bytes) for auto-rotating bloated Gemini conversations."""
    cfg = _auto_handoff_config()
    return cfg["max_turns"], cfg["max_bytes"]


def _normalize_unix_ts(raw_ts):
    """Normalize either CoreData epoch (2001-01-01) or Unix epoch timestamp to Unix seconds."""
    try:
        val = float(raw_ts or 0.0)
    except (ValueError, TypeError):
        return 0.0
    if val <= 0.0:
        return 0.0
    if val < 1_000_000_000.0:
        return val + 978307200.0
    return val


def _auto_handoff_gate_reason(
    last_active_ts,
    *,
    now_ts=None,
    min_idle_seconds=3600,
    quiet_start_hour=1,
    quiet_end_hour=7,
    quiet_min_idle_seconds=900,
):
    """Return 'idle' or 'quiet_window' when safe to auto-rotate without breaking active CoT."""
    if not last_active_ts or float(last_active_ts) <= 0.0:
        return None
    now_val = float(time.time() if now_ts is None else now_ts)
    idle_s = max(0.0, now_val - float(last_active_ts))
    if min_idle_seconds > 0 and idle_s >= min_idle_seconds:
        return "idle"
    if (
        0 <= quiet_start_hour <= 23
        and 0 <= quiet_end_hour <= 23
        and quiet_start_hour != quiet_end_hour
        and idle_s >= max(0, quiet_min_idle_seconds)
    ):
        now_dt = datetime.fromtimestamp(now_val)
        last_dt = datetime.fromtimestamp(float(last_active_ts))

        def _in_quiet(dt_obj):
            h = dt_obj.hour
            if quiet_start_hour < quiet_end_hour:
                return quiet_start_hour <= h < quiet_end_hour
            return h >= quiet_start_hour or h < quiet_end_hour

        if _in_quiet(now_dt):
            return "quiet_window"
        candidate_start = now_dt.replace(hour=quiet_start_hour, minute=0, second=0, microsecond=0)
        if candidate_start > now_dt:
            candidate_start -= timedelta(days=1)
        if last_dt < candidate_start <= now_dt:
            return "quiet_window"
    return None


class Agent(acp_sync.SyncMixin):
    STEER_AFTER_CANCEL_WINDOW = 15.0

    def __init__(self, write=server.send):
        self.write = write
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.active = {}
        self.active_task_ids = {}
        self.turn_interrupts = {}
        self.pending_steers = {}
        self._recent_cancelled = {}
        self.stop_workers = set()
        self.stop_events = {}
        self.closing = set()
        self.elicitation_supported = False
        self.elicitations = {}
        self.selections = {}
        self.working_directories = {}
        self.t3_mcp_overrides = {}
        self.goal_store = acp_goal.GoalStore()
        self._pending_goal_turn_prefix = {}
        self._active_goal_turn_meta = {}
        self._last_goal_plan_entries = {}
        self._last_turn_tool_calls = {}
        self._last_session_list_snapshot = None
        self._detached = threading.Event()

    def is_idle(self):
        with self.state_lock:
            return (
                not self.active
                and not self.pending_steers
                and not self.elicitations
                and not self.stop_workers
            )

    def _mark_recent_cancel_finished(self, session, binding=None):
        now = time.monotonic()
        with self.state_lock:
            entry = self._recent_cancelled.get(session)
            if entry is not None:
                entry["finished_at"] = now
                if binding and not entry.get("binding"):
                    entry["binding"] = binding

    def _consume_recent_cancel_steer(self, session, binding=None):
        """Return True if this prompt immediately follows a cancelled active turn (T3 Code interrupt-restart steer)."""
        now = time.monotonic()
        with self.state_lock:
            entry = self._recent_cancelled.pop(session, None)
        if not entry or not entry.get("had_active"):
            return False
        ref_ts = entry.get("finished_at") or entry.get("cancelled_at") or 0.0
        if now - ref_ts > self.STEER_AFTER_CANCEL_WINDOW:
            return False
        return bool(binding or entry.get("binding"))

    @staticmethod
    def _extract_live_steer_text(parts):
        """Extract mid-flight steering text from `/steer <msg>` or `/goal steer <msg>` prompt parts."""
        if not isinstance(parts, list):
            return None
        raw = "\n".join(
            unwrap_t3_prompt(p["text"])
            for p in parts
            if isinstance(p, dict)
            and p.get("type") == "text"
            and isinstance(p.get("text"), str)
            and not p["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
            and not re.fullmatch(r"<(external_[\w-]+)>.*</\1>", p["text"], re.DOTALL)
        ).strip()
        if not raw:
            return None
        clean = user_prompt(raw).strip()
        if not clean:
            return None
        m = re.match(r"(?is)^/(?:steer|goal\s+steer)\s+([\s\S]+)$", clean)
        if m:
            txt = m.group(1).strip()
            return txt or None
        return None

    def _trigger_stop_for_task_locked(self, task_id):
        should_stop = (
            task_id is not None
            and task_id not in self.stop_workers
            and task_id not in self.stop_events
        )
        if not should_stop:
            return None
        self.stop_workers.add(task_id)
        settled = threading.Event()
        self.stop_events[task_id] = settled
        return settled

    def _start_stop_task(self, task_id, settled):
        if settled is None or not task_id:
            return
        threading.Thread(
            target=self.stop_task_after_cancel,
            args=(task_id, settled),
            daemon=True,
        ).start()

    def _enqueue_steer(self, session, text):
        msg_id = "steer-" + uuid.uuid4().hex[:12]
        entry = {"messageId": msg_id, "text": str(text).strip(), "queued_at": time.time()}
        settled = None
        task_id = None
        interrupting = False
        with self.state_lock:
            self.pending_steers.setdefault(session, []).append(entry)
            turn_interrupt = self.turn_interrupts.get(session)
            task_id = self.active_task_ids.get(session)
            if turn_interrupt is not None:
                turn_interrupt.set()
                interrupting = True
            if task_id is not None:
                settled = self._trigger_stop_for_task_locked(task_id)
                interrupting = True
        if settled is not None:
            self._start_stop_task(task_id, settled)
        preview = entry["text"].replace("\n", " ")[:120]
        notice = (
            f"🧭 已收到中途打断（steer），正在停止当前生成并在原会话中插入新指令：{preview}"
            if interrupting
            else f"🧭 已收到中途引导（steer），将在当前步骤衔接处立即生效：{preview}"
        )
        self.update(session, {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": notice},
        })
        return {"queued": True, "interrupting": interrupting, "messageId": msg_id}

    def _consume_pending_steers(self, session):
        with self.state_lock:
            steers = self.pending_steers.pop(session, [])
        for entry in steers:
            self.update(session, {
                "sessionUpdate": "session_info_update",
                "_meta": {"steering_injected": True, "messageId": entry["messageId"]},
            })
        return steers

    def _start_prompt_worker(self, session, request_id, parts, prompt_t3_override, previous, cancelled, finished, *, steer_hint=False, keep_session_hint=False):
        def run_prompt():
            save_t3_acp_mcp_context(override=prompt_t3_override)
            try:
                if previous:
                    previous[1].wait()
                self.prompt(request_id, session, parts, cancelled, steer_hint=steer_hint, keep_session_hint=keep_session_hint)
            finally:
                with self.state_lock:
                    if self.active.get(session) == (cancelled, finished):
                        self.active.pop(session)
                    if session in self.closing:
                        self.closing.discard(session)
                        self.selections.pop(session, None)
                        self.working_directories.pop(session, None)
                        self.t3_mcp_overrides.pop(session, None)
                        self.pending_steers.pop(session, None)
                        self._recent_cancelled.pop(session, None)
                    finished.set()

        threading.Thread(target=run_prompt, daemon=True).start()

    def export_hot_state(self):
        with self.state_lock:
            return {
                "elicitation_supported": bool(self.elicitation_supported),
                "selections": dict(self.selections),
                "working_directories": dict(self.working_directories),
                "t3_mcp_overrides": dict(self.t3_mcp_overrides),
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
            if isinstance(state.get("t3_mcp_overrides"), dict):
                self.t3_mcp_overrides.update(state["t3_mcp_overrides"])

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

    def detach_owned_tasks(self):
        """Mark in-flight tasks owned by this PID as detached when client pipe closes."""
        self._detached.set()
        my_pid = os.getpid()
        try:
            with server.journal(wait_seconds=2) as db:
                rows = db.execute(
                    "SELECT id, item FROM task WHERE json_extract(item, '$.acp_owner_pid')=?",
                    (my_pid,),
                ).fetchall()
                for _tid, raw in rows:
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    if item.get("status") in TRACKING_STATES and not item.get("acp_track_detached"):
                        item["acp_track_detached"] = True
                        server.save(db, item)
        except (OSError, ValueError, sqlite3.Error, server.BridgeBusy):
            pass

    def send(self, payload):
        if self._detached.is_set():
            raise BrokenPipeError("ACP client already disconnected")
        try:
            with self.write_lock:
                self.write({"jsonrpc": "2.0", **payload})
        except (BrokenPipeError, OSError):
            self.detach_owned_tasks()
            raise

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
            choice_schema = {"type": "array", "title": "Gemini Desktop", "description": question,
                             "items": {"anyOf": titled}}
            if not allows_custom_text:
                choice_schema["minItems"] = 1
            props["choice"] = choice_schema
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

    def error(self, request_id, message, code=-32000, *, bridge_code=None, task_id=""):
        err_obj = {
            "code": code,
            "message": acp_errors.format_user_error(message, code=bridge_code, task_id=task_id),
        }
        if bridge_code:
            err_obj["data"] = {"bridge_code": str(bridge_code)}
        self.send({"id": request_id, "error": err_obj})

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
        model_id = model_identity.resolve_slug(model_id, models)
        if model_id not in models:
            model_id = MODEL
        effective_model_id = _effective_model_id(model_id, models)
        options = [DEFAULT] + [{"value": key, "name": model["label"]} for key, model in models.items()]
        config = [{"id": "model", "category": "model", "name": "Gemini model", "type": "select",
                   "currentValue": model_id, "options": options}]
        efforts = models.get(effective_model_id, {}).get("efforts", [])
        if efforts:
            config.append({"id": "effort", "category": "thought_level", "name": "Thinking level · low uses AX, higher levels use Web", "type": "select",
                           "currentValue": effort, "options": [DEFAULT_EFFORT] + [
                               {"value": level["value"],
                                "name": f"{level['label']} · {'AX Task' if level['value'] == 'low' else 'Web Task'}"}
                               for level in efforts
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

        # 4. Notify if an active Goal was interrupted across reconnect / reload.
        try:
            gscopes = self._goal_scopes(binding, pending_session(session), session, os.environ.get("T3CODE_THREAD_ID", ""))
            active_goal = self.goal_store.get(gscopes)
            if active_goal and active_goal.get("status") == "active":
                self.update(session, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": (
                            f"🎯 检测到未完成的 Goal（进度 {active_goal['iterations']}/{active_goal['max_turns']} 轮）："
                            f"{active_goal['objective'][:100]}。发送 `/goal resume` 可继续自动推进。"
                        ),
                    },
                })
                self._emit_goal_plan(
                    session,
                    active_goal,
                    status_override="paused",
                    reason="会话重连后待续跑，发送 /goal resume 可继续推进",
                )
        except (OSError, ValueError, sqlite3.Error):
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


    def wait_for_previous_turn(self, session, tool, task_id, deadline, cancelled):
        title = "Queued behind the previous Gemini turn"
        self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                              "title": title, "status": "pending"})
        previous_title = title
        use_long_poll = server.daemon_socket_path().exists()
        interval = 0
        last_real_activity_at = time.monotonic()
        last_chat_sig = None
        last_stream_sample = None
        silent_stall_probed = False
        probing_silent_stall = False
        while wait_to_poll(task_id, deadline, cancelled, interval=interval):
            use_long_poll = server.daemon_socket_path().exists()
            poll_started = time.monotonic()
            try:
                result = (
                    server.get_result(
                        task_id,
                        cancelled=cancelled,
                        long_poll_ms=5000,
                        use_watch_snapshot=not probing_silent_stall,
                        force_lookup=probing_silent_stall,
                    )
                    if use_long_poll
                    else server.get_result(task_id, cancelled=cancelled, force_lookup=probing_silent_stall)
                )
            except server.BridgeBusy:
                interval = 0.5
                continue
            elapsed = time.monotonic() - poll_started
            interval = max(0.2, 5.0 - elapsed) if use_long_poll else 2
            chat_sig = _extract_chat_activity_sig(result)
            if chat_sig is not None:
                if last_chat_sig is not None and chat_sig != last_chat_sig:
                    last_real_activity_at = time.monotonic()
                    silent_stall_probed = False
                last_chat_sig = chat_sig
            sample = result.get("stream_sample")
            if sample and sample != last_stream_sample:
                last_stream_sample = sample
                last_real_activity_at = time.monotonic()
                silent_stall_probed = False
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
            chat_silent = result.get("_chat_silent_seconds")
            network_down = server.network_interrupted(wake=True)
            if network_down or status == "attention_required":
                last_real_activity_at = time.monotonic()
                silent_stall_probed = False
                probing_silent_stall = False
            elif probing_silent_stall and status in {"running", "sidebar_waiting"}:
                if silent_stall_probed:
                    acp_errors.record_diagnostic(
                        task_id=task_id,
                        phase="silent_running_stall_wait_prev",
                        code="gemini_silent_running_stall",
                        recovery_action="fail_and_unlock",
                    )
                    _mark_silent_running_stall(task_id, chat_silent or SILENT_RUNNING_STALL_SECONDS)
                    return True
                silent_stall_probed = True
            else:
                probing_silent_stall = _should_probe_silent_running_stall(
                    time.monotonic(), last_real_activity_at, chat_silent
                )
            title = ("Queued behind the previous Gemini turn, which needs attention in Gemini Desktop"
                     if status == "attention_required" else "Queued behind the previous Gemini turn")
            if network_down and status != "attention_required" and result.get("phase") != "waiting_for_input":
                title = NETWORK_WAIT_TITLE
            if title != previous_title:
                self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                      "title": title, "status": "pending"})
                previous_title = title
        return False


    def submit_tool_followup(self, session, args, cancelled, tool):
        deadline = time.monotonic() + UI_QUEUE_SECONDS
        busy_deadline = time.monotonic() + BUSY_RETRY_SECONDS
        pending_deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
        while True:
            try:
                result = server.call("gemini_submit_task", args, cancelled=cancelled)
                if result.get("code") == server.BOUND_TASK_PENDING:
                    pending = result.get("active_task_id")
                    if not pending:
                        raise server.BridgeBusy(
                            result.get("detail") or "Gemini is still tracking another task."
                        )
                    if time.monotonic() >= pending_deadline:
                        raise ValueError("Previous Gemini task did not finish before the tracking deadline.")
                    if not self.wait_for_previous_turn(
                        session, tool, pending,
                        min(pending_deadline, time.monotonic() + server.MAX_TRACKING_SECONDS), cancelled,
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
        network_down = False
        last_real_activity_at = time.monotonic()
        last_chat_sig = None
        last_stream_sample = None
        silent_stall_probed = False
        probing_silent_stall = False
        while result["status"] in TRACKING_STATES and wait_to_poll(
            task_id, deadline, cancelled, interval=interval,
        ):
            started = time.monotonic()
            if server.daemon_socket_path().exists():
                result = server.get_result(
                    task_id,
                    cancelled=cancelled,
                    long_poll_ms=2000,
                    use_watch_snapshot=not probing_silent_stall,
                    force_lookup=probing_silent_stall,
                )
            else:
                result = server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled)
            chat_sig = _extract_chat_activity_sig(result)
            if chat_sig is not None:
                if last_chat_sig is not None and chat_sig != last_chat_sig:
                    last_real_activity_at = time.monotonic()
                    silent_stall_probed = False
                last_chat_sig = chat_sig
            sample = result.get("stream_sample")
            if sample and sample != last_stream_sample:
                last_stream_sample = sample
                last_real_activity_at = time.monotonic()
                silent_stall_probed = False
            chat_silent = result.get("_chat_silent_seconds")
            interrupted = server.network_interrupted(wake=True)
            if interrupted != network_down and result.get("status") == "running" and result.get("phase") != "waiting_for_input":
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "in_progress",
                                      "title": NETWORK_WAIT_TITLE if interrupted else "正在等待 Gemini 返回工具结果…"})
            network_down = interrupted
            if network_down or result.get("status") == "attention_required":
                last_real_activity_at = time.monotonic()
                silent_stall_probed = False
                probing_silent_stall = False
            elif probing_silent_stall and result.get("status") in {"running", "sidebar_waiting"}:
                if silent_stall_probed:
                    acp_errors.record_diagnostic(
                        task_id=task_id,
                        phase="silent_running_stall_followup",
                        code="gemini_silent_running_stall",
                        recovery_action="fail_and_unlock",
                    )
                    result = _mark_silent_running_stall(task_id, chat_silent or SILENT_RUNNING_STALL_SECONDS)
                    break
                silent_stall_probed = True
            else:
                probing_silent_stall = _should_probe_silent_running_stall(
                    time.monotonic(), last_real_activity_at, chat_silent
                )
            if maclator_host and result.get("status") in {"submission_unknown", "conversation_not_found"}:
                unconfirmed_streak += 1
                interval = (1.5, 2.5, 4.0)[min(unconfirmed_streak - 1, 2)]
            else:
                unconfirmed_streak = 0
                interval = max(0.1, 0.4 - (time.monotonic() - started))
        return result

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

    def preflight_reconcile(self, session, binding, tool, prior_turn_deadline, cancelled, *, skip_unsynced_replay=False):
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
                elif not skip_unsynced_replay and latest and latest.get("status") == "completed" and not latest.get("acp_delivered") and latest.get("reply"):
                    undelivered_task_id = latest["task_id"]
                elif not skip_unsynced_replay:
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
                                "**Gemini（已自动补同步上一轮回复）**\n\n" + m.get("markdown", m["text"])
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
                        self.deliver_reply(
                            db,
                            item,
                            item,
                            lambda text: self.text(session, "assistant", f"**Gemini（已自动补同步上一轮回复）**\n\n{text}"),
                        )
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

    @staticmethod
    def _goal_scopes(binding, pending, session, thread=""):
        scopes = []
        for candidate in (binding, pending, f"t3:{thread}" if thread else None, session):
            if isinstance(candidate, str) and candidate and candidate not in scopes:
                scopes.append(candidate)
        return scopes

    @staticmethod
    def _is_retryable_goal_turn_error(error) -> bool:
        if isinstance(error, server.BridgeBusy):
            return True
        msg = str(error or "").lower()
        if not msg:
            return False
        if any(
            tok in msg
            for tok in (
                "may have received",
                "可能已收到",
                "submission_unconfirmed",
                "cancelled",
                "already has a prompt",
                "已有正在进行中的请求",
            )
        ):
            return False
        return any(
            tok in msg
            for tok in (
                "not_submitted",
                "did not submit",
                "helper_timeout",
                "helper_busy",
                "bridge busy",
                "daemon_unavailable",
                "window_unavailable",
                "gemini_not_frontmost",
                "screen_locked",
                "temporarily unavailable",
                "connection reset",
                "broken pipe",
                "暂未就绪",
                "未能响应",
            )
        )

    def _emit_goal_plan(
        self,
        session,
        goal,
        *,
        current_turn=None,
        stage_text="",
        status_override=None,
        reason="",
    ):
        if not session or not isinstance(goal, dict):
            return
        entries = acp_goal.build_goal_plan_entries(
            goal,
            current_turn=current_turn,
            stage_text=stage_text,
            status_override=status_override,
            reason=reason,
        )
        key = tuple((e.get("content"), e.get("priority"), e.get("status")) for e in entries)
        with self.state_lock:
            if self._last_goal_plan_entries.get(session) == key:
                return
            self._last_goal_plan_entries[session] = key
        self.update(session, {"sessionUpdate": "plan", "entries": entries})

    def _handle_goal_control(self, cmd, payload, *, scopes):
        if cmd == "status":
            return acp_goal.format_goal_status(self.goal_store.get(scopes))
        if cmd == "history":
            return acp_goal.format_goal_history(self.goal_store.get(scopes))
        if cmd == "plan":
            if payload is None:
                return acp_goal.format_goal_plan_view(self.goal_store.get(scopes))
            parsed_ms = acp_goal.parse_manual_milestones(payload)
            if not parsed_ms:
                return "用法：`/goal plan` 查看当前阶段检查点，或 `/goal plan 阶段1; 阶段2; 阶段3` 手动设定。"
            updated = self.goal_store.set_milestones(scopes, parsed_ms)
            if not updated:
                return "当前会话没有已设置的 Goal。请先使用 `/goal [--plan] <目标>` 创建。"
            return acp_goal.format_goal_plan_view(updated)
        if cmd == "list":
            goals = self.goal_store.list_goals(statuses=("active", "paused", "blocked"), limit=30)
            return acp_goal.format_goal_list(goals)
        if cmd == "pause":
            goal = self.goal_store.get(scopes)
            if not goal:
                return "当前会话没有进行中的 Goal。"
            updated = self.goal_store.update_status(scopes, "paused", reason="已由用户手动暂停")
            return f"⏸️ 已暂停 Goal（当前进度 {updated['iterations']}/{updated['max_turns']} 轮）。发送 `/goal resume` 可继续。"
        if cmd == "clear":
            if self.goal_store.clear(scopes):
                return "🧹 已清除当前会话的 Goal。"
            return "当前会话没有设置 Goal。"
        if cmd == "complete":
            goal = self.goal_store.get(scopes)
            if not goal:
                return "当前会话没有设置 Goal。"
            updated = self.goal_store.update_status(scopes, "completed", reason="已由用户手动标记完成")
            elapsed = acp_goal.format_duration(updated["elapsed_seconds"])
            return f"🎯 已将 Goal 标记为完成（共 {updated['iterations']} 轮，累计耗时 {elapsed}）。"
        if cmd == "max":
            goal = self.goal_store.get(scopes)
            if not goal:
                return f"当前会话尚未设置 Goal。请先使用 `/goal <目标>` 启动后再用 `/goal max {payload}` 调整上限。"
            updated = self.goal_store.set_max_turns(scopes, payload)
            return f"⚙️ 已将当前 Goal 最大自动续跑轮数调整为 **{updated['max_turns']} 轮**（当前已完成 {updated['iterations']} 轮）。"
        return None

    def prompt(self, request_id, session, parts, cancelled, *, steer_hint=False, keep_session_hint=False):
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
            external_sender = acp_context.is_external_t3_sender(raw, context_session)
            message = user_prompt(raw, context_session)
            all_text = all(part.get("type") == "text" for part in parts)
            superagent_ctrl = (
                acp_skills.superagent_slash.parse_superagent_control(message)
                if all_text
                else None
            )
            if superagent_ctrl:
                sa_cmd, sa_arg = superagent_ctrl
                if sa_cmd == "gc" and "--apply" in sa_arg.split() and external_sender:
                    self.text(
                        session,
                        "assistant",
                        "拒绝执行：`/superagent gc --apply` 仅允许用户在主线程直接触发，不允许由外部线程或工具代发（可使用 `/superagent gc` 只读预览）。",
                    )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                protected = tuple(x for x in (binding, pending) if x)
                reply = acp_skills.superagent_slash.handle_superagent_control(
                    sa_cmd,
                    sa_arg,
                    protected_bindings=protected,
                )
                self.text(session, "assistant", reply)
                self.result(request_id, {"stopReason": "end_turn"})
                return
            message = acp_skills.superagent_slash.compose_slash_message(
                message,
                discover_fn=discover_skill_commands,
                caller_thread_id=thread or "",
                cwd=self.working_directories.get(session) or "",
            )
            sync_parsed = _parse_sync_command(message) if all_text else None
            goal_parsed = _parse_goal_command(message) if not sync_parsed else None
            handoff_parsed = _parse_handoff_command(message) if not (sync_parsed or goal_parsed) else None
            keep_parsed = _parse_keep_command(message) if (all_text and not (sync_parsed or goal_parsed or handoff_parsed)) else None
            if goal_parsed and not all_text and goal_parsed[0] in {"status", "history", "plan", "list", "pause", "clear", "complete", "max", "verify_status"}:
                goal_parsed = None
            goal_scopes = self._goal_scopes(binding, pending, session, thread)
            if keep_parsed:
                kcmd, kpayload = keep_parsed
                if kcmd == "status":
                    kept = bool(keep_session_hint) or _is_local_keep_session(goal_scopes)
                    state_label = "已开启（默认不丢会话）" if kept else "未开启（沿用默认长会话自动轮换策略）"
                    self.text(
                        session,
                        "assistant",
                        f"- **会话锁定状态**：**{state_label}**\n\n"
                        "用法：`/keep` 开启锁定、`/unkeep`（或 `/keep off`）解除锁定、`/keep status` 查看当前状态。",
                    )
                else:
                    enabled = bool(kpayload)
                    _set_local_keep_session(goal_scopes, enabled)
                    if enabled:
                        self.text(
                            session,
                            "assistant",
                            "🔒 已为当前线程开启 **不丢会话锁定（`/keep`）**：跳过长会话自动轮换（`auto_handoff`）。如需恢复默认策略，发送 `/unkeep`。",
                        )
                    else:
                        self.text(
                            session,
                            "assistant",
                            "🔓 已解除当前线程的 **不丢会话锁定（`/unkeep`）**，恢复默认长会话自动轮换策略。",
                        )
                self.result(request_id, {"stopReason": "end_turn"})
                return
            is_restart_notice = message.lstrip().startswith(RESTART_NOTICE)
            restart_goal_resume = False
            restart_task = None
            if not (sync_parsed or goal_parsed or handoff_parsed):
                try:
                    restart_task = t3_restart_task(message)
                except ValueError:
                    existing_for_restart = self.goal_store.get(goal_scopes)
                    if is_restart_notice and existing_for_restart and existing_for_restart["status"] == "active":
                        restart_goal_resume = True
                    else:
                        raise
                if not restart_task and is_restart_notice:
                    existing_for_restart = self.goal_store.get(goal_scopes)
                    if existing_for_restart and existing_for_restart["status"] == "active":
                        restart_goal_resume = True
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

            goal_drive = False
            active_goal = None
            if goal_parsed:
                gcmd, gpayload = goal_parsed
                if gcmd in {"status", "history", "plan", "list", "pause", "clear", "complete", "max"}:
                    self.text(session, "assistant", self._handle_goal_control(gcmd, gpayload, scopes=goal_scopes))
                    if gcmd in {"pause", "complete", "max", "plan"}:
                        refreshed = self.goal_store.get(goal_scopes)
                        if refreshed:
                            self._emit_goal_plan(session, refreshed)
                    elif gcmd == "clear":
                        with self.state_lock:
                            self._last_goal_plan_entries.pop(session, None)
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if gcmd == "verify_status":
                    cur_g = self.goal_store.get(goal_scopes)
                    if not cur_g:
                        self.text(session, "assistant", "当前会话没有已设置的 Goal。用法：`/goal [--verify \"<cmd>\"] [--cwd <path>] [--max <N>] <目标>`")
                    elif cur_g.get("verify_cmd"):
                        vcwd = cur_g.get("verify_cwd") or self.working_directories.get(session) or "(默认)"
                        self.text(
                            session,
                            "assistant",
                            f"🧪 **当前硬验收配置**：\n- 命令：`{cur_g['verify_cmd']}`\n- 目录：`{vcwd}`\n- 关闭：`/goal verify off`",
                        )
                    else:
                        self.text(session, "assistant", "🧪 当前 Goal 未设置硬验收命令。可用 `/goal verify [--cwd <path>] <验收命令>` 开启。")
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if gcmd == "verify":
                    if external_sender:
                        self.text(
                            session,
                            "assistant",
                            "🛡️ 出于安全限制，跨线程/工具代发消息不允许设置或修改 `/goal verify` 硬验收命令；请由用户在会话中直接输入。",
                        )
                        self.result(request_id, {"stopReason": "end_turn"})
                        return
                    v_opts, v_rem = acp_goal.extract_goal_flags(gpayload or "")
                    v_cmd = v_opts.get("verify_cmd") or v_rem
                    v_cwd_override = v_opts.get("verify_cwd") or None
                    if v_cmd:
                        check_cwd = v_cwd_override or self.working_directories.get(session) or ""
                        if check_cwd:
                            r_host, r_dir = acp_goal.resolve_verify_host_and_cwd(check_cwd)
                            if not r_dir:
                                self.text(
                                    session,
                                    "assistant",
                                    f"🛑 **硬验收目录预检失败**：本机及三端节点均未找到目录 `{check_cwd}`。\n"
                                    "请改用 `/goal verify --cwd <win-mac|lamac|deemac>:/path <验收命令>` 指定有效仓库目录。",
                                )
                                self.result(request_id, {"stopReason": "end_turn"})
                                return
                    updated_v = self.goal_store.set_verify_cmd(goal_scopes, v_cmd, verify_cwd=v_cwd_override)
                    if not updated_v:
                        self.text(session, "assistant", "当前会话没有已设置的 Goal。请先使用 `/goal [--verify \"<cmd>\"] <目标>` 创建。")
                    elif v_cmd:
                        cwd_tip = f"（目录：`{v_cwd_override}`）" if v_cwd_override else ""
                        self.text(session, "assistant", f"🧪 已为当前 Goal 设置硬验收命令：`{v_cmd}`{cwd_tip}")
                    else:
                        self.text(session, "assistant", "🧪 已关闭当前 Goal 的硬验收命令。")
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if gcmd == "set":
                    primary_scope = goal_scopes[0]
                    clean_obj, attach_suffix = acp_goal.split_goal_attachments(gpayload)
                    g_opts, objective_text = acp_goal.extract_goal_flags(clean_obj or gpayload.strip())
                    verify_cmd = g_opts["verify_cmd"]
                    verify_cwd = g_opts["verify_cwd"]
                    max_turns_opt = g_opts["max_turns"]
                    if (verify_cmd or verify_cwd) and external_sender:
                        self.text(
                            session,
                            "assistant",
                            "🛡️ 出于安全限制，跨线程/工具代发消息不允许携带 `--verify`/`--cwd` 宿主机命令参数；请去掉后重试或由用户在会话中直接发起。",
                        )
                        self.result(request_id, {"stopReason": "end_turn"})
                        return
                    if not objective_text:
                        raise ValueError("用法：`/goal [--verify \"<验收命令>\"] [--cwd <path>] [--max <N>] <目标描述>`")
                    verify_target_label = ""
                    if verify_cmd:
                        check_cwd = verify_cwd or self.working_directories.get(session) or ""
                        if check_cwd:
                            r_host, r_dir = acp_goal.resolve_verify_host_and_cwd(check_cwd)
                            if not r_dir:
                                self.text(
                                    session,
                                    "assistant",
                                    f"🛑 **硬验收目录预检失败（已拦截，未空跑）**：本机及三端节点均未找到目录 `{check_cwd}`。\n"
                                    "请改用 `--cwd <win-mac|lamac|deemac>:/path` 指定有效目录，或去掉 `--verify` 后重新发起。",
                                )
                                self.result(request_id, {"stopReason": "end_turn"})
                                return
                            if r_host:
                                verify_target_label = f" @ {r_host}:{r_dir}"
                    active_goal = self.goal_store.set_goal(
                        primary_scope,
                        objective_text,
                        max_turns=max_turns_opt,
                        verify_cmd=verify_cmd,
                        verify_cwd=verify_cwd,
                        old_scopes=goal_scopes,
                    )
                    goal_drive = True
                    message = acp_goal.build_initial_prompt(
                        active_goal,
                        attachment_suffix=attach_suffix,
                        plan_mode=bool(g_opts.get("plan_mode")),
                    )
                    verify_note = f"（硬验收：`{verify_cmd}`{verify_target_label}）" if verify_cmd else ""
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {
                            "type": "text",
                            "text": f"🎯 已启动 Goal（最多自动推进 {active_goal['max_turns']} 轮）{verify_note}：{active_goal['objective'][:120]}",
                        },
                    })
                    self._emit_goal_plan(session, active_goal, current_turn=1, stage_text="已启动，准备执行第 1 轮")
                elif gcmd in {"resume", "steer"}:
                    existing = self.goal_store.get(goal_scopes)
                    if not existing:
                        self.text(session, "assistant", "当前会话没有可恢复的 Goal。请先使用 `/goal <目标>` 创建。")
                        self.result(request_id, {"stopReason": "end_turn"})
                        return
                    if existing["status"] == "completed" and gcmd != "steer":
                        self.text(
                            session,
                            "assistant",
                            "当前 Goal 已标记完成。如需补充要求并重开继续推进，请发送 `/goal steer <补充要求>`；如需开启全新目标，请直接发送 `/goal <新目标>`。",
                        )
                        self.result(request_id, {"stopReason": "end_turn"})
                        return
                    active_goal = self.goal_store.update_status(
                        goal_scopes, "active", reason="", reset_limit=True,
                    )
                    goal_drive = True
                    clean_note, attach_suffix = acp_goal.split_goal_attachments(gpayload or "")
                    steer_text = clean_note or (gpayload or "").strip()
                    message = acp_goal.build_continuation_prompt(
                        active_goal,
                        is_resume=True,
                        steer_note=steer_text,
                        last_checkpoint=active_goal.get("last_reply_preview") or "",
                        attachment_suffix=attach_suffix,
                    )
                    thought_msg = (
                        f"🎯 已注入补充指令并继续推进 Goal（当前进度 {active_goal['iterations']}/{active_goal['max_turns']} 轮）…"
                        if steer_text
                        else f"▶️ 恢复 Goal（当前进度 {active_goal['iterations']}/{active_goal['max_turns']} 轮）…"
                    )
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": thought_msg},
                    })
                    self._emit_goal_plan(
                        session,
                        active_goal,
                        current_turn=int(active_goal["iterations"]) + 1,
                        stage_text="已注入补充指令，准备续跑" if steer_text else "恢复推进中",
                    )
            elif restart_goal_resume:
                active_goal = self.goal_store.get(goal_scopes)
                if active_goal and active_goal["status"] == "active":
                    goal_drive = True
                    message = acp_goal.build_continuation_prompt(
                        active_goal,
                        is_resume=True,
                        last_checkpoint=active_goal.get("last_reply_preview") or "",
                    )
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {
                            "type": "text",
                            "text": f"▶️ 检测到断连重启，自动续跑 Goal（当前进度 {active_goal['iterations']}/{active_goal['max_turns']} 轮）…",
                        },
                    })
                    self._emit_goal_plan(
                        session,
                        active_goal,
                        current_turn=int(active_goal["iterations"]) + 1,
                        stage_text="断连重启后自动续跑",
                    )
            elif handoff_parsed:
                handoff_tail = (handoff_parsed[1] or "").strip()
                if handoff_tail:
                    message = expand_skill_slash_command(handoff_tail)
                else:
                    message = "请承接以上历史上下文，简要确认当前进展并继续推进（如需完整历史细节请先调用 t3_thread_read 读取原线程）。"
                existing = self.goal_store.get(goal_scopes)
                if existing and existing["status"] == "active":
                    active_goal = existing
                    message = acp_goal.build_active_goal_reminder(active_goal) + message
            else:
                existing = self.goal_store.get(goal_scopes)
                if existing and existing["status"] == "active":
                    active_goal = existing
                    message = acp_goal.build_active_goal_reminder(active_goal) + expand_skill_slash_command(message)
                else:
                    message = expand_skill_slash_command(message)

            if cancelled.is_set():
                if goal_drive or active_goal:
                    self.goal_store.update_status(goal_scopes, "paused", reason="已停止当前轮次")
                self._mark_recent_cancel_finished(session, binding)
                self.result(request_id, {"stopReason": "cancelled"})
                return

            turn_steer_mode = False
            if not (goal_drive or active_goal):
                recent_cancel_steer = self._consume_recent_cancel_steer(session, binding)
                turn_steer_mode = bool(steer_hint or recent_cancel_steer)
            else:
                self._consume_recent_cancel_steer(session, binding)

            current_parts = parts
            current_context = context
            current_message = message
            loop_turn_index = 0
            turn_error_retries = 0
            tool_disconnect_retries = 0
            last_verify_fail_sig: tuple[int, str] | None = None
            verify_fail_streak = 0
            while True:
                cur_goal_snapshot = self.goal_store.get(goal_scopes) if (goal_drive or active_goal) else None
                next_turn_num = (int(cur_goal_snapshot["iterations"]) + 1) if cur_goal_snapshot else (loop_turn_index + 1)
                cur_max_turns = int(cur_goal_snapshot["max_turns"]) if cur_goal_snapshot else acp_goal.DEFAULT_MAX_TURNS
                cur_elapsed = float(cur_goal_snapshot.get("elapsed_seconds") or 0.0) if cur_goal_snapshot else 0.0
                if goal_drive or active_goal:
                    goal_badge = acp_goal.format_goal_turn_badge(next_turn_num, cur_max_turns, cur_elapsed)
                    with self.state_lock:
                        self._active_goal_turn_meta[session] = {
                            "badge": goal_badge,
                            "goal": dict(cur_goal_snapshot) if cur_goal_snapshot else None,
                            "turn_num": next_turn_num,
                            "max_turns": cur_max_turns,
                        }
                        if goal_drive:
                            self._pending_goal_turn_prefix[session] = acp_goal.format_goal_turn_header(
                                next_turn_num,
                                cur_max_turns,
                                cur_elapsed,
                                first_in_request=(loop_turn_index == 0),
                            )
                    if cur_goal_snapshot:
                        self._emit_goal_plan(
                            session,
                            cur_goal_snapshot,
                            current_turn=next_turn_num,
                            stage_text=f"正在执行第 {next_turn_num} 轮",
                        )
                turn_started = time.monotonic()
                with self.state_lock:
                    # Only dispatch owns a second interrupt channel for steer. Direct
                    # callers cancel via the supplied event, which must never be cleared.
                    active = self.active.get(session)
                    managed = active is not None and active[0] is cancelled
                    turn_cancelled = threading.Event() if managed else cancelled
                    self.turn_interrupts[session] = turn_cancelled
                    if managed and cancelled.is_set():
                        turn_cancelled.set()
                try:
                    turn_kwargs = {"goal_mode": bool(goal_drive or active_goal)}
                    if turn_steer_mode:
                        turn_kwargs["steer_mode"] = True
                    if handoff_parsed and loop_turn_index == 0:
                        turn_kwargs["handoff_mode"] = True
                    if keep_session_hint:
                        turn_kwargs["keep_session_hint"] = True
                    outcome, binding, raw_reply = self._execute_prompt_turn(
                        session,
                        current_parts,
                        current_message,
                        current_context,
                        binding,
                        pending,
                        thread,
                        turn_cancelled,
                        **turn_kwargs,
                    )
                except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as turn_err:
                    with self.state_lock:
                        self._pending_goal_turn_prefix.pop(session, None)
                        self._active_goal_turn_meta.pop(session, None)
                    if not goal_drive:
                        raise
                    if self._is_retryable_goal_turn_error(turn_err) and turn_error_retries < 1 and not cancelled.is_set():
                        turn_error_retries += 1
                        self.update(session, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {
                                "type": "text",
                                "text": f"⚠️ Goal 第 {next_turn_num} 轮遇到瞬态异常（{str(turn_err)[:100]}），3 秒后自动重试一次…",
                            },
                        })
                        if cur_goal_snapshot:
                            self._emit_goal_plan(
                                session,
                                cur_goal_snapshot,
                                current_turn=next_turn_num,
                                stage_text="遇到瞬态异常，3 秒后自动重试",
                            )
                        if cancelled.wait(3.0):
                            paused_cancel = self.goal_store.update_status(goal_scopes, "paused", reason="已停止当前轮次")
                            if paused_cancel:
                                self._emit_goal_plan(session, paused_cancel, status_override="cancelled")
                            self.result(request_id, {"stopReason": "cancelled"})
                            return
                        continue
                    paused = self.goal_store.update_status(
                        goal_scopes,
                        "paused",
                        reason=f"第 {next_turn_num} 轮执行异常：{str(turn_err)[:160]}",
                    )
                    if paused:
                        self._emit_goal_plan(session, paused, status_override="paused")
                    done_iters = paused["iterations"] if paused else max(0, next_turn_num - 1)
                    self.text(
                        session,
                        "assistant",
                        f"\n\n⏸️ **Goal 已自动暂停（执行异常）**：{acp_errors.format_user_error(str(turn_err))}\n"
                        f"已完成 {done_iters} 轮，环境恢复后发送 `/goal resume` 可从断点续跑。",
                    )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                finally:
                    with self.state_lock:
                        if self.turn_interrupts.get(session) is turn_cancelled:
                            self.turn_interrupts.pop(session, None)
                        self._pending_goal_turn_prefix.pop(session, None)
                        self._active_goal_turn_meta.pop(session, None)
                turn_error_retries = 0
                loop_turn_index += 1
                turn_elapsed = max(0.0, time.monotonic() - turn_started)
                if binding:
                    new_scopes = self._goal_scopes(binding, pending, session, thread)
                    if active_goal:
                        self.goal_store.bind_scope(goal_scopes, binding)
                    goal_scopes = new_scopes
                if outcome == "cancelled":
                    if not cancelled.is_set():
                        steers = self._consume_pending_steers(session)
                        if steers:
                            combined_steer = "\n\n".join(s["text"] for s in steers)
                            self.update(session, {
                                "sessionUpdate": "agent_thought_chunk",
                                "content": {"type": "text", "text": f"🧭 已打断上一轮生成，正在原 Gemini 会话中插入指令：{combined_steer[:120]}"},
                            })
                            current_parts = [{"type": "text", "text": combined_steer}]
                            current_context = ""
                            current_message = combined_steer
                            turn_steer_mode = True
                            continue
                    if goal_drive or active_goal:
                        paused_cancel = self.goal_store.update_status(goal_scopes, "paused", reason="已停止当前轮次")
                        if paused_cancel:
                            self._emit_goal_plan(session, paused_cancel, status_override="cancelled")
                    self._mark_recent_cancel_finished(session, binding)
                    self.result(request_id, {"stopReason": "cancelled"})
                    return
                if not (goal_drive or active_goal):
                    steers = self._consume_pending_steers(session)
                    if steers and not cancelled.is_set():
                        combined_steer = "\n\n".join(s["text"] for s in steers)
                        self.update(session, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": f"🧭 正在衔接执行中途引导（steer）：{combined_steer[:120]}"},
                        })
                        current_parts = [{"type": "text", "text": combined_steer}]
                        current_context = ""
                        current_message = combined_steer
                        turn_steer_mode = True
                        continue
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                live_steers = self._consume_pending_steers(session)
                live_steer_text = "\n\n".join(s["text"] for s in live_steers) if live_steers else ""
                kind, detail = acp_goal.evaluate_turn_reply(raw_reply or "")
                with self.state_lock:
                    turn_tool_calls = int(self._last_turn_tool_calls.get(session, 0) or 0)
                if kind == "complete" and live_steer_text:
                    # Mid-flight user steer overrides model's COMPLETE claim
                    kind = "continue"
                if kind == "complete":
                    verify_cmd = (cur_goal_snapshot or {}).get("verify_cmd") or ""
                    if verify_cmd:
                        self.update(session, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": f"🧪 正在执行硬验收命令：`{verify_cmd}`…"},
                        })
                        verify_cwd = (cur_goal_snapshot or {}).get("verify_cwd") or self.working_directories.get(session)
                        v_passed, v_rc, v_out = acp_goal.run_verify_command(
                            acp_goal.goal_verify_command(cur_goal_snapshot), verify_cwd, cancelled=cancelled,
                        )
                        if cancelled.is_set():
                            paused_c = self.goal_store.update_status(goal_scopes, "paused", reason="用户已取消（硬验收中止）")
                            if paused_c:
                                self._emit_goal_plan(session, paused_c, status_override="cancelled")
                            self.result(request_id, {"stopReason": "cancelled"})
                            return
                        if not v_passed:
                            if v_out.startswith(('UI_LOOP_STALE:', 'E2E_LOOP_STALE:')):
                                loop_name = 'E2E' if v_out.startswith('E2E_') else 'UI'
                                self.text(session, 'assistant', f'\n\n⚠️ 缺少本次 {loop_name} Loop 的验收记录，旧报告不能证明本次任务完成。')
                            is_host_cfg_err = acp_goal.is_host_verify_config_error(v_rc, v_out, verify_cwd)
                            fail_sig = (int(v_rc), (v_out or "").strip()[:300])
                            if fail_sig == last_verify_fail_sig:
                                verify_fail_streak += 1
                            else:
                                last_verify_fail_sig = fail_sig
                                verify_fail_streak = 1
                            fail_reason = (
                                f"宿主硬验收配置/目录不匹配 (exit={v_rc})"
                                if is_host_cfg_err
                                else f"硬验收失败 (exit={v_rc})"
                            )
                            updated_vfail = self.goal_store.record_turn(
                                goal_scopes,
                                elapsed_delta=turn_elapsed,
                                reply_text=raw_reply or "",
                                reason=fail_reason,
                                skip_stagnation=not is_host_cfg_err,
                                tool_calls=turn_tool_calls,
                                outcome="verify_fail",
                            )
                            if is_host_cfg_err or verify_fail_streak >= 2:
                                pause_reason = (
                                    f"宿主硬验收配置/目录不匹配 (exit={v_rc})，已熔断暂停"
                                    if is_host_cfg_err
                                    else f"硬验收连续 {verify_fail_streak} 轮相同报错 (exit={v_rc})，已熔断暂停"
                                )
                                paused_v = self.goal_store.update_status(goal_scopes, "paused", reason=pause_reason)
                                snippet = (v_out or "").strip()[:400]
                                self.text(
                                    session,
                                    "assistant",
                                    f"\n\n🛑 **{pause_reason}**\n"
                                    f"- 命令：`{verify_cmd}`\n"
                                    f"- 宿主目录：`{verify_cwd or '(未设置)'}`\n"
                                    + (f"- 输出摘要：`{snippet}`\n" if snippet else "")
                                    + "- 解除方式：发送 `/goal verify off` 或 `/goal verify \"<匹配当前仓库的命令>\"` 后 `/goal resume`，或发送 `/goal clear` 结束当前 Goal Mode。",
                                )
                                if paused_v:
                                    self._emit_goal_plan(session, paused_v, status_override="paused")
                                self.result(request_id, {"stopReason": "end_turn"})
                                return
                            self.text(
                                session,
                                "assistant",
                                f"\n\n⚠️ **硬验收未通过**（`{verify_cmd}` 退出码 `{v_rc}`），自动回灌报错继续修复…",
                            )
                            if updated_vfail and updated_vfail["iterations"] < updated_vfail["max_turns"] and not cancelled.is_set():
                                self._emit_goal_plan(
                                    session,
                                    updated_vfail,
                                    current_turn=int(updated_vfail["iterations"]) + 1,
                                    stage_text=f"硬验收失败 (exit={v_rc})，自动继续修复",
                                )
                                current_parts = [{"type": "text", "text": ""}]
                                current_context = ""
                                current_message = acp_goal.build_verify_failed_prompt(updated_vfail, verify_cmd, v_rc, v_out)
                                continue
                            paused_v = self.goal_store.update_status(goal_scopes, "paused", reason=f"硬验收失败 (exit={v_rc})")
                            if paused_v:
                                self._emit_goal_plan(session, paused_v, status_override="paused")
                            self.result(request_id, {"stopReason": "end_turn"})
                            return
                        last_verify_fail_sig = None
                        verify_fail_streak = 0
                        self.text(session, "assistant", f"\n\n✅ **硬验收通过**（`{verify_cmd}` exit=0）。")
                    done = self.goal_store.record_turn(
                        goal_scopes,
                        elapsed_delta=turn_elapsed,
                        reply_text=raw_reply or "",
                        status="completed",
                        reason=detail or "目标已完成并通过验证",
                        tool_calls=turn_tool_calls,
                        outcome="complete",
                    )
                    if done:
                        self._emit_goal_plan(session, done, status_override="completed", reason=done.get("last_reason") or "")
                    elapsed_str = acp_goal.format_duration(done["elapsed_seconds"] if done else turn_elapsed)
                    turns_done = done["iterations"] if done else 1
                    done_tools = int((done or {}).get("total_tool_calls") or 0)
                    done_rollovers = int((done or {}).get("rollover_count") or 0)
                    extra_stats = []
                    if done_tools > 0:
                        extra_stats.append(f"工具调用 {done_tools} 次")
                    if done_rollovers > 0:
                        extra_stats.append(f"自动续杯 {done_rollovers} 次")
                    stats_suffix = f" · {' · '.join(extra_stats)}" if extra_stats else ""
                    self.text(session, "assistant", f"\n\n🎯 **Goal 已达成**（共 {turns_done} 轮，累计耗时 {elapsed_str}{stats_suffix}）。")
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if kind == "blocked":
                    if (
                        goal_drive
                        and acp_goal.is_tool_budget_exhausted_reply(raw_reply or "")
                    ):
                        kind = "unmarked"
                    elif (
                        goal_drive
                        and acp_goal.is_transient_tool_disconnect_reply(raw_reply or "")
                        and tool_disconnect_retries < acp_goal.TRANSIENT_TOOL_RETRY_LIMIT
                    ):
                        kind = "unmarked"
                    else:
                        reason = detail or "需要人工确认或补充信息"
                        blocked = self.goal_store.record_turn(
                            goal_scopes,
                            elapsed_delta=turn_elapsed,
                            reply_text=raw_reply or "",
                            status="blocked",
                            reason=reason,
                            tool_calls=turn_tool_calls,
                            outcome="blocked",
                        )
                        if blocked:
                            self._emit_goal_plan(session, blocked, status_override="blocked", reason=reason)
                        turns_done = blocked["iterations"] if blocked else 1
                        self.text(
                            session,
                            "assistant",
                            f"\n\n⏸️ **Goal 已暂停（遇到阻塞）**：{reason}\n已完成 {turns_done} 轮，处理后可发送 `/goal resume` 或 `/goal steer <补充>` 继续。",
                        )
                        self.result(request_id, {"stopReason": "end_turn"})
                        return
                tool_budget_rollover = (
                    goal_drive
                    and kind == "unmarked"
                    and (
                        acp_goal.is_tool_budget_exhausted_reply(raw_reply or "")
                        or turn_tool_calls >= acp_goal.TOOL_BUDGET_HIGH_WATERMARK
                    )
                )
                transient_tool_disconnect = (
                    goal_drive
                    and not tool_budget_rollover
                    and kind == "unmarked"
                    and acp_goal.is_transient_tool_disconnect_reply(raw_reply or "")
                    and tool_disconnect_retries < acp_goal.TRANSIENT_TOOL_RETRY_LIMIT
                )
                slow_unmarked_rollover = (
                    goal_drive
                    and kind == "unmarked"
                    and not tool_budget_rollover
                    and not transient_tool_disconnect
                    and turn_elapsed >= acp_goal.SLOW_TURN_THRESHOLD_S
                )
                if transient_tool_disconnect:
                    tool_disconnect_retries += 1
                else:
                    tool_disconnect_retries = 0
                effective_rollover = tool_budget_rollover or slow_unmarked_rollover
                turn_outcome = (
                    "rollover" if effective_rollover
                    else ("disconnect" if transient_tool_disconnect else ("unmarked" if kind == "unmarked" else "continue"))
                )
                updated_goal = self.goal_store.record_turn(
                    goal_scopes,
                    elapsed_delta=turn_elapsed,
                    reply_text=raw_reply or "",
                    unmarked=(kind == "unmarked" and not transient_tool_disconnect and not effective_rollover),
                    skip_stagnation=transient_tool_disconnect,
                    tool_calls=turn_tool_calls,
                    outcome=turn_outcome,
                    is_rollover=effective_rollover,
                )
                if not goal_drive:
                    if updated_goal and updated_goal["status"] == "active":
                        self._emit_goal_plan(
                            session,
                            updated_goal,
                            status_override="paused",
                            reason="已处理补充消息，发送 /goal resume 可继续自动推进",
                        )
                        self.text(
                            session,
                            "assistant",
                            f"\n\n> 💡 当前 Goal 仍在进行中（已完成 {updated_goal['iterations']}/{updated_goal['max_turns']} 轮）。发送 `/goal resume` 继续自动推进，或 `/goal steer <补充>` 带指令续跑。",
                        )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if cancelled.is_set():
                    paused_cancel = self.goal_store.update_status(goal_scopes, "paused", reason="已停止当前轮次")
                    if paused_cancel:
                        self._emit_goal_plan(session, paused_cancel, status_override="cancelled")
                    self._mark_recent_cancel_finished(session, binding)
                    self.result(request_id, {"stopReason": "cancelled"})
                    return
                if not updated_goal or updated_goal["status"] != "active":
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if updated_goal["stagnant_streak"] >= acp_goal.STAGNANT_LIMIT:
                    paused_stagnant = self.goal_store.update_status(goal_scopes, "paused", reason="连续两轮回复无进展，已自动暂停")
                    if paused_stagnant:
                        self._emit_goal_plan(session, paused_stagnant, status_override="paused")
                    self.text(
                        session,
                        "assistant",
                        f"\n\n⏸️ **Goal 已自动暂停**：连续 {updated_goal['stagnant_streak']} 轮回复无新进展（已完成 {updated_goal['iterations']} 轮）。发送 `/goal resume` 或 `/goal steer <补充>` 可继续。",
                    )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if updated_goal.get("unmarked_streak", 0) >= acp_goal.UNMARKED_RETRY_LIMIT:
                    paused_unmarked = self.goal_store.update_status(
                        goal_scopes,
                        "paused",
                        reason=f"连续 {updated_goal['unmarked_streak']} 轮回复未输出 [GOAL_STATUS] 状态标记，已自动暂停",
                    )
                    if paused_unmarked:
                        self._emit_goal_plan(session, paused_unmarked, status_override="paused")
                    self.text(
                        session,
                        "assistant",
                        f"\n\n⏸️ **Goal 已自动暂停**：连续 {updated_goal['unmarked_streak']} 轮回复未输出 `[GOAL_STATUS]` 状态标记（已完成 {updated_goal['iterations']} 轮）。发送 `/goal resume` 可继续。",
                    )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if updated_goal["iterations"] >= updated_goal["max_turns"]:
                    paused_limit = self.goal_store.update_status(
                        goal_scopes,
                        "paused",
                        reason=f"已达自动续跑上限（{updated_goal['max_turns']} 轮）",
                    )
                    if paused_limit:
                        self._emit_goal_plan(session, paused_limit, status_override="paused")
                    self.text(
                        session,
                        "assistant",
                        f"\n\n⏸️ **Goal 已达本轮上限**（{updated_goal['iterations']}/{updated_goal['max_turns']} 轮）。发送 `/goal resume` 可继续下一批，或 `/goal max <N>` 调整上限。",
                    )
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if not binding:
                    paused_nobind = self.goal_store.update_status(goal_scopes, "paused", reason="未能获取会话绑定 ID，无法自动续跑")
                    if paused_nobind:
                        self._emit_goal_plan(session, paused_nobind, status_override="paused")
                    self.result(request_id, {"stopReason": "end_turn"})
                    return
                if tool_budget_rollover:
                    calls_suffix = f"（本轮工具调用 {turn_tool_calls} 次）" if turn_tool_calls > 0 else ""
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {
                            "type": "text",
                            "text": f"🎯 Goal 第 {updated_goal['iterations']}/{updated_goal['max_turns']} 轮已触达单轮工具配额{calls_suffix}，正在自动刷新配额续跑下一轮…",
                        },
                    })
                    self._emit_goal_plan(
                        session,
                        updated_goal,
                        current_turn=int(updated_goal["iterations"]) + 1,
                        stage_text=f"单轮工具配额已满{calls_suffix}，自动刷新配额续跑",
                    )
                elif transient_tool_disconnect:
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {
                            "type": "text",
                            "text": f"🎯 Goal 第 {updated_goal['iterations']}/{updated_goal['max_turns']} 轮检测到工具/设备瞬断，正在自动重试该步骤…",
                        },
                    })
                    self._emit_goal_plan(
                        session,
                        updated_goal,
                        current_turn=int(updated_goal["iterations"]) + 1,
                        stage_text="检测到工具/设备瞬断，正在自动重试",
                    )
                else:
                    self.update(session, {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {
                            "type": "text",
                            "text": f"🎯 Goal 第 {updated_goal['iterations']}/{updated_goal['max_turns']} 轮完成，自动继续推进下一轮…",
                        },
                    })
                    self._emit_goal_plan(
                        session,
                        updated_goal,
                        current_turn=int(updated_goal["iterations"]) + 1,
                        stage_text=f"第 {updated_goal['iterations']} 轮完成，自动继续第 {int(updated_goal['iterations']) + 1} 轮",
                    )
                auto_pace_hints = acp_goal.detect_turn_pacing_remediation(
                    updated_goal,
                    turn_elapsed=turn_elapsed,
                    turn_tool_calls=turn_tool_calls,
                    budget_rollover=effective_rollover,
                )
                current_parts = [{"type": "text", "text": ""}]
                current_context = ""
                current_message = acp_goal.build_continuation_prompt(
                    updated_goal,
                    is_resume=False,
                    steer_note=live_steer_text,
                    unmarked_nudge=(
                        kind == "unmarked"
                        and not transient_tool_disconnect
                        and not effective_rollover
                        and not live_steer_text
                    ),
                    tool_retry_nudge=transient_tool_disconnect,
                    budget_rollover=effective_rollover,
                    prev_tool_calls=turn_tool_calls,
                    last_checkpoint=acp_goal.extract_checkpoint_excerpt(raw_reply or ""),
                    auto_pace_hints=auto_pace_hints,
                )
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
            if isinstance(error, BrokenPipeError) or self._detached.is_set():
                return
            try:
                self.error(
                    request_id,
                    str(error),
                    bridge_code=getattr(error, "bridge_code", None),
                    task_id=getattr(error, "task_id", ""),
                )
            except BrokenPipeError:
                return

    @staticmethod
    def _binding_handoff_history(binding, *, max_turns=8, max_chars=5000):
        """Extract concise recent turns from a local binding as a history list for /handoff."""
        if not binding:
            return []
        try:
            with server.read_journal() as db:
                if db is None:
                    return []
                stored = server.binding(db, binding)
                msgs = stored.get("messages") or []
        except (OSError, ValueError, sqlite3.Error):
            return []
        if not msgs:
            return []
        chunks = []
        total = 0
        for msg in reversed(msgs[-max_turns:]):
            role = "User" if msg.get("role") == "user" else "Assistant"
            text = _strip_bridge_preambles(msg.get("markdown") or msg.get("text") or "")
            if not text:
                continue
            entry = f"{role}: {text[:1200]}"
            if total + len(entry) + 2 > max_chars and chunks:
                break
            chunks.append(entry)
            total += len(entry) + 2
        chunks.reverse()
        return chunks

    @staticmethod
    def _stale_binding_handoff(binding, *, max_turns=6, max_chars=4000):
        """Extract concise recent turns from a deleted/missing binding to seed a fresh conversation."""
        if not binding:
            return ""
        try:
            with server.read_journal() as db:
                if db is None:
                    return ""
                stored = server.binding(db, binding)
                msgs = stored.get("messages") or []
        except (OSError, ValueError, sqlite3.Error):
            return ""
        if not msgs:
            return ""
        chunks = []
        total = 0
        for msg in reversed(msgs[-max_turns:]):
            role = "User" if msg.get("role") == "user" else "Assistant"
            text = _strip_bridge_preambles(msg.get("markdown") or msg.get("text") or "")
            if not text:
                continue
            entry = f"{role}: {text[:1000]}"
            if total + len(entry) + 2 > max_chars and chunks:
                break
            chunks.append(entry)
            total += len(entry) + 2
        if not chunks:
            return ""
        chunks.reverse()
        return (
            "Previous Gemini conversation was no longer available; continuing here with recent context:\n\n"
            + "\n\n".join(chunks)
            + "\n\nCurrent request:\n"
        )

    def _check_long_conversation_auto_handoff(self, binding, *, now_ts=None):
        """Return metrics dict when the bound Gemini conversation exceeds limits AND is idle/quiet."""
        if not binding:
            return None
        cfg = _auto_handoff_config()
        max_turns = cfg["max_turns"]
        max_bytes = cfg["max_bytes"]
        if max_turns <= 0 and max_bytes <= 0:
            return None
        conv_id = None
        cached_msgs = []
        last_active_ts = 0.0
        try:
            with server.read_journal() as db:
                if db is not None:
                    stored = server.binding(db, binding)
                    conv_id = stored.get("conversation_id")
                    cached_msgs = stored.get("messages") or []
                    last_active_ts = max(last_active_ts, _normalize_unix_ts(stored.get("updated_at")))
        except (ValueError, OSError, sqlite3.Error):
            return None
        turns_count = 0
        total_bytes = 0
        if conv_id:
            try:
                import chatstore as _chatstore
                cs = _chatstore.read_chatstore_turns(conv_id)
                if cs:
                    last_active_ts = max(last_active_ts, _normalize_unix_ts(cs.get("updated_at")))
                    turns = cs.get("turns") or []
                    if turns:
                        turns_count = len(turns)
                        total_bytes = sum(int(t.get("bytes") or 0) for t in turns if isinstance(t, dict))
                        for t in turns:
                            if isinstance(t, dict):
                                last_active_ts = max(last_active_ts, _normalize_unix_ts(t.get("created_at")))
            except Exception:  # noqa: BLE001 - best-effort ChatStore read
                pass
        if turns_count == 0 and cached_msgs:
            turns_count = len(cached_msgs)
            total_bytes = sum(
                len(str(m.get("text") or "").encode("utf-8", "ignore"))
                for m in cached_msgs
                if isinstance(m, dict)
            )
        hit_turns = max_turns > 0 and turns_count >= max_turns
        hit_bytes = max_bytes > 0 and total_bytes >= max_bytes
        if not (hit_turns or hit_bytes):
            return None
        now_val = float(time.time() if now_ts is None else now_ts)
        gate_reason = _auto_handoff_gate_reason(
            last_active_ts,
            now_ts=now_val,
            min_idle_seconds=cfg["min_idle_seconds"],
            quiet_start_hour=cfg["quiet_window_start_hour"],
            quiet_end_hour=cfg["quiet_window_end_hour"],
            quiet_min_idle_seconds=cfg["quiet_window_min_idle_seconds"],
        )
        if not gate_reason:
            return None
        return {
            "conversation_id": conv_id or "",
            "turns": turns_count,
            "bytes": total_bytes,
            "max_turns": max_turns,
            "max_bytes": max_bytes,
            "reason": gate_reason,
            "idle_seconds": int(max(0.0, now_val - last_active_ts)),
        }

    def _prepare_turn_payload(
        self,
        session,
        parts,
        message,
        context,
        binding,
        pending,
        thread,
        task_id,
        staging,
        *,
        goal_mode=False,
        steer_mode=False,
        handoff_mode=False,
        keep_session_hint=False,
    ):
        """Resolve handoff/steer context, attachments, preamble, and model selection for a prompt turn."""
        context_session = binding or pending
        auto_handoff_info = None
        keep_active = bool(keep_session_hint) or _is_local_keep_session(
            self._goal_scopes(binding, pending, session, thread)
        )
        if binding and not handoff_mode and not steer_mode and not goal_mode and not keep_active:
            auto_handoff_info = self._check_long_conversation_auto_handoff(binding)
            if auto_handoff_info:
                handoff_mode = True
                acp_errors.record_diagnostic(
                    task_id=task_id,
                    phase="submit",
                    code="long_conversation_auto_handoff",
                    recovery_action="auto_handoff_new_conversation",
                    detail=(
                        f"conv={auto_handoff_info['conversation_id']} "
                        f"turns={auto_handoff_info['turns']}/{auto_handoff_info['max_turns']} "
                        f"bytes={auto_handoff_info['bytes']}/{auto_handoff_info['max_bytes']} "
                        f"reason={auto_handoff_info.get('reason', '')} "
                        f"idle={auto_handoff_info.get('idle_seconds', 0)}s"
                    ),
                )
        effective_steer = bool(steer_mode and binding and not handoff_mode)
        if handoff_mode:
            items, history = handoff_history(context, context_session)
            handoff_ref = _handoff_source_thread(context, context_session) if history else None
            switch_back_ref = None
            if not history and thread and not thread.startswith(THREAD_PREFIX):
                fb_history, fb_ref = acp_context.fallback_t3_thread_history(
                    thread, message, acp_mod=sys.modules[__name__],
                )
                if fb_history:
                    history = fb_history
                    handoff_ref = fb_ref
            if not history and binding:
                history = self._binding_handoff_history(binding)
            if not handoff_ref and thread and not thread.startswith(THREAD_PREFIX):
                handoff_ref = acp_context.build_t3_thread_ref(
                    thread, acp_mod=sys.modules[__name__],
                )
        elif effective_steer:
            items, history = [], []
            handoff_ref = None
            switch_back_ref = None
        else:
            items, history = handoff_history(context, context_session)
            handoff_ref = _handoff_source_thread(context, context_session) if history else None
            switch_back_ref = None
            reentered_binding = False
            if binding and session and not BINDING_ID.fullmatch(session):
                with server.read_journal() as db:
                    if db is not None:
                        try:
                            prev_acp_sid = server.binding(db, binding).get("acp_session_id")
                            if prev_acp_sid and prev_acp_sid != session:
                                reentered_binding = True
                        except ValueError:
                            pass
            other_provider_intervened = bool(
                binding
                and thread
                and not thread.startswith(THREAD_PREFIX)
                and not remote_mode()
                and t3_adapter.has_intervening_other_provider_run(t3_userdata(), thread)
            )
            if not history and thread and not thread.startswith(THREAD_PREFIX):
                if not binding or reentered_binding or other_provider_intervened:
                    fb_history, fb_ref = acp_context.fallback_t3_thread_history(
                        thread, message, acp_mod=sys.modules[__name__],
                    )
                    if fb_history:
                        history = fb_history
                        handoff_ref = fb_ref
                    elif binding and (reentered_binding or other_provider_intervened):
                        switch_back_ref = acp_context.build_t3_thread_ref(
                            thread, acp_mod=sys.modules[__name__],
                        )
        files, references = prompt_attachments(parts, staging)
        message = t3_saved_attachments(message, files)
        native_images, _ = server.split_bridge_and_native_files(files)
        with self.state_lock:
            cwd = self.working_directories.get(session)
        is_followup = bool(binding and not handoff_mode)
        message = bridge_prompt(
            message, files, references, history, cwd, staging,
            compact=is_followup, steer=effective_steer,
            handoff_thread=handoff_ref, switch_back_thread=switch_back_ref,
        )
        # 本机工具引导：默认走原生 terminal / task MCP；首轮完整提示，续轮紧凑提醒，steer 零冗余注入
        tools_cwd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        preamble = ""
        if policy_shim is not None and cwd and not effective_steer:
            try:
                preamble = policy_shim.preamble(tools_cwd, compact=is_followup)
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
        if native_images:
            args["files"] = native_images
        if binding:
            args["binding_id"] = binding
        if model != MODEL:
            models = task_models()
            selected = models.get(model_identity.resolve_slug(model, models))
            if selected is None:
                effort = "default"
                self.update(session, {"sessionUpdate": "agent_thought_chunk", "content": {
                    "type": "text", "text": "The saved Gemini model is unavailable. Using Gemini’s current selection.",
                }})
            else:
                args["model"] = selected["label"]
        if effort == "default":
            args["effort"] = "low"
        else:
            args["effort"] = effort
        return args, message, items, handoff_mode, auto_handoff_info, effective_steer

    def _finalize_completed_turn(
        self,
        session,
        pending,
        binding,
        task_id,
        message,
        result,
        tool,
        prior_progress,
        cancelled,
        *,
        goal_mode=False,
    ):
        """Handle leaked text tool-call followup, reply delivery, and journal/ChatStore sync."""
        ran_tool_loop = False
        candidate_reply = server.prefer_complete_markdown(result.get("reply_markdown"), result.get("reply") or "")
        if acp_context.is_leaked_text_tool_call(candidate_reply, local_tools_mod=None):
            self._mark_internal_tool_turn_delivered(task_id)
            follow_id = "acp-" + uuid.uuid4().hex
            follow_message = (
                "文本协议的 ```tool_call 代码块已停用，不会被 Bridge 解析执行。"
                "请不要在回复中输出 ```tool_call JSON，改为直接调用已接入的原生 terminal MCP 工具"
                "（例如 task、start_process、read_file、write_file）完成上一步操作并给出最终答复。"
            )
            follow_args = {
                "task_id": follow_id,
                "message": follow_message,
                "timeout_seconds": server.MAX_TRACKING_SECONDS,
                "continue_from_task_id": task_id,
            }
            with self.state_lock:
                prev_active_task_id = self.active_task_ids.get(session)
                self.active_task_ids[session] = follow_id
            try:
                follow_result = self.submit_tool_followup(session, follow_args, cancelled, tool)
            except Exception:
                with self.state_lock:
                    if prev_active_task_id is None:
                        self.active_task_ids.pop(session, None)
                    else:
                        self.active_task_ids[session] = prev_active_task_id
                raise
            if isinstance(follow_result, dict) and follow_result.get("status") == "completed":
                result = follow_result
                task_id = follow_id
                binding = binding or result.get("binding_id")
                ran_tool_loop = True
            elif not isinstance(follow_result, dict) or follow_result.get("status") in {"not_submitted", "busy", "task_failed"}:
                with self.state_lock:
                    if prev_active_task_id is None:
                        self.active_task_ids.pop(session, None)
                    else:
                        self.active_task_ids[session] = prev_active_task_id
        raw_reply = server.prefer_complete_markdown(result.get("reply_markdown"), result.get("reply", ""))
        with self.state_lock:
            turn_prefix = self._pending_goal_turn_prefix.pop(session, "") if goal_mode else ""
            turn_goal = self._active_goal_turn_meta.get(session, {}).get('goal') if goal_mode else None
        if (turn_goal and acp_goal.loop_request_id(turn_goal)
                and acp_goal.evaluate_turn_reply(raw_reply)[0] == 'complete'):
            loop_name = 'UI' if acp_goal.ui_request_id(turn_goal) else 'E2E'
            turn_prefix += f'以下为模型自述，等待 Bridge 核对本轮 {loop_name} Loop 验收记录。\n\n'
        with server.journal(wait_seconds=8) as db:
            self.deliver_reply(
                db,
                server.read_task(db, task_id),
                result,
                lambda text: self.text(
                    session,
                    "assistant",
                    turn_prefix + (acp_goal.strip_goal_status_tag(text) if goal_mode else text),
                ),
            )
        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "completed",
                              **({"content": []} if prior_progress[1] else {})})
        binding = binding or result.get("binding_id")
        with self.state_lock:
            pending_selection = self.selections.get(pending)
        try:
            with server.journal(wait_seconds=8) as db:
                if binding:
                    stored = server.binding(db, binding)
                    prev_cursor = list(stored.get("sync_cursor", []))
                    if result.get('image_route') == 'terminal':
                        # Sync must match the prompt Gemini actually received, including
                        # this turn's unique image paths, even after copies are removed.
                        submitted = server.read_task(db, task_id) or {}
                        message = submitted.get('prompt_text') or submitted.get('acp_first_prompt') or message
                    own_turn = [{"role": "user", "text": message}, {"role": "assistant", "text": result["reply"]}]
                    turns = []
                    try:
                        import chatstore as _chatstore
                        cs = _chatstore.read_chatstore_turns(stored.get("conversation_id"))
                        if cs and cs.get("turns"):
                            turns = cs["turns"]
                    except Exception:
                        turns = []
                    delivery_receipts.apply_delivery_receipt(
                        stored, turns, delivered_messages=own_turn, previous_cursor=prev_cursor,
                        ran_tool_loop=ran_tool_loop, identity_fn=server.message_identity,
                    )
                    if pending_selection is not None:
                        stored.setdefault("acp_selection", pending_selection)
                    if session and session != PROBE_SESSION and not BINDING_ID.fullmatch(session):
                        sids = stored.get("acp_session_ids") if isinstance(stored.get("acp_session_ids"), list) else []
                        if session not in sids:
                            stored["acp_session_ids"] = [*sids, session]
                    server.save_conversation(db, stored)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            print(f"Unable to record ACP delivery for {task_id}: {error}", file=sys.stderr)
        return task_id, binding, raw_reply

    def _execute_prompt_turn(self, session, parts, message, context, binding, pending, thread, cancelled, *, goal_mode=False, steer_mode=False, handoff_mode=False, keep_session_hint=False):
        staging = None
        submitted = False
        tool = None
        input_request = None
        task_id = None
        stop_waited = False
        registered_watch_conv_id = None
        watch_stream = None
        live_progress = None
        try:
            task_id = "acp-" + uuid.uuid4().hex
            with self.state_lock:
                self.active_task_ids[session] = task_id
            staging = server.SUPPORT / "acp-attachments" / task_id
            args, message, items, handoff_mode, auto_handoff_info, effective_steer = self._prepare_turn_payload(
                session, parts, message, context, binding, pending, thread, task_id, staging,
                goal_mode=goal_mode, steer_mode=steer_mode, handoff_mode=handoff_mode,
                keep_session_hint=keep_session_hint,
            )
            deadline = time.monotonic() + UI_QUEUE_SECONDS
            prior_turn_deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
            with self.state_lock:
                goal_turn_meta = dict(self._active_goal_turn_meta.get(session) or {}) if goal_mode else {}
            goal_badge = str(goal_turn_meta.get("badge") or "").strip()
            goal_snap_for_plan = goal_turn_meta.get("goal") if isinstance(goal_turn_meta.get("goal"), dict) else None
            goal_turn_for_plan = goal_turn_meta.get("turn_num")

            def _with_goal_badge(raw_title):
                if not raw_title or not goal_badge:
                    return raw_title
                if raw_title.startswith(goal_badge):
                    return raw_title
                return f"{goal_badge} {raw_title}"

            tool = {"toolCallId": task_id}
            self.update(session, {"sessionUpdate": "tool_call", **tool,
                                  "title": _with_goal_badge("Waiting for the Gemini Desktop window"), "status": "pending"})
            requested_effort = args.get("effort") or "low"
            mcp_intent = _prompt_has_mcp_intent(parts)
            web_eligible = (
                not handoff_mode and not goal_mode and not steer_mode
                and (requested_effort != "low" or mcp_intent)
                and args.get("mode", "task") == "task" and not args.get("files")
            )
            if binding and not web_eligible and not handoff_mode and not self.preflight_reconcile(
                session, binding, tool, prior_turn_deadline, cancelled, skip_unsynced_replay=effective_steer
            ):
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                      "title": _with_goal_badge("Gemini submission cancelled")})
                return ("cancelled", binding, None)
            waiting_for_binding = False
            transient_retries = 0
            rebind_attempted = False
            composer_busy_stop_retried = False
            orig_rehome_binding = None
            rehome_acp_session = None
            if handoff_mode:
                if binding:
                    orig_rehome_binding = binding
                    prefix_tag = "autorotate" if auto_handoff_info else "handoff"
                    rehome_acp_session = f"{prefix_tag}-{orig_rehome_binding}-{uuid.uuid4().hex[:8]}"
                    args.pop("binding_id", None)
                    binding = None
                if auto_handoff_info:
                    kb = max(1, auto_handoff_info["bytes"] // 1024)
                    idle_min = max(1, int(auto_handoff_info.get("idle_seconds") or 0) // 60)
                    reason_tag = (
                        f"已跨夜间静默窗口（静默 {idle_min} 分钟）"
                        if auto_handoff_info.get("reason") == "quiet_window"
                        else f"已静默 {idle_min} 分钟"
                    )
                    notice_text = (
                        f"当前 Gemini 会话较长（{auto_handoff_info['turns']} 轮 / {kb} KB）且{reason_tag}，"
                        "已自动丢弃旧会话并新开轻量会话挂载原 T3 Thread，已注入上下文与 t3_thread_read 指引继续…"
                    )
                else:
                    notice_text = "正在一键转交到全新的本地 Gemini 会话，已复用原上下文并挂载 T3 Thread handoff 与 t3_thread_read MCP 指引…"
                self.update(session, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": notice_text,
                    },
                })
            if web_eligible:
                web = WebRouter({"fallback": "off", "mcp": True})
                web_model = args.get("model")
                if not web_model:
                    try:
                        desktop_models = task_models()
                        selected_desktop = next(
                            (entry for entry in desktop_models.values() if entry.get("selected")),
                            None,
                        )
                        if selected_desktop:
                            web_model = selected_desktop.get("label")
                    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                        web_model = None
                if isinstance(web_model, str) and web_model and not web_model.startswith("gemini-"):
                    web_model = model_identity.model_slug(web_model)
                request = {"model": web_model, "effort": requested_effort,
                           "parts": [{"type": "text", "text": args.get("message", "")}],
                           "web_chat": True}
                selected = None
                for web_attempt in range(3):
                    selected = web.select(request)
                    if selected:
                        break
                    if web_attempt < 2:
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                              "status": "pending",
                                              "title": _with_goal_badge(
                                                  f"Web Bridge 暂时没有可用模型，正在自动恢复 ({web_attempt + 1}/2)…"
                                              )})
                        if cancelled.wait(5.0):
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                                  "status": "failed",
                                                  "title": _with_goal_badge("Gemini submission cancelled")})
                            return ("cancelled", binding, None)
                        web.refresh_models()
                if not selected:
                    reason = web.availability_reason()
                    if reason in {"web_unreachable", "web_auth_unavailable", "web_no_task_models"}:
                        raise RuntimeError(
                            f"Web Bridge temporarily unavailable ({reason}). Please retry after automatic recovery."
                        )
                    selection_reason = getattr(web, "selection_reason", lambda _request: None)(request)
                    if selection_reason == "web_model_unavailable":
                        raise RuntimeError(
                            f"Web Task model is unavailable on this node: {web_model or 'auto'}."
                        )
                    if selection_reason == "web_effort_unavailable":
                        raise RuntimeError(f"Web Task does not provide the requested thinking level: {requested_effort}.")
                    raise RuntimeError(f"Web Task cannot select model or thinking level: {web_model or 'auto'} / {requested_effort}.")
                expected_web_model = str(web_model or "").removesuffix("-task")
                expected_web_model = {
                    model_identity.TIERS["fast"][0]: "gemini-helium",
                    model_identity.TIERS["deep"][0]: "gemini-neon",
                    model_identity.TIERS["complex"][0]: "gemini-carbon",
                }.get(expected_web_model, expected_web_model)
                actual_web_model = str(selected.get("id") or "").removesuffix("-task")
                if expected_web_model and actual_web_model != expected_web_model:
                    raise RuntimeError(
                        f"web_model_mismatch expected={expected_web_model} actual={actual_web_model}"
                    )
                self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                      "title": _with_goal_badge("Web Bridge Task"), "status": "running"})
                streamed_parts = []
                def _web_notify(item):
                    if not isinstance(item, dict):
                        return
                    thought = item.get("reasoning_content")
                    if thought:
                        self.update(session, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": thought},
                        })
                    chunk = item.get("content")
                    if chunk:
                        streamed_parts.append(chunk)
                        self.text(session, "assistant", chunk)
                try:
                    wire_model = selected.get("wire_id")
                    if wire_model and wire_model != selected.get("id"):
                        result = web.complete(
                            task_id, selected["id"], args["message"], requested_effort,
                            _web_notify, cancelled.is_set, wire_model,
                        )
                    else:
                        result = web.complete(
                            task_id, selected["id"], args["message"], requested_effort,
                            _web_notify, cancelled.is_set,
                        )
                except WebFailure as error:
                    self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed"})
                    raise RuntimeError(f"Web Task failed: {error.code}")
                reply = result["content"]
                streamed = "".join(streamed_parts)
                if not streamed:
                    self.text(session, "assistant", reply)
                elif reply.startswith(streamed) and len(reply) > len(streamed):
                    self.text(session, "assistant", reply[len(streamed):])
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "completed"})
                return ("completed", binding, reply)
            while True:
                try:
                    if rehome_acp_session:
                        first_task = {"acp_session": rehome_acp_session}
                    else:
                        first_task = {"acp_session": pending} if not binding else {"queue_bound": True}
                    result = server.call("gemini_submit_task", args, handoff_items=items, cancelled=cancelled, **first_task)
                    if result.get("code") == server.NATIVE_BINDING_PENDING:
                        if not waiting_for_binding:
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                                  "title": _with_goal_badge("Waiting for Gemini to identify the previous task")})
                            waiting_for_binding = True
                        raise server.BridgeBusy(result["detail"])
                    if binding and result.get("code") == server.BOUND_TASK_PENDING:
                        if time.monotonic() >= prior_turn_deadline:
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": _with_goal_badge("Previous Gemini task tracking timed out")})
                            return ("failed", binding, None)
                        if not self.wait_for_previous_turn(
                            session, tool, result["active_task_id"], prior_turn_deadline, cancelled
                        ):
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": _with_goal_badge("Gemini submission cancelled")})
                            return ("cancelled", binding, None)
                        if time.monotonic() >= prior_turn_deadline:
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": _with_goal_badge("Previous Gemini task tracking timed out")})
                            return ("failed", binding, None)
                        deadline = time.monotonic() + UI_QUEUE_SECONDS
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                              "title": _with_goal_badge("Waiting for the Gemini Desktop window")})
                        continue
                    # Reopening the picker after a partial upload can duplicate chips
                    # or replace the original timeout with file_not_attached.
                    if (args.get("files") and result.get("status") == "not_submitted"
                            and result.get("retry_safe") is not True):
                        break
                    if (
                        binding
                        and result.get("status") == "not_submitted"
                        and not result.get("may_have_submitted")
                        and result.get("code") == "composer_busy"
                        and not composer_busy_stop_retried
                        and not cancelled.is_set()
                    ):
                        composer_busy_stop_retried = True
                        stopped_stale, stale_s = _maybe_auto_stop_stale_composer_busy(
                            binding,
                            conv_id=result.get("conversation_id"),
                            mode=args.get("mode") or "task",
                        )
                        if stopped_stale:
                            stale_min = max(1, int(round((stale_s or SILENT_RUNNING_STALL_SECONDS) / 60.0)))
                            acp_errors.record_diagnostic(
                                task_id=task_id,
                                phase="submit",
                                code="composer_busy_stale_auto_stop",
                                recovery_action="auto_stop_and_retry_submit",
                                detail=f"silent_s={int(stale_s or 0)}",
                            )
                            self.update(session, {
                                "sessionUpdate": "tool_call_update", **tool,
                                "status": "pending",
                                "title": _with_goal_badge(
                                    f"检测到 Gemini 输入框已静默卡住约 {stale_min} 分钟，已自动停止并重试提交…"
                                ),
                            })
                            task_id = f"acp-{uuid.uuid4().hex}"
                            args["task_id"] = task_id
                            with self.state_lock:
                                self.active_task_ids[session] = task_id
                            if not cancelled.wait(0.8):
                                continue
                    if (
                        binding
                        and result.get("status") == "not_submitted"
                        and not result.get("may_have_submitted")
                        and result.get("code") in {"conversation_deleted_or_missing", "conversation_not_found"}
                        and not rebind_attempted
                        and not cancelled.is_set()
                    ):
                        rebind_attempted = True
                        orig_rehome_binding = binding
                        rehome_acp_session = f"rehome-{orig_rehome_binding}-{uuid.uuid4().hex[:8]}"
                        acp_errors.record_diagnostic(
                            task_id=task_id,
                            phase="submit",
                            code=str(result.get("code") or "conversation_deleted_or_missing"),
                            recovery_action="auto_rebind_new_conversation",
                            detail=str(result.get("detail") or ""),
                        )
                        handoff = self._stale_binding_handoff(binding)
                        if handoff and not args["message"].startswith("Previous Gemini conversation was no longer available"):
                            combined = handoff + args["message"]
                            if len(combined) > server.MAX_MESSAGE_CHARS:
                                combined = combined[: server.MAX_MESSAGE_CHARS]
                            args["message"] = combined
                        args.pop("binding_id", None)
                        binding = None
                        task_id = f"acp-{uuid.uuid4().hex}"
                        args["task_id"] = task_id
                        with self.state_lock:
                            self.active_task_ids[session] = task_id
                        self.update(session, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {
                                "type": "text",
                                "text": "原 Gemini 会话已不存在，Bridge 正在自动创建新会话并携带最近上下文继续…",
                            },
                        })
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                              "title": _with_goal_badge("原会话缺失，正在自动重建会话并发送…")})
                        continue
                    if (
                        result.get("status") == "not_submitted"
                        and not result.get("may_have_submitted")
                        and result.get("code") in RETRYABLE_NOT_SUBMITTED_CODES
                        and not _is_non_retryable_user_draft(result)
                        and transient_retries < MAX_SUBMIT_TRANSIENT_RETRIES
                        and not cancelled.is_set()
                    ):
                        transient_retries += 1
                        code = str(result.get("code") or "not_submitted")
                        acp_errors.record_diagnostic(
                            task_id=task_id,
                            phase="submit",
                            code=code,
                            recovery_action=f"transient_retry_{transient_retries}",
                            detail=str(result.get("detail") or ""),
                        )
                        background_recovery = code == "background_unavailable"
                        if background_recovery:
                            bridge_gate.write_watchdog_nudge(
                                server.SUPPORT,
                                "background_unavailable",
                                host_node=os.environ.get("GEMINI_BRIDGE_NODE", ""),
                            )
                        delay = (8.0 * transient_retries) if background_recovery else (1.5 * transient_retries)
                        recovery_label = (
                            "免打扰窗口正在自动恢复专属虚拟屏"
                            if background_recovery else "Gemini 界面暂未就绪"
                        )
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "pending",
                                              "title": _with_goal_badge(
                                                  f"{recovery_label}，正在自动重试 ({transient_retries}/{MAX_SUBMIT_TRANSIENT_RETRIES})…"
                                              )})
                        if cancelled.wait(delay):
                            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                                  "title": _with_goal_badge("Gemini submission cancelled")})
                            return ("cancelled", binding, None)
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
                                              "title": _with_goal_badge("Gemini submission cancelled")})
                        return ("cancelled", binding, None)
                    if time.monotonic() >= deadline:
                        raise
            if result["status"] in {"busy", "not_submitted"} and cancelled.is_set():
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                      "title": _with_goal_badge("Gemini submission cancelled")})
                return ("cancelled", binding, None)
            if result["status"] in {"busy", "not_submitted"}:
                raise ACPBridgeError(
                    result.get("detail", "Gemini did not submit the prompt."),
                    bridge_code=result.get("code"),
                    task_id=task_id,
                )
            if orig_rehome_binding:
                self._rehome_binding_from_submission(orig_rehome_binding, result, task_id)
                binding = orig_rehome_binding
            else:
                binding = binding or result.get("binding_id")
            if binding:
                remember_t3_thread(binding, acp_session=session, allow_env=True)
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
                                  "title": _with_goal_badge(verifying if result["status"] == "submission_unknown" else "Gemini Desktop"),
                                  "status": "in_progress"})
            live_progress = LiveProgressTracker(
                task_id,
                lambda upd: self.update(session, upd),
                title_prefix=goal_badge,
                on_stage=(
                    (lambda stage_text: self._emit_goal_plan(
                        session,
                        goal_snap_for_plan,
                        current_turn=goal_turn_for_plan,
                        stage_text=stage_text,
                    ))
                    if goal_snap_for_plan is not None
                    else None
                ),
            )
            prior_progress = (None, ())
            asked_card = None
            answer = None
            answer_retry_count = 0
            answer_next_retry_at = 0.0
            tracking_deadline = time.monotonic() + args["timeout_seconds"]
            use_long_poll = server.daemon_socket_path().exists()
            interval = 1.0 if result["status"] == "submission_unknown" else (
                0.2 if use_long_poll else 2
            )
            read_yielded_streak = 0
            unconfirmed_streak = 0
            submission_unknown_checks = 0
            submission_unknown_logged = False
            if result["status"] == "submission_unknown":
                submission_unknown_logged = True
                acp_errors.record_diagnostic(
                    task_id=task_id,
                    phase="submission_confirm",
                    code="submission_unknown",
                    recovery_action="auto_confirm_poll",
                )
            native_retry_streak = 0
            last_watch_reg = None
            last_watch_spec = None
            watch_version = 0
            last_real_activity_at = time.monotonic()
            last_chat_activity_sig = None
            last_stream_sample = None
            silent_stall_probed = False
            silent_warned_5m = False
            silent_mid_probed_10m = False
            network_down = False
            while result["status"] in TRACKING_STATES and wait_to_poll(
                task_id, tracking_deadline, cancelled, interval=interval,
            ):
                use_long_poll = server.daemon_socket_path().exists()
                poll_started = time.monotonic()
                # SSH workers don't subscribe to DaemonWatchStream. Check the same
                # incremental log cursor in both modes and keep polling the original task.
                interrupted = server.network_interrupted(wake=True)
                if interrupted != network_down:
                    network_down = interrupted
                    # Give Gemini a full polling window to catch up after reconnection.
                    last_real_activity_at = poll_started
                    silent_stall_probed = silent_warned_5m = silent_mid_probed_10m = False
                    acp_errors.record_diagnostic(
                        task_id=task_id, phase="network", code=bridge_gate.NETWORK_BLOCK if network_down else "gate_cleared",
                        recovery_action="await_reconnect" if network_down else "resume_tracking",
                    )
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
                        probing_silent_stall = False
                        soft_probe_10m = False
                        probed_silent_seconds = None
                        waiting_elicitation = input_request is not None or answer is not None
                        poll_wait = 0.35 if waiting_elicitation else 5.0
                        lp_ms = 350 if waiting_elicitation else 5000
                        if (watch_stream is not None and not watch_stream.closed
                                and result.get("status") != "submission_unknown"):
                            ev = watch_stream.next_event(timeout=poll_wait, cancelled=cancelled)
                            if isinstance(ev, dict):
                                ev_ver = int(ev.get("version") or 0)
                                if ev_ver > watch_version:
                                    watch_version = ev_ver
                                chat_sig = _extract_chat_activity_sig(ev)
                                if chat_sig is not None:
                                    if last_chat_activity_sig is not None and chat_sig != last_chat_activity_sig:
                                        last_real_activity_at = time.monotonic()
                                        silent_stall_probed = False
                                        silent_warned_5m = False
                                        silent_mid_probed_10m = False
                                    last_chat_activity_sig = chat_sig
                                ev_progress_batch = ev.get("_progress_events")
                                if isinstance(ev_progress_batch, list):
                                    for p_ev in ev_progress_batch:
                                        live_progress.consume(p_ev)
                                    if ev_progress_batch:
                                        last_real_activity_at = time.monotonic()
                                        silent_stall_probed = False
                                        silent_warned_5m = False
                                        silent_mid_probed_10m = False
                                elif ev.get("event") == "progress" and isinstance(ev.get("progress"), dict):
                                    live_progress.consume(ev["progress"])
                                    last_real_activity_at = time.monotonic()
                                    silent_stall_probed = False
                                    silent_warned_5m = False
                                    silent_mid_probed_10m = False
                                ev_payload = ev.get("payload")
                                if (ev.get("event") == "snapshot"
                                        and isinstance(ev_payload, dict)
                                        and ev_payload.get("status")
                                        and ev_payload.get("status") not in server.WATCH_REJECTED_STATUSES):
                                    pushed_payload = ev_payload
                                elif (ev.get("event") == "progress"
                                      and (result.get("turn_observed") or result.get("status") == "running")):
                                    skip_query_this_tick = True
                                elif (ev.get("event") in {"sidebar", "heartbeat"}
                                      and not network_down
                                      and ev.get("sidebar_status") in {"running", "generating"}
                                      and result.get("turn_observed")):
                                    chat_silent = ev.get("chat_silent_seconds")
                                    now_m = time.monotonic()
                                    tool_active = live_progress.active_tool_id is not None
                                    if _should_probe_silent_running_stall(
                                        now_m,
                                        last_real_activity_at,
                                        chat_silent,
                                        waiting_for_user=waiting_elicitation,
                                        tool_running=tool_active,
                                    ):
                                        probing_silent_stall = True
                                        probed_silent_seconds = float(chat_silent)
                                    else:
                                        warn_thr = max(60.0, float(SILENT_RUNNING_STALL_SECONDS) / 3.0)
                                        mid_thr = max(120.0, float(SILENT_RUNNING_STALL_SECONDS) * 2.0 / 3.0)
                                        if (
                                            not silent_warned_5m
                                            and _should_probe_silent_running_stall(
                                                now_m,
                                                last_real_activity_at,
                                                chat_silent,
                                                threshold=warn_thr,
                                                waiting_for_user=waiting_elicitation,
                                                tool_running=tool_active,
                                            )
                                        ):
                                            silent_warned_5m = True
                                            w_min = max(1, int(round(float(chat_silent) / 60.0)))
                                            self.update(session, {
                                                "sessionUpdate": "tool_call_update", **tool,
                                                "status": "in_progress",
                                                "title": _with_goal_badge(
                                                    f"Gemini 已静默约 {w_min} 分钟，持续观察中…"
                                                ),
                                            })
                                        if (
                                            not silent_mid_probed_10m
                                            and _should_probe_silent_running_stall(
                                                now_m,
                                                last_real_activity_at,
                                                chat_silent,
                                                threshold=mid_thr,
                                                waiting_for_user=waiting_elicitation,
                                                tool_running=tool_active,
                                            )
                                        ):
                                            silent_mid_probed_10m = True
                                            soft_probe_10m = True
                                        else:
                                            skip_query_this_tick = True
                        if not skip_query_this_tick:
                            force_live = probing_silent_stall or soft_probe_10m
                            get_kwargs = {
                                "cancelled": cancelled,
                                "long_poll_ms": lp_ms,
                                "use_watch_snapshot": bool(registered_watch_conv_id) and pushed_payload is None and not force_live,
                                "watch_version": watch_version,
                                "pre_observed": None if force_live else pushed_payload,
                            }
                            if force_live or (result.get("status") == "submission_unknown" and submission_unknown_checks >= 2):
                                get_kwargs["force_lookup"] = True
                            result = server.get_result(task_id, **get_kwargs)
                            if isinstance(result.get("_watch_version"), int):
                                watch_version = result.pop("_watch_version")
                            res_chat_sig = _extract_chat_activity_sig(result)
                            if res_chat_sig is not None:
                                if last_chat_activity_sig is not None and res_chat_sig != last_chat_activity_sig:
                                    last_real_activity_at = time.monotonic()
                                    silent_stall_probed = False
                                    silent_warned_5m = False
                                    silent_mid_probed_10m = False
                                last_chat_activity_sig = res_chat_sig
                            res_chat_silent = result.get("_chat_silent_seconds")
                            if not network_down and not probing_silent_stall and isinstance(res_chat_silent, (int, float)):
                                if _should_probe_silent_running_stall(
                                    time.monotonic(),
                                    last_real_activity_at,
                                    res_chat_silent,
                                    waiting_for_user=waiting_elicitation,
                                    tool_running=live_progress.active_tool_id is not None,
                                ):
                                    probing_silent_stall = True
                                    probed_silent_seconds = float(res_chat_silent)
                            sample = result.get("stream_sample")
                            if sample and sample != last_stream_sample:
                                last_stream_sample = sample
                                last_real_activity_at = time.monotonic()
                                silent_stall_probed = False
                                silent_warned_5m = False
                                silent_mid_probed_10m = False
                            elif result.get("phase") in {
                                "native_recovery_sending", "native_recovery_waiting",
                                "waiting_for_input", "user_input_required",
                            }:
                                last_real_activity_at = time.monotonic()
                                silent_stall_probed = False
                                silent_warned_5m = False
                                silent_mid_probed_10m = False
                            elif probing_silent_stall and result.get("status") in {"running", "sidebar_waiting"}:
                                if silent_stall_probed:
                                    acp_errors.record_diagnostic(
                                        task_id=task_id,
                                        phase="silent_running_stall",
                                        code="gemini_silent_running_stall",
                                        recovery_action="fail_and_unlock",
                                    )
                                    result = _mark_silent_running_stall(
                                        task_id,
                                        probed_silent_seconds or SILENT_RUNNING_STALL_SECONDS,
                                        partial_sample=result.get("stream_sample") or last_stream_sample,
                                    )
                                    break
                                silent_stall_probed = True
                    else:
                        result = server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled)
                    binding = binding or result.get("binding_id")
                    result = recover_after_reopen(thread, binding, task_id, result, cancelled)
                except server.BridgeBusy:
                    interval = 0.5
                    continue
                elapsed = time.monotonic() - poll_started
                if result.get("status") != "submission_unknown" and submission_unknown_logged:
                    acp_errors.record_diagnostic(
                        task_id=task_id,
                        phase="submission_confirm",
                        code=str(result.get("code") or result.get("status") or ""),
                        recovery_action=(
                            "confirmed_delivered"
                            if result.get("status") in {"running", "completed", "attention_required"}
                            else f"resolved_{result.get('status')}"
                        ),
                    )
                    submission_unknown_logged = False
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
                elif result.get("status") == "submission_unknown":
                    read_yielded_streak = 0
                    native_retry_streak = 0
                    unconfirmed_streak += 1
                    submission_unknown_checks += 1
                    if not submission_unknown_logged:
                        submission_unknown_logged = True
                        acp_errors.record_diagnostic(
                            task_id=task_id,
                            phase="submission_confirm",
                            code="submission_unknown",
                            recovery_action="auto_confirm_poll",
                        )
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
                    "running": live_progress.latest_title or "Gemini Desktop is running",
                    "submission_unknown": verifying,
                    "attention_required": "Gemini Desktop needs attention",
                    "conversation_not_found": "Open the bound task in Gemini Desktop",
                }.get(result["status"])
                if result.get("phase") == "wal_delivery_confirmed" and not live_progress.latest_title:
                    label = "Gemini Desktop confirmed delivery"
                if result.get("phase") == "awaiting_sidebar_status" and not live_progress.latest_title:
                    label = "Waiting for the Gemini task in the sidebar"
                if result.get("phase") == "waiting_for_input":
                    label = "Gemini Desktop is waiting for confirmation"
                if result.get("phase") == "sidebar_not_visible" and not live_progress.latest_title:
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
                if result.get("native_stream_observed") and result["status"] == "running" and not live_progress.latest_title:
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
                                elif value.get("action") in {"decline", "cancel"}:
                                    if can_skip:
                                        answer = (card, "__skip__")
                                    else:
                                        self.update(
                                            session,
                                            {
                                                "sessionUpdate": "agent_thought_chunk",
                                                "content": {
                                                    "type": "text",
                                                    "text": "已取消当前选项卡片；请在 Gemini Desktop 中直接作答，或发送 `/sync` 重新拉起选项。\n",
                                                },
                                            },
                                        )
                                if answer is not None:
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                        if answer is not None:
                            if answer[0] != card:
                                answer = None
                                answer_retry_count = 0
                                answer_next_retry_at = 0.0
                            elif time.monotonic() < answer_next_retry_at:
                                label = (
                                    f"Retrying submitting your answer to Gemini Desktop "
                                    f"({answer_retry_count}/{ANSWER_INPUT_MAX_RETRIES})"
                                )
                                options = ()
                            else:
                                outcome = server.answer_task_input(task_id, question, options, answer[1], cancelled=cancelled)
                                outcome_status = str(outcome.get("status") or "")
                                if outcome_status in ANSWER_INPUT_DEFERRED_STATUSES:
                                    continue
                                if outcome_status in {"input_selected", "input_submitted", "input_skipped"}:
                                    label = (
                                        "Skipped Gemini Desktop question"
                                        if answer[1] == "__skip__" or outcome_status == "input_skipped"
                                        else "Gemini Desktop received your answer"
                                    )
                                    options = ()
                                    answer = None
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                                elif outcome_status in {"task_input_changed", "submission_cancelled"}:
                                    answer = None
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                                elif (
                                    outcome_status in ANSWER_INPUT_RETRYABLE_STATUSES
                                    and answer_retry_count < ANSWER_INPUT_MAX_RETRIES
                                    and not cancelled.is_set()
                                ):
                                    answer_retry_count += 1
                                    backoff = ANSWER_INPUT_RETRY_BACKOFF_SECONDS[
                                        min(answer_retry_count - 1, len(ANSWER_INPUT_RETRY_BACKOFF_SECONDS) - 1)
                                    ]
                                    answer_next_retry_at = time.monotonic() + backoff
                                    interval = min(interval, max(0.25, backoff))
                                    label = (
                                        f"Gemini Desktop answer submission failed ({outcome_status}); "
                                        f"retrying ({answer_retry_count}/{ANSWER_INPUT_MAX_RETRIES})"
                                    )
                                    options = ()
                                else:
                                    detail = str(outcome.get("detail") or outcome_status or "unknown_error")
                                    acp_errors.record_diagnostic(
                                        task_id=task_id,
                                        phase="answer_input_failed",
                                        code=outcome_status or "unknown_error",
                                        recovery_action="reset_asked_card",
                                    )
                                    label = f"Failed to submit your answer ({outcome_status or 'unknown_error'}): {detail}"
                                    self.update(
                                        session,
                                        {
                                            "sessionUpdate": "agent_thought_chunk",
                                            "content": {
                                                "type": "text",
                                                "text": f"⚠️ 无法提交你对确认卡片的回复（{outcome_status or 'unknown_error'}）：{detail}；将重新请求确认。\n",
                                            },
                                        },
                                    )
                                    options = ()
                                    answer = None
                                    answer_retry_count = 0
                                    answer_next_retry_at = 0.0
                                    asked_card = None
                        if input_request is not None and card == asked_card:
                            options = ()
                elif should_reset_elicitation_state(result):
                    asked_card = None
                    answer = None
                    answer_retry_count = 0
                    answer_next_retry_at = 0.0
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
                if (network_down and result["status"] in {"running", "submission_unknown", "attention_required"}
                        and result.get("phase") not in {"user_input_required", "waiting_for_input", "completed_reply_unavailable"}
                        and result.get("code") not in {"confirmation_pending", "stop_pending"}
                        and not options and input_request is None and answer is None):
                    label = NETWORK_WAIT_TITLE
                if label:
                    label = _with_goal_badge(label)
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
                with self.state_lock:
                    is_steer_interrupt = bool(self.pending_steers.get(session))
                    late_settled = self._trigger_stop_for_task_locked(task_id) if task_id else None
                if late_settled is not None:
                    self._start_stop_task(task_id, late_settled)
                self.wait_for_stop(task_id)
                stop_waited = True
                if is_steer_interrupt:
                    self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "completed",
                                          "title": _with_goal_badge("已打断当前生成，准备在原 Gemini 会话中插入 steer 指令")})
                    return ("cancelled", binding, None)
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
                                      "title": _with_goal_badge(detail)})
                return ("cancelled", binding, None)
            if result["status"] != "completed":
                raise ACPBridgeError(
                    f"Gemini task {task_id}: {result.get('detail') or result['status']}",
                    bridge_code=result.get("code") or result.get("status"),
                    task_id=task_id,
                )
            task_id, binding, raw_reply = self._finalize_completed_turn(
                session, pending, binding, task_id, message, result, tool, prior_progress, cancelled,
                goal_mode=goal_mode,
            )
            return ("completed", binding, raw_reply)
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error):
            if tool and not self._detached.is_set():
                try:
                    self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed"})
                except BrokenPipeError:
                    pass
            raise
        finally:
            if live_progress is not None:
                with self.state_lock:
                    self._last_turn_tool_calls[session] = live_progress.tool_call_count
                live_progress.close_open(status="failed" if cancelled.is_set() else "completed")
            else:
                with self.state_lock:
                    self._last_turn_tool_calls[session] = 0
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
        t3_override = _extract_t3_mcp_override(params)
        if method == "initialize":
            save_t3_acp_mcp_context(override=t3_override)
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
            had_active = False
            with self.state_lock:
                active = self.active.get(session)
                task_id = self.active_task_ids.get(session)
                had_active = bool(active or task_id)
                if active:
                    active[0].set()
                turn_interrupt = self.turn_interrupts.get(session)
                if turn_interrupt is not None:
                    turn_interrupt.set()
                self.pending_steers.pop(session, None)
                if had_active and session:
                    self._recent_cancelled[session] = {
                        "cancelled_at": time.monotonic(),
                        "finished_at": None,
                        "task_id": task_id,
                        "had_active": True,
                        "binding": None,
                    }
                settled = self._trigger_stop_for_task_locked(task_id)
            if settled is not None:
                self._start_stop_task(task_id, settled)
            return
        if method == "_session/steer":
            msg_text = params.get("message")
            if not isinstance(session, str) or not session or not isinstance(msg_text, str) or not msg_text.strip():
                reject("Invalid params: _session/steer requires sessionId and non-empty message")
                return
            steer_res = self._enqueue_steer(session, msg_text)
            if "id" in request:
                self.result(request_id, steer_res)
            return
        if "id" not in request:
            return
        if method == "initialize":
            capabilities = params.get("clientCapabilities") or {}
            self.elicitation_supported = isinstance((capabilities.get("elicitation") or {}).get("form"), dict)
            self.result(request_id, {"protocolVersion": 1,
                                    "agentInfo": {"name": "gemini-desktop-bridge", "title": "Gemini Desktop", "version": "1.0.0"},
                                    "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"list": {}},
                                                          "promptCapabilities": {"embeddedContext": True, "image": True},
                                                          "_meta": {"extensionMethods": ["_session/steer"], "activeSteering": True}}})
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
            if t3_override is not None:
                with self.state_lock:
                    self.t3_mcp_overrides[session] = t3_override
            save_t3_acp_mcp_context(override=t3_override)
            self.result(request_id, {"sessionId": session, "configOptions": self.configuration(session, task_models())})
            self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": discover_skill_commands()[0]})
        elif method == "session/load":
            def work():
                if isinstance(params.get("cwd"), str):
                    with self.state_lock:
                        self.working_directories[session] = params["cwd"]
                if t3_override is not None:
                    with self.state_lock:
                        self.t3_mcp_overrides[session] = t3_override
                save_t3_acp_mcp_context(override=t3_override)
                self.load(session, True)
                self.result(request_id, {"configOptions": self.configuration(session, task_models())})

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/prompt":
            parts = params["prompt"]
            live_steer_txt = None
            raw_meta = params.get("_meta")
            steer_hint = bool(isinstance(raw_meta, dict) and raw_meta.get("steer"))
            keep_session_hint = bool(isinstance(raw_meta, dict) and raw_meta.get("bridgeKeepSession"))
            with self.state_lock:
                self.closing.discard(session)
                if isinstance(params.get("cwd"), str) and params["cwd"]:
                    self.working_directories[session] = params["cwd"]
                if t3_override is not None:
                    self.t3_mcp_overrides[session] = t3_override
                prompt_t3_override = t3_override or self.t3_mcp_overrides.get(session)
                previous = self.active.get(session)
                busy = previous is not None and not previous[0].is_set()
                if busy:
                    live_steer_txt = self._extract_live_steer_text(parts)
                else:
                    cancelled = threading.Event()
                    finished = threading.Event()
                    self.active[session] = (cancelled, finished)
            if busy:
                if live_steer_txt is not None:
                    self._enqueue_steer(session, live_steer_txt)
                    self.result(request_id, {"stopReason": "end_turn"})
                else:
                    self.error(request_id, "This task already has a prompt in progress.", -32000)
            else:
                self._start_prompt_worker(
                    session, request_id, parts, prompt_t3_override, previous, cancelled, finished,
                    steer_hint=steer_hint,
                    keep_session_hint=keep_session_hint,
                )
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
                    self.t3_mcp_overrides.pop(session, None)
                    self.pending_steers.pop(session, None)
                    self._recent_cancelled.pop(session, None)
            self.result(request_id, {})
        else:
            self.error(request_id, f"Unsupported ACP method: {method}", -32601)


HOT_RELOAD_ENV = "GEMINI_BRIDGE_HOT_RELOAD"
HOT_STATE_ENV = "GEMINI_BRIDGE_HOT_STATE_FILE"


def _hot_reload_watch_paths():
    here = Path(__file__).resolve()
    candidates = [here]
    if getattr(server, "__file__", None):
        candidates.append(Path(server.__file__).resolve())
    try:
        for sibling in sorted(here.parent.glob("*.py")):
            candidates.append(sibling.resolve())
    except OSError:
        pass
    return hot_reload.collect_watch_paths(candidates)


def _hot_reload_snapshot(paths):
    return hot_reload.snapshot_paths(paths)


def _hot_reload_changed(paths, baseline):
    return hot_reload.paths_changed(paths, baseline, env_vars=(HOT_RELOAD_ENV,))


def _hot_reload_syntax_ok(paths):
    return hot_reload.syntax_ok(
        paths,
        self_path=Path(__file__).resolve(),
        log_fn=lambda msg: print(f"[acp hot-reload] {msg}", file=sys.stderr),
    )


def _execv_self():
    hot_reload.execv_script(Path(__file__).resolve())


_StdinLineReader = hot_reload.StdinLineReader


def _save_hot_state(agent, pending_line, remainder_bytes):
    return hot_reload.save_hot_state(
        "agent", agent.export_hot_state(), pending_line, remainder_bytes, prefix="gemini-acp-hot-"
    )


def _load_hot_state():
    return hot_reload.load_hot_state(HOT_STATE_ENV)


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
    if len(sys.argv) >= 2 and sys.argv[1] == "--node-status":
        try:
            args = sys.argv[2:]
            with_bindings = False
            find_session = None
            idx = 0
            while idx < len(args):
                if args[idx] == "--with-bindings":
                    with_bindings = True
                    idx += 1
                elif args[idx] == "--find-session" and idx + 1 < len(args):
                    find_session = args[idx + 1]
                    idx += 2
                else:
                    raise ValueError(f"Unknown --node-status argument: {args[idx]}")
            server.send(node_status(with_bindings=with_bindings, find_session=find_session))
            return 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
    if len(sys.argv) >= 2 and sys.argv[1] == "--export-bindings":
        try:
            args = sys.argv[2:]
            since = 0.0
            binding_id = None
            idx = 0
            while idx < len(args):
                if args[idx] == "--since" and idx + 1 < len(args):
                    since = float(args[idx + 1])
                    idx += 2
                elif args[idx] == "--binding" and idx + 1 < len(args):
                    binding_id = args[idx + 1]
                    idx += 2
                else:
                    raise ValueError(f"Unknown --export-bindings argument: {args[idx]}")
            server.send(export_bindings(since=since, binding_id=binding_id))
            return 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
    if sys.argv[1:] == ["--import-bindings"]:
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {"bindings": []}
            server.send(import_bindings(payload))
            return 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
    if len(sys.argv) >= 2 and sys.argv[1] == "--export-goals":
        try:
            scope = None
            args = sys.argv[2:]
            idx = 0
            while idx < len(args):
                if args[idx] == "--scope" and idx + 1 < len(args):
                    scope = args[idx + 1]
                    idx += 2
                else:
                    raise ValueError(f"Unknown --export-goals argument: {args[idx]}")
            server.send(export_goals(scope=scope))
            return 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
    if sys.argv[1:] == ["--import-goals"]:
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {"goals": []}
            server.send(import_goals(payload))
            return 0
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            print(str(error), file=sys.stderr)
            return 1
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
            agent.detach_owned_tasks()
            break
        if (
            _hot_reload_changed(watch_paths, watch_baseline)
            and agent.is_idle()
            and _hot_reload_syntax_ok(watch_paths)
        ):
            state_path = None
            try:
                state_path = _save_hot_state(agent, line, bytes(reader.buf))
                os.environ[HOT_STATE_ENV] = state_path
                print(f"[acp hot-reload] execv pid={os.getpid()}", file=sys.stderr)
                _execv_self()
            except OSError as err:
                print(f"[acp hot-reload] failed: {err}", file=sys.stderr)
                os.environ.pop(HOT_STATE_ENV, None)
                if state_path:
                    with contextlib.suppress(OSError):
                        Path(state_path).unlink(missing_ok=True)
        _dispatch_json_line(agent, line)
    return 0


def watch_daemon_plist():
    return acp_watch.watch_daemon_plist()


def watch_path(session):
    return acp_watch.watch_path(session)


def is_watched(session):
    return acp_watch.is_watched(session, acp_mod=sys.modules[__name__])


def add_watch(session, mode="manual"):
    return acp_watch.add_watch(session, mode=mode, acp_mod=sys.modules[__name__])


def remove_watch(session):
    return acp_watch.remove_watch(session, acp_mod=sys.modules[__name__])


def list_watches():
    return acp_watch.list_watches()


def manual_backoff_seconds(idle_seconds):
    return acp_watch.manual_backoff_seconds(idle_seconds)


def rotate_auto_sync_log(path):
    return acp_watch.rotate_auto_sync_log(path)


def log_auto_sync(message):
    return acp_watch.log_auto_sync(message)


def ensure_watch_daemon():
    return acp_watch.ensure_watch_daemon(acp_mod=sys.modules[__name__])


def stop_watch_daemon_if_empty():
    return acp_watch.stop_watch_daemon_if_empty(acp_mod=sys.modules[__name__])


def watch(action, session):
    return acp_watch.watch(action, session, acp_mod=sys.modules[__name__])


def get_host_adapter():
    return t3_adapter.select_adapter(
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
    return acp_watch.watch_once(session, acp_mod=sys.modules[__name__])


def fallback_t3_cli():
    return t3_adapter.fallback_t3_cli(t3_cli=T3)


def run_t3_cli(*args, timeout=12):
    return t3_adapter.run_t3_cli(*args, timeout=timeout, t3_cli=T3)


def sync_if_changed(session):
    return acp_watch.sync_if_changed(session, acp_mod=sys.modules[__name__])


def update_watch_schedule(session, *, checked_at, next_check_at, changed_at=None):
    return acp_watch.update_watch_schedule(session, checked_at=checked_at, next_check_at=next_check_at, changed_at=changed_at)


def reconcile_sidebar_bindings(sidebar_state, now):
    return acp_watch.reconcile_sidebar_bindings(sidebar_state, now, acp_mod=sys.modules[__name__])


def reconcile_bound_sessions(reconcile_state, now):
    return acp_watch.reconcile_bound_sessions(reconcile_state, now, acp_mod=sys.modules[__name__])


def run_watch_daemon():
    return acp_watch.run_watch_daemon(acp_mod=sys.modules[__name__])


if __name__ == "__main__":
    sys.exit(run())
