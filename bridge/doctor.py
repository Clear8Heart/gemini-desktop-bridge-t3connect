#!/usr/bin/env python3
"""Health check, AX contract self-test, and dual-host drift diagnostics for Gemini Desktop Bridge."""

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import statistics
import subprocess
import sys
import time

import acp
import acp_errors
import acp_goal
import remote_acp
import bridge_gate
import server
import state_machine

TRACKED_FILES = (
    "state_machine.py",
    "model_driver.py",
    "bridge_gate.py",
    "daemon_client.py",
    "journal_store.py",
    "model_identity.py",
    "pool_config_sync.py",
    "delivery_receipts.py",
    "bridge_status.py",
    "acp_goal.py",
    "acp_skills.py",
    "acp_errors.py",
    "acp_context.py",
    "acp_watch.py",
    "acp_sync.py",
    "t3_adapter.py",
    "server.py",
    "hot_reload.py",
    "acp_turn_runner.py",
    "acp_t3_bridge.py",
    "pool_router.py",
    "pool_failover.py",
    "acp.py",
    "pool_state.py",
    "pool_transport.py",
    "acp_pool.py",
    "remote_acp.py",
    "doctor.py",
    "api_server.py",
    "gemini_watchdog.py",
    "policy_shim.py",
)


def file_hashes(directory):
    root = Path(directory)
    result = {}
    for name in TRACKED_FILES:
        path = root / name
        if path.is_file():
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        else:
            result[name] = None
    return result


