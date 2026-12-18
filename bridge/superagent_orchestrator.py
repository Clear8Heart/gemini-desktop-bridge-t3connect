"""SuperAgent Phase 2 Orchestrator: DAG wave scheduler, heterogeneous dispatch,
worktree/merge-queue integration, SQLite run ledger, and independent Checker gate.

Decoupled stdlib-only Python 3.9+ module built on top of:
- ``bridge/superagent_contract.py`` (TaskSpec, ResultEnvelope, resolve_route)
- ``bridge/superagent_worktree.py`` (WorktreePool, MergeQueue, ScopeConflictError)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request

from superagent_contract import (
    ContractError,
    ResultEnvelope,
    RouteProfile,
    TaskSpec,
    parse_result_envelope,
    resolve_route,
)
from superagent_memguard import (
    DEFAULT_SUBAGENT_MEMORY_MB,
    ensure_low_memory_prompt,
    normalize_memory_limit_mb,
)
from superagent_worktree import (
    MergeItemResult,
    MergeQueue,
    ScopeConflictError,
    WorktreeLease,
    WorktreePool,
)


class OrchestrationError(RuntimeError):
    """Raised when an orchestration plan is invalid (cycle, missing dependency, etc.)."""


@dataclass(frozen=True)
class TaskNode:
    """A single node in a SuperAgent orchestration DAG."""

    spec: TaskSpec
    depends_on: tuple[str, ...] = ()
    max_retries: int = 1


@dataclass(frozen=True)
class TaskRunRecord:
    """Final execution record for a single TaskNode."""

    task_id: str
    status: str  # "completed" | "failed" | "blocked" | "rejected"
    attempts: int
    provider: str
    model: str
    mode: str
    duration_sec: float
    envelope: ResultEnvelope | None = None
    merged_commit: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "attempts": self.attempts,
            "provider": self.provider,
            "model": self.model,
            "mode": self.mode,
            "duration_sec": round(self.duration_sec, 3),
            "merged_commit": self.merged_commit,
            "error": self.error,
            "envelope": self.envelope.to_dict() if self.envelope else None,
        }


@dataclass(frozen=True)
class OrchestrationResult:
    """Aggregate result of an end-to-end SuperAgent orchestration run."""

    run_id: str
    status: str  # "completed" | "failed" | "rejected"
    caller_thread_id: str
    waves_executed: int
    final_head: str
    tasks: Mapping[str, TaskRunRecord]
    checker: TaskRunRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "caller_thread_id": self.caller_thread_id,
            "waves_executed": self.waves_executed,
            "final_head": self.final_head,
            "tasks": {tid: rec.to_dict() for tid, rec in self.tasks.items()},
            "checker": self.checker.to_dict() if self.checker else None,
        }


class OrchestrationLedger:
    """SQLite audit ledger recording SuperAgent runs, task attempts, and checker verdicts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS superagent_runs (
                    run_id TEXT PRIMARY KEY,
                    caller_thread_id TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    waves_executed INTEGER NOT NULL DEFAULT 0,
                    final_head TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS superagent_tasks (
                    run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    duration_sec REAL NOT NULL,
                    merged_commit TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    envelope_json TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, task_id)
                );
                """
            )

    def start_run(self, run_id: str, caller_thread_id: str, repo_path: str) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO superagent_runs
                    (run_id, caller_thread_id, repo_path, status, waves_executed, final_head, started_at, finished_at)
                VALUES (?, ?, ?, 'running', 0, '', ?, NULL)
                """,
                (run_id, caller_thread_id, repo_path, time.time()),
            )

    def record_task(self, run_id: str, rec: TaskRunRecord) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO superagent_tasks
                    (run_id, task_id, status, attempts, provider, model, mode, duration_sec, merged_commit, error, envelope_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    rec.task_id,
                    rec.status,
                    rec.attempts,
                    rec.provider,
                    rec.model,
                    rec.mode,
                    rec.duration_sec,
                    rec.merged_commit,
                    rec.error,
                    json.dumps(rec.envelope.to_dict(), ensure_ascii=False) if rec.envelope else "",
                    time.time(),
                ),
            )

    def finish_run(self, run_id: str, status: str, waves_executed: int, final_head: str) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE superagent_runs
                SET status = ?, waves_executed = ?, final_head = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (status, waves_executed, final_head, time.time(), run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM superagent_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            tasks = conn.execute(
                "SELECT * FROM superagent_tasks WHERE run_id = ? ORDER BY task_id",
                (run_id,),
            ).fetchall()
            out = dict(row)
            out["tasks"] = [dict(t) for t in tasks]
            return out


def validate_dag(nodes: Sequence[TaskNode]) -> dict[str, TaskNode]:
    """Validate uniqueness, TaskSpecs, missing dependencies, and acyclicity."""
    if not nodes:
        raise OrchestrationError("Orchestration plan must contain at least one TaskNode")
    by_id: dict[str, TaskNode] = {}
    for node in nodes:
        node.spec.validate()
        tid = node.spec.task_id
        if tid in by_id:
            raise OrchestrationError(f"Duplicate task_id in plan: {tid!r}")
        by_id[tid] = node

    for tid, node in by_id.items():
        for dep in node.depends_on:
            if dep == tid:
                raise OrchestrationError(f"Task {tid!r} cannot depend on itself")
            if dep not in by_id:
                raise OrchestrationError(f"Task {tid!r} depends on unknown task {dep!r}")

    # Kahn's algorithm cycle detection
    in_degree = {tid: len(node.depends_on) for tid, node in by_id.items()}
    children: dict[str, list[str]] = {tid: [] for tid in by_id}
    for tid, node in by_id.items():
        for dep in node.depends_on:
            children[dep].append(tid)

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in children[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if visited != len(by_id):
        raise OrchestrationError("Cycle detected in SuperAgent task DAG")
    return by_id


class T3McpDispatcher:
    """Live dispatcher that invokes T3 Code MCP ``delegate_task`` pinned to ``caller_thread_id``."""

    def __init__(self, state_path: str | Path | None = None, timeout_sec: int = 600) -> None:
        if state_path is None:
            state_path = (
                Path.home()
                / "Library"
                / "Application Support"
                / "Gemini Desktop Bridge"
                / "t3-acp-mcp.json"
            )
        self.state_path = Path(state_path)
        self.timeout_sec = timeout_sec

    def _load_caller_token(self, caller_thread_id: str) -> tuple[str, str]:
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        sessions = list(data.get("sessions") or [])
        if data.get("endpoint") and data.get("authorization"):
            sessions.append(data)
        for item in sessions:
            if str(item.get("thread_id") or "").strip() == caller_thread_id:
                return str(item["endpoint"]), str(item["authorization"])
        raise OrchestrationError(
            f"No live T3 MCP session token found for caller_thread_id={caller_thread_id!r} in {self.state_path}"
        )

    def __call__(self, spec: TaskSpec, prompt: str) -> str:
        endpoint, authorization = self._load_caller_token(spec.caller_thread_id)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": authorization,
        }

        # 1. Initialize MCP session
        init_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "superagent-orchestrator", "version": "1.0.0"},
                },
            }
        ).encode("utf-8")
        req = urllib.request.Request(endpoint, data=init_body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            session_id = resp.headers.get("Mcp-Session-Id") or ""
            resp.read()

        if session_id:
            headers["Mcp-Session-Id"] = session_id

        def _rpc_post(body_obj: dict[str, Any], req_timeout: int) -> dict[str, Any]:
            raw_body = json.dumps(body_obj).encode("utf-8")
            req_obj = urllib.request.Request(endpoint, data=raw_body, headers=headers, method="POST")
            with urllib.request.urlopen(req_obj, timeout=req_timeout) as r:
                raw_resp = r.read().decode("utf-8", errors="replace")
            parsed: dict[str, Any] | None = None
            s = raw_resp.strip()
            if s.startswith("{"):
                parsed = json.loads(s)
            else:
                for ln in s.splitlines():
                    if ln.startswith("data:"):
                        chunk = ln[5:].strip()
                        if chunk and chunk != "[DONE]":
                            try:
                                msg = json.loads(chunk)
                                if isinstance(msg, dict) and ("result" in msg or "error" in msg):
                                    parsed = msg
                            except ValueError:
                                continue
            if not parsed:
                raise OrchestrationError(f"Malformed T3 MCP response for {spec.task_id}: {s[:200]}")
            if "error" in parsed:
                raise OrchestrationError(f"T3 MCP error for {spec.task_id}: {parsed['error']}")
            res = parsed.get("result") or {}
            if res.get("isError"):
                err_texts = [
                    str(c.get("text") or "")
                    for c in (res.get("content") or [])
                    if isinstance(c, dict) and c.get("type") == "text"
                ]
                raise OrchestrationError(
                    f"T3 MCP tool error for {spec.task_id}: {' '.join(err_texts).strip() or 'isError=true'}"
                )
            return res

        def _extract_text(res: dict[str, Any]) -> str:
            content = res.get("content") or []
            return "\n".join(
                str(c.get("text") or "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "text"
            )

        # 2. Call delegate_task using T3 Code's exact live MCP schema (B3-1/B3-2: async + poll for >45s budgets)
        role_map = {
            "planner": "design",
            "coder": "implementation",
            "reviewer": "review",
            "auditor": "review",
            "qa": "test",
        }
        total_budget = max(10, int(spec.timeout_sec or self.timeout_sec or 600))
        use_async = total_budget > 45
        guarded_prompt = ensure_low_memory_prompt(prompt, max_memory_mb=spec.max_memory_mb)
        tool_args: dict[str, Any] = {
            "task": guarded_prompt,
            "title": f"[{spec.task_id}] {spec.title}",
            "role": role_map.get(spec.role, "general"),
            "isolation": "worktree" if spec.mode == "write_isolated" and not spec.worktree_path else "shared",
            "mode": "async" if use_async else "wait",
        }
        if not use_async:
            tool_args["timeoutMs"] = min(45_000, max(5_000, total_budget * 1000))
        target: dict[str, Any] = {}
        if spec.model:
            target["model"] = spec.model
        if spec.provider:
            if spec.provider in {"codex", "gemini", "claude", "claudeAgent"}:
                target["driverKind"] = spec.provider
            else:
                target["providerInstanceId"] = spec.provider
        if spec.reasoning_effort and ("codex" in spec.provider.lower() or "astra" in spec.model.lower()):
            target["options"] = {"reasoningEffort": spec.reasoning_effort}
        if target:
            tool_args["target"] = target

        rpc_id = 2
        res = _rpc_post(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "method": "tools/call",
                "params": {"name": "delegate_task", "arguments": tool_args},
            },
            req_timeout=max(60, min(total_budget, 60) + 30),
        )
        text = _extract_text(res)

        # Unwrap delegate_task JSON envelope; if still running, poll task_status until deadline
        try:
            env_obj = json.loads(text) if text.strip().startswith("{") else None
        except ValueError:
            env_obj = None

        if isinstance(env_obj, dict) and "taskId" in env_obj:
            delegated_id = str(env_obj.get("taskId") or "").strip()
            deadline = time.monotonic() + total_budget
            while True:
                status_val = str(env_obj.get("status") or "").lower()
                work_state = str(env_obj.get("workState") or "").lower()
                summary = env_obj.get("summary") or env_obj.get("latestTerminalSummary")
                if work_state == "result_available" or status_val in {"completed", "failed", "cancelled", "canceled"}:
                    if status_val in {"failed", "cancelled", "canceled"}:
                        detail = str(summary or env_obj.get("error") or "").strip()
                        msg = f"Delegated task {delegated_id} ended with status={status_val}"
                        if detail:
                            msg = f"{msg}: {detail}"
                        raise OrchestrationError(msg)
                    return str(summary or text)
                if not delegated_id or time.monotonic() >= deadline:
                    if delegated_id:
                        try:
                            rpc_id += 1
                            _rpc_post(
                                {
                                    "jsonrpc": "2.0",
                                    "id": rpc_id,
                                    "method": "tools/call",
                                    "params": {"name": "task_cancel", "arguments": {"taskId": delegated_id}},
                                },
                                req_timeout=15,
                            )
                        except Exception:
                            pass
                    raise OrchestrationError(
                        f"Delegated task {spec.task_id} ({delegated_id}) timed out after {total_budget}s"
                    )
                time.sleep(min(5.0, max(1.0, deadline - time.monotonic())))
                rpc_id += 1
                poll_res = _rpc_post(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "tools/call",
                        "params": {"name": "task_status", "arguments": {"taskId": delegated_id}},
                    },
                    req_timeout=30,
                )
                poll_text = _extract_text(poll_res)
                try:
                    next_obj = json.loads(poll_text) if poll_text.strip().startswith("{") else None
                except ValueError:
                    next_obj = None
                if isinstance(next_obj, dict):
                    env_obj = next_obj
                else:
                    return poll_text

        return text


