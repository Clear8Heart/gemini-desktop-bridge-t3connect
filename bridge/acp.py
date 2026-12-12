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
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import quote, unquote, urlsplit

import server


MODEL = "gemini-desktop"
DEFAULT = {"value": MODEL, "name": "Use Gemini’s current model"}
DEFAULT_EFFORT = {"value": "default", "name": "Use Gemini’s current thinking level"}
DEFAULT_FOLDER = {"value": "current", "name": "沿用 Gemini 当前文件夹"}
SYNC_COMMAND = {"name": "sync", "description": "Read new Gemini messages, or recover one reply by its Bridge task ID",
                "input": {"hint": "Optional Bridge task ID"}}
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


def handoff_history(context, session):
    matches = list(HISTORY_ITEM.finditer(context))
    if not matches:
        return [], []
    with server.read_journal() as db:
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
    threads = {thread, os.environ.get("T3CODE_THREAD_ID")} - {None, ""}
    own_providers = {thread, "provider-" + thread}
    pending = [match for match in matches if match[3] not in sent and match[4] not in own_providers]
    diffs = handoff_diffs(pending, threads)
    diff_bytes = 0
    for index, match in enumerate(matches):
        kind, _, item_id, provider_thread = match.groups()
        if item_id in sent or provider_thread in own_providers or kind not in HISTORY_LABELS:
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


def shared_path_refs(files, folder, available_chars):
    if not folder:
        return files, ""
    root = Path(folder).resolve()
    paths = [file for file in files if Path(file).resolve().is_relative_to(root)]
    if not paths:
        return files, ""
    suffix = "\n\nRead these local files from the Gemini shared folder using their absolute paths:\n" + "\n".join(
        f"- {json.dumps(path, ensure_ascii=False)}" for path in paths
    )
    if len(suffix) > available_chars:
        return files, ""
    return [file for file in files if file not in paths], suffix