def check_daemon_socket():
    sock_path = server.daemon_socket_path()
    if not sock_path.exists():
        return {"ok": False, "path": str(sock_path), "detail": "bridge.sock not found"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(str(sock_path))
        return {"ok": True, "path": str(sock_path)}
    except OSError as error:
        return {"ok": False, "path": str(sock_path), "detail": str(error)}


def benchmark(samples):
    if not 1 <= samples <= 100:
        raise ValueError("Use between 1 and 100 samples.")
    actions = ("ping", "health")
    statuses = {action: Counter() for action in actions}
    ready_ms = {action: [] for action in actions}
    for iteration in range(samples):
        if iteration:
            time.sleep(1)
        for action in actions:
            start = time.monotonic()
            response = server.invoke_daemon(action, 3)
            elapsed = (time.monotonic() - start) * 1000
            status = (response or {}).get("status", "daemon_unavailable")
            statuses[action][status] += 1
            if status == "ready":
                ready_ms[action].append(elapsed)
    results = {"samples": samples, "ok": True}
    for action in actions:
        values = sorted(ready_ms[action])
        results[action] = {
            "statuses": dict(statuses[action]),
            "ready_p50_ms": round(statistics.median(values), 2) if values else None,
            "ready_p95_ms": round(values[math.ceil(len(values) * 0.95) - 1], 2) if values else None,
        }
        if len(values) != samples:
            results["ok"] = False
    return results


def check_tasks_and_events(limit_events=15):
    now = time.time()
    active_tasks = []
    orphaned_tasks = []
    expired_tasks = []
    recent_events = []
    with server.read_journal() as db:
        if db is None:
            return {"db_exists": False, "active_tasks": [], "orphaned_tasks": [], "expired_tasks": [], "recent_events": []}
        rows = db.execute(
            "SELECT id, item, active FROM task WHERE json_extract(item, '$.status') NOT IN "
            "('completed', 'task_failed', 'not_submitted', 'released', 'timed_out') ORDER BY rowid DESC"
        ).fetchall()
        for task_id, encoded, active in rows:
            item = json.loads(encoded)
            owner_pid = item.get("acp_owner_pid")
            owner_alive = acp._pid_alive(owner_pid) if owner_pid is not None else None
            entry = {
                "task_id": task_id,
                "binding_id": item.get("binding_id"),
                "status": item.get("status"),
                "phase": item.get("phase"),
                "code": item.get("code"),
                "age_s": round(now - item.get("submitted_at", now), 1),
                "liveness_age_s": round(now - item["last_liveness_at"], 1) if item.get("last_liveness_at") else None,
                "owner_pid": owner_pid,
                "owner_alive": owner_alive,
                "detached": bool(item.get("acp_track_detached")),
                "window_title": item.get("window_title"),
            }
            expires_at = item.get("expires_at")
            if (not active and not item.get("binding_id") and not owner_alive and not entry["detached"]
                    and isinstance(expires_at, (float, int)) and expires_at <= now):
                expired_tasks.append(entry)
                continue
            active_tasks.append(entry)
            if (owner_alive is False or entry["detached"]
                    or (task_id.startswith("acp-") and owner_pid is None and entry["age_s"] > 120)):
                orphaned_tasks.append(entry)
        try:
            ev_rows = db.execute(
                "SELECT task_id, ts, actor, from_status, to_status, phase, code, detail "
                "FROM task_events ORDER BY id DESC LIMIT ?",
                (limit_events,),
            ).fetchall()
            for row in ev_rows:
                recent_events.append({
                    "task_id": row[0],
                    "age_s": round(now - row[1], 1),
                    "actor": row[2],
                    "from": row[3],
                    "to": row[4],
                    "phase": row[5],
                    "code": row[6],
                    "detail": row[7],
                })
        except sqlite3.OperationalError:
            pass
    return {
        "db_exists": True,
        "active_tasks": active_tasks,
        "orphaned_tasks": orphaned_tasks,
        "expired_tasks": expired_tasks,
        "recent_events": recent_events,
    }


def check_ui_contract():
    """Probe Gemini.app Accessibility selectors via the live bridge."""
    probes = {}
    for name, action, kwargs in (
        ("snapshot", "snapshot", {"mode": "task"}),
        ("models", "models", {"mode": "task"}),
    ):
        try:
            res = server.invoke(action, 10, **kwargs)
            status = res.get("status")
            ok = status in {"ready", "running", "completed"} or (name == "models" and bool(res.get("models")))
            probes[name] = {
                "ok": ok,
                "status": status,
                **({"detail": res.get("detail")} if res.get("detail") else {}),
            }
        except Exception as error:
            probes[name] = {"ok": False, "error": str(error)}
    return probes


def check_daemon_ping():
    """Query BridgeDaemon ping for WatchHub, ax_backoff, and allow-loop telemetry."""
    try:
        res = server.invoke_daemon("ping", 2)
    except Exception as error:
        return {"ok": False, "status": "error", "detail": str(error)}
    if not isinstance(res, dict):
        return {"ok": False, "status": "daemon_unavailable"}
    return {
        "ok": res.get("status") == "ready",
        "status": res.get("status"),
        "allow": res.get("allow"),
        "ui_busy": bool(res.get("ui_busy")),
        "queued": int(res.get("queued") or 0),
        "ax_backoff_s": float(res.get("ax_backoff_s") or 0.0),
        "ax_consecutive_timeouts": int(res.get("ax_consecutive_timeouts") or 0),
    }


def check_local_tools(code_dir=None):
    """Verify slim M7 preamble module presence (legacy local tools_server/local_tools retired)."""
    base = Path(code_dir) if code_dir else Path(__file__).resolve().parent
    policy_shim = base / "policy_shim.py"
    missing = [p.name for p in (policy_shim,) if not p.is_file()]
    return {"ok": len(missing) == 0, "missing": missing}


def check_json_state(filename):
    path = server.SUPPORT / filename
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def check_t3_cli():
    primary = acp.T3
    fallback = acp.fallback_t3_cli()
    return {
        "primary": str(primary),
        "primary_exists": primary.is_file() and os.access(primary, os.X_OK),
        "fallback": str(fallback) if fallback else None,
    }


def check_remote_drift(host, local_dir):
    local = file_hashes(local_dir)
    script = (
        "import hashlib, json, pathlib\n"
        'root = pathlib.Path.home() / "Library/Application Support/Gemini Desktop Bridge"\n'
        f"files = {TRACKED_FILES!r}\n"
        "print(json.dumps({f: hashlib.sha256((root/f).read_bytes()).hexdigest()[:16] if (root/f).is_file() else None for f in files}))\n"
    )
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, remote_acp.remote_interpreter(), "-B", "-"],
            input=script, check=True, capture_output=True, text=True, timeout=15,
        )
        remote = json.loads(proc.stdout)
        drifted = [f for f in TRACKED_FILES if not local.get(f) or local.get(f) != remote.get(f)]
        return {"host": host, "ok": len(drifted) == 0, "local": local, "remote": remote, "drifted": drifted}
    except Exception as error:
        return {"host": host, "ok": False, "error": str(error)}


