"""SuperAgent Phase 1 concurrent write isolation: worktree pool, SQLite path claims,
zero-side-effect ``git merge-tree`` conflict radar, and serial merge queue.

Pure stdlib + Git CLI + SQLite (Python 3.9+, Git >= 2.38). Decoupled from
``acp.py`` / ``acp_goal.py`` / ``acp_loop.py`` so it can be tested and integrated
cleanly without colliding with active ``/loop`` development.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Callable, Iterable, Sequence

from superagent_contract import (
    check_anti_cheat_diff,
    normalize_rel_path,
    path_matches_pattern,
    patterns_overlap,
)
from superagent_memguard import (
    DEFAULT_SUBAGENT_MEMORY_MB,
    run_with_memory_limit,
)


class ScopeConflictError(RuntimeError):
    """Raised when a task's requested file_scope overlaps an active claim."""

    def __init__(self, task_id: str, conflicts: Sequence[tuple[str, str, str]]) -> None:
        self.task_id = task_id
        self.conflicts = tuple(conflicts)
        detail = ", ".join(
            f"{req!r} overlaps active claim {held!r} (held by {holder})"
            for req, holder, held in self.conflicts
        )
        super().__init__(f"Scope conflict for task {task_id!r}: {detail}")


class WorktreeError(RuntimeError):
    """Raised when git worktree or merge-queue operations fail."""


@dataclass(frozen=True)
class WorktreeLease:
    """Active isolated worktree + path-claim lease for a single write worker."""

    task_id: str
    repo_path: str
    worktree_path: str
    branch: str
    base_commit: str
    file_scope: tuple[str, ...]
    created_at: float
    expires_at: float

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "repo_path": self.repo_path,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "base_commit": self.base_commit,
            "file_scope": list(self.file_scope),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class ScopeAuditResult:
    """Result of auditing a worker's diff against its file_scope, immutables, and anti-cheat rules."""

    ok: bool
    touched_files: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    forbidden_hits: tuple[str, ...]
    anti_cheat_violations: tuple[str, ...]


@dataclass(frozen=True)
class MergeProbeResult:
    """Zero-side-effect ``git merge-tree --write-tree`` conflict probe result."""

    clean: bool
    tree_oid: str
    conflict_files: tuple[str, ...]
    raw_output: str


@dataclass(frozen=True)
class MergeItemResult:
    """Outcome for a single worker branch in the serial merge queue."""

    task_id: str
    branch: str
    status: str  # "merged" | "conflict" | "scope_rejected" | "gate_failed"
    merged_commit: str = ""
    conflict_files: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeQueueResult:
    """Summary of a serial merge queue pass."""

    target_branch: str
    final_head: str
    items: tuple[MergeItemResult, ...]


def _run_git(
    repo_path: str | Path,
    args: Sequence[str],
    *,
    check: bool = True,
    timeout_sec: int = 60,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        text=True,
        errors="replace",
        capture_output=True,
        timeout=timeout_sec,
        check=False,
    )
    if check and proc.returncode != 0:
        raise WorktreeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def _safe_slug(task_id: str) -> str:
    raw = str(task_id or "").strip()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.") or "task"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


