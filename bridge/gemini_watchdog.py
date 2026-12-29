#!/usr/bin/env python3
"""Preventive idle-rotation and hard-freeze recovery watchdog for Gemini.app."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = Path(__file__).resolve().parent
SUPPORT_DIR = Path.home() / "Library/Application Support/Gemini Desktop Bridge"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
# User-specific policy files are intentionally kept in Support. Core runtime
# modules stay in the signed app bundle, while policy_shim/superagent_slash can
# be resolved from this second path without importing the external source tree.
if str(SUPPORT_DIR) not in sys.path:
    sys.path.append(str(SUPPORT_DIR))

import importlib.util
import types


def load_user_module(name: str) -> None:
    path = SUPPORT_DIR / (name + ".py")
    if path.is_file():
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
                return
            except Exception:
                sys.modules.pop(name, None)
    if name == "superagent_slash":
        fallback = types.ModuleType(name)
        fallback.SUPERAGENT_COMMAND = {"name": "superagent", "description": "Run SuperAgent tasks", "input": {"hint": ""}}
        sys.modules[name] = fallback


load_user_module("superagent_slash")
import doctor
try:
    import peer_lease
except ImportError:  # pragma: no cover - optional in standalone runs
    peer_lease = None
import server

GEMINI_APP_PATH = "/Applications/Gemini.app"
GEMINI_BUNDLE_ID = "com.google.GeminiMacOS"
STOP_FILE = Path.home() / ".gemini-watchdog.STOP"
LOG_PATH = Path.home() / "Library/Logs/gemini-desktop-bridge.watchdog.log"
MAX_LOG_BYTES = 2 * 1024 * 1024

DEFAULT_POLICY = {
    "max_uptime_hours": 18.0,
    "rss_rotate_mb": 1200.0,
    "maclator_rss_rotate_mb": 2400.0,
    "maclator_rss_hard_rotate_mb": 2800.0,
    "bridge_busy_defer_override_ticks": 10,
    "wal_quiet_seconds_for_override": 30.0,
    "rss_rotate_min_uptime_hours": 2.0,
    "fd_rotate_threshold": 1500,
    "fd_emergency_threshold": 3500,
    "fd_emergency_consecutive_ticks": 2,
    "unresponsive_consecutive_ticks": 3,
    "startup_grace_seconds": 45.0,
    "attr_graph_cycle_rotate": 500,
    "attr_graph_min_cpu": 80.0,
    "attr_graph_min_uptime_hours": 0.5,
    "idle_cpu_rotate_pct": 80.0,
    "idle_cpu_min_uptime_hours": 1.0,
    "idle_cpu_consecutive_ticks": 3,
    "cooldown_s": 1800.0,
    "emergency_cooldown_s": 180.0,
    "emergency_backoff_cooldown_s": 600.0,
    "daemon_restart_cooldown_s": 60.0,
    "frontmost_idle_s": 180.0,
    "freeze_ax_timeouts": 3,
    "freeze_consecutive_ticks": 2,
    "hard_freeze_override_ticks": 5,
    "stalled_busy_action_ms": 8000,
    "stalled_busy_consecutive_ticks": 3,
    "target_nice": 0,
    "vacuum_min_mb": 200.0,
    "vacuum_interval_days": 7.0,
    "history_prune_min_rows": 50000,
    "history_keep_rows": 5000,
    "history_prune_interval_days": 1.0,
    "cache_cleanup_max_age_days": 7.0,
    "cache_cleanup_keep_perf_logs": 5,
    "model_catalog_refresh_interval_hours": 6.0,
}



MACLATOR_LOG_PATH = Path("/tmp/maclator-gemini.log")
MACLATOR_STDERR_LOG_PATH = Path("/tmp/maclator-gemini.stderr.log")
MAX_MACLATOR_LOG_BYTES = 50 * 1024 * 1024


def _load_host_profile_watchdog_overrides():
    """Load declarative watchdog overrides from profiles/<host>.json when available."""
    candidates = []
    env_profile = os.environ.get("GEMINI_BRIDGE_HOST_PROFILE", "").strip()
    if env_profile:
        candidates.append(Path(env_profile))
    host_short = os.uname().nodename.split(".")[0].lower()
    script_profiles = Path(__file__).resolve().parent / "profiles"
    support_profiles = server.SUPPORT / "profiles"
    repo_profiles = Path(__file__).resolve().parents[1] / "profiles"
    for prof_dir in (script_profiles, support_profiles, repo_profiles):
        if prof_dir.is_dir():
            candidates.append(prof_dir / f"{host_short}.json")
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                wd = data.get("watchdog")
                if isinstance(wd, dict):
                    return wd
            except (OSError, ValueError):
                pass
    return {}


def load_policy():
    cfg = dict(DEFAULT_POLICY)
    for k, v in _load_host_profile_watchdog_overrides().items():
        if k in cfg and v is not None and not isinstance(v, bool):
            target_type = type(DEFAULT_POLICY[k])
            try:
                cfg[k] = target_type(v)
            except (TypeError, ValueError):
                pass
    env_map = {
        "GEMINI_WATCHDOG_MAX_UPTIME_HOURS": ("max_uptime_hours", float),
        "GEMINI_WATCHDOG_RSS_ROTATE_MB": ("rss_rotate_mb", float),
        "GEMINI_WATCHDOG_MACLATOR_RSS_ROTATE_MB": ("maclator_rss_rotate_mb", float),
        "GEMINI_WATCHDOG_MACLATOR_RSS_HARD_ROTATE_MB": ("maclator_rss_hard_rotate_mb", float),
        "GEMINI_WATCHDOG_BRIDGE_BUSY_OVERRIDE_TICKS": ("bridge_busy_defer_override_ticks", int),
        "GEMINI_WATCHDOG_WAL_QUIET_OVERRIDE_S": ("wal_quiet_seconds_for_override", float),
        "GEMINI_WATCHDOG_RSS_MIN_UPTIME_HOURS": ("rss_rotate_min_uptime_hours", float),
        "GEMINI_WATCHDOG_FD_ROTATE": ("fd_rotate_threshold", int),
        "GEMINI_WATCHDOG_FD_EMERGENCY": ("fd_emergency_threshold", int),
        "GEMINI_WATCHDOG_UNRESPONSIVE_TICKS": ("unresponsive_consecutive_ticks", int),
        "GEMINI_WATCHDOG_STARTUP_GRACE_S": ("startup_grace_seconds", float),
        "GEMINI_WATCHDOG_HARD_FREEZE_OVERRIDE_TICKS": ("hard_freeze_override_ticks", int),
        "GEMINI_WATCHDOG_COOLDOWN_S": ("cooldown_s", float),
        "GEMINI_WATCHDOG_TARGET_NICE": ("target_nice", int),
        "GEMINI_WATCHDOG_VACUUM_MIN_MB": ("vacuum_min_mb", float),
        "GEMINI_WATCHDOG_VACUUM_INTERVAL_DAYS": ("vacuum_interval_days", float),
        "GEMINI_WATCHDOG_HISTORY_PRUNE_MIN_ROWS": ("history_prune_min_rows", int),
        "GEMINI_WATCHDOG_HISTORY_KEEP_ROWS": ("history_keep_rows", int),
        "GEMINI_WATCHDOG_HISTORY_PRUNE_INTERVAL_DAYS": ("history_prune_interval_days", float),
        "GEMINI_WATCHDOG_CACHE_CLEANUP_MAX_AGE_DAYS": ("cache_cleanup_max_age_days", float),
        "GEMINI_WATCHDOG_CACHE_CLEANUP_KEEP_PERF_LOGS": ("cache_cleanup_keep_perf_logs", int),
        "GEMINI_WATCHDOG_MODEL_REFRESH_HOURS": ("model_catalog_refresh_interval_hours", float),
    }
    for env_key, (policy_key, cast) in env_map.items():
        raw = os.environ.get(env_key)
        if raw:
            try:
                cfg[policy_key] = cast(raw)
            except ValueError:
                pass
    return cfg


def trim_maclator_log(max_bytes=MAX_MACLATOR_LOG_BYTES):
    for path in (MACLATOR_LOG_PATH, MACLATOR_STDERR_LOG_PATH):
        try:
            if path.exists():
                size = path.stat().st_size
                if size > max_bytes:
                    with open(path, "r+b") as f:
                        f.truncate(0)
                    log_line(f"TRIM_LOG path={path} prev_mb={size / (1024 * 1024):.1f}")
        except OSError:
            pass


def scan_maclator_log_signals(prev_offset=0, log_path=None, max_read=262144):
    """Scan newly appended maclator stderr log bytes for AttributeGraph cycles and EMFILE errors."""
    target = Path(log_path) if log_path is not None else MACLATOR_STDERR_LOG_PATH
    try:
        if not target.is_file():
            return 0, 0, 0
        size = target.stat().st_size
        start = prev_offset if 0 <= prev_offset <= size else 0
        if size - start > max_read:
            start = size - max_read
        if size <= start:
            return 0, 0, size
        with open(target, "rb") as f:
            f.seek(start)
            chunk = f.read(size - start)
        cycles = chunk.count(b"AttributeGraph: cycle detected")
        emfile = chunk.count(b"Too many open files")
        return cycles, emfile, size
    except OSError:
        return 0, 0, prev_offset


def count_new_attribute_graph_cycles(prev_offset=0, log_path=None, max_read=262144):
    """Count newly appended SwiftUI AttributeGraph cycle warnings in maclator stderr log."""
    cycles, _, new_offset = scan_maclator_log_signals(prev_offset=prev_offset, log_path=log_path, max_read=max_read)
    return cycles, new_offset


def count_open_fds(pid):
    """Count open file descriptors for pid via lsof (-n -P for low overhead), or None on failure."""
    try:
        proc = subprocess.run(
            ["/usr/sbin/lsof", "-n", "-P", "-F", "f", "-p", str(pid)],
            check=False, capture_output=True, text=True, timeout=5,
        )
        if proc.returncode != 0:
            return None
        count = sum(1 for line in proc.stdout.splitlines() if line.startswith("f") and line[1:].isdigit())
        return count if count > 0 else None
    except Exception:
        return None


def ensure_nice(pid, target_nice=0):
    """Optionally raise process nice value when target_nice > 0."""
    if target_nice <= 0:
        return False
    try:
        out = subprocess.run(
            ["/bin/ps", "-o", "ni=", "-p", str(pid)],
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        if not out:
            return False
        current = int(out)
        if current >= target_nice:
            return False
        subprocess.run(
            ["/usr/bin/renice", str(target_nice), "-p", str(pid)],
            check=True, capture_output=True, text=True, timeout=3,
        )
        return True
    except Exception:
        return False


def state_path():
    return server.SUPPORT / "watchdog-state.json"


def restarting_marker_path(support_dir=None):
    return (Path(support_dir) if support_dir else server.SUPPORT) / "watchdog-restarting.json"


def _atomic_write_text(target, text):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def write_restarting_marker(reason, *, phase="restarting", expected_seconds=25.0, support_dir=None):
    target = restarting_marker_path(support_dir)
    now = time.time()
    payload = {
        "started_at": now,
        "expected_ready_at": now + float(expected_seconds),
        "reason": str(reason or "unknown"),
        "phase": str(phase),
    }
    _atomic_write_text(target, json.dumps(payload, ensure_ascii=False) + "\n")
    return target


def clear_restarting_marker(support_dir=None):
    try:
        restarting_marker_path(support_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _nudge_path(support_dir=None):
    return (Path(support_dir) if support_dir else server.SUPPORT) / "watchdog-nudge.json"


def consume_nudge(support_dir=None):
    try:
        _nudge_path(support_dir).unlink(missing_ok=True)
    except OSError:
        pass


def peek_nudge(support_dir=None, *, now=None, max_age_s=120.0):
    target = _nudge_path(support_dir)
    if not target.is_file():
        return None
    now_ts = time.time() if now is None else float(now)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        consume_nudge(support_dir)
        return None
    if not isinstance(data, dict):
        consume_nudge(support_dir)
        return None
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        consume_nudge(support_dir)
        return None
    if ts > 0 and (now_ts - ts) <= max_age_s:
        return data
    consume_nudge(support_dir)
    return None


def read_and_consume_nudge(support_dir=None, *, now=None, max_age_s=120.0):
    data = peek_nudge(support_dir, now=now, max_age_s=max_age_s)
    if data is not None:
        consume_nudge(support_dir)
    return data


def load_state(path=None):
    target = Path(path) if path else state_path()
    default_state = {
        "consecutive_freeze": 0, "consecutive_idle_high_cpu": 0,
        "consecutive_fd_critical": 0, "consecutive_unresponsive": 0,
        "consecutive_stalled_busy": 0,
        "consecutive_bridge_busy_defer": 0,
        "consecutive_emergency_restarts": 0,
        "last_restart_kind": None,
        "last_restart_at": 0.0, "last_relaunch_at": 0.0, "last_daemon_restart_at": 0.0, "last_reason": None,
        "restart_count": 0, "attr_graph_log_offset": 0, "attr_graph_cycles": 0,
    }
    if not target.is_file():
        return default_state
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "consecutive_freeze": int(data.get("consecutive_freeze", 0)),
                "consecutive_idle_high_cpu": int(data.get("consecutive_idle_high_cpu", 0)),
                "consecutive_fd_critical": int(data.get("consecutive_fd_critical", 0)),
                "consecutive_unresponsive": int(data.get("consecutive_unresponsive", 0)),
                "consecutive_stalled_busy": int(data.get("consecutive_stalled_busy", 0)),
                "consecutive_bridge_busy_defer": int(data.get("consecutive_bridge_busy_defer", 0)),
                "consecutive_emergency_restarts": int(data.get("consecutive_emergency_restarts", 0)),
                "last_restart_kind": data.get("last_restart_kind"),
                "last_restart_at": float(data.get("last_restart_at", 0.0)),
                "last_relaunch_at": float(data.get("last_relaunch_at", 0.0)),
                "last_daemon_restart_at": float(data.get("last_daemon_restart_at", 0.0)),
                "last_reason": data.get("last_reason"),
                "restart_count": int(data.get("restart_count", 0)),
                "attr_graph_log_offset": int(data.get("attr_graph_log_offset", 0)),
                "attr_graph_cycles": int(data.get("attr_graph_cycles", 0)),
            }
    except (OSError, ValueError, TypeError):
        pass
    return default_state


def save_state(state, path=None):
    target = Path(path) if path else state_path()
    _atomic_write_text(target, json.dumps(state, indent=2, sort_keys=True) + "\n")


def log_line(message, log_file=None):
    target = Path(log_file) if log_file else LOG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size >= MAX_LOG_BYTES:
            backup = target.with_name(target.name + ".1")
            try:
                backup.unlink()
            except OSError:
                pass
            target.rename(backup)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with target.open("a", encoding="utf-8") as fh:
            fh.write(f"{ts} {message}\n")
    except OSError:
        pass


def is_gemini_frontmost():
    """Return True if Gemini.app is currently the frontmost macOS application."""
    try:
        front = subprocess.run(
            ["/usr/bin/lsappinfo", "front"],
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        if not front:
            return False
        info = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "bundleid", front],
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout
        return GEMINI_BUNDLE_ID in info
    except Exception:
        return False


def hid_idle_seconds():
    """Return macOS HID user idle duration in seconds, or None if unavailable."""
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"],
            check=True, capture_output=True, text=True, timeout=3,
        ).stdout
        match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        if match:
            return round(int(match.group(1)) / 1_000_000_000.0, 1)
    except Exception:
        pass
    return None


def evaluate_watchdog(
    proc, daemon_ping, active_task_count, frontmost_gemini, idle_seconds, state, now, policy=None,
    *, attr_graph_cycles=0, open_fds=None, emfile_errors=0, daemon_health=None, nudge=None,
    sidebar_running_count=0, daemon_binary_stale=False,
    sidebar_window_found=False, wal_quiet_seconds=None, send_lock_held=False,
):
    """Pure decision function for whether Gemini.app or BridgeDaemon should be restarted."""
    cfg = {**DEFAULT_POLICY, **(policy or {})}
    next_state = dict(state)
    next_state.setdefault("consecutive_freeze", 0)
    next_state.setdefault("consecutive_fd_critical", 0)
    next_state.setdefault("consecutive_unresponsive", 0)
    next_state.setdefault("consecutive_bridge_busy_defer", 0)
    next_state.setdefault("consecutive_emergency_restarts", 0)
    next_state.setdefault("last_restart_kind", None)
    next_state.setdefault("last_restart_at", 0.0)
    next_state.setdefault("last_daemon_restart_at", 0.0)
    next_state.setdefault("restart_count", 0)
    next_state["attr_graph_cycles"] = int(attr_graph_cycles)

    if not proc or not proc.get("running") or not proc.get("pid"):
        next_state["consecutive_freeze"] = 0
        next_state["consecutive_fd_critical"] = 0
        next_state["consecutive_unresponsive"] = 0
        next_state["consecutive_bridge_busy_defer"] = 0
        return {"action": "noop", "reason": "not_running", "state": next_state}

    # Post-launch warmup grace: avoid false emergency_freeze during cold-start AX/UI init (e.g. maclator uptime=0.0h).
    uptime_seconds = proc.get("uptime_seconds")
    if uptime_seconds is None:
        uptime_hours = proc.get("uptime_hours")
        uptime_seconds = float(uptime_hours) * 3600.0 if uptime_hours is not None else None
    startup_grace_s = float(cfg.get("startup_grace_seconds") or 0.0)
    if (
        startup_grace_s > 0.0
        and uptime_seconds is not None
        and float(uptime_seconds) < startup_grace_s
        and int(emfile_errors) == 0
        and not (isinstance(nudge, dict) and nudge.get("reason"))
    ):
        next_state["consecutive_freeze"] = 0
        next_state["consecutive_unresponsive"] = 0
        next_state["consecutive_stalled_busy"] = 0
        return {"action": "noop", "reason": "startup_grace", "state": next_state}

    ax_timeouts = int((daemon_ping or {}).get("ax_consecutive_timeouts") or 0)
    is_wedged = bool(proc.get("overloaded")) and ax_timeouts >= int(cfg["freeze_ax_timeouts"])
    if is_wedged:
        next_state["consecutive_freeze"] = int(next_state.get("consecutive_freeze", 0)) + 1
    else:
        next_state["consecutive_freeze"] = 0

    is_fd_critical = (
        (open_fds is not None and int(open_fds) >= int(cfg["fd_emergency_threshold"]))
        or int(emfile_errors) > 0
    )
    if is_fd_critical:
        next_state["consecutive_fd_critical"] = int(next_state.get("consecutive_fd_critical", 0)) + 1
    else:
        next_state["consecutive_fd_critical"] = 0

    health_status = (daemon_health or {}).get("status")
    last_action_status = str((daemon_ping or {}).get("last_action_status") or "")
    last_action_ms = int((daemon_ping or {}).get("last_action_ms") or 0)
    ax_backoff_s = float((daemon_ping or {}).get("ax_backoff_s") or 0.0)
    stalled_statuses = {"helper_busy", "sidebar_waiting", "helper_timeout", "ui_deadline"}

    is_unresponsive = health_status == "app_unresponsive"
    if is_unresponsive:
        next_state["consecutive_unresponsive"] = int(next_state.get("consecutive_unresponsive", 0)) + 1
    elif bool(proc.get("overloaded")) and (
        last_action_status in stalled_statuses or ax_backoff_s > 0.0 or ax_timeouts > 0
    ):
        # A single lucky probe during a sustained overloaded/UI-deadline storm should decay,
        # not wipe the unresponsive counter back to 0.
        next_state["consecutive_unresponsive"] = max(0, int(next_state.get("consecutive_unresponsive", 0)) - 1)
    else:
        next_state["consecutive_unresponsive"] = 0

    is_stalled_busy = bool(proc.get("overloaded")) and (
        (last_action_status in stalled_statuses
         and last_action_ms >= int(cfg["stalled_busy_action_ms"]))
        or ax_timeouts >= 2
    )
    if is_stalled_busy:
        next_state["consecutive_stalled_busy"] = int(next_state.get("consecutive_stalled_busy", 0)) + 1
    else:
        next_state["consecutive_stalled_busy"] = 0

    last_restart_at = float(next_state.get("last_restart_at", 0.0))
    elapsed_since_restart = (now - last_restart_at) if last_restart_at > 0 else float("inf")
    consec_emerg = int(next_state.get("consecutive_emergency_restarts", 0))
    emergency_cd = float(
        cfg["emergency_backoff_cooldown_s"] if consec_emerg >= 2 else cfg["emergency_cooldown_s"]
    )
    preventive_cd = float(cfg["cooldown_s"])
    is_any_emergency_signal = is_unresponsive or is_wedged or is_fd_critical or is_stalled_busy
    if (
        last_restart_at > 0
        and not is_any_emergency_signal
        and elapsed_since_restart >= max(emergency_cd, 600.0)
    ):
        next_state["consecutive_emergency_restarts"] = 0
        consec_emerg = 0

    is_maclator = str(proc.get("launcher") or "native") == "maclator"
    protected_window = ax_backoff_s > 0.0 or (is_maclator and active_task_count > 0)

    def _defer_protected(trigger_reason):
        return {
            "action": "defer",
            "reason": "active_task_or_ax_backoff",
            "deferred_trigger": trigger_reason,
            "active_tasks": active_task_count,
            "ax_backoff_s": ax_backoff_s,
            "launcher": proc.get("launcher", "native"),
            "state": next_state,
        }

    def _emergency_restart(reason, detail, *, allow_in_protected=False):
        if last_restart_at > 0 and elapsed_since_restart < emergency_cd:
            return {
                "action": "noop",
                "reason": "cooldown",
                "cooldown_remaining_s": round(emergency_cd - elapsed_since_restart, 1),
                "state": next_state,
            }
        if protected_window and not allow_in_protected:
            return _defer_protected(reason)
        next_state["consecutive_freeze"] = 0
        next_state["consecutive_fd_critical"] = 0
        next_state["consecutive_unresponsive"] = 0
        next_state["consecutive_stalled_busy"] = 0
        next_state["consecutive_idle_high_cpu"] = 0
        next_state["attr_graph_cycles"] = 0
        next_state["consecutive_emergency_restarts"] = consec_emerg + 1
        next_state["last_restart_kind"] = "emergency"
        next_state["last_restart_at"] = now
        next_state["last_reason"] = reason
        next_state["restart_count"] = int(next_state.get("restart_count", 0)) + 1
        return {
            "action": "restart",
            "reason": reason,
            "detail": detail,
            "state": next_state,
        }

    daemon_ax_error = (daemon_health or {}).get("ax_error")
    if daemon_ax_error is None:
        daemon_ax_error = (daemon_ping or {}).get("ax_error")
    try:
        daemon_ax_error = int(daemon_ax_error) if daemon_ax_error is not None else None
    except (TypeError, ValueError):
        daemon_ax_error = None
    is_daemon_binary_stale = bool(
        daemon_binary_stale
        or (daemon_ping or {}).get("binary_stale")
        or (daemon_health or {}).get("binary_stale")
    )
    last_daemon_restart_at = float(next_state.get("last_daemon_restart_at", 0.0))
    elapsed_since_daemon_restart = (now - last_daemon_restart_at) if last_daemon_restart_at > 0 else float("inf")
    daemon_cd = float(cfg.get("daemon_restart_cooldown_s", 60.0))

    def _restart_daemon(reason, detail):
        if last_daemon_restart_at > 0 and elapsed_since_daemon_restart < daemon_cd:
            return {
                "action": "noop",
                "reason": "daemon_restart_cooldown",
                "cooldown_remaining_s": round(daemon_cd - elapsed_since_daemon_restart, 1),
                "state": next_state,
            }
        next_state["consecutive_freeze"] = 0
        next_state["consecutive_unresponsive"] = 0
        next_state["consecutive_stalled_busy"] = 0
        next_state["consecutive_emergency_restarts"] = 0
        next_state["last_daemon_restart_at"] = now
        next_state["last_reason"] = reason
        return {
            "action": "restart_daemon",
            "reason": reason,
            "detail": detail,
            "state": next_state,
        }

    # Trigger B0: explicit on-demand emergency nudge from server/daemon
    if isinstance(nudge, dict) and nudge.get("reason"):
        if send_lock_held:
            return _defer_protected("emergency_nudge")
        return _emergency_restart(
            "emergency_nudge",
            f"nudge_reason={nudge.get('reason')} ax_timeouts={ax_timeouts} health={health_status}",
            allow_in_protected=not is_maclator,
        )

    # Trigger B0.5: BridgeDaemon binary was overwritten on disk and its AX IPC is failing.
    # Restart BridgeDaemon instead of killing a healthy Gemini.app.
    if is_daemon_binary_stale and (is_unresponsive or ax_timeouts >= 2 or daemon_ax_error == -25204):
        return _restart_daemon(
            "daemon_binary_stale",
            f"health={health_status} ax_timeouts={ax_timeouts} ax_error={daemon_ax_error}",
        )

    hard_freeze_override_ticks = int(cfg["hard_freeze_override_ticks"])
    sustained_unresponsive_override = (
        bool(proc.get("overloaded"))
        and next_state["consecutive_unresponsive"] >= hard_freeze_override_ticks
    )
    sustained_hard_deadlock = (
        (
            next_state["consecutive_freeze"] >= hard_freeze_override_ticks
            and next_state["consecutive_unresponsive"] >= hard_freeze_override_ticks
        )
        or sustained_unresponsive_override
    )

    # Trigger B1: sustained hard UI freeze (overloaded + consecutive AX IPC timeouts)
    if next_state["consecutive_freeze"] >= int(cfg["freeze_consecutive_ticks"]):
        return _emergency_restart(
            "emergency_freeze",
            (
                f"cpu={proc.get('cpu_percent')}% rss={proc.get('rss_mb')}MB "
                f"uptime={proc.get('uptime_hours')}h ax_timeouts={ax_timeouts}"
            ),
            allow_in_protected=sustained_hard_deadlock,
        )

    # Trigger B2: FD exhaustion / EMFILE (only bypasses protected window on active EMFILE crashes)
    if next_state["consecutive_fd_critical"] >= int(cfg["fd_emergency_consecutive_ticks"]):
        return _emergency_restart(
            "emergency_fd_exhaustion",
            (
                f"fds={open_fds} emfile={emfile_errors} "
                f"cpu={proc.get('cpu_percent')}% rss={proc.get('rss_mb')}MB uptime={proc.get('uptime_hours')}h"
            ),
            allow_in_protected=(int(emfile_errors) > 0),
        )

    # Trigger B3: sustained app_unresponsive from BridgeDaemon health probe
    if next_state["consecutive_unresponsive"] >= int(cfg["unresponsive_consecutive_ticks"]):
        if (
            consec_emerg >= 2
            and next_state.get("last_reason") == "emergency_unresponsive"
            and not bool(proc.get("overloaded"))
            and (daemon_ax_error == -25204 or daemon_ax_error is None)
        ):
            return _restart_daemon(
                "daemon_ax_broken",
                (
                    f"health={health_status} consec_emerg={consec_emerg} "
                    f"ax_error={daemon_ax_error} cpu={proc.get('cpu_percent')}%"
                ),
            )
        return _emergency_restart(
            "emergency_unresponsive",
            (
                f"health={health_status} fds={open_fds} "
                f"cpu={proc.get('cpu_percent')}% rss={proc.get('rss_mb')}MB uptime={proc.get('uptime_hours')}h"
            ),
            allow_in_protected=sustained_hard_deadlock,
        )

    # Trigger B4: overloaded Gemini/maclator stuck in stalled busy loop
    if next_state["consecutive_stalled_busy"] >= int(cfg["stalled_busy_consecutive_ticks"]):
        return _emergency_restart(
            "emergency_stalled_ui",
            (
                f"cpu={proc.get('cpu_percent')}% rss={proc.get('rss_mb')}MB uptime={proc.get('uptime_hours')}h "
                f"last_action_status={last_action_status} last_action_ms={last_action_ms}"
            ),
            allow_in_protected=(
                sustained_hard_deadlock
                or next_state["consecutive_stalled_busy"] >= hard_freeze_override_ticks
            ),
        )

    # Trigger A: preventive idle rotation before memory/FD/XPC/AttributeGraph accumulation degrades UI
    if last_restart_at > 0 and elapsed_since_restart < preventive_cd:
        return {
            "action": "noop",
            "reason": "cooldown",
            "cooldown_remaining_s": round(preventive_cd - elapsed_since_restart, 1),
            "state": next_state,
        }
    uptime = proc.get("uptime_hours")
    rss_mb = float(proc.get("rss_mb") or 0.0)
    cpu_pct = float(proc.get("cpu_percent") or 0.0)
    ui_busy = bool((daemon_ping or {}).get("ui_busy"))
    queued = int((daemon_ping or {}).get("queued") or 0)
    sidebar_running = int(sidebar_running_count or 0)
    is_bridge_idle = (
        active_task_count == 0
        and sidebar_running == 0
        and not ui_busy
        and queued == 0
        and ax_backoff_s <= 0.0
    )

    if (
        is_bridge_idle
        and uptime is not None
        and uptime >= cfg["idle_cpu_min_uptime_hours"]
        and cpu_pct >= cfg["idle_cpu_rotate_pct"]
    ):
        next_state["consecutive_idle_high_cpu"] = int(next_state.get("consecutive_idle_high_cpu", 0)) + 1
    else:
        next_state["consecutive_idle_high_cpu"] = 0

    aged = uptime is not None and uptime >= cfg["max_uptime_hours"]
    is_maclator = proc.get("launcher") == "maclator"
    explicit_rss_override = bool(os.environ.get("GEMINI_WATCHDOG_RSS_ROTATE_MB")) or (
        policy is not None
        and "rss_rotate_mb" in policy
        and "maclator_rss_rotate_mb" not in policy
    )
    rss_limit_mb = cfg["rss_rotate_mb"] if (not is_maclator or explicit_rss_override) else cfg["maclator_rss_rotate_mb"]
    bloated = uptime is not None and uptime >= cfg["rss_rotate_min_uptime_hours"] and rss_mb >= rss_limit_mb
    fd_bloated = open_fds is not None and int(open_fds) >= int(cfg["fd_rotate_threshold"])
    attr_graph_storm = (
        uptime is not None
        and uptime >= cfg["attr_graph_min_uptime_hours"]
        and cpu_pct >= cfg["attr_graph_min_cpu"]
        and int(attr_graph_cycles) >= int(cfg["attr_graph_cycle_rotate"])
    )
    idle_high_cpu = next_state["consecutive_idle_high_cpu"] >= int(cfg["idle_cpu_consecutive_ticks"])
    if not (aged or bloated or fd_bloated or attr_graph_storm or idle_high_cpu):
        next_state["consecutive_bridge_busy_defer"] = 0
        return {"action": "noop", "reason": "healthy", "state": next_state}

    busy_override_tag = ""
    if not is_bridge_idle:
        next_state["consecutive_bridge_busy_defer"] = int(next_state.get("consecutive_bridge_busy_defer", 0)) + 1
        hard_rss_limit = float(cfg.get("maclator_rss_hard_rotate_mb") or 2800.0)
        override_ticks = int(cfg.get("bridge_busy_defer_override_ticks") or 10)
        wal_quiet_min = float(cfg.get("wal_quiet_seconds_for_override") or 30.0)
        hard_rss_breach = is_maclator and rss_mb >= hard_rss_limit
        prolonged_defer = next_state["consecutive_bridge_busy_defer"] >= override_ticks
        four_gates_safe = (
            bool(sidebar_window_found)
            and sidebar_running == 0
            and not bool(send_lock_held)
            and not bool(ui_busy)
            and queued == 0
            and ax_backoff_s <= 0.0
            and wal_quiet_seconds is not None
            and float(wal_quiet_seconds) >= wal_quiet_min
        )
        if (hard_rss_breach or prolonged_defer) and four_gates_safe:
            busy_override_tag = "hard_rss" if hard_rss_breach else "prolonged_defer"
        else:
            return {
                "action": "defer",
                "reason": "bridge_busy",
                "active_tasks": active_task_count,
                "sidebar_running": sidebar_running,
                "sidebar_window_found": bool(sidebar_window_found),
                "wal_quiet_seconds": wal_quiet_seconds,
                "send_lock_held": bool(send_lock_held),
                "consecutive_bridge_busy_defer": next_state["consecutive_bridge_busy_defer"],
                "ui_busy": ui_busy,
                "queued": queued,
                "state": next_state,
            }
    else:
        next_state["consecutive_bridge_busy_defer"] = 0

    if frontmost_gemini and (idle_seconds is None or idle_seconds < cfg["frontmost_idle_s"]):
        return {
            "action": "defer",
            "reason": "user_active_in_gemini",
            "idle_seconds": idle_seconds,
            "state": next_state,
        }

    reason = (
        "idle_rotation_uptime" if aged
        else ("idle_rotation_memory" if bloated
              else ("idle_rotation_fd_leak" if fd_bloated
                    else ("idle_rotation_attr_graph_cycle" if attr_graph_storm else "idle_rotation_high_cpu")))
    )
    next_state["last_restart_at"] = now
    next_state["last_restart_kind"] = "preventive"
    next_state["consecutive_emergency_restarts"] = 0
    next_state["last_reason"] = reason
    next_state["restart_count"] = int(next_state.get("restart_count", 0)) + 1
    next_state["attr_graph_cycles"] = 0
    next_state["consecutive_idle_high_cpu"] = 0
    next_state["consecutive_fd_critical"] = 0
    next_state["consecutive_unresponsive"] = 0
    next_state["consecutive_bridge_busy_defer"] = 0
    override_suffix = f" busy_override={busy_override_tag} wal_quiet_s={wal_quiet_seconds}" if busy_override_tag else ""
    return {
        "action": "restart",
        "reason": reason,
        "detail": (
            f"cpu={cpu_pct}% rss={rss_mb}MB fds={open_fds} uptime={uptime}h "
            f"attr_graph_cycles={attr_graph_cycles} idle_high_cpu_ticks={state.get('consecutive_idle_high_cpu', 0) + (1 if idle_high_cpu else 0)}"
            f"{override_suffix}"
        ),
        "state": next_state,
    }


def vacuum_state_path():
    return server.SUPPORT / "watchdog-vacuum.json"


def _load_vacuum_stamps(path=None):
    target = Path(path) if path else vacuum_state_path()
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_vacuum_stamps(stamps, path=None):
    target = Path(path) if path else vacuum_state_path()
    _atomic_write_text(target, json.dumps(stamps, indent=2, sort_keys=True) + "\n")


def _parse_version_tuple(raw):
    if not raw:
        return None
    parts = re.findall(r"\d+", str(raw))
    if not parts:
        return None
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def _detect_installed_gemini_version(app_path=GEMINI_APP_PATH, native_plist=None):
    """Detect the active Gemini.app CFBundleShortVersionString (preferring maclator bundle if configured)."""
    candidates = []
    plist_file = Path(native_plist) if native_plist else (Path.home() / "Library/LaunchAgents/local.gemini.native.plist")
    if plist_file.is_file():
        try:
            with plist_file.open("rb") as fh:
                agent = plistlib.load(fh)
            for arg in agent.get("ProgramArguments") or []:
                s = str(arg)
                marker = "/Contents/MacOS/"
                if marker in s and ".app" in s:
                    bundle = Path(s.split(marker, 1)[0])
                    if bundle.is_dir():
                        candidates.append(bundle)
        except Exception:
            pass
    if app_path:
        candidates.append(Path(app_path))
    for bundle in candidates:
        info = bundle / "Contents/Info.plist"
        if info.is_file():
            try:
                with info.open("rb") as fh:
                    pl = plistlib.load(fh)
                ver = pl.get("CFBundleShortVersionString") or pl.get("CFBundleVersion")
                if ver:
                    return str(ver)
            except Exception:
                pass
    return None


def cleanup_gemini_caches(
    *,
    caches_root=None,
    support_root=None,
    installed_version=None,
    policy=None,
    now=None,
):
    """Safely prune stale Gemini.app MetricKit logs, old Crashpad dumps, and already-installed update DMGs."""
    c_root = Path(caches_root) if caches_root else (Path.home() / "Library/Caches/com.google.GeminiMacOS")
    s_root = Path(support_root) if support_root else (Path.home() / "Library/Application Support/com.google.GeminiMacOS")
    cfg = {**DEFAULT_POLICY, **(load_policy() if policy is None else policy)}
    max_age_s = max(0.0, float(cfg.get("cache_cleanup_max_age_days") or 7.0)) * 86400.0
    keep_perf = max(0, int(cfg.get("cache_cleanup_keep_perf_logs") if cfg.get("cache_cleanup_keep_perf_logs") is not None else 5))
    now_ts = time.time() if now is None else float(now)
    removed_files = 0
    freed_bytes = 0

    perf_dir = c_root / "PerformanceLogs"
    if perf_dir.is_dir():
        try:
            perf_files = sorted(
                (p for p in perf_dir.glob("*.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in perf_files[keep_perf:]:
                try:
                    st = p.stat()
                    if (now_ts - st.st_mtime) >= max_age_s:
                        p.unlink()
                        removed_files += 1
                        freed_bytes += st.st_size
                except OSError:
                    pass
        except OSError:
            pass

    crash_dir = s_root / "Crashpad" / "completed"
    if crash_dir.is_dir():
        try:
            for p in crash_dir.glob("*.dmp"):
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                    if (now_ts - st.st_mtime) >= max_age_s:
                        p.unlink()
                        removed_files += 1
                        freed_bytes += st.st_size
                except OSError:
                    pass
        except OSError:
            pass

    updates_dir = c_root / "Updates"
    active_ver = installed_version if installed_version is not None else _detect_installed_gemini_version()
    active_tuple = _parse_version_tuple(active_ver)
    if updates_dir.is_dir() and active_tuple is not None:
        try:
            for ver_dir in updates_dir.iterdir():
                if not ver_dir.is_dir():
                    continue
                ver_tuple = _parse_version_tuple(ver_dir.name)
                if ver_tuple is None or ver_tuple > active_tuple:
                    continue
                dmg = ver_dir / "update.dmg"
                if dmg.is_file():
                    try:
                        sz = dmg.stat().st_size
                        dmg.unlink()
                        removed_files += 1
                        freed_bytes += sz
                    except OSError:
                        pass
                try:
                    if not any(ver_dir.iterdir()):
                        ver_dir.rmdir()
                except OSError:
                    pass
        except OSError:
            pass

    if removed_files > 0:
        log_line(f"CACHE_CLEANUP removed_files={removed_files} freed_mb={freed_bytes / (1024 * 1024):.2f}")
    return {"removed_files": removed_files, "freed_bytes": freed_bytes}


def _prune_persistent_history_and_vacuum(db_path, *, keep_rows, min_rows):
    """Offline CoreData/SwiftData ATRANSACTION/ACHANGE history prune + VACUUM with atomic backup/rollback."""
    prev_size = db_path.stat().st_size
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "ATRANSACTION" not in tables or "ACHANGE" not in tables:
            return {"pruned": False, "reason": "no_history_tables"}
        tx_count = int(conn.execute("SELECT count(*) FROM ATRANSACTION").fetchone()[0] or 0)
        if tx_count < min_rows or tx_count <= keep_rows:
            return {"pruned": False, "reason": "below_threshold", "tx_count": tx_count}
        cutoff_row = conn.execute(
            "SELECT Z_PK FROM ATRANSACTION ORDER BY Z_PK DESC LIMIT 1 OFFSET ?",
            (keep_rows,),
        ).fetchone()
        if not cutoff_row or cutoff_row[0] is None:
            return {"pruned": False, "reason": "no_cutoff", "tx_count": tx_count}
        cutoff_pk = int(cutoff_row[0])
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        if ckpt and int(ckpt[0] or 0) != 0:
            return {"pruned": False, "reason": "wal_busy"}
    finally:
        conn.close()

    free_bytes = shutil.disk_usage(db_path.parent).free
    required_free = int(prev_size * 3.0)
    if free_bytes < required_free:
        return {
            "pruned": False,
            "reason": "low_disk_space",
            "free_mb": free_bytes / (1024 * 1024),
            "need_mb": required_free / (1024 * 1024),
        }

    bak_path = db_path.with_name(db_path.name + ".pre-prune.bak")
    shutil.copy2(db_path, bak_path)
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE;")
        del_changes = conn.execute("DELETE FROM ACHANGE WHERE ZTRANSACTIONID <= ?", (cutoff_pk,)).rowcount
        del_tx = conn.execute("DELETE FROM ATRANSACTION WHERE Z_PK <= ?", (cutoff_pk,)).rowcount
        conn.execute("COMMIT;")
        conn.execute("VACUUM;")
        chk = conn.execute("PRAGMA quick_check(1);").fetchone()
        if not chk or chk[0] != "ok":
            raise sqlite3.DatabaseError(f"quick_check failed: {chk}")
        kept_tx = int(conn.execute("SELECT count(*) FROM ATRANSACTION").fetchone()[0] or 0)
        conn.close()
        conn = None
        bak_path.unlink(missing_ok=True)
        new_size = db_path.stat().st_size
        return {
            "pruned": True,
            "deleted_tx": del_tx,
            "deleted_changes": del_changes,
            "kept_tx": kept_tx,
            "prev_mb": prev_size / (1024 * 1024),
            "new_mb": new_size / (1024 * 1024),
        }
    except Exception as exc:
        if conn is not None:
            try:
                conn.execute("ROLLBACK;")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        if bak_path.is_file():
            for sidecar_suffix in ("-wal", "-shm"):
                try:
                    Path(str(db_path) + sidecar_suffix).unlink(missing_ok=True)
                except OSError:
                    pass
            os.replace(bak_path, db_path)
        return {"pruned": False, "reason": "restored_on_error", "err": str(exc)}


def maintain_offline_chat_store(
    min_wal_bytes=1024 * 1024,
    *,
    cache_root=None,
    policy=None,
    now=None,
    stamp_path=None,
):
    """Safely checkpoint ChatInfo2.store WAL, prune bloated CoreData history, and VACUUM while Gemini.app is stopped."""
    root = Path(cache_root) if cache_root else (Path.home() / "Library/Caches/com.google.GeminiMacOS/Gemini")
    if not root.is_dir():
        return
    cfg = {**DEFAULT_POLICY, **(load_policy() if policy is None else policy)}
    vacuum_min_mb = float(cfg.get("vacuum_min_mb") or 0.0)
    vacuum_interval_s = max(0.0, float(cfg.get("vacuum_interval_days") or 7.0)) * 86400.0
    prune_min_rows = int(cfg.get("history_prune_min_rows") or 0)
    prune_keep_rows = max(1, int(cfg.get("history_keep_rows") or 5000))
    prune_interval_s = max(0.0, float(cfg.get("history_prune_interval_days") or 1.0)) * 86400.0
    now_ts = time.time() if now is None else float(now)
    stamps = _load_vacuum_stamps(stamp_path) if (vacuum_min_mb > 0.0 or prune_min_rows > 0) else {}
    stamps_dirty = False

    for db_path in root.glob("*/ChatInfo2.store"):
        wal_path = Path(str(db_path) + "-wal")
        try:
            if wal_path.is_file() and wal_path.stat().st_size >= min_wal_bytes:
                prev_mb = wal_path.stat().st_size / (1024 * 1024)
                conn = sqlite3.connect(str(db_path), timeout=2.0)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                finally:
                    conn.close()
                new_mb = wal_path.stat().st_size / (1024 * 1024) if wal_path.is_file() else 0.0
                log_line(f"WAL_CHECKPOINT path={db_path} prev_wal_mb={prev_mb:.2f} new_wal_mb={new_mb:.2f}")
        except Exception as exc:
            log_line(f"WAL_CHECKPOINT_SKIP path={db_path} err={exc}")

        if not db_path.is_file():
            continue

        pruned_and_vacuumed = False
        if prune_min_rows > 0:
            prune_key = f"prune:{db_path}"
            last_prune = float(stamps.get(prune_key) or 0.0)
            if last_prune <= 0.0 or (now_ts - last_prune) >= prune_interval_s:
                try:
                    res = _prune_persistent_history_and_vacuum(
                        db_path, keep_rows=prune_keep_rows, min_rows=prune_min_rows,
                    )
                    if res.get("pruned"):
                        pruned_and_vacuumed = True
                        stamps[prune_key] = now_ts
                        stamps[str(db_path)] = now_ts
                        stamps_dirty = True
                        log_line(
                            f"SQLITE_HISTORY_PRUNE path={db_path} deleted_tx={res['deleted_tx']} "
                            f"deleted_changes={res['deleted_changes']} kept_tx={res['kept_tx']} "
                            f"prev_mb={res['prev_mb']:.2f} new_mb={res['new_mb']:.2f}"
                        )
                    elif res.get("reason") == "low_disk_space":
                        log_line(
                            f"SQLITE_HISTORY_PRUNE_SKIP path={db_path} reason=low_disk_space "
                            f"free_mb={res['free_mb']:.1f} need_mb={res['need_mb']:.1f}"
                        )
                    elif res.get("reason") == "restored_on_error":
                        log_line(f"SQLITE_HISTORY_PRUNE_RESTORED path={db_path} err={res.get('err')}")
                except Exception as exc:
                    log_line(f"SQLITE_HISTORY_PRUNE_SKIP path={db_path} err={exc}")

        if pruned_and_vacuumed or vacuum_min_mb <= 0.0:
            continue
        try:
            db_size = db_path.stat().st_size
            if db_size < int(vacuum_min_mb * 1024 * 1024):
                continue
            stamp_key = str(db_path)
            last_vacuum = float(stamps.get(stamp_key) or 0.0)
            if last_vacuum > 0.0 and (now_ts - last_vacuum) < vacuum_interval_s:
                continue
            free_bytes = shutil.disk_usage(db_path.parent).free
            required_free = int(db_size * 2.5)
            if free_bytes < required_free:
                log_line(
                    f"SQLITE_VACUUM_SKIP path={db_path} reason=low_disk_space "
                    f"free_mb={free_bytes / (1024 * 1024):.1f} need_mb={required_free / (1024 * 1024):.1f}"
                )
                continue
            prev_db_mb = db_size / (1024 * 1024)
            conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("VACUUM;")
            finally:
                conn.close()
            new_db_mb = db_path.stat().st_size / (1024 * 1024)
            stamps[stamp_key] = now_ts
            stamps_dirty = True
            log_line(f"SQLITE_VACUUM path={db_path} prev_mb={prev_db_mb:.2f} new_mb={new_db_mb:.2f}")
        except Exception as exc:
            log_line(f"SQLITE_VACUUM_SKIP path={db_path} err={exc}")

    if stamps_dirty:
        try:
            _save_vacuum_stamps(stamps, stamp_path)
        except OSError as exc:
            log_line(f"SQLITE_VACUUM_STAMP_ERR err={exc}")


def restart_gemini(pid, launcher="native", app_path=GEMINI_APP_PATH, *, reason="restart"):
    """Gracefully terminate Gemini.app and relaunch it (native or maclator LaunchAgent)."""
    native_plist = Path.home() / "Library/LaunchAgents/local.gemini.native.plist"
    is_maclator = launcher == "maclator" or (native_plist.is_file() and not Path(app_path).exists())
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/local.gemini.native"
    if is_maclator:
        # Bootout first so KeepAlive (SuccessfulExit=false) does not respawn mid-WAL-checkpoint.
        subprocess.run(
            ["/bin/launchctl", "bootout", service],
            check=False, capture_output=True, timeout=15,
        )
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.25)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
    write_restarting_marker(reason, phase="maintaining_store", expected_seconds=25.0)
    maintain_offline_chat_store()
    write_restarting_marker(reason, phase="restarting", expected_seconds=25.0)
    time.sleep(1.0)
    if is_maclator:
        boot = subprocess.run(
            ["/bin/launchctl", "bootstrap", domain, str(native_plist)],
            check=False, capture_output=True, text=True, timeout=15,
        )
        if boot.returncode != 0:
            err = (getattr(boot, "stderr", "") or "").strip()
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace").strip()
            log_line(f"BOOTSTRAP_FAILED rc={boot.returncode} stderr={err!r}; retrying once")
            time.sleep(0.5)
            boot = subprocess.run(
                ["/bin/launchctl", "bootstrap", domain, str(native_plist)],
                check=False, capture_output=True, text=True, timeout=15,
            )
        if boot.returncode != 0:
            err = (getattr(boot, "stderr", "") or "").strip()
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace").strip()
            log_line(f"BOOTSTRAP_RETRY_FAILED rc={boot.returncode} stderr={err!r}; falling back to kickstart")
            subprocess.run(
                ["/bin/launchctl", "kickstart", "-k", service],
                check=False, capture_output=True, timeout=15,
            )
        return
    desktop_service = f"{domain}/local.gemini-desktop.app"
    desktop_plist = Path.home() / "Library/LaunchAgents/local.gemini-desktop.app.plist"
    if desktop_plist.is_file():
        subprocess.run(
            ["/bin/launchctl", "kickstart", desktop_service],
            check=False, capture_output=True, timeout=15,
        )
        return
    subprocess.run(["/usr/bin/open", "-g", "-a", app_path], check=False, timeout=10)


BRIDGE_DAEMON_BINARY = server.HELPER / "Contents/MacOS/GeminiDesktopBridge"
BRIDGE_DAEMON_LABELS = (
    "local.gemini-desktop-bridge.native",
    "local.gemini-desktop-bridge.allow",
)


def count_sidebar_running(sidebar_status=None):
    """Count conversations currently marked running/generating in BridgeDaemon sidebar-status."""
    sb = sidebar_status if isinstance(sidebar_status, dict) else (server.invoke_daemon("sidebar-status", 2) or {})
    if sb.get("status") != "ready":
        return 0
    entries = sb.get("entries") or []
    return sum(
        1 for e in entries
        if isinstance(e, dict) and str(e.get("status") or "").lower() in {"running", "generating"}
    )


def chat_store_wal_quiet_seconds(cache_root=None, *, now=None):
    """Return seconds since the most recent ChatInfo2.store(-wal) write, or None if unreadable."""
    root = Path(cache_root) if cache_root else (Path.home() / "Library/Caches/com.google.GeminiMacOS/Gemini")
    if not root.is_dir():
        return None
    now_ts = time.time() if now is None else float(now)
    latest_mtime = None
    try:
        for db_path in root.glob("*/ChatInfo2.store"):
            wal_path = Path(str(db_path) + "-wal")
            target = wal_path if wal_path.is_file() else db_path
            try:
                mtime = target.stat().st_mtime
                if latest_mtime is None or mtime > latest_mtime:
                    latest_mtime = mtime
            except OSError:
                pass
    except OSError:
        return None
    if latest_mtime is None:
        return None
    return round(max(0.0, now_ts - latest_mtime), 1)


def send_window_lock_held(support_dir=None):
    """Return True if send-window.lock is currently held by an active submit/send operation."""
    target = (Path(support_dir) if support_dir else server.SUPPORT) / "send-window.lock"
    if not target.exists():
        return False
    try:
        return bool(server.lock_is_held(target))
    except Exception:
        return True


def is_bridge_daemon_binary_stale(daemon_ping, binary_path=None):
    """Return True if BridgeDaemon reports binary_stale or its on-disk binary is newer than the running process."""
    if isinstance(daemon_ping, dict) and daemon_ping.get("binary_stale"):
        return True
    pid = (daemon_ping or {}).get("pid") if isinstance(daemon_ping, dict) else None
    if not pid:
        return False
    target = Path(binary_path) if binary_path else BRIDGE_DAEMON_BINARY
    try:
        if not target.is_file():
            return False
        mtime = target.stat().st_mtime
        out = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(int(pid))],
            check=True, capture_output=True, text=True, timeout=3,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout.strip()
        if not out:
            return False
        started = datetime.strptime(out, "%a %b %d %H:%M:%S %Y").timestamp()
        return mtime > started + 2.0
    except Exception:
        return False


def restart_bridge_daemon(daemon_pid=None):
    """Restart BridgeDaemon via launchctl kickstart -k across known labels (falling back to SIGTERM)."""
    uid = os.getuid()
    for label in BRIDGE_DAEMON_LABELS:
        service = f"gui/{uid}/{label}"
        proc = subprocess.run(
            ["/bin/launchctl", "kickstart", "-k", service],
            check=False, capture_output=True, text=True, timeout=15,
        )
        if proc.returncode == 0:
            return True
    if daemon_pid:
        try:
            os.kill(int(daemon_pid), signal.SIGTERM)
            return True
        except ProcessLookupError:
            return True
        except OSError:
            pass
    return False


def maybe_refresh_model_catalog(*, policy=None, now=None):
    """Refresh task model_catalog during idle ticks when missing, stale, or after Gemini.app version change."""
    cfg = policy or load_policy()
    now_ts = time.time() if now is None else float(now)
    interval_s = max(300.0, float(cfg.get("model_catalog_refresh_interval_hours", 6.0)) * 3600.0)
    record = server.read_model_catalog_record("task")
    models = record.get("models") if isinstance(record, dict) else None
    updated_at = float(record.get("updated_at") or 0.0) if isinstance(record, dict) else 0.0
    recorded_ver = str(record.get("app_version") or "").strip() if isinstance(record, dict) else ""
    current_ver = server._gemini_app_version() or ""

    reason = None
    if not models:
        reason = "empty"
    elif updated_at <= 0.0 or (now_ts - updated_at) >= interval_s:
        reason = "stale"
    elif current_ver and recorded_ver != current_ver:
        reason = f"app_version_changed:{recorded_ver or 'none'}->{current_ver}"
    if not reason:
        return {"status": "fresh"}

    stamps = _load_vacuum_stamps()
    last_attempt = float(stamps.get("model_catalog_attempt") or 0.0)
    if (now_ts - last_attempt) < 1800.0:
        return {"status": "cooldown", "reason": reason}
    stamps["model_catalog_attempt"] = now_ts
    _save_vacuum_stamps(stamps)

    prev_labels = [m.get("label") for m in (models or []) if isinstance(m, dict)]
    res = server.refresh_model_catalog("task", timeout_seconds=35)
    if res.get("status") == "ready":
        new_labels = [m.get("label") for m in (res.get("models") or []) if isinstance(m, dict)]
        changed = prev_labels != new_labels
        log_line(
            f"MODEL_CATALOG_REFRESHED reason={reason} changed={str(changed).lower()} "
            f"count={len(new_labels)} labels={json.dumps(new_labels, ensure_ascii=False)}"
        )
    else:
        log_line(f"MODEL_CATALOG_REFRESH_DEFERRED reason={reason} status={res.get('status')}")
    return res


def run_once(*, dry_run=False, verbose=False):
    if STOP_FILE.exists():
        return {"action": "noop", "reason": "paused_by_stop_file"}
    lock_fh = None
    if not dry_run:
        lock_path = server.SUPPORT / "watchdog.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            return {"action": "noop", "reason": "already_running"}
    try:
        return _run_once_impl(dry_run=dry_run, verbose=verbose)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def _run_once_impl(*, dry_run=False, verbose=False):
    proc = doctor.check_gemini_process()
    daemon_ping = server.invoke_daemon("ping", 2) or {}
    daemon_health = (server.invoke_daemon("health", 5) or {}) if proc.get("running") else {}
    sidebar_status = (server.invoke_daemon("sidebar-status", 2) or {}) if proc.get("running") else {}
    sidebar_running_count = count_sidebar_running(sidebar_status) if proc.get("running") else 0
    sidebar_window_found = bool(sidebar_status.get("status") == "ready" and sidebar_status.get("window_found"))
    daemon_binary_stale = is_bridge_daemon_binary_stale(daemon_ping)
    open_fds = count_open_fds(int(proc["pid"])) if proc.get("running") and proc.get("pid") else None
    tasks = doctor.check_tasks_and_events(limit_events=0)
    active_count = len(tasks.get("active_tasks") or [])
    frontmost = is_gemini_frontmost() if proc.get("running") else False
    idle_s = hid_idle_seconds() if frontmost else None
    prev_state = load_state()
    now = time.time()
    wal_quiet_s = chat_store_wal_quiet_seconds(now=now) if proc.get("running") else None
    send_lock = send_window_lock_held() if proc.get("running") else False
    policy = load_policy()
    new_cycles, new_emfile, new_offset = scan_maclator_log_signals(prev_state.get("attr_graph_log_offset", 0))
    total_cycles = int(prev_state.get("attr_graph_cycles", 0)) + new_cycles
    prev_state["attr_graph_log_offset"] = new_offset
    nudge = None if dry_run else peek_nudge(now=now)
    decision = evaluate_watchdog(
        proc, daemon_ping, active_count, frontmost, idle_s, prev_state, now,
        policy=policy, attr_graph_cycles=total_cycles,
        open_fds=open_fds, emfile_errors=new_emfile, daemon_health=daemon_health, nudge=nudge,
        sidebar_running_count=sidebar_running_count, daemon_binary_stale=daemon_binary_stale,
        sidebar_window_found=sidebar_window_found, wal_quiet_seconds=wal_quiet_s, send_lock_held=send_lock,
    )
    decision["gemini_process"] = proc
    decision["open_fds"] = open_fds
    decision["emfile_errors"] = new_emfile
    decision["sidebar_running_count"] = sidebar_running_count
    decision["sidebar_window_found"] = sidebar_window_found
    decision["wal_quiet_seconds"] = wal_quiet_s
    decision["send_lock_held"] = send_lock
    decision["daemon_binary_stale"] = daemon_binary_stale
    decision["daemon_health_status"] = daemon_health.get("status")
    decision["daemon_ping"] = {
        "status": daemon_ping.get("status"),
        "pid": daemon_ping.get("pid"),
        "allow": daemon_ping.get("allow"),
        "binary_stale": daemon_binary_stale,
        "ui_busy": daemon_ping.get("ui_busy"),
        "queued": daemon_ping.get("queued"),
        "ax_backoff_s": daemon_ping.get("ax_backoff_s"),
        "ax_consecutive_timeouts": daemon_ping.get("ax_consecutive_timeouts"),
    }
    if not dry_run:
        trim_maclator_log()
        try:
            stamps = _load_vacuum_stamps()
            if (now - float(stamps.get("cache_cleanup") or 0.0)) >= 86400.0:
                cleanup_gemini_caches(policy=policy, now=now)
                stamps["cache_cleanup"] = now
                _save_vacuum_stamps(stamps)
        except Exception:
            pass
        if not proc.get("running"):
            maintain_offline_chat_store()
        if (
            proc.get("running")
            and decision["action"] == "noop"
            and not send_lock
            and not daemon_ping.get("ui_busy")
            and (not frontmost or (idle_s is not None and idle_s >= 60.0))
        ):
            try:
                maybe_refresh_model_catalog(policy=policy, now=now)
            except Exception as err:
                log_line(f"MODEL_CATALOG_REFRESH_ERROR err={err}")
        if proc.get("running") and peer_lease is not None:
            try:
                takeover = peer_lease.reconcile_peer_takeovers(
                    server.SUPPORT,
                    sidebar_status=sidebar_status,
                    pin_fn=server.pin_conversation,
                    now=now,
                )
                decision["peer_takeover"] = takeover
                if takeover.get("taken_over"):
                    for entry in takeover["taken_over"]:
                        log_line(
                            f"PEER_TAKEOVER owner={entry.get('owner_node')} "
                            f"task={entry.get('task_id')} conv={entry.get('conversation_id')}"
                        )
                if takeover.get("released"):
                    log_line(f"PEER_TAKEOVER_RELEASED tasks={','.join(takeover['released'])}")
            except Exception as err:
                log_line(f"PEER_TAKEOVER_ERROR err={err}")
        if proc.get("running") and proc.get("pid") and decision["action"] != "restart":
            target_nice = int(policy["target_nice"])
            if ensure_nice(int(proc["pid"]), target_nice=target_nice):
                log_line(f"RENICE pid={proc['pid']} nice=+{target_nice}")
        save_state(decision["state"])
        if nudge is not None and decision["action"] != "restart":
            consume_nudge()
            log_line(
                f"NUDGE_CONSUMED_NO_RESTART action={decision['action']} "
                f"reason={decision.get('reason')} nudge_reason={nudge.get('reason')}"
            )
        if decision["action"] == "restart_daemon":
            log_line(
                f"RESTART_DAEMON daemon_pid={daemon_ping.get('pid')} "
                f"reason={decision['reason']} {decision.get('detail', '')}"
            )
            restart_bridge_daemon(daemon_ping.get("pid"))
            warm_deadline = time.monotonic() + 8.0
            while time.monotonic() < warm_deadline:
                ping_after = server.invoke_daemon("ping", 2) or {}
                if ping_after.get("status") == "ready" and ping_after.get("pid") != daemon_ping.get("pid"):
                    break
                time.sleep(0.5)
            log_line(f"DAEMON_RESTARTED reason={decision['reason']}")
        elif decision["action"] == "restart":
            if nudge is not None and decision.get("reason") == "emergency_nudge":
                consume_nudge()
            log_line(
                f"RESTART pid={proc.get('pid')} launcher={proc.get('launcher', 'native')} "
                f"reason={decision['reason']} {decision.get('detail', '')}"
            )
            write_restarting_marker(decision["reason"], phase="restarting", expected_seconds=25.0)
            try:
                restart_gemini(int(proc["pid"]), launcher=proc.get("launcher", "native"), reason=decision["reason"])
                write_restarting_marker(decision["reason"], phase="warming_up", expected_seconds=15.0)
                decision["state"]["last_relaunch_at"] = time.time()
                save_state(decision["state"])
                warm_deadline = time.monotonic() + 12.0
                while time.monotonic() < warm_deadline:
                    ping_after = server.invoke_daemon("health", 2) or {}
                    if ping_after.get("status") == "ready":
                        break
                    time.sleep(1.0)
            finally:
                clear_restarting_marker()
            log_line(f"RELAUNCHED reason={decision['reason']}")
        elif (
            verbose
            or decision["action"] == "defer"
            or decision["state"].get("consecutive_freeze", 0) > 0
            or decision["state"].get("consecutive_fd_critical", 0) > 0
            or decision["state"].get("consecutive_unresponsive", 0) > 0
        ):
            log_line(
                f"CHECK action={decision['action']} reason={decision['reason']} "
                f"freeze_ticks={decision['state'].get('consecutive_freeze', 0)} "
                f"fd_ticks={decision['state'].get('consecutive_fd_critical', 0)} "
                f"unresponsive_ticks={decision['state'].get('consecutive_unresponsive', 0)} "
                f"fds={open_fds} health={daemon_health.get('status')} "
                f"cpu={proc.get('cpu_percent')} rss={proc.get('rss_mb')} uptime={proc.get('uptime_hours')}"
            )
    return decision


def main(argv=None):
    parser = argparse.ArgumentParser(description="Gemini.app idle-rotation and freeze-recovery watchdog")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without writing state or restarting")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--verbose", action="store_true", help="Log every check even when noop")
    parser.add_argument("--status", action="store_true", help="Show current watchdog state")
    parser.add_argument("--cleanup-caches", action="store_true", help="Safely prune stale Gemini caches (online-safe)")
    args = parser.parse_args(argv)
    if args.cleanup_caches:
        res = cleanup_gemini_caches()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        payload = {
            "paused": STOP_FILE.exists(),
            "state_file": str(state_path()),
            "state": load_state(),
            "gemini_process": doctor.check_gemini_process(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    result = run_once(dry_run=args.dry_run, verbose=args.verbose)
    if args.json or args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