def parse_etime_seconds(etime):
    """Parse ps etime format ([[dd-]hh:]mm:ss) into total seconds."""
    text = (etime or "").strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        day_part, text = text.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return None
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        hours, minutes, seconds = 0, nums[0], nums[1]
    elif len(nums) == 3:
        hours, minutes, seconds = nums
    else:
        return None
    return float(days * 86400 + hours * 3600 + minutes * 60 + seconds)


def parse_etime_hours(etime):
    """Parse ps etime format ([[dd-]hh:]mm:ss) into hours."""
    total_seconds = parse_etime_seconds(etime)
    if total_seconds is None:
        return None
    return round(total_seconds / 3600.0, 1)


def check_gemini_process(ps_output=None):
    """Inspect running Gemini.app process (native or maclator) for CPU/memory/uptime overload signals."""
    if ps_output is None:
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,pcpu=,rss=,etime=,command="],
                check=True, capture_output=True, text=True, timeout=5,
            )
            ps_output = proc.stdout
        except Exception as error:
            return {"running": False, "overloaded": False, "warnings": [], "error": str(error)}
    for raw_line in ps_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, cpu_s, rss_s, etime_s, command = parts
        cmd = command.strip()
        is_gemini_bin = ("/Gemini.app" in cmd and cmd.endswith("/Contents/MacOS/Gemini"))
        is_native = is_gemini_bin and "maclator" not in cmd
        is_maclator = is_gemini_bin and "maclator" in cmd
        if not (is_native or is_maclator):
            continue
        if any(skip in cmd for skip in ("crashpad_handler", "GeminiAppLauncher", "pgrep", "grep")):
            continue
        try:
            pid = int(pid_s)
            cpu_percent = round(float(cpu_s), 1)
            rss_mb = round(int(rss_s) / 1024.0, 1)
        except ValueError:
            continue
        uptime_seconds = parse_etime_seconds(etime_s)
        uptime_hours = round(uptime_seconds / 3600.0, 1) if uptime_seconds is not None else None
        rss_warn_mb = 2400.0 if is_maclator else 1200.0
        rss_overload_mb = 2800.0 if is_maclator else 1500.0
        warnings = []
        if cpu_percent >= 80.0:
            warnings.append("high_cpu")
        if rss_mb >= rss_warn_mb:
            warnings.append("high_memory")
        if uptime_hours is not None and uptime_hours >= 24.0:
            warnings.append("long_uptime")
        overloaded = cpu_percent >= 80.0 or rss_mb >= rss_overload_mb
        return {
            "running": True,
            "pid": pid,
            "launcher": "maclator" if is_maclator else "native",
            "cpu_percent": cpu_percent,
            "rss_mb": rss_mb,
            "uptime_seconds": uptime_seconds,
            "uptime_hours": uptime_hours,
            "warnings": warnings,
            "overloaded": overloaded,
        }
    return {"running": False, "overloaded": False, "warnings": []}


def check_ui_diagnostics(limit=5, log_path=None):
    path = Path(log_path) if log_path else Path.home() / "Library/Logs/gemini-desktop-bridge.ui-diag.log"
    if not path.is_file():
        return []
    entries = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                entries.append({"raw": line})
    except OSError:
        return []
    return entries


def check_goals(support_dir=None, limit=20):
    """Summarize non-completed ACP goals (active / paused / blocked) stored on this host."""
    try:
        store = acp_goal.GoalStore(support_dir=support_dir)
        items = store.list_goals(statuses=("active", "paused", "blocked"), limit=limit)
    except Exception as error:
        return {"total": 0, "active": 0, "paused": 0, "blocked": 0, "items": [], "error": str(error)}
    counts = Counter(str(g.get("status") or "") for g in items)
    return {
        "total": len(items),
        "active": int(counts.get("active", 0)),
        "paused": int(counts.get("paused", 0)),
        "blocked": int(counts.get("blocked", 0)),
        "items": [
            {
                "scope": g.get("scope"),
                "status": g.get("status"),
                "iterations": g.get("iterations"),
                "max_turns": g.get("max_turns"),
                "last_reason": g.get("last_reason") or "",
                "objective": (g.get("objective") or "")[:120],
            }
            for g in items
        ],
    }