def _git_head(repo_path: str | Path) -> str:
    if not repo_path:
        return ""
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_path),
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _git_diff_stat(repo_path: str | Path, base_commit: str) -> str:
    if not repo_path or not base_commit:
        return ""
    proc = subprocess.run(
        ["git", "diff", "--stat", f"{base_commit}..HEAD"],
        cwd=str(repo_path),
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


class SuperAgentOrchestrator:
    """Executes a SuperAgent DAG across parallel waves with worktree isolation,
    serial merge queue, retry-with-feedback, SQLite ledger, and independent Checker.
    """

    def __init__(
        self,
        dispatcher: Callable[[TaskSpec, str], str],
        *,
        db_path: str | Path,
        max_concurrency: int = 4,
        max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB,
        loop_env: Mapping[str, str] | None = None,
        worktree_root: str | Path | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.db_path = Path(db_path)
        self.max_concurrency = max(1, int(max_concurrency))
        self.max_memory_mb = normalize_memory_limit_mb(max_memory_mb)
        self.loop_env = dict(loop_env or {})
        self.worktree_root = Path(worktree_root) if worktree_root else None
        self.pool = WorktreePool(self.db_path)
        self.ledger = OrchestrationLedger(self.db_path)

    def _enrich_route(self, spec: TaskSpec) -> TaskSpec:
        route: RouteProfile = resolve_route(
            spec.role,
            loop_env=self.loop_env,
            override_provider=spec.provider,
            override_model=spec.model,
            override_mode=spec.mode,
        )
        return replace(
            spec,
            provider=route.provider,
            model=route.model,
            reasoning_effort=spec.reasoning_effort or route.reasoning_effort,
            permission_mode=spec.permission_mode or route.permission_mode,
            mode=route.mode,
        )

    def run(
        self,
        nodes: Sequence[TaskNode],
        *,
        run_id: str = "",
        repo_path: str = "",
        target_branch: str = "main",
        immutable_paths: Sequence[str] = (),
        deny_edit_paths: Sequence[str] = (),
        validate_cmd: str | Sequence[str] | None = None,
        validate_fn: Callable[[Path], tuple[bool, str]] | None = None,
        require_checker: bool = False,
        maker_provider: str = "",
    ) -> OrchestrationResult:
        by_id = validate_dag(nodes)
        caller_thread_id = nodes[0].spec.caller_thread_id
        effective_repo = repo_path or next((n.spec.repo_path for n in nodes if n.spec.repo_path), "")
        rid = run_id or f"run-{int(time.time() * 1000)}"
        base_head = _git_head(effective_repo)

        self.ledger.start_run(rid, caller_thread_id, effective_repo)

        pending: set[str] = set(by_id.keys())
        records: dict[str, TaskRunRecord] = {}
        attempts_used: dict[str, int] = {tid: 0 for tid in by_id}
        retry_feedback: dict[str, str] = {}
        active_leases: dict[str, WorktreeLease] = {}
        waves = 0

        try:
            while pending:
                # 1. B3-4: Fixed-point cascade-block so multi-hop chains don't false-trigger Deadlock
                while True:
                    newly_blocked: list[str] = []
                    for tid in sorted(pending):
                        deps = by_id[tid].depends_on
                        failed_deps = [d for d in deps if d in records and records[d].status != "completed"]
                        if failed_deps:
                            spec = self._enrich_route(by_id[tid].spec)
                            rec = TaskRunRecord(
                                task_id=tid,
                                status="blocked",
                                attempts=attempts_used[tid],
                                provider=spec.provider,
                                model=spec.model,
                                mode=spec.mode,
                                duration_sec=0.0,
                                error=f"Blocked by upstream dependency failure: {', '.join(failed_deps)}",
                            )
                            records[tid] = rec
                            self.ledger.record_task(rid, rec)
                            newly_blocked.append(tid)
                    if not newly_blocked:
                        break
                    for tid in newly_blocked:
                        pending.remove(tid)
                if not pending:
                    break

                # 2. Pick ready tasks for this wave
                ready = [
                    tid
                    for tid in sorted(pending)
                    if all(d in records and records[d].status == "completed" for d in by_id[tid].depends_on)
                ]
                if not ready:
                    raise OrchestrationError(f"Deadlock in pending tasks: {sorted(pending)}")

                # 3. Allocate worktrees for write_isolated tasks; defer scope-overlapping tasks to next wave
                wave_specs: list[TaskSpec] = []
                deferred_for_scope: list[str] = []
                for tid in ready:
                    spec = self._enrich_route(by_id[tid].spec)
                    if spec.mode == "write_isolated":
                        existing = active_leases.get(tid)
                        if existing is not None:
                            lease = existing
                            if not self.pool.heartbeat(tid):
                                try:
                                    self.pool.store.claim(
                                        lease.repo_path,
                                        tid,
                                        lease.file_scope,
                                    )
                                    refreshed = replace(lease, expires_at=time.time() + 1800)
                                    self.pool.store.save_lease(refreshed)
                                    active_leases[tid] = refreshed
                                    lease = refreshed
                                except ScopeConflictError:
                                    deferred_for_scope.append(tid)
                                    continue
                        else:
                            try:
                                lease = self.pool.allocate(
                                    spec.repo_path or effective_repo,
                                    tid,
                                    spec.file_scope,
                                    base_ref=target_branch,
                                    worktree_root=self.worktree_root,
                                )
                                active_leases[tid] = lease
                            except ScopeConflictError:
                                deferred_for_scope.append(tid)
                                continue
                        spec = replace(
                            spec,
                            worktree_path=lease.worktree_path,
                            branch=lease.branch,
                            base_ref=lease.base_commit,
                        )
                    wave_specs.append(spec)

                if not wave_specs:
                    raise OrchestrationError(
                        f"All ready tasks blocked on scope conflicts: {deferred_for_scope}"
                    )

                waves += 1
                wave_outputs: dict[str, tuple[ResultEnvelope | None, str, float]] = {}

                def _exec_one(spec: TaskSpec) -> tuple[str, ResultEnvelope | None, str, float]:
                    t0 = time.monotonic()
                    prompt = spec.render_worker_prompt()
                    fb = retry_feedback.get(spec.task_id)
                    if fb:
                        prompt += f"\n\n## Feedback From Previous Attempt (MUST FIX)\n{fb}\n"
                    stop_hb = threading.Event()
                    hb_thread: threading.Thread | None = None
                    if spec.mode == "write_isolated" and spec.task_id in active_leases:
                        self.pool.heartbeat(spec.task_id)

                        def _renew_loop() -> None:
                            while not stop_hb.wait(300.0):
                                try:
                                    self.pool.heartbeat(spec.task_id)
                                except Exception:
                                    pass

                        hb_thread = threading.Thread(target=_renew_loop, daemon=True)
                        hb_thread.start()
                    try:
                        raw = self.dispatcher(spec, prompt)
                        env = parse_result_envelope(raw, expected_task_id=spec.task_id)
                        return spec.task_id, env, "", time.monotonic() - t0
                    except Exception as exc:
                        return spec.task_id, None, str(exc), time.monotonic() - t0
                    finally:
                        stop_hb.set()
                        if hb_thread is not None:
                            hb_thread.join(timeout=1.0)

                with ThreadPoolExecutor(max_workers=min(self.max_concurrency, len(wave_specs))) as executor:
                    futures = [executor.submit(_exec_one, s) for s in wave_specs]
                    for fut in as_completed(futures):
                        tid, env, err, dur = fut.result()
                        attempts_used[tid] += 1
                        wave_outputs[tid] = (env, err, dur)

                # 4. Separate read_only completions vs write_isolated candidates for MergeQueue
                spec_by_id = {s.task_id: s for s in wave_specs}
                merge_candidates: list[WorktreeLease] = []

                for tid, (env, err, dur) in wave_outputs.items():
                    node = by_id[tid]
                    spec = spec_by_id[tid]
                    if err or env is None:
                        if attempts_used[tid] <= node.max_retries:
                            retry_feedback[tid] = f"Previous attempt error: {err}"
                            continue
                        rec = TaskRunRecord(
                            task_id=tid,
                            status="failed",
                            attempts=attempts_used[tid],
                            provider=spec.provider,
                            model=spec.model,
                            mode=spec.mode,
                            duration_sec=dur,
                            error=err,
                        )
                        records[tid] = rec
                        self.ledger.record_task(rid, rec)
                        pending.remove(tid)
                        if tid in active_leases:
                            self.pool.release(tid, delete_branch=True)
                            active_leases.pop(tid, None)
                        continue

                    if env.status != "completed":
                        if env.status == "failed" and attempts_used[tid] <= node.max_retries:
                            retry_feedback[tid] = f"Worker reported failed: {env.summary}"
                            continue
                        rec = TaskRunRecord(
                            task_id=tid,
                            status=env.status,
                            attempts=attempts_used[tid],
                            provider=spec.provider,
                            model=spec.model,
                            mode=spec.mode,
                            duration_sec=dur,
                            envelope=env,
                            error=env.blocker or env.summary,
                        )
                        records[tid] = rec
                        self.ledger.record_task(rid, rec)
                        pending.remove(tid)
                        if tid in active_leases:
                            self.pool.release(tid, delete_branch=True)
                            active_leases.pop(tid, None)
                        continue

                    if spec.mode == "read_only":
                        rec = TaskRunRecord(
                            task_id=tid,
                            status="completed",
                            attempts=attempts_used[tid],
                            provider=spec.provider,
                            model=spec.model,
                            mode=spec.mode,
                            duration_sec=dur,
                            envelope=env,
                        )
                        records[tid] = rec
                        self.ledger.record_task(rid, rec)
                        pending.remove(tid)
                    else:
                        merge_candidates.append(active_leases[tid])

                # 5. Run serial MergeQueue grouped by lease.repo_path for completed write_isolated tasks
                if merge_candidates:
                    leases_by_repo: dict[str, list[WorktreeLease]] = {}
                    for lease in merge_candidates:
                        leases_by_repo.setdefault(lease.repo_path, []).append(lease)

                    all_merge_items: list[MergeItemResult] = []
                    for repo_key, repo_leases in leases_by_repo.items():
                        all_immutables = tuple(
                            dict.fromkeys(
                                [
                                    *immutable_paths,
                                    *(p for l in repo_leases for p in spec_by_id[l.task_id].immutable_paths),
                                ]
                            )
                        )
                        all_deny = tuple(
                            dict.fromkeys(
                                [
                                    *deny_edit_paths,
                                    *(p for l in repo_leases for p in spec_by_id[l.task_id].deny_edit_paths),
                                ]
                            )
                        )
                        qres = MergeQueue.enqueue_and_merge(
                            repo_key,
                            target_branch,
                            repo_leases,
                            immutable_paths=all_immutables,
                            deny_edit_paths=all_deny,
                            validate_cmd=validate_cmd,
                            validate_fn=validate_fn,
                            max_memory_mb=self.max_memory_mb,
                        )
                        all_merge_items.extend(qres.items)

                    for item in all_merge_items:
                        tid = item.task_id
                        node = by_id[tid]
                        spec = spec_by_id[tid]
                        env, _, dur = wave_outputs[tid]
                        if item.status == "merged":
                            rec = TaskRunRecord(
                                task_id=tid,
                                status="completed",
                                attempts=attempts_used[tid],
                                provider=spec.provider,
                                model=spec.model,
                                mode=spec.mode,
                                duration_sec=dur,
                                envelope=env,
                                merged_commit=item.merged_commit,
                            )
                            records[tid] = rec
                            self.ledger.record_task(rid, rec)
                            pending.remove(tid)
                            self.pool.release(tid, delete_branch=True)
                            active_leases.pop(tid, None)
                        elif attempts_used[tid] <= node.max_retries:
                            # Keep worktree alive so worker can rebase or fix out-of-scope/gate issue
                            retry_feedback[tid] = (
                                f"MergeQueue status={item.status}. Reasons: {'; '.join(item.reasons)}"
                            )
                        else:
                            rec = TaskRunRecord(
                                task_id=tid,
                                status="failed",
                                attempts=attempts_used[tid],
                                provider=spec.provider,
                                model=spec.model,
                                mode=spec.mode,
                                duration_sec=dur,
                                envelope=env,
                                error=f"MergeQueue {item.status}: {'; '.join(item.reasons)}",
                            )
                            records[tid] = rec
                            self.ledger.record_task(rid, rec)
                            pending.remove(tid)
                            self.pool.release(tid, delete_branch=True)
                            active_leases.pop(tid, None)

            # 6. Optional Independent Read-Only Checker
            all_tasks_ok = all(r.status == "completed" for r in records.values())
            checker_rec: TaskRunRecord | None = None
            final_status = "completed" if all_tasks_ok else "failed"

            if require_checker and all_tasks_ok:
                effective_maker = (maker_provider or "").strip()
                effective_maker_model = ""
                if not effective_maker:
                    for r in records.values():
                        if by_id[r.task_id].spec.role == "coder" and r.provider:
                            effective_maker = r.provider
                            effective_maker_model = r.model
                            break
                    if not effective_maker:
                        for r in records.values():
                            if r.mode == "write_isolated" and r.provider:
                                effective_maker = r.provider
                                effective_maker_model = r.model
                                break
                    if not effective_maker:
                        for r in records.values():
                            if r.provider:
                                effective_maker = r.provider
                                effective_maker_model = r.model
                                break
                    if not effective_maker:
                        effective_maker = "gemini"
                else:
                    for r in records.values():
                        if r.provider == effective_maker and r.model:
                            effective_maker_model = r.model
                            break
                checker_route = resolve_route(
                    "reviewer",
                    loop_env=self.loop_env,
                    maker_provider=effective_maker,
                    maker_model=effective_maker_model,
                )
                diff_stat = _git_diff_stat(effective_repo, base_head)
                summary_lines = [
                    f"- {tid}: {r.envelope.summary if r.envelope else r.status}"
                    for tid, r in sorted(records.items())
                ]
                checker_spec = TaskSpec(
                    task_id=f"{rid}:checker",
                    title="Independent Read-Only Final Review",
                    objective=(
                        "Independently audit the merged changes and worker evidence below. "
                        "Return status='completed' to approve or status='rejected' with concrete findings.\n\n"
                        f"Diff Stat:\n{diff_stat or '(read-only run / no git diff)'}\n\n"
                        f"Worker Summaries:\n" + "\n".join(summary_lines)
                    ),
                    caller_thread_id=caller_thread_id,
                    mode=checker_route.mode,
                    role="reviewer",
                    repo_path=effective_repo,
                    provider=checker_route.provider,
                    model=checker_route.model,
                    reasoning_effort=checker_route.reasoning_effort,
                    permission_mode=checker_route.permission_mode,
                    max_memory_mb=self.max_memory_mb,
                )
                t0 = time.monotonic()
                try:
                    raw_chk = self.dispatcher(checker_spec, checker_spec.render_worker_prompt())
                    env_chk = parse_result_envelope(raw_chk, expected_task_id=checker_spec.task_id)
                    chk_dur = time.monotonic() - t0
                    checker_rec = TaskRunRecord(
                        task_id=checker_spec.task_id,
                        status=env_chk.status,
                        attempts=1,
                        provider=checker_spec.provider,
                        model=checker_spec.model,
                        mode=checker_spec.mode,
                        duration_sec=chk_dur,
                        envelope=env_chk,
                        error="" if env_chk.status == "completed" else (env_chk.blocker or env_chk.summary),
                    )
                    final_status = "completed" if env_chk.status == "completed" else "rejected"
                except Exception as exc:
                    checker_rec = TaskRunRecord(
                        task_id=checker_spec.task_id,
                        status="failed",
                        attempts=1,
                        provider=checker_spec.provider,
                        model=checker_spec.model,
                        mode=checker_spec.mode,
                        duration_sec=time.monotonic() - t0,
                        error=str(exc),
                    )
                    final_status = "failed"
                self.ledger.record_task(rid, checker_rec)

            final_head = _git_head(effective_repo)
            self.ledger.finish_run(rid, final_status, waves, final_head)
            return OrchestrationResult(
                run_id=rid,
                status=final_status,
                caller_thread_id=caller_thread_id,
                waves_executed=waves,
                final_head=final_head,
                tasks=records,
                checker=checker_rec,
            )
        except BaseException:
            # B3-6: Mark run failed so SQLite never leaks permanent status='running'
            try:
                self.ledger.finish_run(rid, "failed", waves, _git_head(effective_repo))
            except Exception:
                pass
            raise
        finally:
            # Ensure no leaked worktrees or path claims on unexpected exceptions
            for tid in list(active_leases.keys()):
                try:
                    self.pool.release(tid, delete_branch=True)
                except Exception:
                    pass
                active_leases.pop(tid, None)
