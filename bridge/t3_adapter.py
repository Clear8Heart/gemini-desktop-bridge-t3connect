"""T3 Code local SQLite projection, CLI fallback, and thread context adapter."""

from __future__ import annotations

import contextlib
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time

DEFAULT_T3_CLI = Path.home() / ".local/bin/t3"
THREAD_PREFIX = "thread:provider:acpRegistry:provider-instance:gemini-desktop-bridge:native-thread:"
BINDING_ID = re.compile(r"gemini-[a-f0-9]{24}")
HANDOFF_DIFF_BYTES = 128 * 1024

_RESOLVE_CACHE_LOCK = threading.Lock()
_RESOLVE_CACHE: dict[tuple, tuple[float, str | None, bool]] = {}
_RESOLVE_HIT_TTL_SECONDS = 300.0
_RESOLVE_MISS_TTL_SECONDS = 60.0
_RESOLVE_CACHE_MAX_ENTRIES = 512


def reset_resolve_cache():
    with _RESOLVE_CACHE_LOCK:
        _RESOLVE_CACHE.clear()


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
                "SELECT title FROM orchestration_v2_projection_threads WHERE thread_id=? AND deleted_at IS NULL",
                (thread,),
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


def linked_t3_thread_history(arguments, *, t3_cli=DEFAULT_T3_CLI):
    origin = arguments["environmentId"]
    thread = arguments["threadId"]
    if not all(os.environ.get(name) for name in ("T3_ACP_MCP_ENDPOINT", "T3_ACP_MCP_AUTHORIZATION")):
        raise ValueError(
            f"T3 Code thread {thread} belongs to {origin}. "
            "The originating ACP session has no T3 Code MCP connection for linked environments."
        )
    command = os.environ.get("T3CODE_CLI_PATH") or t3_cli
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


