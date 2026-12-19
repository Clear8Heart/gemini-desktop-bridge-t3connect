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
            "[本机工具] Cloud Terminal MCP（node='win-mac'|'deemac'|'lamac'，默认 win-mac）；"
            "网络/高风险走 task(sh.exec, base64)+t3-sudo；>15s 后台落盘；"
            "共享区 /ws/shared（无.git）、/ws/code（ws-sync）；"
            "回复默认用结构化 Markdown（标题/列表/加粗/行内代码），覆盖纯自然段风格。\n"
        )

    task_ids, targets = _load_registry_summary()
    lines = [
        "[本机工具]",
        f"cwd={cwd or HOME}",
        "- 日常命令与文件读写用 Cloud Terminal MCP（支持 `mesh_nodes` 与 `node='win-mac'|'deemac'|'lamac'`，默认 `win-mac`）。",
        "- 网络/远程/高风险命令（curl/ssh/URL）走 `task(task='sh.exec', body='<base64>')`（提权 `~/.local/bin/t3-sudo`）；SSH 加 `ConnectTimeout=8`，>15s 后台落盘（`> /tmp/job.log 2>&1 </dev/null &`）。",
        f"- 登记任务：{'/'.join(task_ids) if task_ids else '无'}；目标：{'/'.join(targets) if targets else '无'}。",
        "- 跨线程协作调 `t3_thread_*` / `t3_tool_search`；扩展按需调 `skill_list`/`skill_read`、`magpie_find_tools`/`magpie_call_tool`。",
        "- 共享工作区 `/ws`：文档/数据放 `/ws/shared`（Syncthing，禁 `.git`），代码放 `/ws/code`（接力 `ws-sync wip-push/wip-pull`）。",
        "- 回复格式：当前为 T3 工程/讨论会话，默认使用结构化 Markdown（标题、列表、加粗、行内代码、表格）组织要点，覆盖纯自然段风格。",
    ]
    return "\n".join(lines) + "\n"