def check_self_healing_summary(limit=20, log_path=None):
    """Summarize recent 6-field self-healing diagnostics, screen-lock status, and watchdog marker."""
    entries = acp_errors.read_recent_diagnostics(limit=limit, log_path=log_path)
    by_code = Counter()
    by_action = Counter()
    for entry in entries:
        code = entry.get("code")
        action = entry.get("recovery_action")
        if code:
            by_code[str(code)] += 1
        if action:
            by_action[str(action)] += 1
    return {
        "screen_locked": bool(bridge_gate.is_screen_locked()),
        "watchdog_restarting": bridge_gate.read_watchdog_restarting(server.SUPPORT),
        "diagnostics_count": len(entries),
        "by_code": dict(by_code),
        "by_recovery_action": dict(by_action),
        "recent": entries[-5:],
    }


def classify_health(report, *, probe_ui=False, remote_host=None):
    """Classify unified bridge health into healthy / degraded / unhealthy."""
    unhealthy_reasons = []
    degraded_reasons = []
    if not (report.get("daemon") or {}).get("ok"):
        unhealthy_reasons.append("daemon_socket_down")
    gp = report.get("gemini_process") or {}
    if not gp.get("running"):
        unhealthy_reasons.append("gemini_not_running")
    elif gp.get("overloaded"):
        degraded_reasons.append("gemini_overloaded")
    elif gp.get("warnings"):
        degraded_reasons.append("gemini_warnings")
    if probe_ui:
        ui_contract = report.get("ui_contract") or {}
        if not all(p.get("ok") for p in ui_contract.values()):
            unhealthy_reasons.append("ui_contract_failed")
    if len((report.get("tasks") or {}).get("orphaned_tasks") or []) > 0:
        degraded_reasons.append("orphaned_tasks")
    ping = report.get("daemon_ping") or {}
    if ping.get("ok") is False:
        unhealthy_reasons.append("daemon_ping_failed")
    if float(ping.get("ax_backoff_s") or 0.0) > 0.0:
        degraded_reasons.append("ax_backoff_active")
    sh = report.get("self_healing") or {}
    if sh.get("screen_locked"):
        degraded_reasons.append("screen_locked")
    if sh.get("watchdog_restarting"):
        degraded_reasons.append("watchdog_restarting")
    local_tools = report.get("local_tools") or {}
    if local_tools and not local_tools.get("ok"):
        degraded_reasons.append("local_tools_incomplete")
    if remote_host and not (report.get("remote_drift") or {}).get("ok"):
        degraded_reasons.append("remote_drift")
    if unhealthy_reasons:
        return "unhealthy", unhealthy_reasons + degraded_reasons
    if degraded_reasons:
        return "degraded", degraded_reasons
    return "healthy", []


