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
import model_identity
import remote_acp

import pool_state
import pool_transport
from pool_state import (
    DEFAULT_BINDING_LEASE_TTL,
    DEFAULT_CIRCUIT_COOLDOWN,
    DEFAULT_LEASE_TTL,
    DEFAULT_POOL_CONFIG,
    DEFAULT_POOL_LOG,
    DEFAULT_PROBE_TIMEOUT,
    DEFAULT_REMOTE_ACP,
    DEFAULT_REMOTE_PYTHON,
    DEFAULT_SSH,
    DEFAULT_STATE_DB,
    EMPTY_PROBE_SESSION_PREFIX,
    ENV_AUTO_VALUE,
    ENV_COMMAND,
    ENV_CONFIG_ID,
    NodeConfig,
    POOL_HOT_RELOAD_ENV,
    POOL_HOT_STATE_ENV,
    PoolConfig,
    PoolError,
    PoolStateStore,
    SILENT_FAILOVER_ERROR_MARKERS,
    STDOUT_LOCK,
    SUPPORT_DIR,
    _ACTIVE_ROUTER,
    _FAILOVER_FORBIDDEN_MARKERS,
    _LOG_LOCK,
    _POOL_LOG_MAX_BYTES,
    _UNSET,
    _is_probe_session_id,
    _parse_nodes_spec,
    _pool_log,
    is_silent_failover_error,
    load_pool_config,
)
from pool_transport import (
    PoolWorker,
    _acp_cli_command,
    _acp_worker_command,
    _enrich_model_config_options,
    _send_json,
    _ssh_exec_args,
    export_node_bindings,
    export_node_goals,
    import_node_bindings,
    import_node_goals,
    probe_all_nodes,
    probe_node,
    push_sticky_to_peer,
    select_idle_node,
    sync_all_nodes,
)


def _send_error(req_id, message: str, code: int = -32000) -> None:
    _send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})



import hot_reload
from pool_config_sync import PoolConfigSync
import pool_failover
from pool_router import (
    LEASE_REFRESH_INTERVAL,
    MAX_GOAL_DISCONNECT_RETRIES,
    _GOAL_BADGE_PREFIX_RE,
    _GOAL_THOUGHT_PREFIXES,
    _GOAL_TURN_COMPLETE_PREFIX,
    _extract_prompt_text_only,
    _is_goal_prompt_request,
    _parse_env_command,
    _sticky_keys_for,
)


