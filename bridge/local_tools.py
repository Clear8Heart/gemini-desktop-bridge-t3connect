"""本机工具层（文字协议统一入口）。

收口至 policy_shim：
  1. preamble()                   —— 每轮注入给模型的引导文本
  2. parse_tool_calls()           —— 从回复正文解析工具调用（代码块/标签/裸 JSON）
  3. detect_malformed_tool_call() —— 检测被 Markdown 破坏的未解析工具调用
  4. format_tool_results()        —— 组装回灌给模型的 <tool_result>
  5. execute_tool()               —— 经 policy_shim 校验后路由执行
"""

from __future__ import annotations

import policy_shim

try:
    import tools_server

    if hasattr(tools_server, "execute_local_tool"):
        policy_shim.register_executor(
            lambda name, arguments, cwd: tools_server.execute_local_tool(name, arguments)
        )
except Exception:  # noqa: BLE001 - 缺 tools_server 时由 policy_shim 内置文件工具兜底
    tools_server = None

MAX_OUTPUT = 12000
FILE_TOOLS = ("read_file", "write_file", "list_directory", "search_files")


def parse_tool_calls(reply: str) -> list[dict]:
    return policy_shim.parse_tool_calls(reply)


def detect_malformed_tool_call(reply: str) -> str | None:
    return policy_shim.detect_malformed_tool_call(reply)


def format_tool_results(results) -> str:
    return policy_shim.format_tool_results(results, limit=MAX_OUTPUT)


def execute_tool(name: str, arguments: dict, cwd: str | None = None) -> str:
    return policy_shim.dispatch(name, arguments or {}, cwd or str(policy_shim.HOME))


def preamble(cwd: str | None = None, compact: bool = False, **kwargs) -> str:
    return policy_shim.preamble(cwd=cwd, compact=compact, **kwargs)
