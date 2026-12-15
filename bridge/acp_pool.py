#!/usr/bin/env python3
"""ACP-first multi-host pool router for Gemini Desktop Bridge.

Routes ACP sessions across multiple Macs signed into the same Gemini account
(for example, win-mac and lamac) with:
  1. Automatic idle-based session allocation (parallel non-intrusive node probes
     + short-lived inflight leases + LRU tie-breaking across idle nodes).
  2. Device stickiness (session/binding/thread affinity persisted in SQLite so
     follow-up turns, /sync, steer, and elicitation stay on the owning device).
  3. Same-account synchronization & failover (mirrors conversation bindings and
     sticky ownership across peers, and fails over cleanly to an idle peer if
     the sticky node goes offline).
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

import acp
import acp_errors
import remote_acp

SILENT_FAILOVER_ERROR_MARKERS = (
    "screen_locked",
    "锁屏",
    "watchdog_restarting",
    "window_unavailable",
    "未找到可用的 gemini 窗口",
    "app_unresponsive",
    "daemon_restarting",
    "daemon_unavailable",
    "accessibility_required",
    "辅助功能权限",
    "gemini_not_frontmost",
    "无法将 gemini 切换到前台",
    "disconnected",
    "worker for node",
    "is not running",
    "gemini desktop 暂时未能响应",
)

_FAILOVER_FORBIDDEN_MARKERS = (
    "may have received the message",
    "可能已收到该消息",
    "submission_unconfirmed",
    "already has a prompt in progress",
    "已有正在进行中的请求",
)


def is_silent_failover_error(error_message: str) -> bool:
    """Return True when a worker error clearly happened pre-submit and is safe to silently reroute."""
    lower = (error_message or "").lower()
    if not lower:
        return False
    if any(tok in lower for tok in _FAILOVER_FORBIDDEN_MARKERS):
        return False
    return any(tok in lower for tok in SILENT_FAILOVER_ERROR_MARKERS)


SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "Gemini Desktop Bridge"
DEFAULT_POOL_CONFIG = SUPPORT_DIR / "pool.json"
DEFAULT_STATE_DB = SUPPORT_DIR / "pool-state.sqlite3"
DEFAULT_POOL_LOG = Path.home() / "Library" / "Logs" / "gemini-acp-pool.log"
EMPTY_PROBE_SESSION_PREFIX = "gemini-acp-session-e3b0c44298fc1c149afbf4c8-"
DEFAULT_PROBE_TIMEOUT = 4.0
DEFAULT_LEASE_TTL = 45.0
DEFAULT_BINDING_LEASE_TTL = 180.0
DEFAULT_CIRCUIT_COOLDOWN = 30.0
DEFAULT_REMOTE_ACP = remote_acp.DEFAULT_REMOTE_ACP
DEFAULT_REMOTE_PYTHON = remote_acp.DEFAULT_REMOTE_PYTHON
DEFAULT_SSH = remote_acp.DEFAULT_SSH
STDOUT_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_POOL_LOG_MAX_BYTES = 2 * 1024 * 1024
_ACTIVE_ROUTER = None
_UNSET = object()
POOL_HOT_RELOAD_ENV = "GEMINI_BRIDGE_POOL_HOT_RELOAD"
POOL_HOT_STATE_ENV = "GEMINI_BRIDGE_POOL_HOT_STATE_FILE"
ENV_CONFIG_ID = "environment"
ENV_AUTO_VALUE = "auto"
ENV_COMMAND = {
    "name": "env",
    "description": "查看或指定当前会话 / 全局默认的工作环境（执行节点）",
    "input": {"hint": "[status | <node|auto> | default <node|auto>]"},
}


def _is_probe_session_id(session_id: str | None) -> bool:
    """True for ephemeral T3 catalog/health probe session IDs that never send prompts."""
    if not isinstance(session_id, str) or not session_id:
        return False
    return session_id == acp.PROBE_SESSION or session_id.startswith(EMPTY_PROBE_SESSION_PREFIX)


def _pool_log(message: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [acp_pool] {message}\n"
    with _LOG_LOCK:
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except OSError:
            pass
        log_path_env = os.environ.get("GEMINI_BRIDGE_POOL_LOG", "").strip()
        if log_path_env == "-":
            return
        log_path = Path(log_path_env).expanduser() if log_path_env else DEFAULT_POOL_LOG
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if log_path.exists() and log_path.stat().st_size > _POOL_LOG_MAX_BYTES:
                backup = log_path.with_suffix(log_path.suffix + ".1")
                with contextlib.suppress(OSError):
                    log_path.replace(backup)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


class PoolError(RuntimeError):
    """Pool routing or scheduling failure."""


@dataclass
class NodeConfig:
    id: str
    hosts: list[str]
    is_local: bool = False
    label: str | None = None
    remote_acp: str = DEFAULT_REMOTE_ACP
    remote_python: str = DEFAULT_REMOTE_PYTHON
    ssh: str = DEFAULT_SSH
    port: int | None = None
    identity: str | None = None
    weight: int = 1
    extra_env: dict[str, str] = field(default_factory=dict)

    def local_acp_path(self) -> str:
        return str(Path(self.remote_acp).expanduser())

    def display_name(self) -> str:
        label = (self.label or "").strip()
        if label and label != self.id:
            return f"{label} ({self.id})"
        return self.id


@dataclass
class PoolConfig:
    nodes: list[NodeConfig]
    account: str = "default"
    self_node: str | None = None
    default_node: str | None = None
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT
    lease_ttl: float = DEFAULT_LEASE_TTL
    allow_failover: bool = True
    prefer_local: bool = False
    sync_on_complete: bool = True
    state_db: Path = DEFAULT_STATE_DB

    def node_by_id(self, node_id: str) -> NodeConfig | None:
        for node in self.nodes:
            if node.id == node_id:
                return node
        return None

    def resolve_node_target(self, raw: str | None) -> str | None:
        """Resolve a user-supplied environment name/id into a node_id or None (auto)."""
        token = (raw or "").strip()
        if not token or token.lower() in {ENV_AUTO_VALUE, "自动", "自动调度"}:
            return None
        for node in self.nodes:
            if node.id == token:
                return node.id
        lower = token.lower()
        for node in self.nodes:
            if node.id.lower() == lower:
                return node.id
        for node in self.nodes:
            label = (node.label or "").strip()
            if label and label.lower() == lower:
                return node.id
        available = ", ".join([ENV_AUTO_VALUE, *(n.display_name() for n in self.nodes)])
        raise PoolError(f"未找到工作环境 '{token}'。可选环境：{available}")


def _parse_nodes_spec(spec: str, *, self_node: str | None = None, defaults: dict | None = None) -> list[NodeConfig]:
    """Parse --nodes spec like 'win-mac=hackintosh-ula|win-mac,lamac=local' or 'win-mac,lamac'."""
    defaults = defaults or {}
    nodes: list[NodeConfig] = []
    for raw_item in (spec or "").split(","):
        item = raw_item.strip()
        if not item:
            continue
        if "=" in item:
            node_id, hosts_raw = item.split("=", 1)
            node_id = node_id.strip()
            hosts = [h.strip() for h in hosts_raw.split("|") if h.strip()]
        else:
            node_id = item
            hosts = [item]
        if not node_id:
            continue
        is_local = (hosts == ["local"]) or (self_node is not None and node_id == self_node)
        if is_local:
            hosts = ["local"]
        nodes.append(
            NodeConfig(
                id=node_id,
                hosts=hosts,
                is_local=is_local,
                remote_acp=defaults.get("remote_acp", remote_acp.DEFAULT_REMOTE_ACP),
                remote_python=defaults.get("remote_python", remote_acp.DEFAULT_REMOTE_PYTHON),
                ssh=defaults.get("ssh", remote_acp.DEFAULT_SSH),
                port=defaults.get("port"),
                identity=defaults.get("identity"),
            )
        )
    return nodes


def load_pool_config(options) -> PoolConfig:
    """Build PoolConfig from JSON config file and/or CLI/env overrides."""
    config_path = getattr(options, "config", None) or os.environ.get("GEMINI_BRIDGE_POOL_CONFIG")
    data: dict = {}
    if config_path:
        path = Path(config_path).expanduser()
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
        elif getattr(options, "config", None):
            raise PoolError(f"Pool config file not found: {path}")
    elif not getattr(options, "nodes", None) and not os.environ.get("GEMINI_BRIDGE_POOL_NODES"):
        if DEFAULT_POOL_CONFIG.is_file():
            data = json.loads(DEFAULT_POOL_CONFIG.read_text(encoding="utf-8"))

    self_node = (
        getattr(options, "self_node", None)
        or os.environ.get("GEMINI_BRIDGE_POOL_SELF")
        or data.get("self_node")
    )
    defaults = {
        "remote_acp": getattr(options, "remote_acp", None) or data.get("remote_acp") or remote_acp.DEFAULT_REMOTE_ACP,
        "remote_python": getattr(options, "remote_python", None) or data.get("remote_python") or remote_acp.DEFAULT_REMOTE_PYTHON,
        "ssh": getattr(options, "ssh", None) or data.get("ssh") or remote_acp.DEFAULT_SSH,
        "port": getattr(options, "port", None) or data.get("port"),
        "identity": getattr(options, "identity", None) or data.get("identity"),
    }

    nodes_spec = getattr(options, "nodes", None) or os.environ.get("GEMINI_BRIDGE_POOL_NODES")
    nodes: list[NodeConfig] = []
    if nodes_spec:
        nodes = _parse_nodes_spec(nodes_spec, self_node=self_node, defaults=defaults)
    elif isinstance(data.get("nodes"), list):
        for entry in data["nodes"]:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            node_id = str(entry["id"]).strip()
            raw_hosts = entry.get("hosts")
            if isinstance(raw_hosts, str):
                hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
            elif isinstance(raw_hosts, list):
                hosts = [str(h).strip() for h in raw_hosts if str(h).strip()]
            else:
                hosts = [node_id]
            is_local = bool(entry.get("is_local")) or hosts == ["local"] or (self_node is not None and node_id == self_node)
            if is_local:
                hosts = ["local"]
            nodes.append(
                NodeConfig(
                    id=node_id,
                    hosts=hosts,
                    is_local=is_local,
                    label=str(entry["label"]).strip() if entry.get("label") else None,
                    remote_acp=str(entry.get("remote_acp") or defaults["remote_acp"]),
                    remote_python=str(entry.get("remote_python") or defaults["remote_python"]),
                    ssh=str(entry.get("ssh") or defaults["ssh"]),
                    port=entry.get("port", defaults["port"]),
                    identity=entry.get("identity", defaults["identity"]),
                    weight=int(entry.get("weight", 1) or 1),
                    extra_env=dict(entry.get("env") or {}),
                )
            )

    if not nodes:
        raise PoolError("No pool nodes configured. Provide --nodes or a pool.json config file.")

    state_db = Path(
        getattr(options, "state_db", None)
        or os.environ.get("GEMINI_BRIDGE_POOL_STATE_DB")
        or data.get("state_db")
        or str(DEFAULT_STATE_DB)
    ).expanduser()
    allow_failover = not bool(getattr(options, "strict_sticky", False))
    if "allow_failover" in data and not getattr(options, "strict_sticky", False):
        allow_failover = bool(data["allow_failover"])

    raw_default_node = (
        getattr(options, "default_node", None)
        or os.environ.get("GEMINI_BRIDGE_POOL_DEFAULT_NODE")
        or data.get("default_node")
    )
    cfg = PoolConfig(
        nodes=nodes,
        account=str(data.get("account") or "default"),
        self_node=self_node,
        default_node=None,
        probe_timeout=float(getattr(options, "probe_timeout", None) or data.get("probe_timeout_seconds") or DEFAULT_PROBE_TIMEOUT),
        lease_ttl=float(data.get("lease_ttl_seconds") or DEFAULT_LEASE_TTL),
        allow_failover=allow_failover,
        prefer_local=bool(getattr(options, "prefer_local", False) or data.get("prefer_local", False)),
        sync_on_complete=bool(data.get("sync_on_complete", True)),
        state_db=state_db,
    )
    if raw_default_node is not None:
        cfg.default_node = cfg.resolve_node_target(str(raw_default_node))
    return cfg


class PoolStateStore:
    """SQLite-backed sticky routing table, inflight allocation leases, and LRU history."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, timeout=5.0)
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def _init_db(self) -> None:
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS sticky_routes ("
                    "key TEXT PRIMARY KEY, "
                    "node_id TEXT NOT NULL, "
                    "binding_id TEXT, "
                    "conversation_id TEXT, "
                    "robin_conversation_id TEXT, "
                    "title TEXT, "
                    "preferred_node TEXT, "
                    "updated_at REAL NOT NULL, "
                    "last_used_at REAL NOT NULL)"
                )
                cols = {row[1] for row in db.execute("PRAGMA table_info(sticky_routes)").fetchall()}
                if "robin_conversation_id" not in cols:
                    db.execute("ALTER TABLE sticky_routes ADD COLUMN robin_conversation_id TEXT")
                if "preferred_node" not in cols:
                    db.execute("ALTER TABLE sticky_routes ADD COLUMN preferred_node TEXT")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS pool_settings ("
                    "key TEXT PRIMARY KEY, "
                    "value TEXT NOT NULL, "
                    "updated_at REAL NOT NULL)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sticky_binding ON sticky_routes(binding_id)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sticky_robin ON sticky_routes(robin_conversation_id)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS node_leases ("
                    "lease_id TEXT PRIMARY KEY, "
                    "node_id TEXT NOT NULL, "
                    "session_key TEXT, "
                    "created_at REAL NOT NULL, "
                    "expires_at REAL NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS binding_leases ("
                    "binding_id TEXT PRIMARY KEY, "
                    "owner_node TEXT NOT NULL, "
                    "session_key TEXT, "
                    "updated_at REAL NOT NULL, "
                    "expires_at REAL NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS node_history ("
                    "node_id TEXT PRIMARY KEY, "
                    "last_assigned_at REAL NOT NULL)"
                )
                now = time.time()
                db.execute("DELETE FROM node_leases WHERE expires_at <= ?", (now,))
                db.execute(
                    "DELETE FROM sticky_routes WHERE key LIKE ?",
                    (f"session:{EMPTY_PROBE_SESSION_PREFIX}%",),
                )

    def lookup_sticky(self, keys: list[str]) -> dict | None:
        clean = [k for k in keys if isinstance(k, str) and k]
        if not clean:
            return None
        placeholders = ",".join("?" for _ in clean)
        with self.lock, contextlib.closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT key, node_id, binding_id, conversation_id, robin_conversation_id, title, preferred_node, updated_at, last_used_at "
                f"FROM sticky_routes WHERE key IN ({placeholders}) ORDER BY updated_at DESC",
                clean,
            ).fetchall()
            if not rows:
                return None
            # Prefer exact key order if timestamps are close, otherwise newest updated_at.
            by_key = {row[0]: row for row in rows}
            chosen = None
            for k in clean:
                if k in by_key:
                    chosen = by_key[k]
                    break
            if chosen is None:
                chosen = rows[0]
            pref = chosen[6]
            if not pref:
                for row in rows:
                    if row[6]:
                        pref = row[6]
                        break
            return {
                "key": chosen[0],
                "node_id": chosen[1],
                "binding_id": chosen[2],
                "conversation_id": chosen[3],
                "robin_conversation_id": chosen[4],
                "title": chosen[5],
                "preferred_node": pref or None,
                "updated_at": chosen[7],
                "last_used_at": chosen[8],
            }

    def record_sticky(
        self,
        keys: list[str],
        node_id: str,
        *,
        binding_id: str | None = None,
        conversation_id: str | None = None,
        robin_conversation_id: str | None = None,
        title: str | None = None,
        preferred_node=_UNSET,
        updated_at: float | None = None,
    ) -> None:
        clean = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k))
        if not clean or not node_id:
            return
        now = time.time()
        ts = float(updated_at) if updated_at is not None else now
        update_pref = preferred_node is not _UNSET
        pref_val = ((str(preferred_node).strip() or None) if preferred_node is not None else None) if update_pref else None
        pref_clause = "preferred_node=excluded.preferred_node, " if update_pref else ""
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                for key in clean:
                    db.execute(
                        "INSERT INTO sticky_routes("
                        "key, node_id, binding_id, conversation_id, robin_conversation_id, title, preferred_node, updated_at, last_used_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET "
                        "node_id=excluded.node_id, "
                        "binding_id=COALESCE(excluded.binding_id, sticky_routes.binding_id), "
                        "conversation_id=COALESCE(excluded.conversation_id, sticky_routes.conversation_id), "
                        "robin_conversation_id=COALESCE(excluded.robin_conversation_id, sticky_routes.robin_conversation_id), "
                        "title=COALESCE(NULLIF(excluded.title, ''), sticky_routes.title), "
                        f"{pref_clause}"
                        "updated_at=MAX(sticky_routes.updated_at, excluded.updated_at), "
                        "last_used_at=excluded.last_used_at",
                        (key, node_id, binding_id, conversation_id, robin_conversation_id, title or "", pref_val, ts, now),
                    )
                db.execute(
                    "INSERT INTO node_history(node_id, last_assigned_at) VALUES (?, ?) "
                    "ON CONFLICT(node_id) DO UPDATE SET last_assigned_at=MAX(node_history.last_assigned_at, excluded.last_assigned_at)",
                    (node_id, now),
                )

    def get_setting(self, key: str) -> str | None:
        if not key:
            return None
        with self.lock, contextlib.closing(self._connect()) as db:
            row = db.execute("SELECT value FROM pool_settings WHERE key=?", (key,)).fetchone()
            return row[0] if row is not None else None

    def set_setting(self, key: str, value: str | None) -> None:
        if not key:
            return
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                if value is None or not str(value).strip():
                    db.execute("DELETE FROM pool_settings WHERE key=?", (key,))
                else:
                    db.execute(
                        "INSERT INTO pool_settings(key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (key, str(value).strip(), now),
                    )

    def acquire_binding_lease(
        self,
        binding_id: str,
        owner_node: str,
        *,
        session_key: str | None = None,
        ttl: float = DEFAULT_BINDING_LEASE_TTL,
    ) -> None:
        if not binding_id or not owner_node:
            return
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute("DELETE FROM binding_leases WHERE expires_at <= ?", (now,))
                db.execute(
                    "INSERT INTO binding_leases(binding_id, owner_node, session_key, updated_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(binding_id) DO UPDATE SET "
                    "owner_node=excluded.owner_node, "
                    "session_key=excluded.session_key, "
                    "updated_at=excluded.updated_at, "
                    "expires_at=excluded.expires_at",
                    (binding_id, owner_node, session_key or "", now, now + ttl),
                )

    def release_binding_lease(self, binding_id: str | None, *, owner_node: str | None = None) -> None:
        if not binding_id:
            return
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                if owner_node:
                    db.execute(
                        "DELETE FROM binding_leases WHERE binding_id=? AND owner_node=?",
                        (binding_id, owner_node),
                    )
                else:
                    db.execute("DELETE FROM binding_leases WHERE binding_id=?", (binding_id,))

    def lookup_binding_lease(self, binding_id: str | None) -> dict | None:
        if not binding_id:
            return None
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            row = db.execute(
                "SELECT binding_id, owner_node, session_key, updated_at, expires_at "
                "FROM binding_leases WHERE binding_id=? AND expires_at > ?",
                (binding_id, now),
            ).fetchone()
            if row is None:
                return None
            return {
                "binding_id": row[0],
                "owner_node": row[1],
                "session_key": row[2],
                "updated_at": row[3],
                "expires_at": row[4],
            }

    def active_binding_leases(self) -> list[dict]:
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            rows = db.execute(
                "SELECT binding_id, owner_node, session_key, updated_at, expires_at "
                "FROM binding_leases WHERE expires_at > ? ORDER BY updated_at DESC",
                (now,),
            ).fetchall()
            return [
                {
                    "binding_id": r[0],
                    "owner_node": r[1],
                    "session_key": r[2],
                    "updated_at": r[3],
                    "expires_at": r[4],
                }
                for r in rows
            ]

    def touch_sticky(self, keys: list[str]) -> None:
        clean = [k for k in keys if isinstance(k, str) and k]
        if not clean:
            return
        now = time.time()
        placeholders = ",".join("?" for _ in clean)
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute(f"UPDATE sticky_routes SET last_used_at=? WHERE key IN ({placeholders})", [now, *clean])

    def acquire_lease(self, node_id: str, session_key: str | None = None, ttl: float = DEFAULT_LEASE_TTL) -> str:
        lease_id = "lease-" + uuid.uuid4().hex
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute("DELETE FROM node_leases WHERE expires_at <= ?", (now,))
                db.execute(
                    "INSERT INTO node_leases(lease_id, node_id, session_key, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (lease_id, node_id, session_key or "", now, now + ttl),
                )
                db.execute(
                    "INSERT INTO node_history(node_id, last_assigned_at) VALUES (?, ?) "
                    "ON CONFLICT(node_id) DO UPDATE SET last_assigned_at=MAX(node_history.last_assigned_at, excluded.last_assigned_at)",
                    (node_id, now),
                )
        return lease_id

    def release_lease(self, lease_id: str | None) -> None:
        if not lease_id:
            return
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute("DELETE FROM node_leases WHERE lease_id=?", (lease_id,))

    def active_lease_counts(self) -> dict[str, int]:
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            rows = db.execute(
                "SELECT node_id, COUNT(*) FROM node_leases WHERE expires_at > ? GROUP BY node_id",
                (now,),
            ).fetchall()
            return {row[0]: int(row[1]) for row in rows}

    def last_assigned_map(self) -> dict[str, float]:
        with self.lock, contextlib.closing(self._connect()) as db:
            rows = db.execute("SELECT node_id, last_assigned_at FROM node_history").fetchall()
            return {row[0]: float(row[1]) for row in rows}

    def list_sticky(self, limit: int = 50) -> list[dict]:
        with self.lock, contextlib.closing(self._connect()) as db:
            rows = db.execute(
                "SELECT key, node_id, binding_id, conversation_id, title, preferred_node, updated_at, last_used_at "
                "FROM sticky_routes ORDER BY last_used_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "key": r[0],
                    "node_id": r[1],
                    "binding_id": r[2],
                    "conversation_id": r[3],
                    "title": r[4],
                    "preferred_node": r[5] or None,
                    "updated_at": r[6],
                    "last_used_at": r[7],
                }
                for r in rows
            ]


