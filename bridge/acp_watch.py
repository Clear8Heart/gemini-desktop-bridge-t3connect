"""Auto-Sync Watch daemon, LaunchAgent management, and sidebar reconciliation."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import plistlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import chatstore
import server

WATCH_LABEL = "local.gemini-desktop-bridge.watch"
AUTO_SYNC_LOG_MAX_BYTES = 2 * 1024 * 1024
WATCH_LEASE_TTL_SECONDS = 90.0


def _watch_state_db_path() -> Path:
    return server.SUPPORT / "watch-state.sqlite3"


_WATCH_STATE_DB_INITIALIZED: set[str] = set()
_WATCH_STATE_DB_LOCK = threading.Lock()


@contextlib.contextmanager
def _watch_state_db():
    path = _watch_state_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path.resolve())
    existed = path.exists()
    needs_init = (not existed) or (key not in _WATCH_STATE_DB_INITIALIZED)
    with contextlib.closing(sqlite3.connect(str(path), timeout=5.0)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        if needs_init:
            with _WATCH_STATE_DB_LOCK:
                if (not existed) or (key not in _WATCH_STATE_DB_INITIALIZED):
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS watch_leases ("
                        "  binding_id TEXT PRIMARY KEY,"
                        "  owner TEXT NOT NULL,"
                        "  expires_at REAL NOT NULL,"
                        "  cooldown_until REAL NOT NULL DEFAULT 0.0,"
                        "  updated_at REAL NOT NULL"
                        ")"
                    )
                    _WATCH_STATE_DB_INITIALIZED.add(key)
        yield db
        db.commit()


def acquire_watch_lease(
    binding_id: str,
    owner: str,
    *,
    ttl: float = WATCH_LEASE_TTL_SECONDS,
    now: float | None = None,
    ignore_cooldown: bool = False,
) -> bool:
    """Acquire or renew an exclusive watch/reconcile lease for binding_id with TTL and cooldown check."""
    ts = time.time() if now is None else float(now)
    expires = ts + max(1.0, float(ttl))
    try:
        with _watch_state_db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT owner, expires_at, cooldown_until FROM watch_leases WHERE binding_id=?",
                (binding_id,),
            ).fetchone()
            if row is not None:
                cur_owner, cur_exp, cur_cool = row[0], float(row[1] or 0.0), float(row[2] or 0.0)
                if not ignore_cooldown and cur_cool > ts:
                    return False
                if cur_owner != owner and cur_exp > ts:
                    return False
            db.execute(
                "INSERT INTO watch_leases(binding_id, owner, expires_at, cooldown_until, updated_at) "
                "VALUES (?, ?, ?, 0.0, ?) "
                "ON CONFLICT(binding_id) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                (binding_id, owner, expires, ts),
            )
            return True
    except sqlite3.Error:
        return False


def release_watch_lease(binding_id: str, owner: str, *, cooldown_seconds: float = 0.0, now: float | None = None) -> None:
    """Release watch lease and optionally persist a cooldown_until timestamp across restarts."""
    ts = time.time() if now is None else float(now)
    cool_until = ts + max(0.0, float(cooldown_seconds)) if cooldown_seconds > 0 else 0.0
    try:
        with _watch_state_db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO watch_leases(binding_id, owner, expires_at, cooldown_until, updated_at) "
                "VALUES (?, ?, 0.0, ?, ?) "
                "ON CONFLICT(binding_id) DO UPDATE SET "
                "  expires_at=CASE WHEN owner=? THEN 0.0 ELSE expires_at END, "
                "  cooldown_until=MAX(cooldown_until, excluded.cooldown_until), "
                "  updated_at=excluded.updated_at",
                (binding_id, owner, cool_until, ts, owner),
            )
    except sqlite3.Error:
        pass


def watch_cooldown_until(binding_id: str) -> float:
    try:
        with _watch_state_db() as db:
            row = db.execute("SELECT cooldown_until FROM watch_leases WHERE binding_id=?", (binding_id,)).fetchone()
            return float(row[0] or 0.0) if row is not None else 0.0
    except sqlite3.Error:
        return 0.0


def set_watch_cooldown(binding_id: str, cooldown_seconds: float, *, now: float | None = None) -> None:
    """Persist a cooldown_until timestamp for binding_id without disturbing an active lease."""
    if not binding_id or cooldown_seconds <= 0:
        return
    ts = time.time() if now is None else float(now)
    cool_until = ts + float(cooldown_seconds)
    try:
        with _watch_state_db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO watch_leases(binding_id, owner, expires_at, cooldown_until, updated_at) "
                "VALUES (?, 'cooldown', 0.0, ?, ?) "
                "ON CONFLICT(binding_id) DO UPDATE SET "
                "  cooldown_until=MAX(cooldown_until, excluded.cooldown_until), "
                "  updated_at=excluded.updated_at",
                (binding_id, cool_until, ts),
            )
    except sqlite3.Error:
        pass


def watch_daemon_plist():
    return Path.home() / "Library/LaunchAgents" / f"{WATCH_LABEL}.plist"


def watch_path(session):
    return Path.home() / "Library/LaunchAgents" / f"local.gemini-desktop-bridge.sync.{session}.plist"


def is_watched(session, *, acp_mod):
    if acp_mod.watch_path(session).exists():
        return True
    try:
        with server.read_journal() as db:
            if db is not None:
                row = db.execute("SELECT 1 FROM watch WHERE binding_id=?", (session,)).fetchone()
                return row is not None
    except sqlite3.Error:
        pass
    return False


def add_watch(session, mode="manual", *, acp_mod):
    if not acp_mod.BINDING_ID.fullmatch(session):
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


def remove_watch(session, *, acp_mod):
    if not acp_mod.BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    removed = False
    with server.journal(wait_seconds=4) as db, db:
        cursor = db.execute("DELETE FROM watch WHERE binding_id=?", (session,))
        removed = cursor.rowcount > 0
    legacy = acp_mod.watch_path(session)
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


def ensure_watch_daemon(*, acp_mod):
    plist = acp_mod.watch_daemon_plist()
    plist.parent.mkdir(parents=True, exist_ok=True)
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    acp_script = str(Path(acp_mod.__file__).resolve())
    data = plistlib.dumps({
        "Label": WATCH_LABEL,
        "ProgramArguments": [sys.executable, "-B", acp_script, "--watch-daemon"],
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


def stop_watch_daemon_if_empty(*, acp_mod):
    if acp_mod.list_watches():
        return
    plist = acp_mod.watch_daemon_plist()
    domain = f"gui/{os.getuid()}"
    subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{WATCH_LABEL}"], capture_output=True)
    with contextlib.suppress(OSError):
        plist.unlink()


def watch(action, session, *, acp_mod):
    if acp_mod.remote_mode() and not os.environ.get("GEMINI_BRIDGE_REMOTE_URL", "").strip():
        raise ValueError("Automatic T3 sync in remote mode requires GEMINI_BRIDGE_REMOTE_URL, or use /sync in the ACP session.")
    if not acp_mod.BINDING_ID.fullmatch(session):
        raise ValueError("Use the binding ID printed by --bind.")
    if action == "--unwatch":
        if not acp_mod.remove_watch(session):
            raise ValueError(f"Auto-sync is not enabled for {session}.")
        acp_mod.stop_watch_daemon_if_empty()
        return
    if action == "--watch":
        acp_mod.t3_status(session)
        acp_mod.add_watch(session, mode="manual")
        acp_mod.ensure_watch_daemon()
        return
    acp_mod.watch_once(session)


def watch_once(session, *, acp_mod):
    if not acp_mod.remote_mode() and acp_mod._bridge_locks_busy():
        return "busy_yield"
    with (server.SUPPORT / (session + ".sync.lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy_yield"
        return acp_mod.sync_if_changed(session)


def sync_if_changed(session, *, acp_mod):
    status_info = acp_mod.t3_status(session)
    if status_info["running"]:
        return "busy"
    thread = acp_mod.resolve_t3_thread_id(session) or (acp_mod.THREAD_PREFIX + session)
    if acp_mod.remote_mode():
        import urllib.error
        try:
            remote_info = acp_mod._remote_api_get(f"/v1/sessions/{session}")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return "idle"
            raise
        if remote_info is None:
            raise ValueError("Automatic T3 sync in remote mode requires GEMINI_BRIDGE_REMOTE_URL, or use /sync in the ACP session.")
        latest = remote_info.get("latest_task") or {}
        if latest.get("status") == "completed" and not latest.get("acp_delivered"):
            if not acp_mod.t3_status(session)["running"]:
                acp_mod.run_t3_cli("thread", "send", thread, f"/sync {latest['task_id']}")
                return "detached_dispatched"
        if latest.get("status") in acp_mod.TRACKING_STATES:
            return "detached_waiting"
        if remote_info.get("unsynced_count", 0) > 0 and remote_info.get("last_role") == "assistant":
            if not acp_mod.t3_status(session)["running"]:
                acp_mod.run_t3_cli("thread", "send", thread, "/sync")
                return "changed"
        return "idle"
    with server.read_journal() as db:
        pending_reply = acp_mod.detached_task(db, session) if db is not None else None
        latest = acp_mod.latest_acp_task(db, session)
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
        if observed["status"] == "completed" and not acp_mod.t3_status(session)["running"]:
            acp_mod.run_t3_cli("thread", "send", thread, f"/sync {task_id}")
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
        if changed and not acp_mod.unsynced_messages(db, session, stored["sync_cursor"], messages,
                                                     recovered_tail=stored.get("sync_tail_recovered", False)):
            stored["sync_cursor"] = messages
            stored.pop("sync_tail_recovered", None)
            server.save_conversation(db, stored)
            changed = False
        if not changed and item["status"] in {"accessibility_required", "helper_timeout", "helper_launch_failed"}:
            raise RuntimeError(item.get("detail") or item["status"])
    if changed:
        acp_mod.run_t3_cli("thread", "send", thread, "/sync")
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


def _file_stat_sig(path):
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _is_stale_completed_sidebar_running(binding: str, *, acp_mod) -> bool:
    """Return True when tasks.sqlite3 + ChatStore prove the latest turn is already delivered with no new turns."""
    try:
        with server.read_journal() as db:
            if db is None:
                return False
            try:
                conv = server.binding(db, binding)
            except (ValueError, sqlite3.Error):
                return False
            latest = acp_mod.latest_acp_task(db, binding)
    except (OSError, sqlite3.Error, ValueError):
        return False
    if not isinstance(latest, dict):
        return False
    if latest.get("status") != "completed" or not latest.get("acp_delivered"):
        return False
    synced = conv.get("synced_uuids")
    if not isinstance(synced, dict) or not synced:
        return False
    cs = chatstore.read_chatstore_turns(conv.get("conversation_id"))
    if not cs or not cs.get("turns"):
        return False
    missing = chatstore.compute_unsynced_turns(conv, cs["turns"])
    return len(missing) == 0


def reconcile_sidebar_bindings(sidebar_state, now, *, acp_mod):
    """Compare Bridge Daemon sidebar-status with T3 Code native thread status for all visible bound conversations."""
    if acp_mod.remote_mode() or not server.daemon_socket_path().exists():
        return
    if acp_mod._bridge_locks_busy():
        return
    sb = server.invoke_daemon("sidebar-status", 2)
    if not isinstance(sb, dict) or sb.get("status") != "ready":
        return
    if (sb.get("queued") or 0) >= 3 or (sb.get("ax_backoff_s") or 0) > 0:
        return
    entries = sb.get("entries") or []
    if not entries:
        return
    active_statuses = {"running", "generating", "attention"}
    prev_statuses = sidebar_state.setdefault("prev_status", {})
    dispatched_running = sidebar_state.setdefault("dispatched_running", set())
    cooldowns = sidebar_state.setdefault("cooldowns", {})
    unimported = sidebar_state.setdefault("unimported_bindings", {})

    sb_version = sb.get("version")
    has_active_entry = any(str(e.get("status") or "") in active_statuses for e in entries)
    has_prev_active = any(st in active_statuses for st in prev_statuses.values())
    if (
        sb_version is not None
        and sb_version == sidebar_state.get("last_sidebar_version")
        and not has_active_entry
        and not has_prev_active
    ):
        return
    sidebar_state["last_sidebar_version"] = sb_version

    # Fast-exit before hitting SQLite if every visible sidebar entry is idle and was idle.
    if not has_active_entry and not has_prev_active:
        return

    journal_sig = _file_stat_sig(server.SUPPORT / "tasks.sqlite3")
    conv_to_binding = sidebar_state.get("conv_to_binding")
    if conv_to_binding is None or journal_sig != sidebar_state.get("conv_to_binding_sig"):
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
        sidebar_state["conv_to_binding"] = conv_to_binding
        sidebar_state["conv_to_binding_sig"] = journal_sig

    statev2_sig = _file_stat_sig(acp_mod.t3_userdata() / "statev2.sqlite")
    for entry in entries:
        raw_id = str(entry.get("id") or "")
        canon_id = raw_id.split("sidebar.conversation.", 1)[-1]
        binding = conv_to_binding.get(raw_id) or conv_to_binding.get(canon_id)
        if not binding:
            continue
        sb_status = str(entry.get("status") or "")
        chat_silent = entry.get("chat_silent_seconds")
        silent_stall_threshold = float(getattr(server, "SILENT_RUNNING_STALL_SECONDS", 300.0))
        is_silent_ghost_running = (
            sb_status in {"running", "generating"}
            and isinstance(chat_silent, (int, float))
            and float(chat_silent) >= silent_stall_threshold
        )
        effective_status = "stale_running" if is_silent_ghost_running else sb_status
        prev = prev_statuses.get(binding)
        is_active = effective_status in active_statuses
        was_active = prev in active_statuses
        if not is_active:
            dispatched_running.discard(binding)
        # Gate: skip t3_status SQLite lookups for completely idle or already-dispatched bindings.
        if not is_active and not was_active:
            prev_statuses[binding] = effective_status
            continue
        if is_active and binding in dispatched_running:
            prev_statuses[binding] = effective_status
            continue
        if now < max(cooldowns.get(binding, 0.0), watch_cooldown_until(binding)):
            continue
        if statev2_sig is not None and unimported.get(binding) == statev2_sig:
            continue
        owner = f"reconcile_sidebar:{os.getpid()}"
        if not acquire_watch_lease(binding, owner, now=now):
            continue
        prev_statuses[binding] = effective_status
        cool_s = 0.0
        try:
            try:
                st = acp_mod.t3_status(binding)
                unimported.pop(binding, None)
            except ValueError as err:
                if statev2_sig is not None and "Import this binding" in str(err):
                    unimported[binding] = statev2_sig
                continue
            except (OSError, sqlite3.Error, subprocess.SubprocessError):
                continue
            if st.get("running"):
                continue
            if sb_status == "attention" and st.get("t3_status") in {"failed", "error"}:
                dispatched_running.add(binding)
                continue
            thread = acp_mod.resolve_t3_thread_id(binding, persist=False) or (acp_mod.THREAD_PREFIX + binding)
            if is_active and binding not in dispatched_running:
                if sb_status in {"running", "generating"} and _is_stale_completed_sidebar_running(binding, acp_mod=acp_mod):
                    dispatched_running.add(binding)
                    continue
                try:
                    acp_mod.run_t3_cli("thread", "send", thread, "/sync")
                    dispatched_running.add(binding)
                    cooldowns[binding] = now + 180.0
                    cool_s = 180.0
                    acp_mod.log_auto_sync(
                        f"sidebar_reconcile dispatched /sync for active {binding} (gemini={sb_status}, t3={st.get('t3_status')})"
                    )
                except (OSError, subprocess.SubprocessError) as err:
                    cooldowns[binding] = now + 15.0
                    cool_s = 15.0
                    acp_mod.log_auto_sync(f"sidebar_reconcile send failed for {binding}: {err}")
            elif was_active and not is_active:
                cooldowns[binding] = now + 20.0
                cool_s = 20.0
                try:
                    outcome = acp_mod.watch_once(binding)
                    if outcome in {"changed", "detached_dispatched"}:
                        acp_mod.log_auto_sync(f"sidebar_reconcile synced settled {binding} ({outcome})")
                except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as err:
                    acp_mod.log_auto_sync(f"sidebar_reconcile settle check failed for {binding}: {err}")
        finally:
            release_watch_lease(binding, owner, cooldown_seconds=cool_s, now=now)


RECONCILE_RECOVERABLE_CODES = frozenset({
    "submission_unconfirmed",
    "window_unavailable",
    "ui_deadline",
    "helper_timeout",
    "submission_pending",
    None,
})


def reconcile_bound_sessions(reconcile_state, now, *, acp_mod, limit=12, max_age_s=86400.0):
    """Periodically reconcile T3 thread state against Gemini session & WatchHub snapshots."""
    if acp_mod.remote_mode() or not server.daemon_socket_path().exists():
        return
    if acp_mod._bridge_locks_busy():
        return
    ping = server.invoke_daemon("ping", 2)
    if not isinstance(ping, dict) or ping.get("status") != "ready":
        return
    if ping.get("ui_busy") or (ping.get("queued") or 0) > 0 or (ping.get("ax_backoff_s") or 0) > 0:
        return
    cutoff = now - max_age_s
    recent_bindings = []
    with server.read_journal() as db:
        if db is None:
            return
        rows = db.execute("SELECT id, item FROM conversation").fetchall()
        for row in rows:
            try:
                conv = json.loads(row[1])
            except (TypeError, ValueError):
                continue
            updated = float(conv.get("updated_at") or 0.0)
            if updated >= cutoff:
                recent_bindings.append((updated, row[0], conv))
        recent_bindings.sort(key=lambda item: item[0], reverse=True)
        recent_bindings = recent_bindings[:limit]
        latest_tasks = {}
        for _, binding, _ in recent_bindings:
            latest_tasks[binding] = acp_mod.latest_acp_task(db, binding)
    cooldowns = reconcile_state.setdefault("cooldowns", {})
    task_attempts = reconcile_state.setdefault("task_attempts", {})
    dispatched_this_tick = 0
    for _, binding, conv in recent_bindings:
        if now < max(cooldowns.get(binding, 0.0), watch_cooldown_until(binding)):
            continue
        owner = f"reconcile_bound:{os.getpid()}"
        if not acquire_watch_lease(binding, owner, now=now):
            continue
        cool_s = 0.0
        try:
            try:
                st = acp_mod.t3_status(binding)
            except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError):
                continue
            if st.get("running"):
                continue
            thread = st.get("thread_id") or acp_mod.resolve_t3_thread_id(binding, persist=False) or (acp_mod.THREAD_PREFIX + binding)
            latest = latest_tasks.get(binding)
            if isinstance(latest, dict) and not latest.get("acp_delivered"):
                task_id = str(latest.get("task_id") or "")
                task_status = latest.get("status")
                task_code = latest.get("code")
                task_updated = float(
                    latest.get("updated_at")
                    or latest.get("last_liveness_at")
                    or latest.get("submitted_at")
                    or latest.get("created_at")
                    or conv.get("updated_at")
                    or 0.0
                )
                recent_failure = (now - task_updated) <= 1800.0
                stale_unknown = (
                    task_status == "submission_unknown"
                    and (not acp_mod._pid_alive(latest.get("acp_owner_pid")) or (now - task_updated) >= 180.0)
                )
                recoverable = (
                    recent_failure
                    and (
                        (task_status in {"task_failed", "not_submitted", "timed_out"} and task_code in RECONCILE_RECOVERABLE_CODES)
                        or stale_unknown
                    )
                )
                if recoverable and task_attempts.get(task_id, 0) < 2:
                    if dispatched_this_tick >= 1:
                        continue
                    dispatched_this_tick += 1
                    task_attempts[task_id] = task_attempts.get(task_id, 0) + 1
                    cooldowns[binding] = now + 120.0
                    cool_s = 120.0
                    try:
                        acp_mod.run_t3_cli("thread", "send", thread, "/sync")
                        acp_mod.log_auto_sync(
                            f"periodic_reconcile dispatched /sync for {binding} task={task_id} status={task_status} code={task_code}"
                        )
                    except (OSError, subprocess.SubprocessError) as err:
                        acp_mod.log_auto_sync(f"periodic_reconcile send failed for {binding}: {err}")
                    continue
            cid = conv.get("conversation_id")
            if isinstance(cid, str) and cid:
                snap = server.daemon_watch_snapshot(cid, since_version=0, long_poll_ms=0)
                payload = snap.get("payload") if isinstance(snap, dict) else None
                if isinstance(payload, dict) and payload.get("status") == "ready" and isinstance(payload.get("messages"), list):
                    visible = server.visible_messages(payload)
                    with server.read_journal() as db:
                        delta = acp_mod.unsynced_messages(db, binding, conv.get("sync_cursor", []), visible) if db is not None else []
                    if delta:
                        cooldowns[binding] = now + 60.0
                        cool_s = 60.0
                        try:
                            outcome = acp_mod.watch_once(binding)
                            acp_mod.log_auto_sync(f"periodic_reconcile synced WatchHub delta for {binding} ({outcome})")
                        except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as err:
                            acp_mod.log_auto_sync(f"periodic_reconcile watch_once failed for {binding}: {err}")
        finally:
            release_watch_lease(binding, owner, cooldown_seconds=cool_s, now=now)


def run_watch_daemon(*, acp_mod):
    server.SUPPORT.mkdir(parents=True, exist_ok=True)
    lock_path = server.SUPPORT / "watch-daemon.lock"
    watch_paths = acp_mod._hot_reload_watch_paths()
    watch_baseline = acp_mod._hot_reload_snapshot(watch_paths)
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
        dispatch_streaks = {}
        sidebar_state = {}
        reconcile_state = {}
        last_sidebar_reconcile = 0.0
        last_bound_reconcile = 0.0
        dispatch_backoff_steps = (15.0, 30.0, 60.0)
        max_unchanged_dispatches = len(dispatch_backoff_steps)

        def _watch_progress_key(binding_id, watch_mode):
            try:
                with server.read_journal() as db:
                    if db is None:
                        return (watch_mode, None, None, None)
                    pending = acp_mod.detached_task(db, binding_id)
                    task_id = pending.get("task_id") if isinstance(pending, dict) else None
                    conv_updated = None
                    cursor_len = None
                    try:
                        conv = server.binding(db, binding_id)
                        conv_updated = conv.get("updated_at")
                        cursor = conv.get("sync_cursor")
                        cursor_len = len(cursor) if isinstance(cursor, list) else None
                    except ValueError:
                        pass
                    return (watch_mode, task_id, conv_updated, cursor_len)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return (watch_mode, None, None, None)
        try:
            acp_mod.log_auto_sync(f"Watch daemon started pid={os.getpid()}")
            while not stop_event.is_set():
                if acp_mod._hot_reload_changed(watch_paths, watch_baseline) and acp_mod._hot_reload_syntax_ok(watch_paths):
                    acp_mod.log_auto_sync(f"Watch daemon hot-reloading pid={os.getpid()}")
                    should_hot_reload = True
                    break
                now = time.time()
                if not acp_mod.remote_mode() and now - last_sidebar_reconcile >= 5.0:
                    last_sidebar_reconcile = now
                    with contextlib.suppress(Exception):
                        acp_mod.reconcile_sidebar_bindings(sidebar_state, now)
                if not acp_mod.remote_mode() and now - last_bound_reconcile >= 60.0:
                    last_bound_reconcile = now
                    with contextlib.suppress(Exception):
                        acp_mod.reconcile_bound_sessions(reconcile_state, now)
                watches = acp_mod.list_watches()
                if not watches and acp_mod.remote_mode():
                    acp_mod.log_auto_sync("Watch daemon exiting: no active watches")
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
                    cd_until = watch_cooldown_until(binding)
                    if mode != "detached" and now < cd_until:
                        earliest_next = min(earliest_next, cd_until)
                        continue
                    daemon_owner = f"watch_daemon:{os.getpid()}"
                    if not acquire_watch_lease(
                        binding,
                        daemon_owner,
                        now=now,
                        ignore_cooldown=(mode == "detached"),
                    ):
                        earliest_next = min(earliest_next, now + 5.0)
                        continue
                    daemon_cooldown_s = 0.0
                    try:
                        if mode == "detached":
                            status = acp_mod.t3_status(binding)
                            with server.read_journal() as db:
                                pending_reply = acp_mod.detached_task(db, binding) if db is not None else None
                            if not status["running"] and pending_reply is None:
                                acp_mod.remove_watch(binding)
                                previous_errors.pop(binding, None)
                                error_streaks.pop(binding, None)
                                dispatch_streaks.pop(binding, None)
                                continue
                            prog_key = _watch_progress_key(binding, mode)
                            prev_key, prev_streak = dispatch_streaks.get(binding, (None, 0))
                            if prev_key == prog_key and prev_streak >= max_unchanged_dispatches:
                                daemon_cooldown_s = dispatch_backoff_steps[-1]
                                next_at = time.time() + daemon_cooldown_s
                                acp_mod.update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                                earliest_next = min(earliest_next, next_at)
                                continue
                            outcome = acp_mod.watch_once(binding)
                            now_after = time.time()
                            if outcome in {"changed", "detached_dispatched"}:
                                prog_key_after = _watch_progress_key(binding, mode)
                                streak = (prev_streak + 1) if prev_key == prog_key_after else 1
                                dispatch_streaks[binding] = (prog_key_after, streak)
                                daemon_cooldown_s = dispatch_backoff_steps[min(streak - 1, len(dispatch_backoff_steps) - 1)]
                                next_at = now_after + daemon_cooldown_s
                                acp_mod.update_watch_schedule(
                                    binding, checked_at=now_after, changed_at=now_after, next_check_at=next_at
                                )
                            else:
                                dispatch_streaks.pop(binding, None)
                                next_at = now_after + (5.0 if outcome == "busy_yield" else 3.0)
                                acp_mod.update_watch_schedule(binding, checked_at=now_after, next_check_at=next_at)
                            earliest_next = min(earliest_next, next_at)
                        else:
                            prog_key = _watch_progress_key(binding, mode)
                            prev_key, prev_streak = dispatch_streaks.get(binding, (None, 0))
                            if prev_key == prog_key and prev_streak >= max_unchanged_dispatches:
                                daemon_cooldown_s = dispatch_backoff_steps[-1]
                                next_at = time.time() + daemon_cooldown_s
                                acp_mod.update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                                earliest_next = min(earliest_next, next_at)
                                continue
                            outcome = acp_mod.watch_once(binding)
                            now_after = time.time()
                            if outcome == "busy_yield":
                                next_at = now_after + 5.0
                                acp_mod.update_watch_schedule(binding, checked_at=now_after, next_check_at=next_at)
                            elif outcome in {"changed", "detached_dispatched"}:
                                prog_key_after = _watch_progress_key(binding, mode)
                                streak = (prev_streak + 1) if prev_key == prog_key_after else 1
                                dispatch_streaks[binding] = (prog_key_after, streak)
                                daemon_cooldown_s = dispatch_backoff_steps[min(streak - 1, len(dispatch_backoff_steps) - 1)]
                                next_at = now_after + daemon_cooldown_s
                                acp_mod.update_watch_schedule(
                                    binding, checked_at=now_after, changed_at=now_after, next_check_at=next_at
                                )
                            else:
                                dispatch_streaks.pop(binding, None)
                                baseline = entry["last_changed_at"] or entry["created_at"]
                                idle = max(0.0, now_after - baseline)
                                next_at = now_after + acp_mod.manual_backoff_seconds(idle)
                                acp_mod.update_watch_schedule(binding, checked_at=now_after, next_check_at=next_at)
                            earliest_next = min(earliest_next, next_at)
                        previous_errors.pop(binding, None)
                        error_streaks.pop(binding, None)
                    except ValueError as error:
                        detail = str(error)
                        if mode == "detached" and "Import this binding" in detail:
                            acp_mod.remove_watch(binding)
                            previous_errors.pop(binding, None)
                            error_streaks.pop(binding, None)
                            continue
                        if previous_errors.get(binding) != detail:
                            acp_mod.log_auto_sync(f"{binding}: {detail}")
                            previous_errors[binding] = detail
                        next_at = time.time() + 60.0
                        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error):
                            acp_mod.update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                        earliest_next = min(earliest_next, next_at)
                    except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                        detail = str(error)
                        streak = error_streaks.get(binding, 0) + 1
                        error_streaks[binding] = streak
                        if previous_errors.get(binding) != detail:
                            acp_mod.log_auto_sync(f"{binding}: {detail}")
                            previous_errors[binding] = detail
                        if "Accessibility" in detail or "accessibility_required" in detail:
                            backoff = min(300.0, 60.0 * streak)
                        elif "bridge is busy" in detail.lower():
                            backoff = min(60.0, 10.0 * streak)
                        else:
                            backoff = min(120.0, 15.0 * streak)
                        next_at = time.time() + backoff
                        with contextlib.suppress(OSError, RuntimeError, sqlite3.Error):
                            acp_mod.update_watch_schedule(binding, checked_at=time.time(), next_check_at=next_at)
                        earliest_next = min(earliest_next, next_at)
                    finally:
                        release_watch_lease(binding, daemon_owner, cooldown_seconds=daemon_cooldown_s, now=time.time())
                sleep_for = max(0.5, min(5.0, earliest_next - time.time()))
                stop_event.wait(sleep_for)
            if not should_hot_reload:
                acp_mod.log_auto_sync("Watch daemon stopped")
                return 0
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
    if should_hot_reload:
        acp_mod._execv_self()
    return 0
