"""ACP slash-command parsing (/sync) and local skill discovery/expansion."""

from __future__ import annotations

from pathlib import Path
import re

SYNC_COMMAND = {
    "name": "sync",
    "description": "实时对账并拉取 Gemini 新回复、自动补发/续跑中断轮次，或查看会话状态（/sync status | /sync all | /sync retry | /sync tail）",
    "input": {"hint": "可选: status [目标] | all | retry | tail [N] [raw] | acp-<task_id> | <session_id>"},
}

HANDOFF_COMMAND = {
    "name": "handoff",
    "description": "一键转交到全新的干净 Gemini 会话（可选指定目标节点），复用原有上下文并挂载 T3 Thread handoff 与 t3_thread_read MCP 读取指引",
    "input": {"hint": "可选: [deemac|lamac|win-mac] [继续执行的补充指令]"},
}

KEEP_COMMAND = {
    "name": "keep",
    "description": "锁定当前 T3 线程默认不丢会话（跳过长会话自动轮换与 24h 临时会话过期清理）；支持 /keep | /keep status | /keep off",
    "input": {"hint": "可选: status | off"},
}

UNKEEP_COMMAND = {
    "name": "unkeep",
    "description": "解除当前 T3 线程的会话锁定，恢复默认长会话自动轮换与临时节点过期策略",
    "input": {"hint": ""},
}

_SYNC_TARGET_RE = re.compile(
    r"acp-[A-Za-z0-9_-]+|gemini-[a-f0-9]{24}|(?:sidebar\.conversation\.)?c_[a-zA-Z0-9_-]+"
)

_SYNC_STATUS_ZH = {
    "ready": "空闲就绪",
    "running": "正在运行",
    "completed": "已完成",
    "submission_unknown": "待确认投递",
    "result_unavailable": "等待读取回复",
    "attention_required": "等待处理/确认",
    "conversation_not_found": "未找到目标会话",
    "task_failed": "执行失败",
    "not_submitted": "未成功发送",
    "timed_out": "等待超时",
    "released": "已释放",
    "window_unavailable": "Gemini 窗口不可用",
    "not_selected": "目标会话未选中",
    "helper_timeout": "辅助读取超时",
    "helper_busy": "窗口繁忙",
    "history_gap": "历史片段不完整",
    "history_changed": "历史已更新",
}

SKILL_DIRS = (
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".config" / "magpie" / "library" / "skills",
    Path.home() / ".local" / "share" / "cloud-skills-repo",
)


def parse_sync_command(text):
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped == "/sync":
        return ("sync", None)
    if not stripped.startswith("/sync"):
        return None
    m = re.match(r"^/sync(?:\s+(.*))?$", stripped)
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return ("sync", None)
    tokens = rest.split()
    head = tokens[0]
    if head == "retry" and len(tokens) == 1:
        return ("retry", None)
    if head in {"all", "sessions", "list"} and len(tokens) == 1:
        return ("all", None)
    if head in {"status", "info"} and len(tokens) <= 2:
        target = tokens[1] if len(tokens) == 2 else None
        if target is None or _SYNC_TARGET_RE.fullmatch(target):
            return ("status", target)
        return None
    if head == "tail" and len(tokens) <= 3:
        count = 2
        raw = False
        for tok in tokens[1:]:
            if tok == "raw" and not raw:
                raw = True
            elif tok.isdigit() and 1 <= int(tok) <= 50:
                count = int(tok)
            else:
                return None
        return ("tail", (count, raw))
    if len(tokens) == 1:
        if re.fullmatch(r"acp-[A-Za-z0-9_-]+", head):
            return ("task", head)
        if re.fullmatch(r"gemini-[a-f0-9]{24}|(?:sidebar\.conversation\.)?c_[a-zA-Z0-9_-]+", head):
            return ("status", head)
    return None


def parse_handoff_command(text):
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.lower() == "/handoff":
        return ("handoff", "")
    if not stripped.lower().startswith("/handoff"):
        return None
    if len(stripped) > 8 and not stripped[8].isspace():
        return None
    rest = stripped[8:].strip()
    return ("handoff", rest)


def parse_keep_command(text):
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    low = stripped.lower()
    if low == "/unkeep":
        return ("keep", False)
    if low == "/keep":
        return ("keep", True)
    if not low.startswith("/keep"):
        return None
    if len(low) > 5 and not low[5].isspace():
        return None
    rest = low[5:].strip()
    if rest in {"", "on", "enable", "true", "1"}:
        return ("keep", True)
    if rest in {"off", "disable", "false", "0"}:
        return ("keep", False)
    if rest in {"status", "info"}:
        return ("status", None)
    return None


def status_zh(status):
    if not status:
        return "未知"
    return _SYNC_STATUS_ZH.get(status, str(status))


def parse_skill_frontmatter(skill_md: Path):
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    name = ""
    desc = ""
    lines = parts[1].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("name:"):
            name = line.split(":", 1)[1].strip().strip('"').strip("'")
        elif line.startswith("description:"):
            val = line.split(":", 1)[1].strip()
            if val in ("|", ">", "|-", ">-"):
                buf = []
                i += 1
                while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                    if lines[i].strip():
                        buf.append(lines[i].strip())
                    i += 1
                desc = " ".join(buf)
                continue
            desc = val.strip('"').strip("'")
        i += 1
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        return None
    desc = " ".join(desc.split())
    if len(desc) > 160:
        desc = desc[:157].rstrip() + "..."
    return name, (desc or f"Run skill {name}")


import acp_goal
import superagent_slash

GOAL_COMMAND = acp_goal.GOAL_COMMAND
SUPERAGENT_COMMAND = superagent_slash.SUPERAGENT_COMMAND


def discover_skill_commands(*, skill_dirs=SKILL_DIRS):
    commands = []
    skill_map = {}
    builtin_commands = [SYNC_COMMAND, GOAL_COMMAND, HANDOFF_COMMAND, KEEP_COMMAND, UNKEEP_COMMAND, SUPERAGENT_COMMAND]
    roots = [d for d in skill_dirs if d.is_dir()]
    if not roots:
        return builtin_commands, skill_map
    for root in roots:
        try:
            entries = sorted(root.iterdir(), key=lambda x: x.name)
        except OSError:
            continue
        for entry in entries:
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            parsed = parse_skill_frontmatter(skill_md)
            if not parsed:
                continue
            name, desc = parsed
            if name in {"sync", "goal", "handoff", "keep", "unkeep", "superagent"} or name in skill_map:
                continue
            skill_map[name] = skill_md.resolve()
            commands.append({
                "name": name,
                "description": desc,
                "input": {"hint": "Optional prompt or context for this skill"},
            })
    commands.sort(key=lambda c: c["name"])
    return builtin_commands + commands, skill_map


def expand_skill_slash_command(message: str, *, discover_fn=None):
    stripped = message.lstrip()
    if not stripped.startswith("/"):
        return message
    m = re.match(r"^/([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?:\s+(.*))?$", stripped, re.DOTALL)
    if not m:
        return message
    cmd = m.group(1)
    rest = (m.group(2) or "").strip()
    if cmd in {"sync", "goal", "handoff", "superagent"}:
        return message
    _, skill_map = (discover_fn or discover_skill_commands)()
    skill_md = skill_map.get(cmd)
    if skill_md is None:
        return message
    header = (
        f"[ACP Skill: /{cmd}] Read and follow the skill instructions in `{skill_md}` "
        f"(skill directory: `{skill_md.parent}`)."
    )
    return f"{header}\n\n{rest}" if rest else header
