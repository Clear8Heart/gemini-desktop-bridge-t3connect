"""M1b · Pool SSH/local transport, parallel node health probes, node selection, sync, and PoolWorker.

Extracted from acp_pool.py (depends strictly downward on pool_state, remote_acp, acp).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import acp
import remote_acp
import pool_state
from pool_state import (
    DEFAULT_PROBE_TIMEOUT,
    ENV_AUTO_VALUE,
    NodeConfig,
    PoolConfig,
    PoolError,
    PoolStateStore,
    STDOUT_LOCK,
    _UNSET,
    _pool_log,
)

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


def _node_extra_env(node: NodeConfig) -> dict[str, str]:
    env = dict(node.extra_env)
    if node.id == "lamac":
        env.setdefault("DESKTOP_ACP_EGO_BROWSER", "1")
    return env


def _acp_cli_command(node: NodeConfig, cli_args: list[str], *, connect_timeout: int = 5) -> list[str]:
    if node.is_local:
        return [remote_acp.local_interpreter(node.remote_python), "-B", node.local_acp_path(), *cli_args]
    parts = ["/usr/bin/env"]
    parts.extend(
        remote_acp.shlex.quote(f"{key}={value}")
        for key, value in _node_extra_env(node).items()
    )
    parts.extend(["PYTHONUNBUFFERED=1", remote_acp.remote_interpreter(node.remote_python), "-B",
                  remote_acp.shell_path(node.remote_acp),
                  *(remote_acp.shlex.quote(arg) for arg in cli_args)])
    return _ssh_exec_args(node, " ".join(parts), connect_timeout=connect_timeout)


def _acp_worker_command(node: NodeConfig) -> list[str]:
    if node.is_local:
        return [remote_acp.local_interpreter(node.remote_python), "-B", node.local_acp_path()]
    host_spec = ",".join(node.hosts)
    opts = argparse.Namespace(
        host=host_spec,
        remote_acp=node.remote_acp,
        remote_python=node.remote_python,
        ssh=node.ssh,
        port=node.port,
        identity=node.identity,
        extra_env=_node_extra_env(node),
    )
    opts.host = remote_acp.choose_host(opts, host_spec)
    return remote_acp.ssh_arguments(opts)


def _format_transport_error(error: BaseException, *, node: NodeConfig | None = None) -> str:
    """Format subprocess/SSH transport exceptions concisely without leaking raw SSH command arrays."""
    if isinstance(error, subprocess.TimeoutExpired):
        kind = "local_probe_timeout" if (node is not None and node.is_local) else "ssh_probe_timeout"
        t_val = error.timeout
        if isinstance(t_val, (int, float)):
            return f"{kind} ({t_val:g}s)"
        return kind
    if isinstance(error, subprocess.CalledProcessError):
        detail = (str(error.stderr or "") or str(error.output or "")).strip()
        return (detail or f"exit={error.returncode}")[:240]
    text = str(error).strip()
    if text.startswith("Command '") and "timed out after" in text:
        tail = text.split("timed out after", 1)[1].strip()
        kind = "local_probe_timeout" if (node is not None and node.is_local) else "ssh_probe_timeout"
        return f"{kind} ({tail})"[:240]
    return text[:240]


def probe_node(
    node: NodeConfig,
    *,
    with_bindings: bool = False,
    find_session: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    retries: int = 1,
    run_fn=subprocess.run,
) -> dict:
    """Query a node's fast non-intrusive --node-status JSON (with 1 retry on transient remote SSH timeout)."""
    cli = ["--node-status"]
    if with_bindings:
        cli.append("--with-bindings")
    if find_session:
        cli.extend(["--find-session", find_session])
    max_attempts = (1 + max(0, int(retries))) if not node.is_local else 1
    started = time.monotonic()
    last_error: BaseException | None = None
    for attempt in range(max_attempts):
        attempt_timeout = float(timeout) if attempt == 0 else max(float(timeout) * 1.5, DEFAULT_PROBE_TIMEOUT)
        conn_timeout = min(max(3, int(attempt_timeout)), 6)
        cmd = _acp_cli_command(node, cli, connect_timeout=conn_timeout)
        try:
            done = run_fn(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=attempt_timeout,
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
        except subprocess.TimeoutExpired as error:
            last_error = error
            if attempt + 1 < max_attempts:
                continue
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            last_error = error
            break
    return {
        "node_id": node.id,
        "is_local": node.is_local,
        "reachable": False,
        "ready": False,
        "idle": False,
        "load_score": None,
        "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
        "error": _format_transport_error(last_error, node=node) if last_error is not None else "probe_failed",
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
                    "error": _format_transport_error(error),
                }
    return results


def select_idle_node(
    probes: dict[str, dict],
    state_store: PoolStateStore,
    *,
    prefer_local: bool = False,
    prefer_native: bool = False,
    exclude_nodes: set[str] | tuple[str, ...] = (),
    nodes: list[NodeConfig] | None = None,
) -> dict:
    """Pick the best ready node for an unbound new session using exact 4D concurrency invariants.

    Strict lexicographic order (only across `ready == True` nodes — never falls back to unready nodes):
      1. `one_active_busy == False` and no inflight new-session lease (free `one_active` slot)
      2. `send_window_busy == False` and `high_priority_depth == 0` (free submission critical section)
      3. `runtime_kind == "native"` preferred over `"maclator"` (4s vs 20s captureWait)
      4. `ui_busy == False`
      5. Lowest weighted load `(active_bindings + lease_count) / weight` (higher-weight spillover nodes absorb bursts)
      6. Primary nodes preferred over `spillover_only` nodes when both are completely idle
      7. Lowest `active_binding_count` (or fallback from `active_tasks`/`load_score`)
      8. Lowest inflight allocation lease count
      9. LRU (`last_assigned_at`) to spread concurrent sessions evenly
     10. Optional `prefer_local`, then latency & node_id
    """
    excluded = set(exclude_nodes)
    leases = state_store.active_lease_counts()
    last_assigned = state_store.last_assigned_map()
    node_map = {n.id: n for n in (nodes or [])}

    ready_candidates = [
        probe for node_id, probe in probes.items()
        if node_id not in excluded
        and probe.get("ready")
        and int(probe.get("ax_consecutive_timeouts") or 0) < 3
    ]
    if ready_candidates:
        def sort_key(p: dict):
            nid = p["node_id"]
            node_cfg = node_map.get(nid)
            weight = max(1, int(getattr(node_cfg, "weight", 1) or 1))
            is_spillover = bool(getattr(node_cfg, "spillover_only", False))
            lease_count = leases.get(nid, 0)
            one_active_busy = bool(p.get("one_active_busy"))
            one_active_rank = 1 if (one_active_busy or lease_count > 0) else 0
            send_busy = bool(p.get("send_window_busy")) or int(p.get("high_priority_depth") or 0) > 0
            send_rank = 1 if send_busy else 0
            mem_free_pct = p.get("mem_free_pct")
            mem_pressure_high = bool(p.get("mem_pressure_high")) or (
                mem_free_pct is not None and int(mem_free_pct) < 20
            )
            mem_rank = 1 if mem_pressure_high else 0
            cpu_load_per_core = p.get("cpu_load_per_core")
            try:
                max_cpu_load = float(os.environ.get("GEMINI_BRIDGE_CPU_LOAD_PER_CORE_MAX", "1.5") or 1.5)
            except (TypeError, ValueError):
                max_cpu_load = 1.5
            cpu_pressure_high = bool(p.get("cpu_pressure_high")) or (
                cpu_load_per_core is not None and float(cpu_load_per_core) >= max_cpu_load
            )
            cpu_rank = 1 if cpu_pressure_high else 0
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
            weighted_load = round((active_bindings + lease_count) / weight, 4)
            spillover_idle_rank = 1 if (is_spillover and active_bindings == 0 and lease_count == 0) else 0
            lru = last_assigned.get(nid, 0.0)
            local_rank = 0 if (prefer_local and p.get("is_local")) else 1
            latency = float(p.get("latency_ms") or 0.0)
            maclator_cap_rank = 1 if (runtime_kind == "maclator" and (active_bindings + lease_count) >= 1) else 0
            if prefer_native:
                return (
                    mem_rank,
                    cpu_rank,
                    maclator_cap_rank,
                    runtime_rank,
                    one_active_rank,
                    send_rank,
                    ui_rank,
                    weighted_load,
                    spillover_idle_rank,
                    active_bindings,
                    lease_count,
                    lru,
                    local_rank,
                    latency,
                    nid,
                )
            return (
                mem_rank,
                cpu_rank,
                maclator_cap_rank,
                one_active_rank,
                send_rank,
                runtime_rank,
                ui_rank,
                weighted_load,
                spillover_idle_rank,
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
    robin_conversation_id: str | None = None,
    title: str | None = None,
    preferred_node=_UNSET,
    clear_binding: bool = False,
    timeout: float = 5.0,
    run_fn=subprocess.run,
) -> None:
    """Best-effort sync of a sticky route to a remote peer's pool-state.sqlite3."""
    if peer.is_local or not keys:
        return
    pool_script = str(Path(peer.remote_acp).with_name("acp_pool.py"))
    cli = ["--record-sticky", owner_node_id]
    if clear_binding:
        cli.append("--clear-binding")
    if binding_id:
        cli.extend(["--binding-id", binding_id])
    if conversation_id:
        cli.extend(["--conversation-id", conversation_id])
    if robin_conversation_id:
        cli.extend(["--robin-conversation-id", robin_conversation_id])
    if title:
        cli.extend(["--title", title])
    if preferred_node is not _UNSET:
        cli.extend(["--preferred-node", preferred_node or ENV_AUTO_VALUE])
    cli.extend(keys)
    parts = [
        "/usr/bin/env",
        "PYTHONUNBUFFERED=1",
        remote_acp.remote_interpreter(peer.remote_python), "-B",
        remote_acp.shell_path(pool_script),
        *(remote_acp.shlex.quote(arg) for arg in cli),
    ]
    cmd = _ssh_exec_args(peer, " ".join(parts), connect_timeout=max(2, int(timeout)))
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run_fn(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def sync_all_nodes(config: PoolConfig, *, run_fn=subprocess.run) -> dict:
    """Two-way same-account binding synchronization across reachable nodes in the primary account domain."""
    merged: dict[str, dict] = {}
    node_errors: dict[str, str] = {}
    reachable_nodes: list[NodeConfig] = []
    primary_account = (config.account or "default").strip()
    sync_nodes = [node for node in config.nodes if config.effective_account(node.id) == primary_account]
    skipped_cross_account = sorted(
        node.id for node in config.nodes if config.effective_account(node.id) != primary_account
    )

    def _run_per_node(nodes: list[NodeConfig], fn) -> dict[str, tuple[object, Exception | None]]:
        if not nodes:
            return {}
        if len(nodes) == 1:
            n = nodes[0]
            try:
                return {n.id: (fn(n), None)}
            except Exception as err:  # noqa: BLE001
                return {n.id: (None, err)}
        out: dict[str, tuple[object, Exception | None]] = {}
        with ThreadPoolExecutor(max_workers=len(nodes)) as executor:
            futures = {executor.submit(fn, n): n.id for n in nodes}
            for fut in as_completed(futures):
                nid = futures[fut]
                try:
                    out[nid] = (fut.result(), None)
                except Exception as err:  # noqa: BLE001
                    out[nid] = (None, err)
        return out

    exported_bindings = _run_per_node(sync_nodes, lambda n: export_node_bindings(n, run_fn=run_fn))
    for node in sync_nodes:
        items, error = exported_bindings.get(node.id, (None, None))
        if error is not None:
            if isinstance(error, (PoolError, OSError, ValueError, subprocess.SubprocessError)):
                node_errors[node.id] = _format_transport_error(error, node=node)[:200]
                continue
            raise error
        reachable_nodes.append(node)
        for item in (items or []):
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

    all_bindings = list(merged.values())
    results: dict[str, dict] = {}
    imported_bindings = _run_per_node(
        reachable_nodes, lambda n: import_node_bindings(n, all_bindings, run_fn=run_fn)
    )
    for node in reachable_nodes:
        res, error = imported_bindings.get(node.id, (None, None))
        if error is not None:
            if isinstance(error, (PoolError, OSError, ValueError, subprocess.SubprocessError)):
                node_errors[node.id] = str(error)[:200]
                continue
            raise error
        results[node.id] = res

    # Best-effort two-way sync of Goal records across all reachable nodes.
    merged_goals: dict[str, dict] = {}
    exported_goals = _run_per_node(reachable_nodes, lambda n: export_node_goals(n, run_fn=run_fn))
    for node in reachable_nodes:
        goals, error = exported_goals.get(node.id, (None, None))
        if error is not None:
            if isinstance(error, (PoolError, OSError, ValueError, subprocess.SubprocessError)):
                continue
            raise error
        for goal in (goals or []):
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
        imported_goals = _run_per_node(
            reachable_nodes, lambda n: import_node_goals(n, all_goals, run_fn=run_fn)
        )
        for node in reachable_nodes:
            res, error = imported_goals.get(node.id, (None, None))
            if error is not None:
                if isinstance(error, (PoolError, OSError, ValueError, subprocess.SubprocessError)):
                    continue
                raise error
            synced_goals[node.id] = res

    return {
        "total_bindings": len(all_bindings),
        "synced_nodes": results,
        "total_goals": len(all_goals),
        "synced_goals": synced_goals,
        "skipped_cross_account_nodes": skipped_cross_account,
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
        self._write_lock = threading.Lock()
        self.proc = None
        self.alive = False
        self.initialized = False
        self._initializing = False
        self._init_done = threading.Event()
        self._init_id: str | None = None
        self._init_error: str | None = None
        self._pending_client_ids: set = set()
        self._pending_internal: dict[str, tuple[threading.Event, list]] = {}

    def ensure_started(self, init_request: dict | None) -> None:
        is_initiator = False
        wait_for_init = False
        init_payload: dict | None = None
        init_stdin = None
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                if self.initialized or init_request is None:
                    return
                if self._initializing:
                    wait_for_init = True
                else:
                    is_initiator = True
                    wait_for_init = True
                    self._initializing = True
                    self._init_done.clear()
                    self._init_error = None
                    internal_id = "pool-init-" + uuid.uuid4().hex
                    self._init_id = internal_id
                    init_payload = {**init_request, "id": internal_id}
                    init_stdin = self._get_writable_stdin_locked()
            else:
                cmd = _acp_worker_command(self.node)
                env = os.environ.copy()
                env.update(_node_extra_env(self.node))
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
                self._initializing = init_request is not None
                self._init_done.clear()
                self._init_error = None
                self._init_id = None
                threading.Thread(target=self._stdout_loop, args=(proc,), daemon=True).start()
                threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True).start()
                if init_request is not None:
                    is_initiator = True
                    wait_for_init = True
                    internal_id = "pool-init-" + uuid.uuid4().hex
                    self._init_id = internal_id
                    init_payload = {**init_request, "id": internal_id}
                    init_stdin = self._get_writable_stdin_locked()
        if is_initiator and init_payload is not None:
            try:
                self._write_stdin(init_stdin, init_payload)
            except Exception as err:
                with self.lock:
                    self._initializing = False
                    self._init_id = None
                    self._init_error = str(err)
                    self._init_done.set()
                self.terminate()
                raise
        if wait_for_init:
            if not self._init_done.wait(timeout=15.0):
                if is_initiator:
                    with self.lock:
                        self._initializing = False
                        self._init_id = None
                        self._init_error = "timeout"
                        self._init_done.set()
                    self.terminate()
                raise PoolError(f"Timed out initializing Gemini Bridge node '{self.node.id}'.")
            with self.lock:
                init_error = self._init_error
                initialized = self.initialized
            if init_error:
                if is_initiator:
                    self.terminate()
                raise PoolError(f"Node '{self.node.id}' initialize failed: {init_error}")
            if not initialized:
                raise PoolError(f"Node '{self.node.id}' failed to complete initialize.")

    def _get_writable_stdin_locked(self):
        if self.proc is None or self.proc.stdin is None or self.proc.poll() is not None:
            raise PoolError(f"Worker for node '{self.node.id}' is not running.")
        return self.proc.stdin

    def _write_stdin(self, stdin, payload: dict) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            remote_acp.write_line(stdin, encoded)

    def _write_locked(self, payload: dict) -> None:
        stdin = self._get_writable_stdin_locked()
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            remote_acp.write_line(stdin, encoded)

    def send(self, payload: dict, *, track_client_id: bool = True) -> None:
        tracked_id = None
        with self.lock:
            stdin = self._get_writable_stdin_locked()
            if track_client_id and "id" in payload and "method" in payload:
                tracked_id = payload["id"]
                self._pending_client_ids.add(tracked_id)
        try:
            self._write_stdin(stdin, payload)
        except Exception:
            if tracked_id is not None:
                with self.lock:
                    self._pending_client_ids.discard(tracked_id)
            raise

    def call_sync(self, method: str, params: dict, *, timeout: float = 30.0) -> dict:
        internal_id = "pool-call-" + uuid.uuid4().hex
        event = threading.Event()
        box: list = []
        with self.lock:
            stdin = self._get_writable_stdin_locked()
            self._pending_internal[internal_id] = (event, box)
        try:
            self._write_stdin(stdin, {"jsonrpc": "2.0", "id": internal_id, "method": method, "params": params})
        except Exception:
            with self.lock:
                self._pending_internal.pop(internal_id, None)
            raise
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
                        self._initializing = False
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
                if self.proc is not proc:
                    return
                self.alive = False
                self._initializing = False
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
            self._initializing = False
        if proc is not None:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=1)
            for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if stream is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stream.close()
