"""SuperAgent slash command (/superagent) and composable command/skill engine.

Registers `/superagent` in ACP's available commands and provides a single
deterministic composition pass (`compose_slash_message`) supporting:

1. Local zero-token control commands:
   - `/superagent status <run_id>`
   - `/superagent list [N]`
   - `/superagent claims [repo]`
   - `/superagent help`
2. Standalone SuperAgent fan-out:
   - `/superagent [--mode read_only|write_isolated] [--concurrency N] [--checker] [--model M] <objective>`
3. Composition with Skills (`+<skill>`, `/<skill>`, or `$<skill>`):
   - `/superagent +find-bugs +apple-design <objective>`
   - `/find-bugs +apple-design <objective>` (multi-skill chaining without `/superagent`)
4. Composition with built-in commands (`/goal`, `/handoff`) in EITHER order:
   - `/superagent +goal [--verify "<cmd>"] [+skill ...] <objective>`
   - `/goal [--verify "<cmd>"] /superagent [+skill ...] <objective>`
   - `/goal [--verify "<cmd>"] /<skill> [+skill ...] <objective>`
   - `/superagent +handoff [node] [+skill ...] <objective>`
   - `/handoff [node] /superagent [+skill ...] <objective>`
5. Multi-stage pipeline operator (`->`):
   - `/superagent /find-bugs -> /code-simplifier -> --checker <objective>`
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
from typing import Any, Callable, Mapping

import acp_goal
from superagent_contract import DEEMAC_WORKER_MODEL, is_deemac_node
from superagent_gc import (
    DEFAULT_SUPPORT_DIR,
    export_gemini_session_trace,
    export_run_trace,
    format_trace_markdown,
    gc_gemini_sessions,
    gc_superagent,
)
from superagent_memguard import (
    DEFAULT_SUBAGENT_MEMORY_MB,
    MEMGUARD_INSTALL_PATH,
    compute_heap_cap_mb,
    normalize_memory_limit_mb,
)
from superagent_orchestrator import OrchestrationLedger
from superagent_worktree import PathClaimStore


DEFAULT_WORKER_PROVIDER = "gemini-desktop-bridge"
DEFAULT_WORKER_MODEL = "gemini-8b0ee5cabd04d5ba"  # Gemini 4 Hydrogen
DEFAULT_WORKER_LABEL = "Gemini 4 Hydrogen"
DEEMAC_WORKER_LABEL = "Gemini 4 Neon"

DEFAULT_CHECKER_PROVIDER = "magpie-codex"
DEFAULT_CHECKER_MODEL = "vps/codex/gpt-6.3-astra"  # GPT-6.3 Astra
DEFAULT_CHECKER_REASONING_EFFORT = "high"
DEFAULT_CHECKER_LABEL = "GPT-6.3 Astra (high)"


def _default_worker_target(*, node: str = "") -> tuple[str, str, str]:
    provider = os.environ.get("SUPERAGENT_DEFAULT_PROVIDER", "").strip() or DEFAULT_WORKER_PROVIDER
    env_model = os.environ.get("SUPERAGENT_DEFAULT_MODEL", "").strip()
    if env_model:
        label = DEEMAC_WORKER_LABEL if env_model == DEEMAC_WORKER_MODEL else DEFAULT_WORKER_LABEL
        return provider, env_model, label
    if is_deemac_node(node):
        return provider, DEEMAC_WORKER_MODEL, DEEMAC_WORKER_LABEL
    return provider, DEFAULT_WORKER_MODEL, DEFAULT_WORKER_LABEL


def _default_checker_target() -> tuple[str, str, str]:
    provider = os.environ.get("SUPERAGENT_CHECKER_PROVIDER", "").strip() or DEFAULT_CHECKER_PROVIDER
    model = os.environ.get("SUPERAGENT_CHECKER_MODEL", "").strip() or DEFAULT_CHECKER_MODEL
    effort = (
        os.environ.get("SUPERAGENT_CHECKER_REASONING_EFFORT", "").strip()
        or DEFAULT_CHECKER_REASONING_EFFORT
    )
    return provider, model, effort


SUPERAGENT_COMMAND = {
    "name": "superagent",
    "description": "多 Agent 并发编排（默认 Hydrogen，deemac 默认 Neon，可选 --checker 启用 Astra High；内置 uiloop / bugloop / e2eloop 闭环子命令，默认并发上限 3）",
    "input": {
        "hint": "uiloop [proto|prod] <目标> | bugloop <目标> | e2eloop [smoke|full] [备注] | [+goal --verify \"...\"] [+skill] [--concurrency 3] [--checker] <目标> | gc | trace | status | list | claims"
    },
}

DEFAULT_SUPERAGENT_DB = (
    Path.home()
    / "Library"
    / "Application Support"
    / "Gemini Desktop Bridge"
    / "superagent.db"
)

_BUILTINS = frozenset({"sync", "goal", "handoff", "superagent"})
_CONTROL_SUBCMDS = frozenset({"status", "list", "claims", "gc", "trace", "help"})
_KNOWN_NODES = frozenset({"deemac", "lamac", "win-mac"})

DEFAULT_LOOP_CONCURRENCY = 3

_LOOP_PRESETS: dict[str, dict[str, Any]] = {
    "uiloop:proto": {
        "label": "UI Loop · Stage 1 原型打磨（Short Spec + 查站偷师 → 交互 HTML 原型）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "python3 scripts/loop-ui-gate.py --phase prototype",
        "default_skills": ("extract-taste", "baseline-ui", "impeccable"),
        "max_iterations": 5,
        "max_stagnant": 2,
        "default_objective": "按 .codex/loops/ui-polish-prototype/objective.md 执行 Stage 1 原型闭环，产出 Short Spec、参考站提取与全状态可交互 HTML 原型并生成待审批清单。",
        "done_criteria": (
            "生产路径 (`app/`、`lib/`、`server/`) 零修改；`taste/<feature>/spec.md`（<=40非空行含 Why/Non-Goals/Tesler/Reuse）、"
            "`sources.md`（>=2 URL）与含 `data-preview-state` 边缘态切换的 `public/preview-<feature>.html` 全部通过 `loop-ui-gate.py --phase prototype`；"
            "生成 `state/approval.pending.json` 后停止并等待人工 `approve-ui`。"
        ),
        "stop_criteria": "触碰生产目录立即熔断；连续 2 轮无新进展或超过 5 轮自动写 `RALPH-BLOCKED.md` 停止。",
    },
    "uiloop:prod": {
        "label": "UI Loop · Stage 2 生产接入（1-to-1 对齐 + 真后端联通 + 全视口 QA）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "python3 scripts/loop-ui-gate.py --phase prod && npm run check && npm run qa:ui",
        "default_skills": ("apple-design", "emil-design-eng", "web-design-guidelines", "craft-review", "break-ui"),
        "max_iterations": 8,
        "max_stagnant": 2,
        "default_objective": "按 .codex/loops/ui-polish-prod/objective.md 将已拍板原型 1-to-1 接入生产组件，核验真实 Go 后端联通、全视口适配与 Checker 三维评分卡。",
        "done_criteria": (
            "`.codex/loops/ui-polish-prod/approval.json` 有效（严禁 `QI_UI_QUICK=1`）；`npm run check` 与全视口 `npm run qa:ui` 0 违规；"
            "具备真实 Go 后端联通与 `<400ms` 感知响应证据；Checker 三维评分卡（Craft & Motion / Usability & Cognition / System & Shipping）0 个 P0；输出 Tailscale 验收链接与局部前后对比 HTML。"
        ),
        "stop_criteria": "缺少有效 `approval.json` 立即阻塞；连续 2 轮无进展或超过 8 轮自动写 `RALPH-BLOCKED.md` 停止。",
    },
    "bugloop": {
        "label": "Bug Loop · 定向根因排查 + 同类扫雷 + 回归单测闭环",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && (cd server && go test ./internal/app/...)",
        "default_skills": ("find-bugs", "matt-diagnosing-bugs", "matt-tdd", "differential-review", "verification-before-completion"),
        "max_iterations": 6,
        "max_stagnant": 2,
        "default_objective": "复现目标问题并定位第一性原理根因，先补失败回归测试再最小根治，完成全仓同类问题扫雷并由独立 Checker 复核。",
        "done_criteria": (
            "复现用例先红后绿（附新增防回归单测/断言）；完成全仓同类扫雷；`--verify` 全套测试与类型检查退出码为 0；"
            "独立 Checker（`find-bugs` + `differential-review`）审定 0 个 P0/P1 且未弱化既有测试。"
        ),
        "stop_criteria": "连续 2 轮同错无收敛、超过 6 轮、缺少复现样本或试图修改/删减既有断言时立即停止并写 `RALPH-BLOCKED.md`。",
    },
    "e2eloop:smoke": {
        "label": "E2E Loop · 学生全链路冒烟自测与自修闭环（scope: smoke · 15 条 ★ + 16 条 Blurt）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && (cd server && go test ./internal/app/...) && python3 scripts/loop-e2e-gate.py",
        "default_skills": ("ego-browser", "dogfood", "matt-diagnosing-bugs", "differential-review", "verification-before-completion"),
        "max_iterations": 10,
        "max_stagnant": 3,
        "default_objective": "scope: smoke | 按 .codex/loops/e2e-student/objective.md 分片并行执行核心 15 条 ★ 用例、按钮调用链审计（button-flow-ledger.md）与 16 条 Blurt 历史回归，按目录锁并行根治全部 P0/P1 并更新 4 本台账。",
        "done_criteria": (
            "`loop-e2e-gate.py` 全绿（4 本台账无占位符、证据文件真实非空、零明文密钥）；`e2e-report.md` 覆盖 `>= 15` 且 `FAIL=0`；"
            "`bug-ledger.md` 范围内 `P0/P1=0`（每条 `FIXED` 含同类扫雷与回归测试路径）；`button-flow-ledger.md` 无 `DEAD_CLICK_FAIL`；`blurt-regression-ledger.md` 16/16 全绿。"
        ),
        "stop_criteria": "外部服务/测试账号/PDF 样本缺失时如实写 `RALPH-BLOCKED.md`（严禁伪造通过）；连续 3 轮无进展或超过 10 轮自动熔断。",
    },
    "e2eloop:full": {
        "label": "E2E Loop · 发版前全量学生端 E2E 自测与自修闭环（scope: full · 36 条 M1–M8 + 16 条 Blurt）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && (cd server && go test ./internal/app/...) && python3 scripts/loop-e2e-gate.py",
        "default_skills": ("ego-browser", "dogfood", "break-ui", "matt-diagnosing-bugs", "differential-review", "find-bugs", "verification-before-completion"),
        "max_iterations": 10,
        "max_stagnant": 3,
        "default_objective": "scope: full | 按 .codex/loops/e2e-student/objective.md 分片并行执行 M1–M8 全量 36 条用例、按钮调用链审计与 16 条 Blurt 回归，彻底清零 P0/P1 并完成 1440/820/390 三端回查。",
        "done_criteria": (
            "`loop-e2e-gate.py` 全绿（4 本台账无占位符、证据文件真实非空、零明文密钥）；`e2e-report.md` 覆盖 `>= 36` 且 `FAIL=0`；"
            "`bug-ledger.md` 范围内 `P0/P1=0`；`button-flow-ledger.md` 无 `DEAD_CLICK_FAIL`；`blurt-regression-ledger.md` 16/16 全绿；1440/820/390 三端无连带退化。"
        ),
        "stop_criteria": "外部服务/测试账号/PDF 样本缺失时如实写 `RALPH-BLOCKED.md`（严禁伪造通过）；连续 3 轮无进展或超过 10 轮自动熔断。",
    },
}


def parse_superagent_control(text: str) -> tuple[str, str] | None:
    """Parse immediate zero-token `/superagent` control subcommands."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.lower() == "/superagent":
        return ("help", "")
    m = re.match(r"^/superagent(?:\s+(.*))?$", stripped, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return ("help", "")
    tokens = rest.split(None, 1)
    head = tokens[0].lower()
    arg = tokens[1].strip() if len(tokens) > 1 else ""
    if head in _CONTROL_SUBCMDS:
        return (head, arg)
    return None


def handle_superagent_control(
    cmd: str,
    arg: str,
    *,
    db_path: Path | str = DEFAULT_SUPERAGENT_DB,
    support_dir: Path | str = DEFAULT_SUPPORT_DIR,
    protected_bindings: tuple[str, ...] = (),
) -> str:
    """Execute a local zero-token `/superagent` control command and return Markdown text."""
    db = Path(db_path)
    sup = Path(support_dir)
    if cmd == "help":
        w_prov, w_model, w_label = _default_worker_target()
        c_prov, c_model, c_effort = _default_checker_target()
        return (
            "### `/superagent` 用法与复合语法\n\n"
            "- **内置闭环子命令（默认 `--mode write_isolated --concurrency 3 --checker` + 自动挂载 `+goal --verify`）**：\n"
            "  - `/superagent uiloop [proto|prod] [flags] <目标>`：UI 原型拍板（默认 `proto`，上限 5 轮）或生产 1-to-1 接入（`prod`，上限 8 轮）\n"
            "  - `/superagent bugloop [flags] <目标>`：定向根因排查 + 先红后绿回归单测 + 同类扫雷（上限 6 轮）\n"
            "  - `/superagent e2eloop [smoke|full] [flags] [备注]`：学生全链路 E2E 自测与自修（默认 `smoke` 15 条 ★ + 16 条 Blurt；`full` 36 条 M1–M8，上限 10 轮）\n"
            "- **通用并发编排**：`/superagent [--mode read_only|write_isolated] [--concurrency 4] [--max-memory-mb 1024] [--model M] [--checker] <任务目标>`\n"
            f"- **默认模型策略**：当前节点 Worker 默认 `{w_label}`（`{w_prov}` / `{w_model}`；`deemac` 默认 `{DEEMAC_WORKER_LABEL}` / `{DEEMAC_WORKER_MODEL}`，其他节点默认 `{DEFAULT_WORKER_LABEL}` / `{DEFAULT_WORKER_MODEL}`，均可用 `--model M` 覆盖）；加 `--checker` 时可选启用独立复核审查，默认 `{DEFAULT_CHECKER_LABEL}`（`{c_prov}` / `{c_model}` · `reasoningEffort={c_effort}`）\n"
            "- **复合 Skill**：`/superagent +find-bugs +apple-design <目标>`（也支持 `/find-bugs +apple-design <目标>` 多 Skill 串联）\n"
            "- **复合 `/goal`（跨轮硬验收）**：`/superagent +goal --verify \"<cmd>\" +find-bugs <目标>` 或 `/goal --verify \"<cmd>\" /superagent <目标>`\n"
            "- **复合 `/handoff`（干净会话转交）**：`/superagent +handoff [deemac|win-mac|lamac] +find-bugs <目标>` 或 `/handoff [node] /superagent <目标>`\n"
            "- **多阶段流水线（`->`）**：`/superagent /find-bugs -> /code-simplifier -> --checker <目标>`\n"
            "- **台账与租约巡检（0 Token）**：`/superagent list [N]` · `/superagent status <run_id>` · `/superagent claims [repo]`\n"
            "- **回收与 Trace 归档（0 Token）**：`/superagent gc [--apply] [--hours 24]` · `/superagent trace <run_id|binding_id>`"
        )

    if cmd == "list":
        limit = 10
        if arg.isdigit():
            limit = max(1, min(int(arg), 50))
        if not db.exists():
            return "当前尚无 SuperAgent 运行记录（SQLite 台账尚未创建）。"
        OrchestrationLedger(db)
        conn = sqlite3.connect(str(db), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT run_id, status, waves_executed, caller_thread_id, final_head "
                "FROM superagent_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return "当前尚无 SuperAgent 运行记录。"
        lines = [f"### 最近 {len(rows)} 次 SuperAgent 运行台账", ""]
        for r in rows:
            head = f"`{r['final_head'][:8]}`" if r["final_head"] else "-"
            lines.append(
                f"- `{r['run_id']}` | 状态：**{r['status']}** | 波次：{r['waves_executed']} | HEAD：{head} | 父线程：`{r['caller_thread_id']}`"
            )
        return "\n".join(lines)

    if cmd == "status":
        run_id = arg.strip()
        if not run_id:
            return "用法：`/superagent status <run_id>`（可先用 `/superagent list` 查看 run_id）。"
        if not db.exists():
            return f"未找到运行记录 `{run_id}`（台账文件不存在）。"
        data = OrchestrationLedger(db).get_run(run_id)
        if not data:
            return f"未找到运行记录 `{run_id}`。"
        lines = [
            f"### SuperAgent Run `{data['run_id']}`",
            f"- 状态：**{data['status']}** | 波次：{data['waves_executed']} | 父线程：`{data['caller_thread_id']}`",
        ]
        if data.get("final_head"):
            lines.append(f"- 最终 HEAD：`{data['final_head']}`")
        tasks = data.get("tasks") or []
        if tasks:
            lines.append("")
            for t in tasks:
                commit = f" · commit `{t['merged_commit'][:8]}`" if t.get("merged_commit") else ""
                err = f" · 原因：{t['error']}" if t.get("error") else ""
                lines.append(
                    f"- `{t['task_id']}`：**{t['status']}**（{t['provider']}/{t['model']} · {t['mode']} · {t['attempts']}次 · {t['duration_sec']:.1f}s{commit}{err}）"
                )
        return "\n".join(lines)

    if cmd == "claims":
        if not db.exists():
            return "当前无活跃的 `file_scope` 路径租约。"
        claims = PathClaimStore(db).list_active_claims(arg.strip() or None)
        if not claims:
            return "当前无活跃的 `file_scope` 路径租约。"
        lines = [f"### 活跃路径租约（{len(claims)} 条）", ""]
        for c in claims:
            lines.append(f"- `{c['task_id']}` 锁定 `{c['pattern']}`（仓库：`{c['repo_path']}`）")
        return "\n".join(lines)

    if cmd == "gc":
        tokens = arg.split()
        apply_gc = "--apply" in tokens
        max_age_hours = 24.0
        for idx, tok in enumerate(tokens):
            if tok == "--hours" and idx + 1 < len(tokens):
                try:
                    max_age_hours = max(0.0, float(tokens[idx + 1]))
                except ValueError:
                    pass
            elif tok.startswith("--hours="):
                try:
                    max_age_hours = max(0.0, float(tok.split("=", 1)[1]))
                except ValueError:
                    pass
        traces_dir = sup / "traces"
        sa_rep = gc_superagent(db, dry_run=not apply_gc, traces_dir=traces_dir)
        gs_rep = gc_gemini_sessions(
            sup,
            dry_run=not apply_gc,
            max_age_hours=max_age_hours,
            protected_bindings=protected_bindings,
            traces_dir=traces_dir,
        )
        mode_label = "已执行回收（含删除前 Trace 归档）" if apply_gc else "干跑预览（加 `--apply` 才会真正删除）"
        lines = [
            f"### 🧹 SuperAgent & 废弃 Gemini 会话回收 · {mode_label}",
            f"- **SuperAgent 回收**：过期租约 `{sa_rep.expired_claims_removed}` 条 · 过期 Worktree `{len(sa_rep.worktrees_removed)}` 个 · 临时分支 `{len(sa_rep.branches_deleted)}` 条 · 归档清理旧 Run `{len(sa_rep.runs_archived_and_pruned)}` 条",
            f"- **废弃 Gemini 会话（>{max_age_hours:g}h 且非活跃）**：待删/已删绑定 `{len(gs_rep.deleted_bindings)}` 个 · 任务记录 `{gs_rep.deleted_tasks}` 条 · 状态事件 `{gs_rep.deleted_events}` 条 · 残留 `.sync.lock` `{len(gs_rep.deleted_lock_files)}` 个 · 过期子线程 MCP 令牌 `{gs_rep.pruned_delegated_mcp_tokens}` 条（已跳过活跃/受保护会话 `{gs_rep.skipped_active_bindings}` 个）",
        ]
        if apply_gc and gs_rep.archived_trace_files:
            lines.append(f"- **删除前已归档 Agent Trace**：`{len(gs_rep.archived_trace_files)}` 份 → `{traces_dir / 'sessions'}`")
        all_errs = [*sa_rep.errors, *gs_rep.errors]
        if all_errs:
            lines.append(f"- ⚠️ 部分项清理异常：{'; '.join(all_errs[:5])}")
        return "\n".join(lines)

    if cmd == "trace":
        target_id = arg.strip()
        if not target_id:
            return "用法：`/superagent trace <run_id|gemini-binding-id>`（将 Agent Trace 导出归档并输出到当前 T3 线程永久保存）。"
        traces_dir = sup / "traces"
        trace, out_path = export_run_trace(db, target_id, traces_dir=traces_dir)
        if trace is None:
            trace, out_path = export_gemini_session_trace(sup / "tasks.sqlite3", target_id, traces_dir=traces_dir)
        if trace is None:
            return f"未找到 `{target_id}` 对应的 SuperAgent Run 或 Gemini Session 记录。"
        return format_trace_markdown(trace, archive_path=out_path)

    return f"未知 `/superagent` 子命令：`{cmd}`。发送 `/superagent help` 查看用法。"


def _split_leading_tokens(text: str) -> list[str]:
    """Tokenize leading flags/modifiers while keeping quoted strings intact."""
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _extract_leading_skill_chain(
    text: str,
    skill_map: Mapping[str, Path],
) -> tuple[list[tuple[str, Path]], str]:
    """Extract leading `/skill`, `+skill`, or `$skill` tokens that exist in ``skill_map``."""
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    remaining = text.lstrip()

    while remaining:
        m = re.match(r"^([/+$])([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?:\s+|$)", remaining)
        if not m:
            break
        prefix, name = m.group(1), m.group(2)
        if name in _BUILTINS:
            break
        skill_md = skill_map.get(name)
        if skill_md is None:
            # Only consume unknown tokens if we haven't matched a skill; stop at prose
            break
        if name not in seen:
            seen.add(name)
            found.append((name, skill_md))
        remaining = remaining[m.end():].lstrip()

    return found, remaining


_VERIFY_ESCAPED_RE = re.compile(
    r"""^\s*--verify(?:=|\s+)(?:"((?:\\.|[^"\\])+)"|'((?:\\.|[^'\\])+)'|(\S+))\s*([\s\S]*)$"""
)


def _extract_verify_flag(text: str) -> tuple[str, str]:
    """Extract optional leading `--verify` flag, supporting escaped quotes inside quoted values."""
    if not isinstance(text, str):
        return ("", "")
    m = _VERIFY_ESCAPED_RE.match(text)
    if not m:
        return acp_goal.extract_verify_flag(text)
    if m.group(1) is not None:
        cmd = m.group(1).replace(r'\"', '"').replace(r"\\", "\\")
    elif m.group(2) is not None:
        cmd = m.group(2).replace(r"\'", "'").replace(r"\\", "\\")
    else:
        cmd = m.group(3) or ""
    return (cmd.strip(), (m.group(4) or "").strip())


def _format_verify_flag(cmd: str | None) -> str:
    """Format a `--verify` flag so it survives re-parsing by `acp_goal._VERIFY_FLAG_RE`."""
    c = (cmd or "").strip()
    if not c:
        return ""
    if '"' not in c:
        return f'--verify "{c}" '
    if "'" not in c:
        return f"--verify '{c}' "
    escaped = c.replace("\\", "\\\\").replace('"', '\\"')
    return f'--verify "{escaped}" '


def _extract_loop_preset(body: str) -> tuple[str | None, str]:
    """Detect leading `uiloop [proto|prod]`, `bugloop`, or `e2eloop [smoke|full]` subcommand."""
    rem = body.lstrip()
    m = re.match(r"^(uiloop|bugloop|e2eloop)(?:\s+(.*))?$", rem, re.IGNORECASE | re.DOTALL)
    if not m:
        return None, body
    head = m.group(1).lower()
    tail = (m.group(2) or "").lstrip()
    if head == "uiloop":
        m_stage = re.match(r"^(proto|prototype|prod|production)(?:\s+(.*))?$", tail, re.IGNORECASE | re.DOTALL)
        if m_stage:
            stage_raw = m_stage.group(1).lower()
            stage = "prod" if stage_raw.startswith("prod") else "proto"
            return f"uiloop:{stage}", (m_stage.group(2) or "").lstrip()
        return "uiloop:proto", tail
    if head == "e2eloop":
        m_scope = re.match(r"^(smoke|full)(?:\s+(.*))?$", tail, re.IGNORECASE | re.DOTALL)
        if m_scope:
            return f"e2eloop:{m_scope.group(1).lower()}", (m_scope.group(2) or "").lstrip()
        return "e2eloop:smoke", tail
    return "bugloop", tail


def _parse_superagent_directive(
    body: str,
    skill_map: Mapping[str, Path],
) -> dict[str, Any]:
    """Parse flags, loop presets, skills, +goal/+handoff modifiers, and `->` pipeline stages after `/superagent`."""
    preset_key, body_after_preset = _extract_loop_preset(body.strip())
    preset = _LOOP_PRESETS.get(preset_key) if preset_key else None

    mode = str(preset["mode"]) if preset else "auto"
    concurrency = int(preset["concurrency"]) if preset else 4
    max_memory_mb = DEFAULT_SUBAGENT_MEMORY_MB
    require_checker = bool(preset["require_checker"]) if preset else False
    model = ""
    compose_goal = bool(preset)
    verify_cmd: str | None = str(preset["verify_cmd"]) if preset else None
    compose_handoff = False
    handoff_node = ""
    skills: list[tuple[str, Path]] = []
    seen_skills: set[str] = set()
    stages: list[dict[str, Any]] = []

    def _add_skill(name: str) -> bool:
        md = skill_map.get(name)
        if md is None:
            return False
        if name not in seen_skills:
            seen_skills.add(name)
            skills.append((name, md))
        return True

    if preset:
        for sname in preset.get("default_skills", ()):
            _add_skill(sname)

    # First extract `--verify "..."` if present anywhere before objective so shlex preserves quotes
    vcmd, cleaned = _extract_verify_flag(body_after_preset.strip())
    if vcmd:
        verify_cmd = vcmd
        compose_goal = True

    # Parse leading modifiers/flags BEFORE checking for `->` pipeline stages
    rem = cleaned.lstrip()
    while rem:
        if rem.startswith("--verify"):
            vc, next_rem = _extract_verify_flag(rem)
            if vc:
                verify_cmd = vc
                compose_goal = True
                rem = next_rem.lstrip()
                continue
        if rem.startswith("+goal") and (len(rem) == 5 or rem[5].isspace()):
            compose_goal = True
            rem = rem[5:].lstrip()
            continue
        if rem.startswith("+handoff") and (len(rem) == 8 or rem[8].isspace()):
            compose_handoff = True
            rem = rem[8:].lstrip()
            nm = re.match(r"^(deemac|lamac|win-mac)(?:\s+|$)", rem, re.IGNORECASE)
            if nm:
                handoff_node = nm.group(1).lower()
                rem = rem[nm.end():].lstrip()
            continue
        if rem.startswith("--checker") and (len(rem) == 9 or rem[9].isspace()):
            # Avoid consuming `--checker` if it starts a pipeline like `--checker -> /skill`
            if re.match(r"^--checker\s*->", rem):
                break
            require_checker = True
            rem = rem[9:].lstrip()
            continue
        m_mode = re.match(r"^--mode(?:=|\s+)(read_only|write_isolated)(?:\s+|$)", rem)
        if m_mode:
            mode = m_mode.group(1)
            rem = rem[m_mode.end():].lstrip()
            continue
        m_conc = re.match(r"^--concurrency(?:=|\s+)(\d+)(?:\s+|$)", rem)
        if m_conc:
            concurrency = max(1, min(int(m_conc.group(1)), 8))
            rem = rem[m_conc.end():].lstrip()
            continue
        m_mem = re.match(r"^--max-memory-mb(?:=|\s+)(\d+)(?:\s+|$)", rem)
        if m_mem:
            try:
                max_memory_mb = normalize_memory_limit_mb(int(m_mem.group(1)))
            except ValueError:
                max_memory_mb = DEFAULT_SUBAGENT_MEMORY_MB
            rem = rem[m_mem.end():].lstrip()
            continue
        m_model = re.match(r"^--model(?:=|\s+)(\S+)(?:\s+|$)", rem)
        if m_model:
            model = m_model.group(1)
            rem = rem[m_model.end():].lstrip()
            continue
        break

    # Detect multi-stage pipeline syntax: `/skill1 -> /skill2 -> --checker <objective>`
    def _is_pipeline_stage(seg: str) -> bool:
        s_skills, s_rest = _extract_leading_skill_chain(seg, skill_map)
        return bool(s_skills) or s_rest.startswith("--checker")

    if "->" in rem:
        raw_parts = [p.strip() for p in rem.split("->")]
        if (
            len(raw_parts) >= 2
            and _is_pipeline_stage(raw_parts[0])
            and _is_pipeline_stage(raw_parts[1])
        ):
            stage_count = 0
            while stage_count < len(raw_parts) and _is_pipeline_stage(raw_parts[stage_count]):
                stage_count += 1
            stage_parts = raw_parts[:stage_count]
            trailing_parts = raw_parts[stage_count:]
            objective_tail = ""
            for idx, part in enumerate(stage_parts):
                is_last_stage = idx == len(stage_parts) - 1
                part_skills, rest = _extract_leading_skill_chain(part, skill_map)
                stage_checker = False
                if rest.startswith("--checker"):
                    stage_checker = True
                    require_checker = True
                    rest = rest[len("--checker"):].strip()
                for sname, _ in part_skills:
                    _add_skill(sname)
                if is_last_stage:
                    if trailing_parts:
                        objective_tail = (
                            " -> ".join([rest, *trailing_parts])
                            if rest
                            else " -> ".join(trailing_parts)
                        )
                    else:
                        objective_tail = rest
                    stages.append({
                        "index": len(stages) + 1,
                        "skills": [s[0] for s in part_skills],
                        "checker": stage_checker,
                        "note": "",
                    })
                else:
                    stages.append({
                        "index": len(stages) + 1,
                        "skills": [s[0] for s in part_skills],
                        "checker": stage_checker,
                        "note": rest,
                    })
            return {
                "mode": mode,
                "concurrency": concurrency,
                "max_memory_mb": max_memory_mb,
                "require_checker": require_checker,
                "model": model,
                "compose_goal": compose_goal,
                "verify_cmd": verify_cmd,
                "compose_handoff": compose_handoff,
                "handoff_node": handoff_node,
                "skills": skills,
                "stages": stages,
                "loop_preset_key": preset_key,
                "loop_preset": preset,
                "objective": objective_tail or (str(preset["default_objective"]) if preset else ""),
            }

    # Standard leading skill consumption
    while rem:
        m_skill = re.match(r"^([/+$])([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?:\s+|$)", rem)
        if m_skill and m_skill.group(2) not in _BUILTINS and _add_skill(m_skill.group(2)):
            rem = rem[m_skill.end():].lstrip()
            continue
        break

    final_objective = rem.strip()
    if preset:
        if not final_objective:
            final_objective = str(preset["default_objective"])
        elif preset_key and preset_key.startswith("e2eloop:") and not re.search(r"(?i)\bscope\s*:", final_objective):
            scope_name = preset_key.split(":", 1)[1]
            final_objective = f"scope: {scope_name} | {final_objective}"

    return {
        "mode": mode,
        "concurrency": concurrency,
        "max_memory_mb": max_memory_mb,
        "require_checker": require_checker,
        "model": model,
        "compose_goal": compose_goal,
        "verify_cmd": verify_cmd,
        "compose_handoff": compose_handoff,
        "handoff_node": handoff_node,
        "skills": skills,
        "stages": stages,
        "loop_preset_key": preset_key,
        "loop_preset": preset,
        "objective": final_objective,
    }


def _render_superagent_envelope(
    parsed: Mapping[str, Any],
    *,
    caller_thread_id: str = "",
    node: str = "",
) -> str:
    """Build the composed SuperAgent orchestration prompt block."""
    mode = parsed["mode"]
    conc = parsed["concurrency"]
    max_memory_mb = int(parsed.get("max_memory_mb") or DEFAULT_SUBAGENT_MEMORY_MB)
    heap_mb = compute_heap_cap_mb(max_memory_mb)
    checker = parsed["require_checker"]
    model = parsed["model"]
    skills: list[tuple[str, Path]] = list(parsed["skills"])
    stages: list[dict[str, Any]] = list(parsed["stages"])
    objective = str(parsed["objective"] or "").strip()

    lines = [
        "[SuperAgent Orchestration Mode]",
        f"- Parent Caller Thread (PIN THIS): `{caller_thread_id or 'current-top-level-thread'}`",
        f"- Dispatch Tool: Prefer `t3_delegate_batch` (maxConcurrency={conc}, maxMemoryMb={max_memory_mb}, pinned `callerThreadId`) for parallel fan-out so all child subagents attach flatly to the parent thread.",
        f"- Isolation Mode: `{mode}` (`read_only` -> shared checkout; `write_isolated` -> disjoint `file_scope` + `WorktreePool` / `isolation:'worktree'` + serial `MergeQueue` with `git merge-tree` conflict radar & anti-cheat diff guard).",
        (
            f"- Per-Subagent Memory Guard (HARD LIMIT <= {max_memory_mb} MB): Every child subagent prompt MUST enforce minimal RAM usage "
            f"(scoped `rg`/`sed -n` reads, single-worker tests/builds, no idle daemons) and wrap heavy commands with "
            f'`NODE_OPTIONS="--max-old-space-size={heap_mb}" GOMEMLIMIT="{heap_mb}MiB" python3 "{MEMGUARD_INSTALL_PATH}" --limit-mb {max_memory_mb} -- <cmd>`.'
        ),
    ]
    eff_node = str(parsed.get("handoff_node") or node or "").strip()
    default_w_prov, default_w_model, default_w_label = _default_worker_target(node=eff_node)
    chk_prov, chk_model, chk_effort = _default_checker_target()
    if model:
        lines.append(
            f"- Worker Target Model Override: `{model}` (explicit `--model` override; pass in `target` for every child worker)"
        )
    else:
        default_w_target_json = json.dumps(
            {"providerInstanceId": default_w_prov, "model": default_w_model},
            ensure_ascii=False,
        )
        lines.append(
            f"- Default Worker Target: `target={default_w_target_json}` "
            f"({default_w_label}; pass in `target` for child workers unless overridden by `--model`)."
        )
    if checker:
        chk_target_json = json.dumps(
            {
                "providerInstanceId": chk_prov,
                "model": chk_model,
                "options": {"reasoningEffort": chk_effort},
            },
            ensure_ascii=False,
        )
        lines.append(
            f"- Independent Checker Gate: ENABLED — after all worker waves complete/merge, spawn a fresh read-only `review` subagent "
            f"with `target={chk_target_json}` ({DEFAULT_CHECKER_LABEL}) to audit the final diff & evidence before reporting completion."
        )
    if skills:
        lines.append("- Attached Skills (load & pass relevant SKILL.md paths to corresponding workers):")
        for sname, smd in skills:
            lines.append(f"  - `/{sname}`: `{smd}` (dir: `{smd.parent}`)")
    if stages:
        lines.append("- Composed Multi-Stage DAG Pipeline (`->` sequential waves):")
        for st in stages:
            parts = []
            if st["skills"]:
                parts.append("Skills: " + ", ".join(f"`/{s}`" for s in st["skills"]))
            if st["checker"]:
                parts.append(f"Independent Read-Only Checker (`{chk_prov}` / `{chk_model}` · `{chk_effort}`)")
            if st["note"]:
                parts.append(st["note"])
            lines.append(f"  - Wave {st['index']}: {' | '.join(parts) or 'Execute'}")
    lines.append(
        "- Worker Output Contract: Require every child subagent to end with a JSON `ResultEnvelope` (`task_id`, `status`, `summary`, `changed_files`, `evidence`, `blocker`)."
    )
    loop_preset = parsed.get("loop_preset")
    if isinstance(loop_preset, Mapping):
        lines.extend([
            "",
            f"[Loop Preset Contract: {parsed.get('loop_preset_key')}]",
            f"- Preset: {loop_preset['label']}",
            f"- Budget & Stagnation Guard: `max_iterations={loop_preset['max_iterations']}`, `max_stagnant={loop_preset['max_stagnant']}`, `max_concurrency={conc}`",
            f"- Done Criteria (ALL required): {loop_preset['done_criteria']}",
            f"- Stop / Blocked Criteria: {loop_preset['stop_criteria']}",
        ])
    if objective:
        lines.extend(["", "## Objective", objective])
    return "\n".join(lines)


def _render_multi_skill_header(skills: list[tuple[str, Path]], rest: str) -> str:
    if len(skills) == 1:
        name, md = skills[0]
        header = (
            f"[ACP Skill: /{name}] Read and follow the skill instructions in `{md}` "
            f"(skill directory: `{md.parent}`)."
        )
        return f"{header}\n\n{rest}" if rest else header
    lines = ["[ACP Composed Skills] Read and follow ALL attached skill instructions below:"]
    for name, md in skills:
        lines.append(f"- `/{name}`: `{md}` (skill directory: `{md.parent}`)")
    header = "\n".join(lines)
    return f"{header}\n\n{rest}" if rest else header


def compose_slash_message(
    message: str,
    *,
    discover_fn: Callable[[], tuple[list[dict[str, Any]], dict[str, Path]]],
    caller_thread_id: str = "",
    node: str = "",
) -> str:
    """Compose `/superagent`, `/goal`, `/handoff`, and `/<skill>` / `+<skill>` into a unified ACP prompt.

    Returns ``message`` untouched if no SuperAgent or multi-skill composition applies.
    """
    if not isinstance(message, str) or not message.lstrip().startswith("/"):
        return message

    stripped = message.lstrip()

    # Never touch /sync or /superagent control subcommands
    if re.match(r"^/sync(?:\s|$)", stripped, re.IGNORECASE):
        return message
    if parse_superagent_control(stripped) is not None:
        return message

    _, skill_map = discover_fn()

    # Case 1: Leading `/superagent ...`
    m_sa = re.match(r"^/superagent(?:\s+(.*))?$", stripped, re.IGNORECASE | re.DOTALL)
    if m_sa:
        body = (m_sa.group(1) or "").strip()
        parsed = _parse_superagent_directive(body, skill_map)
        rendered = _render_superagent_envelope(parsed, caller_thread_id=caller_thread_id, node=node)
        if parsed["compose_handoff"]:
            prefix = f"/handoff {parsed['handoff_node']} " if parsed["handoff_node"] else "/handoff "
            if parsed["compose_goal"]:
                vflag = _format_verify_flag(parsed["verify_cmd"])
                return f"{prefix}/goal {vflag}{rendered}"
            return f"{prefix}{rendered}"
        if parsed["compose_goal"]:
            vflag = _format_verify_flag(parsed["verify_cmd"])
            return f"/goal {vflag}{rendered}"
        return rendered

    # Case 2: Leading `/goal [--verify "..."] /superagent ...` OR `/goal [--verify "..."] /<skill> [+skill ...]`
    goal_parsed = acp_goal.parse_goal_command(stripped)
    if goal_parsed and goal_parsed[0] == "set":
        gpayload = goal_parsed[1]
        vcmd, obj = _extract_verify_flag(gpayload)
        vflag = _format_verify_flag(vcmd)
        if re.match(r"^/superagent(?:\s+|$)", obj, re.IGNORECASE):
            inner_body = re.sub(r"^/superagent\s*", "", obj, count=1, flags=re.IGNORECASE)
            parsed = _parse_superagent_directive(inner_body, skill_map)
            if vcmd and not parsed["verify_cmd"]:
                parsed["verify_cmd"] = vcmd
            eff_vflag = _format_verify_flag(vcmd or parsed["verify_cmd"])
            rendered = _render_superagent_envelope(parsed, caller_thread_id=caller_thread_id, node=node)
            if parsed["compose_handoff"]:
                ho_prefix = f"/handoff {parsed['handoff_node']} " if parsed["handoff_node"] else "/handoff "
                return f"{ho_prefix}/goal {eff_vflag}{rendered}"
            return f"/goal {eff_vflag}{rendered}"
        skills, rest = _extract_leading_skill_chain(obj, skill_map)
        if skills:
            expanded = _render_multi_skill_header(skills, rest)
            return f"/goal {vflag}{expanded}"
        return message

    # Case 3: Leading `/handoff [node] /superagent ...` OR `/handoff [node] /<skill> [+skill ...]`
    m_ho = re.match(r"^/handoff(?:\s+(.*))?$", stripped, re.IGNORECASE | re.DOTALL)
    if m_ho:
        rest = (m_ho.group(1) or "").strip()
        handoff_node = ""
        nm = re.match(r"^(deemac|lamac|win-mac)(?:\s+(.*))?$", rest, re.IGNORECASE | re.DOTALL)
        if nm:
            handoff_node = nm.group(1).lower()
            rest = (nm.group(2) or "").strip()
        prefix = f"/handoff {handoff_node} " if handoff_node else "/handoff "
        if re.match(r"^/superagent(?:\s+|$)", rest, re.IGNORECASE):
            inner_body = re.sub(r"^/superagent\s*", "", rest, count=1, flags=re.IGNORECASE)
            parsed = _parse_superagent_directive(inner_body, skill_map)
            rendered = _render_superagent_envelope(
                parsed,
                caller_thread_id=caller_thread_id,
                node=handoff_node or node,
            )
            if parsed["compose_goal"]:
                vflag = _format_verify_flag(parsed["verify_cmd"])
                return f"{prefix}/goal {vflag}{rendered}"
            return f"{prefix}{rendered}"
        skills, tail = _extract_leading_skill_chain(rest, skill_map)
        if skills:
            return f"{prefix}{_render_multi_skill_header(skills, tail)}"
        return message

    # Case 4: Multi-skill chain starting with `/<skill> +<skill2> ...`
    skills, rest = _extract_leading_skill_chain(stripped, skill_map)
    if len(skills) >= 2:
        return _render_multi_skill_header(skills, rest)

    return message
