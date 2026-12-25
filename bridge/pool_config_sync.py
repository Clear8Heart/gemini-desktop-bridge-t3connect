"""Confirmed session config synchronization across ACP pool workers.

Tracks acknowledged non-environment session options (such as ``model`` and
``effort``), versions mutations to invalidate other workers, and replays state
synchronously with strict JSON-RPC / timeout verification before sending prompts.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any

from pool_state import ENV_CONFIG_ID, PoolError


DEFAULT_CONFIG_SYNC_TIMEOUT = 5.0


class ConfigSyncError(PoolError):
    """Raised when replaying confirmed session config to a worker fails."""

    def __init__(
        self,
        *,
        node_id: str,
        session_id: str,
        config_id: str,
        value: str,
        method: str,
        reason: str,
    ) -> None:
        self.node_id = node_id
        self.session_id = session_id
        self.config_id = config_id
        self.value = value
        self.method = method
        self.reason = reason
        super().__init__(
            f"Failed to sync session config '{config_id}={value}' to node '{node_id}' "
            f"via {method}: {reason}"
        )


@dataclass(frozen=True)
class PendingConfigMutation:
    """In-flight client config mutation awaiting worker JSON-RPC acknowledgement."""

    session_id: str
    node_id: str
    config_id: str
    value: str
    method: str


def ordered_config_items(configs: dict[str, str]) -> list[tuple[str, str]]:
    """Return config items ordered so ``model`` is always applied before ``effort`` and others."""
    if not configs:
        return []
    ordered: list[tuple[str, str]] = []
    if "model" in configs:
        ordered.append(("model", configs["model"]))
    if "effort" in configs:
        ordered.append(("effort", configs["effort"]))
    for key, val in configs.items():
        if key not in {"model", "effort"}:
            ordered.append((key, val))
    return ordered


def _format_rpc_error(err: Any) -> str:
    if isinstance(err, dict):
        code = err.get("code")
        message = str(err.get("message") or "").strip()
        if code is not None and message:
            return f"JSON-RPC error {code}: {message}"
        if message:
            return f"JSON-RPC error: {message}"
        if code is not None:
            return f"JSON-RPC error {code}"
    return f"JSON-RPC error: {err}"


def validate_rpc_ack(
    reply: Any,
    *,
    node_id: str,
    session_id: str,
    config_id: str,
    value: str,
    method: str,
) -> Any:
    """Verify a synchronous worker RPC reply succeeded; raise ``ConfigSyncError`` otherwise."""
    if reply is None:
        raise ConfigSyncError(
            node_id=node_id,
            session_id=session_id,
            config_id=config_id,
            value=value,
            method=method,
            reason="empty response",
        )
    if isinstance(reply, dict):
        if "error" in reply and reply["error"] is not None:
            raise ConfigSyncError(
                node_id=node_id,
                session_id=session_id,
                config_id=config_id,
                value=value,
                method=method,
                reason=_format_rpc_error(reply["error"]),
            )
        if "result" not in reply:
            raise ConfigSyncError(
                node_id=node_id,
                session_id=session_id,
                config_id=config_id,
                value=value,
                method=method,
                reason="missing result in JSON-RPC response",
            )
        return reply["result"]
    raise ConfigSyncError(
        node_id=node_id,
        session_id=session_id,
        config_id=config_id,
        value=value,
        method=method,
        reason=f"unexpected response type: {type(reply).__name__}",
    )


def apply_confirmed_mutation(
    current_configs: dict[str, str],
    config_id: str,
    value: str,
    *,
    result: Any = None,
) -> dict[str, str]:
    """Compute the new confirmed config dict after a worker acknowledges a mutation.

    Preserves the exact ``value`` (including legacy model slugs) while clearing stale
    ``effort`` when ``model`` changes, matching ``acp.updated_selection`` semantics.
    """
    updated = dict(current_configs)
    if config_id == "model":
        prev_model = updated.get("model")
        updated["model"] = value
        if prev_model != value:
            updated.pop("effort", None)
        if isinstance(result, dict) and isinstance(result.get("configOptions"), list):
            effort_opt = next(
                (
                    opt for opt in result["configOptions"]
                    if isinstance(opt, dict) and opt.get("id") == "effort"
                ),
                None,
            )
            if effort_opt is None:
                updated.pop("effort", None)
            else:
                cur_effort = effort_opt.get("currentValue")
                if isinstance(cur_effort, str) and cur_effort and cur_effort != "default":
                    updated["effort"] = cur_effort
                else:
                    updated.pop("effort", None)
    else:
        updated[config_id] = value
    return updated


class PoolConfigSync:
    """Thread-safe coordinator for confirmed session config state and worker replay."""

    def __init__(self, lock: threading.RLock | None = None) -> None:
        self.lock = lock or threading.RLock()
        self.configs: dict[str, dict[str, str]] = {}
        self.synced_workers: dict[str, set[str]] = {}
        self.config_versions: dict[str, int] = {}
        self.worker_versions: dict[str, dict[str, int]] = {}
        self.pending_mutations: dict[Any, PendingConfigMutation] = {}

    def register_pending(
        self,
        req_id: Any,
        *,
        session_id: str,
        node_id: str,
        config_id: str,
        value: str,
        method: str,
    ) -> None:
        if req_id is None or not session_id or not node_id or not config_id or config_id == ENV_CONFIG_ID:
            return
        with self.lock:
            self.pending_mutations[req_id] = PendingConfigMutation(
                session_id=session_id,
                node_id=node_id,
                config_id=config_id,
                value=value,
                method=method,
            )

    def discard_pending(self, req_id: Any) -> PendingConfigMutation | None:
        if req_id is None:
            return None
        with self.lock:
            return self.pending_mutations.pop(req_id, None)

    def discard_pending_for_ids(self, req_ids: list[Any] | None) -> None:
        if not req_ids:
            return
        with self.lock:
            for req_id in req_ids:
                self.pending_mutations.pop(req_id, None)

    def has_pending(self) -> bool:
        with self.lock:
            return bool(self.pending_mutations)

    def handle_worker_response(self, node_id: str, msg_id: Any, msg: dict) -> bool:
        """Commit a pending config mutation iff the worker returned a successful JSON-RPC result."""
        if msg_id is None:
            return False
        with self.lock:
            pending = self.pending_mutations.get(msg_id)
            if pending is None or pending.node_id != node_id:
                return False
            self.pending_mutations.pop(msg_id)
            if "error" in msg and msg["error"] is not None:
                return False
            if "result" not in msg:
                return False
            owner_node = pending.node_id or node_id
            self._commit_locked(
                pending.session_id,
                owner_node,
                pending.config_id,
                pending.value,
                result=msg.get("result"),
            )
            return True

    def _commit_locked(
        self,
        session_id: str,
        node_id: str,
        config_id: str,
        value: str,
        *,
        result: Any = None,
    ) -> int:
        current = self.configs.get(session_id) or {}
        self.configs[session_id] = apply_confirmed_mutation(
            current, config_id, value, result=result
        )
        new_version = self.config_versions.get(session_id, 0) + 1
        self.config_versions[session_id] = new_version
        # Invalidate every other worker so switching back to a previously used node replays.
        self.synced_workers[session_id] = {node_id}
        self.worker_versions[session_id] = {node_id: new_version}
        return new_version

    def record_default_model(self, session_id: str, node_id: str, model_id: str) -> bool:
        """Record an acknowledged node default model without overriding an explicit user choice."""
        if not session_id or not node_id or not model_id:
            return False
        with self.lock:
            existing = self.configs.get(session_id)
            if existing and existing.get("model"):
                return False
            self._commit_locked(session_id, node_id, "model", model_id)
            return True

    def mark_node_seeded(self, session_id: str, node_id: str) -> None:
        """Mark a node as synced at the current version when no unapplied config exists yet."""
        if not session_id or not node_id:
            return
        with self.lock:
            if self.configs.get(session_id):
                return
            ver = self.config_versions.get(session_id, 0)
            self.synced_workers.setdefault(session_id, set()).add(node_id)
            self.worker_versions.setdefault(session_id, {})[node_id] = ver

    def invalidate_session(self, session_id: str) -> None:
        with self.lock:
            self.synced_workers.pop(session_id, None)
            self.worker_versions.pop(session_id, None)

    def invalidate_node(self, node_id: str) -> None:
        """Invalidate a worker across all sessions (e.g. after worker process exit/restart)."""
        if not node_id:
            return
        with self.lock:
            for synced in self.synced_workers.values():
                synced.discard(node_id)
            for versions in self.worker_versions.values():
                versions.pop(node_id, None)

    def clear_all_synced(self) -> None:
        with self.lock:
            self.synced_workers.clear()
            self.worker_versions.clear()

    def needs_sync(self, session_id: str, node_id: str) -> bool:
        with self.lock:
            configs = self.configs.get(session_id)
            if not configs:
                return False
            if node_id not in self.synced_workers.get(session_id, set()):
                return True
            cur_ver = self.config_versions.get(session_id, 0)
            if cur_ver > 0 and self.worker_versions.get(session_id, {}).get(node_id) != cur_ver:
                return True
            return False

    def ensure_synced(
        self,
        node_id: str,
        session_id: str,
        worker: Any,
        *,
        effective_session_id: str | None = None,
        timeout: float = DEFAULT_CONFIG_SYNC_TIMEOUT,
    ) -> bool:
        """Replay confirmed session configs to ``worker`` if stale/unsynced.

        Raises ``ConfigSyncError`` on transport error, timeout, or JSON-RPC error
        without marking ``node_id`` synced so callers block prompt submission and
        can retry on the next attempt.

        Returns ``True`` if replay RPCs were sent and acknowledged, ``False`` if
        the worker was already up-to-date or no configs were cached.
        """
        with self.lock:
            if any(change.session_id == session_id for change in self.pending_mutations.values()):
                raise PoolError("Model or option change is pending. Retry after acknowledgement.")
            configs = dict(self.configs.get(session_id) or {})
            if not configs:
                return False
            cur_ver = self.config_versions.get(session_id, 0)
            already_synced = (
                node_id in self.synced_workers.get(session_id, set())
                and (cur_ver == 0 or self.worker_versions.get(session_id, {}).get(node_id) == cur_ver)
            )
            if already_synced:
                return False
            eff_sid = effective_session_id or session_id

        for cfg_id, cfg_val in ordered_config_items(configs):
            if cfg_id == "model":
                method = "session/set_model"
                payload = {"sessionId": eff_sid, "modelId": cfg_val}
            else:
                method = "session/set_config_option"
                payload = {"sessionId": eff_sid, "configId": cfg_id, "value": cfg_val}
            try:
                reply = worker.call_sync(method, payload, timeout=timeout)
            except (PoolError, OSError, ValueError, TimeoutError) as exc:
                raise ConfigSyncError(
                    node_id=node_id,
                    session_id=session_id,
                    config_id=cfg_id,
                    value=cfg_val,
                    method=method,
                    reason=str(exc) or type(exc).__name__,
                ) from exc
            validate_rpc_ack(
                reply,
                node_id=node_id,
                session_id=session_id,
                config_id=cfg_id,
                value=cfg_val,
                method=method,
            )

        with self.lock:
            # Mark synced only if no newer config mutation raced while RPCs were in flight.
            if (self.config_versions.get(session_id, 0) != cur_ver or any(
                    change.session_id == session_id for change in self.pending_mutations.values())):
                self.synced_workers.setdefault(session_id, set()).discard(node_id)
                raise PoolError("Session configuration changed during replay. Retry the prompt.")
            self.synced_workers.setdefault(session_id, set()).add(node_id)
            self.worker_versions.setdefault(session_id, {})[node_id] = cur_ver
        return True