def _ssh_exec_args(node: NodeConfig, remote_cmd: str, *, connect_timeout: int = 5) -> list[str]:
    host_spec = ",".join(node.hosts)
    dummy = argparse.Namespace(
        host=host_spec,
        ssh=node.ssh,
        port=node.port,
        identity=node.identity,
    )
    chosen_host = remote_acp.choose_host(dummy, host_spec)
    args = [
        node.ssh,
        "-T",
        "-o", "RequestTTY=no",
        "-o", "BatchMode=yes",
        "-o", "LogLevel=ERROR",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "ControlPersist=no",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
    ]
    if node.port is not None:
        args.extend(["-p", str(node.port)])
    if node.identity:
        args.extend(["-i", node.identity])
    args.extend([chosen_host, remote_cmd])
    return args


def _acp_cli_command(node: NodeConfig, cli_args: list[str], *, connect_timeout: int = 5) -> list[str]:
    if node.is_local:
        return [node.remote_python, node.local_acp_path(), *cli_args]
    parts = [
        "/usr/bin/env",
        "PYTHONUNBUFFERED=1",
        remote_acp.shell_path(node.remote_python),
        remote_acp.shell_path(node.remote_acp),
        *(remote_acp.shlex.quote(arg) for arg in cli_args),
    ]
    return _ssh_exec_args(node, " ".join(parts), connect_timeout=connect_timeout)


def _acp_worker_command(node: NodeConfig) -> list[str]:
    if node.is_local:
        return [node.remote_python, node.local_acp_path()]
    host_spec = ",".join(node.hosts)
    opts = argparse.Namespace(
        host=host_spec,
        remote_acp=node.remote_acp,
        remote_python=node.remote_python,
        ssh=node.ssh,
        port=node.port,
        identity=node.identity,
    )
    opts.host = remote_acp.choose_host(opts, host_spec)
    return remote_acp.ssh_arguments(opts)