def _parse_handoff_command(text: str | None) -> str | None:
    """Parse /handoff [target_node] [instruction], returning the trimmed argument string or None."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    lower = stripped.lower()
    if lower == "/handoff":
        return ""
    if not lower.startswith("/handoff") or not stripped[8:9].isspace():
        return None
    return stripped[8:].strip()


def _rewrite_prompt_handoff_text(request: dict, new_rest: str) -> dict:
    """Return a shallow-copied session/prompt request with /handoff <node> rewritten to /handoff <rest>."""
    params = request.get("params")
    if not isinstance(params, dict):
        return request
    prompt_parts = params.get("prompt")
    if not isinstance(prompt_parts, list):
        return request
    replacement = f"/handoff {new_rest}".strip() if new_rest else "/handoff"
    new_parts = []
    replaced = False
    for part in prompt_parts:
        if (
            not replaced
            and isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and not part["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
        ):
            updated = dict(part)
            updated["text"] = replacement
            new_parts.append(updated)
            replaced = True
        else:
            new_parts.append(part)
    copied = dict(request)
    copied["params"] = {**params, "prompt": new_parts}
    return copied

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
        self._config_sync = PoolConfigSync(lock=self.lock)
        self.session_non_env_configs: dict[str, dict[str, str]] = self._config_sync.configs  # session_id -> {configId: value}
        self.session_synced_workers: dict[str, set[str]] = self._config_sync.synced_workers  # session_id -> set of node_ids with synced state
        self._pending_config_sessions: dict = {}  # req_id -> session_id for session/load & session/set_config_option
        self.inflight_prompts: dict = {}  # request_id -> (node_id, session_id, binding_id)
        self.inflight_goal_meta: dict = {}  # request_id -> {session_id, node_id, binding_id, is_goal, retries}
        self.inflight_failover_meta: dict = {}  # request_id -> {request, session_id, node_id, binding_id, tried_nodes, submitted_progress}
        self._last_lease_refresh: dict[str, float] = {}
        self.pending_server_requests: dict = {}  # forwarded_server_req_id -> (node_id, orig_msg_id)
        self._active_guarded_tasks: int = 0
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_locks_last_used: dict[str, float] = {}
        self.MAX_SESSION_LOCKS: int = 256
        self._alloc_lock = threading.Lock()
        self._probe_failures: dict[str, int] = {}
        self._degraded_until: dict[str, float] = {}
        self._route_notice_state: dict[str, tuple] = {}
        self._cancelled_sessions: set[str] = set()
        self._active_tool_calls: dict[str, str] = {}  # session_id -> active toolCallId

    def _session_lock(self, session_id: str) -> threading.Lock:
        now = time.monotonic()
        with self.lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            self._session_locks_last_used[session_id] = now
            if len(self._session_locks) > self.MAX_SESSION_LOCKS:
                self._prune_session_locks_locked(keep_session_id=session_id)
            return lock

    def _prune_session_locks_locked(self, *, keep_session_id: str | None = None) -> int:
        """Evict oldest unlocked, inactive session locks to keep memory bounded."""
        target = max(1, (self.MAX_SESSION_LOCKS * 3) // 4)
        if len(self._session_locks) <= target:
            return 0
        candidates = sorted(
            (
                (self._session_locks_last_used.get(sid, 0.0), sid)
                for sid, lk in self._session_locks.items()
                if sid != keep_session_id and not lk.locked() and sid not in self.session_nodes
            ),
            key=lambda item: item[0],
        )
        evicted = 0
        for _, sid in candidates:
            if len(self._session_locks) <= target:
                break
            self._session_locks.pop(sid, None)
            self._session_locks_last_used.pop(sid, None)
            evicted += 1
        return evicted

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
        forced = os.environ.get("GEMINI_BRIDGE_TASK_NODE", "").strip()
        if forced and self.config.node_by_id(forced) is not None:
            return forced
        if self.config.default_node_from_cli:
            if self.config.default_node and self.config.node_by_id(self.config.default_node) is not None:
                return self.config.default_node
            return None
        saved = self.state.get_setting("default_node")
        if saved is not None:
            if saved.strip().lower() == ENV_AUTO_VALUE:
                return None
            if self.config.node_by_id(saved.strip()) is not None:
                return saved.strip()
        if self.config.default_node and self.config.node_by_id(self.config.default_node) is not None:
            return self.config.default_node
        return None

    def _task_effort_node(self, effort: str | None) -> str | None:
        value = str(effort or "").strip().lower()
        forced = os.environ.get("GEMINI_BRIDGE_TASK_NODE", "").strip()
        if value in {"medium", "high", "max"}:
            if forced and self.config.node_by_id(forced) is not None:
                return forced
            if self.config.node_by_id("lamac") is not None:
                return "lamac"
            return None
        if value in {"default", "minimal", "low"}:
            if self.config.node_by_id("deemac") is not None:
                return "deemac"
        return None

    def _session_effort(self, session_id: str) -> str | None:
        with self.lock:
            value = (self.session_non_env_configs.get(session_id) or {}).get("effort")
            if isinstance(value, str) and value:
                return value
            for option in self.session_config_options.get(session_id) or []:
                if isinstance(option, dict) and option.get("id") == "effort":
                    current = option.get("currentValue")
                    if isinstance(current, str) and current:
                        return current
        return None

    @staticmethod
    def _prompt_has_mcp_intent(params: dict) -> bool:
        text = _extract_prompt_text_only(params)
        return any(marker in text for marker in (
            "Cloud Terminal MCP", "T3 Code MCP", "t3_thread_read", "delegate_task", "task_status",
            "start_process", "sh.exec", "tools/call", "tools/list",
        ))

    def _remember_effort_preference(self, session_id: str, effort: str | None) -> None:
        target = self._task_effort_node(effort)
        if not session_id or not target:
            return
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        with self.lock:
            self.session_preferred_nodes[session_id] = target
            current_node = self.session_nodes.get(session_id)
            known_bid = self.session_bindings.get(session_id) or self.session_failover_aliases.get(session_id)
        keys = _sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id)
        sticky = self.state.lookup_sticky(keys)
        current_node = current_node or (sticky or {}).get("node_id")
        if current_node:
            self.state.record_sticky(
                keys,
                current_node,
                binding_id=known_bid or (sticky or {}).get("binding_id"),
                conversation_id=(sticky or {}).get("conversation_id"),
                robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                title=(sticky or {}).get("title"),
                preferred_node=target,
            )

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
        clear_binding: bool = False,
    ) -> None:
        if not self.config.sync_on_complete or not owner_node_id or not keys:
            return
        peers = self.config.same_account_peers(owner_node_id)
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
                        clear_binding=clear_binding,
                        run_fn=self.run_fn,
                    )

        threading.Thread(target=_push, daemon=True).start()

    def _ensure_worker_session_state(self, node_id: str, session_id: str, worker) -> None:
        """Replay confirmed model/config options to a worker that is stale or has not yet seen this session."""
        with self.lock:
            eff_sid = self.session_failover_aliases.get(session_id) or session_id
        self._config_sync.ensure_synced(
            node_id,
            session_id,
            worker,
            effective_session_id=eff_sid,
            timeout=5.0,
        )

    def _apply_node_default_model(
        self,
        node: NodeConfig | None,
        worker,
        session_id: str,
        response_result: dict | None = None,
    ) -> None:
        """Apply node-level default_model on new/refreshed sessions without overriding explicit user choices."""
        if node is None or not node.default_model or not session_id:
            return
        default = node.default_model
        option = next((opt for opt in (response_result or {}).get("configOptions", [])
                       if isinstance(opt, dict) and opt.get("id") == "model"), None)
        if option is not None:
            advertised = {item["value"]: {"label": item.get("name")} for item in option.get("options", [])
                          if isinstance(item, dict) and isinstance(item.get("value"), str)}
            default = model_identity.resolve_slug(default, advertised)
            if default not in advertised:
                return
        with self.lock:
            if (self.session_non_env_configs.get(session_id) or {}).get("model"):
                return
        try:
            reply = worker.call_sync("session/set_model", {"sessionId": session_id, "modelId": default}, timeout=5.0)
        except (PoolError, OSError, ValueError):
            return
        if not isinstance(reply, dict) or "error" in reply or "result" not in reply:
            return
        self._config_sync.record_default_model(session_id, node.id, default)
        if option is not None:
            option["currentValue"] = default

    def _is_ephemeral_sticky_stale(
        self,
        node_id: str | None,
        sticky: dict | None,
        *,
        probe: dict | None = None,
        known_binding_id: str | None = None,
    ) -> tuple[bool, str]:
        """Return (is_stale, reason) when an ephemeral node's sticky session expired or was GC'd."""
        if not node_id or not sticky or not self.config.is_ephemeral_node(node_id):
            return False, ""
        node = self.config.node_by_id(node_id)
        ttl_hours = float(getattr(node, "ephemeral_ttl_hours", 0.0) or 0.0)
        updated_at = float(sticky.get("updated_at") or 0.0)
        if not sticky.get("keep_session") and ttl_hours > 0 and updated_at > 0 and (time.time() - updated_at) > ttl_hours * 3600.0:
            return True, f"ttl_expired>{ttl_hours:g}h"
        bid = known_binding_id or sticky.get("binding_id")
        if bid and isinstance(probe, dict) and probe.get("reachable"):
            matched = probe.get("matched_session")
            if isinstance(matched, dict) and not matched.get("found"):
                return True, "binding_deleted_by_gc"
        return False, ""

    def _allocate_new_session_node(
        self,
        preferred_node: str | None,
        *,
        sticky_node_id: str | None = None,
        find_session: str | None = None,
        keep_session: bool = False,
        preserve_binding: bool = False,
    ) -> tuple[str, str | None, dict[str, dict]]:
        """Allocate a node for session/new, honoring explicit task-node routing before soft sticky preferences."""
        forced_task_node = os.environ.get("GEMINI_BRIDGE_TASK_NODE", "").strip()
        if forced_task_node and self.config.node_by_id(forced_task_node) is not None:
            preferred_node = forced_task_node
            sticky_node_id = None
        probes = probe_all_nodes(
            self.config.nodes,
            with_bindings=False,
            find_session=find_session,
            timeout=self.config.probe_timeout,
            probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
        )
        degraded = self._update_circuit_breaker(probes)
        if sticky_node_id and self.config.node_by_id(sticky_node_id) is not None:
            sticky_probe = probes.get(sticky_node_id) or {}
            # A live owner with a blocked UI can still serve /sync. Opening a
            # thread must not discard its native history or change accounts.
            if preserve_binding and sticky_probe.get('admission_block'):
                return sticky_node_id, None, probes
            if sticky_probe.get("ready") and sticky_node_id not in degraded:
                _pool_log(f"reused sticky node '{sticky_node_id}' for session/new")
                return sticky_node_id, None, probes
        if preferred_node and self.config.node_by_id(preferred_node) is not None:
            pref_probe = probes.get(preferred_node) or {}
            if pref_probe.get("ready") and preferred_node not in degraded:
                _pool_log(f"allocated new session to preferred node '{preferred_node}'")
                return preferred_node, None, probes
            reason = (
                pref_probe.get("block_reason")
                or pref_probe.get("error")
                or ("degraded" if preferred_node in degraded else "offline")
            )
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                prefer_native=keep_session,
                exclude_nodes=degraded | {preferred_node},
                nodes=self.config.nodes,
            )
            fb_id = fallback["node_id"]
            _pool_log(
                f"preferred default node '{preferred_node}' unavailable ({reason}); "
                f"falling back new session -> '{fb_id}'"
            )
            return fb_id, str(reason), probes
        with self._alloc_lock:
            chosen = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                prefer_native=keep_session,
                exclude_nodes=degraded,
                nodes=self.config.nodes,
            )
            node_id = chosen["node_id"]
            self.state.acquire_lease(node_id, session_key=f"alloc:{uuid.uuid4().hex[:12]}", ttl=15.0)
        _pool_log(
            f"allocated new session to node '{node_id}' "
            f"(runtime={chosen.get('runtime_kind')}, one_active={chosen.get('one_active_busy')}, "
            f"send_busy={chosen.get('send_window_busy')}, active_bindings={chosen.get('active_binding_count')})"
        )
        return node_id, None, probes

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
            target_blocked_unbound = bool(target_probe.get("one_active_busy"))
            is_delegated_child = bool(thread_id and thread_id.startswith("thread:delegated-task:"))
            current_probe = probes.get(current_node) or {} if current_node else {}
            current_healthy = bool(current_node and current_probe.get("ready") and current_node not in degraded)
            # Never hot-switch onto a node blocked by an unbound active task (NATIVE_BINDING_PENDING),
            # and keep delegated subagents on their already-balanced healthy node if target is busy.
            target_busy_for_child = (
                is_delegated_child
                and bool(current_node and current_node != target)
                and current_healthy
                and (
                    target_blocked_unbound
                    or bool(target_probe.get("send_window_busy"))
                    or int(target_probe.get("active_binding_count") or 0) > 0
                    or int(target_probe.get("active_tasks") or 0) > 0
                )
            )
            if target_busy_for_child:
                with self.lock:
                    self.session_preferred_nodes[session_id] = None
                self.state.record_sticky(
                    keys,
                    current_node,
                    binding_id=known_bid,
                    conversation_id=(sticky or {}).get("conversation_id"),
                    robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
                    title=(sticky or {}).get("title"),
                    preferred_node=None,
                )
                _pool_log(
                    f"env_switch_skipped_child_balanced session={session_id} "
                    f"keep={current_node} busy_target={target}"
                )
                return {
                    "preferred_node": None,
                    "node_id": current_node,
                    "switched": False,
                    "ready": False,
                    "reason": "target_busy_for_delegated_child",
                    "message": (
                        f"子代理当前已均衡分配在 **{self._node_display(current_node)}**，"
                        f"目标节点 **{self._node_display(target)}** 正忙，保持自动调度以避免回拉拥堵。"
                    ),
                }
            target_ready = (
                bool(target_probe.get("ready"))
                and target not in degraded
                and not target_blocked_unbound
            )
            with self.lock:
                self.session_preferred_nodes[session_id] = target

            if target_ready:
                switched = bool(current_node and current_node != target)
                cross_account = bool(switched and self.config.is_cross_account(current_node, target))
                if cross_account:
                    record_keys, fresh_sid = self._reset_session_for_cross_account_switch(
                        session_id,
                        target,
                        thread_id=thread_id,
                        preferred_node=target,
                    )
                    self._mirror_sticky_async(
                        target,
                        record_keys,
                        binding_id=None,
                        conversation_id=None,
                        title=None,
                        preferred_node=target,
                    )
                    _pool_log(
                        f"env_switch session={session_id} {current_node or '-'} -> {target} "
                        f"(switched=True cross_account=True fresh_sid={fresh_sid or '-' })"
                    )
                    return {
                        "preferred_node": target,
                        "node_id": target,
                        "switched": True,
                        "ready": True,
                        "cross_account": True,
                        "message": (
                            f"已将当前会话切换至跨账号工作环境 **{self._node_display(target)}**"
                            "（因 Google 账号不同，无法直接复用原账号绑定；已在目标环境新开独立会话，下轮发送时自动携带 T3 历史上下文继续）。"
                        ),
                    }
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

    def _handle_keep_command(self, req_id, session_id: str, cmd: str, payload) -> None:
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        with self.lock:
            known_bid = self.session_bindings.get(session_id) or self.session_failover_aliases.get(session_id)
            cached_node = self.session_nodes.get(session_id)
        base_keys = _sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id)
        sticky = self.state.lookup_sticky(base_keys)
        all_keys = _sticky_keys_for(
            session_id,
            binding_id=known_bid or (sticky or {}).get("binding_id"),
            conversation_id=(sticky or {}).get("conversation_id"),
            robin_conversation_id=(sticky or {}).get("robin_conversation_id"),
            thread_id=thread_id,
        )
        actual_node = cached_node or (sticky or {}).get("node_id")
        if cmd == "status":
            kept = bool((sticky or {}).get("keep_session")) or self.state.is_keep_session(all_keys)
            state_label = "已开启（默认不丢会话）" if kept else "未开启（沿用默认轮换/清理策略）"
            lines = [
                f"- **会话锁定状态**：**{state_label}**",
                f"- **当前所在节点**：`{self._node_display(actual_node) if actual_node else '未分配'}`",
            ]
            if thread_id:
                lines.append(f"- **T3 线程**：`{thread_id}`")
            if known_bid or (sticky or {}).get("binding_id"):
                lines.append(f"- **Gemini Binding**：`{known_bid or (sticky or {}).get('binding_id')}`")
            lines.append("")
            lines.append("用法：`/keep` 开启锁定、`/unkeep`（或 `/keep off`）解除锁定、`/keep status` 查看当前状态。")
            self._emit_assistant_text(session_id, "\n".join(lines))
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            return
        enabled = bool(payload)
        self.state.set_keep_session(all_keys, enabled)
        _pool_log(
            f"keep_session={'on' if enabled else 'off'} session={session_id} "
            f"thread={thread_id or '-'} node={actual_node or '-'}"
        )
        if enabled:
            msg = (
                "🔒 已为当前线程开启 **不丢会话锁定（`/keep`）**：\n"
                "- 跳过长会话自动轮换（`auto_handoff`）\n"
                "- 跳过临时节点 24 小时过期重置（`ephemeral_ttl_hours`）\n"
                "- 新建分配时优先原生 ARM64 节点\n\n"
                "如需恢复默认策略，发送 `/unkeep` 即可；如需手动开新会话，仍可随时使用 `/handoff`。"
            )
        else:
            msg = (
                "🔓 已解除当前线程的 **不丢会话锁定（`/unkeep`）**，恢复默认的长会话自动轮换与临时节点过期策略。"
            )
        self._emit_assistant_text(session_id, msg)
        _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

    def _prepare_cross_node_handoff(self, session_id: str, raw_target: str) -> dict:
        """Switch session to `raw_target` node for a fresh-conversation /handoff without carrying over the old conversation_id."""
        target = self.config.resolve_node_target(raw_target)
        if not target:
            raise PoolError("请指定具体的目标节点名称（例如 deemac / lamac / win-mac）。")
        thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
        with self._session_lock(session_id):
            with self.lock:
                known_bid = (
                    self.session_bindings.get(session_id)
                    or self.session_failover_aliases.get(session_id)
                    or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                )
            if self._has_active_prompt_for_session(session_id, known_bid):
                raise PoolError("当前会话有正在执行的任务，请等待本轮完成后再执行跨节点 /handoff。")
            probes = probe_all_nodes(
                self.config.nodes,
                with_bindings=False,
                timeout=self.config.probe_timeout,
                probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
            )
            degraded = self._update_circuit_breaker(probes)
            target_probe = probes.get(target) or {}
            if not (bool(target_probe.get("ready")) and target not in degraded):
                reason = target_probe.get("block_reason") or target_probe.get("error") or "node_unavailable"
                return {
                    "ready": False,
                    "target": target,
                    "message": f"无法一键转交至 **{self._node_display(target)}**：该节点当前不可用（`{reason}`）。",
                }
            keys = _sticky_keys_for(session_id, thread_id=thread_id)
            with self.lock:
                self.session_preferred_nodes[session_id] = target
                self.session_nodes[session_id] = target
                self.session_bindings.pop(session_id, None)
                self.session_failover_aliases.pop(session_id, None)
                self._route_notice_state.pop(session_id, None)
                self._config_sync.invalidate_session(session_id)
            self.state.record_sticky(
                keys,
                target,
                binding_id=None,
                conversation_id=None,
                robin_conversation_id=None,
                title=None,
                preferred_node=target,
                clear_binding=True,
            )
            self._mirror_sticky_async(
                target,
                keys,
                binding_id=None,
                conversation_id=None,
                title=None,
                preferred_node=target,
                clear_binding=True,
            )
            _pool_log(f"handoff_cross_node session={session_id} target={target} thread={thread_id or '-'}")
            return {
                "ready": True,
                "target": target,
                "message": f"🔀 正在跨节点一键转交至 **{self._node_display(target)}** 并创建全新 Gemini 会话（复用原上下文 + T3 Thread MCP）…",
            }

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
        running_takeovers: list[tuple] = []
        cancelled_prompts: list[tuple] = []
        regular_errors: list[tuple] = []
        with self.lock:
            if self.workers.get(node_id) is worker:
                self.workers.pop(node_id, None)
            self._config_sync.invalidate_node(node_id)
            self._config_sync.discard_pending_for_ids(orphaned_ids)
            for req_id in orphaned_ids or []:
                self._pending_config_sessions.pop(req_id, None)
            for sreq_id, sreq_entry in list(self.pending_server_requests.items()):
                owner_id = sreq_entry[0] if isinstance(sreq_entry, tuple) else sreq_entry
                if owner_id == node_id:
                    self.pending_server_requests.pop(sreq_id, None)
            # Invalidate cached session_nodes pointing to the exited worker so next call re-probes/fails over.
            for sid, owner in list(self.session_nodes.items()):
                if owner == node_id:
                    self.session_nodes.pop(sid, None)
                    lid = self.session_leases.pop(sid, None)
                    if lid:
                        released_leases.append(lid)
            orphaned_sessions: dict = {}
            for req_id, info in list(self.inflight_prompts.items()):
                if info[0] == node_id:
                    self.inflight_prompts.pop(req_id, None)
                    orphaned_sessions[req_id] = info[1]
                    lid = self.session_leases.pop(info[1], None)
                    if lid:
                        released_leases.append(lid)
                    if info[2]:
                        released_bindings.append(info[2])
            for req_id in orphaned_ids or []:
                meta = self.inflight_goal_meta.pop(req_id, None)
                fmeta = self.inflight_failover_meta.pop(req_id, None)
                sid = (
                    (fmeta.get("session_id") if isinstance(fmeta, dict) else None)
                    or (meta.get("session_id") if isinstance(meta, dict) else None)
                    or orphaned_sessions.get(req_id)
                )
                if sid and sid in self._cancelled_sessions:
                    tool_id = self._active_tool_calls.pop(sid, None)
                    cancelled_prompts.append((req_id, sid, tool_id))
                    continue
                if meta and meta.get("is_goal") and int(meta.get("retries", 0)) < MAX_GOAL_DISCONNECT_RETRIES:
                    goal_resumes.append((req_id, meta))
                elif self.config.allow_failover and fmeta and not fmeta.get("submitted_progress"):
                    self._degraded_until[node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                    silent_failovers.append((req_id, fmeta))
                elif (
                    self.config.allow_failover
                    and fmeta
                    and fmeta.get("submitted_progress")
                    and int(fmeta.get("takeover_retries", 0)) < 1
                    and len(self.config.nodes) > 1
                ):
                    self._degraded_until[node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                    running_takeovers.append((req_id, fmeta))
                else:
                    tool_id = self._active_tool_calls.pop(sid, None) if sid else None
                    regular_errors.append((req_id, sid, tool_id))
        for lid in released_leases:
            self.state.release_lease(lid)
        for bid in released_bindings:
            self.state.release_binding_lease(bid, owner_node=node_id)
        for req_id, sid, tool_id in cancelled_prompts:
            if tool_id and sid:
                _send_json({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": tool_id,
                            "status": "failed",
                            "title": "Gemini task cancelled",
                        },
                    },
                })
            _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
        for req_id, sid, tool_id in regular_errors:
            if tool_id and sid:
                _send_json({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": tool_id,
                            "status": "failed",
                            "title": f"Gemini node '{node_id}' disconnected",
                        },
                    },
                })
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
        for req_id, fmeta in running_takeovers:
            threading.Thread(
                target=self._auto_takeover_running_after_disconnect,
                args=(req_id, fmeta, node_id),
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
                cross_acct_excl = self.config.cross_account_node_ids(old_node_id) if (known_bid and old_node_id) else set()
                try:
                    fallback = select_idle_node(
                        probes,
                        self.state,
                        prefer_local=self.config.prefer_local,
                        exclude_nodes=degraded | set(tried_nodes) | cross_acct_excl,
                        nodes=self.config.nodes,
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
                self._ensure_worker_session_state(new_owner, session_id, worker)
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

    def _auto_takeover_running_after_disconnect(self, req_id, fmeta: dict, failed_node_id: str) -> None:
        """Take over a mid-turn running prompt on an online peer via /sync without dropping the T3 turn."""
        session_id = fmeta.get("session_id") or ""
        tried_nodes = list(fmeta.get("tried_nodes") or ([failed_node_id] if failed_node_id else []))
        takeover_retries = int(fmeta.get("takeover_retries", 0)) + 1
        if not session_id:
            _send_error(req_id, f"Gemini node '{failed_node_id}' disconnected. Use /sync or retry.")
            return
        self._emit_thought(
            session_id,
            f"⚠️ 节点 {self._node_display(failed_node_id)} 断开连接，正在自动切换到同账号在线节点接管运行中的任务与自动确认…",
        )
        try:
            with self._session_lock(session_id):
                with self.lock:
                    known_bid = (
                        self.session_bindings.get(session_id)
                        or self.session_failover_aliases.get(session_id)
                        or fmeta.get("binding_id")
                        or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                    )
                probes = probe_all_nodes(
                    self.config.nodes,
                    with_bindings=False,
                    find_session=known_bid or session_id,
                    timeout=self.config.probe_timeout,
                    probe_fn=lambda n, **kw: self.probe_fn(n, run_fn=self.run_fn, **kw),
                )
                degraded = self._update_circuit_breaker(probes)
                cross_acct_excl = self.config.cross_account_node_ids(failed_node_id) if failed_node_id else set()
                try:
                    fallback = select_idle_node(
                        probes,
                        self.state,
                        prefer_local=self.config.prefer_local,
                        exclude_nodes=degraded | {failed_node_id} | cross_acct_excl,
                        nodes=self.config.nodes,
                    )
                except PoolError:
                    acp_errors.record_diagnostic(
                        task_id=str(req_id),
                        host_node=failed_node_id,
                        phase="pool_failover",
                        code="running_takeover_no_peer",
                        recovery_action="surface_disconnect_error",
                        detail=f"failed_node={failed_node_id}",
                    )
                    _send_error(req_id, f"Gemini node '{failed_node_id}' disconnected. Use /sync or retry.")
                    return

                new_owner = fallback["node_id"]
                _pool_log(
                    f"running_takeover req={req_id} session={session_id} "
                    f"{failed_node_id} -> {new_owner} binding={known_bid or '-'}"
                )
                thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
                sticky = self.state.lookup_sticky(
                    _sticky_keys_for(session_id, binding_id=known_bid, thread_id=thread_id)
                )
                failover_bid = self._failover_binding(session_id, failed_node_id, new_owner, probes, sticky)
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
                self._emit_thought(
                    session_id,
                    f"🔄 已切换至 {self._node_display(new_owner)} 接管运行中的 Gemini 任务（自动 Allow + 同步输出）。",
                )

                node = self.config.node_by_id(new_owner)
                worker = self._get_worker(new_owner)
                self._ensure_worker_session_state(new_owner, session_id, worker)
                sync_req = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "/sync"}],
                    },
                }
                forwarded = self._prepare_request_for_node(node, sync_req)
                with self.lock:
                    self.inflight_prompts[req_id] = (new_owner, session_id, eff_bid)
                    self.inflight_failover_meta[req_id] = {
                        "request": sync_req,
                        "session_id": session_id,
                        "node_id": new_owner,
                        "binding_id": eff_bid,
                        "tried_nodes": [*tried_nodes, new_owner],
                        "submitted_progress": True,
                        "post_submit_synced": True,
                        "takeover_retries": takeover_retries,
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
                host_node=failed_node_id,
                phase="pool_failover",
                code="running_takeover_error",
                recovery_action="surface_disconnect_error",
                detail=str(error),
            )
            _send_error(
                req_id,
                f"Gemini node '{failed_node_id}' disconnected and auto-takeover failed: {error}. Use /sync or retry.",
            )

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
            with self._session_lock(session_id):
                with self.lock:
                    known_bid = (
                        self.session_bindings.get(session_id)
                        or self.session_failover_aliases.get(session_id)
                        or meta.get("binding_id")
                        or (session_id if acp.BINDING_ID.fullmatch(session_id) else None)
                    )
                origin_node = self.config.node_by_id(failed_node_id) if failed_node_id else None
                skip_failover_reason: str | None = None
                if origin_node is not None and len(self.config.nodes) > 1:
                    def _probe_origin(sid: str) -> dict:
                        try:
                            probe = self.probe_fn(
                                origin_node,
                                with_bindings=False,
                                find_session=known_bid or sid,
                                timeout=4.0,
                                retries=0,
                                run_fn=self.run_fn,
                            )
                        except TypeError:
                            probe = self.probe_fn(
                                origin_node,
                                with_bindings=False,
                                find_session=known_bid or sid,
                                timeout=4.0,
                                run_fn=self.run_fn,
                            )
                        if not isinstance(probe, dict):
                            return {}
                        matched = probe.get("matched_session") or {}
                        active_bindings = probe.get("active_bindings") or []
                        return {
                            "status": matched.get("latest_status") or matched.get("task_status"),
                            "active": bool(known_bid and known_bid in active_bindings),
                            "probe": probe,
                        }

                    verdict = pool_failover.verify_origin_before_goal_failover(
                        _probe_origin, session_id, timeout_s=4.0
                    )
                    if verdict.get("skip_failover"):
                        skip_failover_reason = str(verdict.get("reason") or "origin_active")

                if skip_failover_reason:
                    # Origin node is still running or already completed this turn: do NOT fail over
                    # to a backup node with /goal resume (which would double-fire the Goal turn).
                    # Instead, reconnect to origin_node and attach/collect via /sync.
                    notice = (
                        f"ℹ️ 原节点 {failed_node_id} 核验状态为 {skip_failover_reason}，"
                        "避免切换备节点重复触发 Goal 轮次，改为在原节点执行 /sync 接管。"
                    )
                    _send_json({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": session_id,
                            "update": {
                                "sessionUpdate": "agent_thought_chunk",
                                "content": {"type": "text", "text": notice},
                            },
                        },
                    })
                    node_id = failed_node_id
                    node = origin_node
                    resume_text = "/sync"
                else:
                    if failed_node_id and len(self.config.nodes) > 1:
                        with self.lock:
                            self._degraded_until[failed_node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                    node_id = self.resolve_session_node(session_id, for_new=False, emit_notices=True)
                    node = self.config.node_by_id(node_id)
                    resume_text = "/goal resume"
                worker = self._get_worker(node_id)
                self._ensure_worker_session_state(node_id, session_id, worker)
                resume_req = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": resume_text}],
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
            forwarded_sreq_id = f"pool_sreq:{node_id}:{msg_id}"
            with self.lock:
                self.pending_server_requests[forwarded_sreq_id] = (node_id, msg_id)
            msg = {**msg, "id": forwarded_sreq_id}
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
                refresh_bid = None
                refresh_lid = None
                with self.lock:
                    if upd_kind == "tool_call":
                        tc_id = update.get("toolCallId")
                        if isinstance(tc_id, str) and tc_id:
                            self._active_tool_calls[sid] = tc_id
                    elif upd_kind == "tool_call_update" and update.get("status") in {"completed", "failed"}:
                        tc_id = update.get("toolCallId")
                        if tc_id and self._active_tool_calls.get(sid) == tc_id:
                            self._active_tool_calls.pop(sid, None)
                    trigger_post_submit_sync = False
                    if is_post_submit:
                        for fm in self.inflight_failover_meta.values():
                            if fm.get("node_id") == node_id and fm.get("session_id") == sid:
                                fm["submitted_progress"] = True
                                if not fm.get("post_submit_synced") and self.config.sync_on_complete:
                                    fm["post_submit_synced"] = True
                                    trigger_post_submit_sync = True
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
                            if info[0] == node_id and info[1] == sid:
                                refresh_bid = info[2] or self.session_bindings.get(sid)
                                refresh_lid = self.session_leases.get(sid)
                                self._last_lease_refresh[sid] = now
                                break
                if refresh_bid:
                    self.state.acquire_binding_lease(refresh_bid, node_id, session_key=sid)
                if refresh_lid:
                    self.state.refresh_lease(refresh_lid, ttl=self.config.lease_ttl)
                if trigger_mid_goal_sync or trigger_post_submit_sync:
                    threading.Thread(
                        target=self._post_prompt_sync,
                        args=(node_id, sid),
                        daemon=True,
                    ).start()
        if ("result" in msg or "error" in msg) and method is None:
            self._config_sync.handle_worker_response(node_id, msg_id, msg)
            with self.lock:
                config_sid = self._pending_config_sessions.pop(msg_id, None)
            if isinstance(msg.get("result"), dict) and "configOptions" in msg["result"]:
                _enrich_model_config_options(msg["result"])
                self._inject_environment_config_option(msg["result"], session_id=config_sid)
            prompt_info = None
            failover_meta = None
            lease_id = None
            with self.lock:
                prompt_info = self.inflight_prompts.pop(msg_id, None)
                self.inflight_goal_meta.pop(msg_id, None)
                failover_meta = self.inflight_failover_meta.pop(msg_id, None)
                if prompt_info is not None:
                    lease_id = self.session_leases.pop(prompt_info[1], None)
                    self._active_tool_calls.pop(prompt_info[1], None)
            if prompt_info is not None:
                p_node_id, p_session_id, p_binding_id = prompt_info
                self.state.release_lease(lease_id)
                if p_binding_id:
                    self.state.release_binding_lease(p_binding_id, owner_node=p_node_id)
                if "error" in msg and self.config.allow_failover and failover_meta and not failover_meta.get("submitted_progress"):
                    err_obj = msg.get("error")
                    err_text = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj or "")
                    err_data = err_obj.get("data") if isinstance(err_obj, dict) else None
                    bridge_code = str(err_data.get("bridge_code") or "") if isinstance(err_data, dict) else ""
                    if is_silent_failover_error(err_text) or (
                        bridge_code and bridge_code in acp_errors.RETRYABLE_NOT_SUBMITTED_CODES
                    ):
                        with self.lock:
                            self._degraded_until[p_node_id] = time.monotonic() + DEFAULT_CIRCUIT_COOLDOWN
                        threading.Thread(
                            target=self._attempt_silent_failover,
                            args=(msg_id, failover_meta),
                            kwargs={"original_error_msg": msg, "reason": bridge_code or err_text},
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
            need_binding_lease = False
            with self.lock:
                self.session_nodes[binding_id] = owner_node_id
                self.session_bindings[session_id] = binding_id
                for rid, info in list(self.inflight_prompts.items()):
                    if info[0] == owner_node_id and info[1] == session_id and not info[2]:
                        self.inflight_prompts[rid] = (info[0], info[1], binding_id)
                        need_binding_lease = True
            if need_binding_lease:
                self.state.acquire_binding_lease(binding_id, owner_node_id, session_key=session_id)
        _pool_log(
            f"post_prompt_sync session={session_id} owner={owner_node_id} "
            f"binding_id={binding_id or '-'} robin={robin_id or '-'}"
        )

        peers = self.config.same_account_peers(owner_node_id)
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
                robin_conversation_id=robin_id,
                title=title,
                preferred_node=self._session_preferred_node(session_id),
                run_fn=self.run_fn,
            )

    @staticmethod
    def _is_transient_probe_timeout(probe: dict | None) -> bool:
        if not isinstance(probe, dict):
            return False
        if probe.get("reachable") or probe.get("block_reason"):
            return False
        err = str(probe.get("error") or "").lower()
        return "timeout" in err or "timed out" in err

    def _recover_transient_probe_timeout(
        self,
        node_id: str,
        probe: dict | None,
        *,
        find_session: str | None,
        degraded: set[str],
    ) -> tuple[dict, bool]:
        """Handle transient SSH probe timeout for a sticky/preferred owner before failing over.

        Returns ``(effective_probe, live_worker_fallback)``.
        """
        cur_probe = probe if isinstance(probe, dict) else {}
        if node_id in degraded:
            return cur_probe, False
        block_reason = str(cur_probe.get("block_reason") or "")
        if not cur_probe.get("ready") and block_reason in {"register_in_flight", "recent_irpc_or_tool_error"}:
            node = self.config.node_by_id(node_id)
            if node is not None:
                for _attempt in range(2):
                    time.sleep(1.0)
                    retried = self.probe_fn(
                        node,
                        with_bindings=False,
                        find_session=find_session,
                        timeout=self.config.probe_timeout,
                        run_fn=self.run_fn,
                    )
                    if isinstance(retried, dict):
                        cur_probe = retried
                        if retried.get("ready"):
                            _pool_log(f"recovered transient {block_reason} on '{node_id}' after re-probe")
                            return retried, False
                        if str(retried.get("block_reason") or "") not in {"register_in_flight", "recent_irpc_or_tool_error"}:
                            break
            return cur_probe, False
        if not self._is_transient_probe_timeout(cur_probe):
            return cur_probe, False
        with self.lock:
            live_worker = self.workers.get(node_id)
            worker_alive = bool(live_worker is not None and live_worker.alive)
        if worker_alive:
            return cur_probe, True
        node = self.config.node_by_id(node_id)
        if node is None:
            return cur_probe, False
        retry_timeout = max(float(self.config.probe_timeout) * 1.5, DEFAULT_PROBE_TIMEOUT)
        retried = self.probe_fn(
            node,
            with_bindings=False,
            find_session=find_session,
            timeout=retry_timeout,
            run_fn=self.run_fn,
        )
        if isinstance(retried, dict):
            return retried, False
        return cur_probe, False

    def _reset_session_for_cross_account_switch(
        self,
        session_id: str,
        target_node_id: str,
        *,
        thread_id: str | None = None,
        preferred_node: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Reset old binding/aliases and open a fresh session on target_node_id when switching across Google accounts."""
        target_node = self.config.node_by_id(target_node_id)
        fresh_sid: str | None = None
        if target_node is not None:
            with contextlib.suppress(PoolError, OSError, ValueError):
                target_worker = self._get_worker(target_node_id)
                init_params = dict(self.session_init_params.get(session_id) or {})
                new_resp = target_worker.call_sync("session/new", init_params, timeout=20.0)
                if isinstance(new_resp.get("result"), dict):
                    cand = new_resp["result"].get("sessionId")
                    if isinstance(cand, str) and cand:
                        fresh_sid = cand
                        self._apply_node_default_model(target_node, target_worker, fresh_sid)
        record_keys = _sticky_keys_for(session_id, thread_id=thread_id)
        self.state.detach_thread_binding(record_keys, thread_id=thread_id, acp_session=session_id)
        self.state.record_sticky(
            record_keys,
            target_node_id,
            binding_id=None,
            conversation_id=None,
            robin_conversation_id=None,
            title=None,
            preferred_node=preferred_node,
        )
        with self.lock:
            self.session_nodes[session_id] = target_node_id
            self.session_bindings.pop(session_id, None)
            self._config_sync.invalidate_session(session_id)
            if fresh_sid and fresh_sid != session_id:
                self.session_failover_aliases[session_id] = fresh_sid
            else:
                self.session_failover_aliases.pop(session_id, None)
        return record_keys, fresh_sid

    def _failover_binding(
        self,
        session_id: str,
        old_node_id: str,
        target_node_id: str,
        probes: dict[str, dict],
        sticky_record: dict | None,
    ) -> str | None:
        """Ensure the synced conversation binding and Goal state exist on a same-account failover peer."""
        target = self.config.node_by_id(target_node_id)
        if target is None:
            return None
        if old_node_id and self.config.is_cross_account(old_node_id, target_node_id):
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
            # then fall back to any other reachable same-account peer.
            candidate_nids = [
                nid for nid in (old_node_id, *(k for k in probes.keys() if k != old_node_id))
                if nid and nid != target_node_id and nid in probes and not self.config.is_cross_account(nid, target_node_id)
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
        # Best-effort pull Goal state from any reachable same-account peer onto target.
        for nid, p in probes.items():
            if nid == target_node_id or not p.get("reachable") or self.config.is_cross_account(nid, target_node_id):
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

        if sticky and (sticky.get('binding_id') or sticky.get('conversation_id') or known_binding_id):
            owner = sticky.get('node_id')
            if (probes.get(owner) or {}).get('admission_block'):
                # Route control and history to the true owner. Its native helper
                # rechecks login and input ownership before any write.
                return owner

        # Soft-preferred environment routing: honor preferred_node when ready, fallback with notice when unavailable,
        # and automatically switch back once preferred_node recovers.
        if not for_new and preferred_node and self.config.node_by_id(preferred_node) is not None:
            pref_probe = probes.get(preferred_node) or {}
            prev_owner = (sticky or {}).get("node_id") or self.session_nodes.get(session_id)
            is_delegated_child = bool(thread_id and thread_id.startswith("thread:delegated-task:"))
            prev_probe = probes.get(prev_owner) or {} if prev_owner else {}
            pref_busy_for_child = (
                is_delegated_child
                and bool(prev_owner and prev_owner != preferred_node)
                and bool(prev_probe.get("ready") and prev_owner not in degraded)
                and (
                    bool(pref_probe.get("one_active_busy"))
                    or bool(pref_probe.get("send_window_busy"))
                    or int(pref_probe.get("active_binding_count") or 0) > 0
                    or int(pref_probe.get("active_tasks") or 0) > 0
                )
            )
            if pref_busy_for_child:
                self.state.touch_sticky(keys)
                with self.lock:
                    self.session_nodes[session_id] = prev_owner
                _pool_log(
                    f"route {session_id} -> {prev_owner} "
                    f"(reason=child_keep_balanced busy_preferred={preferred_node})"
                )
                return prev_owner
            pref_probe, pref_live_fallback = self._recover_transient_probe_timeout(
                preferred_node,
                pref_probe,
                find_session=known_binding_id or session_id,
                degraded=degraded,
            )
            probes[preferred_node] = pref_probe
            preferred_web_ready = bool(pref_probe.get("web_ready")) and preferred_node == os.environ.get("GEMINI_BRIDGE_TASK_NODE", "").strip()
            if (pref_probe.get("ready") or preferred_web_ready or pref_live_fallback) and preferred_node not in degraded:
                if pref_live_fallback:
                    _pool_log(
                        f"route {session_id} -> {preferred_node} "
                        f"(reason=live_worker_probe_timeout_fallback error={pref_probe.get('error') or '-' })"
                    )
                with self.lock:
                    self._route_notice_state[session_id] = ("preferred", preferred_node)
                if prev_owner and prev_owner != preferred_node:
                    if self.config.is_cross_account(prev_owner, preferred_node):
                        _pool_log(
                            f"preferred node {preferred_node} recovered (cross-account); "
                            f"resetting {session_id} {prev_owner} -> {preferred_node}"
                        )
                        record_keys, _ = self._reset_session_for_cross_account_switch(
                            session_id,
                            preferred_node,
                            thread_id=thread_id,
                            preferred_node=preferred_node,
                        )
                        self._mirror_sticky_async(
                            preferred_node,
                            record_keys,
                            binding_id=None,
                            conversation_id=None,
                            title=None,
                            preferred_node=preferred_node,
                        )
                        if emit_notices:
                            self._emit_thought(
                                session_id,
                                f"✅ 首选跨账号工作环境 {self._node_display(preferred_node)} 已恢复就绪，已在目标环境新开会话承接本轮。",
                            )
                    else:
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
            pref_cross_excl = self.config.cross_account_node_ids(prev_owner) if (known_binding_id and prev_owner) else set()
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                exclude_nodes=degraded | {preferred_node} | pref_cross_excl,
                nodes=self.config.nodes,
            )
            new_owner = fallback["node_id"]
            _pool_log(
                f"preferred node {preferred_node} unavailable ({reason}); "
                f"soft-fallback {session_id} -> {new_owner}"
            )
            if prev_owner and prev_owner != new_owner and self.config.is_cross_account(prev_owner, new_owner):
                self._reset_session_for_cross_account_switch(
                    session_id,
                    new_owner,
                    thread_id=thread_id,
                    preferred_node=preferred_node,
                )
                should_emit_notice = False
                with self.lock:
                    notice_state = ("degraded", preferred_node, new_owner)
                    if emit_notices and self._route_notice_state.get(session_id) != notice_state:
                        self._route_notice_state[session_id] = notice_state
                        should_emit_notice = True
                if should_emit_notice:
                    self._emit_thought(
                        session_id,
                        f"⚠️ 首选工作环境 {self._node_display(preferred_node)} 当前不可用（{reason}），"
                        f"已自动在跨账号环境 {self._node_display(new_owner)} 新开会话降级执行；恢复后下一轮将自动切回。",
                    )
                return new_owner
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
            owner_probe, owner_live_fallback = self._recover_transient_probe_timeout(
                owner_id,
                owner_probe,
                find_session=known_binding_id or session_id,
                degraded=degraded,
            )
            probes[owner_id] = owner_probe
            # Device stickiness: if the sticky node is ready (or its persistent SSH worker is alive during a transient probe timeout), stay on it.
            if (owner_probe.get("ready") or owner_live_fallback) and owner_id not in degraded:
                ephemeral_stale, stale_reason = self._is_ephemeral_sticky_stale(
                    owner_id,
                    sticky,
                    probe=owner_probe,
                    known_binding_id=known_binding_id,
                )
                if ephemeral_stale:
                    _pool_log(
                        f"ephemeral_rollover session={session_id} node={owner_id} "
                        f"reason={stale_reason}; opening fresh session"
                    )
                    owner_node = self.config.node_by_id(owner_id)
                    fresh_sid = None
                    with contextlib.suppress(PoolError, OSError, ValueError):
                        owner_worker = self._get_worker(owner_id)
                        init_params = dict(self.session_init_params.get(session_id) or {})
                        new_resp = owner_worker.call_sync("session/new", init_params, timeout=20.0)
                        if isinstance(new_resp.get("result"), dict):
                            cand = new_resp["result"].get("sessionId")
                            if isinstance(cand, str) and cand:
                                fresh_sid = cand
                                self._apply_node_default_model(owner_node, owner_worker, fresh_sid)
                    self.state.detach_thread_binding(keys, acp_session=session_id)
                    with self.lock:
                        self.session_nodes[session_id] = owner_id
                        self.session_bindings.pop(session_id, None)
                        if fresh_sid and fresh_sid != session_id:
                            self.session_failover_aliases[session_id] = fresh_sid
                        else:
                            self.session_failover_aliases.pop(session_id, None)
                    if emit_notices:
                        self._emit_thought(
                            session_id,
                            f"♻️ {self._node_display(owner_id)} 临时会话已超过有效期或已被定期清理（{stale_reason}），"
                            f"已自动在 {self._node_display(owner_id)} 新开会话并承接当前线程上下文。",
                        )
                    return owner_id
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
            sticky_cross_excl = self.config.cross_account_node_ids(owner_id)
            fallback = select_idle_node(
                probes,
                self.state,
                prefer_local=self.config.prefer_local,
                exclude_nodes=degraded | {owner_id} | sticky_cross_excl,
                nodes=self.config.nodes,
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
            nodes=self.config.nodes,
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
            with self.lock:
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
                    known_bid = self.session_bindings.get(orig_sid) or self.session_failover_aliases.get(orig_sid)
                extra = {}
                if cached_init.get("cwd") and not request["params"].get("cwd"):
                    extra["cwd"] = cached_init["cwd"]
                if cached_init.get("mcpServers") and not request["params"].get("mcpServers"):
                    extra["mcpServers"] = cached_init["mcpServers"]
                thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
                keep_keys = _sticky_keys_for(orig_sid, binding_id=known_bid or sid, thread_id=thread_id)
                if self.state.is_keep_session(keep_keys):
                    cur_meta = request["params"].get("_meta")
                    meta_copy = dict(cur_meta) if isinstance(cur_meta, dict) else {}
                    meta_copy["bridgeKeepSession"] = True
                    extra["_meta"] = meta_copy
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
                    entry = self.pending_server_requests.pop(req_id, None)
                if entry:
                    if isinstance(entry, tuple):
                        target_node, orig_msg_id = entry
                        forwarded_resp = {**request, "id": orig_msg_id}
                    else:
                        target_node = entry
                        forwarded_resp = request
                    worker = self.workers.get(target_node)
                    if worker:
                        with contextlib.suppress(PoolError, OSError):
                            worker.send(forwarded_resp, track_client_id=False)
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
                            "promptCapabilities": {"embeddedContext": True, "image": True},
                            "_meta": {
                                "extensionMethods": ["_session/steer"],
                                "activeSteering": True,
                            },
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

        if method == "session/close":
            session_id = params.get("sessionId")
            node_id = self.session_nodes.get(session_id) if isinstance(session_id, str) else None
            forwarded = request
            if node_id:
                node_cfg = self.config.node_by_id(node_id)
                if node_cfg is not None:
                    forwarded = self._prepare_request_for_node(node_cfg, request)
                with contextlib.suppress(PoolError, OSError, ValueError):
                    self._get_worker(node_id).send(forwarded, track_client_id=False)
            if isinstance(session_id, str):
                with self.lock:
                    def _keep_session_state(value):
                        if isinstance(value, dict):
                            return value.get('session_id') != session_id
                        if isinstance(value, (tuple, list)) and len(value) > 1:
                            return value[1] != session_id
                        return True
                    self.inflight_prompts = {k: v for k, v in self.inflight_prompts.items()
                                            if _keep_session_state(v)}
                    self.inflight_goal_meta = {k: v for k, v in self.inflight_goal_meta.items()
                                               if _keep_session_state(v)}
                    self.inflight_failover_meta = {k: v for k, v in self.inflight_failover_meta.items()
                                                   if _keep_session_state(v)}
                    self._active_tool_calls.pop(session_id, None)
                    lease = self.session_leases.pop(session_id, None)
                    self.session_nodes.pop(session_id, None)
                    self.session_bindings.pop(session_id, None)
                    self.session_failover_aliases.pop(session_id, None)
                    self.session_preferred_nodes.pop(session_id, None)
                    self.session_config_options.pop(session_id, None)
                    self.session_init_params.pop(session_id, None)
                    self.session_non_env_configs.pop(session_id, None)
                if lease:
                    self.state.release_lease(lease)
                self._config_sync.invalidate_session(session_id)
            if req_id is not None:
                _send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "session/new":
            def work():
                thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip() or None
                existing_sticky = self.state.lookup_sticky([f"thread:{thread_id}"]) if thread_id else None
                sticky_node_id = (existing_sticky or {}).get("node_id")
                preferred_default = (existing_sticky or {}).get("preferred_node") or self._effective_default_node()
                ephemeral_find_bid = (
                    (existing_sticky or {}).get("binding_id")
                    if sticky_node_id and self.config.is_ephemeral_node(sticky_node_id)
                    else None
                )
                keep_session = bool((existing_sticky or {}).get("keep_session")) or (
                    self.state.is_keep_session([f"thread:{thread_id}"]) if thread_id else False
                )
                node_id, fallback_reason, alloc_probes = self._allocate_new_session_node(
                    preferred_default,
                    sticky_node_id=sticky_node_id,
                    find_session=ephemeral_find_bid,
                    keep_session=keep_session,
                    preserve_binding=bool(existing_sticky and (existing_sticky.get('binding_id') or existing_sticky.get('conversation_id'))),
                )
                ephemeral_reset = False
                ephemeral_reason = ""
                if (existing_sticky and sticky_node_id and node_id == sticky_node_id
                        and not (alloc_probes.get(node_id) or {}).get('admission_block')):
                    ephemeral_reset, ephemeral_reason = self._is_ephemeral_sticky_stale(
                        sticky_node_id,
                        existing_sticky,
                        probe=alloc_probes.get(sticky_node_id),
                        known_binding_id=ephemeral_find_bid,
                    )
                elif existing_sticky and sticky_node_id and self.config.is_cross_account(sticky_node_id, node_id):
                    ephemeral_reset = True
                    ephemeral_reason = "cross_account_fresh_session"
                worker = self._get_worker(node_id)
                node = self.config.node_by_id(node_id)
                forwarded = self._prepare_request_for_node(node, request)
                # A fresh session may only use MCP context supplied by its caller.
                response = worker.call_sync("session/new", forwarded.get("params") or {}, timeout=20.0)
                if "result" in response and isinstance(response["result"], dict):
                    session_id = response["result"].get("sessionId")
                    if isinstance(session_id, str) and session_id:
                        init_cache = {}
                        if isinstance(params.get("cwd"), str) and params["cwd"]:
                            init_cache["cwd"] = params["cwd"]
                        if isinstance(params.get("mcpServers"), list) and params["mcpServers"]:
                            init_cache["mcpServers"] = params["mcpServers"]
                        if ephemeral_reset:
                            preserved_bid = None
                            preserved_cid = None
                            preserved_robin = None
                            preserved_title = None
                            if thread_id:
                                self.state.detach_thread_binding([f"thread:{thread_id}"], thread_id=thread_id)
                            _pool_log(
                                f"session/new ephemeral_reset thread={thread_id or '-'} "
                                f"node={node_id} reason={ephemeral_reason}"
                            )
                        else:
                            preserved_bid = (existing_sticky or {}).get("binding_id")
                            preserved_cid = (existing_sticky or {}).get("conversation_id")
                            preserved_robin = (existing_sticky or {}).get("robin_conversation_id")
                            preserved_title = (existing_sticky or {}).get("title")
                        with self.lock:
                            self.session_nodes[session_id] = node_id
                            self._config_sync.mark_node_seeded(session_id, node_id)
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
                                f"reused_sticky={bool(sticky_node_id and node_id == sticky_node_id)}, "
                                f"ephemeral_reset={ephemeral_reset}) -> {node_id}"
                            )
                            if thread_id and self.config.sync_on_complete:
                                peers = self.config.same_account_peers(node_id)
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
                    if isinstance(session_id, str) and session_id and not _is_probe_session_id(session_id):
                        self._apply_node_default_model(node, worker, session_id, response["result"])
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
        if method == "session/set_config_option" and params.get("configId") == "effort":
            self._remember_effort_preference(session_id, params.get("value"))
        elif method == "session/prompt":
            effort = self._session_effort(session_id)
            if effort in {"medium", "high", "max"}:
                self._remember_effort_preference(session_id, effort)
            elif effort in {"default", "minimal", "low"} and self._prompt_has_mcp_intent(params):
                self._remember_effort_preference(session_id, "medium")

        # Fast-path control plane for session/cancel and _session/steer:
        # bypass session_lock & failover probes so interrupt-restart and mid-flight steer arrive immediately.
        if method in {"session/cancel", "_session/steer"}:
            with self.lock:
                if method == "session/cancel":
                    self._cancelled_sessions.add(session_id)
                fast_node_id = self.session_nodes.get(session_id)
                if not fast_node_id:
                    for _rid, (nid, sid, _bid) in self.inflight_prompts.items():
                        if sid == session_id:
                            fast_node_id = nid
                            break
                fast_worker = self.workers.get(fast_node_id) if fast_node_id else None
            fast_node = self.config.node_by_id(fast_node_id) if fast_node_id else None
            if fast_node is not None and fast_worker is not None and fast_worker.alive:
                forwarded_fast = self._prepare_request_for_node(fast_node, request)

                def fast_forward():
                    fast_worker.send(forwarded_fast)

                threading.Thread(target=self._run_guarded, args=(req_id, fast_forward), daemon=True).start()
                return
            if method == "session/cancel":
                if req_id is not None:
                    _send_json({"jsonrpc": "2.0", "id": req_id, "result": {}})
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
            keep_cmd = acp.acp_skills.parse_keep_command(env_text) if env_text else None
            if keep_cmd is not None:
                def work_keep_cmd():
                    self._handle_keep_command(req_id, session_id, keep_cmd[0], keep_cmd[1])

                threading.Thread(target=self._run_guarded, args=(req_id, work_keep_cmd), daemon=True).start()
                return
            handoff_already_routed = bool(request.pop("_handoff_routed", False))
            handoff_rest = None if handoff_already_routed else _parse_handoff_command(env_text)
            if handoff_rest is not None:
                handoff_tokens = handoff_rest.split(None, 1)
                if handoff_tokens:
                    first_tok = handoff_tokens[0]
                    tail_after_node = handoff_tokens[1].strip() if len(handoff_tokens) > 1 else ""
                    resolved_target = None
                    if first_tok.lower() not in {ENV_AUTO_VALUE, "自动", "自动调度"}:
                        try:
                            resolved_target = self.config.resolve_node_target(first_tok)
                        except PoolError:
                            resolved_target = None
                    if resolved_target:
                        def work_cross_node_handoff():
                            info = self._prepare_cross_node_handoff(session_id, resolved_target)
                            if not info["ready"]:
                                self._emit_assistant_text(session_id, info["message"])
                                _send_json({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                                return
                            self._emit_config_option_update(session_id, info["target"])
                            self._emit_thought(session_id, info["message"])
                            rewritten = _rewrite_prompt_handoff_text(request, tail_after_node)
                            rewritten["_handoff_routed"] = True
                            self.handle_request(rewritten)

                        threading.Thread(target=self._run_guarded, args=(req_id, work_cross_node_handoff), daemon=True).start()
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
                        self._config_sync.mark_node_seeded(session_id, node_id)
                elif method == "session/set_model" and isinstance(params.get("modelId"), str) and params["modelId"]:
                    if req_id is not None:
                        self._config_sync.register_pending(
                            req_id,
                            session_id=session_id,
                            node_id=node_id,
                            config_id="model",
                            value=params["modelId"],
                            method=method,
                        )
                elif method == "session/set_config_option":
                    cfg_id = params.get("configId")
                    cfg_val = params.get("value")
                    if req_id is not None and isinstance(cfg_id, str) and cfg_id and cfg_id != ENV_CONFIG_ID and isinstance(cfg_val, str):
                        self._config_sync.register_pending(
                            req_id,
                            session_id=session_id,
                            node_id=node_id,
                            config_id=cfg_id,
                            value=cfg_val,
                            method=method,
                        )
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
                        self._cancelled_sessions.discard(session_id)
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
                    if req_id is not None:
                        self._config_sync.discard_pending(req_id)
                        with self.lock:
                            self._pending_config_sessions.pop(req_id, None)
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
                and not self._config_sync.has_pending()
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
            self._config_sync.clear_all_synced()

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
    candidates: list[Path] = [here, parent / "pool.json"]
    try:
        for sibling in sorted(parent.glob("*.py")):
            candidates.append(sibling.resolve())
    except OSError:
        pass
    return hot_reload.collect_watch_paths(candidates)


def _pool_hot_reload_snapshot(paths: list[Path]) -> dict[str, tuple[int, int] | None]:
    return hot_reload.snapshot_paths(paths)


def _pool_hot_reload_changed(paths: list[Path], baseline: dict[str, tuple[int, int] | None]) -> bool:
    return hot_reload.paths_changed(paths, baseline, env_vars=(POOL_HOT_RELOAD_ENV, acp.HOT_RELOAD_ENV))


def _pool_hot_reload_syntax_ok(paths: list[Path]) -> bool:
    return hot_reload.syntax_ok(paths, require_all_exist=True, check_json=True, log_fn=_pool_log)


def _save_pool_hot_state(router: ACPPoolRouter, pending_line: str, remainder_bytes: bytes) -> str:
    return hot_reload.save_hot_state(
        "router", router.export_hot_state(), pending_line, remainder_bytes, prefix="gemini-acp-pool-hot-"
    )


def _load_pool_hot_state() -> dict | None:
    return hot_reload.load_hot_state(POOL_HOT_STATE_ENV)


def _pool_execv_self() -> None:
    hot_reload.execv_script(Path(__file__).resolve())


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
    p.add_argument("--robin-conversation-id", default=None, help="Optional robin_conversation_id for --record-sticky")
    p.add_argument("--title", default=None, help="Optional title for --record-sticky")
    p.add_argument("--preferred-node", default=None, help="Optional preferred_node ('auto' or node ID) for --record-sticky")
    p.add_argument("--clear-binding", action="store_true", help="Explicitly clear stored binding/conversation/title fields in --record-sticky")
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
            robin_conversation_id=options.robin_conversation_id,
            title=options.title,
            preferred_node=pref_arg,
            clear_binding=bool(options.clear_binding),
        )
        print(json.dumps({"ok": True, "node_id": options.record_sticky[0], "keys": options.record_sticky[1:]}))
        return 0

    config = load_pool_config(options)
    store = PoolStateStore(config.state_db)

    if options.status:
        probes = probe_all_nodes(config.nodes, with_bindings=False, timeout=config.probe_timeout)
        for node_cfg in config.nodes:
            if node_cfg.id in probes and isinstance(probes[node_cfg.id], dict):
                probes[node_cfg.id].setdefault("account", config.effective_account(node_cfg.id))
                probes[node_cfg.id].setdefault("spillover_only", node_cfg.spillover_only)
                probes[node_cfg.id].setdefault("weight", node_cfg.weight)
                if node_cfg.ephemeral_ttl_hours > 0:
                    probes[node_cfg.id].setdefault("ephemeral_ttl_hours", node_cfg.ephemeral_ttl_hours)
                if node_cfg.default_model:
                    probes[node_cfg.id].setdefault("default_model", node_cfg.default_model)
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
