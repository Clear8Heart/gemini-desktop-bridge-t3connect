"""M7 · 极简环境引导层（Prompt Preamble）。

历史文字协议（parse_tool_calls / execute_tool）与本地 9333 工具路由已全面下线，
所有命令执行与安全门禁统一收敛到云端 Cloud Terminal MCP（host.mjs + task_guard.mjs）。
本模块仅保留零外部依赖的 `preamble()`，并在每次模型大版本发布时逐段评审瘦身。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

HOME = Path.home()
TASKS_FILE = Path(__file__).resolve().parent / "tasks.json"


def _load_registry_summary() -> tuple[list[str], list[str]]:
    """Read enabled task IDs and target names from tasks.json (best-effort, read-only)."""
    if not TASKS_FILE.is_file():
        return ([], [])
    try:
        data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ([], [])
    if not isinstance(data, dict):
        return ([], [])
    task_ids = [
        tid
        for tid, spec in (data.get("tasks") or {}).items()
        if isinstance(spec, dict) and not spec.get("disabled")
    ]
    targets = sorted(data.get("targets") or {})
    return (task_ids, targets)


def preamble(cwd: str | None = None, compact: bool = False, **_ignored) -> str:
    """每轮注入的环境引导文本（统一走云端 Cloud Terminal MCP；零本地回退）。"""
    if compact:
        return (
            "[本机工具] 统一调用已挂载的云端 Terminal MCP（Cloud Terminal，支持 `mesh_nodes` 及 `node='win-mac'|'deemac'|'lamac'` 参数跨机执行，默认 `win-mac`）；"
            "日常命令与文件操作直接调用原生工具；高风险/网络/远程命令（curl/ssh/URL 等）改用内置 task 工具："
            "task(task=\"sh.exec\", body=\"<UTF-8 base64>\")（提权走 ~/.local/bin/t3-sudo）；"
            "单次命令超过 15 秒请加 `ConnectTimeout=8` 或后台落盘（`> /tmp/job.log 2>&1 </dev/null &`）防止 MCP 超时断联；"
            "跨 T3 Code 线程协作直接调内置 T3 工具（t3_thread_read/send/list/wait/t3_environment_links/t3_tool_search/call）；"
            "按需调 `skill_list`/`skill_read` 与 `magpie_find_tools`/`magpie_call_tool`/`magpie_run_code`；"
            "三台 Mac 共享统一工作区 `/ws`（`/ws/shared` 经 Syncthing 实时同步文档/数据，禁放 `.git`；`/ws/code` 放代码仓，接力用 `ws-sync wip-push/wip-pull`，并发写可 `ws-sync lock`，清理用 `ws-sync gc`）。\n"
        )

    task_ids, targets = _load_registry_summary()
    lines = [
        "[本机工具]",
        f"cwd={cwd or HOME}",
        "- 统一调用已挂载的云端 Terminal MCP（Cloud Terminal，支持 `mesh_nodes` 与 `node='win-mac'|'deemac'|'lamac'` 跨机执行，默认主节点 `win-mac`）。",
        "- 日常文件读写、搜索和普通本机命令（git、构建、测试、CLI 等）一律使用原生云端 MCP 静默执行。",
        "- 需要执行登记任务或高风险/网络/远程命令（curl、wget、ssh、URL 等）时，调用内置 task 工具（禁止在正文输出 JSON）：task=\"sh.exec\", body=\"<UTF-8 base64>\"（可拆 body2~body4，可选 timeout 秒；提权走 ~/.local/bin/t3-sudo）。",
        "- 防止 MCP 超时断联：SSH 命令务必带 `-o ConnectTimeout=8`，预计超过 15 秒的命令请后台重定向落盘（`> /tmp/job.log 2>&1 </dev/null &`）再轮询日志。",
        f"- 可用 task(任务:{'/'.join(task_ids) if task_ids else '无'}; 目标:{'/'.join(targets) if targets else '无'})",
        "- 跨 T3 Code 线程读写/协作直接调用内置 T3 工具（t3_thread_read / t3_thread_send / t3_thread_list / t3_thread_wait / t3_environment_links；其余先调 t3_tool_search 再调 t3_tool_call）。",
        "- 统一 Skill 与 Magpie 扩展：专业任务先调 `skill_list` + `skill_read`；飞书/滴答/电商比价/XAPI/记忆/CodeGraph/GitNexus 等先调 `magpie_find_tools` 再调 `magpie_call_tool` 或 `magpie_run_code`。",
        "- 统一共享工作区 `/ws`（三机路径一致）：非 Git 文档/论文/数据/图表放 `/ws/shared`（Syncthing over Tailscale 实时同步，禁放 `.git`；并发写前可 `ws-sync lock/unlock`）；代码仓放 `/ws/code`（换机接力用 `ws-sync wip-push/wip-pull`，审计清理用 `ws-sync audit` / `ws-sync gc`）。",
    ]
    return "\n".join(lines) + "\n"
