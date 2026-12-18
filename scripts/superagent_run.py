#!/usr/bin/env python3
"""SuperAgent Phase 3 CLI: validate plans, execute DAG runs, and inspect SQLite ledgers/claims.

Usage examples:
  python3 scripts/superagent_run.py validate --plan plan.json
  python3 scripts/superagent_run.py run --plan plan.json --db ~/.local/share/gemini-desktop-bridge/superagent.db
  python3 scripts/superagent_run.py status --run-id run-123
  python3 scripts/superagent_run.py list-runs --limit 10
  python3 scripts/superagent_run.py claims --repo /path/to/repo
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from superagent_contract import ContractError, TaskSpec  # noqa: E402
from superagent_memguard import DEFAULT_SUBAGENT_MEMORY_MB, normalize_memory_limit_mb  # noqa: E402
from superagent_gc import (  # noqa: E402
    DEFAULT_SUPPORT_DIR,
    export_gemini_session_trace,
    export_run_trace,
    format_trace_markdown,
    gc_gemini_sessions,
    gc_superagent,
)
from superagent_orchestrator import (  # noqa: E402
    OrchestrationError,
    OrchestrationLedger,
    SuperAgentOrchestrator,
    T3McpDispatcher,
    TaskNode,
    validate_dag,
)
from superagent_worktree import PathClaimStore  # noqa: E402


DEFAULT_DB_PATH = (
    Path.home()
    / "Library"
    / "Application Support"
    / "Gemini Desktop Bridge"
    / "superagent.db"
)


def load_plan_file(plan_path: str | Path) -> tuple[dict[str, Any], list[TaskNode]]:
    """Load and validate a JSON SuperAgent plan file into ``(meta, nodes)``."""
    raw = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise OrchestrationError("Plan JSON root must be an object")

    default_caller = str(raw.get("caller_thread_id") or "").strip()
    default_repo = str(raw.get("repo_path") or "").strip()
    default_immutables = list(raw.get("immutable_paths") or [])
    default_deny = list(raw.get("deny_edit_paths") or [])
    default_max_memory_mb = normalize_memory_limit_mb(raw.get("max_memory_mb"), default=DEFAULT_SUBAGENT_MEMORY_MB)

    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise OrchestrationError("Plan JSON requires a non-empty 'tasks' array")

    nodes: list[TaskNode] = []
    for item in raw_tasks:
        if not isinstance(item, Mapping):
            raise OrchestrationError("Each entry in 'tasks' must be an object")
        spec_dict = dict(item)
        if not spec_dict.get("caller_thread_id") and default_caller:
            spec_dict["caller_thread_id"] = default_caller
        if not spec_dict.get("repo_path") and default_repo:
            spec_dict["repo_path"] = default_repo
        if spec_dict.get("max_memory_mb") in (None, ""):
            spec_dict["max_memory_mb"] = default_max_memory_mb
        if default_immutables:
            spec_dict["immutable_paths"] = list(
                dict.fromkeys([*default_immutables, *(spec_dict.get("immutable_paths") or [])])
            )
        if default_deny:
            spec_dict["deny_edit_paths"] = list(
                dict.fromkeys([*default_deny, *(spec_dict.get("deny_edit_paths") or [])])
            )
        spec = TaskSpec.from_dict(spec_dict)
        deps = tuple(str(d).strip() for d in (item.get("depends_on") or ()) if str(d).strip())
        max_retries = int(item.get("max_retries", 1))
        nodes.append(TaskNode(spec=spec, depends_on=deps, max_retries=max_retries))

    validate_dag(nodes)
    meta = {
        "run_id": str(raw.get("run_id") or "").strip(),
        "caller_thread_id": default_caller or nodes[0].spec.caller_thread_id,
        "repo_path": default_repo or next((n.spec.repo_path for n in nodes if n.spec.repo_path), ""),
        "target_branch": str(raw.get("target_branch") or "main").strip(),
        "max_concurrency": int(raw.get("max_concurrency") or 4),
        "max_memory_mb": default_max_memory_mb,
        "immutable_paths": tuple(default_immutables),
        "deny_edit_paths": tuple(default_deny),
        "validate_cmd": raw.get("validate_cmd"),
        "require_checker": bool(raw.get("require_checker", False)),
        "maker_provider": str(raw.get("maker_provider") or "gemini").strip(),
        "loop_env": dict(raw.get("loop_env") or {}),
    }
    return meta, nodes


def list_recent_runs(db_path: Path, limit: int = 20) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    OrchestrationLedger(db_path)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT run_id, caller_thread_id, repo_path, status, waves_executed, final_head, started_at, finished_at
            FROM superagent_runs
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _dry_run_dispatcher(spec: TaskSpec, prompt: str) -> str:
    payload = {
        "task_id": spec.task_id,
        "status": "completed",
        "summary": f"[dry-run] {spec.title} ({spec.role}/{spec.mode})",
        "changed_files": [],
        "evidence": ["dry-run"],
        "blocker": "",
    }
    return f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SuperAgent DAG Orchestrator CLI")
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help="Path to SuperAgent SQLite state/ledger database",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate a JSON plan file and its DAG")
    p_val.add_argument("--plan", required=True, help="Path to plan JSON file")

    p_run = sub.add_parser("run", help="Execute a SuperAgent JSON plan")
    p_run.add_argument("--plan", required=True, help="Path to plan JSON file")
    p_run.add_argument("--dry-run", action="store_true", help="Simulate workers without calling T3 MCP")
    p_run.add_argument("--t3-state", default="", help="Optional override path to t3-acp-mcp.json")
    p_run.add_argument("--worktree-root", default="", help="Optional override worktree root directory")

    p_stat = sub.add_parser("status", help="Inspect a specific run from the SQLite ledger")
    p_stat.add_argument("--run-id", required=True, help="Run ID to inspect")

    p_list = sub.add_parser("list-runs", help="List recent SuperAgent runs")
    p_list.add_argument("--limit", type=int, default=20)

    p_claims = sub.add_parser("claims", help="List active SQLite file_scope claims")
    p_claims.add_argument("--repo", default="", help="Optional repo path filter")

    p_gc = sub.add_parser("gc", help="Garbage-collect expired SuperAgent worktrees/runs and discarded Gemini sessions")
    p_gc.add_argument("--apply", action="store_true", help="Actually execute deletions (default is dry-run)")
    p_gc.add_argument("--hours", type=float, default=24.0, help="Min age in hours for discarded Gemini sessions")
    p_gc.add_argument("--support-dir", default=str(DEFAULT_SUPPORT_DIR), help="Bridge Application Support dir")

    p_trace = sub.add_parser("trace", help="Export Agent Trace (JSON + Markdown) for a run_id or gemini binding_id")
    p_trace.add_argument("--id", required=True, help="SuperAgent run_id or Gemini binding_id")
    p_trace.add_argument("--support-dir", default=str(DEFAULT_SUPPORT_DIR), help="Bridge Application Support dir")
    p_trace.add_argument("--markdown", action="store_true", help="Print compact Markdown trace card for T3 Code")

    args = parser.parse_args(argv)
    db_path = Path(args.db)

    try:
        if args.command == "validate":
            meta, nodes = load_plan_file(args.plan)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "tasks": len(nodes),
                        "caller_thread_id": meta["caller_thread_id"],
                        "task_ids": [n.spec.task_id for n in nodes],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "run":
            meta, nodes = load_plan_file(args.plan)
            if args.dry_run:
                dispatcher = _dry_run_dispatcher
                # Keep dry-run strictly non-mutating even if tasks declare write_isolated
                safe_nodes = [
                    TaskNode(
                        spec=TaskSpec.from_dict({**n.spec.to_dict(), "mode": "read_only"}),
                        depends_on=n.depends_on,
                        max_retries=n.max_retries,
                    )
                    for n in nodes
                ]
                nodes = safe_nodes
            else:
                dispatcher = T3McpDispatcher(state_path=args.t3_state or None)

            orch = SuperAgentOrchestrator(
                dispatcher,
                db_path=db_path,
                max_concurrency=meta["max_concurrency"],
                max_memory_mb=meta["max_memory_mb"],
                loop_env=meta["loop_env"],
                worktree_root=args.worktree_root or None,
            )
            res = orch.run(
                nodes,
                run_id=meta["run_id"],
                repo_path=meta["repo_path"],
                target_branch=meta["target_branch"],
                immutable_paths=meta["immutable_paths"],
                deny_edit_paths=meta["deny_edit_paths"],
                validate_cmd=None if args.dry_run else meta["validate_cmd"],
                require_checker=meta["require_checker"],
                maker_provider=meta["maker_provider"],
            )
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.status == "completed" else 1

        if args.command == "status":
            ledger = OrchestrationLedger(db_path)
            data = ledger.get_run(args.run_id)
            if not data:
                print(json.dumps({"error": f"run_id not found: {args.run_id}"}), file=sys.stderr)
                return 2
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "list-runs":
            print(json.dumps({"runs": list_recent_runs(db_path, args.limit)}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "claims":
            store = PathClaimStore(db_path)
            claims = store.list_active_claims(args.repo or None)
            print(json.dumps({"claims": claims}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "gc":
            sup = Path(args.support_dir)
            traces_dir = sup / "traces"
            sa = gc_superagent(db_path, dry_run=not args.apply, traces_dir=traces_dir)
            gs = gc_gemini_sessions(
                sup,
                dry_run=not args.apply,
                max_age_hours=args.hours,
                traces_dir=traces_dir,
            )
            print(json.dumps({"superagent": sa.to_dict(), "gemini_sessions": gs.to_dict()}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "trace":
            sup = Path(args.support_dir)
            traces_dir = sup / "traces"
            trace, out_path = export_run_trace(db_path, args.id, traces_dir=traces_dir)
            if trace is None:
                trace, out_path = export_gemini_session_trace(sup / "tasks.sqlite3", args.id, traces_dir=traces_dir)
            if trace is None:
                print(json.dumps({"error": f"No run or Gemini session found for {args.id}"}), file=sys.stderr)
                return 2
            if args.markdown:
                print(format_trace_markdown(trace, archive_path=out_path))
            else:
                print(json.dumps({"archive_path": str(out_path), "trace": trace}, ensure_ascii=False, indent=2))
            return 0

    except (ContractError, OrchestrationError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