def t3_active_task(thread, *, restart_only=False, remote=False, userdata=None, read_journal_fn=None, read_task_fn=None):
    if remote or userdata is None or read_journal_fn is None or read_task_fn is None:
        return None
    database = userdata / "statev2.sqlite"
    unresolved = "Bridge could not verify the interrupted Gemini submission. Check the original task or recover it with /sync."
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            row = db.execute(
                "SELECT run_id, json_extract(payload_json, '$.restartContinuationOfRunId') "
                "FROM orchestration_v2_projection_runs WHERE thread_id=? AND provider_instance_id='gemini-desktop-bridge' "
                "AND status IN ('starting', 'running', 'waiting') ORDER BY ordinal DESC LIMIT 1",
                (thread,),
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
                with read_journal_fn() as journal:
                    recorded = {task_id for task_id in ids if read_task_fn(journal, task_id) is not None}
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


def has_intervening_other_provider_run(userdata, thread_id):
    """Return True if a non-Gemini provider ran in `thread_id` more recently than the last completed Gemini run."""
    if userdata is None or not thread_id or thread_id.startswith(THREAD_PREFIX):
        return False
    database = userdata / "statev2.sqlite"
    if not database.is_file():
        return False
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            rows = db.execute(
                "SELECT provider_instance_id, status FROM orchestration_v2_projection_runs "
                "WHERE thread_id=? ORDER BY ordinal DESC LIMIT 20",
                (thread_id,),
            ).fetchall()
    except (OSError, sqlite3.Error):
        return False
    if not rows:
        return False
    idx = 0
    while idx < len(rows) and rows[idx][0] == "gemini-desktop-bridge" and rows[idx][1] in ("starting", "running", "waiting"):
        idx += 1
    if idx >= len(rows):
        return False
    return rows[idx][0] != "gemini-desktop-bridge"


def resolve_t3_thread_id(
    session,
    *,
    persist=True,
    userdata=None,
    collect_candidates_fn=None,
    remember_fn=None,
):
    """Resolve the real T3 Code thread ID (legacy prefixed or modern UUID) for a binding."""
    if not session or not BINDING_ID.fullmatch(session):
        return None
    stored_thread, candidates, prefixes, task_ids = collect_candidates_fn(session)
    legacy_thread = THREAD_PREFIX + session
    database = userdata / "statev2.sqlite" if userdata is not None else None
    if database is not None and database.is_file():
        db_key = str(database.resolve())
        cache_key = (
            db_key,
            session,
            stored_thread,
            tuple(candidates or ()),
            tuple(prefixes or ()),
            tuple((task_ids or ())[:8]),
        )
        now = time.monotonic()
        with _RESOLVE_CACHE_LOCK:
            cached = _RESOLVE_CACHE.get(cache_key)
            if cached is not None:
                cached_at, cached_tid, is_hit = cached
                ttl = _RESOLVE_HIT_TTL_SECONDS if is_hit else _RESOLVE_MISS_TTL_SECONDS
                if (now - cached_at) < ttl:
                    if is_hit and cached_tid:
                        if persist and stored_thread != cached_tid and remember_fn is not None:
                            remember_fn(session, cached_tid)
                        return cached_tid
                    return stored_thread or legacy_thread
        try:
            with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
                live_gemini_threads = [
                    r[0]
                    for r in db.execute(
                        "SELECT thread_id FROM orchestration_v2_projection_threads "
                        "WHERE deleted_at IS NULL AND provider_instance_id='gemini-desktop-bridge'"
                    ).fetchall()
                ]
                live_gemini_set = set(live_gemini_threads)
                for candidate_tid in (stored_thread, legacy_thread):
                    if candidate_tid and candidate_tid in live_gemini_set:
                        with _RESOLVE_CACHE_LOCK:
                            if len(_RESOLVE_CACHE) >= _RESOLVE_CACHE_MAX_ENTRIES:
                                _RESOLVE_CACHE.clear()
                            _RESOLVE_CACHE[cache_key] = (now, candidate_tid, True)
                        if persist and stored_thread != candidate_tid and remember_fn is not None:
                            remember_fn(session, candidate_tid)
                        return candidate_tid

                row = None
                if live_gemini_threads:
                    # Scope fallback lookups to live gemini-desktop-bridge threads so SQLite uses
                    # thread_id indexes instead of full-scanning 1GB+ turn_items / run_attempts.
                    chunk_size = 400
                    if candidates:
                        placeholders = ",".join("?" for _ in candidates)
                        for i in range(0, len(live_gemini_threads), chunk_size):
                            chunk = live_gemini_threads[i:i + chunk_size]
                            t_ph = ",".join("?" for _ in chunk)
                            hit = db.execute(
                                f"SELECT thread_id, rowid FROM orchestration_v2_projection_run_attempts "
                                f"WHERE thread_id IN ({t_ph}) AND provider='gemini-desktop-bridge' "
                                f"AND json_extract(payload_json, '$.nativeThreadId') IN ({placeholders}) "
                                f"ORDER BY rowid DESC LIMIT 1",
                                (*chunk, *candidates),
                            ).fetchone()
                            if hit and (row is None or hit[1] > row[1]):
                                row = hit
                    if not row and prefixes:
                        like_clause = " OR ".join("json_extract(payload_json, '$.nativeThreadId') LIKE ?" for _ in prefixes)
                        for i in range(0, len(live_gemini_threads), chunk_size):
                            chunk = live_gemini_threads[i:i + chunk_size]
                            t_ph = ",".join("?" for _ in chunk)
                            hit = db.execute(
                                f"SELECT thread_id, rowid FROM orchestration_v2_projection_run_attempts "
                                f"WHERE thread_id IN ({t_ph}) AND provider='gemini-desktop-bridge' "
                                f"AND ({like_clause}) ORDER BY rowid DESC LIMIT 1",
                                (*chunk, *prefixes),
                            ).fetchone()
                            if hit and (row is None or hit[1] > row[1]):
                                row = hit
                    if not row and task_ids:
                        t_ids = task_ids[:8]
                        t_placeholders = ",".join("?" for _ in t_ids)
                        for i in range(0, len(live_gemini_threads), chunk_size):
                            chunk = live_gemini_threads[i:i + chunk_size]
                            th_ph = ",".join("?" for _ in chunk)
                            hit = db.execute(
                                f"SELECT thread_id, rowid FROM orchestration_v2_projection_turn_items "
                                f"WHERE thread_id IN ({th_ph}) AND type='dynamic_tool' "
                                f"AND json_extract(payload_json, '$.nativeItemRef.nativeId') IN ({t_placeholders}) "
                                f"ORDER BY rowid DESC LIMIT 1",
                                (*chunk, *t_ids),
                            ).fetchone()
                            if hit and (row is None or hit[1] > row[1]):
                                row = hit
                if row:
                    resolved_tid = row[0]
                    with _RESOLVE_CACHE_LOCK:
                        if len(_RESOLVE_CACHE) >= _RESOLVE_CACHE_MAX_ENTRIES:
                            _RESOLVE_CACHE.clear()
                        _RESOLVE_CACHE[cache_key] = (now, resolved_tid, True)
                    if persist and stored_thread != resolved_tid and remember_fn is not None:
                        remember_fn(session, resolved_tid)
                    return resolved_tid
                with _RESOLVE_CACHE_LOCK:
                    if len(_RESOLVE_CACHE) >= _RESOLVE_CACHE_MAX_ENTRIES:
                        _RESOLVE_CACHE.clear()
                    _RESOLVE_CACHE[cache_key] = (now, None, False)
        except (OSError, sqlite3.Error):
            pass
    return stored_thread or legacy_thread


def detect_t3_divergence(binding, stored, *, userdata=None, resolve_thread_fn=None):
    """Check whether T3 Code rolled back at least one completed turn ahead of its latest completed run."""
    if not binding or userdata is None or resolve_thread_fn is None:
        return False, ""
    database = userdata / "statev2.sqlite"
    if not database.is_file():
        return False, ""
    thread = resolve_thread_fn(binding, persist=False)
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


def reconcile_synced_uuids_with_t3(binding, stored, *, userdata=None, resolve_thread_fn=None, thread_id=None):
    """Prune synced_uuids entries that T3 Code rolled back or never persisted as assistant messages."""
    synced = stored.get("synced_uuids") if isinstance(stored, dict) else None
    if not binding or not isinstance(synced, dict) or not synced or userdata is None:
        return []
    database = Path(userdata) / "statev2.sqlite"
    if not database.is_file():
        return []
    thread = thread_id or (resolve_thread_fn(binding, persist=False) if resolve_thread_fn is not None else None)
    if not thread:
        return []
    pruned = []
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            comp_row = db.execute(
                "SELECT MAX(CASE WHEN status='completed' THEN ordinal ELSE 0 END) "
                "FROM orchestration_v2_projection_runs "
                "WHERE thread_id=? AND provider_instance_id='gemini-desktop-bridge'",
                (thread,),
            ).fetchone()
            max_completed_ord = int((comp_row[0] if comp_row else 0) or 0)
            reconciled_ord = int(stored.get("reconciled_rolled_back_ordinal") or 0)
            rb_row = db.execute(
                "SELECT COUNT(DISTINCT r.run_id), MAX(r.ordinal) "
                "FROM orchestration_v2_projection_runs r "
                "JOIN orchestration_v2_projection_run_attempts a ON a.run_id = r.run_id "
                "WHERE r.thread_id=? AND r.provider_instance_id='gemini-desktop-bridge' "
                "AND r.status='rolled_back' AND a.status='completed' AND r.ordinal > ? AND r.ordinal > ?",
                (thread, max_completed_ord, reconciled_ord),
            ).fetchone()
            rolled_completed = int((rb_row[0] if rb_row else 0) or 0)
            max_rb_ord = int((rb_row[1] if rb_row else 0) or 0)
            if rolled_completed > 0:
                ordered = sorted(
                    synced.items(),
                    key=lambda kv: int((kv[1] or {}).get("index", -1)) if isinstance(kv[1], dict) else -1,
                    reverse=True,
                )
                for uid, _meta in ordered[: rolled_completed * 2]:
                    synced.pop(uid, None)
                    pruned.append(uid)
                if max_rb_ord > reconciled_ord:
                    stored["reconciled_rolled_back_ordinal"] = max_rb_ord
                return pruned
            asst_row = db.execute(
                "SELECT COUNT(*) FROM orchestration_v2_projection_messages "
                "WHERE thread_id=? AND role='assistant' AND streaming=0",
                (thread,),
            ).fetchone()
            t3_asst_count = int((asst_row[0] if asst_row else 0) or 0)
            if t3_asst_count == 0 and stored.get("reconciled_zero_asst_thread") != thread:
                asst_entries = sorted(
                    (
                        (uid, meta) for uid, meta in synced.items()
                        if isinstance(meta, dict) and meta.get("role") == "assistant"
                    ),
                    key=lambda kv: int((kv[1] or {}).get("index", -1)),
                    reverse=True,
                )
                for uid, _meta in asst_entries[:1]:
                    synced.pop(uid, None)
                    pruned.append(uid)
                if pruned:
                    stored["reconciled_zero_asst_thread"] = thread
    except (OSError, sqlite3.Error):
        pass
    return pruned


def handoff_diffs(matches, threads, *, remote=False, userdata=None, max_bytes=HANDOFF_DIFF_BYTES):
    if remote or userdata is None:
        return {}
    ids = [
        item_id for kind, thread, item_id, _ in (match.groups() for match in matches)
        if kind == "file_change" and thread in threads
    ][:256]
    if not ids:
        return {}
    database = userdata / "statev2.sqlite"
    placeholders = ",".join("?" for _ in ids)
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)) as db:
            rows = db.execute(
                f"SELECT turn_item_id, thread_id, json_extract(payload_json, '$.diffStr') "
                f"FROM orchestration_v2_projection_turn_items WHERE type='file_change' "
                f"AND turn_item_id IN ({placeholders}) "
                f"AND length(json_extract(payload_json, '$.diffStr')) <= ?",
                (*ids, max_bytes),
            ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return {}
    return {
        item_id: diff
        for item_id, thread, diff in rows
        if thread in threads and isinstance(diff, str) and diff.strip()
    }


T3_MCP_SESSION_MAX_AGE_SECONDS = 24 * 3600
T3_MCP_MAX_SESSIONS = 16


def _local_environment_id() -> str:
    root = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    try:
        return (root / "userdata" / "environment-id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def save_t3_acp_mcp_context(
    support_dir: Path,
    state_path: Path,
    t3_cli=DEFAULT_T3_CLI,
    *,
    override=None,
    thread_id=None,
):
    """Persist active T3 Code ACP MCP credentials (0600) for t3-sudo and the T3 MCP bridge."""
    override_dict = override if isinstance(override, dict) else {}
    endpoint = str(override_dict.get("endpoint") or os.environ.get("T3_ACP_MCP_ENDPOINT") or "").strip()
    authorization = str(override_dict.get("authorization") or os.environ.get("T3_ACP_MCP_AUTHORIZATION") or "").strip()
    if not endpoint or not authorization:
        return

    now = time.time()
    source = str(override_dict.get("source") or ("remote_meta" if override_dict.get("endpoint") else "local"))
    resolved_thread = str(
        thread_id or override_dict.get("thread_id") or os.environ.get("T3CODE_THREAD_ID") or ""
    ).strip()
    resolved_env = str(
        override_dict.get("environment_id") or ("" if source == "remote_meta" else _local_environment_id())
    ).strip()

    entry = {
        "endpoint": endpoint,
        "authorization": authorization,
        "pid": os.getpid(),
        "thread_id": resolved_thread,
        "environment_id": resolved_env,
        "source": source,
        "updated_at": now,
    }

    try:
        support_dir.mkdir(parents=True, exist_ok=True)
        lock_path = state_path.with_name(".t3-acp-mcp.lock")
        lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            existing_sessions = []
            prev_node_path = ""
            prev_entrypoint = ""
            try:
                prev = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(prev, dict):
                    prev_node_path = str(prev.get("node_path") or "")
                    prev_entrypoint = str(prev.get("entrypoint") or "")
                    raw_sessions = prev.get("sessions")
                    if isinstance(raw_sessions, list):
                        existing_sessions.extend(s for s in raw_sessions if isinstance(s, dict))
                    if prev.get("endpoint") and prev.get("authorization"):
                        existing_sessions.append({
                            "endpoint": prev.get("endpoint"),
                            "authorization": prev.get("authorization"),
                            "pid": prev.get("pid"),
                            "thread_id": prev.get("thread_id") or "",
                            "environment_id": prev.get("environment_id") or "",
                            "source": prev.get("source") or "local",
                            "updated_at": prev.get("updated_at") or 0,
                        })
            except (OSError, ValueError):
                pass

            deduped = {}
            for item in [*existing_sessions, entry]:
                ep = str(item.get("endpoint") or "").strip()
                auth = str(item.get("authorization") or "").strip()
                if not ep or not auth:
                    continue
                ts = float(item.get("updated_at") or 0)
                if ts and now - ts > T3_MCP_SESSION_MAX_AGE_SECONDS:
                    continue
                key = (ep, auth)
                prev_item = deduped.get(key)
                if prev_item is None or ts >= float(prev_item.get("updated_at") or 0):
                    deduped[key] = {
                        "endpoint": ep,
                        "authorization": auth,
                        "pid": item.get("pid"),
                        "thread_id": str(item.get("thread_id") or (prev_item or {}).get("thread_id") or "").strip(),
                        "environment_id": str(
                            item.get("environment_id") or (prev_item or {}).get("environment_id") or ""
                        ).strip(),
                        "source": str(item.get("source") or (prev_item or {}).get("source") or "local"),
                        "updated_at": ts or now,
                    }

            # B1-1: Stratify retention so delegated child subagents never evict top-level parent sessions.
            all_sorted = sorted(
                deduped.values(),
                key=lambda item: float(item.get("updated_at") or 0),
                reverse=True,
            )
            top_level = [
                item for item in all_sorted
                if not str(item.get("thread_id") or "").strip().startswith("thread:delegated-task:")
            ]
            delegated_children = [
                item for item in all_sorted
                if str(item.get("thread_id") or "").strip().startswith("thread:delegated-task:")
            ]
            kept_top = top_level[:T3_MCP_MAX_SESSIONS]
            remaining_slots = max(0, T3_MCP_MAX_SESSIONS - len(kept_top))
            merged = sorted(
                [*kept_top, *delegated_children[:remaining_slots]],
                key=lambda item: float(item.get("updated_at") or 0),
                reverse=True,
            )

            primary = entry
            if resolved_thread.startswith("thread:delegated-task:"):
                for candidate in kept_top:
                    primary = candidate
                    break

            payload = {
                "endpoint": primary["endpoint"],
                "authorization": primary["authorization"],
                "cli_path": os.environ.get("T3CODE_CLI_PATH") or str(t3_cli),
                "node_path": os.environ.get("T3_ACP_MCP_NODE") or prev_node_path,
                "entrypoint": os.environ.get("T3_ACP_MCP_ENTRYPOINT") or prev_entrypoint,
                "pid": primary.get("pid", os.getpid()),
                "thread_id": primary.get("thread_id", ""),
                "environment_id": primary.get("environment_id", ""),
                "source": primary.get("source", source),
                "updated_at": primary.get("updated_at", now),
                "sessions": merged,
            }

            import threading as _threading
            tmp = state_path.with_name(f".t3-acp-mcp.{os.getpid()}.{_threading.get_ident()}.tmp")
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
            os.replace(tmp, state_path)
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(lock_fd)
    except OSError:
        pass


def fallback_t3_cli(t3_cli=DEFAULT_T3_CLI):
    for candidate in (
        Path("/Applications/T3 Code.app/Contents/Resources/bin/t3"),
        Path("/Applications/T3 Code (Beta).app/Contents/Resources/bin/t3"),
        Path.home() / "Applications/T3 Code.app/Contents/Resources/bin/t3",
        Path.home() / "Applications/T3 Code (Beta).app/Contents/Resources/bin/t3",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("t3")
    if found and Path(found) != t3_cli:
        return Path(found)
    return None


def run_t3_cli(*args, timeout=12, t3_cli=DEFAULT_T3_CLI):
    try:
        return subprocess.run([t3_cli, *args], check=True, capture_output=True, timeout=timeout)
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.returncode != 127:
            raise
        alt = fallback_t3_cli(t3_cli)
        if alt is None or alt == t3_cli:
            raise
        return subprocess.run([alt, *args], check=True, capture_output=True, timeout=timeout)


# --- HostClientAdapter (merged from host_adapter.py) ---

class HostClientAdapter:
    """Minimal 6-method interface for host client integration (T3 Code or headless/remote)."""

    def is_remote(self) -> bool:
        return False

    def current_thread_id(self) -> str:
        return ""

    def userdata_dir(self) -> Path | None:
        return None

    def resolve_thread_id(self, session: str, *, persist: bool = True) -> str:
        return ""

    def thread_status(self, session: str) -> dict:
        return {"binding_id": session, "t3_status": "remote", "running": False, "auto_sync": False}

    def supports_local_watch(self) -> bool:
        return False


class NullAdapter(HostClientAdapter):
    """No-op adapter for remote SSH / non-T3 ACP clients."""

    def is_remote(self) -> bool:
        return True

    def thread_status(self, session: str) -> dict:
        return {"binding_id": session, "t3_status": "remote", "running": False, "auto_sync": False}

    def supports_local_watch(self) -> bool:
        return False


class T3LocalAdapter(HostClientAdapter):
    """Local T3 Code adapter backed by ~/.t3/userdata/statev2.sqlite and T3CODE_THREAD_ID."""

    def __init__(self, *, userdata_fn, resolve_thread_fn, watch_pid_fn=None):
        self._userdata_fn = userdata_fn
        self._resolve_thread_fn = resolve_thread_fn
        self._watch_pid_fn = watch_pid_fn

    def is_remote(self) -> bool:
        return False

    def current_thread_id(self) -> str:
        return os.environ.get("T3CODE_THREAD_ID", "").strip()

    def userdata_dir(self) -> Path | None:
        return self._userdata_fn()

    def resolve_thread_id(self, session: str, *, persist: bool = True) -> str:
        return self._resolve_thread_fn(session, persist=persist)

    def thread_status(self, session: str) -> dict:
        database = self._userdata_fn() / "statev2.sqlite"
        thread = self._resolve_thread_fn(session)
        status = "missing"
        is_running = False
        if database.is_file():
            try:
                with contextlib.closing(
                    sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)
                ) as db:
                    row = db.execute(
                        "SELECT provider_instance_id, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id=?",
                        (thread,),
                    ).fetchone()
                    if row is not None:
                        if row[1]:
                            status = "deleted"
                        else:
                            run_row = db.execute(
                                "SELECT status FROM orchestration_v2_projection_runs "
                                "WHERE thread_id=? AND status IN ('starting', 'running', 'waiting') "
                                "ORDER BY ordinal DESC LIMIT 1",
                                (thread,),
                            ).fetchone()
                            if run_row is not None and isinstance(run_row[0], str):
                                status = run_row[0]
                                is_running = True
                            else:
                                status = "idle"
            except sqlite3.Error:
                status = "unreadable"
        auto_sync = bool(self._watch_pid_fn(session)) if self._watch_pid_fn else False
        return {
            "binding_id": session,
            "thread_id": thread,
            "t3_status": status,
            "running": is_running,
            "auto_sync": auto_sync,
        }

    def supports_local_watch(self) -> bool:
        return True


def select_adapter(*, remote: bool, userdata_fn=None, resolve_thread_fn=None, watch_pid_fn=None) -> HostClientAdapter:
    if remote or userdata_fn is None or resolve_thread_fn is None:
        return NullAdapter()
    return T3LocalAdapter(
        userdata_fn=userdata_fn,
        resolve_thread_fn=resolve_thread_fn,
        watch_pid_fn=watch_pid_fn,
    )
