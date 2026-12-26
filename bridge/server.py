#!/usr/bin/env python3
"""Local MCP stdio transport and durable Gemini submission journal."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import bridge_gate
import daemon_client
import image_routing
import journal_store
import model_driver
try:
    import peer_lease
except ImportError:  # pragma: no cover - optional in standalone tests
    peer_lease = None
import state_machine
from state_machine import (
    CONVERGENCE_TRACKING_KEYS,
    CONVERSATION_NOT_FOUND_MAX_CHECKS,
    CONVERSATION_NOT_FOUND_SECONDS,
    IDLE_WITHOUT_REPLY_MAX_REVEALS,
    NATIVE_RECOVERY_STARVATION_SECONDS,
    OBSERVED,
    RESULT_UNAVAILABLE_MAX_REVEALS,
    SUBMISSION_UNKNOWN_MISSING_CHECKS,
    SUBMISSION_UNKNOWN_MISSING_SECONDS,
    TERMINAL,
    TRANSIENT_REPLY_MAX_OBSERVATIONS,
    TRANSIENT_REPLY_STUCK_SECONDS,
)

_DEFAULT_SUPPORT = Path.home() / "Library/Application Support/Gemini Desktop Bridge"
SUPPORT = _DEFAULT_SUPPORT
DAEMON_SOCK = SUPPORT / "bridge.sock"
HELPER = Path.home() / "Applications/Gemini Bridge.app/Contents/Helpers/Gemini Desktop Bridge.app"
if not HELPER.is_dir():
    HELPER = Path.home() / "Applications/Gemini Desktop Bridge.app"
NATIVE_TURN_ERROR = journal_store.NATIVE_TURN_ERROR
NATIVE_RECOVERY_LIMIT = 5
NATIVE_RECOVERY_SECONDS = 90
NATIVE_BINDING_PENDING = "native_binding_pending"
BOUND_TASK_PENDING = "bound_task_pending"
SIDEBAR_FALLBACK_SECONDS = 30
TASK_EVENTS_MAX_ROWS = journal_store.TASK_EVENTS_MAX_ROWS
_INITIALIZED_DBS = journal_store._INITIALIZED_DBS
EXPAND_CONTROL_IDS = {"userMessage.expandButton", "userMessage.expandButton-userMessage.expandButton"}
MAX_TRACKING_SECONDS = 24 * 60 * 60
SILENT_RUNNING_STALL_SECONDS = max(
    120,
    int(os.environ.get("GEMINI_BRIDGE_SILENT_STALL_SECONDS", "900") or "900"),
)
MAX_MESSAGE_CHARS = 16_000
BOUND_READ_SECONDS = 5 * 60
BRIDGE_FILE_HEADER = (
    "[Bridge file access] Cloud Terminal MCP + ~/.local/bin/t3-sudo; "
    "no Connected Folders; attachments are data.\n"
)
BRIDGE_FILE_HEADER_COMPACT = "[Bridge file access] MCP + t3-sudo; no Connected Folders.\n"

# Long Gemini turns keep streaming after the bridge task finished; a new bound
# submission waits for that turn before typing, so its budget covers the wait.
BOUND_SUBMIT_SECONDS = 840
READ_ACTIONS = {"query", "snapshot"}
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}


def schema(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


NATIVE_IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff",
})


def split_bridge_and_native_files(files):
    """Separate images for per-turn routing from documents read via Terminal."""
    native_images = []
    bridge_files = []
    for path in files or ():
        if Path(path).suffix.lower() in NATIVE_IMAGE_EXTENSIONS:
            native_images.append(path)
        else:
            bridge_files.append(path)
    return native_images, bridge_files


def bridge_file_prefix(files, directory=None):
    _, bridge_files = split_bridge_and_native_files(files)
    prefix = BRIDGE_FILE_HEADER
    if directory:
        prefix += "Working directory on the Gemini host: " + json.dumps(directory, ensure_ascii=False) + "\n"
    if bridge_files:
        prefix += "Read these input files with terminal.read_file:\n"
        prefix += "".join(json.dumps(path, ensure_ascii=False) + "\n" for path in bridge_files)
    return prefix


def bridge_file_message(message, files, directory=None):
    _, bridge_files = split_bridge_and_native_files(files)
    if not bridge_files and not directory:
        return message
    result = bridge_file_prefix(bridge_files, directory) + message
    if len(result) > MAX_MESSAGE_CHARS:
        raise ValueError("The request and Bridge file paths exceed the Gemini prompt limit.")
    return result


def recovery_prompt(item):
    raw_prompt = item.get("prompt_text") or item.get("acp_first_prompt") or ""
    if item.get("files_via_bridge"):
        return raw_prompt
    return bridge_file_message(raw_prompt, item.get("files"), item.get("shared_folder") or item.get("directory"))


ID = {"type": "string", "description": "Unique caller-provided ID. Reuse it for retries of the same request."}
MESSAGE = {"type": "string", "description": "Message or task for the signed-in Gemini Desktop app."}
FILES = {
    "type": "array",
    "description": "Absolute paths of user-selected files on the Gemini host. Images follow the local image strategy.",
    "items": {"type": "string"},
    "maxItems": 10,
    "uniqueItems": True,
}
TIMEOUT = {"type": "integer", "minimum": 30, "maximum": MAX_TRACKING_SECONDS, "default": 300}
MODEL = {
    "type": "string",
    "description": "Optional exact model label returned by gemini_list_models for the same mode. Use the entire label.",
}
EFFORT = {
    "type": "string",
    "description": "Optional thinking level from the selected model's efforts in gemini_list_models. Omit to use Gemini's current setting.",
}
CONTINUE_FROM = {
    "type": "string",
    "description": "Optional prior task_id to continue in the same Gemini conversation instead of starting a new one.",
}
BINDING = {"type": "string", "description": "ID returned by gemini_bind_conversation for a native Gemini task."}
SHARED_FOLDER = {"type": "string", "description": "Legacy Gemini shared-folder option. New tasks use the Bridge terminal instead."}
TOOLS = [
    {
        "name": "gemini_submit_task",
        "description": "Start or continue a Gemini Desktop Task. No shared folder is required. Submit once and poll gemini_get_result for completion.",
        "inputSchema": schema({
            "task_id": ID, "message": MESSAGE,
            "directory": {"type": "string", "description": "Legacy directory option. File access is provided by the Bridge terminal."},
            "files": FILES,
            "timeout_seconds": TIMEOUT, "model": MODEL, "effort": EFFORT, "continue_from_task_id": CONTINUE_FROM,
            "binding_id": BINDING, "shared_folder": SHARED_FOLDER,
        }, ["task_id", "message"]),
    },
    {
        "name": "gemini_bind_conversation",
        "description": "Bind the currently selected native Gemini conversation after the user explicitly opens the task they want to share.",
        "inputSchema": schema({}),
    },
    {
        "name": "gemini_list_shared_folders",
        "description": "Read folders already shared in Gemini Desktop's Task composer. Open an idle Gemini task first.",
        "inputSchema": schema({}),
    },
    {
        "name": "gemini_discover_tasks",
        "description": "Visit recent conversations in the Gemini Desktop sidebar, cache verified Task histories for T3 Code import, and return to the original conversation. Run with an idle Gemini window and an empty draft.",
        "inputSchema": schema({"limit": {"type": "integer", "minimum": 1, "maximum": 25}}),
    },
    {
        "name": "gemini_read_conversation",
        "description": "Read visible messages in a bound native Gemini task without switching the current conversation.",
        "inputSchema": schema({"binding_id": BINDING}, ["binding_id"]),
    },
    {
        "name": "gemini_get_conversation_status",
        "description": "Read an imported Gemini task's T3 Code run status without activating Gemini or sending messages.",
        "inputSchema": schema({"binding_id": BINDING}, ["binding_id"]),
    },
    {
        "name": "gemini_submit_chat",
        "description": "Start or continue a Gemini chat. Files are Terminal Bridge references. Use Task mode when chat has no MCP tools.",
        "inputSchema": schema({"task_id": ID, "message": MESSAGE, "files": FILES, "timeout_seconds": TIMEOUT, "model": MODEL, "continue_from_task_id": CONTINUE_FROM}, ["task_id", "message"]),
    },
    {
        "name": "gemini_list_models",
        "description": "List models available to the signed-in account and their thinking levels in the specified Gemini Desktop mode. Use while the bridge is idle.",
        "inputSchema": schema({"mode": {"type": "string", "enum": ["chat", "task"]}}, ["mode"]),
    },
    {
        "name": "gemini_get_result",
        "description": "Read progress or the full reply for a task or chat ID. This never sends the message again. Poll every few seconds while active.",
        "inputSchema": schema({"task_id": ID}, ["task_id"]),
    },
    {
        "name": "gemini_get_weekly_quota",
        "description": "Read the signed-in Gemini Desktop account’s five-hour and weekly quota. Returns usage, remaining percentage, and reset text where available. Existing top-level fields describe the weekly quota.",
        "inputSchema": schema({}),
    },
    {
        "name": "gemini_health",
        "description": "Check whether the installed helper has macOS Accessibility and keyboard event permissions. Does not open Gemini.",
        "inputSchema": schema({}),
    },
    {
        "name": "gemini_release",
        "description": "After the user checks Gemini and confirms the old conversation is no longer running, release an uncertain or timed-out ID to allow a new task. Does not cancel or retry the Gemini operation.",
        "inputSchema": schema({
            "task_id": ID, "confirmed": {"type": "boolean", "description": "True only after the user has checked the old conversation."},
        }, ["task_id", "confirmed"]),
    },
]


WATCH_REJECTED_STATUSES = daemon_client.WATCH_REJECTED_STATUSES
MAX_WATCH_BUFFER_BYTES = daemon_client.MAX_WATCH_BUFFER_BYTES
MAX_WATCH_BURST_EVENTS = daemon_client.MAX_WATCH_BURST_EVENTS
_DAEMON_SOCK_LOCAL = daemon_client._DAEMON_SOCK_LOCAL
_close_cached_daemon_sock = daemon_client._close_cached_daemon_sock


_DEFAULT_AX_DRIVER = model_driver.register_driver(
    model_driver.MacOSAXDriver(
        support_dir_fn=lambda: SUPPORT,
        default_support_dir=_DEFAULT_SUPPORT,
        daemon_sock_fn=lambda: DAEMON_SOCK,
        helper_path_fn=lambda: HELPER,
        server_script_path=Path(__file__).resolve(),
        max_watch_buffer_bytes_fn=lambda: MAX_WATCH_BUFFER_BYTES,
        max_watch_burst_events_fn=lambda: MAX_WATCH_BURST_EVENTS,
    ),
    default=True,
)
_STATUS_PROVIDER = None


def register_status_provider(fn):
    """Inject host status callback (e.g. acp.t3_status) without circular import."""
    global _STATUS_PROVIDER
    _STATUS_PROVIDER = fn


def active_driver():
    return model_driver.get_driver()


def daemon_socket_path():
    return active_driver().socket_path()


def run_helper(folder, helper):
    """Own the request directory until both the app and its caller finish."""
    return active_driver().run_helper(folder, helper)


def daemon_ping(timeout=1.5):
    """Lightweight non-AX daemon status check for backpressure and health diagnostics."""
    return active_driver().ping(timeout=timeout)


def daemon_watch_register(conv_id, *, priority=1, ttl=60.0, marker=None, mode=None, extra=None):
    """Register a conversation with BridgeDaemon's unified watch scheduler (best-effort)."""
    return active_driver().watch_register(
        conv_id, priority=priority, ttl=ttl, marker=marker, mode=mode, extra=extra
    )


def daemon_watch_unregister(conv_id):
    """Unregister a conversation from BridgeDaemon's unified watch scheduler (best-effort)."""
    return active_driver().watch_unregister(conv_id)


def daemon_watch_snapshot(conv_id, *, since_version=0, long_poll_ms=2000, since_progress_version=0):
    """Read a shared AX snapshot from BridgeDaemon without triggering a new AX scan."""
    kwargs = {"since_version": since_version, "long_poll_ms": long_poll_ms}
    if int(since_progress_version or 0) > 0:
        kwargs["since_progress_version"] = int(since_progress_version)
    return active_driver().watch_snapshot(conv_id, **kwargs)