class PathClaimStore:
    """SQLite-backed path reservation & worktree lease registry."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS worktree_leases (
                    task_id TEXT PRIMARY KEY,
                    repo_path TEXT NOT NULL,
                    worktree_path TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    base_commit TEXT NOT NULL,
                    file_scope_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    heartbeat_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS path_claims (
                    repo_path TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (repo_path, pattern)
                );
                CREATE INDEX IF NOT EXISTS idx_path_claims_task ON path_claims(task_id);
                CREATE INDEX IF NOT EXISTS idx_path_claims_repo ON path_claims(repo_path, expires_at);
                """
            )

    @staticmethod
    def _norm_repo(repo_path: str | Path) -> str:
        return str(Path(repo_path).resolve())

    def claim(
        self,
        repo_path: str | Path,
        task_id: str,
        file_scope: Sequence[str],
        *,
        ttl_sec: int = 1800,
        now: float | None = None,
    ) -> tuple[str, ...]:
        """Atomically reserve ``file_scope`` patterns for ``task_id`` in ``repo_path``."""
        norm_repo = self._norm_repo(repo_path)
        patterns = tuple(dict.fromkeys(normalize_rel_path(p) for p in file_scope if normalize_rel_path(p)))
        if not patterns:
            raise ValueError("file_scope must contain at least one non-empty path/pattern")
        ts = time.time() if now is None else float(now)
        expires = ts + max(1, int(ttl_sec))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM path_claims WHERE expires_at <= ?", (ts,))
            conn.execute("DELETE FROM worktree_leases WHERE expires_at <= ?", (ts,))
            rows = conn.execute(
                "SELECT task_id, pattern FROM path_claims WHERE repo_path = ? AND task_id != ?",
                (norm_repo, task_id),
            ).fetchall()

            conflicts: list[tuple[str, str, str]] = []
            for req in patterns:
                for row in rows:
                    held_pat = str(row["pattern"])
                    if patterns_overlap(req, held_pat):
                        conflicts.append((req, str(row["task_id"]), held_pat))
            if conflicts:
                conn.execute("ROLLBACK")
                raise ScopeConflictError(task_id, conflicts)

            conn.execute("DELETE FROM path_claims WHERE task_id = ?", (task_id,))
            conn.executemany(
                "INSERT INTO path_claims (repo_path, pattern, task_id, expires_at) VALUES (?, ?, ?, ?)",
                [(norm_repo, pat, task_id, expires) for pat in patterns],
            )
            conn.execute("COMMIT")
            return patterns
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def heartbeat(self, task_id: str, *, ttl_sec: int = 1800, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        expires = ts + max(1, int(ttl_sec))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur1 = conn.execute(
                "UPDATE path_claims SET expires_at = ? WHERE task_id = ? AND expires_at > ?",
                (expires, task_id, ts),
            )
            if cur1.rowcount <= 0:
                conn.execute("COMMIT")
                return False
            conn.execute(
                "UPDATE worktree_leases SET heartbeat_at = ?, expires_at = ? WHERE task_id = ?",
                (ts, expires, task_id),
            )
            conn.execute("COMMIT")
            return True
        finally:
            conn.close()

    def save_lease(self, lease: WorktreeLease) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR REPLACE INTO worktree_leases
                    (task_id, repo_path, worktree_path, branch, base_commit, file_scope_json, status, created_at, heartbeat_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    lease.task_id,
                    lease.repo_path,
                    lease.worktree_path,
                    lease.branch,
                    lease.base_commit,
                    json.dumps(list(lease.file_scope)),
                    lease.created_at,
                    lease.created_at,
                    lease.expires_at,
                ),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def get_lease(self, task_id: str) -> WorktreeLease | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM worktree_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                return None
            return WorktreeLease(
                task_id=str(row["task_id"]),
                repo_path=str(row["repo_path"]),
                worktree_path=str(row["worktree_path"]),
                branch=str(row["branch"]),
                base_commit=str(row["base_commit"]),
                file_scope=tuple(json.loads(str(row["file_scope_json"]))),
                created_at=float(row["created_at"]),
                expires_at=float(row["expires_at"]),
            )
        finally:
            conn.close()

    def has_active_lease_for_path(self, worktree_path: str | Path) -> str | None:
        p = Path(worktree_path)
        raw_p = str(p)
        resolved_p = str(p.resolve())
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT task_id FROM worktree_leases WHERE worktree_path IN (?, ?) AND status = 'active' LIMIT 1",
                (raw_p, resolved_p),
            ).fetchone()
            return str(row["task_id"]) if row else None

    def mark_stale(self, task_id: str, *, now: float | None = None) -> None:
        """Mark a lease stale so GC retries cleanup while keeping path_claims locked."""
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE worktree_leases SET status = 'stale', expires_at = MIN(expires_at, ?) WHERE task_id = ?",
                (ts, task_id),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def release(self, task_id: str) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM path_claims WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM worktree_leases WHERE task_id = ?", (task_id,))
            conn.execute("COMMIT")
        finally:
            conn.close()

    def list_active_claims(
        self,
        repo_path: str | Path | None = None,
        *,
        now: float | None = None,
    ) -> list[dict[str, object]]:
        ts = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            if repo_path is not None:
                rows = conn.execute(
                    "SELECT repo_path, pattern, task_id, expires_at FROM path_claims WHERE repo_path = ? AND expires_at > ?",
                    (self._norm_repo(repo_path), ts),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT repo_path, pattern, task_id, expires_at FROM path_claims WHERE expires_at > ?",
                    (ts,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


class WorktreePool:
    """Manages per-worker git worktrees paired with SQLite path-claim leases."""

    def __init__(self, db_path: str | Path) -> None:
        self.store = PathClaimStore(db_path)

    def allocate(
        self,
        repo_path: str | Path,
        task_id: str,
        file_scope: Sequence[str],
        *,
        base_ref: str = "HEAD",
        worktree_root: str | Path | None = None,
        ttl_sec: int = 1800,
    ) -> WorktreeLease:
        repo_root = Path(_run_git(repo_path, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
        base_commit = _run_git(repo_root, ["rev-parse", base_ref]).stdout.strip()
        now = time.time()

        patterns = self.store.claim(repo_root, task_id, file_scope, ttl_sec=ttl_sec, now=now)
        slug = _safe_slug(task_id)
        branch = f"superagent/{slug}"
        root_dir = Path(worktree_root).resolve() if worktree_root else (repo_root.parent / f".{repo_root.name}-worktrees")
        root_dir.mkdir(parents=True, exist_ok=True)
        wt_path = root_dir / slug

        try:
            if wt_path.exists():
                holder = self.store.has_active_lease_for_path(wt_path)
                if holder:
                    raise WorktreeError(
                        f"Refusing to remove active worktree {wt_path} (held by {holder})"
                    )
                rm_proc = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
                _run_git(repo_root, ["worktree", "prune"], check=False)
                if wt_path.exists():
                    if rm_proc.returncode != 0:
                        shutil.rmtree(wt_path)
                    _run_git(repo_root, ["worktree", "prune"], check=False)
            else:
                _run_git(repo_root, ["worktree", "prune"], check=False)
            br_check = _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
            if br_check.returncode == 0:
                raise WorktreeError(
                    f"Branch {branch!r} already exists for task {task_id!r}; clean up stale branch before allocating"
                )
            _run_git(repo_root, ["worktree", "add", "-b", branch, str(wt_path), base_commit])
        except Exception:
            self.store.release(task_id)
            raise

        lease = WorktreeLease(
            task_id=task_id,
            repo_path=str(repo_root),
            worktree_path=str(wt_path),
            branch=branch,
            base_commit=base_commit,
            file_scope=patterns,
            created_at=now,
            expires_at=now + max(1, int(ttl_sec)),
        )
        self.store.save_lease(lease)
        return lease

    @staticmethod
    def verify_worker_scope(
        lease: WorktreeLease,
        *,
        immutable_paths: Sequence[str] = (),
        deny_edit_paths: Sequence[str] = (),
    ) -> ScopeAuditResult:
        """Audit all committed + uncommitted changes in a worker's worktree."""
        wt = Path(lease.worktree_path)
        if not wt.exists():
            raise WorktreeError(f"Worktree does not exist: {wt}")

        touched: set[str] = set()
        for cmd in (
            ["diff", "--name-only", f"{lease.base_commit}..HEAD"],
            ["diff", "--name-only"],
            ["diff", "--cached", "--name-only"],
            ["ls-files", "--others", "--exclude-standard"],
        ):
            out = _run_git(wt, cmd).stdout
            for line in out.splitlines():
                norm = normalize_rel_path(line)
                if norm:
                    touched.add(norm)

        sorted_touched = tuple(sorted(touched))
        forbidden_patterns = tuple(normalize_rel_path(p) for p in (*immutable_paths, *deny_edit_paths) if p)

        out_of_scope = tuple(
            f for f in sorted_touched if not any(path_matches_pattern(f, pat) for pat in lease.file_scope)
        )
        forbidden_hits = tuple(
            f for f in sorted_touched if any(path_matches_pattern(f, pat) for pat in forbidden_patterns)
        )

        committed_diff = _run_git(wt, ["diff", f"{lease.base_commit}..HEAD"]).stdout
        staged_diff = _run_git(wt, ["diff", "--cached"]).stdout
        working_diff = _run_git(wt, ["diff"]).stdout
        anti_cheat_list: list[str] = []
        for diff_chunk in (committed_diff, staged_diff, working_diff):
            anti_cheat_list.extend(check_anti_cheat_diff(diff_chunk))
        anti_cheat = tuple(dict.fromkeys(anti_cheat_list))

        ok = not out_of_scope and not forbidden_hits and not anti_cheat
        return ScopeAuditResult(
            ok=ok,
            touched_files=sorted_touched,
            out_of_scope=out_of_scope,
            forbidden_hits=forbidden_hits,
            anti_cheat_violations=anti_cheat,
        )

    def heartbeat(self, task_id: str, *, ttl_sec: int = 1800, now: float | None = None) -> bool:
        return self.store.heartbeat(task_id, ttl_sec=ttl_sec, now=now)

    def release(self, task_id: str, *, delete_branch: bool = False) -> None:
        lease = self.store.get_lease(task_id)
        if not lease:
            self.store.release(task_id)
            return

        wt_ok = True
        br_ok = True
        repo = Path(lease.repo_path)
        wt = Path(lease.worktree_path)
        if repo.exists():
            if wt.exists():
                rm_proc = _run_git(repo, ["worktree", "remove", "--force", str(wt)], check=False)
                if rm_proc.returncode != 0:
                    wt_ok = False
            _run_git(repo, ["worktree", "prune"], check=False)
            if delete_branch and lease.branch:
                br_proc = _run_git(repo, ["branch", "-D", lease.branch], check=False)
                msg = (br_proc.stderr or br_proc.stdout).strip()
                if br_proc.returncode != 0 and "not found" not in msg.lower():
                    br_ok = False

        if wt_ok and br_ok:
            self.store.release(task_id)
        else:
            self.store.mark_stale(task_id)


_CONFLICT_FILE_RE = re.compile(r"^CONFLICT \([^)]+\):\s+Merge conflict in (.+)$")
_CONFLICT_MODIFY_DELETE_RE = re.compile(r"^CONFLICT \([^)]+\):\s+(.+?)\s+deleted in ")
_CONFLICT_RENAME_RENAME_QUOTED_RE = re.compile(r'^CONFLICT \(rename/rename\):\s+Rename\s+"([^"]+)"')
_CONFLICT_RENAME_RENAME_RE = re.compile(r"^CONFLICT \(rename/rename\):\s+(.+?)\s+renamed to ")
_CONFLICT_FILE_DIR_RE = re.compile(
    r"^CONFLICT \((?:file/directory|directory/file)\):\s+"
    r"(?:There is a directory with name |Directory in the way of )(.+?)(?:\s+in\s+|\s*$)"
)


def probe_merge_tree(
    repo_path: str | Path,
    target_ref: str,
    worker_branch: str,
    *,
    base_ref: str | None = None,
) -> MergeProbeResult:
    """Run zero-side-effect ``git merge-tree --write-tree`` to detect conflicts."""
    args = ["merge-tree", "--write-tree"]
    if base_ref:
        args.append(f"--merge-base={base_ref}")
    args.extend([target_ref, worker_branch])

    proc = _run_git(repo_path, args, check=False)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    tree_oid = lines[0] if lines and re.match(r"^[0-9a-f]{7,40}$", lines[0]) else ""

    if proc.returncode == 0:
        return MergeProbeResult(clean=True, tree_oid=tree_oid, conflict_files=(), raw_output=stdout)
    if proc.returncode != 1:
        raise WorktreeError(f"git merge-tree error (rc={proc.returncode}): {(stderr or stdout).strip()}")

    conflicts: list[str] = []
    for ln in lines[1:]:
        m = (
            _CONFLICT_FILE_RE.match(ln)
            or _CONFLICT_MODIFY_DELETE_RE.match(ln)
            or _CONFLICT_RENAME_RENAME_QUOTED_RE.match(ln)
            or _CONFLICT_RENAME_RENAME_RE.match(ln)
            or _CONFLICT_FILE_DIR_RE.match(ln)
        )
        if m:
            f = normalize_rel_path(m.group(1).strip().strip('"'))
            if f and f not in conflicts:
                conflicts.append(f)
    return MergeProbeResult(
        clean=False,
        tree_oid=tree_oid,
        conflict_files=tuple(conflicts),
        raw_output=stdout,
    )


class MergeQueue:
    """File-locked serial merge queue with scope audit, merge-tree preflight, and rollback on gate failure."""

    @staticmethod
    def enqueue_and_merge(
        repo_path: str | Path,
        target_branch: str,
        leases: Sequence[WorktreeLease],
        *,
        immutable_paths: Sequence[str] = (),
        deny_edit_paths: Sequence[str] = (),
        validate_cmd: str | Sequence[str] | None = None,
        validate_fn: Callable[[Path], tuple[bool, str]] | None = None,
        timeout_sec: int = 120,
        max_memory_mb: int = DEFAULT_SUBAGENT_MEMORY_MB,
    ) -> MergeQueueResult:
        repo_root = Path(_run_git(repo_path, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
        git_dir = Path(_run_git(repo_root, ["rev-parse", "--git-dir"]).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (repo_root / git_dir).resolve()
        lock_path = git_dir / ".superagent-merge.lock"
        lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)

        results: list[MergeItemResult] = []
        original_branch = ""
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # B2-1: Refuse to merge or reset --hard on a dirty main checkout
            dirty = _run_git(repo_root, ["status", "--porcelain"]).stdout.strip()
            if dirty:
                raise WorktreeError(
                    f"Refusing to run MergeQueue on dirty repository {repo_root}: commit or stash changes first."
                )
            original_branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
            if original_branch != target_branch:
                _run_git(repo_root, ["checkout", target_branch])

            for lease in leases:
                audit = WorktreePool.verify_worker_scope(
                    lease,
                    immutable_paths=immutable_paths,
                    deny_edit_paths=deny_edit_paths,
                )
                if not audit.ok:
                    reasons: list[str] = []
                    if audit.out_of_scope:
                        reasons.append(f"out_of_scope: {', '.join(audit.out_of_scope)}")
                    if audit.forbidden_hits:
                        reasons.append(f"forbidden_hits: {', '.join(audit.forbidden_hits)}")
                    if audit.anti_cheat_violations:
                        reasons.extend(audit.anti_cheat_violations)
                    results.append(
                        MergeItemResult(
                            task_id=lease.task_id,
                            branch=lease.branch,
                            status="scope_rejected",
                            reasons=tuple(reasons),
                        )
                    )
                    continue

                probe = probe_merge_tree(repo_root, target_branch, lease.branch)
                if not probe.clean:
                    results.append(
                        MergeItemResult(
                            task_id=lease.task_id,
                            branch=lease.branch,
                            status="conflict",
                            conflict_files=probe.conflict_files,
                            reasons=(f"merge-tree conflict on: {', '.join(probe.conflict_files) or 'unknown'}",),
                        )
                    )
                    continue

                prev_head = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
                merge_proc = _run_git(
                    repo_root,
                    ["merge", "--no-ff", "--no-edit", "-m", f"superagent: merge {lease.task_id}", lease.branch],
                    check=False,
                )
                if merge_proc.returncode != 0:
                    _run_git(repo_root, ["merge", "--abort"], check=False)
                    _run_git(repo_root, ["reset", "--hard", prev_head], check=False)
                    results.append(
                        MergeItemResult(
                            task_id=lease.task_id,
                            branch=lease.branch,
                            status="conflict",
                            reasons=((merge_proc.stderr or merge_proc.stdout).strip(),),
                        )
                    )
                    continue

                gate_ok = True
                gate_reason = ""
                try:
                    if validate_fn is not None:
                        gate_ok, gate_reason = validate_fn(repo_root)
                    elif validate_cmd:
                        shell = isinstance(validate_cmd, str)
                        vproc = run_with_memory_limit(
                            validate_cmd,
                            max_memory_mb=max_memory_mb,
                            cwd=repo_root,
                            shell=shell,
                            timeout_sec=timeout_sec,
                        )
                        if vproc.returncode != 0:
                            gate_ok = False
                            gate_reason = (vproc.stderr or vproc.stdout).strip()[:400] or f"rc={vproc.returncode}"
                except Exception as exc:
                    gate_ok = False
                    gate_reason = str(exc)

                if not gate_ok:
                    # Isolate offending branch by rolling back only this merge (hyla-style queue isolation)
                    _run_git(repo_root, ["reset", "--hard", prev_head])
                    results.append(
                        MergeItemResult(
                            task_id=lease.task_id,
                            branch=lease.branch,
                            status="gate_failed",
                            reasons=(f"post-merge gate failed (rolled back): {gate_reason}",),
                        )
                    )
                    continue

                merged_head = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
                results.append(
                    MergeItemResult(
                        task_id=lease.task_id,
                        branch=lease.branch,
                        status="merged",
                        merged_commit=merged_head,
                    )
                )

            final_head = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
            return MergeQueueResult(
                target_branch=target_branch,
                final_head=final_head,
                items=tuple(results),
            )
        finally:
            if original_branch and original_branch != "HEAD":
                try:
                    cur_branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
                    still_dirty = _run_git(repo_root, ["status", "--porcelain"], check=False).stdout.strip()
                    if cur_branch != original_branch and not still_dirty:
                        _run_git(repo_root, ["checkout", original_branch], check=False)
                except Exception:
                    pass
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