def probe_node(
    node: NodeConfig,
    *,
    with_bindings: bool = False,
    find_session: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    run_fn=subprocess.run,
) -> dict:
    """Query a node's fast non-intrusive --node-status JSON."""
    cli = ["--node-status"]
    if with_bindings:
        cli.append("--with-bindings")
    if find_session:
        cli.extend(["--find-session", find_session])
    cmd = _acp_cli_command(node, cli, connect_timeout=max(2, int(timeout)))
    started = time.monotonic()
    try:
        done = run_fn(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        if done.returncode != 0:
            err = (done.stderr or done.stdout or f"exit={done.returncode}").strip()
            return {
                "node_id": node.id,
                "is_local": node.is_local,
                "reachable": False,
                "ready": False,
                "idle": False,
                "load_score": None,
                "latency_ms": latency_ms,
                "error": err[:240],
            }
        data = json.loads(done.stdout.strip().splitlines()[-1])
        data.update(
            node_id=node.id,
            is_local=node.is_local,
            reachable=True,
            latency_ms=latency_ms,
        )
        return data
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {
            "node_id": node.id,
            "is_local": node.is_local,
            "reachable": False,
            "ready": False,
            "idle": False,
            "load_score": None,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "error": str(error)[:240],
        }


def probe_all_nodes(
    nodes: list[NodeConfig],
    *,
    with_bindings: bool = False,
    find_session: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    probe_fn=probe_node,
) -> dict[str, dict]:
    """Probe all pool nodes concurrently and return {node_id: status_dict}."""
    results: dict[str, dict] = {}
    if not nodes:
        return results
    with ThreadPoolExecutor(max_workers=len(nodes)) as executor:
        futures = {
            executor.submit(
                probe_fn,
                node,
                with_bindings=with_bindings,
                find_session=find_session,
                timeout=timeout,
            ): node.id
            for node in nodes
        }
        for future in as_completed(futures):
            node_id = futures[future]
            try:
                results[node_id] = future.result()
            except Exception as error:  # noqa: BLE001
                results[node_id] = {
                    "node_id": node_id,
                    "reachable": False,
                    "ready": False,
                    "idle": False,
                    "load_score": None,
                    "error": str(error)[:240],
                }
    return results


def select_idle_node(
    probes: dict[str, dict],
    state_store: PoolStateStore,
    *,
    prefer_local: bool = False,
    exclude_nodes: set[str] | tuple[str, ...] = (),
) -> dict:
    """Pick the best ready node for an unbound new session using exact 4D concurrency invariants.

    Strict lexicographic order (only across `ready == True` nodes — never falls back to unready nodes):
      1. `one_active_busy == False` and no inflight new-session lease (free `one_active` slot)
      2. `send_window_busy == False` and `high_priority_depth == 0` (free submission critical section)
      3. `runtime_kind == "native"` preferred over `"maclator"` (4s vs 20s captureWait)
      4. `ui_busy == False`
      5. Lowest `active_binding_count` (or fallback from `active_tasks`/`load_score`)
      6. Lowest inflight allocation lease count
      7. LRU (`last_assigned_at`) to spread concurrent sessions evenly
      8. Optional `prefer_local`, then latency & node_id
    """
    excluded = set(exclude_nodes)
    leases = state_store.active_lease_counts()
    last_assigned = state_store.last_assigned_map()

    ready_candidates = [
        probe for node_id, probe in probes.items()
        if node_id not in excluded
        and probe.get("ready")
        and int(probe.get("ax_consecutive_timeouts") or 0) < 3
    ]
    if ready_candidates:
        def sort_key(p: dict):
            nid = p["node_id"]
            lease_count = leases.get(nid, 0)
            one_active_busy = bool(p.get("one_active_busy"))
            one_active_rank = 1 if (one_active_busy or lease_count > 0) else 0
            send_busy = bool(p.get("send_window_busy")) or int(p.get("high_priority_depth") or 0) > 0
            send_rank = 1 if send_busy else 0
            runtime_kind = p.get("runtime_kind")
            runtime_rank = 0 if runtime_kind == "native" else 1
            ui_rank = 1 if p.get("ui_busy") else 0
            if p.get("active_binding_count") is not None:
                active_bindings = int(p["active_binding_count"])
            elif p.get("active_tasks") is not None:
                active_bindings = int(p["active_tasks"])
            elif p.get("load_score") is not None:
                active_bindings = max(0, int(p["load_score"]) // 40)
            else:
                active_bindings = 0 if p.get("idle") else 1
            lru = last_assigned.get(nid, 0.0)
            local_rank = 0 if (prefer_local and p.get("is_local")) else 1
            latency = float(p.get("latency_ms") or 0.0)
            return (
                one_active_rank,
                send_rank,
                runtime_rank,
                ui_rank,
                active_bindings,
                lease_count,
                lru,
                local_rank,
                latency,
                nid,
            )

        ready_candidates.sort(key=sort_key)
        return ready_candidates[0]

    summary = ", ".join(
        f"{nid}({p.get('block_reason') or p.get('error') or ('excluded' if nid in excluded else 'not_ready')})"
        for nid, p in sorted(probes.items())
    )
    raise PoolError(f"No ready Gemini Bridge node available: {summary}")


def export_node_bindings(
    node: NodeConfig,
    *,
    since: float = 0.0,
    binding_id: str | None = None,
    timeout: float = 8.0,
    run_fn=subprocess.run,
) -> list[dict]:
    cli = ["--export-bindings"]
    if since > 0:
        cli.extend(["--since", str(since)])
    if binding_id:
        cli.extend(["--binding", binding_id])
    cmd = _acp_cli_command(node, cli, connect_timeout=max(2, int(timeout)))
    done = run_fn(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise PoolError(f"export-bindings failed on {node.id}: {(done.stderr or done.stdout).strip()[:200]}")
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    return payload.get("bindings") or []


def import_node_bindings(
    node: NodeConfig,
    bindings: list[dict],
    *,
    timeout: float = 8.0,
    run_fn=subprocess.run,
) -> dict:
    if not bindings:
        return {"imported": 0, "updated": 0, "skipped": 0}
    cmd = _acp_cli_command(node, ["--import-bindings"], connect_timeout=max(2, int(timeout)))
    raw = json.dumps({"bindings": bindings}, ensure_ascii=False)
    done = run_fn(cmd, input=raw, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise PoolError(f"import-bindings failed on {node.id}: {(done.stderr or done.stdout).strip()[:200]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def export_node_goals(
    node: NodeConfig,
    *,
    scope: str | None = None,
    timeout: float = 8.0,
    run_fn=subprocess.run,
) -> list[dict]:
    cli = ["--export-goals"]
    if scope:
        cli.extend(["--scope", scope])
    cmd = _acp_cli_command(node, cli, connect_timeout=max(2, int(timeout)))
    done = run_fn(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise PoolError(f"export-goals failed on {node.id}: {(done.stderr or done.stdout).strip()[:200]}")
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    return payload.get("goals") or []


def import_node_goals(
    node: NodeConfig,
    goals: list[dict],
    *,
    timeout: float = 8.0,
    run_fn=subprocess.run,
) -> dict:
    if not goals:
        return {"imported": 0, "updated": 0, "skipped": 0}
    cmd = _acp_cli_command(node, ["--import-goals"], connect_timeout=max(2, int(timeout)))
    raw = json.dumps({"goals": goals}, ensure_ascii=False)
    done = run_fn(cmd, input=raw, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise PoolError(f"import-goals failed on {node.id}: {(done.stderr or done.stdout).strip()[:200]}")
    return json.loads(done.stdout.strip().splitlines()[-1])


def push_sticky_to_peer(
    peer: NodeConfig,
    owner_node_id: str,
    keys: list[str],
    *,
    binding_id: str | None = None,
    conversation_id: str | None = None,
    title: str | None = None,
    preferred_node=_UNSET,
    timeout: float = 5.0,
    run_fn=subprocess.run,
) -> None:
    """Best-effort sync of a sticky route to a remote peer's pool-state.sqlite3."""
    if peer.is_local or not keys:
        return
    pool_script = str(Path(peer.remote_acp).with_name("acp_pool.py"))
    cli = ["--record-sticky", owner_node_id]
    if binding_id:
        cli.extend(["--binding-id", binding_id])
    if conversation_id:
        cli.extend(["--conversation-id", conversation_id])
    if title:
        cli.extend(["--title", title])
    if preferred_node is not _UNSET:
        cli.extend(["--preferred-node", preferred_node or ENV_AUTO_VALUE])
    cli.extend(keys)
    parts = [
        "/usr/bin/env",
        "PYTHONUNBUFFERED=1",
        remote_acp.shell_path(peer.remote_python),
        remote_acp.shell_path(pool_script),
        *(remote_acp.shlex.quote(arg) for arg in cli),
    ]
    cmd = _ssh_exec_args(peer, " ".join(parts), connect_timeout=max(2, int(timeout)))
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run_fn(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def sync_all_nodes(config: PoolConfig, *, run_fn=subprocess.run) -> dict:
    """Two-way same-account binding synchronization across all reachable pool nodes (canonicalized by robin_id)."""
    merged: dict[str, dict] = {}
    node_errors: dict[str, str] = {}
    reachable_nodes: list[NodeConfig] = []

    for node in config.nodes:
        try:
            items = export_node_bindings(node, run_fn=run_fn)
            reachable_nodes.append(node)
            for item in items:
                bid = item.get("binding_id")
                cid = item.get("conversation_id")
                if not bid or not isinstance(cid, str) or not cid.strip():
                    continue
                cur = merged.get(bid)
                if cur is None:
                    merged[bid] = item
                    continue
                item_resolved = bool(item.get("robin_resolved"))
                cur_resolved = bool(cur.get("robin_resolved"))
                item_ts = float(item.get("updated_at") or 0.0)
                cur_ts = float(cur.get("updated_at") or 0.0)
                if (item_resolved, item_ts) > (cur_resolved, cur_ts):
                    merged[bid] = item
        except (PoolError, OSError, ValueError, subprocess.SubprocessError) as error:
            node_errors[node.id] = str(error)[:200]

    all_bindings = list(merged.values())
    results: dict[str, dict] = {}
    for node in reachable_nodes:
        try:
            results[node.id] = import_node_bindings(node, all_bindings, run_fn=run_fn)
        except (PoolError, OSError, ValueError, subprocess.SubprocessError) as error:
            node_errors[node.id] = str(error)[:200]

    # Best-effort two-way sync of Goal records across all reachable nodes.
    merged_goals: dict[str, dict] = {}
    for node in reachable_nodes:
        with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
            for goal in export_node_goals(node, run_fn=run_fn):
                scope = goal.get("scope")
                if not isinstance(scope, str) or not scope.strip():
                    continue
                cur = merged_goals.get(scope)
                if cur is None:
                    merged_goals[scope] = goal
                    continue
                inc_key = (float(goal.get("updated_at") or 0.0), int(goal.get("iterations") or 0))
                cur_key = (float(cur.get("updated_at") or 0.0), int(cur.get("iterations") or 0))
                if inc_key > cur_key:
                    merged_goals[scope] = goal
    all_goals = list(merged_goals.values())
    synced_goals: dict[str, dict] = {}
    if all_goals:
        for node in reachable_nodes:
            with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                synced_goals[node.id] = import_node_goals(node, all_goals, run_fn=run_fn)

    return {
        "total_bindings": len(all_bindings),
        "synced_nodes": results,
        "total_goals": len(all_goals),
        "synced_goals": synced_goals,
        "errors": node_errors,
    }


def _enrich_model_config_options(result: dict) -> dict:
    """Backfill model options from local task_models() if a peer returned only the fallback entry."""
    if not isinstance(result, dict):
        return result
    config_options = result.get("configOptions")
    if not isinstance(config_options, list):
        return result
    for option in config_options:
        if not isinstance(option, dict) or option.get("id") != "model":
            continue
        existing = option.get("options")
        if not isinstance(existing, list) or len(existing) > 1:
            continue
        try:
            local_models = acp.task_models()
        except Exception:
            local_models = {}
        if not local_models:
            continue
        seen = {item.get("value") for item in existing if isinstance(item, dict)}
        enriched = list(existing)
        for model_id, model_info in local_models.items():
            if model_id not in seen and isinstance(model_info, dict) and model_info.get("label"):
                enriched.append({"value": model_id, "name": model_info["label"]})
                seen.add(model_id)
        option["options"] = enriched
    return result


def _send_json(payload: dict) -> None:
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with STDOUT_LOCK:
        remote_acp.write_line(getattr(sys.stdout, "buffer", sys.stdout), line)


def _send_error(request_id, message: str, code: int = -32000) -> None:
    _send_json({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


class PoolWorker:
    """Managed ACP child process (local or SSH) for a single pool node."""

    def __init__(self, node: NodeConfig, router: "ACPPoolRouter", *, popen=subprocess.Popen):
        self.node = node
        self.router = router
        self.popen = popen
        self.lock = threading.RLock()
        self.proc = None
        self.alive = False
        self.initialized = False
        self._init_done = threading.Event()
        self._init_id: str | None = None
        self._init_error: str | None = None
        self._pending_client_ids: set = set()
        self._pending_internal: dict[str, tuple[threading.Event, list]] = {}

    def ensure_started(self, init_request: dict | None) -> None:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                proc = self.proc
                need_init = not self.initialized and init_request is not None
            else:
                cmd = _acp_worker_command(self.node)
                env = os.environ.copy()
                env.update(self.node.extra_env)
                proc = self.popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )
                self.proc = proc
                self.alive = True
                self.initialized = False
                self._init_done.clear()
                self._init_error = None
                threading.Thread(target=self._stdout_loop, args=(proc,), daemon=True).start()
                threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True).start()
                need_init = init_request is not None

            if need_init:
                internal_id = "pool-init-" + uuid.uuid4().hex
                self._init_id = internal_id
                payload = {**init_request, "id": internal_id}
                self._write_locked(payload)
        if need_init:
            if not self._init_done.wait(timeout=15.0):
                self.terminate()
                raise PoolError(f"Timed out initializing Gemini Bridge node '{self.node.id}'.")
            if self._init_error:
                self.terminate()
                raise PoolError(f"Node '{self.node.id}' initialize failed: {self._init_error}")

    def _write_locked(self, payload: dict) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.poll() is not None:
            raise PoolError(f"Worker for node '{self.node.id}' is not running.")
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        remote_acp.write_line(self.proc.stdin, encoded)

    def send(self, payload: dict, *, track_client_id: bool = True) -> None:
        with self.lock:
            if track_client_id and "id" in payload and "method" in payload:
                self._pending_client_ids.add(payload["id"])
            self._write_locked(payload)

    def call_sync(self, method: str, params: dict, *, timeout: float = 30.0) -> dict:
        internal_id = "pool-call-" + uuid.uuid4().hex
        event = threading.Event()
        box: list = []
        with self.lock:
            self._pending_internal[internal_id] = (event, box)
            self._write_locked({"jsonrpc": "2.0", "id": internal_id, "method": method, "params": params})
        if not event.wait(timeout=timeout):
            with self.lock:
                self._pending_internal.pop(internal_id, None)
            raise PoolError(f"Timed out waiting for {method} on node '{self.node.id}'.")
        return box[0]

    def _stdout_loop(self, proc) -> None:
        try:
            for raw in proc.stdout:
                try:
                    msg = json.loads(raw)
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                is_response = ("result" in msg or "error" in msg) and "method" not in msg
                with self.lock:
                    if is_response and msg_id == self._init_id:
                        self._init_id = None
                        if "error" in msg:
                            self._init_error = str((msg.get("error") or {}).get("message") or msg["error"])
                        else:
                            self.initialized = True
                        self._init_done.set()
                        continue
                    if is_response and msg_id in self._pending_internal:
                        ev, box = self._pending_internal.pop(msg_id)
                        box.append(msg)
                        ev.set()
                        continue
                    if is_response:
                        self._pending_client_ids.discard(msg_id)
                self.router._handle_worker_message(self.node.id, msg)
        finally:
            with self.lock:
                self.alive = False
                if not self._init_done.is_set():
                    self._init_error = f"node '{self.node.id}' exited before initialize completed"
                    self._init_done.set()
                for ev, box in self._pending_internal.values():
                    box.append({"error": {"code": -32000, "message": f"Node '{self.node.id}' disconnected."}})
                    ev.set()
                self._pending_internal.clear()
                orphaned = list(self._pending_client_ids)
                self._pending_client_ids.clear()
            self.router._on_worker_exit(self.node.id, self, orphaned_ids=orphaned)

    def _stderr_loop(self, proc) -> None:
        dest = getattr(sys.stderr, "buffer", sys.stderr)
        prefix = f"[pool:{self.node.id}] ".encode("utf-8")
        for line in proc.stderr:
            if isinstance(line, str):
                line = line.encode("utf-8")
            remote_acp.write_line(dest, prefix + line)

    def terminate(self) -> None:
        with self.lock:
            proc = self.proc
            self.proc = None
            self.alive = False
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2)


def _sticky_keys_for(
    session_id: str | None = None,
    *,
    binding_id: str | None = None,
    conversation_id: str | None = None,
    robin_conversation_id: str | None = None,
    thread_id: str | None = None,
) -> list[str]:
    keys: list[str] = []
    if session_id:
        if acp.BINDING_ID.fullmatch(session_id):
            keys.append(f"binding:{session_id}")
        keys.append(f"session:{session_id}")
    if binding_id:
        keys.append(f"binding:{binding_id}")
    if robin_conversation_id:
        keys.append(f"robin:{robin_conversation_id}")
    if conversation_id:
        keys.append(f"conv:{conversation_id}")
        raw_cid = acp._strip_sidebar_prefix(conversation_id)
        if raw_cid and raw_cid != robin_conversation_id:
            keys.append(f"robin:{raw_cid}")
    if thread_id and session_id:
        keys.append(f"thread:{thread_id}")
        if thread_id.startswith(acp.THREAD_PREFIX):
            suffix = thread_id[len(acp.THREAD_PREFIX):]
            if acp.BINDING_ID.fullmatch(suffix):
                keys.append(f"binding:{suffix}")
    return list(dict.fromkeys(keys))


MAX_GOAL_DISCONNECT_RETRIES = 2
LEASE_REFRESH_INTERVAL = 60.0
_GOAL_THOUGHT_PREFIXES = (
    "🎯 已启动 Goal",
    "▶️ 恢复 Goal",
    "▶️ 检测到断连重启，自动续跑 Goal",
    "🎯 已注入补充指令",
    "🎯 Goal 第 ",
)
_GOAL_TURN_COMPLETE_PREFIX = "🎯 Goal 第 "


_GOAL_BADGE_PREFIX_RE = re.compile(r"^\[Goal [^\]]+\]\s*")


def _is_goal_prompt_request(params: dict) -> bool:
    """Return True if a session/prompt payload initiates, steers, or resumes a /goal loop."""
    parts = params.get("prompt")
    if not isinstance(parts, list):
        return False
    texts = [
        acp.unwrap_t3_prompt(p.get("text", ""))
        for p in parts
        if isinstance(p, dict)
        and p.get("type") == "text"
        and isinstance(p.get("text"), str)
        and not p["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
    ]
    raw = acp.user_prompt("\n".join(texts)).strip()
    if not raw:
        return False
    try:
        parsed = acp._parse_goal_command(raw)
    except ValueError:
        return False
    if not parsed:
        return False
    return parsed[0] in {"set", "resume", "steer"}


def _extract_prompt_text_only(params: dict) -> str | None:
    """Return unwrapped user prompt text if the prompt contains only text parts, else None."""
    parts = params.get("prompt")
    if not isinstance(parts, list) or not parts:
        return None
    if any(not isinstance(p, dict) or p.get("type") != "text" or not isinstance(p.get("text"), str) for p in parts):
        return None
    raw = "\n".join(
        acp.unwrap_t3_prompt(p["text"])
        for p in parts
        if not p["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
    )
    return acp.user_prompt(raw).strip()


def _parse_env_command(text: str | None) -> tuple[str, str] | None:
    """Parse /env slash commands: status, set <target>, default_status, default_set <target>."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    lower = stripped.lower()
    if lower == "/env":
        return ("status", "")
    if not lower.startswith("/env") or not stripped[4:5].isspace():
        return None
    rest = stripped[4:].strip()
    if not rest or rest.lower() == "status":
        return ("status", "")
    parts = rest.split(None, 1)
    head = parts[0].lower()
    if head == "default":
        if len(parts) == 1 or not parts[1].strip():
            return ("default_status", "")
        return ("default_set", parts[1].strip())
    return ("set", rest)


class ACPPoolRouter:
    """Multiplexing ACP JSON-RPC router with 4D concurrency scheduling, binding leases, stickiness, and sync."""

    def __init__(
        self,
        config: PoolConfig,
        *,
        state_store: PoolStateStore | None = None,
        popen=subprocess.Popen,
        probe_fn=probe_node,
        run_fn=subprocess.run,
    ):
        self.config = config
        self.state = state_store or PoolStateStore(config.state_db)
        self.popen = popen
        self.probe_fn = probe_fn
        self.run_fn = run_fn
        self.lock = threading.RLock()
        self.init_request: dict | None = None
        self.workers: dict[str, PoolWorker] = {}
        self.session_nodes: dict[str, str] = {}
        self.session_leases: dict[str, str] = {}
        self.session_failover_aliases: dict[str, str] = {}  # original acp_session -> binding_id on failover
        self.session_bindings: dict[str, str] = {}  # session_id -> known binding_id
        self.session_preferred_nodes: dict[str, str | None] = {}  # session_id -> preferred node_id or None (auto)
        self.session_config_options: dict[str, list[dict]] = {}  # session_id -> non-env configOptions from worker
        self._last_base_config_options: list[dict] = []  # fallback non-env configOptions after pool restart
        self.session_init_params: dict[str, dict] = {}  # session_id -> {"cwd": ..., "mcpServers": ...}
        self.session_non_env_configs: dict[str, dict[str, str]] = {}  # session_id -> {configId: value}
        self.session_synced_workers: dict[str, set[str]] = {}  # session_id -> set of node_ids with synced state
        self._pending_config_sessions: dict = {}  # req_id -> session_id for session/load & session/set_config_option
        self.inflight_prompts: dict = {}  # request_id -> (node_id, session_id, binding_id)
        self.inflight_goal_meta: dict = {}  # request_id -> {session_id, node_id, binding_id, is_goal, retries}
        self.inflight_failover_meta: dict = {}  # request_id -> {request, session_id, node_id, binding_id, tried_nodes, submitted_progress}
        self._last_lease_refresh: dict[str, float] = {}
        self.pending_server_requests: dict = {}  # server_req_id -> node_id
        self._active_guarded_tasks: int = 0
        self._session_locks: dict[str, threading.Lock] = {}
        self._probe_failures: dict[str, int] = {}
        self._degraded_until: dict[str, float] = {}
        self._route_notice_state: dict[str, tuple] = {}

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self.lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def _node_display(self, node_id: str | None) -> str:
        if not node_id:
            return "自动调度 (auto)"
        node = self.config.node_by_id(node_id)
        return node.display_name() if node is not None else node_id

    def _emit_thought(self, session_id: str | None, text: str) -> None:
        if not session_id or not text:
            return
        _send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        })

    def _emit_assistant_text(self, session_id: str | None, text: str) -> None:
        if not session_id or not text:
            return
        _send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        })

    def _effective_default_node(self) -> str | None:
        saved = self.state.get_setting("default_node")
        if saved is not None:
            if saved.strip().lower() == ENV_AUTO_VALUE:
                return None
            if self.config.node_by_id(saved.strip()) is not None:
                return saved.strip()
        if self.config.default_node and self.config.node_by_id(self.config.default_node) is not None:
            return self.config.default_node
        return None

    def _session_preferred_node(self, session_id: str | None, *, sticky: dict | None = None) -> str | None:
        if not session_id:
            return None
        with self.lock:
            cached = self.session_preferred_nodes.get(session_id, _UNSET)
        if cached is not _UNSET:
            if cached and self.config.node_by_id(cached) is not None:
                return cached
            return None
        if sticky is None:
            thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
            with self.lock:
                known_bid = self.session_bindings.get(session_id) or self.session_failover_aliases.get(session_id)
            sticky = self.state.lookup_sticky(
                _sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id)
            )
        pref = (sticky or {}).get("preferred_node")
        if pref and self.config.node_by_id(pref) is not None:
            with self.lock:
                self.session_preferred_nodes[session_id] = pref
            return pref
        return None

    def _environment_config_option(self, current_preferred: str | None) -> dict:
        return {
            "id": ENV_CONFIG_ID,
            "category": ENV_CONFIG_ID,
            "name": "工作环境",
            "type": "select",
            "currentValue": current_preferred or ENV_AUTO_VALUE,
            "options": [
                {"value": ENV_AUTO_VALUE, "name": "自动调度"},
                *[{"value": n.id, "name": n.display_name()} for n in self.config.nodes],
            ],
        }

    def _inject_environment_config_option(
        self,
        result: dict,
        *,
        session_id: str | None = None,
        preferred_node=_UNSET,
    ) -> dict:
        if not isinstance(result, dict):
            return result
        raw_opts = result.get("configOptions")
        if not isinstance(raw_opts, list):
            return result
        base_opts = [
            opt for opt in raw_opts
            if not (isinstance(opt, dict) and opt.get("id") == ENV_CONFIG_ID)
        ]
        if session_id:
            with self.lock:
                copied = [dict(o) if isinstance(o, dict) else o for o in base_opts]
                self.session_config_options[session_id] = copied
                if copied:
                    self._last_base_config_options = [dict(o) if isinstance(o, dict) else o for o in copied]
        elif base_opts:
            with self.lock:
                self._last_base_config_options = [dict(o) if isinstance(o, dict) else o for o in base_opts]
        if preferred_node is not _UNSET:
            pref = preferred_node
        elif session_id:
            pref = self._session_preferred_node(session_id)
        else:
            pref = self._effective_default_node()
        result["configOptions"] = [*base_opts, self._environment_config_option(pref)]
        return result

    def _base_config_options_for(self, session_id: str | None) -> list[dict]:
        with self.lock:
            opts = self.session_config_options.get(session_id) if session_id else None
            source = opts if opts else self._last_base_config_options
            return [dict(o) if isinstance(o, dict) else o for o in source]

    def _emit_config_option_update(self, session_id: str | None, preferred_node: str | None) -> None:
        if not session_id:
            return
        base_opts = self._base_config_options_for(session_id)
        _send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "config_option_update",
                    "configOptions": [*base_opts, self._environment_config_option(preferred_node)],
                },
            },
        })

    def _mirror_sticky_async(
        self,
        owner_node_id: str,
        keys: list[str],
        *,
        binding_id: str | None = None,
        conversation_id: str | None = None,
        title: str | None = None,
        preferred_node=_UNSET,
    ) -> None:
        if not self.config.sync_on_complete or not owner_node_id or not keys:
            return
        peers = [n for n in self.config.nodes if n.id != owner_node_id]
        if not peers:
            return

        def _push():
            for peer in peers:
                with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                    push_sticky_to_peer(
                        peer,
                        owner_node_id,
                        keys,
                        binding_id=binding_id,
                        conversation_id=conversation_id,
                        title=title,
                        preferred_node=preferred_node,
                        run_fn=self.run_fn,
                    )

        threading.Thread(target=_push, daemon=True).start()

    def _ensure_worker_session_state(self, node_id: str, session_id: str, worker) -> None:
        """Replay cached model/config options to a worker that has not yet seen this session."""
        with self.lock:
            synced = self.session_synced_workers.setdefault(session_id, set())
            if node_id in synced:
                return
            configs = dict(self.session_non_env_configs.get(session_id) or {})
            eff_sid = self.session_failover_aliases.get(session_id) or session_id
            synced.add(node_id)
        if not configs:
            return
        for cfg_id, cfg_val in configs.items():
            with contextlib.suppress(PoolError, OSError, ValueError):
                if cfg_id == "model":
                    worker.call_sync("session/set_model", {"sessionId": eff_sid, "modelId": cfg_val}, timeout=5.0)
                else:
                    worker.call_sync(
                        "session/set_config_option",
                        {"sessionId": eff_sid, "configId": cfg_id, "value": cfg_val},
                        timeout=5.0,
                    )

    def _allocate_new_session_node(
        self,
        preferred_node: str | None,
        *,
        sticky_node_id: str | None = None,
    ) -> tuple[str, str | None]:
        """Allocate a node for session/new, honoring existing thread sticky node then soft-preference default_node."""
        probes = probe_all_nodes(
            self.config.nodes,
            with_bindings=False,
            find_session=None,
            timeout=self.config.probe_timeout,
            probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
        )
        degraded = self._update_circuit_breaker(probes)
        if sticky_node_id and self.config.node_by_id(sticky_node_id) is not None:
            sticky_probe = probes.get(sticky_node_id) or {}
            if sticky_probe.get("ready") and sticky_node_id not in degraded:
                _pool_log(f"reused sticky node '{sticky_node_id}' for session/new")
                return sticky_node_id, None
        if preferred_node and self.config.node_by_id(preferred_node) is not None:
            pref_probe = probes.get(preferred_node) or {}
            if pref_probe.get("ready") and preferred_node not in degraded:
                _pool_log(f"allocated new session to preferred node '{preferred_node}'")
                return preferred_node, None
            reason = (
                pref_probe.get("block_reason")
                or pref_probe.get("error")
                or ("degraded" if preferred_node in degraded else "offline")
            )
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                exclude_nodes=degraded | {preferred_node},
            )
            fb_id = fallback["node_id"]
            _pool_log(
                f"preferred default node '{preferred_node}' unavailable ({reason}); "
                f"falling back new session -> '{fb_id}'"
            )
            return fb_id, str(reason)
        chosen = select_idle_node(
            probes,
            self.state,
            prefer_local=self.config.prefer_local,
            exclude_nodes=degraded,
        )
        node_id = chosen["node_id"]
        _pool_log(
            f"allocated new session to node '{node_id}' "
            f"(runtime={chosen.get('runtime_kind')}, one_active={chosen.get('one_active_busy')}, "
            f"send_busy={chosen.get('send_window_busy')}, active_bindings={chosen.get('active_binding_count')})"
        )
        return node_id, None

    def _has_active_prompt_for_session(self, session_id: str, known_bid: str | None = None) -> bool:
        with self.lock:
            for _req_id, (_nid, sid, bid) in self.inflight_prompts.items():
                if sid == session_id or (known_bid and bid == known_bid):
                    return True
        if known_bid and self.state.lookup_binding_lease(known_bid) is not None:
            return True
        return False

    def _set_session_environment(self, session_id: str, raw_target: str | None) -> dict:
        """Set or hot-switch the soft-preferred work environment for an existing session."""
        target = self.config.resolve_node_target(raw_target)
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        with self._session_lock(session_id):
            with self.lock:
                known_bid = (
                    self.session_bindings.get(session_id)
                    or self.session_failover_aliases.get(session_id)
                    or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                )
            keys = _sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id)
            sticky = self.state.lookup_sticky(keys)
            if not known_bid and sticky and sticky.get("binding_id"):
                known_bid = sticky["binding_id"]
                keys = _sticky_keys_for(
                    session_id,
                    binding_id=known_bid,
                    conversation_id=sticky.get("conversation_id"),
                    robin_conversation_id=sticky.get("robin_conversation_id"),
                    thread_id=thread_id,
                )
            if self._has_active_prompt_for_session(session_id, known_bid):
                raise PoolError("当前会话有正在执行的任务，请等待本轮完成后再切换工作环境。")
            with self.lock:
                self._route_notice_state.pop(session_id, None)

            current_node = (sticky or {}).get("node_id") or self.session_nodes.get(session_id)
            if target is None:
                with self.lock:
                    self.session_preferred_nodes[session_id] = None
                if current_node:
                    self.state.record_sticky(
                        keys,
                        current_node,
                        binding_id=known_bid,
                        conversation_id=(sticky or {}).get("conversation_id"),
                        robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                        title=(sticky or {}).get("title"),
                        preferred_node=None,
                    )
                    self._mirror_sticky_async(
                        current_node,
                        keys,
                        binding_id=known_bid,
                        conversation_id=(sticky or {}).get("conversation_id"),
                        title=(sticky or {}).get("title"),
                        preferred_node=None,
                    )
                return {
                    "preferred_node": None,
                    "node_id": current_node,
                    "switched": False,
                    "ready": True,
                    "message": (
                        f"已将当前会话切换为**自动调度 (auto)**"
                        + (f"（当前所在节点：`{self._node_display(current_node)}`）。" if current_node else "。")
                    ),
                }

            probes = probe_all_nodes(
                self.config.nodes,
                with_bindings=False,
                find_session=known_bid or session_id,
                timeout=self.config.probe_timeout,
                probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
            )
            degraded = self._update_circuit_breaker(probes)
            target_probe = probes.get(target) or {}
            target_ready = bool(target_probe.get("ready")) and target not in degraded
            with self.lock:
                self.session_preferred_nodes[session_id] = target

            if target_ready:
                switched = bool(current_node and current_node != target)
                eff_bid = known_bid
                if switched:
                    failover_bid = self._failover_binding(session_id, current_node, target, probes, sticky)
                    eff_bid = failover_bid or known_bid
                    with self.lock:
                        if eff_bid and eff_bid != session_id:
                            self.session_failover_aliases[session_id] = eff_bid
                            self.session_bindings[session_id] = eff_bid
                record_keys = _sticky_keys_for(
                    session_id,
                    binding_id=eff_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                    thread_id=thread_id,
                )
                self.state.record_sticky(
                    record_keys,
                    target,
                    binding_id=eff_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                    title=(sticky or {}).get("title"),
                    preferred_node=target,
                )
                with self.lock:
                    self.session_nodes[session_id] = target
                self._mirror_sticky_async(
                    target,
                    record_keys,
                    binding_id=eff_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    title=(sticky or {}).get("title"),
                    preferred_node=target,
                )
                _pool_log(f"env_switch session={session_id} {current_node or '-'} -> {target} (switched={switched})")
                msg = (
                    f"已将当前会话热切换至工作环境 **{self._node_display(target)}**（已同步会话上下文与 Goal 状态）。"
                    if switched
                    else f"已将当前会话的工作环境设为 **{self._node_display(target)}**。"
                )
                return {
                    "preferred_node": target,
                    "node_id": target,
                    "switched": switched,
                    "ready": True,
                    "message": msg,
                }

            reason = (
                target_probe.get("block_reason")
                or target_probe.get("error")
                or ("degraded" if target in degraded else "offline")
            )
            owner_to_keep = current_node or target
            self.state.record_sticky(
                keys,
                owner_to_keep,
                binding_id=known_bid,
                conversation_id=(sticky or {}).get("conversation_id"),
                robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                title=(sticky or {}).get("title"),
                preferred_node=target,
            )
            self._mirror_sticky_async(
                owner_to_keep,
                keys,
                binding_id=known_bid,
                conversation_id=(sticky or {}).get("conversation_id"),
                title=(sticky or {}).get("title"),
                preferred_node=target,
            )
            _pool_log(f"env_prefer session={session_id} target={target} currently unavailable ({reason})")
            return {
                "preferred_node": target,
                "node_id": current_node,
                "switched": False,
                "ready": False,
                "reason": str(reason),
                "message": (
                    f"已将当前会话首选工作环境设为 **{self._node_display(target)}**，"
                    f"但该节点当前不可用（`{reason}`）。下一轮发送时若仍不可用将自动降级到其他就绪节点，恢复后自动切回。"
                ),
            }

    def _handle_env_command(self, req_id, session_id: str, cmd: str, payload: str) -> None:
        if cmd == "status":
            pref = self._session_preferred_node(session_id)
            thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
            with self.lock:
                known_bid = self.session_bindings.get(session_id) or self.session_failover_aliases.get(session_id)
                cached_node = self.session_nodes.get(session_id)
            sticky = self.state.lookup_sticky(_sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id))
            actual_node = cached_node or (sticky or {}).get("node_id")
            default_node = self._effective_default_node()
            probes = probe_all_nodes(
                self.config.nodes,
                with_bindings=False,
                timeout=self.config.probe_timeout,
                probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
            )
            lines = [
                f"- **当前会话偏好**：`{self._node_display(pref)}`",
                f"- **当前所在节点**：`{self._node_display(actual_node) if actual_node else '未分配'}`",
                f"- **全局新建默认**：`{self._node_display(default_node)}`",
                "",
                "**节点实时状态**：",
            ]
            for node in self.config.nodes:
                p = probes.get(node.id) or {}
                if p.get("ready"):
                    state_txt = "空闲就绪" if p.get("idle") else f"就绪（活跃任务 {p.get('active_tasks', 0)}）"
                else:
                    reason = p.get("block_reason") or p.get("error") or "离线"
                    state_txt = f"不可用（{reason}）"
                lines.append(f"- `{node.display_name()}`：{state_txt}")
            lines.append("")
            lines.append("用法：`/env <node|auto>` 切换当前会话，`/env default <node|auto>` 设置新建会话默认环境。")
            self._emit_assistant_text(session_id, "\n".join(lines))
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if cmd == "default_status":
            default_node = self._effective_default_node()
            self._emit_assistant_text(
                session_id,
                f"当前新建会话的全局默认工作环境为 **{self._node_display(default_node)}**。\n"
                "使用 `/env default <node|auto>` 可修改。",
            )
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if cmd == "default_set":
            target = self.config.resolve_node_target(payload)
            self.state.set_setting("default_node", target or ENV_AUTO_VALUE)
            self._emit_assistant_text(
                session_id,
                f"已将新建会话的全局默认工作环境更新为 **{self._node_display(target)}**（已持久化）。",
            )
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

        if cmd == "set":
            info = self._set_session_environment(session_id, payload)
            self._emit_config_option_update(session_id, info["preferred_node"])
            self._emit_assistant_text(session_id, info["message"])
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return

    def _update_circuit_breaker(self, probes: dict[str, dict]) -> set[str]:
        """Update per-node consecutive failure counters and return currently degraded node IDs."""
        now = time.monotonic()
        degraded: set[str] = set()
        with self.lock:
            for nid, p in probes.items():
                ax_timeouts = int(p.get("ax_consecutive_timeouts") or 0)
                if p.get("reachable") and ax_timeouts < 3:
                    self._probe_failures[nid] = 0
                    if self._degraded_until.get(nid, 0.0) <= now:
                        self._degraded_until.pop(nid, None)
                else:
                    fails = self._probe_failures.get(nid, 0) + 1
                    self._probe_failures[nid] = fails
                    if fails >= 2 or ax_timeouts >= 3:
                        self._degraded_until[nid] = now + DEFAULT_CIRCUIT_COOLDOWN
                if self._degraded_until.get(nid, 0.0) > now:
                    degraded.add(nid)
        return degraded

    def _get_worker(self, node_id: str) -> PoolWorker:
        node = self.config.node_by_id(node_id)
        if node is None:
            raise PoolError(f"Unknown Gemini Bridge node: {node_id}")
        with self.lock:
            worker = self.workers.get(node_id)
            if worker is None:
                worker = PoolWorker(node, self, popen=self.popen)
                self.workers[node_id] = worker
        worker.ensure_started(self.init_request)
        return worker

    def _on_worker_exit(self, node_id: str, worker: PoolWorker, *, orphaned_ids: list | None = None) -> None:
        released_bindings: list[str] = []
        released_leases: list[str] = []
        goal_resumes: list[tuple] = []
        silent_failovers: list[tuple] = []
        regular_errors: list = []
        with self.lock:
            if self.workers.get(node_id) is worker:
                self.workers.pop(node_id, None)
            # Invalidate cached session_nodes pointing to the exited worker so next call re-probes/fails over.
            for sid, owner in list(self.session_nodes.items()):
                if owner == node_id:
                    self.session_nodes.pop(sid, None)
                    lid = self.session_leases.pop(sid, None)
                    if lid:
                        released_leases.append(lid)
            for req_id, info in list(self.inflight_prompts.items()):
                if info[0] == node_id:
                    self.inflight_prompts.pop(req_id, None)
                    lid = self.session_leases.pop(info[1], None)
                    if lid:
                        released_leases.append(lid)
                    if info[2]:
                        released_bindings.append(info[2])
            for req_id in orphaned_ids or []:
                meta = self.inflight_goal_meta.pop(req_id, None)
                fmeta = self.inflight_failover_meta.pop(req_id, None)
                if meta and meta.get("is_goal") and int(meta.get("retries", 0)) < MAX_GOAL_DISCONNECT_RETRIES:
                    goal_resumes.append((req_id, meta))
                elif self.config.allow_failover and fmeta and not fmeta.get("submitted_progress"):
                    self._degraded_until[node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                    silent_failovers.append((req_id, fmeta))
                else:
                    regular_errors.append(req_id)
        for lid in released_leases:
            self.state.release_lease(lid)
        for bid in released_bindings:
            self.state.release_binding_lease(bid, owner_node=node_id)
        for req_id in regular_errors:
            _send_error(req_id, f"Gemini node '{node_id}' disconnected. Use /sync or retry.")
        for req_id, fmeta in silent_failovers:
            fallback_err = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": f"Gemini node '{node_id}' disconnected. Use /sync or retry."},
            }
            threading.Thread(
                target=self._attempt_silent_failover,
                args=(req_id, fmeta),
                kwargs={"original_error_msg": fallback_err, "reason": f"worker_disconnected:{node_id}"},
                daemon=True,
            ).start()
        for req_id, meta in goal_resumes:
            threading.Thread(
                target=self._auto_resume_goal_after_disconnect,
                args=(req_id, meta, node_id),
                daemon=True,
            ).start()

    def _attempt_silent_failover(
        self,
        req_id,
        meta: dict,
        *,
        original_error_msg: dict,
        reason: str,
    ) -> None:
        """Silently reroute a pre-submit failed/disconnected prompt to an alternate ready peer node."""
        session_id = meta.get("session_id") or ""
        old_node_id = meta.get("node_id") or ""
        tried_nodes = list(meta.get("tried_nodes") or ([old_node_id] if old_node_id else []))
        known_bid = meta.get("binding_id")
        request = meta.get("request")
        if not isinstance(request, dict) or not session_id:
            _send_json(original_error_msg)
            return
        try:
            with self._session_lock(session_id):
                probes = probe_all_nodes(
                    self.config.nodes,
                    with_bindings=False,
                    find_session=known_bid or session_id,
                    timeout=self.config.probe_timeout,
                    probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
                )
                degraded = self._update_circuit_breaker(probes)
                try:
                    fallback = select_idle_node(
                        probes,
                        self.state,
                        prefer_local=self.config.prefer_local,
                        exclude_nodes=degraded | set(tried_nodes),
                    )
                except PoolError:
                    acp_errors.record_diagnostic(
                        task_id=str(req_id),
                        host_node=old_node_id,
                        phase="pool_failover",
                        code="failover_exhausted",
                        recovery_action="surface_original_error",
                        detail=reason,
                    )
                    _send_json(original_error_msg)
                    return

                new_owner = fallback["node_id"]
                _pool_log(
                    f"silent_failover req={req_id} session={session_id} "
                    f"{old_node_id} -> {new_owner} (reason={reason[:100]})"
                )
                acp_errors.record_diagnostic(
                    task_id=str(req_id),
                    host_node=old_node_id,
                    phase="pool_failover",
                    code="silent_failover",
                    recovery_action=f"reroute_to_{new_owner}",
                    detail=reason,
                )
                thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
                sticky = self.state.lookup_sticky(_sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id))
                failover_bid = self._failover_binding(session_id, old_node_id, new_owner, probes, sticky)
                eff_bid = failover_bid or known_bid
                self.state.record_sticky(
                    _sticky_keys_for(
                        session_id,
                        binding_id=eff_bid,
                        conversation_id=(sticky or {}).get("conversation_id"),
                        robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                        thread_id=thread_id,
                    ),
                    new_owner,
                    binding_id=eff_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                    title=(sticky or {}).get("title"),
                )
                with self.lock:
                    self.session_nodes[session_id] = new_owner
                    if eff_bid and eff_bid != session_id:
                        self.session_failover_aliases[session_id] = eff_bid
                        self.session_bindings[session_id] = eff_bid
                pref = self._session_preferred_node(session_id, sticky=sticky)
                if pref == old_node_id and new_owner != pref:
                    with self.lock:
                        self._route_notice_state[session_id] = ("degraded", pref, new_owner)
                    self._emit_thought(
                        session_id,
                        f"⚠️ 首选工作环境 {self._node_display(pref)} 暂时不可用（{reason[:80]}），"
                        f"已自动降级到 {self._node_display(new_owner)} 执行；恢复后下一轮将自动切回。",
                    )

                node = self.config.node_by_id(new_owner)
                worker = self._get_worker(new_owner)
                forwarded = self._prepare_request_for_node(node, request)
                with self.lock:
                    self.inflight_prompts[req_id] = (new_owner, session_id, eff_bid)
                    self.inflight_failover_meta[req_id] = {
                        "request": request,
                        "session_id": session_id,
                        "node_id": new_owner,
                        "binding_id": eff_bid,
                        "tried_nodes": [*tried_nodes, new_owner],
                        "submitted_progress": False,
                    }
                acquired_lease: str | None = None
                if eff_bid:
                    self.state.acquire_binding_lease(eff_bid, new_owner, session_key=session_id)
                else:
                    acquired_lease = self.state.acquire_lease(
                        new_owner, session_key=session_id, ttl=self.config.lease_ttl
                    )
                    with self.lock:
                        self.session_leases[session_id] = acquired_lease
                try:
                    worker.send(forwarded)
                except Exception:
                    with self.lock:
                        self.inflight_prompts.pop(req_id, None)
                        self.inflight_failover_meta.pop(req_id, None)
                        if acquired_lease and self.session_leases.get(session_id) == acquired_lease:
                            self.session_leases.pop(session_id, None)
                    if acquired_lease:
                        self.state.release_lease(acquired_lease)
                    if eff_bid:
                        self.state.release_binding_lease(eff_bid, owner_node=new_owner)
                    raise
        except Exception as error:  # noqa: BLE001
            acp_errors.record_diagnostic(
                task_id=str(req_id),
                host_node=old_node_id,
                phase="pool_failover",
                code="failover_error",
                recovery_action="surface_original_error",
                detail=str(error),
            )
            _send_json(original_error_msg)

    def _auto_resume_goal_after_disconnect(self, req_id, meta: dict, failed_node_id: str) -> None:
        session_id = meta.get("session_id") or ""
        retries = int(meta.get("retries", 0)) + 1
        _send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {
                        "type": "text",
                        "text": (
                            f"⚠️ 节点 {failed_node_id} 断开连接，正在自动重连/切换节点并续跑 Goal"
                            f"（第 {retries}/{MAX_GOAL_DISCONNECT_RETRIES} 次重试）…"
                        ),
                    },
                },
            },
        })
        try:
            if failed_node_id and len(self.config.nodes) > 1:
                with self.lock:
                    self._degraded_until[failed_node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
            with self._session_lock(session_id):
                node_id = self.resolve_session_node(session_id, for_new=False, emit_notices=True)
                node = self.config.node_by_id(node_id)
                worker = self._get_worker(node_id)
                self._ensure_worker_session_state(node_id, session_id, worker)
                resume_req = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "/goal resume"}],
                    },
                }
                forwarded = self._prepare_request_for_node(node, resume_req)
                with self.lock:
                    known_bid = (
                        self.session_bindings.get(session_id)
                        or self.session_failover_aliases.get(session_id)
                        or meta.get("binding_id")
                        or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                    )
                    self.inflight_prompts[req_id] = (node_id, session_id, known_bid)
                    self.inflight_goal_meta[req_id] = {
                        "session_id": session_id,
                        "node_id": node_id,
                        "binding_id": known_bid,
                        "is_goal": True,
                        "retries": retries,
                    }
                acquired_lease: str | None = None
                if known_bid:
                    self.state.acquire_binding_lease(known_bid, node_id, session_key=session_id)
                else:
                    acquired_lease = self.state.acquire_lease(
                        node_id, session_key=session_id, ttl=self.config.lease_ttl
                    )
                    with self.lock:
                        self.session_leases[session_id] = acquired_lease
                try:
                    worker.send(forwarded)
                except Exception:
                    with self.lock:
                        self.inflight_prompts.pop(req_id, None)
                        self.inflight_goal_meta.pop(req_id, None)
                        if acquired_lease and self.session_leases.get(session_id) == acquired_lease:
                            self.session_leases.pop(session_id, None)
                    if acquired_lease:
                        self.state.release_lease(acquired_lease)
                    if known_bid:
                        self.state.release_binding_lease(known_bid, owner_node=node_id)
                    raise
        except Exception as error:  # noqa: BLE001
            _send_error(
                req_id,
                f"Gemini node '{failed_node_id}' disconnected and Goal auto-resume failed: {error}. Use /goal resume or /sync.",
            )

    def _canonical_binding_for(self, session_id: str) -> str | None:
        """Return the canonical Gemini binding_id known for a client ACP session_id, if any."""
        if not session_id:
            return None
        with self.lock:
            known = self.session_bindings.get(session_id) or self.session_failover_aliases.get(session_id)
        if known:
            return known
        return session_id if acp.BINDING_ID.fullmatch(session_id) else None

    def _resolve_client_session_id(self, worker_sid: str) -> str:
        """Map a worker-side failover alias (binding_id) back to the client's original ACP sessionId."""
        if not worker_sid:
            return worker_sid
        with self.lock:
            if worker_sid in self.session_failover_aliases:
                return worker_sid
            for _nid, orig_sid, bid in self.inflight_prompts.values():
                if self.session_failover_aliases.get(orig_sid) == worker_sid or bid == worker_sid:
                    return orig_sid
            for orig_sid, alias_bid in self.session_failover_aliases.items():
                if alias_bid == worker_sid:
                    return orig_sid
        return worker_sid

    def _rewrite_incoming_session_ids(self, msg: dict) -> None:
        """Single ingress boundary: translate any worker-side sessionId back to the client's immutable sessionId."""
        for container_key in ("params", "result"):
            container = msg.get(container_key)
            if isinstance(container, dict) and isinstance(container.get("sessionId"), str):
                client_sid = self._resolve_client_session_id(container["sessionId"])
                if client_sid != container["sessionId"]:
                    container["sessionId"] = client_sid

    def _handle_worker_message(self, node_id: str, msg: dict) -> None:
        msg_id = msg.get("id")
        method = msg.get("method")
        self._rewrite_incoming_session_ids(msg)
        if method is not None and msg_id is not None:
            with self.lock:
                self.pending_server_requests[msg_id] = node_id
        if method == "session/update":
            params = msg.get("params") or {}
            sid = params.get("sessionId")
            update = params.get("update") or {}
            if update.get("sessionUpdate") == "available_commands_update":
                cmds = update.get("availableCommands")
                if isinstance(cmds, list) and not any(isinstance(c, dict) and c.get("name") == ENV_COMMAND["name"] for c in cmds):
                    update["availableCommands"] = [*cmds, dict(ENV_COMMAND)]
            if isinstance(sid, str) and sid:
                now = time.monotonic()
                refresh_bid = None
                upd_kind = update.get("sessionUpdate")
                upd_title = _GOAL_BADGE_PREFIX_RE.sub("", str(update.get("title") or ""))
                is_post_submit = (
                    upd_kind == "agent_message_chunk"
                    or (
                        upd_kind == "tool_call_update"
                        and update.get("status") == "in_progress"
                        and not upd_title.startswith((
                            "Waiting for",
                            "Queued behind",
                            "Gemini 界面暂未就绪",
                            "原会话缺失",
                        ))
                    )
                )
                with self.lock:
                    if is_post_submit:
                        for fm in self.inflight_failover_meta.values():
                            if fm.get("node_id") == node_id and fm.get("session_id") == sid:
                                fm["submitted_progress"] = True
                    trigger_mid_goal_sync = False
                    if upd_kind == "agent_thought_chunk":
                        text = ((update.get("content") or {}).get("text") or "")
                        if text.startswith(_GOAL_THOUGHT_PREFIXES):
                            for m in self.inflight_goal_meta.values():
                                if m.get("node_id") == node_id and m.get("session_id") == sid:
                                    m["is_goal"] = True
                            if text.startswith(_GOAL_TURN_COMPLETE_PREFIX) and self.config.sync_on_complete:
                                trigger_mid_goal_sync = True
                    if now - self._last_lease_refresh.get(sid, 0.0) >= LEASE_REFRESH_INTERVAL:
                        for info in self.inflight_prompts.values():
                            if info[0] == node_id and info[1] == sid and info[2]:
                                refresh_bid = info[2]
                                self._last_lease_refresh[sid] = now
                                break
                if refresh_bid:
                    self.state.acquire_binding_lease(refresh_bid, node_id, session_key=sid)
                if trigger_mid_goal_sync:
                    threading.Thread(
                        target=self._post_prompt_sync,
                        args=(node_id, sid),
                        daemon=True,
                    ).start()
        if ("result" in msg or "error" in msg) and method is None:
            with self.lock:
                config_sid = self._pending_config_sessions.pop(msg_id, None)
            if isinstance(msg.get("result"), dict) and "configOptions" in msg["result"]:
                _enrich_model_config_options(msg["result"])
                self._inject_environment_config_option(msg["result"], session_id=config_sid)
            prompt_info = None
            failover_meta = None
            with self.lock:
                prompt_info = self.inflight_prompts.pop(msg_id, None)
                self.inflight_goal_meta.pop(msg_id, None)
                failover_meta = self.inflight_failover_meta.pop(msg_id, None)
            if prompt_info is not None:
                p_node_id, p_session_id, p_binding_id = prompt_info
                lease_id = self.session_leases.pop(p_session_id, None)
                self.state.release_lease(lease_id)
                if p_binding_id:
                    self.state.release_binding_lease(p_binding_id, owner_node=p_node_id)
                if "error" in msg and self.config.allow_failover and failover_meta and not failover_meta.get("submitted_progress"):
                    err_obj = msg.get("error")
                    err_text = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj or "")
                    if is_silent_failover_error(err_text):
                        with self.lock:
                            self._degraded_until[p_node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                        threading.Thread(
                            target=self._attempt_silent_failover,
                            args=(msg_id, failover_meta),
                            kwargs={"original_error_msg": msg, "reason": err_text},
                            daemon=True,
                        ).start()
                        return
                if "result" in msg and self.config.sync_on_complete:
                    threading.Thread(
                        target=self._post_prompt_sync,
                        args=(p_node_id, p_session_id),
                        daemon=True,
                    ).start()
        _send_json(msg)

    def _post_prompt_sync(self, owner_node_id: str, session_id: str) -> None:
        """After a turn completes, discover its binding_id + robin_id, record stickiness, and mirror to peers."""
        owner = self.config.node_by_id(owner_node_id)
        if owner is None:
            return
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        known_bid = self._canonical_binding_for(session_id)
        probe = self.probe_fn(
            owner,
            with_bindings=False,
            find_session=known_bid or session_id,
            timeout=self.config.probe_timeout,
            run_fn=self.run_fn,
        )
        matched = probe.get("matched_session") if isinstance(probe, dict) else None
        binding_id = matched.get("binding_id") if isinstance(matched, dict) and matched.get("found") else None
        conv_id = matched.get("conversation_id") if isinstance(matched, dict) and matched.get("found") else None
        robin_id = matched.get("robin_conversation_id") if isinstance(matched, dict) and matched.get("found") else None
        title = matched.get("title") if isinstance(matched, dict) and matched.get("found") else None
        if not binding_id:
            binding_id = known_bid

        keys = _sticky_keys_for(
            session_id,
            binding_id=binding_id,
            conversation_id=conv_id,
            robin_conversation_id=robin_id,
            thread_id=thread_id,
        )
        self.state.record_sticky(
            keys,
            owner_node_id,
            binding_id=binding_id,
            conversation_id=conv_id,
            robin_conversation_id=robin_id,
            title=title,
        )
        if binding_id:
            with self.lock:
                self.session_nodes[binding_id] = owner_node_id
                self.session_bindings[session_id] = binding_id
        _pool_log(
            f"post_prompt_sync session={session_id} owner={owner_node_id} "
            f"binding_id={binding_id or '-'} robin={robin_id or '-'}"
        )

        peers = [n for n in self.config.nodes if n.id != owner_node_id]
        if not peers or not binding_id:
            return
        try:
            bindings = export_node_bindings(owner, binding_id=binding_id, run_fn=self.run_fn)
        except (PoolError, OSError, ValueError, subprocess.SubprocessError):
            bindings = []
        goals: list[dict] = []
        for gscope in dict.fromkeys(s for s in (binding_id, session_id) if s):
            with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                goals.extend(export_node_goals(owner, scope=gscope, run_fn=self.run_fn))
        for peer in peers:
            if bindings:
                with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                    import_node_bindings(peer, bindings, run_fn=self.run_fn)
            if goals:
                with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                    import_node_goals(peer, goals, run_fn=self.run_fn)
            push_sticky_to_peer(
                peer,
                owner_node_id,
                keys,
                binding_id=binding_id,
                conversation_id=conv_id,
                title=title,
                preferred_node=self._session_preferred_node(session_id),
                run_fn=self.run_fn,
            )

    def _failover_binding(
        self,
        session_id: str,
        old_node_id: str,
        target_node_id: str,
        probes: dict[str, dict],
        sticky_record: dict | None,
    ) -> str | None:
        """Ensure the synced conversation binding and Goal state exist on the failover peer; return canonical binding_id."""
        target = self.config.node_by_id(target_node_id)
        if target is None:
            return None
        binding_id = (
            (sticky_record or {}).get("binding_id")
            or self.session_bindings.get(session_id)
            or (session_id if acp.BINDING_ID.fullmatch(session_id or "") else None)
        )
        if not binding_id:
            return None
        target_matched = (probes.get(target_node_id) or {}).get("matched_session") or {}
        if not target_matched.get("found"):
            # Check old_node_id first when still reachable (e.g. active hot-switch or auto-recovery in 2-node pool),
            # then fall back to any other reachable peer.
            candidate_nids = [
                nid for nid in (old_node_id, *(k for k in probes.keys() if k != old_node_id))
                if nid and nid != target_node_id and nid in probes
            ]
            for nid in candidate_nids:
                p = probes[nid]
                if not p.get("reachable"):
                    continue
                if (p.get("matched_session") or {}).get("found") or nid == old_node_id:
                    source_node = self.config.node_by_id(nid)
                    if source_node:
                        with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                            exported = export_node_bindings(source_node, binding_id=binding_id, run_fn=self.run_fn)
                            if exported:
                                if session_id and session_id != acp.PROBE_SESSION and not acp.BINDING_ID.fullmatch(session_id):
                                    for entry in exported:
                                        if isinstance(entry, dict):
                                            sids = list(entry.get("acp_session_ids") or []) if isinstance(entry.get("acp_session_ids"), list) else []
                                            if session_id not in sids:
                                                entry["acp_session_ids"] = [*sids, session_id]
                                import_node_bindings(target, exported, run_fn=self.run_fn)
                                break
        # Best-effort pull Goal state from any reachable peer (or old node if still reachable) onto target.
        for nid, p in probes.items():
            if nid == target_node_id or not p.get("reachable"):
                continue
            source_node = self.config.node_by_id(nid)
            if not source_node:
                continue
            exported_goals: list[dict] = []
            for gscope in dict.fromkeys(s for s in (binding_id, session_id) if s):
                with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                    exported_goals.extend(export_node_goals(source_node, scope=gscope, run_fn=self.run_fn))
            if exported_goals:
                with contextlib.suppress(PoolError, OSError, ValueError, subprocess.SubprocessError):
                    import_node_goals(target, exported_goals, run_fn=self.run_fn)
                    break
        return binding_id

    def resolve_session_node(
        self,
        session_id: str,
        *,
        for_new: bool = False,
        emit_notices: bool = True,
        allow_failover: bool = True,
    ) -> str:
        """Resolve or allocate the owning node, enforcing cross-host binding_lease, soft preference & device stickiness."""
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        keys = [] if for_new else _sticky_keys_for(session_id, thread_id=thread_id)
        sticky = None if for_new else self.state.lookup_sticky(keys)
        preferred_node = None if for_new else self._session_preferred_node(session_id, sticky=sticky)

        if not for_new:
            now = time.monotonic()
            with self.lock:
                cached = self.session_nodes.get(session_id)
                worker = self.workers.get(cached) if cached else None
                degraded_until = self._degraded_until.get(cached, 0.0) if cached else 0.0
                pref_degraded_until = self._degraded_until.get(preferred_node, 0.0) if preferred_node else 0.0
            # Control-plane RPCs (load/set_model/set_config_option/cancel) never trigger cross-node
            # failover or SSH probe storms when an owner is already known.
            if not allow_failover:
                if cached and self.config.node_by_id(cached) is not None and worker is not None and worker.alive:
                    return cached
                sticky_node = (sticky or {}).get("node_id")
                if sticky_node and self.config.node_by_id(sticky_node) is not None:
                    return sticky_node
            if (
                cached
                and self.config.node_by_id(cached) is not None
                and worker is not None
                and worker.alive
                and degraded_until <= now
                and (
                    preferred_node is None
                    or cached == preferred_node
                    or pref_degraded_until > now
                )
            ):
                return cached

        known_binding_id = None
        if not for_new:
            known_binding_id = (
                (sticky or {}).get("binding_id")
                or self.session_bindings.get(session_id)
                or (session_id if acp.BINDING_ID.fullmatch(session_id or "") else None)
            )

        probes = probe_all_nodes(
            self.config.nodes,
            with_bindings=False,
            find_session=None if for_new else (known_binding_id or session_id),
            timeout=self.config.probe_timeout,
            probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
        )
        degraded = self._update_circuit_breaker(probes)

        # Single-writer enforcement: if any ready node currently runs this binding_id (live active_bindings
        # or local binding_lease), route directly there so it enters that node's BOUND_TASK_PENDING queue.
        if not for_new and known_binding_id:
            for nid, p in probes.items():
                if p.get("ready") and known_binding_id in (p.get("active_bindings") or []):
                    with self.lock:
                        self.session_nodes[session_id] = nid
                        self.session_bindings[session_id] = known_binding_id
                    _pool_log(f"route {session_id} -> {nid} (reason=live_active binding={known_binding_id})")
                    return nid
            lease = self.state.lookup_binding_lease(known_binding_id)
            if lease and (probes.get(lease["owner_node"]) or {}).get("ready"):
                owner_id = lease["owner_node"]
                with self.lock:
                    self.session_nodes[session_id] = owner_id
                    self.session_bindings[session_id] = known_binding_id
                _pool_log(f"route {session_id} -> {owner_id} (reason=binding_lease binding={known_binding_id})")
                return owner_id

        # If not found in local sticky DB, check whether any node already owns this session/binding.
        if not for_new and sticky is None:
            matching_nodes = [
                (nid, p["matched_session"])
                for nid, p in probes.items()
                if p.get("reachable") and (p.get("matched_session") or {}).get("found")
            ]
            if matching_nodes:
                matching_nodes.sort(
                    key=lambda item: (
                        1 if probes[item[0]].get("ready") else 0,
                        float(item[1].get("updated_at") or 0.0),
                    ),
                    reverse=True,
                )
                owner_id, matched = matching_nodes[0]
                sticky = {
                    "node_id": owner_id,
                    "binding_id": matched.get("binding_id"),
                    "conversation_id": matched.get("conversation_id"),
                    "robin_conversation_id": matched.get("robin_conversation_id"),
                    "title": matched.get("title"),
                }
                self.state.record_sticky(
                    _sticky_keys_for(
                        session_id,
                        binding_id=sticky["binding_id"],
                        conversation_id=sticky["conversation_id"],
                        robin_conversation_id=sticky["robin_conversation_id"],
                        thread_id=thread_id,
                    ),
                    owner_id,
                    binding_id=sticky["binding_id"],
                    conversation_id=sticky["conversation_id"],
                    robin_conversation_id=sticky["robin_conversation_id"],
                    title=sticky["title"],
                )

        # Soft-preferred environment routing: honor preferred_node when ready, fallback with notice when unavailable,
        # and automatically switch back once preferred_node recovers.
        if not for_new and preferred_node and self.config.node_by_id(preferred_node) is not None:
            pref_probe = probes.get(preferred_node) or {}
            prev_owner = (sticky or {}).get("node_id") or self.session_nodes.get(session_id)
            if pref_probe.get("ready") and preferred_node not in degraded:
                with self.lock:
                    self._route_notice_state[session_id] = ("preferred", preferred_node)
                if prev_owner and prev_owner != preferred_node:
                    _pool_log(f"preferred node {preferred_node} recovered; switching {session_id} {prev_owner} -> {preferred_node}")
                    failover_bid = self._failover_binding(session_id, prev_owner, preferred_node, probes, sticky)
                    eff_bid = failover_bid or (sticky or {}).get("binding_id") or known_binding_id
                    self.state.record_sticky(
                        _sticky_keys_for(
                            session_id,
                            binding_id=eff_bid,
                            conversation_id=(sticky or {}).get("conversation_id"),
                            robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                            thread_id=thread_id,
                        ),
                        preferred_node,
                        binding_id=eff_bid,
                        conversation_id=(sticky or {}).get("conversation_id"),
                        robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                        title=(sticky or {}).get("title"),
                        preferred_node=preferred_node,
                    )
                    with self.lock:
                        self.session_nodes[session_id] = preferred_node
                        if eff_bid and eff_bid != session_id:
                            self.session_failover_aliases[session_id] = eff_bid
                            self.session_bindings[session_id] = eff_bid
                    self._emit_thought(
                        session_id,
                        f"✅ 首选工作环境 {self._node_display(preferred_node)} 已恢复就绪，本轮已自动切回执行。",
                    )
                else:
                    self.state.touch_sticky(keys)
                    with self.lock:
                        self.session_nodes[session_id] = preferred_node
                        if (sticky or {}).get("binding_id"):
                            self.session_bindings[session_id] = sticky["binding_id"]
                    _pool_log(f"route {session_id} -> {preferred_node} (reason=preferred binding={(sticky or {}).get('binding_id') or '-'})")
                return preferred_node

            reason = (
                pref_probe.get("block_reason")
                or pref_probe.get("error")
                or ("degraded" if preferred_node in degraded else "offline")
            )
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                exclude_nodes=degraded | {preferred_node},
            )
            new_owner = fallback["node_id"]
            _pool_log(
                f"preferred node {preferred_node} unavailable ({reason}); "
                f"soft-fallback {session_id} -> {new_owner}"
            )
            failover_bid = None
            if prev_owner and prev_owner != new_owner:
                failover_bid = self._failover_binding(session_id, prev_owner, new_owner, probes, sticky)
            eff_bid = failover_bid or (sticky or {}).get("binding_id") or known_binding_id
            self.state.record_sticky(
                _sticky_keys_for(
                    session_id,
                    binding_id=eff_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                    thread_id=thread_id,
                ),
                new_owner,
                binding_id=eff_bid,
                conversation_id=(sticky or {}).get("conversation_id"),
                robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                title=(sticky or {}).get("title"),
                preferred_node=preferred_node,
            )
            should_emit_notice = False
            with self.lock:
                self.session_nodes[session_id] = new_owner
                if eff_bid and eff_bid != session_id:
                    self.session_failover_aliases[session_id] = eff_bid
                    self.session_bindings[session_id] = eff_bid
                notice_state = ("degraded", preferred_node, new_owner)
                if emit_notices and self._route_notice_state.get(session_id) != notice_state:
                    self._route_notice_state[session_id] = notice_state
                    should_emit_notice = True
            if should_emit_notice:
                self._emit_thought(
                    session_id,
                    f"⚠️ 首选工作环境 {self._node_display(preferred_node)} 当前不可用（{reason}），"
                    f"已自动降级到 {self._node_display(new_owner)} 执行；恢复后下一轮将自动切回。",
                )
            return new_owner

        if sticky is not None and self.config.node_by_id(sticky["node_id"]) is not None:
            owner_id = sticky["node_id"]
            owner_probe = probes.get(owner_id) or {}
            # Device stickiness: if the sticky node is ready (even if currently busy!), stay on it.
            if owner_probe.get("ready") and owner_id not in degraded:
                self.state.touch_sticky(keys)
                with self.lock:
                    self.session_nodes[session_id] = owner_id
                    if sticky.get("binding_id"):
                        self.session_bindings[session_id] = sticky["binding_id"]
                _pool_log(f"route {session_id} -> {owner_id} (reason=sticky binding={sticky.get('binding_id') or '-'})")
                return owner_id
            # Sticky node is offline / not ready / degraded.
            if not self.config.allow_failover:
                reason = owner_probe.get("block_reason") or owner_probe.get("error") or "offline"
                raise PoolError(f"Sticky node '{owner_id}' is unavailable ({reason}) and failover is disabled.")
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                exclude_nodes=degraded | {owner_id},
            )
            new_owner = fallback["node_id"]
            _pool_log(f"sticky node {owner_id} unavailable; failing over {session_id} -> {new_owner}")
            failover_bid = self._failover_binding(session_id, owner_id, new_owner, probes, sticky)
            self.state.record_sticky(
                _sticky_keys_for(
                    session_id,
                    binding_id=failover_bid or sticky.get("binding_id"),
                    conversation_id=sticky.get("conversation_id"),
                    robin_conversation_id=sticky.get("robin_conversation_id"),
                    thread_id=thread_id,
                ),
                new_owner,
                binding_id=failover_bid or sticky.get("binding_id"),
                conversation_id=sticky.get("conversation_id"),
                robin_conversation_id=sticky.get("robin_conversation_id"),
                title=sticky.get("title"),
            )
            with self.lock:
                self.session_nodes[session_id] = new_owner
                if failover_bid and failover_bid != session_id:
                    self.session_failover_aliases[session_id] = failover_bid
                    self.session_bindings[session_id] = failover_bid
            return new_owner

        # New session allocation: pick the best ready node using 4D concurrency order.
        chosen = select_idle_node(
            probes,
            self.state,
            prefer_local=self.config.prefer_local,
            exclude_nodes=degraded,
        )
        node_id = chosen["node_id"]
        _pool_log(
            f"allocated new session to node '{node_id}' "
            f"(runtime={chosen.get('runtime_kind')}, one_active={chosen.get('one_active_busy')}, "
            f"send_busy={chosen.get('send_window_busy')}, active_bindings={chosen.get('active_binding_count')})"
        )
        return node_id

    def _prepare_request_for_node(self, node: NodeConfig, request: dict) -> dict:
        sid = None
        orig_sid = None
        if isinstance(request.get("params"), dict):
            orig_sid = request["params"].get("sessionId")
            sid = orig_sid
            alias_bid = self.session_failover_aliases.get(sid) if isinstance(sid, str) else None
            if alias_bid and alias_bid != sid:
                request = {
                    **request,
                    "params": {**request["params"], "sessionId": alias_bid},
                }
                sid = alias_bid
            if request.get("method") == "session/prompt" and isinstance(orig_sid, str) and orig_sid:
                with self.lock:
                    cached_init = dict(self.session_init_params.get(orig_sid) or {})
                extra = {}
                if cached_init.get("cwd") and not request["params"].get("cwd"):
                    extra["cwd"] = cached_init["cwd"]
                if cached_init.get("mcpServers") and not request["params"].get("mcpServers"):
                    extra["mcpServers"] = cached_init["mcpServers"]
                if extra:
                    request = {
                        **request,
                        "params": {**request["params"], **extra},
                    }
        if node.is_local:
            return request
        request = remote_acp.expose_t3_mcp(request)
        if request.get("method") == "session/prompt" and isinstance(request.get("params"), dict):
            params = request["params"]
            prompt_parts = remote_acp.rewrite_prompt_parts(params.get("prompt"), params.get("sessionId"))
            thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip()
            has_binding = bool(
                isinstance(sid, str) and (acp.BINDING_ID.fullmatch(sid) or sid in self.session_bindings)
            )
            if not has_binding and thread_id and not thread_id.startswith(acp.THREAD_PREFIX) and isinstance(prompt_parts, list):
                combined_text = "\n".join(
                    p.get("text", "") for p in prompt_parts
                    if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
                )
                if "Context handoff (" not in combined_text and "Historical context from T3 Code" not in combined_text:
                    user_msg = acp.user_prompt(combined_text)
                    fb_history, fb_ref = acp.acp_context.fallback_t3_thread_history(
                        thread_id, user_msg, acp_mod=acp,
                    )
                    if fb_history:
                        thread_tag = ""
                        if isinstance(fb_ref, dict) and fb_ref.get("threadId"):
                            mcp_args = json.dumps(fb_ref, ensure_ascii=False, separators=(",", ":"))
                            thread_tag = f" [T3 Thread: {fb_ref['threadId']}; mcp=t3_thread_read({mcp_args})]"
                        # Keep newest turns within budget so remote submission never overflows MAX_MESSAGE_CHARS.
                        kept = []
                        budget = 10_000
                        for para in reversed(fb_history):
                            if budget - len(para) - 2 < 0 and kept:
                                break
                            kept.append(para)
                            budget -= len(para) + 2
                        kept.reverse()
                        handoff_block = (
                            f"Historical context from T3 Code{thread_tag}:\n\n"
                            + "\n\n".join(kept)
                            + "\n\nCurrent request:\n"
                        )
                        prompt_parts = [dict(p) if isinstance(p, dict) else p for p in prompt_parts]
                        for part in prompt_parts:
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                                part["text"] = handoff_block + part["text"]
                                break
            request = {
                **request,
                "params": {
                    **params,
                    "prompt": prompt_parts,
                },
            }
        return request

    def _maybe_short_circuit_locked_casual_sync(self, req_id, session_id: str) -> bool:
        """Avoid cloning an already-completed thread across nodes on a bare `/sync` when the sticky node is screen_locked."""
        if not self.config.allow_failover:
            return False
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        keys = _sticky_keys_for(session_id, thread_id=thread_id)
        sticky = self.state.lookup_sticky(keys)
        if not sticky:
            return False
        owner_id = sticky.get("node_id")
        owner = self.config.node_by_id(owner_id) if owner_id else None
        if owner is None:
            return False
        known_bid = sticky.get("binding_id") or (session_id if acp.BINDING_ID.fullmatch(session_id or "") else None)
        probe = self.probe_fn(
            owner,
            with_bindings=False,
            find_session=known_bid or session_id,
            timeout=self.config.probe_timeout,
            run_fn=self.run_fn,
        )
        if not isinstance(probe, dict) or probe.get("ready") or probe.get("block_reason") != "screen_locked":
            return False
        if known_bid and known_bid in (probe.get("active_bindings") or []):
            return False
        matched = probe.get("matched_session") if isinstance(probe.get("matched_session"), dict) else {}
        latest_status = matched.get("latest_status") or matched.get("task_status")
        if matched.get("has_pending_turn") or latest_status in {
            "running", "task_failed", "not_submitted", "timed_out", "submission_unknown", "attention_required"
        }:
            return False
        msg = (
            f"绑定节点 {self._node_display(owner_id)} 当前处于锁屏状态，且未检测到待同步或失败轮次，"
            "已跳过无谓的跨节点克隆；如需在备用节点重建并继续，请发送 `/sync retry` 或直接发送新消息。"
        )
        _send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": msg},
                },
            },
        })
        _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        _pool_log(f"casual /sync on locked node {owner_id} skipped cross-node failover for {session_id}")
        return True

    def handle_request(self, request: dict) -> None:
        if not isinstance(request, dict):
            _send_error(None, "Invalid request", -32600)
            return
        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}

        # Response to a server-initiated request (e.g., elicitation/create).
        if method is None:
            if req_id is not None:
                with self.lock:
                    target_node = self.pending_server_requests.pop(req_id, None)
                if target_node:
                    worker = self.workers.get(target_node)
                    if worker:
                        with contextlib.suppress(PoolError, OSError):
                            worker.send(request, track_client_id=False)
            return

        if method == "initialize":
            self.init_request = request
            if req_id is not None:
                _send_json({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {
                            "name": "gemini-desktop-bridge",
                            "title": "Gemini Desktop",
                            "version": "1.0.0",
                        },
                        "agentCapabilities": {
                            "loadSession": True,
                            "sessionCapabilities": {"list": {}},
                            "promptCapabilities": {"embeddedContext": True},
                        },
                    },
                })
            return

        if method == "session/list":
            def work():
                cwd = params.get("cwd") or str(Path.home())
                probes = probe_all_nodes(
                    self.config.nodes,
                    with_bindings=True,
                    timeout=self.config.probe_timeout,
                    probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
                )
                merged: dict[str, tuple[dict, str]] = {}
                for nid, probe in probes.items():
                    if not probe.get("reachable"):
                        continue
                    for entry in probe.get("bindings") or []:
                        bid = entry.get("binding_id")
                        if not bid:
                            continue
                        existing = merged.get(bid)
                        if existing is None or float(entry.get("updated_at") or 0.0) > float(existing[0].get("updated_at") or 0.0):
                            merged[bid] = (entry, nid)
                sessions = []
                for bid, (entry, owner_id) in sorted(
                    merged.items(),
                    key=lambda kv: float(kv[1][0].get("updated_at") or 0.0),
                    reverse=True,
                ):
                    if self.state.lookup_sticky([f"binding:{bid}"]) is None:
                        self.state.record_sticky(
                            _sticky_keys_for(bid, binding_id=bid, conversation_id=entry.get("conversation_id")),
                            owner_id,
                            binding_id=bid,
                            conversation_id=entry.get("conversation_id"),
                            title=entry.get("title"),
                            updated_at=entry.get("updated_at"),
                        )
                    updated_at = float(entry.get("updated_at") or 0.0)
                    sessions.append({
                        "sessionId": bid,
                        "title": entry.get("title") or "",
                        "cwd": cwd,
                        "updatedAt": datetime.fromtimestamp(updated_at, timezone.utc).isoformat(),
                    })
                _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"sessions": sessions}})

            threading.Thread(target=self._run_guarded, args=(req_id, work), daemon=True).start()
            return

        if method == "session/new":
            def work():
                thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
                existing_sticky = self.state.lookup_sticky([f"thread:{thread_id}"]) if thread_id else None
                sticky_node_id = (existing_sticky or {}).get("node_id")
                preferred_default = (existing_sticky or {}).get("preferred_node") or self._effective_default_node()
                node_id, fallback_reason = self._allocate_new_session_node(
                    preferred_default, sticky_node_id=sticky_node_id
                )
                worker = self._get_worker(node_id)
                node = self.config.node_by_id(node_id)
                forwarded = self._prepare_request_for_node(node, request)
                response = worker.call_sync("session/new", forwarded.get("params") or {}, timeout=20.0)
                if "result" in response and isinstance(response["result"], dict):
                    session_id = response["result"].get("sessionId")
                    if isinstance(session_id, str) and session_id:
                        init_cache = {}
                        if isinstance(params.get("cwd"), str) and params["cwd"]:
                            init_cache["cwd"] = params["cwd"]
                        if isinstance(params.get("mcpServers"), list) and params["mcpServers"]:
                            init_cache["mcpServers"] = params["mcpServers"]
                        preserved_bid = (existing_sticky or {}).get("binding_id")
                        preserved_cid = (existing_sticky or {}).get("conversation_id")
                        preserved_robin = (existing_sticky or {}).get("robin_conversation_id")
                        preserved_title = (existing_sticky or {}).get("title")
                        with self.lock:
                            self.session_nodes[session_id] = node_id
                            self.session_synced_workers.setdefault(session_id, set()).add(node_id)
                            if preserved_bid:
                                self.session_bindings[session_id] = preserved_bid
                            if init_cache:
                                self.session_init_params[session_id] = init_cache
                        if _is_probe_session_id(session_id):
                            _pool_log(f"session/new probe {session_id} -> {node_id} (ephemeral)")
                        else:
                            with self.lock:
                                self.session_preferred_nodes[session_id] = preferred_default
                            sticky_keys = _sticky_keys_for(
                                session_id,
                                binding_id=preserved_bid,
                                conversation_id=preserved_cid,
                                robin_conversation_id=preserved_robin,
                                thread_id=thread_id,
                            )
                            self.state.record_sticky(
                                sticky_keys,
                                node_id,
                                binding_id=preserved_bid,
                                conversation_id=preserved_cid,
                                robin_conversation_id=preserved_robin,
                                title=preserved_title,
                                preferred_node=preferred_default,
                            )
                            _pool_log(
                                f"session/new {session_id} (thread={thread_id or '-'}, preferred={preferred_default or 'auto'}, "
                                f"reused_sticky={bool(sticky_node_id and node_id == sticky_node_id)}) -> {node_id}"
                            )
                            if thread_id and self.config.sync_on_complete:
                                peers = [n for n in self.config.nodes if n.id != node_id]
                                if peers:
                                    def _mirror_thread_sticky():
                                        for peer in peers:
                                            push_sticky_to_peer(
                                                peer, node_id, sticky_keys,
                                                binding_id=preserved_bid,
                                                conversation_id=preserved_cid,
                                                robin_conversation_id=preserved_robin,
                                                title=preserved_title,
                                                preferred_node=preferred_default,
                                                run_fn=self.run_fn,
                                            )
                                    threading.Thread(target=_mirror_thread_sticky, daemon=True).start()
                    _enrich_model_config_options(response["result"])
                    self._inject_environment_config_option(
                        response["result"],
                        session_id=session_id if isinstance(session_id, str) and session_id else None,
                        preferred_node=preferred_default,
                    )
                    _send_json({"jsonrpc": "2.0", "id": req_id, "result": response["result"]})
                    if fallback_reason and isinstance(session_id, str) and session_id and not _is_probe_session_id(session_id):
                        if preferred_default:
                            with self.lock:
                                self._route_notice_state[session_id] = ("degraded", preferred_default, node_id)
                        self._emit_thought(
                            session_id,
                            f"⚠️ 默认工作环境 {self._node_display(preferred_default)} 当前不可用（{fallback_reason}），"
                            f"已自动降级到 {self._node_display(node_id)} 创建会话；恢复后下一轮将自动切回。",
                        )
                else:
                    err = response.get("error") or {"code": -32000, "message": "session/new failed"}
                    _send_json({"jsonrpc": "2.0", "id": req_id, "error": err})

            threading.Thread(target=self._run_guarded, args=(req_id, work), daemon=True).start()
            return

        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            if req_id is not None:
                _send_error(req_id, "Invalid params: missing sessionId", -32602)
            return

        if method == "session/set_config_option" and params.get("configId") == ENV_CONFIG_ID:
            def work_env_option():
                info = self._set_session_environment(session_id, params.get("value"))
                base_opts = self._base_config_options_for(session_id)
                result = {"configOptions": [*base_opts, self._environment_config_option(info["preferred_node"])]}
                _send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
                self._emit_thought(session_id, info["message"])

            threading.Thread(target=self._run_guarded, args=(req_id, work_env_option), daemon=True).start()
            return

        if method == "session/prompt" and req_id is not None:
            env_text = _extract_prompt_text_only(params)
            env_cmd = _parse_env_command(env_text)
            if env_cmd is not None:
                def work_env_cmd():
                    self._handle_env_command(req_id, session_id, env_cmd[0], env_cmd[1])

                threading.Thread(target=self._run_guarded, args=(req_id, work_env_cmd), daemon=True).start()
                return
            sync_parsed = acp._parse_sync_command(env_text) if env_text else None
        else:
            sync_parsed = None

        def route_session_request():
            with self._session_lock(session_id):
                if sync_parsed is not None and sync_parsed[0] == "sync" and req_id is not None:
                    if self._maybe_short_circuit_locked_casual_sync(req_id, session_id):
                        return
                is_turn_boundary = (method == "session/prompt")
                node_id = self.resolve_session_node(
                    session_id,
                    for_new=False,
                    emit_notices=is_turn_boundary,
                    allow_failover=is_turn_boundary,
                )
                node = self.config.node_by_id(node_id)
                worker = self._get_worker(node_id)
                if method == "session/load":
                    init_cache = {}
                    if isinstance(params.get("cwd"), str) and params["cwd"]:
                        init_cache["cwd"] = params["cwd"]
                    if isinstance(params.get("mcpServers"), list) and params["mcpServers"]:
                        init_cache["mcpServers"] = params["mcpServers"]
                    with self.lock:
                        if init_cache:
                            self.session_init_params[session_id] = {**self.session_init_params.get(session_id, {}), **init_cache}
                        self.session_synced_workers.setdefault(session_id, set()).add(node_id)
                elif method == "session/set_model" and isinstance(params.get("modelId"), str) and params["modelId"]:
                    with self.lock:
                        self.session_non_env_configs.setdefault(session_id, {})["model"] = params["modelId"]
                        self.session_synced_workers.setdefault(session_id, set()).add(node_id)
                elif method == "session/set_config_option":
                    cfg_id = params.get("configId")
                    cfg_val = params.get("value")
                    if isinstance(cfg_id, str) and cfg_id and cfg_id != ENV_CONFIG_ID and isinstance(cfg_val, str):
                        with self.lock:
                            self.session_non_env_configs.setdefault(session_id, {})[cfg_id] = cfg_val
                            self.session_synced_workers.setdefault(session_id, set()).add(node_id)
                elif method == "session/prompt":
                    self._ensure_worker_session_state(node_id, session_id, worker)
                forwarded = self._prepare_request_for_node(node, request)
                if method in {"session/load", "session/set_config_option"} and req_id is not None:
                    with self.lock:
                        self._pending_config_sessions[req_id] = session_id
                acquired_lease: str | None = None
                acquired_bid: str | None = None
                if method == "session/prompt" and req_id is not None:
                    is_goal_req = _is_goal_prompt_request(params)
                    with self.lock:
                        known_bid = (
                            self.session_bindings.get(session_id)
                            or self.session_failover_aliases.get(session_id)
                            or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                        )
                        self.inflight_prompts[req_id] = (node_id, session_id, known_bid)
                        self.inflight_goal_meta[req_id] = {
                            "session_id": session_id,
                            "node_id": node_id,
                            "binding_id": known_bid,
                            "is_goal": is_goal_req,
                            "retries": 0,
                        }
                        self.inflight_failover_meta[req_id] = {
                            "request": request,
                            "session_id": session_id,
                            "node_id": node_id,
                            "binding_id": known_bid,
                            "tried_nodes": [node_id],
                            "submitted_progress": False,
                        }
                    if known_bid:
                        self.state.acquire_binding_lease(known_bid, node_id, session_key=session_id)
                        acquired_bid = known_bid
                    else:
                        acquired_lease = self.state.acquire_lease(
                            node_id, session_key=session_id, ttl=self.config.lease_ttl
                        )
                        with self.lock:
                            self.session_leases[session_id] = acquired_lease
                try:
                    worker.send(forwarded)
                except Exception:
                    if method == "session/prompt" and req_id is not None:
                        with self.lock:
                            self.inflight_prompts.pop(req_id, None)
                            self.inflight_goal_meta.pop(req_id, None)
                            self.inflight_failover_meta.pop(req_id, None)
                            if acquired_lease and self.session_leases.get(session_id) == acquired_lease:
                                self.session_leases.pop(session_id, None)
                        if acquired_lease:
                            self.state.release_lease(acquired_lease)
                        if acquired_bid:
                            self.state.release_binding_lease(acquired_bid, owner_node=node_id)
                    raise

        threading.Thread(target=self._run_guarded, args=(req_id, route_session_request), daemon=True).start()

    def _run_guarded(self, req_id, work) -> None:
        with self.lock:
            self._active_guarded_tasks += 1
        try:
            work()
        except Exception as error:  # noqa: BLE001
            if req_id is not None:
                _send_error(req_id, str(error))
        finally:
            with self.lock:
                self._active_guarded_tasks = max(0, self._active_guarded_tasks - 1)

    def is_idle(self) -> bool:
        with self.lock:
            return (
                self._active_guarded_tasks == 0
                and not self.inflight_prompts
                and not self.inflight_goal_meta
                and not self.inflight_failover_meta
                and not self.pending_server_requests
                and not self._pending_config_sessions
            )

    def export_hot_state(self) -> dict:
        with self.lock:
            return {
                "init_request": self.init_request,
                "session_nodes": dict(self.session_nodes),
                "session_bindings": dict(self.session_bindings),
                "session_failover_aliases": dict(self.session_failover_aliases),
                "session_preferred_nodes": dict(self.session_preferred_nodes),
                "session_config_options": {
                    k: [dict(o) if isinstance(o, dict) else o for o in v]
                    for k, v in self.session_config_options.items()
                },
                "last_base_config_options": [
                    dict(o) if isinstance(o, dict) else o for o in self._last_base_config_options
                ],
                "session_init_params": {k: dict(v) for k, v in self.session_init_params.items()},
                "session_non_env_configs": {k: dict(v) for k, v in self.session_non_env_configs.items()},
            }

    def import_hot_state(self, state: dict | None) -> None:
        if not isinstance(state, dict):
            return
        with self.lock:
            if isinstance(state.get("init_request"), dict):
                self.init_request = state["init_request"]
            if isinstance(state.get("session_nodes"), dict):
                self.session_nodes.update({str(k): str(v) for k, v in state["session_nodes"].items() if k and v})
            if isinstance(state.get("session_bindings"), dict):
                self.session_bindings.update({str(k): str(v) for k, v in state["session_bindings"].items() if k and v})
            if isinstance(state.get("session_failover_aliases"), dict):
                self.session_failover_aliases.update(
                    {str(k): str(v) for k, v in state["session_failover_aliases"].items() if k and v}
                )
            if isinstance(state.get("session_preferred_nodes"), dict):
                self.session_preferred_nodes.update(
                    {str(k): (str(v) if v is not None else None) for k, v in state["session_preferred_nodes"].items() if k}
                )
            if isinstance(state.get("session_config_options"), dict):
                for k, v in state["session_config_options"].items():
                    if k and isinstance(v, list):
                        self.session_config_options[str(k)] = [dict(o) if isinstance(o, dict) else o for o in v]
            if isinstance(state.get("last_base_config_options"), list):
                self._last_base_config_options = [
                    dict(o) if isinstance(o, dict) else o for o in state["last_base_config_options"]
                ]
            if isinstance(state.get("session_init_params"), dict):
                for k, v in state["session_init_params"].items():
                    if k and isinstance(v, dict):
                        self.session_init_params[str(k)] = dict(v)
            if isinstance(state.get("session_non_env_configs"), dict):
                for k, v in state["session_non_env_configs"].items():
                    if k and isinstance(v, dict):
                        self.session_non_env_configs[str(k)] = {str(ck): str(cv) for ck, cv in v.items() if ck and isinstance(cv, str)}
            # Workers are freshly spawned after execv, so replay cached model/config state on next turn.
            self.session_synced_workers.clear()

    def _dispatch_raw_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            request = json.loads(line)
        except ValueError:
            _send_error(None, "Parse error", -32700)
            return
        self.handle_request(request)

    def run_stdio(self) -> int:
        global _ACTIVE_ROUTER
        _ACTIVE_ROUTER = self
        watch_paths = _pool_hot_reload_watch_paths()
        watch_baseline = _pool_hot_reload_snapshot(watch_paths)
        hot_state = _load_pool_hot_state()
        initial_remainder = b""
        if isinstance(hot_state, dict):
            self.import_hot_state(hot_state.get("router"))
            rem_b64 = hot_state.get("remainder_b64") or ""
            if rem_b64:
                with contextlib.suppress(ValueError):
                    initial_remainder = base64.b64decode(rem_b64)
            pending_line = hot_state.get("pending_line")
            if isinstance(pending_line, str) and pending_line:
                self._dispatch_raw_line(pending_line)
        reader = acp._StdinLineReader(initial_bytes=initial_remainder)
        try:
            while True:
                line = reader.readline()
                if not line:
                    break
                if (
                    _pool_hot_reload_changed(watch_paths, watch_baseline)
                    and self.is_idle()
                    and _pool_hot_reload_syntax_ok(watch_paths)
                ):
                    try:
                        state_path = _save_pool_hot_state(self, line, bytes(reader.buf))
                        os.environ[POOL_HOT_STATE_ENV] = state_path
                        _pool_log(f"hot-reload execv pid={os.getpid()}")
                        self.shutdown()
                        _pool_execv_self()
                    except OSError as err:
                        _pool_log(f"hot-reload failed: {err}")
                        os.environ.pop(POOL_HOT_STATE_ENV, None)
                self._dispatch_raw_line(line)
        finally:
            self.shutdown()
        return 0

    def shutdown(self) -> None:
        with self.lock:
            workers = list(self.workers.values())
            self.workers.clear()
        for worker in workers:
            worker.terminate()