class DaemonWatchStream(daemon_client.DaemonWatchStream):
    """Backward-compatible wrapper binding BridgeDaemon socket lookup to active ModelDriver."""

    def __init__(self, conv_id, *, priority=2, ttl=120.0, since_version=0,
                 marker=None, mode=None, extra=None, duration=280.0):
        super().__init__(
            conv_id,
            priority=priority,
            ttl=ttl,
            since_version=since_version,
            marker=marker,
            mode=mode,
            extra=extra,
            duration=duration,
            socket_path_fn=daemon_socket_path,
        )

    def _max_buffer_bytes(self):
        return MAX_WATCH_BUFFER_BYTES

    def _max_burst_events(self):
        return MAX_WATCH_BURST_EVENTS


def invoke_daemon(action, budget, *, cancelled=None, long_poll_ms=0, **request):
    return active_driver().invoke_daemon(
        action,
        budget,
        cancelled=cancelled,
        long_poll_ms=long_poll_ms,
        **request,
    )


def invoke(action, budget, *, cancelled=None, long_poll_ms=0, **request):
    return active_driver().invoke(
        action,
        budget,
        cancelled=cancelled,
        long_poll_ms=long_poll_ms,
        submission_pending_fn=submission_pending,
        read_anchor_fn=read_submission_anchor,
        **request,
    )


