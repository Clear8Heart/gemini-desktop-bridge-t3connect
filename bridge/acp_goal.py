"""Codex / claude-goal inspired /goal command, SQLite state store, and continuation protocol for ACP."""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import time

GOAL_COMMAND = {
    "name": "goal",
    "description": "设置持久目标并让 Gemini 跨轮自动推进直至达成（/goal <目标> | status | pause | resume | clear | complete | max <N>）",
    "input": {"hint": "目标描述，或 status | pause | resume | clear | complete | max <N>"},
}

MAX_OBJECTIVE_CHARS = 4000
HARD_MAX_TURNS = 5000
DEFAULT_MAX_TURNS = max(
    1,
    min(HARD_MAX_TURNS, int(os.environ.get("GEMINI_BRIDGE_GOAL_MAX_TURNS", "5000") or "5000")),
)
STAGNANT_LIMIT = 2

_GOAL_STATUS_ZH = {
    "active": "进行中",
    "paused": "已暂停",
    "blocked": "已阻塞",
    "completed": "已完成",
}

_STATUS_TAG_RE = re.compile(
    r"(?im)^\s*\[GOAL_STATUS:\s*(COMPLETE|BLOCKED|CONTINUE)(?:\s*:\s*([^\]]*))?\]\s*$"
)
_STATUS_TAG_INLINE_RE = re.compile(
    r"(?i)\[GOAL_STATUS:\s*(COMPLETE|BLOCKED|CONTINUE)(?:\s*:\s*([^\]]*))?\]"
)


