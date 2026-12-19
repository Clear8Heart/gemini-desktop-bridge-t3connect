"""Cross-node active-run lease registry and peer Allow takeover for shared-account Bridge nodes.

Each node writes only its own lease files (`<account>__<owner_node>__<key>.json`) into the
Syncthing-synced shared directory (`/ws/shared/.gemini-bridge-leases`) to avoid multi-writer
conflicts. When an owner node becomes unreachable while a Gemini task is still running, an online
peer on the same Gemini account pins the conversation locally so AutomaticConfirmation.swift can
keep clicking Allow until the cloud task settles.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Callable

DEFAULT_LEASE_DIR = Path("/ws/shared/.gemini-bridge-leases")
DEFAULT_LEASE_TTL_S = 90.0
STALE_THRESHOLD_S = 35.0
MAX_LEASE_AGE_S = 1800.0
TAKEOVER_PIN_TTL_S = 900.0
TAKEOVER_PREFIX = "peer-takeover-"
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


def lease_dir() -> Path:
    override = os.environ.get("GEMINI_BRIDGE_LEASE_DIR", "").strip()
    return Path(override) if override else DEFAULT_LEASE_DIR


def _sanitize(value: str) -> str:
    return _SAFE_KEY_RE.sub("_", str(value or "")).strip("_") or "unknown"


def _load_pool_meta(support_dir: Path) -> dict[str, Any] | None:
    pool_path = support_dir / "pool.json"
    if not pool_path.exists():
        return None
    try:
        data = json.loads(pool_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    account = str(data.get("account") or "").strip()
    self_node = str(data.get("self_node") or "").strip()
    nodes = data.get("nodes") if isinstance(data.get("nodes"), list) else []
    if not account or not self_node or len(nodes) < 2:
        return None
    return {"account": account, "self_node": self_node, "nodes": nodes}


def _lease_key(item: dict[str, Any]) -> str:
    return _sanitize(
        str(item.get("binding_id") or item.get("conversation_id") or item.get("task_id") or "")
    )


def _canon_conv(conv_id: str | None) -> str:
    if not isinstance(conv_id, str) or not conv_id:
        return ""
    return conv_id.split("sidebar.conversation.", 1)[-1]


def publish_active_run(
    support_dir: Path,
    item: dict[str, Any],
    *,
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    now: float | None = None,
) -> Path | None:
    """Publish or refresh an active-run lease for the current node."""
    conv_id = str(item.get("conversation_id") or "").strip()
    if not conv_id:
        return None
    task_id = str(item.get("task_id") or "")
    if task_id.startswith(TAKEOVER_PREFIX):
        return None
    meta = _load_pool_meta(support_dir)
    if meta is None:
        return None
    root = lease_dir()
    if not root.parent.exists():
        return None
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    ts = time.time() if now is None else float(now)
    key = _lease_key(item)
    filename = f"{_sanitize(meta['account'])}__{_sanitize(meta['self_node'])}__{key}.json"
    target = root / filename
    payload = {
        "account": meta["account"],
        "owner_node": meta["self_node"],
        "key": key,
        "task_id": task_id,
        "binding_id": str(item.get("binding_id") or ""),
        "conversation_id": conv_id,
        "robin_conversation_id": _canon_conv(conv_id),
        "title": str(item.get("title") or ""),
        "status": "running",
        "updated_at": ts,
        "lease_ttl_s": float(lease_ttl_s),
    }
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return target
    except OSError:
        tmp.unlink(missing_ok=True)
        return None


def clear_active_run(support_dir: Path, item: dict[str, Any]) -> int:
    """Remove any active-run lease owned by this node matching item."""
    meta = _load_pool_meta(support_dir)
    if meta is None:
        return 0
    root = lease_dir()
    if not root.exists():
        return 0
    prefix = f"{_sanitize(meta['account'])}__{_sanitize(meta['self_node'])}__"
    target_key = _lease_key(item)
    target_task = str(item.get("task_id") or "")
    target_conv = _canon_conv(item.get("conversation_id"))
    removed = 0
    for path in root.glob(f"{prefix}*.json"):
        if path.name == f"{prefix}{target_key}.json":
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
            continue
        if not (target_task or target_conv):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (target_task and data.get("task_id") == target_task) or (
            target_conv and _canon_conv(data.get("conversation_id")) == target_conv
        ):
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _resolve_ssh_host_port(host: str, config_path: Path | None = None) -> tuple[str, int]:
    """Resolve SSH config HostName and Port for an alias (first-match-wins), defaulting to (host, 22)."""
    import fnmatch

    cfg = config_path if config_path is not None else (Path.home() / ".ssh" / "config")
    resolved_host = host
    resolved_port = 22
    found_host = False
    found_port = False
    try:
        lines = cfg.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return (resolved_host, resolved_port)
    in_match = False
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        key, val = parts[0].lower(), parts[1].strip()
        if key == "host":
            patterns = val.split()
            matched = False
            negated = False
            for pat in patterns:
                if pat.startswith("!"):
                    if fnmatch.fnmatchcase(host, pat[1:]):
                        negated = True
                elif fnmatch.fnmatchcase(host, pat):
                    matched = True
            in_match = matched and not negated
            continue
        if key == "match":
            in_match = False
            continue
        if not in_match:
            continue
        if key == "hostname" and not found_host and val:
            resolved_host = val.split()[0]
            found_host = True
        elif key == "port" and not found_port and val:
            try:
                p = int(val.split()[0])
                if 1 <= p <= 65535:
                    resolved_port = p
                    found_port = True
            except ValueError:
                pass
        if found_host and found_port:
            break
    return (resolved_host, resolved_port)


def _default_probe_host(host: str, timeout: float = 2.0) -> bool:
    if not host or host == "local":
        return True
    target_host, target_port = _resolve_ssh_host_port(host)
    try:
        with socket.create_connection((target_host, target_port), timeout=timeout):
            return True
    except OSError:
        return False


def _is_peer_reachable(
    node_id: str,
    nodes: list[dict[str, Any]],
    *,
    probe_host_fn: Callable[[str, float], bool] = _default_probe_host,
) -> bool:
    hosts: list[str] = []
    for entry in nodes:
        if isinstance(entry, dict) and str(entry.get("id") or "") == node_id:
            raw = entry.get("hosts")
            if isinstance(raw, list):
                hosts = [str(h).strip() for h in raw if str(h).strip() and str(h).strip() != "local"]
            break
    if not hosts:
        hosts = [node_id]
    for host in hosts:
        if probe_host_fn(host, 2.0):
            return True
    return False


def _sidebar_state_for_conv(sidebar_status: dict[str, Any] | None, conv_id: str) -> str | None:
    if not isinstance(sidebar_status, dict) or sidebar_status.get("status") != "ready":
        return None
    canon = _canon_conv(conv_id)
    for entry in sidebar_status.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or "")
        if eid == conv_id or (canon and _canon_conv(eid) == canon):
            return str(entry.get("status") or "").lower() or None
    return None


def reconcile_peer_takeovers(
    support_dir: Path,
    *,
    sidebar_status: dict[str, Any] | None = None,
    probe_host_fn: Callable[[str, float], bool] = _default_probe_host,
    pin_fn: Callable[[dict[str, Any]], Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect peer active-run leases and pin orphaned running tasks locally for AutomaticConfirmation."""
    result: dict[str, Any] = {"taken_over": [], "released": [], "offline_peers": []}
    meta = _load_pool_meta(support_dir)
    if meta is None:
        return result
    root = lease_dir()
    if not root.exists():
        return result
    ts = time.time() if now is None else float(now)
    account = meta["account"]
    self_node = meta["self_node"]
    nodes = meta["nodes"]
    acct_prefix = f"{_sanitize(account)}__"
    pins_dir = support_dir / "conversation-pins"
    reachability_cache: dict[str, bool] = {}
    desired_takeover_ids: set[str] = set()

    for path in sorted(root.glob(f"{acct_prefix}*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("status") != "running":
            continue
        owner = str(data.get("owner_node") or "").strip()
        if not owner or owner == self_node:
            continue
        updated_at = float(data.get("updated_at") or 0.0)
        age = ts - updated_at
        if age < -60.0 or age > MAX_LEASE_AGE_S:
            continue
        lease_ttl = float(data.get("lease_ttl_s") or DEFAULT_LEASE_TTL_S)
        # Only probe peer if lease is getting stale or expired
        if age < STALE_THRESHOLD_S and (updated_at + lease_ttl) > ts:
            continue
        if owner not in reachability_cache:
            reachability_cache[owner] = _is_peer_reachable(owner, nodes, probe_host_fn=probe_host_fn)
            if not reachability_cache[owner]:
                result["offline_peers"].append(owner)
        if reachability_cache[owner]:
            continue
        conv_id = str(data.get("conversation_id") or "").strip()
        if not conv_id:
            continue
        sb_state = _sidebar_state_for_conv(sidebar_status, conv_id)
        if sb_state and sb_state not in {"running", "generating"}:
            continue
        key = _sanitize(str(data.get("key") or data.get("binding_id") or _canon_conv(conv_id)))
        takeover_task_id = f"{TAKEOVER_PREFIX}{key}"
        desired_takeover_ids.add(takeover_task_id)
        pin_item = {
            "task_id": takeover_task_id,
            "conversation_id": conv_id,
            "binding_id": str(data.get("binding_id") or ""),
            "expires_at": ts + TAKEOVER_PIN_TTL_S,
            "bridge_handles_retry": True,
        }
        if pin_fn is not None:
            pin_fn(pin_item)
        result["taken_over"].append({
            "task_id": takeover_task_id,
            "owner_node": owner,
            "conversation_id": conv_id,
            "binding_id": str(data.get("binding_id") or ""),
        })

    if pins_dir.exists():
        for pin_file in pins_dir.glob(f"{TAKEOVER_PREFIX}*.json"):
            tid = pin_file.stem
            if tid not in desired_takeover_ids:
                try:
                    pin_file.unlink(missing_ok=True)
                    result["released"].append(tid)
                except OSError:
                    pass
    return result
