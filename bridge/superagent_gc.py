"""SuperAgent garbage collection, discarded Gemini session deletion, and Agent Trace archival.

Solves three operational lifecycle problems in one stdlib-only module:
1. SuperAgent GC: reclaims expired/zombie git worktrees, merged/stale ``superagent/*``
   branches, expired SQLite ``path_claims``, and old ``superagent_runs`` rows.
2. Discarded Gemini Session Deletion: safely identifies abandoned/completed Gemini
   sessions in ``tasks.sqlite3`` (never touching active/watched/current sessions),
   archives their Agent Trace first, then deletes stale ``conversation``/``task``/
   ``task_events`` rows, stale ``gemini-*.sync.lock`` files, and expired delegated-child
   tokens in ``t3-acp-mcp.json``.
3. Agent Trace Persistence: exports structured JSON traces to ``traces/`` and renders
   compact Markdown trace cards suitable for saving directly inside T3 Code threads.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any, Collection, Mapping, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from superagent_orchestrator import OrchestrationLedger
from superagent_worktree import PathClaimStore


DEFAULT_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "Gemini Desktop Bridge"
DEFAULT_TRACES_DIR = DEFAULT_SUPPORT_DIR / "traces"

_SAFE_TRACE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_trace_path(target_dir: Path, raw_id: str) -> Path:
    """Build a sanitized, traversal-proof JSON path inside target_dir."""
    cleaned = _SAFE_TRACE_ID_RE.sub("_", str(raw_id or "").strip()).strip(".") or "unknown"
    target_dir.mkdir(parents=True, exist_ok=True)
    out = (target_dir / f"{cleaned}.json").resolve()
    root = target_dir.resolve()
    try:
        out.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Trace path escapes archive directory: {raw_id!r}") from exc
    return out


def _atomic_write_json_0600(path: Path, payload: Any, *, indent: int | None = None) -> None:
    """Atomically write JSON with 0o600 permissions so traces and tokens never leak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=indent)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _watched_binding_ids(conn: sqlite3.Connection) -> set[str]:
    """Read watched binding IDs from watch table (supporting binding_id and legacy id)."""
    result: set[str] = set()
    try:
        cols = [str(row[1]) for row in conn.execute("PRAGMA table_info(watch)").fetchall()]
    except sqlite3.OperationalError:
        return result
    col = "binding_id" if "binding_id" in cols else ("id" if "id" in cols else None)
    if not col:
        return result
    try:
        for (wid,) in conn.execute(f"SELECT {col} FROM watch").fetchall():
            if wid:
                result.add(str(wid).strip())
    except sqlite3.OperationalError:
        pass
    return result


@dataclass(frozen=True)
class SuperAgentGcReport:
    dry_run: bool
    expired_claims_removed: int
    worktrees_removed: tuple[str, ...]
    branches_deleted: tuple[str, ...]
    runs_archived_and_pruned: tuple[str, ...]
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "expired_claims_removed": self.expired_claims_removed,
            "worktrees_removed": list(self.worktrees_removed),
            "branches_deleted": list(self.branches_deleted),
            "runs_archived_and_pruned": list(self.runs_archived_and_pruned),
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class GeminiSessionGcReport:
    dry_run: bool
    deleted_bindings: tuple[str, ...]
    deleted_tasks: int
    deleted_events: int
    deleted_lock_files: tuple[str, ...]
    pruned_delegated_mcp_tokens: int
    archived_trace_files: tuple[str, ...]
    skipped_active_bindings: int
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "deleted_bindings": list(self.deleted_bindings),
            "deleted_tasks": self.deleted_tasks,
            "deleted_events": self.deleted_events,
            "deleted_lock_files": list(self.deleted_lock_files),
            "pruned_delegated_mcp_tokens": self.pruned_delegated_mcp_tokens,
            "archived_trace_files": list(self.archived_trace_files),
            "skipped_active_bindings": self.skipped_active_bindings,
            "errors": list(self.errors),
        }