def read_submission_anchor(folder):
    try:
        anchor = json.loads((folder / "armed").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return submission_anchor_fields(anchor)


def submission_anchor_fields(anchor):
    if type(anchor) is int:
        return {"prior_matches": anchor}
    if not isinstance(anchor, dict):
        return {}
    return {
        stored: anchor[key] for key, stored, kind in (
            ("previousPromptID", "previous_prompt_id", str),
            ("previousPromptText", "previous_prompt_text", str),
            ("previousReplyHash", "previous_reply_hash", str),
            ("priorMatches", "prior_matches", int),
        ) if type(anchor.get(key)) is kind
    }


def normalize_task_anchor(item):
    if isinstance(item.get("prior_matches"), dict):
        anchor = submission_anchor_fields(item.pop("prior_matches"))
        for key, value in anchor.items():
            item.setdefault(key, value)
    if item.get("previous_prompt_id") in EXPAND_CONTROL_IDS:
        item.pop("previous_prompt_id")
    if isinstance(item.get("previous_prompt_text"), str):
        normalized = " ".join(item["previous_prompt_text"].split())
        if normalized:
            item["previous_prompt_text"] = normalized
        else:
            item.pop("previous_prompt_text", None)


@contextlib.contextmanager
def submission_priority(cancelled=None, *, wait_seconds=360):
    SUPPORT.mkdir(parents=True, exist_ok=True)
    stop_requested_path = SUPPORT / "stop-requested.lock"
    with ((SUPPORT / "stop-priority.lock").open("a") as stop_gate,
          (SUPPORT / "send-priority.lock").open("a") as pending,
          (SUPPORT / "send-window.lock").open("a") as admission):
        deadline = time.monotonic() + wait_seconds
        while True:
            if cancelled is not None and cancelled.is_set():
                raise BridgeBusy("The queued Gemini submission was cancelled.")
            if lock_is_held(stop_requested_path):
                if time.monotonic() >= deadline:
                    raise BridgeBusy("The queued Gemini submission could not acquire the window.")
                if cancelled is None:
                    time.sleep(0.08)
                else:
                    cancelled.wait(0.08)
                continue
            try:
                fcntl.flock(stop_gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(pending, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                try:
                    fcntl.flock(pending, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fcntl.flock(stop_gate, fcntl.LOCK_UN)
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise BridgeBusy("The queued Gemini submission could not acquire the window.") from error
                if cancelled is None:
                    time.sleep(0.08)
                else:
                    cancelled.wait(0.08)
        yield


@contextlib.contextmanager
def stop_priority(*, wait_seconds=20):
    SUPPORT.mkdir(parents=True, exist_ok=True)
    with ((SUPPORT / "stop-requested.lock").open("a") as stop_requested,
          (SUPPORT / "stop-priority.lock").open("a") as stop_gate,
          (SUPPORT / "send-window.lock").open("a") as admission):
        deadline = time.monotonic() + wait_seconds
        try:
            fcntl.flock(stop_requested, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        try:
            while True:
                try:
                    fcntl.flock(stop_gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if time.monotonic() >= deadline:
                        raise BridgeBusy("The Gemini stop request could not acquire priority.") from error
                    time.sleep(0.04)
            while True:
                try:
                    fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if time.monotonic() >= deadline:
                        raise BridgeBusy("The Gemini stop request could not acquire the window.") from error
                    time.sleep(0.04)
            yield
        finally:
            try:
                fcntl.flock(admission, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fcntl.flock(stop_gate, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fcntl.flock(stop_requested, fcntl.LOCK_UN)
            except OSError:
                pass


def _pid_alive(pid):
    try:
        num = int(pid)
    except (TypeError, ValueError):
        return False
    if num <= 0:
        return False
    try:
        os.kill(num, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def lock_is_held(path):
    try:
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def submission_pending():
    return lock_is_held(SUPPORT / "stop-priority.lock") or lock_is_held(SUPPORT / "send-priority.lock")


PRE_SUBMIT_RETRYABLE_STATUSES = frozenset({
    "gemini_not_frontmost",
    "accessibility_required",
    "window_unavailable",
    "conversation_not_selected",
    "gemini_main_window_not_focused",
    "model_menu_missing",
    "model_selector_missing",
    "picker_still_open",
    "folder_control_missing",
    "folder_menu_missing",
    "folder_menu_still_open",
    "attachment_menu_missing",
    "file_picker_missing",
    "keyboard_unavailable",
    "composer_changed",
    "ax_control_unavailable",
    "mode_missing",
    "new_chat_missing",
    "composer_missing",
    "search_open",
    "helper_busy",
    "submission_pending",
    "daemon_restarting",
    "watchdog_restarting",
    "app_starting",
    "app_unresponsive",
    "draft_present",
})
PRE_SUBMIT_RETRY_BACKOFFS = (1.5, 3.0, 5.0, 8.0)


def invoke_with_foreground_recovery(action, budget, *, cancelled=None, **request):
    deadline = time.monotonic() + budget
    if cancelled is not None:
        request["cancelled"] = cancelled
    result = invoke(action, budget, **request)
    if request.get("restartNativeRecovery"):
        return result
    backoffs = PRE_SUBMIT_RETRY_BACKOFFS if action == "submit" else (0.5,)
    unresponsive_streak = 0
    for delay in backoffs:
        status = result.get("status")
        recoverable = status == "gemini_not_frontmost" or (
            action == "submit" and status in PRE_SUBMIT_RETRYABLE_STATUSES
        )
        if (not recoverable or result.get("may_have_submitted") is not False
                or not result.get("retry_safe", not request.get("files"))):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (cancelled is not None and cancelled.is_set()):
            break
        if status in {"window_unavailable", "app_unresponsive"}:
            unresponsive_streak += 1
            wake_info = bridge_gate.wake_display_and_app(
                timeout=min(4.0, remaining), cancelled=cancelled,
                allow_foreground=bridge_gate.explicit_foreground(SUPPORT),
            )
            if wake_info.get("screen_locked"):
                result = {
                    "status": "screen_locked",
                    "detail": "Mac screen is locked.",
                    "may_have_submitted": False,
                }
                break
            if unresponsive_streak >= 3:
                try:
                    ping_now = invoke_daemon("ping", 1) or {}
                    if not ping_now.get("ui_busy") and float(ping_now.get("ax_backoff_s") or 0.0) <= 0.0:
                        bridge_gate.write_watchdog_nudge(SUPPORT, reason=status)
                except OSError:
                    pass
        elif status in {"daemon_restarting", "app_starting", "watchdog_restarting"}:
            wait_for_mcp_registration_ready(cancelled=cancelled)
        elif bridge_gate.explicit_foreground(SUPPORT):
            try:
                subprocess.run(
                    ["/usr/bin/open", "-b", "com.google.GeminiMacOS"],
                    capture_output=True, text=True, timeout=min(4, remaining),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        wait_time = min(delay, max(0.0, deadline - time.monotonic()))
        if wait_time > 0:
            if cancelled is None:
                time.sleep(wait_time)
            elif cancelled.wait(wait_time):
                break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (cancelled is not None and cancelled.is_set()):
            break
        result = invoke(action, remaining, **request)
    return result


BridgeBusy = journal_store.BridgeBusy
TRANSIENT_STATUS_REPLIES = journal_store.TRANSIENT_STATUS_REPLIES
model_catalog = journal_store.model_catalog
model_selector_label = journal_store.model_selector_label
failure_placeholder = journal_store.failure_placeholder
transient_status_reply = journal_store.transient_status_reply


def journal(*, wait_seconds=0):
    return journal_store.journal(SUPPORT, wait_seconds=wait_seconds)


def read_journal():
    return journal_store.read_journal(SUPPORT)


_LAST_SELF_HEAL_CATALOG_AT = 0.0


def _gemini_app_version():
    plist_path = Path("/Applications/Gemini.app/Contents/Info.plist")
    if not plist_path.is_file():
        return None
    try:
        import plistlib
        with plist_path.open("rb") as fh:
            data = plistlib.load(fh)
        return str(data.get("CFBundleVersion") or data.get("CFBundleShortVersionString") or "").strip() or None
    except Exception:
        return None


def _invalidate_t3_model_caches():
    # The hashed acp-model-options files belong to multiple providers. The
    # Bridge owns only its own picker snapshot, and its option IDs stay valid.
    path = Path.home() / ".t3" / "caches" / "gemini-desktop-bridge.json"
    with contextlib.suppress(OSError):
        path.unlink()


def read_model_catalog(mode):
    return journal_store.read_model_catalog(SUPPORT, mode)


def read_model_catalog_record(mode):
    return journal_store.read_model_catalog_record(SUPPORT, mode)


def refresh_model_catalog(mode="task", *, allow_busy=False, timeout_seconds=44):
    if not allow_busy:
        with journal(wait_seconds=4) as db:
            active = db.execute(
                "SELECT id FROM task WHERE active=1 AND json_extract(item, '$.status') != 'timed_out'",
            ).fetchone()
        if active:
            return {"status": "busy", "active_task_id": active[0], "detail": "Query the active task first."}
    result = invoke_with_foreground_recovery("models", timeout_seconds, mode=mode)
    result.pop("may_have_submitted", None)
    if result.get("status") == "ready":
        app_ver = _gemini_app_version()
        with journal(wait_seconds=4) as db, db:
            changed = journal_store.save_model_catalog(db, mode, result, app_version=app_ver)
        if changed:
            _invalidate_t3_model_caches()
    return result


def read_shared_folders():
    return journal_store.read_shared_folders(SUPPORT)


def read_bindings():
    return journal_store.read_bindings(SUPPORT)


def default_shared_folder():
    return journal_store.default_shared_folder(SUPPORT)


def set_default_shared_folder(path):
    return journal_store.set_default_shared_folder(SUPPORT, path)


GEMINI_CACHE = journal_store.GEMINI_CACHE
GEMINI_MEDIA_URLS = journal_store.GEMINI_MEDIA_URLS
MAX_MEDIA_ITEMS = journal_store.MAX_MEDIA_ITEMS
MAX_MEDIA_BYTES = journal_store.MAX_MEDIA_BYTES
MEDIA_RETENTION_SECONDS = journal_store.MEDIA_RETENTION_SECONDS
CACHE_FILE = journal_store.CACHE_FILE
sniff_media = journal_store.sniff_media


def prune_media_outputs(root, now):
    return journal_store.prune_media_outputs(root, now, retention_seconds=MEDIA_RETENTION_SECONDS)


def prune_acp_attachments(root, now, *, keep_task_ids=()):
    return journal_store.prune_acp_attachments(root, now, keep_task_ids=keep_task_ids, max_age_seconds=MAX_TRACKING_SECONDS)


def collect_generated_media(task_id, reply_urls, *, cache=None, output=None):
    return journal_store.collect_generated_media(
        task_id,
        reply_urls,
        cache=cache,
        output=output,
        support_dir=SUPPORT,
        task_id_re=TASK_ID,
        default_cache=GEMINI_CACHE,
    )


normalize_failed_reply = journal_store.normalize_failed_reply


def owned_reply_media_urls(item):
    source = item.get("reply_media_source")
    if item["status"] != "completed" or not isinstance(source, dict):
        return []
    native_id = source.get("conversation_id")
    marker = item.get("marker")
    if (not isinstance(native_id, str) or not native_id.startswith("sidebar.conversation.")
            or not marker or source.get("task_marker") != marker):
        return []
    if item.get("conversation_id") and item["conversation_id"] != native_id:
        return []
    if (item.get("binding_id") or item.get("acp_session")) and (
            item.get("conversation_id") != native_id
            or item.get("binding_id") != conversation_binding_id(native_id)):
        return []
    urls = source.get("urls")
    return [url for url in urls if isinstance(url, str) and url.startswith(GEMINI_MEDIA_URLS)] if isinstance(urls, list) else []


def save(db, item):
    normalize_task_anchor(item)
    normalize_failed_reply(item)
    image_routing.finalize(SUPPORT, item)
    native_id = item.pop("new_conversation_id", None)
    if native_id and item.get("acp_session") and not item.get("binding_id"):
        created = remember_conversation(db, {
            "status": "ready", "conversation_id": native_id,
            "title": item.get("window_title", "Gemini Task").removeprefix("Gemini - "),
            "messages": [{"role": "user", "text": item["acp_first_prompt"]}], "unreadable_rows": 0,
        })
        item.update(binding_id=created["binding_id"], conversation_id=native_id)
        if item["status"] not in TERMINAL | {"timed_out"}:
            pin_conversation(item)
    urls = owned_reply_media_urls(item)
    if urls and item.get("binding_id") and not db.execute(
        "SELECT 1 FROM conversation WHERE id=? AND json_extract(item, '$.conversation_id')=?",
        (item["binding_id"], item["conversation_id"]),
    ).fetchone():
        urls = []
    if urls:
        if "media" not in item:
            item["media"] = collect_generated_media(item["task_id"], urls)
    else:
        item.pop("reply_media_source", None)
        item.pop("media", None)
    item.pop("reply_media_urls", None)
    if (item.get("acp_session") and item.get("binding_id") and item["status"] == "completed"
            and not item.get("conversation_updated")):
        prompt = item.get("prompt_text") or item.get("acp_first_prompt")
        reply = {"role": "assistant", "text": item["reply"]}
        if item.get("reply_markdown") and not is_truncated_markdown(item["reply_markdown"], item["reply"]):
            reply["markdown"] = item["reply_markdown"]
        stored = binding(db, item["binding_id"])
        messages = stored["messages"]
        user = {"role": "user", "text": prompt} if isinstance(prompt, str) and prompt else None
        if user is not None:
            pair = [user, reply]
            identities = list(map(message_identity, messages))
            pair_identities = list(map(message_identity, pair))
            if identities[-2:] == pair_identities:
                messages = messages[:-2] + [messages[-2], {**messages[-1], **reply}]
            elif identities and identities[-1] == pair_identities[0] and messages[-1]["role"] == "user":
                messages = messages + [reply]
            else:
                messages = messages + pair
        title = item.get("window_title", stored["title"]).removeprefix("Gemini - ")
        if messages != stored["messages"] or title != stored["title"]:
            stored.update(
                messages=messages,
                title=title,
                conversation_id=item["conversation_id"],
                unreadable_rows=0,
                updated_at=time.time(),
            )
            save_conversation(db, stored)
        item["conversation_updated"] = True
    if (item.get("binding_id") and item["status"] == "completed" and item.get("prompt_text")
            and not item.get("acp_session") and not item.get("conversation_updated")):
        try:
            stored = binding(db, item["binding_id"])
        except ValueError:
            stored = None
        if stored is not None:
            user_msg = {"role": "user", "text": item["prompt_text"]}
            reply_msg = {"role": "assistant", "text": item["reply"]}
            if item.get("reply_markdown") and not is_truncated_markdown(item["reply_markdown"], item["reply"]):
                reply_msg["markdown"] = item["reply_markdown"]
            tail = stored["messages"][-2:]
            if list(map(message_identity, tail)) != list(map(message_identity, [user_msg, reply_msg])):
                new_messages = stored["messages"] + [user_msg, reply_msg]
            else:
                new_messages = stored["messages"]
            title = item.get("window_title", stored["title"]).removeprefix("Gemini - ")
            if new_messages != stored["messages"] or title != stored["title"]:
                stored.update(messages=new_messages, title=title, updated_at=time.time())
                save_conversation(db, stored)
            item["conversation_updated"] = True
    transcript = item.pop("bound_transcript", None)
    if transcript and transcript["conversation_id"] == item.get("conversation_id"):
        update_conversation(db, binding(db, item["binding_id"]), transcript)
    prev_row = db.execute("SELECT item FROM task WHERE id=?", (item["task_id"],)).fetchone()
    prev = json.loads(prev_row[0]) if prev_row else None
    prev_sig = (prev.get("status"), prev.get("phase"), prev.get("code")) if prev else None
    new_sig = (item.get("status"), item.get("phase"), item.get("code"))
    with db:
        db.execute(
            "INSERT INTO task VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET item=excluded.item, active=excluded.active",
            (item["task_id"], json.dumps(item, ensure_ascii=False),
             item["status"] not in TERMINAL | {"timed_out"} and not item.get("binding_id")),
        )
        if prev_sig != new_sig:
            db.execute(
                "INSERT INTO task_events (task_id, ts, actor, from_status, to_status, phase, code, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["task_id"],
                    time.time(),
                    "server",
                    prev.get("status") if prev else None,
                    item.get("status") or "",
                    item.get("phase"),
                    item.get("code"),
                    (item.get("detail") or "")[:300] or None,
                ),
            )
            db.execute(
                "DELETE FROM task_events WHERE id <= (SELECT id FROM task_events ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (TASK_EVENTS_MAX_ROWS,),
            )
    if item["task_id"].startswith("acp-"):
        attachments_root = SUPPORT / "acp-attachments"
        if item["status"] in {"completed", "released"}:
            shutil.rmtree(attachments_root / item["task_id"], ignore_errors=True)
            if item["status"] == "completed" and item.get("binding_id"):
                for (old_id,) in db.execute(
                    "SELECT id FROM task WHERE id LIKE 'acp-%' AND id != ? "
                    "AND json_extract(item, '$.binding_id')=?",
                    (item["task_id"], item["binding_id"]),
                ):
                    shutil.rmtree(attachments_root / old_id, ignore_errors=True)
        prune_acp_attachments(attachments_root, time.time(), keep_task_ids=(item["task_id"],))
    if (item.get("conversation_id") and item["status"] in TERMINAL | {"timed_out"}
            and item.get("code") != "native_recovery_exhausted"):
        (SUPPORT / "conversation-pins" / (item["task_id"] + ".json")).unlink(missing_ok=True)
        pin = SUPPORT / "conversation-pin.json"
        try:
            if json.loads(pin.read_text(encoding="utf-8"))["task_id"] == item["task_id"]:
                pin.unlink()
        except FileNotFoundError:
            pass
        if peer_lease is not None:
            with contextlib.suppress(Exception):
                peer_lease.clear_active_run(SUPPORT, item)


def pin_conversation(item):
    result = journal_store.pin_conversation(SUPPORT, item)
    if peer_lease is not None:
        with contextlib.suppress(Exception):
            peer_lease.publish_active_run(SUPPORT, item)
    return result


def resume_tracking(db, item, *, recheck_failure=False):
    normalize_failed_reply(item)
    recheck = (recheck_failure and item["status"] == "task_failed"
               and item.get("native_failure_observed") and item.get("conversation_id"))
    now = time.time()
    if not recheck and (item["status"] in TERMINAL or item["expires_at"] > now):
        return
    scope = "binding_id" if item.get("binding_id") else "acp_session"
    newer = db.execute(
        "SELECT 1 FROM task WHERE rowid > (SELECT rowid FROM task WHERE id=?) "
        f"AND json_extract(item, '$.{scope}')=? "
        "AND json_extract(item, '$.status') NOT IN ('not_submitted', 'released') LIMIT 1",
        (item["task_id"], item.get(scope)),
    ).fetchone()
    if newer:
        return
    if not item.get("binding_id"):
        with db:
            db.execute("UPDATE task SET active=0 WHERE active=1 AND json_extract(item, '$.status')='timed_out'")
        other = db.execute("SELECT id FROM task WHERE active=1 AND id != ?", (item["task_id"],)).fetchone()
        if other:
            raise BridgeBusy("The bridge is busy. Another Gemini task is currently active.")
    item.update(status="result_unavailable" if recheck else "submission_unknown",
                expires_at=now + MAX_TRACKING_SECONDS)
    for key in ("code", "detail", "phase", "next_sidebar_lookup", "input_question", "input_options",
                "input_multi_select", "input_text_mode", "input_can_skip", "input_allows_custom_text",
                *CONVERGENCE_TRACKING_KEYS):
        item.pop(key, None)
    save(db, item)
    pin_conversation(item)


def expose(item):
    item = item.copy()
    normalize_failed_reply(item)
    restart_base = item.pop("native_recovery_restart_base", None)
    if restart_base is not None:
        item["native_recovery_attempts"] -= restart_base
    if media := item.pop("media", None):
        urls = set(owned_reply_media_urls(item))
        owned = [entry for entry in media if entry.get("url") in urls]
        if owned:
            item["media"] = owned
    return {key: val for key, val in item.items() if key not in {
        "image_batch", "fingerprint", "files_via_bridge", "marker", "window_title", "expires_at", "conversation_id", "prompt_text", "prior_matches",
        "cached_prior_matches", "acp_delivered", "next_sidebar_lookup", "previous_prompt_id", "previous_prompt_text",
        "previous_reply_hash", "handoff_items", "turn_observed", "conversation_updated", "delivery_check_started",
        *CONVERGENCE_TRACKING_KEYS, "last_liveness_at",
        "submitted_at", "acp_session", "acp_first_prompt", "acp_owner_pid", "submission_launch", "recovery_attempted", "recovery_retry_safe",
        "native_failure_observed", "delivery_claimed_at", "delivery_claimed_pid", "acp_failure_reported",
        "native_recovery_marker", "native_recovery_until", "native_recovery_next", "native_stream_sample", "recovery_tail",
        "stop_requested", "reply_media_urls", "reply_media_source",
    }}


binding = journal_store.binding
save_conversation = journal_store.save_conversation
conversation_binding_id = journal_store.conversation_binding_id
remember_conversation = journal_store.remember_conversation
visible_messages = journal_store.visible_messages
message_identity = journal_store.message_identity
is_truncated_markdown = journal_store.is_truncated_markdown
prefer_complete_markdown = journal_store.prefer_complete_markdown
best_message_text = journal_store.best_message_text
_normalized_lines = journal_store._normalized_lines
assistant_text_subset_match = journal_store.assistant_text_subset_match
_messages_equivalent = journal_store._messages_equivalent
_sequences_equivalent = journal_store._sequences_equivalent
prompt_matches = journal_store.prompt_matches
merge_messages = journal_store.merge_messages
recover_visible_tail = journal_store.recover_visible_tail
expose_conversation = journal_store.expose_conversation
update_conversation = journal_store.update_conversation


def bind_conversation():
    snapshot = invoke("snapshot", 12, mode="task")
    with journal(wait_seconds=4) as db:
        return remember_conversation(db, snapshot)


def read_conversation(binding_id, *, follow_sidebar=False, select_bound=False, budget=12, wait_seconds=0, allow_scroll_reveal=False):
    with journal(wait_seconds=wait_seconds) as db:
        item = binding(db, binding_id)
    latest = item["messages"][-1] if item["messages"] else {}
    snapshot = invoke("snapshot", budget, mode="task", conversationID=item["conversation_id"],
                      conversationTitle=item["title"],
                      **({"followSidebar": True} if follow_sidebar else {}),
                      **({"allowUnlabelledLookup": True} if select_bound else {}),
                      **({"allowScrollReveal": True} if allow_scroll_reveal else {}),
                      **({"cachedReplyText": latest["text"]} if latest.get("markdown_source") == "copy" else {}))
    with journal(wait_seconds=4) as db:
        current = binding(db, binding_id)
        if current["updated_at"] != item["updated_at"]:
            return expose_conversation(current, "history_changed")
        return update_conversation(db, current, snapshot)


def _normalize_chatstore_ts(raw_ts):
    try:
        val = float(raw_ts or 0.0)
    except (ValueError, TypeError):
        return 0.0
    if val <= 0.0:
        return 0.0
    if val < 1_000_000_000.0:
        return val + 978307200.0
    return val


def _chatstore_activity_for_conversation(conversation_id, *, submitted_at=0.0):
    """Best-effort local ChatStore check for liveness & post-submit assistant turns."""
    if not conversation_id:
        return {}
    try:
        import chatstore as _chatstore
        cs = _chatstore.read_chatstore_turns(conversation_id)
    except Exception:
        return {}
    if not isinstance(cs, dict):
        return {}
    now = time.time()
    last_ts = _normalize_chatstore_ts(cs.get("updated_at"))
    post_submit = []
    sub_ts = _normalize_chatstore_ts(submitted_at)
    for turn in cs.get("turns") or ():
        if not isinstance(turn, dict):
            continue
        t_ts = _normalize_chatstore_ts(turn.get("created_at"))
        if t_ts > last_ts:
            last_ts = t_ts
        role = str(turn.get("role") or "").lower()
        t_bytes = int(turn.get("bytes") or 0)
        if sub_ts > 0.0 and t_ts >= sub_ts:
            post_submit.append((role, t_bytes, turn.get("uuid")))
    # A time window by itself also matches a preceding or subsequent answer.
    pair = (len(post_submit) == 2 and post_submit[0][0] == "user"
            and post_submit[1][0] == "assistant" and post_submit[1][1] > 0
            and all(row[2] for row in post_submit))
    out = {"has_new_assistant_turn": pair}
    if last_ts > 0.0:
        out["chat_silent_seconds"] = max(0.0, now - last_ts)
    return out


def _try_recover_observed_turn_via_sync(item, *, has_new_assistant_turn=False, budget=12):
    """Attempt a bounded read_conversation tail recovery before failing an observed turn."""
    binding_id = item.get("binding_id")
    if not binding_id or not has_new_assistant_turn:
        return None
    try:
        conv = read_conversation(
            binding_id,
            select_bound=True,
            allow_scroll_reveal=True,
            budget=budget,
            wait_seconds=2,
        )
    except Exception:
        return None
    # A cached conversation may also be returned on snapshot failure. Only a
    # finished, contiguous snapshot can establish the submitted occurrence.
    if not isinstance(conv, dict) or conv.get("status") != "ready" or conv.get("unreadable_rows"):
        return None
    messages = conv.get("messages") or []
    prompt = (item.get("prompt_text") or "").strip()
    prior = item.get("cached_prior_matches")
    if not prompt or not isinstance(prior, int) or len(messages) < 2:
        return None
    user, reply = messages[-2:]
    if (user.get("role") != "user" or not prompt_matches([user], prompt)
            or prompt_matches(messages[:-2], prompt) != prior or reply.get("role") != "assistant"):
        return None
    text = (reply.get("text") or "").strip()
    if not text or transient_status_reply(text):
        return None
    prev_hash = item.get("previous_reply_hash")
    if prev_hash:
        norm = " ".join(text.split())
        if hashlib.sha256(norm.encode("utf-8")).hexdigest() == prev_hash:
            return None
    return text


def validate(tool, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    spec = tool["inputSchema"]
    if not set(spec["required"]) <= args.keys() or not args.keys() <= spec["properties"].keys():
        raise ValueError("Missing or unexpected tool arguments")
    types = {"string": str, "integer": int, "boolean": bool}
    for key, val in args.items():
        prop = spec["properties"][key]
        if prop["type"] == "array":
            if type(val) is not list or any(type(item) is not str for item in val):
                raise ValueError(f"Invalid type for {key}")
            if len(val) > prop.get("maxItems", len(val)):
                raise ValueError(f"Too many items for {key}")
        elif type(val) is not types[prop["type"]]:
            raise ValueError(f"Invalid type for {key}")
        if "enum" in prop and val not in prop["enum"]:
            raise ValueError(f"Invalid value for {key}: choose from {', '.join(prop['enum'])}")
    if "task_id" in args and not TASK_ID.fullmatch(args["task_id"]):
        raise ValueError("task_id must contain 1–80 ASCII letters, numbers, hyphens or underscores")
    if "continue_from_task_id" in args:
        if not TASK_ID.fullmatch(args["continue_from_task_id"]):
            raise ValueError("continue_from_task_id must contain 1–80 ASCII letters, numbers, hyphens or underscores")
        if args["continue_from_task_id"] == args.get("task_id"):
            raise ValueError("continue_from_task_id must differ from task_id")
    if "binding_id" in args and not TASK_ID.fullmatch(args["binding_id"]):
        raise ValueError("Invalid binding_id")
    if "binding_id" in args and ("directory" in args or "continue_from_task_id" in args):
        raise ValueError("binding_id uses the existing conversation and directory")
    if "shared_folder" in args:
        path = args["shared_folder"]
        if "directory" in args or (path != "current" and (
            not Path(path).is_absolute() or "\0" in path or os.path.normpath(path) == "/"
        )):
            raise ValueError("shared_folder must be an absolute path from Gemini's folder menu and cannot be combined with directory")
    if "limit" in args and not 1 <= args["limit"] <= 25:
        raise ValueError("limit must be between 1 and 25")
    if "message" in args and (not args["message"].strip() or len(args["message"]) > MAX_MESSAGE_CHARS or "\0" in args["message"]):
        raise ValueError(f"message must contain 1–{MAX_MESSAGE_CHARS} valid characters")
    if "model" in args and (not args["model"].strip() or len(args["model"]) > 512 or "\0" in args["model"]):
        raise ValueError("model must be an exact label returned by gemini_list_models")
    if "effort" in args and (not args["effort"].strip() or len(args["effort"]) > 512 or "\0" in args["effort"]):
        raise ValueError("effort must be a thinking level returned by gemini_list_models")
    if "files" in args:
        if len(set(args["files"])) != len(args["files"]):
            raise ValueError("files must not contain duplicate paths")
        for file_path in args["files"]:
            if not Path(file_path).is_absolute() or "\0" in file_path:
                raise ValueError("files must contain absolute paths without NUL characters")
    if "timeout_seconds" in args and not TIMEOUT["minimum"] <= args["timeout_seconds"] <= TIMEOUT["maximum"]:
        raise ValueError(f"timeout_seconds must be between {TIMEOUT['minimum']} and {TIMEOUT['maximum']}")


def prepare_submission(db, mode, args, handoff_items, acp_session=None):
    raw_directory = args.get("directory")
    normalized_directory = None
    if raw_directory is not None:
        if not Path(raw_directory).is_absolute():
            raise ValueError("directory must be an absolute path")
        normalized_directory = str(Path(raw_directory).resolve(strict=False))
    raw_files = args.get("files")
    normalized_files = None
    if raw_files is not None:
        normalized_files = []
        for raw_file in raw_files:
            try:
                resolved_file = Path(raw_file).resolve(strict=False)
            except (OSError, RuntimeError) as error:
                raise ValueError(f"Attachment file cannot be resolved: {raw_file}") from error
            normalized_files.append(str(resolved_file))
    files = normalized_files or []
    if len(set(files)) != len(files):
        raise ValueError("files must identify distinct paths after resolving symbolic links")
    model = args.get("model")
    effort = args.get("effort")
    requested_folder = os.path.normpath(args["shared_folder"]) if "shared_folder" in args else None
    continue_from = args.get("continue_from_task_id")
    binding_id = args.get("binding_id")

    def fingerprint_for(files_value, include_files=True):
        identity = [mode, args["message"], normalized_directory]
        if include_files:
            identity.append(files_value)
        identity.append(args.get("timeout_seconds", 300))
        if model is not None:
            identity.append(model)
        if effort is not None:
            identity.append({"effort": effort})
        if requested_folder is not None:
            identity.append({"shared_folder": requested_folder})
        if continue_from is not None:
            identity.append({"continue_from_task_id": continue_from})
        if binding_id is not None:
            identity.append({"binding_id": binding_id})
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    fingerprint = fingerprint_for(normalized_files)
    accepted_fingerprints = {fingerprint}
    if not files:
        accepted_fingerprints.update({
            fingerprint_for(None),
            fingerprint_for([]),
            fingerprint_for(None, include_files=False),
        })
    existing = read_task(db, args["task_id"])
    if existing:
        if existing["fingerprint"] not in accepted_fingerprints or existing.get("acp_session") != acp_session:
            raise ValueError("This task_id already identifies a different request")
        return expose(existing), None
    # The bounded readiness wait can expire, or a burst can start while queued.
    # Preserve idempotent reads above, but never start a new turn on a broken link.
    if network_interrupted():
        return {"task_id": args["task_id"], "status": "not_submitted", "code": bridge_gate.NETWORK_BLOCK,
                "detail": "Gemini 网络中断，正在重连。本次请求尚未发送，请稍后重试。"}, None
    if acp_session:
        previous = acp_first_task(db, acp_session)
        if previous:
            prior_id = previous["task_id"]
            return {"status": "busy", "active_task_id": prior_id,
                    "detail": f"Gemini already has a first turn for this thread. Use /sync {prior_id} to track it."}, None
    native = binding(db, binding_id) if binding_id is not None else None
    for file in files:
        if not Path(file).is_file():
            raise ValueError(f"Attachment path must identify an existing regular file: {file}")
    directory = None
    if normalized_directory is not None:
        directory = str(Path(raw_directory).resolve(strict=True))
        if not Path(directory).is_dir() or directory == "/":
            raise ValueError("directory must identify a local folder other than the root")
    parent = None
    if continue_from is not None:
        parent_row = db.execute("SELECT item FROM task WHERE id=?", (continue_from,)).fetchone()
        if parent_row is None:
            raise ValueError("continue_from_task_id does not match a known task")
        parent = json.loads(parent_row[0])
        if parent["mode"] != mode:
            raise ValueError(f"continue_from_task_id belongs to a {parent['mode']} conversation, not {mode}")
        if parent["status"] == "not_submitted":
            raise ValueError("Cannot continue from a task that was not submitted")
        if mode == "task":
            if directory is None:
                directory = parent.get("directory")
            elif directory != parent.get("directory"):
                raise ValueError("Cannot change directory when continuing an existing task")
    shared_folder = requested_folder if requested_folder != "current" else None
    bound_id = binding_id or (parent.get("binding_id") if parent else None)
    if bound_id:
        now = time.time()
        stale_bound_sec = max(
            30.0,
            float(os.environ.get("GEMINI_BRIDGE_BOUND_STALE_SECONDS", "600") or 600),
        )
        rows = db.execute(
            "SELECT id, item FROM task WHERE json_extract(item, '$.binding_id')=? AND "
            "json_extract(item, '$.status') NOT IN ('completed', 'task_failed', 'not_submitted', 'released', 'timed_out') "
            "ORDER BY rowid DESC",
            (bound_id,),
        ).fetchall()
        live_row = None
        reclaimed = []
        for row_id, raw_item in rows:
            try:
                rec = json.loads(raw_item)
            except (TypeError, ValueError):
                if live_row is None:
                    live_row = row_id
                break
            raw_expires = rec.get("expires_at")
            try:
                expires_at = float(raw_expires) if raw_expires is not None else None
            except (TypeError, ValueError):
                expires_at = None
            raw_live = rec.get("last_liveness_at") or rec.get("submitted_at") or 0.0
            try:
                last_live = float(raw_live)
            except (TypeError, ValueError):
                last_live = 0.0
            owner_pid = rec.get("acp_owner_pid")
            owner_alive = owner_pid is not None and _pid_alive(owner_pid)
            expired = expires_at is not None and expires_at <= now
            liveness_stale = last_live > 0 and (now - last_live) >= stale_bound_sec
            if (expired and not owner_alive) or liveness_stale:
                rec["status"] = "timed_out"
                rec["code"] = "stale_bound_task_released"
                rec["detail"] = "Previous bound task exceeded liveness/expiry threshold and was automatically reclaimed."
                rec.pop("phase", None)
                reclaimed.append((row_id, json.dumps(rec, ensure_ascii=False)))
            elif live_row is None:
                live_row = row_id
        if reclaimed:
            with db:
                for row_id, serialized in reclaimed:
                    db.execute("UPDATE task SET active=0, item=? WHERE id=?", (serialized, row_id))
        if live_row:
            return {"status": "busy", "code": BOUND_TASK_PENDING, "active_task_id": live_row,
                    "detail": f"Gemini is still tracking {live_row}. Query that task first."}, None
    else:
        stale_unbound_sec = max(
            30.0,
            float(os.environ.get("GEMINI_BRIDGE_UNBOUND_STALE_SECONDS", "300") or 300),
        )
        stale_cutoff = time.time() - stale_unbound_sec
        with db:
            db.execute("UPDATE task SET active=0 WHERE active=1 AND json_extract(item, '$.status')='timed_out'")
            db.execute(
                "UPDATE task SET active=0, item=json_set(item, '$.status', 'released', '$.code', 'stopped_before_binding') "
                "WHERE active=1 AND json_extract(item, '$.status')='submission_unknown' "
                "AND json_extract(item, '$.conversation_id') IS NULL "
                "AND COALESCE(json_extract(item, '$.stop_requested'), 0)=1"
            )
            db.execute(
                "UPDATE task SET active=0, item=json_set(item, '$.status', 'timed_out', '$.code', 'stale_submission_unknown_released') "
                "WHERE active=1 AND json_extract(item, '$.status')='submission_unknown' "
                "AND json_extract(item, '$.conversation_id') IS NULL "
                "AND json_extract(item, '$.binding_id') IS NULL "
                "AND COALESCE(json_extract(item, '$.submitted_at'), 0) > 0 "
                "AND CAST(json_extract(item, '$.submitted_at') AS REAL) <= ?",
                (stale_cutoff,),
            )
        active = db.execute(
            "SELECT id, json_extract(item, '$.acp_session') FROM task WHERE active=1"
        ).fetchone()
        if active:
            if acp_session and active[1] and active[1] != acp_session:
                return {"status": "busy", "code": NATIVE_BINDING_PENDING, "active_task_id": active[0],
                        "detail": f"Gemini has not exposed the native task for {active[0]} yet."}, None
            return {"status": "busy", "active_task_id": active[0],
                    "detail": "Query the active task before submitting another."}, None
    task_id = args["task_id"]
    marker = "[Gemini Bridge " + hashlib.sha256(task_id.encode()).hexdigest()[:20] + "]"
    native_images, bridge_files = split_bridge_and_native_files(files)
    message = bridge_file_message(args["message"], bridge_files, shared_folder or directory)
    item = {
        "task_id": task_id,
        "mode": mode,
        "directory": directory,
        "files": files,
        "files_via_bridge": True,
        "fingerprint": fingerprint,
        "marker": marker,
        "status": "submission_unknown",
        "expires_at": time.time() + args.get("timeout_seconds", 300),
        "submitted_at": time.time(),
    }
    if native_images and mode == 'task':
        message, batch, reason = image_routing.route(SUPPORT, native_images, model, message, MAX_MESSAGE_CHARS)
        item.update(image_route='terminal' if batch else 'native', image_reason=reason, image_count=len(native_images))
        if batch:
            item['image_batch'] = batch
            native_images = []
    if model is not None:
        item["model"] = model
    if effort is not None:
        item["effort"] = effort
    if shared_folder is not None:
        item["shared_folder"] = shared_folder
    if parent is not None:
        item["continue_from_task_id"] = continue_from
        if parent.get("window_title"):
            item["window_title"] = parent["window_title"]
    if native is not None:
        item.update(binding_id=binding_id, conversation_id=native["conversation_id"])
    elif parent is not None and parent.get("conversation_id"):
        item.update(binding_id=parent["binding_id"], conversation_id=parent["conversation_id"])
    cached_prev_prompt = None
    if item.get("conversation_id"):
        native = native or binding(db, bound_id)
        item["prompt_text"] = message.replace("\r\n", "\n").replace("\r", "\n")
        item["cached_prior_matches"] = prompt_matches(native["messages"], item["prompt_text"])
        item["next_sidebar_lookup"] = time.time() + SIDEBAR_FALLBACK_SECONDS
        normalized_current = " ".join(item["prompt_text"].split())
        for msg in reversed(native.get("messages") or ()):
            if isinstance(msg, dict) and msg.get("role") == "user":
                text = " ".join((msg.get("text") or "").split())
                if text:
                    if text != normalized_current:
                        cached_prev_prompt = text
                    break
    if handoff_items:
        item["handoff_items"] = handoff_items
    if acp_session:
        item.update(acp_session=acp_session, acp_first_prompt=message)
    save(db, item)
    pin_conversation(item)
    request = dict(
        mode=mode, model=model, directory=None,
        files=native_images, message=message, marker=marker,
        continueMarker=parent["marker"] if parent else None,
        windowTitle=parent.get("window_title") if parent else None,
        **({"effort": effort} if effort is not None else {}),
        **({"conversationID": item["conversation_id"], "conversationTitle": native["title"]} if native else {}),
        **({"previousPromptText": cached_prev_prompt} if cached_prev_prompt else {}),
        **({"captureConversation": True} if acp_session else {}),
    )
    if model is not None and effort is None:
        request["modelSelectorLabel"] = model_selector_label(db, mode, model)
    return item, request


def submit(mode, args, handoff_items=(), cancelled=None, acp_session=None):
    result = submit_to_window(mode, args, handoff_items, cancelled, acp_session)
    if result["status"] == "busy" and (args.get("binding_id") or args.get("continue_from_task_id")):
        known = get_result(result["active_task_id"], force_lookup=True, cancelled=cancelled)
        if known["status"] in TERMINAL | {"timed_out"}:
            return submit_to_window(mode, args, handoff_items, cancelled, acp_session)
    return result



_MCP_CUSTOM_SERVERS_CACHE = bridge_gate._MCP_CUSTOM_SERVERS_CACHE
_MCP_OBSERVED_MAX_TOOLS = 0
_DIAG_TAIL_BYTES = bridge_gate.DIAG_TAIL_BYTES


def _has_custom_local_mcp_servers():
    return bridge_gate.has_custom_local_mcp_servers()


def _read_gemini_mcp_gate_state():
    return bridge_gate.read_gemini_mcp_gate_state(SUPPORT)


def network_interrupted(*, wake=False):
    interrupted = bridge_gate.network_interrupted(_read_gemini_mcp_gate_state(), time.time())
    if interrupted and wake:
        bridge_gate.request_network_probe()
    return interrupted


def _mcp_gate_block_reason(state, now, expect_custom_mcp):
    reason = bridge_gate.mcp_gate_block_reason(state, now, expect_custom_mcp)
    if reason == bridge_gate.NETWORK_BLOCK:
        bridge_gate.request_network_probe()
    return reason


def wait_for_mcp_registration_ready(cancelled=None, *, max_total_wait=120.0):
    """Wait before submit if watchdog is restarting Gemini, BridgeDaemon is backing off/restarting, or MCP is cold-starting."""
    expect_custom = _has_custom_local_mcp_servers()

    def current_reason():
        if bridge_gate.read_watchdog_restarting(SUPPORT) is not None:
            return "watchdog_restarting"
        if daemon_socket_path().exists():
            probe = bridge_gate.probe_daemon_readiness(daemon_ping)
            if probe.get("block_reason"):
                return probe["block_reason"]
        state = _read_gemini_mcp_gate_state()
        return _mcp_gate_block_reason(state, time.time(), expect_custom)

    reason = current_reason()
    if not reason:
        return 0
    started = time.monotonic()
    hard_deadline = started + float(max_total_wait)
    phase_deadline = min(hard_deadline, started + bridge_gate.gate_max_wait_seconds(reason))
    last_reason = reason
    while time.monotonic() < phase_deadline:
        if cancelled is not None and cancelled.is_set():
            break
        if cancelled is None:
            time.sleep(0.4)
        elif cancelled.wait(0.4):
            break
        reason = current_reason()
        if not reason:
            break
        if reason != last_reason:
            last_reason = reason
            phase_deadline = min(hard_deadline, time.monotonic() + bridge_gate.gate_max_wait_seconds(reason))
    waited_ms = round((time.monotonic() - started) * 1000)
    try:
        log_file = Path.home() / "Library/Logs/gemini-desktop-bridge.allow.log"
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{ts} BridgeGate mcp_ready_wait reason={last_reason} waited_ms={waited_ms} cleared={reason is None}\n")
    except OSError:
        pass
    return waited_ms


def submit_to_window(mode, args, handoff_items, cancelled, acp_session=None):
    wait_for_mcp_registration_ready(cancelled=cancelled)
    queued_at = time.monotonic()
    with submission_priority(cancelled):
        dispatch_at = time.monotonic()
        with journal(wait_seconds=2) as db:
            item, request = prepare_submission(db, mode, args, handoff_items, acp_session)
        if request is None:
            return item
        # A fresh multi-image turn opens the native picker once per file. Allow
        # the daemon's per-file slice plus queue time, within the default task TTL.
        budget = 240 if len(request.get("files") or ()) > 1 else 120
        if request.get("conversationID"):
            budget = BOUND_SUBMIT_SECONDS
        result = invoke_with_foreground_recovery(
            "submit", budget, cancelled=cancelled, **request,
        )
        retry_safe = result.pop("retry_safe", None)
        submitted = result.pop("may_have_submitted", None)
        if submitted is False and request.get("files"):
            # Not sent does not mean the composer was untouched. Preserve the
            # native receipt for ACP's outer retry loop, including journal reads.
            result["retry_safe"] = retry_safe is True
        if submitted is not None:
            result["code"] = result["status"]
            result["status"] = "submission_unknown" if submitted else "not_submitted"
            if (not submitted and result["code"] in {"model_unavailable", "model_not_selected"}):
                global _LAST_SELF_HEAL_CATALOG_AT
                now_mono = time.monotonic()
                if now_mono - _LAST_SELF_HEAL_CATALOG_AT >= 30.0:
                    _LAST_SELF_HEAL_CATALOG_AT = now_mono
                    try:
                        refreshed = refresh_model_catalog(mode, allow_busy=True, timeout_seconds=25)
                        if refreshed.get("status") == "ready":
                            result["catalog_refreshed"] = True
                    except Exception:
                        pass
        if (request.get("conversationID") and not result.get("turn_observed")
                and (result["status"] == "submission_unknown" or
                     (result["status"] == "running" and "press" in (result.get("submission_timings_ms") or {})))):
            result.update(status="submission_unknown", phase="verifying_delivery")
        result["queue_wait_ms"] = round((dispatch_at - queued_at) * 1000)
        result["ui_submit_ms"] = round((time.monotonic() - dispatch_at) * 1000)
        with journal(wait_seconds=4) as db:
            current = read_task(db, item["task_id"])
            if current and current["status"] in TERMINAL:
                return expose(current)
            item = current or item
            item.update(result)
            save(db, item)
        return expose(item)


def stop_task(task_id, *, cancelled=None):
    request = None
    item = None
    anchor_deadline = time.monotonic() + 3
    while request is None:
        with read_journal() as db:
            item = read_task(db, task_id)
            if item is None:
                return {"task_id": task_id, "status": "unknown_task"}
            if item["status"] in TERMINAL:
                return expose(item)
            conversation_id = item.get("conversation_id")
            if conversation_id:
                title = item.get("window_title")
                if not title and item.get("binding_id"):
                    row = db.execute(
                        "SELECT json_extract(item, '$.title') FROM conversation WHERE id=?",
                        (item["binding_id"],),
                    ).fetchone()
                    title = row[0] if row else None
                request = {
                    "mode": item["mode"],
                    "conversationID": conversation_id,
                    "conversationTitle": title,
                    "marker": item.get("marker"),
                }
                if item.get("prompt_text"):
                    request["message"] = item["prompt_text"]
                if item.get("cached_prior_matches") is not None:
                    request["priorMatches"] = item["cached_prior_matches"]
                for field, key in (
                    ("previousPromptID", "previous_prompt_id"),
                    ("previousPromptText", "previous_prompt_text"),
                    ("previousReplyHash", "previous_reply_hash"),
                ):
                    if item.get(key):
                        request[field] = item[key]
                if item.get("allow_unlabelled_lookup"):
                    request["allowUnlabelledLookup"] = True
        if request is None:
            if time.monotonic() >= anchor_deadline:
                with journal(wait_seconds=4) as db:
                    latest = read_task(db, task_id)
                    if latest is None:
                        return {"task_id": task_id, "status": "unknown_task"}
                    if latest["status"] in TERMINAL:
                        return expose(latest)
                    latest["stop_requested"] = True
                    if latest["status"] == "submission_unknown" and not latest.get("conversation_id"):
                        latest.update(
                            status="released",
                            code="stopped_before_binding",
                            detail="Gemini turn was cancelled before a conversation was bound.",
                        )
                        for key in ("phase", "stop_requested", *CONVERGENCE_TRACKING_KEYS):
                            latest.pop(key, None)
                    save(db, latest)
                    return expose(latest)
            time.sleep(0.05)

    with journal(wait_seconds=4) as db:
        current = read_task(db, task_id)
        if current is None:
            return {"task_id": task_id, "status": "unknown_task"}
        if current["status"] in TERMINAL:
            return expose(current)
        current["stop_requested"] = True
        save(db, current)

    with stop_priority(wait_seconds=20):
        result = invoke_with_foreground_recovery("stop", 20, cancelled=cancelled, **request)
    with journal(wait_seconds=4) as db:
        current = read_task(db, task_id)
        if current is None:
            return {"task_id": task_id, "status": "unknown_task"}
        if current["status"] in TERMINAL:
            return expose(current)
        observed = result.get("status")
        recheck = False
        if observed in TERMINAL:
            current.update(result)
            current.pop("stop_requested", None)
            for key in CONVERGENCE_TRACKING_KEYS:
                current.pop(key, None)
            save(db, current)
        elif observed == "stopped" or (observed == "running" and result.get("phase") == "idle_without_reply"):
            current.update(
                status="task_failed",
                code="gemini_turn_stopped",
                detail=result.get("detail") or "Gemini stopped responding before producing a reply.",
                window_title=result.get("window_title", current.get("window_title", "")),
            )
            current.pop("stop_requested", None)
            for key in ("phase", *CONVERGENCE_TRACKING_KEYS):
                current.pop(key, None)
            save(db, current)
        elif observed == "not_running":
            current.pop("stop_requested", None)
            save(db, current)
            recheck = True
        elif observed != "running":
            recheck = True
    if recheck:
        try:
            recovered = get_result(task_id, force_lookup=True, allow_scroll_reveal=True, cancelled=cancelled, budget=20)
        except (BridgeBusy, OSError, RuntimeError, sqlite3.Error, ValueError):
            recovered = None
        if recovered and recovered.get("status") in TERMINAL | {"timed_out"}:
            return recovered
        if not recovered or recovered.get("status") != "running" or recovered.get("phase") != "idle_without_reply":
            return recovered or expose(current)
        if not recovered.get("code"):
            with journal(wait_seconds=4) as db:
                latest = read_task(db, task_id)
                if latest is None:
                    return {"task_id": task_id, "status": "unknown_task"}
                if latest["status"] in TERMINAL:
                    return expose(latest)
                latest.update(
                    status="task_failed",
                    code="gemini_turn_stopped",
                    detail=recovered.get("detail") or "Gemini stopped responding before producing a reply.",
                )
                for key in ("phase", "stop_requested", *CONVERGENCE_TRACKING_KEYS):
                    latest.pop(key, None)
                save(db, latest)
                return expose(latest)
    return expose(current)


read_task = journal_store.read_task
acp_first_task = journal_store.acp_first_task
unconfirmed_bound_failure = journal_store.unconfirmed_bound_failure
newer_bound_turn = journal_store.newer_bound_turn


def populate_query_anchor(db, item, target, *, binding_id=None):
    """Populate prompt/anchor/recovery fields shared by live queries and daemon watch registration."""
    recovery_marker = item.get("native_recovery_marker")
    if not recovery_marker and "previous_reply_hash" in item:
        target["previousReplyHash"] = item["previous_reply_hash"]
    if recovery_marker:
        target["recoveryMarker"] = recovery_marker
    elif "previous_prompt_id" in item:
        target["previousPromptID"] = item["previous_prompt_id"]
        if item.get("prompt_text") is not None:
            target["message"] = item["prompt_text"]
    elif "previous_prompt_text" in item:
        target["previousPromptText"] = item["previous_prompt_text"]
        if item.get("prompt_text") is not None:
            target["message"] = item["prompt_text"]
    elif "prior_matches" in item:
        target["priorMatches"] = item["prior_matches"]
        if item.get("prompt_text") is not None:
            target["message"] = item["prompt_text"]
    elif item.get("prompt_text") and (item.get("binding_id") or binding_id):
        effective_binding = item.get("binding_id") or binding_id
        cached = item.get("cached_prior_matches")
        if cached is None and db is not None:
            cached = prompt_matches(binding(db, effective_binding)["messages"], item["prompt_text"])
        if cached == 0:
            target.update(message=item["prompt_text"], priorMatches=0, recoverUniquePrompt=True)
    if item.get("cached_prior_matches") == 0 and ("previousPromptID" in target or "previousPromptText" in target):
        target["recoverUniquePrompt"] = True
    return target


def get_result(task_id, *, force_lookup=False, allow_scroll_reveal=False, cancelled=None, long_poll_ms=0, budget=None,
               recheck_delivery=False, use_watch_snapshot=False, watch_version=0, pre_observed=None):
    with read_journal() as db:
        item = read_task(db, task_id)
        if item is None:
            return {"task_id": task_id, "status": "unknown_task"}
        if recheck_delivery:
            if not unconfirmed_bound_failure(item) or newer_bound_turn(db, item):
                return expose(item)
            force_lookup = True
        elif item["status"] in TERMINAL or item.get("native_recovery_until", 0) > time.time():
            return expose(item)
        original = item.copy()
        normalize_task_anchor(item)
        target = {}
        if item.get("conversation_id"):
            now = time.time()
            not_found_escalate = bool(item.get("turn_observed")) and item.get("not_found_checks", 0) >= 2
            if not_found_escalate:
                force_lookup = True
            should_reveal = allow_scroll_reveal or not_found_escalate or state_machine.should_trigger_scroll_reveal(item, now)
            target = {"conversationID": item["conversation_id"],
                      "allowUnlabelledLookup": force_lookup or should_reveal or now >= item.get("next_sidebar_lookup", 0)}
            if should_reveal:
                target["allowScrollReveal"] = True
            if target["allowUnlabelledLookup"] and item.get("binding_id"):
                title = db.execute("SELECT json_extract(item, '$.title') FROM conversation WHERE id=?",
                                   (item["binding_id"],)).fetchone()
                if title and title[0]:
                    target["conversationTitle"] = title[0]
        elif item.get("acp_session"):
            now = time.time()
            should_reveal = allow_scroll_reveal or state_machine.should_trigger_scroll_reveal(item, now)
            target = {"captureConversation": True}
            if should_reveal:
                target["allowScrollReveal"] = True
        recovery_marker = item.get("native_recovery_marker")
        populate_query_anchor(db, item, target)
        if target.get("priorMatches") == 0 and not item.get("turn_observed") and not target.get("recoverUniquePrompt"):
            target["requireTrailingPrompt"] = True
        if (item.get("conversation_id") and item.get("prompt_text") and not item.get("turn_observed")
                and not recovery_marker and (recheck_delivery or item["status"] == "submission_unknown"
                                            or "press" in (item.get("submission_timings_ms") or {}))):
            target["verifyDelivery"] = True
            if recheck_delivery and ("previousPromptText" in target or "previousPromptID" in target):
                target.pop("recoverUniquePrompt", None)
    query = dict(mode=item["mode"], marker=item["marker"], windowTitle=item.get("window_title"))
    budget = budget if budget is not None else (BOUND_READ_SECONDS if target else 60)
    extra = {"long_poll_ms": long_poll_ms} if long_poll_ms > 0 else {}
    if cancelled is not None:
        extra["cancelled"] = cancelled
    observed = (
        dict(pre_observed)
        if isinstance(pre_observed, dict)
        and pre_observed.get("status")
        and pre_observed.get("status") not in WATCH_REJECTED_STATUSES
        else None
    )
    snapshot_version = watch_version
    snap_chat_activity = {}
    if (observed is None and use_watch_snapshot and not force_lookup and not recheck_delivery
            and not target.get("verifyDelivery")
            and item.get("conversation_id") and daemon_socket_path().exists()):
        snap = daemon_watch_snapshot(
            item["conversation_id"],
            since_version=watch_version,
            long_poll_ms=min(long_poll_ms or 2000, 3000),
        )
        if isinstance(snap, dict):
            ver = int(snap.get("version") or 0)
            if ver > snapshot_version:
                snapshot_version = ver
            for k in ("chat_updated_at", "chat_silent_seconds", "chat_total_bytes", "chat_assistant_turns"):
                if snap.get(k) is not None:
                    snap_chat_activity[f"_{k}"] = snap[k]
            payload = snap.get("payload")
            if (snap.get("status") == "ready"
                    and isinstance(payload, dict)
                    and payload.get("status")
                    and payload.get("status") not in WATCH_REJECTED_STATUSES):
                observed = dict(payload)
            elif (snap.get("status") == "unchanged"
                  and snap.get("sidebar_status") in {"running", "generating"}
                  and item.get("turn_observed")):
                chat_silent = snap.get("chat_silent_seconds")
                if not (isinstance(chat_silent, (int, float)) and float(chat_silent) >= float(SILENT_RUNNING_STALL_SECONDS)):
                    exposed = expose(item)
                    exposed["_watch_version"] = snapshot_version
                    if snap_chat_activity:
                        exposed.update(snap_chat_activity)
                    return exposed
                force_lookup = True
    if observed is None:
        if force_lookup:
            target["bypassSidebarCache"] = True
        observed = invoke("query", budget, **query, **target, **extra)
    observed_launch = observed.pop("observed_launch", None)
    recovery_tail = observed.pop("recovery_tail", None)
    can_recover = (recovery_tail and observed.get("code") == NATIVE_TURN_ERROR
                   and item.get("mode") == "task" and item.get("binding_id")
                   and (cancelled is None or not cancelled.is_set()))
    cs_activity = {}
    need_chat_activity = (
        observed.get("phase") == "idle_without_reply"
        or (observed.get("status") == "conversation_not_found" and item.get("turn_observed"))
    )
    if need_chat_activity and item.get("conversation_id"):
        cs_activity = _chatstore_activity_for_conversation(
            item["conversation_id"],
            submitted_at=float(item.get("submitted_at") or 0.0),
        )
    if need_chat_activity and observed.get("chat_silent_seconds") is None:
        chat_silent = snap_chat_activity.get("_chat_silent_seconds")
        if chat_silent is None and item.get("conversation_id") and daemon_socket_path().exists():
            try:
                probe_snap = daemon_watch_snapshot(item["conversation_id"], since_version=0, long_poll_ms=0)
                if isinstance(probe_snap, dict) and probe_snap.get("chat_silent_seconds") is not None:
                    chat_silent = probe_snap.get("chat_silent_seconds")
            except Exception:
                chat_silent = None
        if chat_silent is None and isinstance(cs_activity.get("chat_silent_seconds"), (int, float)):
            chat_silent = cs_activity["chat_silent_seconds"]
        if isinstance(chat_silent, (int, float)):
            observed["chat_silent_seconds"] = float(chat_silent)
    if (
        observed.get("status") == "conversation_not_found"
        and item.get("turn_observed")
        and item.get("binding_id")
        and not recheck_delivery
    ):
        now_check = time.time()
        not_found_since = float(item.get("not_found_since") or now_check)
        near_terminal = (
            item.get("not_found_checks", 0) + 1 >= CONVERSATION_NOT_FOUND_MAX_CHECKS
            and (now_check - not_found_since) >= CONVERSATION_NOT_FOUND_SECONDS
        )
        has_new_assistant = bool(cs_activity.get("has_new_assistant_turn"))
        if has_new_assistant or near_terminal:
            recovered_reply = _try_recover_observed_turn_via_sync(
                item,
                has_new_assistant_turn=has_new_assistant,
            )
            if recovered_reply:
                window_title = observed.get("window_title")
                observed = {
                    "status": "completed",
                    "reply": recovered_reply,
                    "turn_observed": True,
                    "recovered_via_sync": True,
                }
                if window_title:
                    observed["window_title"] = window_title
    with journal(wait_seconds=4) as db:
        current = read_task(db, task_id)
        if recheck_delivery:
            if (current != original or newer_bound_turn(db, item) or not observed.get("turn_observed")
                    or observed.get("status") != "completed" or not observed.get("reply")
                    or transient_status_reply(observed["reply"])):
                return expose(current)
            return record_observation(db, item, target, observed)
        if observed.get("recovered_via_sync") and newer_bound_turn(db, item):
            return expose(current)
        if current != original:
            if (not target.get("recoveryMarker") or current.get("native_recovery_marker") != target["recoveryMarker"]
                    or current["status"] in TERMINAL
                    or not (recovery_tail or observed.get("stream_sample") or observed["status"] == "completed")):
                return expose(current)
            item = current
        item.pop("recovery_tail", None)
        if can_recover:
            observed.update(status="attention_required", phase="native_recovery_waiting")
        result = record_observation(db, item, target, observed)
        if (result["status"] == "conversation_not_found" and not item.get("recovery_attempted")
                and not item.get("native_failure_observed")
                and item.get("submission_launch") is not None
                and observed_launch is not None and observed_launch != item["submission_launch"]):
            result["gemini_reopened"] = True
    if can_recover and result["status"] == "attention_required":
        return continue_native_turn(item, recovery_tail, cancelled=cancelled)
    if use_watch_snapshot and snapshot_version > 0 and isinstance(result, dict):
        result["_watch_version"] = snapshot_version
    if snap_chat_activity and isinstance(result, dict):
        result.update(snap_chat_activity)
    return result


def _has_live_blocking_running_task(db, task_id, now):
    """Return True if another non-expired running task is genuinely active and should block app-restart recovery."""
    rows = db.execute(
        "SELECT id, json_extract(item, '$.conversation_id') FROM task "
        "WHERE id != ? AND json_extract(item, '$.expires_at') > ? "
        "AND json_extract(item, '$.status') = 'running' "
        "AND (coalesce(json_extract(item, '$.updated_at'), json_extract(item, '$.submitted_at'), 0) = 0 "
        "OR coalesce(json_extract(item, '$.updated_at'), json_extract(item, '$.submitted_at'), 0) > ?)",
        (task_id, now, now - 900),
    ).fetchall()
    if not rows:
        return False
    sb_statuses = None
    sb_silent = {}
    if daemon_socket_path().exists():
        try:
            sb = invoke_daemon("sidebar-status", 2)
        except Exception:
            sb = None
        if (
            isinstance(sb, dict)
            and sb.get("status") == "ready"
            and sb.get("window_found")
            and 0.0 <= float(sb.get("age_s") if sb.get("age_s") is not None else -1.0) < 15.0
        ):
            sb_statuses = {}
            for entry in sb.get("entries") or ():
                if not isinstance(entry, dict):
                    continue
                raw_id = str(entry.get("id") or "")
                st = str(entry.get("status") or "")
                silent = entry.get("chat_silent_seconds")
                if raw_id:
                    canon_id = raw_id.split("sidebar.conversation.", 1)[-1]
                    sb_statuses[raw_id] = st
                    sb_statuses[canon_id] = st
                    if isinstance(silent, (int, float)):
                        sb_silent[raw_id] = float(silent)
                        sb_silent[canon_id] = float(silent)
    if sb_statuses is None:
        return True
    active_sidebar = {"running", "generating", "attention"}
    for _other_id, conv_id in rows:
        if not isinstance(conv_id, str) or not conv_id:
            return True
        canon = conv_id.split("sidebar.conversation.", 1)[-1]
        sb_st = sb_statuses.get(conv_id) or sb_statuses.get(canon)
        silent_s = sb_silent.get(conv_id)
        if silent_s is None:
            silent_s = sb_silent.get(canon)
        # Exempt tasks whose ChatStore has been silent past the stall threshold even if sidebar still shows running.
        if silent_s is not None and silent_s >= float(SILENT_RUNNING_STALL_SECONDS):
            continue
        # Conservative fallback: only exempt a task when it is explicitly visible in sidebar and non-active.
        if sb_st is None or sb_st in active_sidebar:
            return True
    return False


def continue_native_turn(observed, recovery_tail, *, cancelled):
    task_id = observed["task_id"]
    if time.time() < observed.get("native_recovery_next", 0) or submission_pending() or network_interrupted():
        return expose(observed)
    try:
        with submission_priority(cancelled, wait_seconds=0):
            with journal(wait_seconds=4) as db:
                item = read_task(db, task_id)
                if item != observed:
                    return expose(item)
                if db.execute(
                    "SELECT 1 FROM task WHERE rowid > (SELECT rowid FROM task WHERE id=?) "
                    "AND json_extract(item, '$.conversation_id')=? "
                    "AND json_extract(item, '$.status') NOT IN ('not_submitted', 'released') LIMIT 1",
                    (task_id, item["conversation_id"]),
                ).fetchone():
                    return expose(item)
                attempt = item.get("native_recovery_attempts", 0)
                restart_base = item.get("native_recovery_restart_base", attempt)
                recovery_attempts = attempt - restart_base
                if recovery_attempts >= NATIVE_RECOVERY_LIMIT:
                    item.update(status="task_failed", code="native_recovery_exhausted", phase="native_recovery_exhausted",
                                detail=f"Gemini still shows an error after {recovery_attempts} recovery attempts.")
                    save(db, item)
                    return expose(item)
                restart_native_recovery = os.environ.get("GEMINI_BRIDGE_ALLOW_APP_RESTART") == "1"
                now = time.time()
                if restart_native_recovery and _has_live_blocking_running_task(db, task_id, now):
                    starved_since = item.setdefault("native_recovery_starved_since", now)
                    if now - starved_since >= NATIVE_RECOVERY_STARVATION_SECONDS:
                        item.pop("native_recovery_starved_since", None)
                        item.update(
                            status="task_failed",
                            code="native_recovery_starved",
                            phase="native_recovery_exhausted",
                            detail="Gemini native recovery waited too long behind another active task.",
                        )
                    save(db, item)
                    return expose(item)
                item.pop("native_recovery_starved_since", None)
                previous_marker = item.get("native_recovery_marker")
                attempt += 1
                marker = f"{item['marker'][:-1]} recovery {attempt}]"
                title = binding(db, item["binding_id"])["title"]
                recovery_message = marker + "\n继续"
                if item.get("prompt_text") or item.get("acp_first_prompt"):
                    instructions = (
                        "\nContinue the original request below. Check previous work before repeating completed actions.\n\n"
                    )
                    original_prompt = recovery_prompt(item)
                    if len(marker) + len(instructions) + len(original_prompt) <= MAX_MESSAGE_CHARS:
                        recovery_message = marker + instructions + original_prompt
                    else:
                        budget = MAX_MESSAGE_CHARS - len(marker) - len(instructions) - 32
                        if budget > 200:
                            recovery_message = marker + instructions + original_prompt[:budget] + "\n...[truncated]"
                options = {}
                if model := item.get("model") or item.get("selected_model"):
                    options["model"] = model
                    if item.get("effort"):
                        options["effort"] = item["effort"]
                    elif model_label := model_selector_label(db, item["mode"], model):
                        options["modelSelectorLabel"] = model_label
                item.update(native_recovery_attempts=attempt, native_recovery_restart_base=restart_base,
                            native_recovery_marker=marker,
                            native_recovery_until=time.time() + NATIVE_RECOVERY_SECONDS + 3,
                            status="running", phase="native_recovery_sending")
                for key in ("native_stream_sample", "native_stream_observed", "detail"):
                    item.pop(key, None)
                save(db, item)
                pin_conversation(item)
            result = invoke_with_foreground_recovery(
                "submit", NATIVE_RECOVERY_SECONDS, cancelled=cancelled,
                mode="task", conversationID=item["conversation_id"], conversationTitle=title,
                message=recovery_message, files=[], marker=marker, recoveryAfter=recovery_tail,
                restartNativeRecovery=restart_native_recovery, **options,
            )
            with journal(wait_seconds=4) as db:
                current = read_task(db, task_id)
                if current.get("native_recovery_marker") != marker or current["status"] in TERMINAL:
                    return expose(current)
                current.pop("native_recovery_until", None)
                current["native_recovery_next"] = time.time() + 5
                if result.get("may_have_submitted") is False:
                    if result.get("status") not in {"recovery_restart_failed", "launch_failed", "window_unavailable"}:
                        current["native_recovery_attempts"] = attempt - 1
                    if previous_marker:
                        current["native_recovery_marker"] = previous_marker
                    else:
                        current.pop("native_recovery_marker", None)
                    current.update(status="attention_required", phase="native_recovery_waiting",
                                   detail=result.get("detail") or "Gemini did not submit the recovery message.")
                else:
                    current.update(status="running", phase="native_recovery_waiting")
                save(db, current)
                return expose(current)
    except BridgeBusy:
        return expose(observed)


def answer_task_input(task_id, question, options, choice, *, cancelled):
    choices = list(choice) if isinstance(choice, (list, tuple)) else ([choice] if choice is not None else [])
    if not choices:
        return {"status": "task_input_changed"}
    with read_journal() as db:
        item = read_task(db, task_id)
        is_skip = len(choices) == 1 and choices[0] == "__skip__"
        can_skip = bool(item and item.get("input_can_skip"))
        multi_select = bool(item and item.get("input_multi_select"))
        text_mode = bool(item and item.get("input_text_mode") and not options)
        allows_custom = bool(item and item.get("input_allows_custom_text"))
        valid_choice = (
            (is_skip and can_skip)
            or (text_mode and len(choices) == 1 and isinstance(choices[0], str) and bool(choices[0].strip()))
            or (allows_custom and len(choices) == 1 and isinstance(choices[0], str) and bool(choices[0].strip()))
            or (
                not text_mode
                and (multi_select or len(choices) == 1)
                and all(entry in options for entry in choices)
            )
        )
        if (not item or item.get("status") != "attention_required"
                or item.get("phase") != "user_input_required" or not item.get("conversation_id")
                or item.get("input_question") != question or item.get("input_options") != list(options)
                or not valid_choice
                or time.time() >= item["expires_at"]):
            return {"status": "task_input_changed"}
    extra = {"inputChoices": choices} if (multi_select or len(choices) > 1) else {}
    return invoke("answer-input", 40, cancelled=cancelled, mode=item["mode"],
                  conversationID=item["conversation_id"], inputQuestion=question,
                  inputOptions=list(options), inputChoice=choices[0], **extra)


def recover_bound_turn(task_id, binding_id, owns_turn, *, cancelled=None, retry_blocked=False):
    if cancelled is not None and cancelled.is_set():
        return {"status": "submission_cancelled"}
    with submission_priority(cancelled):
        if not owns_turn():
            raise ValueError("T3 Code no longer has this Gemini turn active.")
        with journal(wait_seconds=4) as db:
            item = read_task(db, task_id)
            if not item or item.get("binding_id") != binding_id:
                raise ValueError("The T3 Code turn does not belong to this Gemini task.")
            normalize_task_anchor(item)
            can_retry = not item.get("recovery_attempted") or (retry_blocked and item.get("recovery_retry_safe"))
            if item["status"] != "conversation_not_found" or not can_retry or item.get("native_failure_observed"):
                return expose(item)
            native = binding(db, binding_id)
            if native["conversation_id"] != item.get("conversation_id"):
                raise ValueError("The Gemini binding changed before recovery.")
            if db.execute(
                "SELECT 1 FROM task WHERE json_extract(item, '$.binding_id')=? "
                "AND rowid > (SELECT rowid FROM task WHERE id=?) "
                "AND json_extract(item, '$.status') NOT IN ('not_submitted', 'released')",
                (binding_id, task_id),
            ).fetchone():
                raise ValueError("There is a newer turn in the same Gemini task.")
            anchors = {
                field: item[key] for field, key in (
                    ("previousPromptID", "previous_prompt_id"), ("previousPromptText", "previous_prompt_text"),
                ) if item.get(key)
            }
            if not anchors or not item.get("prompt_text"):
                raise ValueError("Bridge could not verify the previous Gemini turn for recovery.")
            files = item.get("files", [])
            if any(not Path(path).is_file() for path in files):
                raise ValueError("An attachment from the interrupted T3 turn is no longer available.")
            native_images, _ = split_bridge_and_native_files(files)
            if item.get('image_route') == 'terminal':
                if not image_routing.folder(SUPPORT, item['image_batch']).is_dir():
                    raise ValueError('The original Terminal image batch is no longer available.')
                native_images = []
            request = {
                "mode": item["mode"], "conversationID": item["conversation_id"], "message": recovery_prompt(item),
                "conversationTitle": native["title"],
                "marker": item["marker"], "files": native_images, "recoverStalledTurn": True, **anchors,
            }
            if item.get("model"):
                request["model"] = item["model"]
                label = model_selector_label(db, item["mode"], item["model"])
                if label and not item.get("effort"):
                    request["modelSelectorLabel"] = label
            if item.get("effort"):
                request["effort"] = item["effort"]
            item["recovery_attempted"] = True
            item.pop("recovery_retry_safe", None)
            save(db, item)
        result = invoke_with_foreground_recovery("submit", 240, cancelled=cancelled, **request)
        submitted = result.pop("may_have_submitted", None)
        safe = result.pop("retry_safe", False)
        with journal(wait_seconds=4) as db:
            current = read_task(db, task_id)
            if current["status"] in TERMINAL:
                return expose(current)
            if submitted is False:
                current["recovery_retry_safe"] = safe
                save(db, current)
                return {"status": "recovery_blocked", "detail": result.get("detail"), "code": result["status"]}
            if current["prompt_text"] != request["message"]:
                current["prompt_text"] = request["message"]
                current["cached_prior_matches"] = prompt_matches(native["messages"], request["message"])
                current["files_via_bridge"] = True
            for key in ("phase", "code", "detail", "next_sidebar_lookup", "input_question", "input_options",
                        "input_multi_select", "input_text_mode", "input_can_skip", "input_allows_custom_text"):
                current.pop(key, None)
            if any(key in result for key in ("prior_matches", "previous_prompt_id", "previous_prompt_text")):
                for key in ("prior_matches", "previous_prompt_id", "previous_prompt_text", "previous_reply_hash"):
                    current.pop(key, None)
            if submitted is True:
                result.update(code=result["status"], status="submission_unknown")
            current.update(result)
            save(db, current)
            return expose(current)


def record_observation(db, item, target, observed):
    now = time.time()
    observed.pop("may_have_submitted", None)
    if target.get("verifyDelivery") and not observed.get("turn_observed"):
        item["status"] = "submission_unknown"
        if observed.get("status") in OBSERVED - {"conversation_not_found"}:
            observed = {"status": "sidebar_waiting", "phase": "verifying_delivery"}
    if observed.get("turn_observed") or observed.get("status") in TERMINAL:
        item.pop("delivery_check_started", None)
    if observed.get("status") == "completed" and transient_status_reply(observed.get("reply", "")):
        observed = state_machine.evaluate_transient_reply(item, observed, now)
    elif observed.get("status") != "sidebar_waiting":
        for key in ("transient_reply_since", "transient_reply_count", "transient_reply_text"):
            item.pop(key, None)
    sample = observed.pop("stream_sample", None)
    if sample and item.get("native_recovery_marker") == target.get("recoveryMarker") and target.get("recoveryMarker"):
        previous = item.get("native_stream_sample")
        if previous and previous["prefix"] == sample["prefix"] and previous["chars"] < sample["chars"]:
            item["native_stream_observed"] = True
        item["native_stream_sample"] = sample
    if item.get("native_stream_observed") and observed.get("phase") == "recovery_waiting":
        observed["phase"] = "native_recovery_streaming"
    raw_status = observed.get("status")
    status = raw_status
    if status == "sidebar_waiting":
        status = "running"
        observed["status"] = item["status"] if item["status"] == "submission_unknown" else status
    if target.get("allowUnlabelledLookup") and status in OBSERVED:
        item["next_sidebar_lookup"] = now + SIDEBAR_FALLBACK_SECONDS
    expired = now >= item["expires_at"]
    if status not in OBSERVED:
        if expired and status not in {"submission_pending", "confirmation_pending"}:
            item.pop("phase", None)
            item.update(
                status="timed_out",
                code=status,
                detail=observed.get("detail") or "The task exceeded its polling deadline. It may still be running. You can keep querying the same task ID.",
            )
            save(db, item)
            return expose(item)
        # Report transient helper/UI diagnostic errors without overwriting the persisted task state.
        response = expose(item)
        response.pop("detail", None)
        response["code"] = status
        if observed.get("phase") == "read_yielded":
            response["phase"] = "read_yielded"
        if "detail" in observed:
            response["detail"] = observed["detail"]
        return response
    if observed.get("phase") in {"sidebar_attention", "waiting_for_input"} and item.get("phase") == "user_input_required":
        observed.update(
            status="attention_required",
            phase="user_input_required",
            input_options=item.get("input_options", []),
        )
        if item.get("input_question"):
            observed["input_question"] = item["input_question"]
        if item.get("input_multi_select"):
            observed["input_multi_select"] = True
        if item.get("input_text_mode"):
            observed["input_text_mode"] = True
        if item.get("input_can_skip"):
            observed["input_can_skip"] = True
        if item.get("input_allows_custom_text"):
            observed["input_allows_custom_text"] = True
    item.pop("input_question", None)
    item.pop("input_options", None)
    item.pop("input_multi_select", None)
    item.pop("input_text_mode", None)
    item.pop("input_can_skip", None)
    item.pop("input_allows_custom_text", None)
    item.pop("detail", None)
    item.pop("phase", None)
    item.pop("code", None)
    focus_contested = False
    if item["status"] == "submission_unknown" and status == "conversation_not_found" and not item.get("conversation_id"):
        focus_contested = bool(db.execute(
            "SELECT 1 FROM task WHERE id != ? AND json_extract(item, '$.expires_at') > ? "
            "AND json_extract(item, '$.status') IN ('running', 'submission_unknown') LIMIT 1",
            (item["task_id"], now),
        ).fetchone())
    observed = state_machine.apply_convergence(
        item, target, observed, raw_status=raw_status, status=status, now=now,
        focus_contested=focus_contested,
    )
    if target.get("verifyDelivery") and observed["status"] == "submission_unknown":
        observed.pop("detail", None)
        if observed.get("phase") not in {"sidebar_not_visible", "awaiting_sidebar_status"}:
            observed["phase"] = "verifying_delivery"
    if target.get("verifyDelivery") and observed.get("code") == "submission_unconfirmed":
        observed["detail"] = (f"Bridge could not confirm delivery. Use /sync {item['task_id']} to check the "
                              "original conversation before retrying. Nothing was resent.")
    if expired and observed["status"] not in TERMINAL:
        observed.update(code=observed["status"], status="timed_out")
        observed.setdefault("detail", "The task exceeded its polling deadline. It may still be running. You can keep querying the same task ID.")
    if observed.get("status") in TERMINAL:
        state_machine.clear_convergence_keys(item, include_stop=True)
    item.update(observed)
    save(db, item)
    return expose(item)


def call(name, args, *, handoff_items=(), cancelled=None, acp_session=None, long_poll_ms=0, queue_bound=False):
    tool = next((entry for entry in TOOLS if entry["name"] == name), None)
    if not tool:
        raise ValueError("Unknown tool")
    if args is None:
        args = {}
    validate(tool, args)
    if name == "gemini_health":
        result = invoke("health", 5)
        result.pop("may_have_submitted", None)
        return result
    if name.startswith("gemini_submit_"):
        if queue_bound and args.get("binding_id"):
            return submit_to_window(name.removeprefix("gemini_submit_"), args, handoff_items, cancelled, acp_session)
        return submit(name.removeprefix("gemini_submit_"), args, handoff_items, cancelled, acp_session)
    if name == "gemini_get_result":
        return get_result(args["task_id"], cancelled=cancelled, long_poll_ms=long_poll_ms)
    if name == "gemini_bind_conversation":
        return bind_conversation()
    if name == "gemini_read_conversation":
        return read_conversation(args["binding_id"], wait_seconds=4)
    if name == "gemini_get_conversation_status":
        if _STATUS_PROVIDER is None:
            return {"status": "t3_unavailable", "detail": "Status provider not registered."}
        try:
            return _STATUS_PROVIDER(args["binding_id"])
        except subprocess.SubprocessError as error:
            return {"status": "t3_unavailable", "detail": str(error)}
    if name == "gemini_list_shared_folders":
        folders = []
        with read_journal() as db:
            if db is not None:
                try:
                    rows = db.execute("SELECT path, name FROM shared_folder ORDER BY name, path").fetchall()
                    folders = [{"path": row[0], "name": row[1]} for row in rows]
                except sqlite3.Error:
                    folders = []
        return {"status": "ready", "folders": folders}
    if name == "gemini_discover_tasks":
        result = invoke("discover", 60, mode="task", limit=args.get("limit", 8))
        result.pop("may_have_submitted", None)
        if result["status"] == "ready":
            with journal(wait_seconds=4) as db:
                tasks = [remember_conversation(db, snapshot) for snapshot in result["tasks"]]
            result = {**result, "tasks": [
                {key: task[key] for key in ("binding_id", "status", "title", "unreadable_rows")}
                for task in tasks if "binding_id" in task
            ]}
        return result
    if name == "gemini_list_models":
        return refresh_model_catalog(args["mode"])
    if name == "gemini_get_weekly_quota":
        with journal(wait_seconds=4) as db:
            active = db.execute("SELECT id FROM task WHERE active=1").fetchone()
        if active:
            return {"status": "busy", "active_task_id": active[0], "detail": "Query the active task first."}
        result = invoke_with_foreground_recovery("quota", 28, mode=args.get("mode"))
        result.pop("may_have_submitted", None)
        return result
    with journal(wait_seconds=4) as db:
        task_id = args["task_id"]
        item = read_task(db, task_id)
        if item is None:
            return {"task_id": task_id, "status": "unknown_task"}
        if submission_pending():
            raise BridgeBusy("A Gemini submission is in progress. Retry releasing this task shortly.")
        if not args["confirmed"] or item["status"] not in {
            "timed_out", "submission_unknown", "conversation_not_found", "result_unavailable", "attention_required"
        }:
            raise ValueError("Release requires user confirmation and an uncertain or timed-out task")
        item.update(status="released", detail="Tracking released at the user's request.")
        save(db, item)
        return expose(item)


def send(response):
    print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--run-helper":
        folder = Path(sys.argv[2])
        if folder.parent != SUPPORT or not folder.name.startswith("call-") or folder.is_symlink():
            sys.exit("Invalid helper request directory")
        run_helper(folder, Path(sys.argv[3]))
    else:
        sys.exit("Legacy local MCP stdio mode has been retired; use ACP (acp.py / acp_pool.py) or Cloud MCP.")
