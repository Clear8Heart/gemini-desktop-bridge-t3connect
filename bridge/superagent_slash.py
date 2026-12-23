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
from superagent_contract import DEEMAC_WORKER_MODEL, is_deemac_node, resolve_gemini_tier_model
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
DEFAULT_WORKER_MODEL, DEFAULT_WORKER_LABEL = resolve_gemini_tier_model("fast")
_, DEEMAC_WORKER_LABEL = resolve_gemini_tier_model("deep")

DEFAULT_CHECKER_PROVIDER = "magpie-codex"
DEFAULT_CHECKER_MODEL = "vps/codex/gpt-6.3-astra"  # GPT-6.3 Astra
DEFAULT_CHECKER_REASONING_EFFORT = "high"
DEFAULT_CHECKER_LABEL = "GPT-6.3 Astra (high)"


def _default_worker_target(*, node: str = "") -> tuple[str, str, str]:
    provider = os.environ.get("SUPERAGENT_DEFAULT_PROVIDER", "").strip() or DEFAULT_WORKER_PROVIDER
    fast_slug, fast_label = resolve_gemini_tier_model("fast")
    deep_slug, deep_label = resolve_gemini_tier_model("deep")
    env_model = os.environ.get("SUPERAGENT_DEFAULT_MODEL", "").strip()
    if env_model:
        label = (
            deep_label
            if env_model == deep_slug
            else (fast_label if env_model == fast_slug else env_model)
        )
        return provider, env_model, label
    if is_deemac_node(node):
        return provider, deep_slug, deep_label
    return provider, fast_slug, fast_label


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
    "description": "多 Agent 并发编排（默认动态匹配最新日常模型，deemac 默认 Neon，可选 --checker 启用 Astra High；内置 uiloop / bugloop / e2eloop 闭环子命令，默认并发上限 3）",
    "input": {
        "hint": "uiloop <目标> | bugloop <目标> | e2eloop [smart|smoke|full] [备注] | [+goal --verify \"...\"] [+skill] [--concurrency 3] [--checker] <目标> | gc | trace | status | list | claims"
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
    "uiloop": {
        "label": "UI Loop v1.2 · 全页面与最小组件打磨 + 反偷懒硬门禁视觉验收闭环",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-preflight.mjs . --mode operate --with-skills && node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-gate.mjs .",
        "checklist_path": "/ws/shared/qilaoshi-agent-loops/loops/ui-polish-shared/uiloop-checklist.md",
        "preflight_cmd": "node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-preflight.mjs . --mode operate --with-skills",
        "default_skills": ("impeccable", "baseline-ui", "emil-design-eng", "break-ui"),
        "max_iterations": 10,
        "max_stagnant": 2,
        "default_objective": "按 uiloop-checklist.md 先生成 .uiloop/inventory.json 盘点范围内全部页面与弹窗，逐项完成四层反 AI 味与工程微细节打磨、运行时 DOM 探针落盘（.uiloop/dom-probe.json）、Before/After 与 2× 局部特写单文件报告，以及独立对抗式 Checker 签章回执（.uiloop/checker-verdict.json），通过 uiloop-gate.mjs 硬门禁。",
        "done_criteria": (
            "【唯一总验收标准】范围内每一个页面和每一个最小组件均已盘点建档并全部满足："
            "(1) `uiloop-preflight.mjs` 与项目自带校验 0 个 P0/P1；"
            "(2) `uiloop-gate.mjs` 4 重硬凭证全绿：`.uiloop/inventory.json` 全量盘点、`.uiloop/dom-probe.json`（含 L1-D01~D08 + L3-G01~G05，0 P0/P1 且绑定当前 `codeTreeHash`）、单文件 `uiloop-acceptance-report.html`（晚于最新源码修改、内嵌真图 >= 2×清单数、含 Before/After 与 2× 局部特写 Contact Sheet）、以及独立对抗式 Checker 签章回执 `.uiloop/checker-verdict.json`（`independent: true`、6 栏像素观察零占位、绑定当前 `codeTreeHash`）。"
        ),
        "stop_criteria": "单轮最多修 Top 3-5 项；任一页面或最小组件未达标或 `uiloop-gate.mjs` 未绿前严禁完成；连续 2 轮无收敛或超 10 轮写 `RALPH-BLOCKED.md` 输出 `ESCALATE`。",
    },
    "bugloop": {
        "label": "Bug Loop · 定向根因排查 + 同类扫雷 + 回归单测闭环",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "",
        "auto_detect_verify": True,
        "default_skills": ("find-bugs", "matt-diagnosing-bugs", "matt-tdd", "differential-review", "verification-before-completion"),
        "max_iterations": 6,
        "max_stagnant": 2,
        "default_objective": "复现目标问题并定位第一性原理根因，先补失败回归测试再最小根治，完成全仓同类问题扫雷并由独立 Checker 复核。",
        "done_criteria": (
            "复现用例先红后绿（附新增防回归单测/断言）；完成全仓同类扫雷；"
            "若已绑定 `--verify` 硬验收命令则退出码必须为 0，否则需在目标仓库跑通对应技术栈的单元测试与类型检查；"
            "独立 Checker（`find-bugs` + `differential-review`）审定 0 个 P0/P1 且未弱化既有测试。"
        ),
        "stop_criteria": "连续 2 轮同错无收敛、超过 6 轮、缺少复现样本或试图修改/删减既有断言时立即停止并写 `RALPH-BLOCKED.md`。",
    },
    "e2eloop:smart": {
        "label": "E2E Loop v2 · Diff 感知精准路由快检闭环（scope: smart · 按 git diff 自动收窄模块/画像/探针）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py",
        "default_skills": ("ego-browser", "dogfood", "matt-diagnosing-bugs", "differential-review", "verification-before-completion"),
        "max_iterations": 6,
        "max_stagnant": 2,
        "default_objective": "scope: smart | 先运行 `node /ws/shared/qilaoshi-agent-loops/scripts/diff-smart-scope.mjs --markdown`（或仓库 `scripts/e2e/diff-smart-scope.mjs`）根据当前 git diff 精准路由受影响模块、路由、破坏者画像与 Blurt 探针（仅改样式则聚焦 uiloop 局部裁剪与遮挡/tooltip，改后端/语音则定向跑 5 轮课堂与混沌点击，命中核心设施自动升 full），写入 `state/feedback.md`（`scope: smart`）并完成 Phase A 只读探索 + Phase B 根治与独立 Checker 验收。",
        "done_criteria": (
            "`diff-smart-scope.mjs` 路由命中的模块、路由、画像与 Blurt 探针全部完成真机实测并落盘 `adversarial-findings.md`（P0/P1=0）；"
            "若改动涉及 Go 源码则追加跑通对应 `go test`；`QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py` 全绿且绑定本轮 `code_tree_hash`。"
        ),
        "stop_criteria": "外部服务/测试账号/PDF 样本缺失时如实写 `RALPH-BLOCKED.md`；连续 2 轮无进展或超过 6 轮自动熔断。",
    },
    "e2eloop:smoke": {
        "label": "E2E Loop v2 · 对抗式探索 + Blurt 探针 + 冒烟自修闭环（scope: smoke · 2+ 画像 + 15 ★ + 16 Blurt）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && (cd server && go test ./internal/app/...) && QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py",
        "default_skills": ("ego-browser", "dogfood", "matt-diagnosing-bugs", "differential-review", "verification-before-completion"),
        "max_iterations": 10,
        "max_stagnant": 3,
        "default_objective": "scope: smoke | 先跑 scripts/loop-receipt.py start e2e-student；Phase A 由只读破坏者扮演 >=2 类真实学生画像（急性子乱点党/完整5轮上课党）并执行 scripts/e2e/stage1-blurt-probes.mjs（文案污染/语音复读与教学原地打转/异步混沌竞态/遮挡与盲点图标）落盘 adversarial-findings.md；Phase B 并行根治全部 P0/P1、重跑 15 条 ★ 用例与 16 条 Blurt 回归（严禁复用历史 commit/旧日报充数）并由独立 Checker 复审。",
        "done_criteria": (
            "`QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py` 全绿（5 本台账无占位符、本轮新鲜证据绑定 code_tree_hash、严禁旧日报充数、零明文密钥）；"
            "`adversarial-findings.md` 覆盖 >=2 类真实画像 + 4 类 Blurt 探针且 P0/P1=0；`e2e-report.md` 覆盖 `>= 15` 且 `FAIL=0`；"
            "`bug-ledger.md` 范围内 `P0/P1=0`；`button-flow-ledger.md` 无 `DEAD_CLICK_FAIL`；`blurt-regression-ledger.md` 16/16 均附本轮真实文件证据。"
        ),
        "stop_criteria": "外部服务/测试账号/PDF 样本缺失时如实写 `RALPH-BLOCKED.md`（严禁伪造通过）；连续 3 轮无进展或超过 10 轮自动熔断。",
    },
    "e2eloop:full": {
        "label": "E2E Loop v2 · 发版前全量对抗探索 + Blurt 探针 + 三端闭环（scope: full · 3 画像 + 36 M1–M8 + 16 Blurt）",
        "mode": "write_isolated",
        "concurrency": DEFAULT_LOOP_CONCURRENCY,
        "require_checker": True,
        "verify_cmd": "npm run test && npm run typecheck && (cd server && go test ./internal/app/...) && QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py",
        "default_skills": ("ego-browser", "dogfood", "break-ui", "matt-diagnosing-bugs", "differential-review", "find-bugs", "verification-before-completion"),
        "max_iterations": 10,
        "max_stagnant": 3,
        "default_objective": "scope: full | 先跑 scripts/loop-receipt.py start e2e-student；Phase A 由只读破坏者扮演全部 3 类真实学生画像（急性子乱点党/完整5轮上课党/移动端弱网用户）并执行 scripts/e2e/stage1-blurt-probes.mjs（4 类 Blurt 探针）落盘 adversarial-findings.md；Phase B 并行根治全部 P0/P1、重跑 M1–M8 全量 36 条用例与 16 条 Blurt 回归（严禁旧日报充数）并完成 1440/820/390 三端回查与独立 Checker 复审。",
        "done_criteria": (
            "`QI_LOOP_STRICT_EVIDENCE=1 QI_E2E_V2_STRICT=1 python3 scripts/loop-e2e-gate.py` 全绿（5 本台账无占位符、本轮新鲜证据绑定 code_tree_hash、严禁旧日报充数、零明文密钥）；"
            "`adversarial-findings.md` 覆盖 3 类真实画像 + 4 类 Blurt 探针且 P0/P1=0；`e2e-report.md` 覆盖 `>= 36` 且 `FAIL=0`；"
            "`bug-ledger.md` 范围内 `P0/P1=0`；`button-flow-ledger.md` 无 `DEAD_CLICK_FAIL`；`blurt-regression-ledger.md` 16/16 均附本轮真实文件证据；1440/820/390 三端无连带退化。"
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
            "  - `/superagent uiloop [flags] <目标>`：全页面与最小组件端到端打磨（四层反 AI 味 + 工程微细节 + 真图视觉验收闭环，上限 10 轮）\n"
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
    """Detect leading `uiloop`, `bugloop`, or `e2eloop [smoke|full]` subcommand."""
    rem = body.lstrip()
    m = re.match(r"^(uiloop|bugloop|e2eloop)(?:\s+(.*))?$", rem, re.IGNORECASE | re.DOTALL)
    if not m:
        return None, body
    head = m.group(1).lower()
    tail = (m.group(2) or "").lstrip()
    if head == "uiloop":
        return "uiloop", tail
    if head == "e2eloop":
        m_scope = re.match(r"^(smart|diff|smoke|full)(?:\s+(.*))?$", tail, re.IGNORECASE | re.DOTALL)
        if m_scope:
            sc = m_scope.group(1).lower()
            if sc == "diff":
                sc = "smart"
            return f"e2eloop:{sc}", (m_scope.group(2) or "").lstrip()
        return "e2eloop:smoke", tail
    return "bugloop", tail


_VERIFY_DISABLE_TOKENS = frozenset({"off", "none", "false", "disable", "disabled"})
_REMOTE_HOST_PATH_RE = re.compile(r"\b(win-mac|lamac|deemac):/", re.IGNORECASE)


def _is_verify_disabled_value(val: str | None) -> bool:
    return bool(val is not None and val.strip().lower() in _VERIFY_DISABLE_TOKENS)


def _detect_remote_project_verify_cmd(host: str, remote_path: str, timeout: float = 6.0) -> str:
    """Inspect a peer Mac repository over SSH to infer its verify command."""
    probe_py = (
        "import json, os, sys\n"
        "root = sys.argv[1]\n"
        "def scripts(p):\n"
        "  if not os.path.isfile(p): return {}\n"
        "  try: d = json.load(open(p, encoding='utf-8'))\n"
        "  except Exception: return {}\n"
        "  s = d.get('scripts')\n"
        "  return s if isinstance(s, dict) else {}\n"
        "parts = []\n"
        "rs = scripts(os.path.join(root, 'package.json'))\n"
        "if rs:\n"
        "  if 'test' in rs: parts.append('npm run test')\n"
        "  if 'typecheck' in rs: parts.append('npm run typecheck')\n"
        "else:\n"
        "  fs = scripts(os.path.join(root, 'frontend', 'package.json'))\n"
        "  if fs:\n"
        "    if 'test' in fs: parts.append('(cd frontend && npm run test)')\n"
        "    if 'typecheck' in fs: parts.append('(cd frontend && npm run typecheck)')\n"
        "if os.path.isfile(os.path.join(root, 'server', 'go.mod')) and os.path.isdir(os.path.join(root, 'server', 'internal', 'app')):\n"
        "  parts.append('(cd server && go test ./internal/app/...)')\n"
        "elif os.path.isfile(os.path.join(root, 'go.mod')):\n"
        "  parts.append('go test ./...')\n"
        "print(' && '.join(parts))\n"
    )
    try:
        import subprocess
        res = subprocess.run(
            [
                "ssh",
                "-o", "BatchMode=yes",
                "-o", f"ConnectTimeout={max(2, int(timeout))}",
                host,
                f"python3 -c {shlex.quote(probe_py)} {shlex.quote(remote_path)}",
            ],
            capture_output=True,
            text=True,
            timeout=max(4.0, timeout + 2.0),
        )
        if res.returncode == 0:
            return (res.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def detect_project_verify_cmd(cwd: str = "", objective: str = "") -> str:
    """Detect a safe repository-specific verify command for ``cwd`` (local or peer Mac).

    Returns ``""`` when ``cwd`` is missing across all nodes, is a non-repo home/Downloads/Desktop
    directory, or when a local ``cwd`` conflicts with a different remote host path in ``objective``.
    """
    raw_cwd = (cwd or "").strip()
    if not raw_cwd:
        return ""
    explicit_host, stripped_cwd = acp_goal.parse_remote_cwd(raw_cwd)
    if explicit_host or not os.path.isdir(stripped_cwd):
        remote_host, remote_path = acp_goal.resolve_verify_host_and_cwd(raw_cwd)
        if remote_host and remote_path:
            return _detect_remote_project_verify_cmd(remote_host, remote_path)
        return ""
    real_cwd = os.path.realpath(stripped_cwd)
    home_dir = os.path.realpath(os.path.expanduser("~"))
    if real_cwd == home_dir or (
        real_cwd in {os.path.join(home_dir, "Downloads"), os.path.join(home_dir, "Desktop")}
        and not os.path.isdir(os.path.join(real_cwd, ".git"))
    ):
        return ""
    if objective and _REMOTE_HOST_PATH_RE.search(objective):
        return ""

    parts: list[str] = []

    def _read_pkg_scripts(pkg_path: Path) -> dict[str, Any]:
        if not pkg_path.is_file():
            return {}
        try:
            import json
            data = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        scripts = data.get("scripts")
        return scripts if isinstance(scripts, dict) else {}

    root = Path(real_cwd)
    root_scripts = _read_pkg_scripts(root / "package.json")
    if root_scripts:
        if "test" in root_scripts:
            parts.append("npm run test")
        if "typecheck" in root_scripts:
            parts.append("npm run typecheck")
    else:
        fe_scripts = _read_pkg_scripts(root / "frontend" / "package.json")
        if fe_scripts:
            if "test" in fe_scripts:
                parts.append("(cd frontend && npm run test)")
            if "typecheck" in fe_scripts:
                parts.append("(cd frontend && npm run typecheck)")

    if (root / "server" / "go.mod").is_file() and (root / "server" / "internal" / "app").is_dir():
        parts.append("(cd server && go test ./internal/app/...)")
    elif (root / "go.mod").is_file():
        parts.append("go test ./...")

    return " && ".join(parts)


def _parse_superagent_directive(
    body: str,
    skill_map: Mapping[str, Path],
    *,
    cwd: str = "",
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
    verify_cmd: str | None = (str(preset["verify_cmd"]).strip() or None) if preset else None
    verify_disabled = False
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
    if vcmd is not None:
        if _is_verify_disabled_value(vcmd):
            verify_cmd = None
            verify_disabled = True
        elif vcmd:
            verify_cmd = vcmd
            compose_goal = True

    # Parse leading modifiers/flags BEFORE checking for `->` pipeline stages
    rem = cleaned.lstrip()
    while rem:
        if rem.startswith("--no-verify") and (len(rem) == 11 or rem[11].isspace()):
            verify_cmd = None
            verify_disabled = True
            rem = rem[11:].lstrip()
            continue
        if rem.startswith("--verify"):
            vc, next_rem = _extract_verify_flag(rem)
            if vc is not None:
                if _is_verify_disabled_value(vc):
                    verify_cmd = None
                    verify_disabled = True
                elif vc:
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
            final_stage_obj = objective_tail or (str(preset["default_objective"]) if preset else "")
            if not verify_disabled and not verify_cmd and preset and preset.get("auto_detect_verify"):
                detected_vc = detect_project_verify_cmd(cwd, objective=final_stage_obj)
                if detected_vc:
                    verify_cmd = detected_vc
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
                "objective": final_stage_obj,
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

    if not verify_disabled and not verify_cmd and preset and preset.get("auto_detect_verify"):
        detected_vc = detect_project_verify_cmd(cwd, objective=final_objective)
        if detected_vc:
            verify_cmd = detected_vc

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
            f"with `target={chk_target_json}` ({DEFAULT_CHECKER_LABEL}) to audit the final diff & evidence before reporting completion. "
            f"If that checker provider is unavailable or disabled, MUST fall back to a fresh read-only `gemini-desktop-bridge` Checker subagent — NEVER self-approve in the main thread."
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
            *(
                [f"- Checklist Reference: `{loop_preset['checklist_path']}`"]
                if loop_preset.get("checklist_path")
                else []
            ),
            *(
                [f"- Preflight Gate Command: `{loop_preset['preflight_cmd']}`"]
                if loop_preset.get("preflight_cmd")
                else []
            ),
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
    cwd: str = "",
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
        parsed = _parse_superagent_directive(body, skill_map, cwd=cwd)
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
        vcmd_disabled = _is_verify_disabled_value(vcmd)
        eff_outer_vcmd = None if vcmd_disabled else vcmd
        vflag = _format_verify_flag(eff_outer_vcmd)
        if re.match(r"^/superagent(?:\s+|$)", obj, re.IGNORECASE):
            inner_body = re.sub(r"^/superagent\s*", "", obj, count=1, flags=re.IGNORECASE)
            parsed = _parse_superagent_directive(inner_body, skill_map, cwd="" if vcmd_disabled else cwd)
            if vcmd_disabled:
                parsed["verify_cmd"] = None
            elif eff_outer_vcmd and not parsed["verify_cmd"]:
                parsed["verify_cmd"] = eff_outer_vcmd
            eff_vflag = _format_verify_flag(None if vcmd_disabled else (eff_outer_vcmd or parsed["verify_cmd"]))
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
            effective_cwd = "" if (handoff_node and node and handoff_node != node.lower()) else cwd
            parsed = _parse_superagent_directive(inner_body, skill_map, cwd=effective_cwd)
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