def _pool_hot_reload_watch_paths() -> list[Path]:
    here = Path(__file__).resolve()
    parent = here.parent
    candidates = [
        here,
        parent / "remote_acp.py",
        parent / "pool.json",
        parent / "acp.py",
        parent / "acp_goal.py",
        parent / "acp_sync.py",
        parent / "acp_context.py",
        parent / "acp_errors.py",
        parent / "policy_shim.py",
        parent / "server.py",
    ]
    seen: set[str] = set()
    paths: list[Path] = []
    for p in candidates:
        sp = str(p)
        if sp not in seen and p.exists():
            seen.add(sp)
            paths.append(p)
    return paths


def _pool_hot_reload_snapshot(paths: list[Path]) -> dict[str, tuple[int, int] | None]:
    snap: dict[str, tuple[int, int] | None] = {}
    for p in paths:
        try:
            st = p.stat()
            snap[str(p)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[str(p)] = None
    return snap


def _pool_hot_reload_changed(paths: list[Path], baseline: dict[str, tuple[int, int] | None]) -> bool:
    if os.environ.get(POOL_HOT_RELOAD_ENV) == "0" or os.environ.get(acp.HOT_RELOAD_ENV) == "0":
        return False
    return _pool_hot_reload_snapshot(paths) != baseline


def _pool_hot_reload_syntax_ok(paths: list[Path]) -> bool:
    for p in paths:
        try:
            source = p.read_text(encoding="utf-8")
            if p.suffix == ".py":
                compile(source, str(p), "exec")
            elif p.suffix == ".json":
                json.loads(source)
        except (OSError, SyntaxError, ValueError) as err:
            _pool_log(f"hot-reload skipped due to invalid {p.name}: {err}")
            return False
    return True


def _save_pool_hot_state(router: ACPPoolRouter, pending_line: str, remainder_bytes: bytes) -> str:
    payload = {
        "router": router.export_hot_state(),
        "pending_line": pending_line,
        "remainder_b64": base64.b64encode(remainder_bytes).decode("ascii") if remainder_bytes else "",
    }
    fd, path = tempfile.mkstemp(prefix="gemini-acp-pool-hot-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _load_pool_hot_state() -> dict | None:
    path = os.environ.pop(POOL_HOT_STATE_ENV, None)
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


def _pool_execv_self() -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    script = str(Path(__file__).resolve())
    os.execv(sys.executable, [sys.executable, script, *sys.argv[1:]])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", help="Path to pool.json configuration file")
    p.add_argument("--nodes", help="Comma-separated nodes, e.g. 'win-mac=hackintosh-ula|win-mac,lamac=local'")
    p.add_argument("--self", dest="self_node", help="Current machine's node ID (runs locally without SSH)")
    p.add_argument("--remote-acp", default=None, help="ACP script path on pool nodes")
    p.add_argument("--remote-python", default=None, help="Python executable path on pool nodes")
    p.add_argument("--ssh", default=None, help="SSH binary path")
    p.add_argument("--port", type=int, default=None, help="SSH port override")
    p.add_argument("--identity", default=None, help="SSH identity file override")
    p.add_argument("--state-db", default=None, help="Path to pool-state.sqlite3")
    p.add_argument("--probe-timeout", type=float, default=None, help="Per-node probe timeout in seconds")
    p.add_argument("--strict-sticky", action="store_true", help="Disable failover when sticky node is offline")
    p.add_argument("--prefer-local", action="store_true", help="Prefer local node on equal idle score & LRU")
    p.add_argument("--default-node", default=None, help="Default soft-preferred work environment for new sessions (node ID or 'auto')")
    p.add_argument("--status", action="store_true", help="Print pool node readiness, idle scores, and sticky routes")
    p.add_argument("--sync", action="store_true", help="Run two-way same-account binding sync across all nodes")
    p.add_argument("--record-sticky", nargs="+", metavar=("NODE_ID", "KEY"), help="Record sticky route keys for NODE_ID")
    p.add_argument("--binding-id", default=None, help="Optional binding_id for --record-sticky")
    p.add_argument("--conversation-id", default=None, help="Optional conversation_id for --record-sticky")
    p.add_argument("--title", default=None, help="Optional title for --record-sticky")
    p.add_argument("--preferred-node", default=None, help="Optional preferred_node ('auto' or node ID) for --record-sticky")
    return p


def main(argv=None) -> int:
    options = build_parser().parse_args(argv)
    if options.record_sticky:
        if len(options.record_sticky) < 2:
            print("Usage: --record-sticky <node_id> <key1> [key2 ...]", file=sys.stderr)
            return 2
        state_db = Path(
            options.state_db or os.environ.get("GEMINI_BRIDGE_POOL_STATE_DB") or str(DEFAULT_STATE_DB)
        ).expanduser()
        store = PoolStateStore(state_db)
        pref_arg = _UNSET
        if options.preferred_node is not None:
            raw_pref = options.preferred_node.strip()
            pref_arg = None if (not raw_pref or raw_pref.lower() == ENV_AUTO_VALUE) else raw_pref
        store.record_sticky(
            options.record_sticky[1:],
            options.record_sticky[0],
            binding_id=options.binding_id,
            conversation_id=options.conversation_id,
            title=options.title,
            preferred_node=pref_arg,
        )
        print(json.dumps({"ok": True, "node_id": options.record_sticky[0], "keys": options.record_sticky[1:]}))
        return 0

    config = load_pool_config(options)
    store = PoolStateStore(config.state_db)

    if options.status:
        probes = probe_all_nodes(config.nodes, with_bindings=False, timeout=config.probe_timeout)
        leases = store.active_lease_counts()
        last_assigned = store.last_assigned_map()
        saved_default = store.get_setting("default_node")
        effective_default = (
            None
            if (saved_default or "").strip().lower() == ENV_AUTO_VALUE
            else (saved_default or config.default_node)
        )
        out = {
            "account": config.account,
            "self_node": config.self_node,
            "default_node": effective_default or ENV_AUTO_VALUE,
            "allow_failover": config.allow_failover,
            "nodes": probes,
            "active_leases": leases,
            "active_binding_leases": store.active_binding_leases(),
            "last_assigned": last_assigned,
            "sticky_routes": store.list_sticky(limit=30),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if options.sync:
        result = sync_all_nodes(config)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not result.get("errors") else 1

    router = ACPPoolRouter(config, state_store=store)
    return router.run_stdio()


if __name__ == "__main__":
    def _handle_signal(*_):
        if _ACTIVE_ROUTER is not None:
            _ACTIVE_ROUTER.shutdown()
        os._exit(0)

    for _sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            signal.signal(_sig, _handle_signal)
    try:
        _rc = main()
    except SystemExit as _exc:
        sys.stdout.flush()
        sys.stderr.flush()
        _rc = _exc.code
    except BaseException:
        traceback.print_exc()
        _rc = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc if isinstance(_rc, int) else 0)