def unsynced_messages(db, session, previous, messages, *, recovered_tail=False):
    previous_text = map(server.message_identity, previous)
    current_text = map(server.message_identity, messages)
    offset = next((index for index, (old, new) in enumerate(zip(previous_text, current_text)) if old != new), len(previous))
    delivered_turns = {
        (task.get("prompt_text"), task.get("prior_matches", task.get("cached_prior_matches")),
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
    return [message for index, message in enumerate(messages) if index >= offset and index not in skip]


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


def detached_task(db, session, *, completed_only=False):
    statuses = ("completed",) if completed_only else tuple(sorted(TRACKING_STATES | {"completed"}))
    rows = db.execute(
        "SELECT item FROM task WHERE json_extract(item, '$.binding_id')=? "
        "AND COALESCE(json_extract(item, '$.acp_delivered'), 0)=0 "
        f"AND json_extract(item, '$.status') IN ({','.join('?' for _ in statuses)}) "
        "ORDER BY rowid DESC",
        (session, *statuses),
    ).fetchall()
    for (encoded,) in rows:
        item = json.loads(encoded)
        if item.get("acp_track_detached"):
            return item
        owner_pid = item.get("acp_owner_pid")
        if owner_pid is not None and not _pid_alive(owner_pid):
            return item
        if item["task_id"].startswith("acp-") and not _pid_alive(owner_pid):
            return item
    return None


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
        self.folder_selections = {}
        self.working_directories = {}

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

    def ask_task_input(self, session, task_id, question, options):
        request_id = "gemini-input-" + uuid.uuid4().hex
        with self.state_lock:
            self.elicitations[request_id] = None
        field = {"type": "string", "title": "Gemini Desktop", "description": question,
                 "oneOf": [{"const": str(index), "title": option} for index, option in enumerate(options)]}
        self.send({
            "id": request_id, "method": "elicitation/create",
            "params": {"sessionId": session, "toolCallId": task_id, "mode": "form", "message": question,
                       "requestedSchema": server.schema({"choice": field}, ("choice",))},
        })
        return request_id

    def result(self, request_id, result):
        self.send({"id": request_id, "result": result})

    def error(self, request_id, message, code=-32000):
        self.send({"id": request_id, "error": {"code": code, "message": message}})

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
        folders = task_folders()
        if folders:
            is_bound = bool(BINDING_ID.fullmatch(binding or ""))
            default_id = DEFAULT_FOLDER["value"]
            if is_bound:
                with server.read_journal() as db:
                    if db is not None:
                        persisted = server.binding(db, binding).get("acp_folder")
                        if persisted in folders:
                            default_id = persisted
            else:
                default_path = server.default_shared_folder()
                default_id = next((key for key, (path, _) in folders.items() if path == default_path), DEFAULT_FOLDER["value"])
            with self.state_lock:
                current_folder = self.folder_selections.get(session, default_id)
            config.append({"id": "shared_folder", "name": "Gemini 共享文件夹", "type": "select",
                           "currentValue": current_folder,
                           "options": [DEFAULT_FOLDER] + [
                               {"value": value, "name": name, "description": path}
                               for value, (path, name) in folders.items()
                           ]})
        return config

    def set_option(self, session, option, value, models):
        with self.state_lock:
            if session in self.active:
                raise ValueError("Wait for the current Gemini prompt before changing its options.")
        if option == "shared_folder":
            folders = task_folders()
            if value != DEFAULT_FOLDER["value"] and value not in folders:
                raise ValueError("The Gemini task does not expose this shared_folder value.")
            with self.state_lock:
                if session in self.active:
                    raise ValueError("Wait for the current Gemini prompt before changing its options.")
                self.folder_selections[session] = value
            binding = session_binding(session)
            if BINDING_ID.fullmatch(binding or ""):
                with server.journal(wait_seconds=4) as db:
                    stored = server.binding(db, binding)
                    if stored.get("acp_folder") != value:
                        stored["acp_folder"] = value
                        server.save_conversation(db, stored)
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

    def load(self, session, replay):
        binding = session_binding(session)
        if not binding:
            if pending_session(session):
                self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": [SYNC_COMMAND]})
                return
            raise ValueError("Unknown Gemini conversation binding.")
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
        self.update(session, {"sessionUpdate": "available_commands_update", "availableCommands": [SYNC_COMMAND]})

    def sync(self, session, cancelled=None, *, emit=None):
        with server.read_journal() as db:
            pending_reply = detached_task(db, session) if db is not None else None
        if pending_reply:
            if cancelled is None:
                with self.state_lock:
                    active = self.active.get(session)
                    cancelled = active[0] if active else threading.Event()
            return self.sync_task(session, pending_reply["task_id"], cancelled, emit=emit)
        item = server.read_conversation(
            session, follow_sidebar=True, select_bound=True, budget=server.BOUND_READ_SECONDS, wait_seconds=4
        )
        with server.journal(wait_seconds=4) as db:
            stored = server.binding(db, session)
            previous = stored.get("sync_cursor", [])
            messages = stored["messages"]
            if messages == previous and item["status"] not in {"ready", "running"}:
                return item.get("detail") or (
                    "Open the bound conversation in Gemini Desktop. The bridge kept its last readable history."
                )
            if item["status"] == "running":
                return "Gemini is still running this task. Sync again once the reply is complete."
            delta = unsynced_messages(db, session, previous, messages,
                                      recovered_tail=stored.pop("sync_tail_recovered", False))
            reply = "\n\n".join(
                f"**{'Gemini' if message['role'] == 'assistant' else 'You in Gemini'}**\n\n"
                + message.get("markdown", message["text"])
                for message in delta
            )
            if emit and reply:
                emit(reply)
            stored["sync_cursor"] = messages
            server.save_conversation(db, stored)
        if not delta:
            return "No new readable messages in this Gemini task."
        return "" if emit else reply

    @staticmethod
    def deliver_reply(db, item, result, emit):
        if item and item.get("acp_delivered"):
            return "This Gemini reply was already delivered."
        text = reply_with_media(result)
        if emit:
            emit(text)
        if item:
            item["acp_delivered"] = True
            item.pop("acp_track_detached", None)
            server.save(db, item)
        return "" if emit else text

    def sync_task(self, session, task_id, cancelled, *, pending=None, emit=None):
        with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
            item = server.read_task(db, task_id)
            if not item or not ((session and item.get("binding_id") == session)
                                or (pending and item.get("acp_session") == pending)):
                raise ValueError("This task ID does not belong to the current Gemini conversation.")
            if cancelled.is_set():
                return None
            server.resume_tracking(db, item, recheck_failure=True)
            if item.get("acp_delivered"):
                return "This Gemini reply was already delivered."
            if item["status"] == "completed":
                return self.deliver_reply(db, item, server.expose(item), emit)
        deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
        interval = 0
        while wait_to_poll(task_id, deadline, cancelled, interval):
            use_long_poll = server.daemon_socket_path().exists()
            poll_started = time.monotonic()
            try:
                result = (
                    server.get_result(task_id, cancelled=cancelled, long_poll_ms=2000)
                    if use_long_poll
                    else server.get_result(task_id, cancelled=cancelled)
                )
                session = session or result.get("binding_id")
                result = recover_after_reopen(os.environ.get("T3CODE_THREAD_ID"), session, task_id, result, cancelled)
            except server.BridgeBusy:
                interval = 0.5
                continue
            elapsed = time.monotonic() - poll_started
            interval = max(0.2, 2.0 - elapsed) if use_long_poll else 2
            if result["status"] == "completed" and not cancelled.is_set():
                with server.journal(wait_seconds=UI_QUEUE_SECONDS) as db:
                    item = server.read_task(db, task_id)
                    return self.deliver_reply(db, item, result, emit)
            if cancelled.is_set():
                break
            if result["status"] not in TRACKING_STATES:
                raise ValueError(result.get("detail") or f"Gemini task {task_id}: {result['status']}")
        return None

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
                    server.get_result(task_id, cancelled=cancelled, long_poll_ms=2000)
                    if use_long_poll
                    else server.get_result(task_id, cancelled=cancelled)
                )
            except server.BridgeBusy:
                interval = 0.5
                continue
            elapsed = time.monotonic() - poll_started
            interval = max(0.2, 2.0 - elapsed) if use_long_poll else 2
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

    def prompt(self, request_id, session, parts, cancelled):
        staging = None
        submitted = False
        tool = None
        input_request = None
        task_id = None
        stop_waited = False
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
            sync_command = re.fullmatch(r"/sync(?:\s+(acp-[A-Za-z0-9_-]+))?", message.strip())
            if sync_command and not all(part.get("type") == "text" for part in parts):
                sync_command = None
            restart_task = None if sync_command else t3_restart_task(message)
            if sync_command or restart_task:
                def emit(text):
                    self.text(session, "assistant", text)

                task_id = restart_task or sync_command[1]
                if task_id:
                    reply = self.sync_task(binding, task_id, cancelled, pending=None if binding else pending, emit=emit)
                elif binding:
                    reply = self.sync(binding, cancelled, emit=emit)
                else:
                    with server.read_journal() as db:
                        first = server.acp_first_task(db, pending)
                    if not first:
                        raise ValueError("Send a first message to create the Gemini task before using /sync.")
                    task_id = first["task_id"]
                    reply = self.sync_task(None, task_id, cancelled, pending=pending, emit=emit)
                if reply:
                    emit(reply)
                self.result(request_id, {"stopReason": "cancelled" if reply is None else "end_turn"})
                return
            if cancelled.is_set():
                self.result(request_id, {"stopReason": "cancelled"})
                return
            task_id = "acp-" + uuid.uuid4().hex
            with self.state_lock:
                self.active_task_ids[session] = task_id
            staging = server.SUPPORT / "acp-attachments" / task_id
            items, history = handoff_history(context, context_session)
            files, references = prompt_attachments(parts, staging)
            message = t3_saved_attachments(message, files)
            with self.state_lock:
                cwd = self.working_directories.get(session)
                selected_folder = self.folder_selections.get(session)
            if selected_folder is None and binding:
                with server.read_journal() as db:
                    if db is not None:
                        selected_folder = server.binding(db, binding).get("acp_folder")
            folder_path = None
            if selected_folder not in (None, DEFAULT_FOLDER["value"]):
                folder = task_folders().get(selected_folder)
                if folder is None:
                    raise ValueError("The selected folder is no longer in Gemini Desktop’s shared folder list.")
                folder_path = folder[0]
            default_folder = server.default_shared_folder() if not binding and selected_folder is None else None
            path_folder = folder_path or (default_folder if default_folder in server.read_shared_folders() else None)
            reference_suffix = "\n\nReferenced resources:\n" + "\n".join(references) if references else ""
            files, path_suffix = shared_path_refs(
                files, path_folder, server.MAX_MESSAGE_CHARS - len(message) - len(reference_suffix)
            )
            reference_suffix += path_suffix
            using_shared_paths = bool(path_suffix)
            message = expand_t3_thread_references(
                message, cwd=None if history else cwd, reserved_chars=len(reference_suffix)
            )
            if history:
                history.insert(0, "This is historical context from work in T3 Code. Continue from the current request below.")
                if cwd:
                    history.insert(1, f"T3 Code working directory: {cwd}")
                handoff = "\n\n".join(history)
                inline = handoff + "\n\nCurrent request:\n" + message
                fits_prompt = len(inline) + len(reference_suffix) <= server.MAX_MESSAGE_CHARS
                pack = handoff_pack_path(staging, cwd=cwd, path_folder=path_folder, task_id=task_id)
                handoff_by_path = bool(path_folder and pack.resolve().is_relative_to(Path(path_folder).resolve()))
                if not fits_prompt and (handoff_by_path or len(files) < server.FILES["maxItems"]):
                    pack_dir = pack.parent
                    pack_dir.mkdir(parents=True, exist_ok=True)
                    if pack_dir.is_symlink() or not pack_dir.is_dir():
                        raise ValueError("The ACP attachment staging path is not a directory.")
                    with pack.open("x", encoding="utf-8") as output:
                        output.write("# T3 Code handoff\n\n" + handoff + "\n")
                    if handoff_by_path:
                        using_shared_paths = True
                        source = f"the local file {json.dumps(str(pack), ensure_ascii=False)} from the Gemini shared folder"
                    else:
                        files.append(str(pack))
                        source = "the attached t3-code-handoff.md"
                    message = f"Read {source} for the work since this Gemini task last ran.\n\nCurrent request:\n{message}"
                else:
                    message = inline
            message += reference_suffix
            if not message.strip() and files:
                message = "Use the attached files as context."
            model, effort = self.selection(context_session)
            args = {"task_id": task_id, "message": message, "timeout_seconds": server.MAX_TRACKING_SECONDS}
            if binding:
                args["binding_id"] = binding
            if files:
                args["files"] = files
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
            if selected_folder == DEFAULT_FOLDER["value"]:
                if not binding:
                    args["shared_folder"] = "current"
            elif folder_path or using_shared_paths:
                args["shared_folder"] = folder_path or path_folder
            if not binding and not args.get("shared_folder") and not default_folder:
                raise ValueError("Choose a Gemini shared folder before starting a native task.")
            deadline = time.monotonic() + UI_QUEUE_SECONDS
            prior_turn_deadline = time.monotonic() + server.MAX_TRACKING_SECONDS
            tool = {"toolCallId": task_id}
            self.update(session, {"sessionUpdate": "tool_call", **tool,
                                  "title": "Waiting for the Gemini Desktop window", "status": "pending"})
            waiting_for_binding = False
            while True:
                try:
                    first_task = {"acp_session": pending} if not binding else {"queue_bound": True}
                    result = server.call("gemini_submit_task", args, handoff_items=items, cancelled=cancelled, **first_task)
                    if (
                        result["status"] == "not_submitted"
                        and result.get("code") in {"shared_folder_unavailable", "folder_menu_missing", "folder_control_missing"}
                        and not binding and selected_folder is None and "shared_folder" not in args
                        and not files and not using_shared_paths and not cancelled.is_set()
                    ):
                        self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed",
                                              "title": "Default folder unavailable. Trying the current Gemini folder."})
                        args["shared_folder"] = "current"
                        task_id = "acp-" + uuid.uuid4().hex
                        with self.state_lock:
                            self.active_task_ids[session] = task_id
                        args["task_id"] = task_id
                        tool = {"toolCallId": task_id}
                        self.update(session, {"sessionUpdate": "tool_call", **tool, "status": "pending",
                                              "title": "Using the current Gemini folder"})
                        continue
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
            self.update(session, {"sessionUpdate": "tool_call_update", **tool,
                                  "title": "Gemini Desktop", "status": "in_progress"})
            prior_progress = (None, ())
            asked_card = None
            answer = None
            tracking_deadline = time.monotonic() + args["timeout_seconds"]
            use_long_poll = server.daemon_socket_path().exists()
            interval = 0.2 if use_long_poll else 2
            while result["status"] in TRACKING_STATES and wait_to_poll(
                task_id, tracking_deadline, cancelled, interval=interval,
            ):
                use_long_poll = server.daemon_socket_path().exists()
                poll_started = time.monotonic()
                try:
                    if use_long_poll:
                        result = server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled, long_poll_ms=2000)
                    else:
                        result = server.call("gemini_get_result", {"task_id": task_id}, cancelled=cancelled)
                    binding = binding or result.get("binding_id")
                    result = recover_after_reopen(thread, binding, task_id, result, cancelled)
                except server.BridgeBusy:
                    interval = 0.5
                    continue
                elapsed = time.monotonic() - poll_started
                interval = max(0.2, 2.0 - elapsed) if use_long_poll else 2
                label = {
                    "running": "Gemini Desktop is running",
                    "attention_required": "Gemini Desktop needs attention",
                    "conversation_not_found": "Open the bound task in Gemini Desktop",
                }.get(result["status"])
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
                    card = (question, options)
                    if self.elicitation_supported and question and len(options) >= 2 and not cancelled.is_set():
                        if input_request is None and card != asked_card:
                            input_request = self.ask_task_input(session, task_id, question, options)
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
                                if (value.get("action") == "accept" and isinstance(index, str)
                                        and index in {str(i) for i in range(len(options))}):
                                    answer = (card, options[int(index)])
                        if answer is not None:
                            if answer[0] == card:
                                outcome = server.answer_task_input(task_id, question, options, answer[1], cancelled=cancelled)
                                if outcome["status"] in {"submission_pending", "confirmation_pending", "helper_busy"}:
                                    continue
                                if outcome["status"] in {"input_selected", "input_submitted"}:
                                    label = "Gemini Desktop received your answer"
                                    options = ()
                            answer = None
                        if input_request is not None and card == asked_card:
                            options = ()
                elif result["status"] == "running":
                    asked_card = None
                    answer = None
                    if input_request is not None:
                        with self.state_lock:
                            self.elicitations.pop(input_request, None)
                        input_request = None
                if result["status"] in TRACKING_STATES:
                    code = result.get("code")
                    if code == "submission_pending":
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
            with server.journal(wait_seconds=8) as db:
                self.deliver_reply(db, server.read_task(db, task_id), result,
                                   lambda text: self.text(session, "assistant", text))
            self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "completed",
                                  **({"content": []} if prior_progress[1] else {})})
            binding = binding or result.get("binding_id")
            with self.state_lock:
                pending_selection = self.selections.get(pending)
                session_folder = self.folder_selections.get(session)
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
                        if session_folder is not None:
                            stored.setdefault("acp_folder", session_folder)
                        server.save_conversation(db, stored)
            except (OSError, RuntimeError, sqlite3.Error) as error:
                print(f"Unable to record ACP delivery for {task_id}: {error}", file=sys.stderr)
            self.result(request_id, {"stopReason": "end_turn"})
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
            if tool:
                self.update(session, {"sessionUpdate": "tool_call_update", **tool, "status": "failed"})
            self.error(request_id, str(error))
        finally:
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
                now = time.monotonic()
                last_refresh = getattr(self, "_last_session_list_snapshot", None)
                if last_refresh is None or now - last_refresh >= 30.0:
                    self._last_session_list_snapshot = now
                    def _bg_refresh():
                        try:
                            snapshot = server.invoke("snapshot", 5, mode="task")
                            if snapshot.get("status") in {"ready", "running"}:
                                with server.journal(wait_seconds=4) as db:
                                    server.remember_conversation(db, snapshot)
                        except Exception:
                            pass
                    threading.Thread(target=_bg_refresh, daemon=True).start()
                sessions = [
                    {"sessionId": item["binding_id"], "title": item["title"], "cwd": params.get("cwd", str(Path.home())),
                     "updatedAt": datetime.fromtimestamp(item["updated_at"], timezone.utc).isoformat()}
                    for item in sorted(server.read_bindings(), key=lambda item: item["updated_at"], reverse=True)
                ]
                self.result(request_id, {"sessions": sessions})

            self._run_request(request_id, work, async_dispatch=async_dispatch)
        elif method == "session/new":
            session = acp_session_prefix() + uuid.uuid4().hex
            if isinstance(params.get("cwd"), str):
                with self.state_lock:
                    self.working_directories[session] = params["cwd"]
            self.result(request_id, {"sessionId": session, "configOptions": self.configuration(session, task_models())})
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
                                self.folder_selections.pop(session, None)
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
                    self.folder_selections.pop(session, None)
                    self.working_directories.pop(session, None)
            self.result(request_id, {})
        else:
            self.error(request_id, f"Unsupported ACP method: {method}", -32601)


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
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            agent.dispatch(request, async_dispatch=True)
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, sqlite3.Error) as error:
            if isinstance(request, dict) and "id" in request:
                agent.error(request["id"], str(error))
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
    if remote_mode():
        raise ValueError("Automatic T3 sync is unavailable in remote mode. Use /sync in the ACP session.")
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


