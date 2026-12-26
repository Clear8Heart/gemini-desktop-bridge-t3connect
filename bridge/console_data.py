"""Local data collector, CSV exporter and private IPC helper for the 0.3 Console.

Snapshots are read-only. Only the explicit manage command accepts mutations.
New client secrets are returned once, over the requesting process's stdout pipe.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import http.client
import io
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import socket
import sqlite3
import sys
import time
from typing import Any

LEGACY_HOSTS = ("deemac", "lamac", "win-mac")
TERMINAL_LABEL = "local.gemini-terminal-bridge.host"
WATCHDOG_LABEL = "local.gemini-desktop-bridge.watchdog"

DEFAULT_RETENTION_RULES = [
    {"id": "api_metadata", "name": "API 请求元数据", "default_days": 90, "retention_label": "90 天", "scope": "Bridge 自管"},
    {"id": "usage_summary", "name": "用量汇总", "default_days": 365, "retention_label": "365 天", "scope": "Bridge 自管"},
    {"id": "runtime_logs", "name": "运行日志", "default_days": 14, "retention_label": "14 天", "scope": "Bridge 自管"},
    {"id": "error_diagnostics", "name": "错误诊断", "default_days": 30, "retention_label": "30 天", "scope": "Bridge 自管"},
    {"id": "completed_tasks", "name": "已完成任务记录", "default_days": 90, "retention_label": "90 天", "scope": "Bridge 自管"},
    {"id": "temp_attachments", "name": "临时输入附件", "default_days": 7, "retention_label": "7 天", "scope": "Bridge 自管"},
    {"id": "temp_artifacts", "name": "临时生成产物", "default_days": 30, "retention_label": "30 天", "scope": "Bridge 自管"},
    {"id": "pinned_sessions", "name": "收藏或固定的会话", "default_days": -1, "retention_label": "手动清理", "scope": "独立管理"},
]

CANONICAL_MODELS = [
    {"id": "gemini-helium", "label": "Helium", "compat_ids": ["gemini-8b0ee5cabd04d5ba", "gemini-hydrogen-task"]},
    {"id": "gemini-neon", "label": "Neon", "compat_ids": ["gemini-5fd0a487730c84de", "gemini-neon-task", "gemini-task"]},
    {"id": "gemini-carbon", "label": "Carbon", "compat_ids": ["gemini-4bb5948c97f86429"]},
    {"id": "gemini-auto", "label": "Auto（默认 Neon）", "compat_ids": ["auto"]},
]

CLIENT_COMPAT_SPECS = [
    {"name": "T3 Code", "verified": False, "status": "待实测登记", "note": "支持 ACP 兼容入口；0.3 原生任务 API 接入状态未在本地登记"},
    {"name": "Pi", "verified": False, "status": "未验证", "note": "可通过 OpenAI 兼容端点接入，需经实测确认"},
    {"name": "OpenCode", "verified": False, "status": "未验证", "note": "可通过 OpenAI / Anthropic 兼容端点接入，当前未验证"},
    {"name": "Codex", "verified": False, "status": "未验证", "note": "可通过 OpenAI Responses / Chat Completions 接入，当前未验证"},
    {"name": "Claude Code", "verified": False, "status": "未验证", "note": "需 Anthropic Messages 适配，当前未验证"},
    {"name": "Cherry Studio", "verified": False, "status": "未验证", "note": "可通过 OpenAI 兼容端点接入，当前未验证"},
]


def home_dir() -> Path:
    return Path.home()


def support_dir() -> Path:
    override = os.environ.get("GEMINI_BRIDGE_SUPPORT_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return home_dir() / "Library" / "Application Support" / "Gemini Desktop Bridge"


def read_json_or_plist(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = path.read_bytes()
        obj = plistlib.loads(data) if path.suffix == ".plist" else json.loads(data)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


@contextlib.contextmanager
def open_sqlite_ro(path: Path):
    if not path.is_file():
        yield None
        return
    conn = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", timeout=2.0, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except (OSError, ValueError, sqlite3.Error):
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        yield None
        return
    with contextlib.closing(conn) as db:
        yield db


def table_exists(db: sqlite3.Connection | None, name: str) -> bool:
    if db is None:
        return False
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def mask_secret(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "未配置"
    if len(raw) <= 8:
        return "••••"
    prefix = raw[:4]
    suffix = raw[-4:]
    return f"{prefix}••••{suffix}"


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _estimate_tokens(text: Any) -> int:
    if not isinstance(text, str) or not text:
        return 0
    # Conservative character/byte heuristic; always labeled as estimated.
    return max(1, (len(text) + 3) // 4)


def _infer_client(task_id: str, item: dict[str, Any]) -> str:
    explicit = str(item.get("client") or item.get("source") or "").strip()
    if explicit:
        return explicit
    # Native API turns use an acp-api-* task key internally. Keep that
    # implementation detail from making API traffic look like ACP/T3 traffic.
    if task_id.startswith(("acp-api-", "api-")) or item.get("api_client"):
        return "HTTP API"
    if item.get("acp_session") or task_id.startswith("acp-"):
        return "ACP / T3"
    return "本地调用"


def _is_acp_task(task_id: str, item: dict[str, Any]) -> bool:
    return bool(item.get("acp_session") or (task_id.startswith("acp-") and not task_id.startswith("acp-api-")))


def _normalize_status(item: dict[str, Any]) -> str:
    status = str(item.get("status") or "unknown")
    phase = str(item.get("phase") or "")
    if status == "completed" and item.get("acp_delivered") == 0:
        return "pending_sync"
    if phase == "user_input_required" and status not in ("completed", "task_failed", "canceled", "timed_out"):
        return "waiting"
    if item.get("acp_track_detached") and status not in ("completed", "task_failed", "canceled", "timed_out"):
        return "detached"
    return status


def _valid_node(name: Any) -> bool:
    return (isinstance(name, str) and name.lower() != "auto" and ".." not in name
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", name) is not None)


def _load_pool_account_map(sdir: Path) -> tuple[str, dict[str, str], dict[str, Any]]:
    # The bundled console runs independently of the installed status probe. Keep
    # both helpers usable without importing a newer version of the API runtime.
    api = read_json_or_plist(sdir / "api-v3/config.json")
    pool_cfg = read_json_or_plist(sdir / "pool.json")
    manifest = read_json_or_plist(sdir / "bridge-release.json")
    local_host = str(manifest.get("host") or socket.gethostname().split(".")[0])
    if _valid_node(pool_cfg.get("self_node")):
        local_host = pool_cfg["self_node"]
    members = api.get("nodes")
    pool_nodes = pool_cfg.get("nodes")
    rows = {row["id"]: row for row in pool_nodes
            if isinstance(row, dict) and _valid_node(row.get("id"))} \
        if isinstance(pool_nodes, list) else {}
    valid_members = {name: row for name, row in members.items()
                     if _valid_node(name) and isinstance(row, dict)} \
        if isinstance(members, dict) else {}
    if _valid_node(pool_cfg.get("self_node")):
        local_host = pool_cfg["self_node"]
    elif rows:
        local_host = next((name for name, row in rows.items()
                           if row.get("is_local") or row.get("hosts") in ("local", ["local"])), local_host)
    api_only = api.get("local_only") is True
    legacy_single_api = (len(valid_members) == 1 and local_host in valid_members and local_host in LEGACY_HOSTS
                         and api.get("expected_count") == 1 and api.get("local_only") is not False
                         and valid_members[local_host].get("address") == "127.0.0.1") or (
                             len(valid_members) == 1 and not rows and local_host in LEGACY_HOSTS and (sdir / "api-v3/config.json").exists())
    use_api_members = bool(valid_members) and not api_only and not legacy_single_api
    if use_api_members:
        source = "api-v3/config.json"
        if _valid_node(api.get("name")):
            local_host = api["name"]
        rows = {name: dict(row, id=name, spillover_only=row.get("role") == "standby")
                for name, row in valid_members.items()}
    elif rows:
        source = "pool.json"
    else:
        legacy = local_host in LEGACY_HOSTS and ((not (sdir / "api-v3/config.json").exists()
                  and not (sdir / "pool.json").exists()) or legacy_single_api)
        source = "legacy" if legacy else "local"
        rows = {name: {"id": name} for name in (LEGACY_HOSTS if legacy else [local_host])}
    default_account = str(pool_cfg.get("account") or "default") if source == "pool.json" else "default"
    node_accounts = {name: str(row.get("account_group") or row.get("account") or default_account)
                     for name, row in rows.items()}
    node_accounts.setdefault(local_host, default_account)
    return local_host, node_accounts, dict(pool_cfg, nodes=list(rows.values()), source=source)


def collect_tasks_and_requests(sdir: Path, limit: int = 200) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    local_host, node_accounts, _ = _load_pool_account_map(sdir)
    tasks_out: list[dict[str, Any]] = []
    requests_out: list[dict[str, Any]] = []
    now = time.time()

    with open_sqlite_ro(sdir / "tasks.sqlite3") as db:
        if not table_exists(db, "task"):
            return tasks_out, requests_out
        conv_titles: dict[str, str] = {}
        if table_exists(db, "conversation"):
            for row in db.execute("SELECT id, item FROM conversation").fetchall():
                try:
                    cobj = json.loads(row["item"])
                    if isinstance(cobj, dict):
                        title = str(cobj.get("title") or "").strip()
                        if title:
                            conv_titles[str(row["id"])] = title
                            if cobj.get("conversation_id"):
                                conv_titles[str(cobj["conversation_id"])] = title
                except (TypeError, ValueError):
                    continue

        rows = db.execute(
            "SELECT id, item, active FROM task ORDER BY rowid DESC LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        for row in rows:
            tid = str(row["id"])
            try:
                item = json.loads(row["item"])
            except (TypeError, ValueError):
                continue
            if not isinstance(item, dict):
                continue
            status = _normalize_status(item)
            phase = str(item.get("phase") or "")
            submitted = _safe_float(item.get("submitted_at") or item.get("created_at"), 0.0)
            updated = _safe_float(item.get("updated_at") or item.get("completed_at") or submitted, submitted)
            completed = _safe_float(item.get("completed_at"), 0.0)
            age = max(0, int(now - submitted)) if submitted > 0 else 0
            duration = max(0.0, (completed - submitted) if completed > submitted > 0 else ((updated - submitted) if updated > submitted > 0 else 0.0))
            queue_sec = _safe_float(item.get("queue_sec"), 0.0)
            ttft_sec = _safe_float(item.get("ttft_sec"), 0.0)
            node = str(item.get("node") or item.get("host") or local_host)
            account_group = str(item.get("account_group") or node_accounts.get(node) or "default")
            model = str(item.get("model") or item.get("requested_model") or "未记录")
            client = _infer_client(tid, item)
            conv_id = str(item.get("conversation_id") or "")
            binding_id = str(item.get("binding_id") or "")
            title = str(item.get("title") or conv_titles.get(binding_id) or conv_titles.get(conv_id) or "").strip()
            code = str(item.get("code") or "")
            prompt_text = str(item.get("prompt_text") or item.get("prompt") or "")
            reply_text = str(item.get("reply_markdown") or item.get("reply") or "")
            in_tok = _safe_int(item.get("input_tokens"), 0) or _estimate_tokens(prompt_text)
            out_tok = _safe_int(item.get("output_tokens"), 0) or _estimate_tokens(reply_text)
            tok_estimated = not (bool(item.get("input_tokens")) and bool(item.get("output_tokens")))

            tasks_out.append({
                "id": tid,
                "status": status,
                "phase": phase,
                "model": model,
                "node": node,
                "account_group": account_group,
                "client": client,
                "title": title,
                "conversation_id": conv_id,
                "binding_id": binding_id,
                "submitted_at": int(submitted),
                "updated_at": int(updated),
                "age": age,
                "duration_sec": round(duration, 2),
                "has_reply": bool(reply_text.strip()),
                "has_error": status in ("task_failed", "timed_out", "attention_required") or bool(code),
                "code": code,
                "acp_session": str(item.get("acp_session") or ""),
            })
            requests_out.append({
                "id": tid,
                "ts": int(submitted or updated),
                "client": client,
                "protocol": "ACP" if _is_acp_task(tid, item) else "Task",
                "model": model,
                "node": node,
                "account_group": account_group,
                "status": status,
                "queue_sec": round(queue_sec, 2),
                "ttft_sec": round(ttft_sec, 2),
                "duration_sec": round(duration, 2),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "tokens_estimated": tok_estimated,
                "code": code,
            })
    return tasks_out, requests_out


def collect_task_detail(sdir: Path, task_id: str) -> dict[str, Any]:
    local_host, node_accounts, _ = _load_pool_account_map(sdir)
    out: dict[str, Any] = {
        "found": False,
        "id": task_id,
        "status": "unknown",
        "phase": "",
        "model": "未记录",
        "node": local_host,
        "account_group": node_accounts.get(local_host, "default"),
        "client": "本地调用",
        "title": "",
        "conversation_id": "",
        "binding_id": "",
        "submitted_at": 0,
        "updated_at": 0,
        "duration_sec": 0.0,
        "prompt_preview": "",
        "reply_preview": "",
        "error_code": "",
        "error_detail": "",
        "events": [],
        "tool_activities": [],
        "file_changes": [],
        "artifacts": [],
        "subtasks": [],
        "actions_available": {
            "can_copy_sync": True,
            "can_answer": False,
            "can_steer": False,
            "can_stop": False,
            "can_resume": False,
            "note": "此记录仅供核对。仅本机 0.3 管理服务返回的活跃任务支持交互。",
        },
    }
    with open_sqlite_ro(sdir / "tasks.sqlite3") as db:
        if db is None or not table_exists(db, "task"):
            return out
        row = db.execute("SELECT id, item FROM task WHERE id=?", (task_id,)).fetchone()
        if not row:
            return out
        try:
            item = json.loads(row["item"])
        except (TypeError, ValueError):
            return out
        if not isinstance(item, dict):
            return out

        out["found"] = True
        out["status"] = _normalize_status(item)
        out["phase"] = str(item.get("phase") or "")
        out["model"] = str(item.get("model") or item.get("requested_model") or "未记录")
        node = str(item.get("node") or item.get("host") or local_host)
        out["node"] = node
        out["account_group"] = str(item.get("account_group") or node_accounts.get(node) or "default")
        out["client"] = _infer_client(task_id, item)
        out["conversation_id"] = str(item.get("conversation_id") or "")
        out["binding_id"] = str(item.get("binding_id") or "")
        submitted = _safe_float(item.get("submitted_at") or item.get("created_at"), 0.0)
        updated = _safe_float(item.get("updated_at") or item.get("completed_at") or submitted, submitted)
        completed = _safe_float(item.get("completed_at"), 0.0)
        out["submitted_at"] = int(submitted)
        out["updated_at"] = int(updated)
        out["duration_sec"] = round(max(0.0, (completed - submitted) if completed > submitted > 0 else max(0.0, updated - submitted)), 2)

        prompt_raw = str(item.get("prompt_text") or item.get("prompt") or "")
        reply_raw = str(item.get("reply_markdown") or item.get("reply") or "")
        out["prompt_preview"] = prompt_raw[:2000] + ("…" if len(prompt_raw) > 2000 else "")
        out["reply_preview"] = reply_raw[:4000] + ("…" if len(reply_raw) > 4000 else "")
        out["error_code"] = str(item.get("code") or "")
        out["error_detail"] = str(item.get("detail") or item.get("error") or "")

        if table_exists(db, "conversation") and (out["binding_id"] or out["conversation_id"]):
            for crow in db.execute("SELECT id, item FROM conversation").fetchall():
                try:
                    cobj = json.loads(crow["item"])
                    if isinstance(cobj, dict) and (
                        str(crow["id"]) == out["binding_id"]
                        or str(cobj.get("conversation_id") or "") == out["conversation_id"]
                    ):
                        out["title"] = str(cobj.get("title") or out["title"])
                        break
                except (TypeError, ValueError):
                    continue

        if table_exists(db, "task_events"):
            ev_rows = db.execute(
                "SELECT ts, actor, from_status, to_status, phase, code, detail "
                "FROM task_events WHERE task_id=? ORDER BY id ASC LIMIT 100",
                (task_id,),
            ).fetchall()
            for ev in ev_rows:
                out["events"].append({
                    "ts": int(_safe_float(ev["ts"], 0.0)),
                    "actor": str(ev["actor"] or ""),
                    "from_status": str(ev["from_status"] or ""),
                    "to_status": str(ev["to_status"] or ""),
                    "phase": str(ev["phase"] or ""),
                    "code": str(ev["code"] or ""),
                    "detail": str(ev["detail"] or "")[:400],
                })

        for key, dest in (("tool_activities", "tool_activities"), ("file_changes", "file_changes"), ("artifacts", "artifacts"), ("subtasks", "subtasks")):
            raw_list = item.get(key)
            if isinstance(raw_list, list):
                out[dest] = [str(x) if not isinstance(x, dict) else json.dumps(x, ensure_ascii=False) for x in raw_list[:50]]
    return out


def collect_superagent_runs(sdir: Path) -> list[dict[str, Any]]:
    # The production ledger is superagent.db. Keep the older names for
    # installations created before the console shipped and avoid reading the
    # same inode twice when a compatibility link is present.
    candidates = [
        sdir / "superagent.db",
        sdir / "superagent.sqlite3",
        sdir / "superagent-ledger.sqlite3",
        sdir / "superagent_orchestrator.sqlite3",
    ]
    runs: list[dict[str, Any]] = []
    seen_runs: set[str] = set()
    seen_paths: set[Path] = set()

    def value(row: sqlite3.Row, name: str, default: Any = "") -> Any:
        return row[name] if name in row.keys() else default

    for db_path in candidates:
        try:
            resolved = db_path.resolve()
        except OSError:
            resolved = db_path
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        with open_sqlite_ro(db_path) as db:
            if not table_exists(db, "superagent_runs"):
                continue
            run_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(superagent_runs)").fetchall()}
            run_order = " ORDER BY started_at DESC" if "started_at" in run_columns else ""
            r_rows = db.execute(f"SELECT * FROM superagent_runs{run_order} LIMIT 30").fetchall()
            for r in r_rows:
                rid = str(value(r, "run_id", ""))
                if not rid or rid in seen_runs:
                    continue
                seen_runs.add(rid)
                tasks: list[dict[str, Any]] = []
                if table_exists(db, "superagent_tasks"):
                    task_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(superagent_tasks)").fetchall()}
                    task_order = " ORDER BY task_id ASC" if "task_id" in task_columns else ""
                    t_rows = db.execute(
                        f"SELECT * FROM superagent_tasks WHERE run_id=?{task_order}",
                        (rid,),
                    ).fetchall()
                    for t in t_rows:
                        env_obj: dict[str, Any] = {}
                        envelope = value(t, "envelope_json", value(t, "envelope", ""))
                        try:
                            if envelope:
                                parsed = json.loads(envelope)
                                if isinstance(parsed, dict):
                                    env_obj = parsed
                        except (TypeError, ValueError):
                            pass
                        tasks.append({
                            "task_id": str(value(t, "task_id", "")),
                            "role": str(env_obj.get("role") or value(t, "mode", "") or "worker"),
                            "status": str(value(t, "status", "unknown")),
                            "attempts": _safe_int(value(t, "attempts", 0), 0),
                            "provider": str(value(t, "provider", "")),
                            "model": str(value(t, "model", "")),
                            "mode": str(value(t, "mode", "")),
                            "node": str(env_obj.get("node") or value(t, "provider", "") or "本机"),
                            "duration_sec": round(_safe_float(value(t, "duration_sec", 0.0), 0.0), 2),
                            "depends_on": [str(x) for x in (env_obj.get("depends_on") or []) if x],
                            "merged_commit": str(value(t, "merged_commit", "")),
                            "error": str(value(t, "error", "")),
                            "files_changed": [str(x) for x in (env_obj.get("files_changed") or env_obj.get("changed_files") or []) if x],
                            "artifacts": [str(x) for x in (env_obj.get("artifacts") or []) if x],
                            "summary": str(env_obj.get("summary") or "")[:300],
                        })
                runs.append({
                    "run_id": rid,
                    "caller_thread_id": str(value(r, "caller_thread_id", "")),
                    "repo_path": str(value(r, "repo_path", "")),
                    "status": str(value(r, "status", "unknown")),
                    "waves_executed": _safe_int(value(r, "waves_executed", 0), 0),
                    "final_head": str(value(r, "final_head", "")),
                    "started_at": int(_safe_float(value(r, "started_at", 0.0), 0.0)),
                    "finished_at": int(_safe_float(value(r, "finished_at", 0.0), 0.0)),
                    "tasks": tasks,
                })
    return runs


def _resolve_time_window(range_name: str, start_ts: int | None, end_ts: int | None) -> tuple[str, int, int]:
    now = int(time.time())
    if range_name == "today":
        today = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return "今天", int(today.timestamp()), now
    if range_name == "7d":
        return "近 7 天", now - 7 * 86400, now
    if range_name == "30d":
        return "近 30 天", now - 30 * 86400, now
    if range_name == "custom" and start_ts is not None and end_ts is not None and end_ts >= start_ts:
        return "自定义范围", int(start_ts), int(end_ts)
    return "近 7 天", now - 7 * 86400, now


def compute_usage(
    requests: list[dict[str, Any]],
    superagent_runs: list[dict[str, Any]],
    range_name: str = "7d",
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> dict[str, Any]:
    label, win_start, win_end = _resolve_time_window(range_name, start_ts, end_ts)
    filtered = [r for r in requests if win_start <= int(r.get("ts") or 0) <= win_end]

    def agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(rows)
        succ = sum(1 for r in rows if r["status"] in ("completed", "pending_sync"))
        fail = sum(1 for r in rows if r["status"] in ("task_failed", "timed_out", "attention_required", "detached"))
        canc = sum(1 for r in rows if r["status"] in ("canceled", "cancelled", "released"))
        running = sum(1 for r in rows if r["status"] in ("running", "submission_unknown"))
        waiting = sum(1 for r in rows if r["status"] == "waiting")
        avg_q = round(sum(float(r["queue_sec"]) for r in rows) / total, 2) if total else 0.0
        avg_t = round(sum(float(r["ttft_sec"]) for r in rows) / total, 2) if total else 0.0
        avg_d = round(sum(float(r["duration_sec"]) for r in rows) / total, 2) if total else 0.0
        in_tok = sum(int(r["input_tokens"]) for r in rows)
        out_tok = sum(int(r["output_tokens"]) for r in rows)
        est = any(bool(r["tokens_estimated"]) for r in rows) if total else True
        return {
            "requests": total,
            "succeeded": succ,
            "failed": fail,
            "canceled": canc,
            "running": running,
            "waiting": waiting,
            "avg_queue_sec": avg_q,
            "avg_ttft_sec": avg_t,
            "avg_duration_sec": avg_d,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "tokens_estimated": est,
        }

    def group_by(field: str) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for r in filtered:
            key = str(r.get(field) or "未记录")
            buckets.setdefault(key, []).append(r)
        out = []
        for k, rows in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            a = agg(rows)
            out.append({
                "key": k,
                "requests": a["requests"],
                "succeeded": a["succeeded"],
                "failed": a["failed"],
                "canceled": a["canceled"],
                "avg_duration_sec": a["avg_duration_sec"],
                "total_tokens": a["total_tokens"],
            })
        return out

    sa_runs_in_win = [r for r in superagent_runs if win_start <= int(r.get("started_at") or 0) <= win_end]
    sa_tasks = [t for r in sa_runs_in_win for t in (r.get("tasks") or [])]
    sa_succ = sum(1 for t in sa_tasks if t.get("status") == "completed")
    sa_fail = sum(1 for t in sa_tasks if t.get("status") in ("failed", "rejected", "blocked"))
    sa_dur = round(sum(float(t.get("duration_sec") or 0.0) for t in sa_tasks), 2)
    sa_rate = round((sa_succ / len(sa_tasks)) * 100.0, 1) if sa_tasks else 0.0

    return {
        "range_key": range_name,
        "range_label": label,
        "start_ts": win_start,
        "end_ts": win_end,
        "totals": agg(filtered),
        "by_model": group_by("model"),
        "by_node": group_by("node"),
        "by_client": group_by("client"),
        "superagent_summary": {
            "runs": len(sa_runs_in_win),
            "subtasks": len(sa_tasks),
            "succeeded": sa_succ,
            "failed": sa_fail,
            "success_rate": sa_rate,
            "total_duration_sec": sa_dur,
        },
    }


def render_usage_csv(usage: dict[str, Any], requests: list[dict[str, Any]]) -> str:
    win_start = int(usage["start_ts"])
    win_end = int(usage["end_ts"])
    filtered = [r for r in requests if win_start <= int(r.get("ts") or 0) <= win_end]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "task_id", "timestamp", "client", "protocol", "model", "node", "account_group",
        "status", "queue_sec", "ttft_sec", "duration_sec",
        "input_tokens", "output_tokens", "tokens_estimated", "error_code",
    ])
    for r in filtered:
        ts_val = int(r.get("ts") or 0)
        ts_iso = dt.datetime.fromtimestamp(ts_val).isoformat(timespec="seconds") if ts_val > 0 else ""
        writer.writerow([
            r.get("id", ""),
            ts_iso,
            r.get("client", ""),
            r.get("protocol", ""),
            r.get("model", ""),
            r.get("node", ""),
            r.get("account_group", ""),
            r.get("status", ""),
            r.get("queue_sec", 0.0),
            r.get("ttft_sec", 0.0),
            r.get("duration_sec", 0.0),
            r.get("input_tokens", 0),
            r.get("output_tokens", 0),
            "estimated" if r.get("tokens_estimated", True) else "measured",
            r.get("code", ""),
        ])
    return buf.getvalue()


def _probe_local_api(host: str, port: int) -> str:
    if host not in ("127.0.0.1", "localhost") or not 1 <= port <= 65535:
        return "offline"
    # Never use a proxy, follow redirects, or send a credential to this endpoint.
    try:
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=0.8)) as conn:
            conn.request("GET", "/health")
            with conn.getresponse() as response:
                if response.status != 200:
                    return "unknown"
                data = json.loads(response.read(4096))
        if isinstance(data, dict) and data.get("status") == "ok":
            if data.get("service") == "gemini-bridge" and data.get("version") == "0.3.0":
                return "0.3.0"
            if data.get("service") == "gemini-desktop-api":
                return "M6"
        return "unknown"
    except (OSError, http.client.HTTPException):
        return "offline"
    except (ValueError, RecursionError):
        return "unknown"


class ConsoleError(Exception):
    """Only fixed, safe messages can cross the console error boundary."""


def _control(sdir: Path, request: dict[str, Any]) -> Any:
    path = sdir / "api-v3" / "control.sock"
    if path.parent.is_symlink() or path.is_symlink() or not path.is_socket():
        raise ConsoleError("本机管理套接字不可用。")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.5 if request['action']=='status' else (45 if request['action']=='quota' else 15))
        sock.connect(str(path))
        sock.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
        with sock.makefile("rb") as stream:
            line = stream.readline(8 * 1024 * 1024)
    if not line.endswith(b"\n"):
        raise ConsoleError("管理服务响应不完整，请刷新核对。")
    reply = json.loads(line.decode("utf-8"))
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        code = reply.get("error") if isinstance(reply, dict) else None
        messages = {
            "question_changed": "问题已更新或已被回答，请核对最新状态。",
            "answer_unconfirmed": "回答结果尚未确认，请先核对原生任务。",
            "steer_unavailable": "当前执行器不支持追加指令。",
            "management_not_paired": "目标 Mac 尚未授权本机管理。",
            "active_turns": "目标节点有未结束任务，请在空闲时读取配额。",
            "quota_unavailable": "未能取得原生配额。",
            "no_quorum": "暂时无法确认任务归属。",
        }
        raise ConsoleError(messages.get(str(code), "操作未获确认，请刷新核对任务状态。"))
    if "result" not in reply:
        raise ConsoleError("管理服务响应不完整，请刷新核对。")
    return reply["result"]


def _live_status(sdir: Path) -> dict[str, Any]:
    status = _control(sdir, {"action": "status"})
    if (not isinstance(status, dict) or type(status.get("draining")) is not bool
            or not isinstance(status.get("turns"), list)):
        raise ConsoleError("无法识别管理服务状态。")
    turns = []
    seen = set()
    for item in status["turns"]:
        if (not isinstance(item, dict)
                or not all(isinstance(item.get(k), str) and item[k] for k in ("turn_id", "client", "status"))
                or item["turn_id"] in seen
                or any(item.get(k) is not None and not isinstance(item[k], str)
                       for k in ("session_id", "model", "node", "text", "code"))):
            raise ConsoleError("无法识别任务状态。")
        seen.add(item["turn_id"])
        turn = {k: item.get(k) for k in ("turn_id", "client", "session_id", "model", "node", "status", "text", "code")}
        question = item.get("question")
        if question is not None:
            if (not isinstance(question, dict) or not isinstance(question.get("id"), str) or not question["id"]
                    or not isinstance(question.get("text"), str) or not isinstance(question.get("options"), list)
                    or not all(isinstance(opt, str) for opt in question["options"])
                    or not all(isinstance(question.get(k), bool) for k in ("multiple", "custom", "skip"))):
                raise ConsoleError("无法识别待答问题。")
            turn["question"] = {k: question[k] for k in ("id", "text", "options", "multiple", "custom", "skip")}
        turns.append(turn)
    return {"draining": status["draining"], "turns": turns}


def _client_keys(sdir: Path) -> list[dict[str, Any]]:
    db_path = sdir / "api-v3" / "clients.sqlite3"
    if db_path.is_symlink() or db_path.parent.is_symlink():
        raise ConsoleError("无法读取客户端登记表。")
    if not db_path.exists():
        return []
    # ClientRegistry initializes its schema on construction. Passive refreshes must
    # not create a database or change permissions, even with a stopped service.
    with open_sqlite_ro(db_path) as db:
        if not table_exists(db, "clients"):
            raise ConsoleError("无法读取客户端登记表。")
        rows = db.execute("SELECT id,name,suffix,issued,revoked FROM clients ORDER BY issued,id")
        return [{"id": row["id"], "label": row["name"], "masked": "••••" + row["suffix"][-4:],
                 "scope": "Task 模式", "created_at": int(row["issued"]), "revoked": row["revoked"] is not None,
                 "status": "已撤销" if row["revoked"] is not None else "有效"} for row in rows]


def _legacy_keys(sdir: Path) -> list[dict[str, Any]]:
    key_file = sdir / "api-key.json"
    keys: list[dict[str, Any]] = []
    if key_file.is_file():
        kdata = read_json_or_plist(key_file)
        created = _safe_int(kdata.get("created_at"), 0)
        if kdata.get("api_key"):
            keys.append({
                "id": "primary-task-key",
                "label": "任务密钥 (api_key)",
                "masked": mask_secret(str(kdata["api_key"])),
                "scope": "Task 模式",
                "created_at": created,
                "status": "已配置（只读展示）",
            })
        if kdata.get("chat_only_key"):
            keys.append({
                "id": "legacy-chat-key",
                "label": "旧纯聊天密钥 (chat_only_key)",
                "masked": mask_secret(str(kdata["chat_only_key"])),
                "scope": "0.3 任务模式拒绝 (403)",
                "created_at": created,
                "status": "历史兼容文件",
            })

    return keys


def collect_api_service(sdir: Path, *, include_turns: bool = False) -> dict[str, Any]:
    host = os.environ.get("GEMINI_API_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("GEMINI_API_PORT", "8787"))
    except ValueError:
        port = 0
    version = _probe_local_api(host, port)
    listening = version == "0.3.0"
    control = None
    if listening:
        with contextlib.suppress(ConsoleError, OSError, ValueError, RecursionError):
            control = _live_status(sdir)
    note = {
        "0.3.0": "0.3.0 运行中" if control else "0.3.0 已监听，管理套接字不可用",
        "M6": "检测到旧版 M6，已禁用 0.3 管理操作",
        "unknown": "端点身份或版本不匹配，已禁用管理操作",
        "offline": "未连接到本机 0.3 服务",
    }[version]
    try:
        keys = _client_keys(sdir)
        if not listening and not keys:
            keys = _legacy_keys(sdir)
        registry_available = control is not None
    except (ConsoleError, sqlite3.Error, OSError, TypeError, ValueError):
        keys, registry_available = [], False
        note += " · 客户端登记表不可用"
    protocols = [
        {"name": "OpenAI Chat Completions", "endpoint": "/v1/chat/completions", "status": "已监听" if listening else "未验证", "note": "Task 模式" if listening else "仅支持 Task 模式"},
        {"name": "OpenAI Responses", "endpoint": "/v1/responses", "status": "已监听" if listening else "未验证", "note": "Task 模式" if listening else "需客户端实测"},
        {"name": "Anthropic Messages", "endpoint": "/v1/messages", "status": "已监听" if listening else "未验证", "note": "Task 模式" if listening else "需客户端实测"},
        {"name": "Bridge Native Tasks", "endpoint": "/v1/turns", "status": "已监听" if listening else "未验证", "note": "原生任务接口"},
    ]

    return {
        "local_address": f"http://127.0.0.1:{port}",
        "listening": listening,
        "tailscale_enabled": False,
        "tailscale_address": "",
        "keys": keys,
        "protocols": protocols,
        "clients": CLIENT_COMPAT_SPECS,
        "management_api_available": control is not None,
        "registry_available": registry_available,
        "draining": control["draining"] if control else False,
        "turns": control["turns"] if include_turns and control else [],
        "note": note,
    }


def manage(sdir: Path, request: dict[str, Any]) -> dict[str, Any]:
    action = request.get("action")
    if action not in ("status", "create", "rotate", "revoke", "input", "cancel", "steer", "drain", "cluster", "intake", "quota"):
        raise ConsoleError("不支持的管理操作。")
    # Check again for every command. The view may still show an older snapshot.
    api = collect_api_service(sdir, include_turns=True)
    if action == "status":
        return {"api": api}
    if not api["management_api_available"]:
        raise ConsoleError(api["note"])
    if action in ('cluster','intake','quota'):
        if action!='cluster':
            if not _valid_node(request.get('node')):
                raise ConsoleError("节点名称无效。")
            command = {'action':action,'node':request.get('node')}
            if action=='intake':
                command['settings']=request.get('settings')
            _control(sdir,command)
        rows=_control(sdir,{'action':'cluster'})
        if not isinstance(rows, dict):
            raise ConsoleError("无法识别节点管理状态。")
        # Never forward remote turns or other private fields into the UI.
        return {'peers': [{key: row[key] for key in ('node', 'capacity', 'max_capacity', 'weight', 'draining', 'quota')
                           if key in row} for name, row in rows.items()
                          if _valid_node(name) and isinstance(row, dict) and row.get('node') == name]}
    if action in ("create", "rotate", "revoke"):
        from api_clients import ClientRegistry
        if not api["registry_available"]:
            raise ConsoleError("客户端登记表不可用。")
        client = request.get("client")
        name = request.get("name")
        if action == "create":
            if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
                raise ConsoleError("请输入 1 至 80 个可打印字符作为客户端名称。")
        elif not any(row["id"] == client and not row["revoked"] for row in api["keys"]):
            raise ConsoleError("该客户端不存在或已撤销。")
        registry = ClientRegistry(sdir / "api-v3" / "clients.sqlite3")
        if action == "create":
            _, token = registry.create(name)
            return {"token": token}
        if action == "rotate":
            return {"token": registry.rotate(client)}
        registry.revoke(client)
        return {}
    if action == "drain":
        if type(request.get("enabled")) is not bool:
            raise ConsoleError("接单设置无效。")
        _control(sdir, {"action": action, "enabled": request["enabled"]})
        return {}
    turn = next((t for t in api["turns"] if t["turn_id"] == request.get("turn_id")
                 and t["client"] == request.get("client")), None)
    if not turn or turn["status"] not in ("queued", "running", "needs_input", "verifying_delivery"):
        raise ConsoleError("任务已结束或状态已变化，请刷新核对。")
    body = request.get("body")
    if not isinstance(body, dict):
        raise ConsoleError("任务操作参数无效。")
    if action == "input":
        question = turn.get("question") or {}
        if (turn["status"] != "needs_input" or not question.get("id") or question["id"] != body.get("question_id")):
            raise ConsoleError("问题已更新或已被回答，请核对最新状态。")
        answers = body.get("answers")
        if (not isinstance(answers, list) or not answers
                or not all(isinstance(value, str) and value.strip() for value in answers)
                or len(set(answers)) != len(answers) or (len(answers) > 1 and not question["multiple"])):
            raise ConsoleError("回答格式或选项数量无效。")
        if "__skip__" in answers:
            if not question["skip"] or len(answers) != 1:
                raise ConsoleError("此问题不能跳过。")
        elif not (question["custom"] and len(answers) == 1) and not all(a in question["options"] for a in answers):
            raise ConsoleError("请从当前问题的选项中选择。")
        payload = {"question_id": question["id"], "answers": answers}
    elif action == "steer":
        if turn["status"] != "running" or not isinstance(body.get("text"), str) or not body["text"].strip():
            raise ConsoleError("仅可向运行中的任务追加非空指令。")
        payload = {"text": body["text"]}
    else:
        payload = {}
    _control(sdir, {"action": action, "turn_id": turn["turn_id"], "client": turn["client"], "body": payload})
    return {}


def collect_models(sdir: Path) -> list[dict[str, Any]]:
    live_rows: list[dict[str, Any]] = []
    updated_at = 0
    app_version = ""
    with open_sqlite_ro(sdir / "tasks.sqlite3") as db:
        if table_exists(db, "model_catalog"):
            row = db.execute("SELECT item FROM model_catalog WHERE mode='task'").fetchone()
            if row:
                try:
                    rec = json.loads(row["item"])
                    if isinstance(rec, dict):
                        updated_at = _safe_int(rec.get("updated_at"), 0)
                        app_version = str(rec.get("app_version") or "")
                        if isinstance(rec.get("models"), list):
                            live_rows = [m for m in rec["models"] if isinstance(m, dict)]
                except (TypeError, ValueError):
                    pass

    out: list[dict[str, Any]] = []
    for spec in CANONICAL_MODELS:
        matched = None
        for m in live_rows:
            lbl = str(m.get("label") or "").lower()
            if spec["id"].replace("gemini-", "") in lbl or (spec["id"] == "gemini-helium" and "hydrogen" in lbl):
                matched = m
                break
        efforts = [str(e) for e in (matched.get("efforts") or [])] if matched else []
        out.append({
            "id": spec["id"],
            "label": str(matched.get("label")) if matched and matched.get("label") else spec["label"],
            "compat_ids": spec["compat_ids"],
            "available": bool(matched.get("available")) if matched is not None else (spec["id"] == "gemini-auto" and any(bool(m.get("available")) for m in live_rows)),
            "selected": bool(matched.get("selected")) if matched is not None else False,
            "efforts": efforts,
            "updated_at": updated_at,
            "app_version": app_version,
            "source": "实时目录" if matched is not None else "契约映射（未采样到实时项）",
        })
    return out


def collect_scheduling_and_accounts(sdir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    _, node_accounts, pool_cfg = _load_pool_account_map(sdir)
    raw_nodes = pool_cfg["nodes"]
    sched_nodes: list[dict[str, Any]] = []
    grouped: dict[str, list[str]] = {}

    for row in raw_nodes:
        nid = row["id"]
        standby = bool(row.get("spillover_only"))
        acc = node_accounts[nid]
        grouped.setdefault(acc, []).append(nid)
        sched_nodes.append({
            "id": nid,
            "label": str(row.get("label") or nid),
            "role": "备用节点" if standby else "常规节点",
            "standby": standby,
            "weight": _safe_int(row.get("weight"), 1),
            "account_group": acc,
            "default_model": str(row.get("default_model") or "gemini-auto"),
            # The v1 schema requires an integer. Zero denotes unknown capacity.
            "target_slots": max(0, _safe_int(row.get("capacity", row.get("target_slots")))),
            "max_capacity": max(0, _safe_int(row.get("max_capacity"))) or None,
        })

    active_leases = 0
    sticky_count = 0
    default_node = str(pool_cfg.get("default_node") or "auto")
    with open_sqlite_ro(sdir / "pool-state.sqlite3") as db:
        if table_exists(db, "binding_leases"):
            row = db.execute("SELECT COUNT(*) FROM binding_leases WHERE expires_at > ?", (time.time(),)).fetchone()
            active_leases = int(row[0]) if row else 0
        if table_exists(db, "sticky_routes"):
            row = db.execute("SELECT COUNT(*) FROM sticky_routes").fetchone()
            sticky_count = int(row[0]) if row else 0
        if table_exists(db, "pool_settings"):
            row = db.execute("SELECT value FROM pool_settings WHERE key='default_node'").fetchone()
            if row and row[0]:
                default_node = str(row[0])

    scheduling = {
        "configured": pool_cfg["source"] in ("api-v3/config.json", "pool.json") and bool(raw_nodes),
        "source": pool_cfg["source"],
        "default_node": default_node,
        "prefer_local": bool(pool_cfg.get("prefer_local", False)),
        "allow_failover": bool(pool_cfg.get("allow_failover", True)),
        "sync_on_complete": bool(pool_cfg.get("sync_on_complete", True)),
        "lease_ttl": _safe_float(pool_cfg.get("lease_ttl"), 45.0),
        "probe_timeout": _safe_float(pool_cfg.get("probe_timeout"), 8.0),
        "active_leases_count": active_leases,
        "sticky_routes_count": sticky_count,
        "intake_paused": False,
        "intake_control_available": False,
        "nodes": sched_nodes,
    }

    groups_out = []
    for gid, members in sorted(grouped.items()):
        groups_out.append({
            "group_id": gid,
            "nodes": sorted(dict.fromkeys(members)),
            "quota_5h": "暂无官方数据源",
            "quota_weekly": "暂无官方数据源",
            "reset_5h": "未知",
            "reset_weekly": "未知",
            "sampled_at": 0,
            "has_official_data": False,
        })

    accounts = {
        "groups": groups_out,
        "note": "配额按账号组去重展示；当前未接入官方配额数据源，不显示虚构额度或账单。",
    }
    return scheduling, accounts


def collect_files(sdir: Path) -> dict[str, Any]:
    shared: list[dict[str, Any]] = []
    default_folder = ""
    default_file = sdir / "default-shared-folder"
    if default_file.is_file():
        with contextlib.suppress(OSError):
            default_folder = default_file.read_text(encoding="utf-8").strip()

    with open_sqlite_ro(sdir / "tasks.sqlite3") as db:
        if table_exists(db, "shared_folder"):
            for row in db.execute("SELECT path, name FROM shared_folder ORDER BY name COLLATE NOCASE, path").fetchall():
                p = str(row["path"])
                shared.append({
                    "path": p,
                    "name": str(row["name"]),
                    "is_default": p == default_folder,
                })

    managed: list[dict[str, Any]] = []
    if sdir.is_dir():
        for entry in sorted(sdir.iterdir(), key=lambda x: x.name):
            name = entry.name
            if entry.is_symlink() or name in ("api-key.json", "bridge.sock", "server.lock"):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            category = "数据库" if entry.suffix == ".sqlite3" else ("配置" if entry.suffix == ".json" else ("目录" if entry.is_dir() else "运行文件"))
            size_b = st.st_size if entry.is_file() else 0
            managed.append({
                "category": category,
                "name": name,
                "path": str(entry),
                "size_bytes": int(size_b),
                "modified_at": int(st.st_mtime),
            })

    return {
        "support_dir": str(sdir),
        "shared_folders": shared,
        "managed_items": managed[:40],
        "cleanup_note": "清理策略仅针对 Bridge 自管临时数据，不删除用户项目文件或 Gemini 原生会话。",
    }


def collect_permissions(sdir: Path) -> list[dict[str, Any]]:
    home = home_dir()
    agents_dir = home / "Library" / "LaunchAgents"
    # Reading these paths as the console could trigger consent for the wrong
    # process. Registration is never evidence of a Terminal Host grant.
    login_plist = any((agents_dir / f"{lbl}.plist").is_file() for lbl in (WATCHDOG_LABEL, TERMINAL_LABEL))

    return [
        {
            "id": "accessibility",
            "name": "辅助功能",
            "status": "待验证",
            "process": "Gemini Desktop Bridge.app",
            "last_error": "需结合实时桌面助手探针核对",
            "settings_url": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            "optional": False,
        },
        {
            "id": "input_monitoring",
            "name": "键盘事件（输入监控）",
            "status": "待验证",
            "process": "Gemini Desktop Bridge.app",
            "last_error": "未取得系统授权证据，不自动触发弹窗",
            "settings_url": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
            "optional": False,
        },
        {
            "id": "folder_access",
            "name": "目录读写",
            "status": "待验证",
            "process": "Gemini Terminal Host.app",
            "last_error": "需由专用终端宿主验证所选目录的读写权限。",
            "settings_url": "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders",
            "optional": False,
        },
        {
            "id": "full_disk_access",
            "name": "完全磁盘访问（可选）",
            "status": "待验证",
            "process": "Terminal Host",
            "last_error": "按需启用，目录授权优先",
            "settings_url": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
            "optional": True,
        },
        {
            "id": "automation",
            "name": "自动化",
            "status": "待验证",
            "process": "Gemini Desktop Bridge.app",
            "last_error": "未取得系统授权证据",
            "settings_url": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation",
            "optional": False,
        },
        {
            "id": "notifications",
            "name": "通知",
            "status": "待验证",
            "process": "Gemini Bridge.app",
            "last_error": "未取得系统授权证据",
            "settings_url": "x-apple.systempreferences:com.apple.Notifications-Settings.extension",
            "optional": True,
        },
        {
            "id": "login_items",
            "name": "登录项",
            "status": "检测到启动配置" if login_plist else "待验证",
            "process": "Gemini Bridge.app / LaunchAgents",
            "last_error": "" if login_plist else "未检测到本机 LaunchAgent 配置，菜单栏登录项由系统管理",
            "settings_url": "x-apple.systempreferences:com.apple.LoginItems-Settings.extension",
            "optional": False,
        },
    ]


def collect_releases(sdir: Path) -> dict[str, Any]:
    manifest = read_json_or_plist(sdir / "bridge-release.json")
    backups_dir = sdir / "unified-backups"
    backups: list[str] = []
    if backups_dir.is_dir():
        backups = sorted([p.name for p in backups_dir.iterdir() if p.is_dir() and (p/'plan.json').is_file()], reverse=True)[:10]
    return {
        "local_host": _load_pool_account_map(sdir)[0],
        "current_version": str(manifest.get("version") or "未登记"),
        "current_release": str(manifest.get("release") or "未登记"),
        "arch": platform.machine(),
        "available_version": "未配置更新源",
        "verification": "已读取本机清单" if manifest else "未找到 bridge-release.json",
        "backups": backups,
        "upgrade_api_available": False,
        "pairing_api_available": False,
        "update_policy": "自动检查、手动安装（串行节点升级，失败恢复并暂停）",
    }


def collect_onboarding(sdir: Path, api_info: dict[str, Any], perms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    gemini_installed = (Path("/Applications/Gemini.app").exists() or (home_dir() / "Applications/Gemini.app").exists())
    folder_perm = next((p["status"] for p in perms if p["id"] == "folder_access"), "待验证")
    return [
        {"id": "gemini_app", "title": "Gemini Desktop 安装及登录", "status": "已检测到应用（登录态待核对）" if gemini_installed else "待验证"},
        {"id": "signing_ax", "title": "签名与辅助功能", "status": "待验证"},
        {"id": "runtime", "title": "内置运行环境", "status": "待验证"},
        {"id": "folder_access", "title": "终端文件访问", "status": folder_perm},
        {"id": "mcp", "title": "MCP 连接", "status": "待结合实时节点探针核对"},
        {"id": "api_service", "title": "API 服务", "status": api_info["note"]},
        {"id": "pairing", "title": "可信设备配对", "status": "在节点管理页核对配对配置和管理授权"},
    ]


def collect_bundle(range_name: str = "7d", start_ts: int | None = None, end_ts: int | None = None) -> dict[str, Any]:
    sdir = support_dir()
    tasks, requests = collect_tasks_and_requests(sdir)
    sa_runs = collect_superagent_runs(sdir)
    usage = compute_usage(requests, sa_runs, range_name=range_name, start_ts=start_ts, end_ts=end_ts)
    api_info = collect_api_service(sdir)
    models = collect_models(sdir)
    scheduling, accounts = collect_scheduling_and_accounts(sdir)
    scheduling["intake_control_available"] = api_info["management_api_available"]
    scheduling["intake_paused"] = api_info["draining"]
    files = collect_files(sdir)
    perms = collect_permissions(sdir)
    releases = collect_releases(sdir)
    onboarding = collect_onboarding(sdir, api_info, perms)

    return {
        "schema_version": 1,
        "generated_at": int(time.time()),
        "support_dir": str(sdir),
        "tasks": tasks,
        "requests": requests[:200],
        "usage": usage,
        "superagent_runs": sa_runs,
        "api_service": api_info,
        "models": models,
        "scheduling": scheduling,
        "accounts": accounts,
        "files": files,
        "permissions": perms,
        "retention": DEFAULT_RETENTION_RULES,
        "releases": releases,
        "onboarding": onboarding,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local data helper for Gemini Bridge 0.3 Console.")
    parser.add_argument("action", choices=("bundle", "task-detail", "usage-csv", "manage"))
    parser.add_argument("--task-id", default="")
    parser.add_argument("--range", dest="range_name", default="7d", choices=("today", "7d", "30d", "custom"))
    parser.add_argument("--start", type=int, default=None)
    parser.add_argument("--end", type=int, default=None)
    args = parser.parse_args(argv)

    sdir = support_dir()
    if args.action == "manage":
        try:
            raw = sys.stdin.buffer.read(65537)
            request = json.loads(raw) if len(raw) <= 65536 else None
            if not isinstance(request, dict):
                raise ConsoleError("管理请求无效或过长。")
            payload = {"ok": True, **manage(sdir, request)}
        except ConsoleError as exc:
            payload = {"ok": False, "error": str(exc)}
        except Exception:
            # Never echo exception text, input, task content or credentials.
            payload = {"ok": False, "error": "无法确认操作结果，请刷新核对后再操作。"}
        print(json.dumps(payload))
        return 0
    if args.action == "bundle":
        payload = collect_bundle(range_name=args.range_name, start_ts=args.start, end_ts=args.end)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    if args.action == "task-detail":
        if not args.task_id.strip():
            print("Missing --task-id", file=sys.stderr)
            return 2
        payload = collect_task_detail(sdir, args.task_id.strip())
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    if args.action == "usage-csv":
        _, requests = collect_tasks_and_requests(sdir, limit=2000)
        sa_runs = collect_superagent_runs(sdir)
        usage = compute_usage(requests, sa_runs, range_name=args.range_name, start_ts=args.start, end_ts=args.end)
        sys.stdout.write(render_usage_csv(usage, requests))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
