"""M1a · Pool configuration, node models, failover classifier, and SQLite PoolStateStore.

Extracted from acp_pool.py as a clean leaf module (zero imports of acp_pool/pool_transport).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid

import acp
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
    "draft_present",
    "clear the existing draft in gemini composer",
    "could not clear the existing draft in gemini composer",
    "存在未发送的草稿",
    "残留草稿",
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
DEFAULT_PROBE_TIMEOUT = 8.0
DEFAULT_LEASE_TTL = 45.0
DEFAULT_BINDING_LEASE_TTL = 180.0


def detach_tasks_thread_binding(
    tasks_db_path: Path | str,
    *,
    thread_id: str | None = None,
    binding_id: str | None = None,
    acp_session: str | None = None,
) -> int:
    """Detach t3_thread_id / acp_session_id pointers in tasks.sqlite3 without deleting history."""
    tid = (thread_id or "").strip()
    bid = (binding_id or "").strip()
    sid = (acp_session or "").strip()
    if not tid and not bid and not sid:
        return 0
    db_path = Path(tasks_db_path)
    if not db_path.is_file():
        return 0
    detached = 0
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation'"
            ).fetchone():
                return 0
            rows = db.execute("SELECT id, item FROM conversation").fetchall()
            updates: list[tuple[str, str]] = []
            for row_id, raw in rows:
                try:
                    conv = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(conv, dict):
                    continue
                if bid and conv.get("binding_id") != bid and row_id != bid:
                    continue
                changed = False
                if tid:
                    if conv.get("t3_thread_id") == tid:
                        conv.pop("t3_thread_id", None)
                        changed = True
                    tids = conv.get("t3_thread_ids")
                    if isinstance(tids, list) and tid in tids:
                        remaining = [x for x in tids if x != tid]
                        if remaining:
                            conv["t3_thread_ids"] = remaining
                        else:
                            conv.pop("t3_thread_ids", None)
                        changed = True
                if sid:
                    if conv.get("acp_session_id") == sid:
                        conv.pop("acp_session_id", None)
                        changed = True
                    sids = conv.get("acp_session_ids")
                    if isinstance(sids, list) and sid in sids:
                        remaining_s = [x for x in sids if x != sid]
                        if remaining_s:
                            conv["acp_session_ids"] = remaining_s
                        else:
                            conv.pop("acp_session_ids", None)
                        changed = True
                if changed:
                    updates.append((json.dumps(conv, ensure_ascii=False), row_id))
            if updates:
                with db:
                    db.executemany("UPDATE conversation SET item=? WHERE id=?", updates)
                detached = len(updates)
    except (OSError, sqlite3.Error):
        return 0
    return detached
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
    account: str | None = None
    spillover_only: bool = False
    ephemeral_ttl_hours: float = 0.0
    default_model: str | None = None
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
    default_node_from_cli: bool = False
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

    def effective_account(self, node_id: str | None) -> str:
        node = self.node_by_id(node_id) if node_id else None
        if node is not None and (node.account or "").strip():
            return str(node.account).strip()
        return (self.account or "default").strip()

    def is_cross_account(self, node_a: str | None, node_b: str | None) -> bool:
        if not node_a or not node_b:
            return False
        return self.effective_account(node_a) != self.effective_account(node_b)

    def same_account_peers(self, node_id: str) -> list[NodeConfig]:
        acct = self.effective_account(node_id)
        return [n for n in self.nodes if n.id != node_id and self.effective_account(n.id) == acct]

    def cross_account_node_ids(self, node_id: str) -> set[str]:
        acct = self.effective_account(node_id)
        return {n.id for n in self.nodes if n.id != node_id and self.effective_account(n.id) != acct}

    def is_ephemeral_node(self, node_id: str | None) -> bool:
        node = self.node_by_id(node_id) if node_id else None
        return bool(node is not None and float(node.ephemeral_ttl_hours or 0.0) > 0.0)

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
                    weight=max(1, int(entry.get("weight", 1) or 1)),
                    account=str(entry["account"]).strip() if entry.get("account") else None,
                    spillover_only=bool(entry.get("spillover_only", False)),
                    ephemeral_ttl_hours=max(0.0, float(entry.get("ephemeral_ttl_hours", 0.0) or 0.0)),
                    default_model=str(entry["default_model"]).strip() if entry.get("default_model") else None,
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

    cli_default_node = getattr(options, "default_node", None)
    raw_default_node = (
        cli_default_node
        or os.environ.get("GEMINI_BRIDGE_POOL_DEFAULT_NODE")
        or data.get("default_node")
    )
    cfg = PoolConfig(
        nodes=nodes,
        account=str(data.get("account") or "default"),
        self_node=self_node,
        default_node=None,
        default_node_from_cli=cli_default_node is not None,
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
                    "keep_session INTEGER NOT NULL DEFAULT 0, "
                    "updated_at REAL NOT NULL, "
                    "last_used_at REAL NOT NULL)"
                )
                cols = {row[1] for row in db.execute("PRAGMA table_info(sticky_routes)").fetchall()}
                if "robin_conversation_id" not in cols:
                    db.execute("ALTER TABLE sticky_routes ADD COLUMN robin_conversation_id TEXT")
                if "preferred_node" not in cols:
                    db.execute("ALTER TABLE sticky_routes ADD COLUMN preferred_node TEXT")
                if "keep_session" not in cols:
                    db.execute("ALTER TABLE sticky_routes ADD COLUMN keep_session INTEGER NOT NULL DEFAULT 0")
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
                f"SELECT key, node_id, binding_id, conversation_id, robin_conversation_id, title, preferred_node, updated_at, last_used_at, keep_session "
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
            elif rows and (float(rows[0][7] or 0.0) - float(chosen[7] or 0.0)) > 1.0:
                chosen = rows[0]
            pref = chosen[6]
            if not pref:
                for row in rows:
                    if row[6]:
                        pref = row[6]
                        break
            keep_flag = bool(chosen[9]) or any(bool(row[9]) for row in rows)
            if not keep_flag:
                setting_keys = [f"keep:{k}" for k in clean]
                s_placeholders = ",".join("?" for _ in setting_keys)
                row_s = db.execute(
                    f"SELECT 1 FROM pool_settings WHERE key IN ({s_placeholders}) AND value='1' LIMIT 1",
                    setting_keys,
                ).fetchone()
                keep_flag = row_s is not None
            return {
                "key": chosen[0],
                "node_id": chosen[1],
                "binding_id": chosen[2],
                "conversation_id": chosen[3],
                "robin_conversation_id": chosen[4],
                "title": chosen[5],
                "preferred_node": pref or None,
                "keep_session": keep_flag,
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
        keep_session=_UNSET,
        clear_binding: bool = False,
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
        update_keep = keep_session is not _UNSET
        if clear_binding:
            binding_clauses = (
                "binding_id=excluded.binding_id, "
                "conversation_id=excluded.conversation_id, "
                "robin_conversation_id=excluded.robin_conversation_id, "
                "title=excluded.title, "
            )
        else:
            binding_clauses = (
                "binding_id=COALESCE(excluded.binding_id, sticky_routes.binding_id), "
                "conversation_id=COALESCE(excluded.conversation_id, sticky_routes.conversation_id), "
                "robin_conversation_id=COALESCE(excluded.robin_conversation_id, sticky_routes.robin_conversation_id), "
                "title=COALESCE(NULLIF(excluded.title, ''), sticky_routes.title), "
            )
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                if update_keep:
                    keep_val = 1 if keep_session else 0
                    keep_clause = "keep_session=excluded.keep_session, "
                else:
                    setting_keys = [f"keep:{k}" for k in clean]
                    s_placeholders = ",".join("?" for _ in setting_keys)
                    kept_row = db.execute(
                        f"SELECT 1 FROM pool_settings WHERE key IN ({s_placeholders}) AND value='1' LIMIT 1",
                        setting_keys,
                    ).fetchone()
                    keep_val = 1 if kept_row is not None else 0
                    keep_clause = "keep_session=MAX(sticky_routes.keep_session, excluded.keep_session), "
                for key in clean:
                    db.execute(
                        "INSERT INTO sticky_routes("
                        "key, node_id, binding_id, conversation_id, robin_conversation_id, title, preferred_node, keep_session, updated_at, last_used_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET "
                        "node_id=excluded.node_id, "
                        f"{binding_clauses}"
                        f"{pref_clause}"
                        f"{keep_clause}"
                        "updated_at=MAX(sticky_routes.updated_at, excluded.updated_at), "
                        "last_used_at=excluded.last_used_at "
                        "WHERE excluded.updated_at >= sticky_routes.updated_at",
                        (key, node_id, binding_id, conversation_id, robin_conversation_id, title or "", pref_val, keep_val, ts, now),
                    )
                db.execute(
                    "INSERT INTO node_history(node_id, last_assigned_at) VALUES (?, ?) "
                    "ON CONFLICT(node_id) DO UPDATE SET last_assigned_at=MAX(node_history.last_assigned_at, excluded.last_assigned_at)",
                    (node_id, now),
                )

    def set_keep_session(self, keys: list[str], keep: bool) -> None:
        clean = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k))
        if not clean:
            return
        now = time.time()
        val = 1 if keep else 0
        placeholders = ",".join("?" for _ in clean)
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute(
                    f"UPDATE sticky_routes SET keep_session=? WHERE key IN ({placeholders})",
                    [val, *clean],
                )
                for k in clean:
                    skey = f"keep:{k}"
                    if keep:
                        db.execute(
                            "INSERT INTO pool_settings(key, value, updated_at) VALUES (?, '1', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at",
                            (skey, now),
                        )
                    else:
                        db.execute("DELETE FROM pool_settings WHERE key=?", (skey,))

    def is_keep_session(self, keys: list[str]) -> bool:
        clean = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k))
        if not clean:
            return False
        placeholders = ",".join("?" for _ in clean)
        setting_keys = [f"keep:{k}" for k in clean]
        s_placeholders = ",".join("?" for _ in setting_keys)
        with self.lock, contextlib.closing(self._connect()) as db:
            row = db.execute(
                f"SELECT 1 FROM sticky_routes WHERE key IN ({placeholders}) AND keep_session=1 LIMIT 1",
                clean,
            ).fetchone()
            if row is not None:
                return True
            row_s = db.execute(
                f"SELECT 1 FROM pool_settings WHERE key IN ({s_placeholders}) AND value='1' LIMIT 1",
                setting_keys,
            ).fetchone()
            return row_s is not None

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

    def clear_sticky_binding(self, keys: list[str], *, updated_at: float | None = None) -> None:
        """Reset binding_id/conversation_id/robin_conversation_id/title on stale ephemeral sticky routes."""
        clean = [k for k in keys if isinstance(k, str) and k]
        if not clean:
            return
        now = time.time()
        ts = float(updated_at) if updated_at is not None else now
        placeholders = ",".join("?" for _ in clean)
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                db.execute(
                    "UPDATE sticky_routes SET binding_id=NULL, conversation_id=NULL, "
                    "robin_conversation_id=NULL, title='', updated_at=?, last_used_at=? "
                    f"WHERE key IN ({placeholders})",
                    [ts, now, *clean],
                )

    def detach_thread_binding(
        self,
        keys: list[str],
        *,
        thread_id: str | None = None,
        binding_id: str | None = None,
        acp_session: str | None = None,
        tasks_db_path: Path | str | None = None,
        updated_at: float | None = None,
    ) -> dict[str, int]:
        """Atomically clear sticky_routes AND detach matching pointers in tasks.sqlite3.

        Preserves historical conversation rows in tasks.sqlite3 while ensuring the next
        run for ``thread_id`` / ``acp_session`` cannot silently re-attach to a stale
        or broken Gemini conversation.
        """
        clean = [k for k in keys if isinstance(k, str) and k]
        self.clear_sticky_binding(clean, updated_at=updated_at)
        resolved_thread = (thread_id or "").strip() or None
        if not resolved_thread:
            for k in clean:
                if k.startswith("thread:") and len(k) > len("thread:"):
                    resolved_thread = k[len("thread:"):].strip() or None
                    if resolved_thread:
                        break
        target_db = Path(tasks_db_path) if tasks_db_path is not None else self.db_path.with_name("tasks.sqlite3")
        detached = detach_tasks_thread_binding(
            target_db,
            thread_id=resolved_thread,
            binding_id=binding_id,
            acp_session=acp_session,
        )
        return {"sticky_keys": len(clean), "tasks_detached": detached}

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

    def refresh_lease(self, lease_id: str | None, *, ttl: float = DEFAULT_LEASE_TTL) -> bool:
        if not lease_id:
            return False
        now = time.time()
        with self.lock, contextlib.closing(self._connect()) as db:
            with db:
                cur = db.execute(
                    "UPDATE node_leases SET expires_at=MAX(expires_at, ?) WHERE lease_id=?",
                    (now + ttl, lease_id),
                )
                return bool(cur.rowcount)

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
                "SELECT key, node_id, binding_id, conversation_id, title, preferred_node, updated_at, last_used_at, keep_session "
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
                    "keep_session": bool(r[8]),
                    "updated_at": r[6],
                    "last_used_at": r[7],
                }
                for r in rows
            ]