def parse_goal_command(text: str):
    """Parse a /goal slash command into (action, payload) or None."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped == "/goal":
        return ("status", None)
    m = re.match(r"^/goal(?:\s+([\s\S]*))?$", stripped)
    if not m:
        return None
    rest = (m.group(1) or "").strip()
    if not rest:
        return ("status", None)
    lower = rest.lower()
    if lower == "status":
        return ("status", None)
    if lower == "pause":
        return ("pause", None)
    if lower == "resume":
        return ("resume", None)
    if lower == "clear":
        return ("clear", None)
    if lower in {"complete", "done"}:
        return ("complete", None)
    max_match = re.fullmatch(r"max\s+(\d+)", lower)
    if max_match:
        limit = int(max_match.group(1))
        if limit < 1 or limit > HARD_MAX_TURNS:
            raise ValueError(f"/goal max 仅支持 1 到 {HARD_MAX_TURNS} 之间的整数。")
        return ("max", limit)
    if len(rest) > MAX_OBJECTIVE_CHARS:
        raise ValueError(
            f"目标描述过长（{len(rest)} 字符，上限 {MAX_OBJECTIVE_CHARS} 字符）。"
            "建议把详细需求写入文件，在 /goal 中引用文件路径。"
        )
    return ("set", rest)


def normalize_reply_hash(text: str) -> str:
    cleaned = strip_goal_status_tag(text or "")
    normalized = " ".join(cleaned.split()).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:16]


def evaluate_turn_reply(text: str):
    """Extract the last explicit [GOAL_STATUS: ...] marker from an assistant reply.

    Returns (status, detail) where status is one of 'complete', 'blocked', 'continue', or 'unmarked'.
    """
    if not isinstance(text, str) or not text.strip():
        return ("unmarked", "")
    matches = list(_STATUS_TAG_RE.finditer(text))
    if not matches:
        matches = list(_STATUS_TAG_INLINE_RE.finditer(text))
    if not matches:
        return ("unmarked", "")
    last = matches[-1]
    kind = last.group(1).lower()
    detail = (last.group(2) or "").strip()
    return (kind, detail)


def strip_goal_status_tag(text: str) -> str:
    """Remove trailing machine-readable [GOAL_STATUS: ...] markers for clean display."""
    if not isinstance(text, str):
        return ""
    cleaned = _STATUS_TAG_RE.sub("", text).strip()
    return cleaned if cleaned else text.strip()


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds or 0)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def build_initial_prompt(goal: dict) -> str:
    objective = goal["objective"]
    max_turns = goal["max_turns"]
    return (
        "You are operating in persistent Goal Mode (adapted from Codex / claude-goal).\n"
        f"Turn budget for this run: up to {max_turns} autonomous turns.\n\n"
        "<objective>\n"
        f"{objective}\n"
        "</objective>\n\n"
        "Execution & completion-audit rules:\n"
        "1. Work methodically in verifiable checkpoints (observe -> decide -> act -> validate -> review).\n"
        "2. Do NOT stop prematurely with partial work or a plan-only answer when you can execute the next step directly.\n"
        "3. Before declaring completion, run a concrete completion audit using observable evidence (files, tests, command outputs, or live checks) proving every requirement in <objective> is satisfied.\n"
        "4. Stop and ask the user ONLY for a genuine external blocker, missing credentials/info you cannot derive, or an irreversible high-risk decision.\n"
        "5. End your reply with EXACTLY ONE status marker on its own final line:\n"
        "   - `[GOAL_STATUS: CONTINUE]` if more work or verification remains (Bridge will automatically send the next turn).\n"
        "   - `[GOAL_STATUS: COMPLETE]` ONLY after your completion audit confirms the objective is fully achieved.\n"
        "   - `[GOAL_STATUS: BLOCKED: <concise reason>]` if you cannot proceed without user input.\n"
    )


def build_continuation_prompt(goal: dict, *, is_resume: bool = False) -> str:
    next_turn = int(goal.get("iterations", 0)) + 1
    max_turns = int(goal.get("max_turns", DEFAULT_MAX_TURNS))
    elapsed = format_duration(float(goal.get("elapsed_seconds") or 0.0))
    header = (
        f"[Goal Mode Resumed — Turn {next_turn}/{max_turns}, elapsed {elapsed}]"
        if is_resume
        else f"[Goal Mode Continuation — Turn {next_turn}/{max_turns}, elapsed {elapsed}]"
    )
    return (
        f"{header}\n"
        "Continue working toward the active objective below without waiting for manual prompting.\n\n"
        "<objective>\n"
        f"{goal['objective']}\n"
        "</objective>\n\n"
        "Rules for this turn:\n"
        "- Pick up immediately from your previous checkpoint; do not repeat completed steps.\n"
        "- Run concrete verification (tests, build, diff, or observable checks) before declaring completion.\n"
        "- End with EXACTLY ONE final-line status marker: "
        "`[GOAL_STATUS: CONTINUE]`, `[GOAL_STATUS: COMPLETE]`, or `[GOAL_STATUS: BLOCKED: <reason>]`.\n"
    )


def build_active_goal_reminder(goal: dict) -> str:
    objective = " ".join(goal["objective"].split())
    if len(objective) > 300:
        objective = objective[:297].rstrip() + "..."
    return (
        f"<active_goal status=\"{goal['status']}\" turns=\"{goal['iterations']}/{goal['max_turns']}\">\n"
        f"{objective}\n"
        "If this turn fully satisfies and verifies the goal, end with `[GOAL_STATUS: COMPLETE]`; "
        "if genuinely blocked, end with `[GOAL_STATUS: BLOCKED: <reason>]`.\n"
        "</active_goal>\n\n"
    )


def format_goal_status(goal: dict | None) -> str:
    if not goal:
        return (
            "当前会话没有设置 Goal。\n"
            "用法：`/goal <目标描述>` 启动自动推进，或 `/goal max <N>` 调整最大续跑轮数。"
        )
    status_label = _GOAL_STATUS_ZH.get(goal["status"], goal["status"])
    elapsed = format_duration(float(goal.get("elapsed_seconds") or 0.0))
    lines = [
        f"🎯 **当前 Goal 状态**：{status_label}",
        f"- **目标**：{goal['objective']}",
        f"- **进度**：已完成 {goal['iterations']} / {goal['max_turns']} 轮（累计耗时 {elapsed}）",
    ]
    if goal.get("last_reason"):
        lines.append(f"- **说明**：{goal['last_reason']}")
    lines.append("- **可用命令**：`/goal pause` | `/goal resume` | `/goal complete` | `/goal clear` | `/goal max <N>`")
    return "\n".join(lines)


class GoalStore:
    """Thread-safe, durable SQLite store for per-session ACP goals."""

    def __init__(self, support_dir: Path | None = None):
        self.support_dir = Path(support_dir) if support_dir is not None else None

    def _db_path(self) -> Path:
        base = self.support_dir
        if base is None:
            import server
            base = server.SUPPORT
        base.mkdir(parents=True, exist_ok=True)
        return base / "acp-goals.sqlite3"

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self._db_path()), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS goal (
                    scope TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL,
                    iterations INTEGER NOT NULL DEFAULT 0,
                    max_turns INTEGER NOT NULL DEFAULT 5000,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                    last_reason TEXT NOT NULL DEFAULT '',
                    last_reply_hash TEXT NOT NULL DEFAULT '',
                    stagnant_streak INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _clean_scopes(scopes) -> list[str]:
        out = []
        for s in scopes or ():
            if isinstance(s, str) and s.strip() and s.strip() not in out:
                out.append(s.strip())
        return out

    @staticmethod
    def _row_to_dict(row) -> dict:
        return {
            "scope": row["scope"],
            "objective": row["objective"],
            "status": row["status"],
            "iterations": int(row["iterations"]),
            "max_turns": int(row["max_turns"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "elapsed_seconds": float(row["elapsed_seconds"]),
            "last_reason": row["last_reason"] or "",
            "last_reply_hash": row["last_reply_hash"] or "",
            "stagnant_streak": int(row["stagnant_streak"]),
        }

    def get(self, scopes) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is not None:
                    return self._row_to_dict(row)
        return None

    def set_goal(self, scope: str, objective: str, *, max_turns: int | None = None, old_scopes=()) -> dict:
        now = time.time()
        limit = int(max_turns) if max_turns is not None else DEFAULT_MAX_TURNS
        with self._connect() as conn:
            for old in self._clean_scopes(old_scopes):
                if old != scope:
                    conn.execute("DELETE FROM goal WHERE scope=?", (old,))
            conn.execute(
                """
                INSERT INTO goal (
                    scope, objective, status, iterations, max_turns,
                    created_at, updated_at, elapsed_seconds,
                    last_reason, last_reply_hash, stagnant_streak
                ) VALUES (?, ?, 'active', 0, ?, ?, ?, 0.0, '', '', 0)
                ON CONFLICT(scope) DO UPDATE SET
                    objective=excluded.objective,
                    status='active',
                    iterations=0,
                    max_turns=excluded.max_turns,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    elapsed_seconds=0.0,
                    last_reason='',
                    last_reply_hash='',
                    stagnant_streak=0
                """,
                (scope, objective.strip(), limit, now, now),
            )
            row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
            return self._row_to_dict(row)

    def bind_scope(self, old_scopes, new_scope: str) -> dict | None:
        """Migrate a goal stored under a pending/session scope onto the canonical binding_id."""
        if not new_scope:
            return None
        cleaned = self._clean_scopes(old_scopes)
        with self._connect() as conn:
            existing_new = conn.execute("SELECT * FROM goal WHERE scope=?", (new_scope,)).fetchone()
            for old in cleaned:
                if old == new_scope:
                    continue
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (old,)).fetchone()
                if row is None:
                    continue
                if existing_new is None:
                    conn.execute("UPDATE goal SET scope=?, updated_at=? WHERE scope=?", (new_scope, time.time(), old))
                    existing_new = conn.execute("SELECT * FROM goal WHERE scope=?", (new_scope,)).fetchone()
                else:
                    conn.execute("DELETE FROM goal WHERE scope=?", (old,))
            return self._row_to_dict(existing_new) if existing_new is not None else None

    def update_status(self, scopes, status: str, *, reason: str = "", reset_limit: bool = False) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        now = time.time()
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is None:
                    continue
                iterations = int(row["iterations"])
                max_turns = int(row["max_turns"])
                if reset_limit and iterations >= max_turns:
                    max_turns = min(HARD_MAX_TURNS, iterations + DEFAULT_MAX_TURNS)
                conn.execute(
                    """
                    UPDATE goal
                    SET status=?, updated_at=?, last_reason=?, max_turns=?, stagnant_streak=?
                    WHERE scope=?
                    """,
                    (
                        status,
                        now,
                        reason,
                        max_turns,
                        0 if status == "active" else int(row["stagnant_streak"]),
                        scope,
                    ),
                )
                updated = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                return self._row_to_dict(updated)
        return None

    def set_max_turns(self, scopes, limit: int) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        now = time.time()
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is None:
                    continue
                conn.execute("UPDATE goal SET max_turns=?, updated_at=? WHERE scope=?", (int(limit), now, scope))
                updated = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                return self._row_to_dict(updated)
        return None

    def record_turn(
        self,
        scopes,
        *,
        elapsed_delta: float,
        reply_text: str,
        status: str | None = None,
        reason: str = "",
    ) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        now = time.time()
        rhash = normalize_reply_hash(reply_text)
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is None:
                    continue
                iterations = int(row["iterations"]) + 1
                elapsed = float(row["elapsed_seconds"]) + max(0.0, float(elapsed_delta or 0.0))
                prev_hash = row["last_reply_hash"] or ""
                stagnant = (int(row["stagnant_streak"]) + 1) if (prev_hash and rhash == prev_hash) else 0
                next_status = status if status is not None else row["status"]
                conn.execute(
                    """
                    UPDATE goal
                    SET iterations=?, elapsed_seconds=?, updated_at=?, status=?,
                        last_reason=?, last_reply_hash=?, stagnant_streak=?
                    WHERE scope=?
                    """,
                    (iterations, elapsed, now, next_status, reason, rhash, stagnant, scope),
                )
                updated = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                return self._row_to_dict(updated)
        return None

    def clear(self, scopes) -> bool:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return False
        removed = False
        with self._connect() as conn:
            for scope in cleaned:
                cur = conn.execute("DELETE FROM goal WHERE scope=?", (scope,))
                if cur.rowcount > 0:
                    removed = True
        return removed