def _run_git_quiet(repo: Path, args: Sequence[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        return proc.returncode, (proc.stderr or proc.stdout).strip()
    except OSError as exc:
        return 1, str(exc)


def export_run_trace(
    db_path: Path,
    run_id: str,
    *,
    traces_dir: Path = DEFAULT_TRACES_DIR,
) -> tuple[dict[str, Any] | None, Path | None]:
    """Export a SuperAgent run's full Agent Trace to JSON and return ``(trace_dict, path)``."""
    if not db_path.exists():
        return None, None
    data = OrchestrationLedger(db_path).get_run(run_id)
    if not data:
        return None, None

    trace: dict[str, Any] = {
        "schema": "superagent-trace/v1",
        "exported_at": time.time(),
        "run_id": data["run_id"],
        "caller_thread_id": data["caller_thread_id"],
        "repo_path": data["repo_path"],
        "status": data["status"],
        "waves_executed": data["waves_executed"],
        "final_head": data["final_head"],
        "started_at": data["started_at"],
        "finished_at": data["finished_at"],
        "tasks": [],
    }
    for t in data.get("tasks") or []:
        env = None
        raw_env = t.get("envelope_json") or ""
        if raw_env:
            try:
                env = json.loads(raw_env)
            except ValueError:
                env = None
        trace["tasks"].append(
            {
                "task_id": t["task_id"],
                "status": t["status"],
                "provider": t["provider"],
                "model": t["model"],
                "mode": t["mode"],
                "attempts": t["attempts"],
                "duration_sec": t["duration_sec"],
                "merged_commit": t["merged_commit"],
                "error": t["error"],
                "changed_files": (env or {}).get("changed_files", []),
                "evidence": (env or {}).get("evidence", []),
                "summary": (env or {}).get("summary", ""),
            }
        )

    runs_dir = traces_dir / "runs"
    out_path = _safe_trace_path(runs_dir, run_id)
    _atomic_write_json_0600(out_path, trace, indent=2)
    return trace, out_path


def export_gemini_session_trace(
    tasks_db_path: Path,
    binding_id: str,
    *,
    traces_dir: Path = DEFAULT_TRACES_DIR,
) -> tuple[dict[str, Any] | None, Path | None]:
    """Extract and archive a Gemini session's Agent Trace from ``tasks.sqlite3`` before deletion."""
    if not tasks_db_path.exists():
        return None, None
    conn = sqlite3.connect(str(tasks_db_path), timeout=5.0)
    try:
        conv_row = conn.execute(
            "SELECT item FROM conversation WHERE id = ?",
            (binding_id,),
        ).fetchone()
        if not conv_row:
            return None, None
        conv = json.loads(conv_row[0])

        task_rows = conn.execute("SELECT id, item, active FROM task").fetchall()
        matched_tasks: list[dict[str, Any]] = []
        matched_task_ids: list[str] = []
        for tid, raw_item, active in task_rows:
            try:
                item = json.loads(raw_item)
            except ValueError:
                continue
            if item.get("binding_id") == binding_id or item.get("session_id") == binding_id:
                matched_task_ids.append(tid)
                matched_tasks.append(
                    {
                        "task_id": tid,
                        "status": item.get("status"),
                        "active": bool(active),
                        "created_at": item.get("created_at"),
                        "updated_at": item.get("updated_at"),
                        "model": item.get("model") or item.get("mode"),
                        "prompt_preview": str(item.get("prompt") or "")[:200],
                        "error": item.get("error"),
                    }
                )

        events: list[dict[str, Any]] = []
        if matched_task_ids:
            conn.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in matched_task_ids)
            ev_rows = conn.execute(
                f"SELECT * FROM task_events WHERE task_id IN ({placeholders}) ORDER BY ts ASC",
                matched_task_ids,
            ).fetchall()
            for r in ev_rows:
                rd = dict(r)
                reason = rd.get("phase") or rd.get("reason") or rd.get("code") or ""
                detail = rd.get("detail") or ""
                if detail and reason:
                    reason = f"{reason}: {detail}"
                elif detail:
                    reason = str(detail)
                events.append(
                    {
                        "task_id": rd.get("task_id"),
                        "ts": rd.get("ts"),
                        "actor": rd.get("actor"),
                        "from_status": rd.get("from_status"),
                        "to_status": rd.get("to_status"),
                        "reason": reason,
                    }
                )
    finally:
        conn.close()

    trace = {
        "schema": "gemini-session-trace/v1",
        "exported_at": time.time(),
        "binding_id": binding_id,
        "conversation_id": conv.get("conversation_id") or "",
        "title": conv.get("title") or "",
        "updated_at": conv.get("updated_at") or 0,
        "message_count": len(conv.get("messages") or []),
        "tasks": matched_tasks,
        "events": events,
    }
    sess_dir = traces_dir / "sessions"
    out_path = _safe_trace_path(sess_dir, binding_id)
    _atomic_write_json_0600(out_path, trace, indent=2)
    return trace, out_path


def format_trace_markdown(trace: Mapping[str, Any], *, archive_path: Path | None = None) -> str:
    """Format a run or session Agent Trace as a compact Markdown block for T3 Code thread preservation."""
    schema = str(trace.get("schema") or "")
    if schema == "superagent-trace/v1":
        lines = [
            f"### 🧭 Agent Trace · `{trace['run_id']}` ({trace['status']})",
            f"- 父线程：`{trace.get('caller_thread_id') or '-'}` | 波次：{trace.get('waves_executed', 0)} | 最终 HEAD：`{str(trace.get('final_head') or '-')[:8]}`",
        ]
        for t in trace.get("tasks") or []:
            files = ", ".join(f"`{f}`" for f in (t.get("changed_files") or [])[:5])
            files_note = f" | 改动：{files}" if files else ""
            commit = f" | commit `{t['merged_commit'][:8]}`" if t.get("merged_commit") else ""
            err = f" | 错误：{t['error']}" if t.get("error") else ""
            lines.append(
                f"- `{t['task_id']}`：**{t['status']}**（{t['provider']}/{t['model']} · {t['mode']} · {t['attempts']}次 · {float(t.get('duration_sec') or 0):.1f}s{commit}{files_note}{err}）"
            )
        if archive_path:
            lines.append(f"- 完整 Trace 归档：`{archive_path}`")
        return "\n".join(lines)

    lines = [
        f"### 🧭 Gemini Session Trace · `{trace.get('binding_id')}`",
        f"- 标题：{trace.get('title') or '(无标题)'} | 消息数：{trace.get('message_count', 0)} | 任务数：{len(trace.get('tasks') or [])} | 状态事件：{len(trace.get('events') or [])}",
    ]
    for ev in (trace.get("events") or [])[-8:]:
        lines.append(
            f"- `{ev['task_id']}`: `{ev['from_status']}` → `{ev['to_status']}` ({ev['reason'] or ev['actor']})"
        )
    if archive_path:
        lines.append(f"- 完整 Trace 归档：`{archive_path}`")
    return "\n".join(lines)


def gc_superagent(
    db_path: Path,
    *,
    dry_run: bool = True,
    keep_runs: int = 30,
    max_run_age_days: float = 14.0,
    traces_dir: Path = DEFAULT_TRACES_DIR,
    now: float | None = None,
) -> SuperAgentGcReport:
    """Reclaim expired worktrees, stale ``superagent/*`` branches, expired claims, and old run records."""
    if not db_path.exists():
        return SuperAgentGcReport(dry_run, 0, (), (), ())

    ts = time.time() if now is None else float(now)
    cutoff = ts - max(0.0, float(max_run_age_days)) * 86400.0
    PathClaimStore(db_path)
    OrchestrationLedger(db_path)

    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    worktrees_removed: list[str] = []
    branches_deleted: list[str] = []
    runs_pruned: list[str] = []
    errors: list[str] = []

    try:
        expired_claims_cnt = int(
            conn.execute("SELECT COUNT(*) FROM path_claims WHERE expires_at <= ?", (ts,)).fetchone()[0]
        )
        stale_leases = conn.execute(
            "SELECT task_id, repo_path, worktree_path, branch FROM worktree_leases WHERE expires_at <= ?",
            (ts,),
        ).fetchall()

        for lease in stale_leases:
            repo = Path(str(lease["repo_path"]))
            wt = Path(str(lease["worktree_path"]))
            branch = str(lease["branch"] or "")
            wt_ok = True
            br_ok = True
            if not dry_run:
                if repo.exists():
                    if wt.exists():
                        rc, msg = _run_git_quiet(repo, ["worktree", "remove", "--force", str(wt)])
                        if rc != 0:
                            wt_ok = False
                            errors.append(f"worktree remove {wt}: {msg}")
                    _run_git_quiet(repo, ["worktree", "prune"])
                    if branch.startswith("superagent/"):
                        rc, msg = _run_git_quiet(repo, ["branch", "-D", branch])
                        if rc != 0 and "not found" not in msg.lower():
                            br_ok = False
                            errors.append(f"branch delete {branch}: {msg}")
                # B4-11: Only drop worktree_leases row if worktree & branch actually cleaned (or repo gone)
                if wt_ok and br_ok:
                    worktrees_removed.append(str(wt))
                    if branch.startswith("superagent/"):
                        branches_deleted.append(branch)
                    conn.execute("DELETE FROM worktree_leases WHERE task_id = ?", (lease["task_id"],))
                    conn.execute("DELETE FROM path_claims WHERE task_id = ?", (lease["task_id"],))
            else:
                worktrees_removed.append(str(wt))
                if branch.startswith("superagent/"):
                    branches_deleted.append(branch)

        if not dry_run and expired_claims_cnt:
            conn.execute(
                "DELETE FROM path_claims WHERE expires_at <= ? "
                "AND task_id NOT IN (SELECT task_id FROM worktree_leases)",
                (ts,),
            )

        # Identify old terminal runs beyond keep_runs & max_run_age_days
        all_runs = conn.execute(
            "SELECT run_id, status, started_at FROM superagent_runs ORDER BY started_at DESC"
        ).fetchall()
        for idx, r in enumerate(all_runs):
            if idx < max(0, int(keep_runs)):
                continue
            if str(r["status"]) == "running":
                continue
            if float(r["started_at"] or 0) <= cutoff:
                rid = str(r["run_id"])
                runs_pruned.append(rid)
                if not dry_run:
                    export_run_trace(db_path, rid, traces_dir=traces_dir)
                    conn.execute("DELETE FROM superagent_tasks WHERE run_id = ?", (rid,))
                    conn.execute("DELETE FROM superagent_runs WHERE run_id = ?", (rid,))

        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    return SuperAgentGcReport(
        dry_run=dry_run,
        expired_claims_removed=expired_claims_cnt,
        worktrees_removed=tuple(worktrees_removed),
        branches_deleted=tuple(branches_deleted),
        runs_archived_and_pruned=tuple(runs_pruned),
        errors=tuple(errors),
    )


def gc_gemini_sessions(
    support_dir: Path = DEFAULT_SUPPORT_DIR,
    *,
    dry_run: bool = True,
    max_age_hours: float = 24.0,
    protected_bindings: Collection[str] = (),
    traces_dir: Path | None = None,
    now: float | None = None,
) -> GeminiSessionGcReport:
    """Archive Agent Traces and delete discarded/stale Gemini sessions from Bridge state.

    Never touches:
    - bindings with ``active = 1`` tasks
    - bindings currently in the ``watch`` table
    - bindings listed in ``protected_bindings``
    - bindings updated within ``max_age_hours``
    """
    ts = time.time() if now is None else float(now)
    cutoff = ts - max(0.0, float(max_age_hours)) * 3600.0
    tasks_db = support_dir / "tasks.sqlite3"
    t3_mcp_json = support_dir / "t3-acp-mcp.json"
    archive_root = traces_dir or (support_dir / "traces")

    protected = {str(b).strip() for b in protected_bindings if str(b).strip()}
    active_bindings: set[str] = set(protected)
    deleted_bindings: list[str] = []
    deleted_tasks = 0
    deleted_events = 0
    deleted_locks: list[str] = []
    archived_files: list[str] = []
    skipped_active = 0
    pruned_mcp = 0
    errors: list[str] = []

    if tasks_db.exists():
        conn = sqlite3.connect(str(tasks_db), timeout=10.0)
        try:
            # Active tasks protect their binding
            for (raw_item,) in conn.execute("SELECT item FROM task WHERE active = 1").fetchall():
                try:
                    item = json.loads(raw_item)
                    for key in ("binding_id", "session_id"):
                        val = str(item.get(key) or "").strip()
                        if val:
                            active_bindings.add(val)
                except ValueError:
                    continue
            # B4-1: Watched conversations protect their binding (schema uses binding_id; fallback id)
            active_bindings.update(_watched_binding_ids(conn))

            conv_rows = conn.execute("SELECT id, item FROM conversation").fetchall()
            candidate_bindings: list[str] = []
            for bid, raw_item in conv_rows:
                if bid in active_bindings:
                    skipped_active += 1
                    continue
                try:
                    item = json.loads(raw_item)
                except ValueError:
                    skipped_active += 1
                    continue
                if not isinstance(item, dict):
                    skipped_active += 1
                    continue
                raw_updated_at = item.get("updated_at")
                if raw_updated_at is None:
                    skipped_active += 1
                    continue
                try:
                    updated_at = float(raw_updated_at)
                except (TypeError, ValueError):
                    skipped_active += 1
                    continue
                if updated_at <= 0 or updated_at > cutoff:
                    skipped_active += 1
                    continue
                candidate_bindings.append(bid)

            # Map candidate bindings -> their inactive task IDs
            candidate_set = set(candidate_bindings)
            task_ids_to_delete: list[str] = []
            if candidate_set:
                for tid, raw_item, active in conn.execute("SELECT id, item, active FROM task").fetchall():
                    if active:
                        continue
                    try:
                        item = json.loads(raw_item)
                    except ValueError:
                        continue
                    if item.get("binding_id") in candidate_set or item.get("session_id") in candidate_set:
                        task_ids_to_delete.append(tid)

            if dry_run:
                deleted_bindings.extend(candidate_bindings)
                deleted_tasks = len(task_ids_to_delete)
                if task_ids_to_delete:
                    placeholders = ",".join("?" for _ in task_ids_to_delete)
                    deleted_events = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM task_events WHERE task_id IN ({placeholders})",
                            task_ids_to_delete,
                        ).fetchone()[0]
                    )
            elif candidate_bindings:
                # 1. Archive Agent Trace BEFORE acquiring write lock / deleting
                for bid in candidate_bindings:
                    _, trace_path = export_gemini_session_trace(tasks_db, bid, traces_dir=archive_root)
                    if trace_path:
                        archived_files.append(str(trace_path))

                # 2. B4-3: Acquire server.lock + BEGIN IMMEDIATE and re-verify active/watch before DELETE
                server_lock_path = support_dir / "server.lock"
                lock_fd = os.open(str(server_lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        fresh_active: set[str] = set(protected)
                        for (raw_item,) in conn.execute("SELECT item FROM task WHERE active = 1").fetchall():
                            try:
                                item = json.loads(raw_item)
                                for key in ("binding_id", "session_id"):
                                    val = str(item.get(key) or "").strip()
                                    if val:
                                        fresh_active.add(val)
                            except ValueError:
                                continue
                        fresh_active.update(_watched_binding_ids(conn))
                        active_bindings.update(fresh_active)

                        final_bindings = [b for b in candidate_bindings if b not in fresh_active]
                        # Re-check conversation.item.updated_at inside BEGIN IMMEDIATE
                        # to avoid deleting sessions that just resumed.
                        if final_bindings:
                            c_ph = ",".join("?" for _ in final_bindings)
                            fresh_conv_rows = conn.execute(
                                f"SELECT id, item FROM conversation WHERE id IN ({c_ph})",
                                final_bindings,
                            ).fetchall()
                            still_stale: set[str] = set()
                            for bid, raw_item in fresh_conv_rows:
                                try:
                                    item = json.loads(raw_item)
                                except ValueError:
                                    active_bindings.add(bid)
                                    skipped_active += 1
                                    continue
                                if not isinstance(item, dict):
                                    active_bindings.add(bid)
                                    skipped_active += 1
                                    continue
                                raw_updated_at = item.get("updated_at")
                                if raw_updated_at is None:
                                    active_bindings.add(bid)
                                    skipped_active += 1
                                    continue
                                try:
                                    updated_at = float(raw_updated_at)
                                except (TypeError, ValueError):
                                    active_bindings.add(bid)
                                    skipped_active += 1
                                    continue
                                if updated_at <= 0 or updated_at > cutoff:
                                    active_bindings.add(bid)
                                    skipped_active += 1
                                    continue
                                still_stale.add(bid)
                            final_bindings = [b for b in final_bindings if b in still_stale]
                        final_set = set(final_bindings)
                        final_tasks: list[str] = []
                        if final_set:
                            for tid, raw_item, active in conn.execute("SELECT id, item, active FROM task").fetchall():
                                if active:
                                    continue
                                try:
                                    item = json.loads(raw_item)
                                except ValueError:
                                    continue
                                if item.get("binding_id") in final_set or item.get("session_id") in final_set:
                                    final_tasks.append(tid)

                        deleted_bindings.extend(final_bindings)
                        deleted_tasks = len(final_tasks)
                        if final_bindings:
                            b_ph = ",".join("?" for _ in final_bindings)
                            conn.execute(f"DELETE FROM conversation WHERE id IN ({b_ph})", final_bindings)
                        if final_tasks:
                            t_ph = ",".join("?" for _ in final_tasks)
                            deleted_events = int(
                                conn.execute(
                                    f"SELECT COUNT(*) FROM task_events WHERE task_id IN ({t_ph})",
                                    final_tasks,
                                ).fetchone()[0]
                            )
                            conn.execute(f"DELETE FROM task_events WHERE task_id IN ({t_ph})", final_tasks)
                            conn.execute(f"DELETE FROM task WHERE id IN ({t_ph}) AND active = 0", final_tasks)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                finally:
                    if fcntl is not None:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    os.close(lock_fd)
        finally:
            conn.close()

    # Clean stale gemini-*.sync.lock files whose binding is deleted or older than cutoff
    deleted_set = set(deleted_bindings)
    if support_dir.exists():
        for lock_file in sorted(support_dir.glob("gemini-*.sync.lock")):
            bid = lock_file.name[:-len(".sync.lock")]
            if bid in active_bindings:
                continue
            try:
                mtime = lock_file.stat().st_mtime
            except OSError:
                continue
            if bid in deleted_set or mtime <= cutoff:
                deleted_locks.append(lock_file.name)
                if not dry_run:
                    try:
                        lock_file.unlink()
                    except OSError as exc:
                        errors.append(f"unlink {lock_file.name}: {exc}")

    # B4-2: Prune expired delegated-child tokens from t3-acp-mcp.json under .t3-acp-mcp.lock with 0o600 atomic write
    if t3_mcp_json.exists():
        try:
            if dry_run:
                mcp_data = json.loads(t3_mcp_json.read_text(encoding="utf-8"))
                sessions = mcp_data.get("sessions")
                if isinstance(sessions, list):
                    for s in sessions:
                        tid = str(s.get("thread_id") or "").strip()
                        s_ts = float(s.get("updated_at") or 0)
                        if tid.startswith("thread:delegated-task:") and s_ts and s_ts <= cutoff:
                            pruned_mcp += 1
            else:
                mcp_lock = t3_mcp_json.with_name(".t3-acp-mcp.lock")
                lock_fd = os.open(str(mcp_lock), os.O_WRONLY | os.O_CREAT, 0o600)
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    mcp_data = json.loads(t3_mcp_json.read_text(encoding="utf-8"))
                    sessions = mcp_data.get("sessions")
                    if isinstance(sessions, list):
                        kept = []
                        for s in sessions:
                            tid = str(s.get("thread_id") or "").strip()
                            s_ts = float(s.get("updated_at") or 0)
                            if tid.startswith("thread:delegated-task:") and s_ts and s_ts <= cutoff:
                                pruned_mcp += 1
                            else:
                                kept.append(s)
                        if pruned_mcp > 0:
                            mcp_data["sessions"] = kept
                            _atomic_write_json_0600(t3_mcp_json, mcp_data)
                finally:
                    if fcntl is not None:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    os.close(lock_fd)
        except (OSError, ValueError) as exc:
            errors.append(f"t3-acp-mcp.json prune: {exc}")

    return GeminiSessionGcReport(
        dry_run=dry_run,
        deleted_bindings=tuple(deleted_bindings),
        deleted_tasks=deleted_tasks,
        deleted_events=deleted_events,
        deleted_lock_files=tuple(deleted_locks),
        pruned_delegated_mcp_tokens=pruned_mcp,
        archived_trace_files=tuple(archived_files),
        skipped_active_bindings=skipped_active,
        errors=tuple(errors),
    )


def _cli_main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Archive Agent Traces and garbage-collect stale Gemini Bridge sessions / SuperAgent runs."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply deletions (default is dry-run).",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help="Max age in hours for idle Gemini sessions before archival & deletion (default: 24).",
    )
    parser.add_argument(
        "--support-dir",
        type=Path,
        default=DEFAULT_SUPPORT_DIR,
        help="Gemini Desktop Bridge support directory.",
    )
    parser.add_argument(
        "--keep-runs",
        type=int,
        default=30,
        help="Number of recent SuperAgent runs to retain (default: 30).",
    )
    parser.add_argument(
        "--max-run-age-days",
        type=float,
        default=14.0,
        help="Max age in days for completed SuperAgent runs (default: 14).",
    )
    parser.add_argument(
        "--skip-superagent",
        action="store_true",
        help="Skip SuperAgent worktree/branch/run GC.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    dry_run = not args.apply
    support_dir = args.support_dir.expanduser()
    traces_dir = support_dir / "traces"

    session_report = gc_gemini_sessions(
        support_dir=support_dir,
        dry_run=dry_run,
        max_age_hours=args.hours,
        traces_dir=traces_dir,
    )
    output: dict[str, Any] = {
        "dry_run": dry_run,
        "support_dir": str(support_dir),
        "gemini_sessions": session_report.to_dict(),
    }
    if not args.skip_superagent:
        sa_db = support_dir / "superagent.db"
        sa_report = gc_superagent(
            sa_db,
            dry_run=dry_run,
            keep_runs=args.keep_runs,
            max_run_age_days=args.max_run_age_days,
            traces_dir=traces_dir,
        )
        output["superagent"] = sa_report.to_dict()

    print(json.dumps(output, ensure_ascii=False))
    has_errors = bool(session_report.errors) or bool(output.get("superagent", {}).get("errors"))
    return 1 if has_errors else 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