def t3_status(session):
    if not BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    if remote_mode():
        return {"binding_id": session, "t3_status": "remote", "running": False, "auto_sync": False}
    thread = THREAD_PREFIX + session
    database = t3_userdata() / "statev2.sqlite"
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
    with (server.SUPPORT / (session + ".sync.lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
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
    if remote_mode():
        raise ValueError("Automatic T3 sync is unavailable in remote mode. Use /sync in the ACP session.")
    if t3_status(session)["running"]:
        return "busy"
    with server.read_journal() as db:
        pending_reply = detached_task(db, session) if db is not None else None
    if pending_reply:
        task_id = pending_reply["task_id"]
        observed = server.get_result(task_id)
        if observed["status"] == "completed" and not t3_status(session)["running"]:
            run_t3_cli("thread", "send", THREAD_PREFIX + session, f"/sync {task_id}")
            return "detached_dispatched"
        if observed["status"] in server.TERMINAL | {"timed_out"}:
            with server.journal(wait_seconds=4) as db:
                task = server.read_task(db, task_id)
                if task and task.get("acp_track_detached"):
                    task.pop("acp_track_detached", None)
                    server.save(db, task)
        else:
            return "detached_waiting"
    item = server.read_conversation(session, follow_sidebar=True, budget=server.BOUND_READ_SECONDS, wait_seconds=4)
    with server.journal(wait_seconds=4) as db:
        stored = server.binding(db, session)
        messages = stored["messages"]
        changed = (item["status"] != "running" and "sync_cursor" in stored and messages != stored["sync_cursor"]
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
        run_t3_cli("thread", "send", THREAD_PREFIX + session, "/sync")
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


def run_watch_daemon():
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    lock_path = server.SUPPORT / "watch-daemon.lock"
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
        try:
            log_auto_sync(f"Watch daemon started pid={os.getpid()}")
            while not stop_event.is_set():
                watches = list_watches()
                if not watches:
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
                                continue
                            watch_once(binding)
                            next_at = time.time() + 3.0
                            update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                            earliest_next = min(earliest_next, next_at)
                        else:
                            outcome = watch_once(binding)
                            now_after = time.time()
                            if outcome == "changed":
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
                    except ValueError as error:
                        detail = str(error)
                        if mode == "detached" and "Import this binding" in detail:
                            remove_watch(binding)
                            previous_errors.pop(binding, None)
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
                        if previous_errors.get(binding) != detail:
                            log_auto_sync(f"{binding}: {detail}")
                            previous_errors[binding] = detail
                        next_at = time.time() + 15.0
                        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error):
                            update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                        earliest_next = min(earliest_next, next_at)
                sleep_for = max(0.5, min(5.0, earliest_next - time.time()))
                stop_event.wait(sleep_for)
            log_auto_sync("Watch daemon stopped")
            return 0
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)


if __name__ == "__main__":
    sys.exit(run())
