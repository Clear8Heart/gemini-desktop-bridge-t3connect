"""Routing keys, Goal prompt detection, and /env command parsing for ACPPoolRouter."""

from __future__ import annotations

import os
import re

import acp_goal

def _sticky_keys_for(
    session_id: str | None = None,
    *,
    binding_id: str | None = None,
    conversation_id: str | None = None,
    robin_conversation_id: str | None = None,
    thread_id: str | None = None,
) -> list[str]:
    keys: list[str] = []
    if session_id:
        if acp.BINDING_ID.fullmatch(session_id):
            keys.append(f"binding:{session_id}")
        keys.append(f"session:{session_id}")
    if binding_id:
        keys.append(f"binding:{binding_id}")
    if robin_conversation_id:
        keys.append(f"robin:{robin_conversation_id}")
    if conversation_id:
        keys.append(f"conv:{conversation_id}")
        raw_cid = acp._strip_sidebar_prefix(conversation_id)
        if raw_cid and raw_cid != robin_conversation_id:
            keys.append(f"robin:{raw_cid}")
    if thread_id and session_id:
        keys.append(f"thread:{thread_id}")
        if thread_id.startswith(acp.THREAD_PREFIX):
            suffix = thread_id[len(acp.THREAD_PREFIX):]
            if acp.BINDING_ID.fullmatch(suffix):
                keys.append(f"binding:{suffix}")
    return list(dict.fromkeys(keys))


MAX_GOAL_DISCONNECT_RETRIES = 2
LEASE_REFRESH_INTERVAL = 60.0
_GOAL_THOUGHT_PREFIXES = (
    "🎯 已启动 Goal",
    "▶️ 恢复 Goal",
    "▶️ 检测到断连重启，自动续跑 Goal",
    "🎯 已注入补充指令",
    "🎯 Goal 第 ",
)
_GOAL_TURN_COMPLETE_PREFIX = "🎯 Goal 第 "


_GOAL_BADGE_PREFIX_RE = re.compile(r"^\[Goal [^\]]+\]\s*")


def _is_goal_prompt_request(params: dict) -> bool:
    """Return True if a session/prompt payload initiates, steers, or resumes a /goal loop."""
    parts = params.get("prompt")
    if not isinstance(parts, list):
        return False
    texts = [
        acp.unwrap_t3_prompt(p.get("text", ""))
        for p in parts
        if isinstance(p, dict)
        and p.get("type") == "text"
        and isinstance(p.get("text"), str)
        and not p["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
    ]
    raw = acp.user_prompt("\n".join(texts)).strip()
    if not raw:
        return False
    try:
        parsed = acp._parse_goal_command(raw)
    except ValueError:
        return False
    if not parsed:
        return False
    return parsed[0] in {"set", "resume", "steer"}


def _extract_prompt_text_only(params: dict) -> str | None:
    """Return unwrapped user prompt text if the prompt contains only text parts, else None."""
    parts = params.get("prompt")
    if not isinstance(parts, list) or not parts:
        return None
    if any(not isinstance(p, dict) or p.get("type") != "text" or not isinstance(p.get("text"), str) for p in parts):
        return None
    raw = "\n".join(
        acp.unwrap_t3_prompt(p["text"])
        for p in parts
        if not p["text"].startswith("<runtime_info>In case you're asked: you are running in T3 Code")
    )
    return acp.user_prompt(raw).strip()


def _parse_env_command(text: str | None) -> tuple[str, str] | None:
    """Parse /env slash commands: status, set <target>, default_status, default_set <target>."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    lower = stripped.lower()
    if lower == "/env":
        return ("status", "")
    if not lower.startswith("/env") or not stripped[4:5].isspace():
        return None
    rest = stripped[4:].strip()
    if not rest or rest.lower() == "status":
        return ("status", "")
    parts = rest.split(None, 1)
    head = parts[0].lower()
    if head == "default":
        if len(parts) == 1 or not parts[1].strip():
            return ("default_status", "")
        return ("default_set", parts[1].strip())
    return ("set", rest)