def collect_report(*, probe_ui=False, remote_host=None, code_dir=None):
    base_dir = Path(code_dir) if code_dir else Path(__file__).resolve().parent
    daemon = check_daemon_socket()
    report = {
        "support_dir": str(server.SUPPORT),
        "daemon": daemon,
        "daemon_ping": check_daemon_ping() if daemon.get("ok") else {"ok": False, "status": "daemon_unavailable"},
        "gemini_process": check_gemini_process(),
        "tasks": check_tasks_and_events(),
        "goals": check_goals(),
        "local_tools": check_local_tools(base_dir),
        "allow_state": check_json_state("allow-state.json"),
        "watchdog_state": check_json_state("watchdog-state.json"),
        "self_healing": check_self_healing_summary(),
        "t3_cli": check_t3_cli(),
        "hashes": file_hashes(base_dir),
        "ui_diagnostics": check_ui_diagnostics(),
    }
    if probe_ui:
        report["ui_contract"] = check_ui_contract()
    if remote_host:
        report["remote_drift"] = check_remote_drift(remote_host, base_dir)
    health, reasons = classify_health(report, probe_ui=probe_ui, remote_host=remote_host)
    report["health"] = health
    report["health_reasons"] = reasons
    gp = report["gemini_process"]
    report["ok"] = (
        health != "unhealthy"
        and not gp.get("overloaded")
        and len(report["tasks"]["orphaned_tasks"]) == 0
        and (not remote_host or report["remote_drift"]["ok"])
    )
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description="Gemini Desktop Bridge health & AX contract doctor")
    p.add_argument("--probe-ui", action="store_true", help="Run live AX UI contract probes against Gemini.app")
    p.add_argument("--sidebar", action="store_true", help="Print zero-AX cached sidebar session statuses from daemon")
    p.add_argument("--remote", default=None, help="SSH host to compare deployed bridge file hashes against")
    p.add_argument("--json", action="store_true", help="Print JSON output")
    p.add_argument("--benchmark", type=int, metavar="N", help="Only measure daemon ping and Gemini readiness, 1–100 samples")
    args = p.parse_args(argv)
    if args.sidebar:
        snap = server.invoke_daemon("sidebar-status", 3) or {"status": "daemon_unavailable"}
        if args.json:
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        else:
            print(f"Sidebar Cache: status={snap.get('status')} window_found={snap.get('window_found')} age={snap.get('age_s')}s ax_timeouts={snap.get('ax_consecutive_timeouts')} entries={len(snap.get('entries') or [])}")
            for item in snap.get("entries") or []:
                mark = "*" if item.get("selected") else " "
                print(f"  {mark} [{item.get('status')}] {item.get('id')}  {item.get('description') or item.get('title')}")
        return 0 if snap.get("status") == "ready" else 1
    if args.benchmark is not None:
        if args.probe_ui or args.remote or not 1 <= args.benchmark <= 100:
            p.error("--benchmark requires 1–100 samples and runs separately from --probe-ui and --remote")
        report = benchmark(args.benchmark)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            for action in ("ping", "health"):
                result = report[action]
                print(f"{action} {result['statuses']}  ready p50 (ms) {result['ready_p50_ms']}  p95 (ms) {result['ready_p95_ms']}")
        return 0 if report["ok"] else 1
    report = collect_report(probe_ui=args.probe_ui, remote_host=args.remote)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Bridge Doctor: {'OK' if report['ok'] else 'ISSUES FOUND'}")
        print(f"  Daemon socket: {report['daemon']}")
        gp = report.get("gemini_process") or {}
        if gp.get("running"):
            status_tag = f"OVERLOADED ({', '.join(gp['warnings'])})" if gp.get("overloaded") else (
                f"WARN ({', '.join(gp['warnings'])})" if gp.get("warnings") else "OK"
            )
            print(f"  Gemini.app: pid={gp['pid']} cpu={gp['cpu_percent']}% rss={gp['rss_mb']}MB uptime={gp['uptime_hours']}h [{status_tag}]")
        else:
            print(f"  Gemini.app: not running")
        print(f"  Active tasks: {len(report['tasks']['active_tasks'])} (orphaned: {len(report['tasks']['orphaned_tasks'])})")
        print(f"  Expired inactive records: {len(report['tasks']['expired_tasks'])}")
        for t in report["tasks"]["active_tasks"]:
            print(f"    - {t['task_id']} [{t['status']}/{t['phase']}] age={t['age_s']}s owner_alive={t['owner_alive']} {t['window_title'] or ''}")
        goals = report.get("goals") or {}
        if goals.get("total"):
            print(
                f"  Goals: {goals['total']} unfinished "
                f"(active={goals.get('active', 0)}, paused={goals.get('paused', 0)}, blocked={goals.get('blocked', 0)})"
            )
            for g in goals.get("items") or []:
                print(f"    - [{g['status']}] {g['scope']} ({g['iterations']}/{g['max_turns']}) {g['objective']}")
        if report.get("self_healing"):
            sh = report["self_healing"]
            print(
                f"  Self-healing: screen_locked={sh.get('screen_locked')} "
                f"watchdog_restarting={bool(sh.get('watchdog_restarting'))} "
                f"recent_diagnostics={sh.get('diagnostics_count', 0)} "
                f"codes={sh.get('by_code') or {}}"
            )
        if report.get("ui_diagnostics"):
            latest = report["ui_diagnostics"][-1]
            print(f"  Recent UI diagnostics ({len(report['ui_diagnostics'])}): latest={latest.get('code')} action={latest.get('action')} ts={latest.get('ts')} elements={len(latest.get('elements') or [])}")
        if args.probe_ui:
            print(f"  UI contract: {report['ui_contract']}")
        if args.remote:
            print(f"  Remote drift ({args.remote}): {report['remote_drift'].get('drifted', report['remote_drift'])}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
