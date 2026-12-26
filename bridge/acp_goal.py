"""Codex / claude-goal inspired /goal command, SQLite state store, and continuation protocol for ACP."""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time

GOAL_COMMAND = {
    "name": "goal",
    "description": "设置持久目标并让 Gemini 跨轮自动推进直至达成（/goal [--plan] [--verify \"<cmd>\"] [--cwd <path>] [--max <N>] <目标> | status | plan | log | list | steer <补充> | verify [cmd|off] | pause | resume [补充] | off | complete | max <N>）",
    "input": {"hint": "[--plan] [--verify \"<cmd>\"] [--cwd <node:/path>] [--max <N>] 目标描述，或 status | plan | log | list | steer <补充> | verify [cmd|off] | pause | resume [补充] | off | complete | max <N>"},
}

MAX_OBJECTIVE_CHARS = 8000
MAX_TURN_HISTORY = 12
MAX_MILESTONES = 10
HARD_MAX_TURNS = 5000
DEFAULT_MAX_TURNS = max(
    1,
    min(HARD_MAX_TURNS, int(os.environ.get("GEMINI_BRIDGE_GOAL_MAX_TURNS", "500") or "500")),
)
STAGNANT_LIMIT = 2
STAGNANT_SIMILARITY_THRESHOLD = 0.85
UNMARKED_RETRY_LIMIT = 2
TRANSIENT_TOOL_RETRY_LIMIT = 2
TOOL_BUDGET_HIGH_WATERMARK = max(
    5,
    int(os.environ.get("GEMINI_BRIDGE_GOAL_TOOL_ROLLOVER_THRESHOLD", "15") or "15"),
)
SLOW_TURN_THRESHOLD_S = max(
    30,
    int(os.environ.get("GEMINI_BRIDGE_GOAL_SLOW_TURN_SECONDS", "180") or "180"),
)
COMPACT_OBJECTIVE_CHARS = 400
FULL_OBJECTIVE_INTERVAL = 5
_PREVIEW_MAX_CHARS = 1200

_GOAL_STATUS_ZH = {
    "active": "进行中",
    "paused": "已暂停",
    "blocked": "已阻塞",
    "completed": "已完成",
}

_STATUS_TAG_RE = re.compile(
    r"(?im)^\s*`?\\?\[GOAL\\?_STATUS:\s*(COMPLETE|BLOCKED|CONTINUE)(?:\s*:\s*([^\n\]]*?))?\\?\]`?\s*$"
)
_STATUS_TAG_INLINE_RE = re.compile(
    r"(?i)`?\\?\[GOAL\\?_STATUS:\s*(COMPLETE|BLOCKED|CONTINUE)(?:\s*:\s*([^\n\]]*?))?\\?\]`?"
)
_TRANSIENT_TOOL_ERROR_RE = re.compile(
    r"(?i)(?:"
    r"REMOTE_TOOL_DEVICE_UNREACHABLE"
    r"|REMOTE_TOOL_TIMEOUT"
    r"|REMOTE_TOOL_(?:ERROR|UNAVAILABLE|DISCONNECTED)"
    r"|device\s+unreachable"
    r"|terminal-[0-9a-f]{6}[^\n]{0,40}(?:超时|断开|断连|不可达|不可用|timeout|unreachable|disconnected)"
    r"|mcp\s*(?:server|tool|连接|链接)?\s*(?:disconnected|unreachable|timeout|断开|断连|不可达|超时)"
    r"|终端(?:连接|链接|工具)(?:已|一直)?(?:断开|断连|不可用|超时|失联)"
    r"|connection\s+(?:refused|reset|closed|timed\s*out)"
    r"|ECONNRESET|ECONNREFUSED|ETIMEDOUT"
    r"|temporarily\s+unavailable"
    r")"
)
_TOOL_BUDGET_EXHAUSTED_RE = re.compile(
    r"(?i)(?:"
    r"工具(?:调用|使用)?(?:次数|轮次|步数)?(?:已)?(?:达到|触及|超出|超过)?上限"
    r"|单轮(?:工具|步数)(?:配额|上限|限制)"
    r"|(?:达到|触及|超过).{0,10}(?:工具|步数|轮次)(?:调用)?上限"
    r"|无法继续调用(?:更多)?工具"
    r"|tool[\s_-]*(?:call|use|invocation)?[\s_-]*(?:limit|budget|cap)\b"
    r"|(?:reached|hit|exceeded)\s+(?:the\s+)?(?:max(?:imum)?\s+)?(?:step|turn|tool[\s_-]*call)s?\s*limit"
    r"|step[\s_-]*limit\s*(?:reached|exceeded|hit)"
    r"|out\s+of\s+tool\s+calls"
    r"|cannot\s+(?:make|invoke|run)\s+(?:any\s+)?more\s+tool\s+calls"
    r")"
)
_T3_CONTEXT_BLOCK_RE = re.compile(r'(?ms)\n*<t3_context\b[^>]*>.*?</t3_context>\s*')
_T3_ATTACHMENT_LINE_RE = re.compile(
    r'(?m)^(?:\[Attached (?:file|image)(?:\s+"[^\n]+" is saved at:|\s*:)[^\n]+\]|\[Image:\s*[^\n]+;\s*ref=[^\n]+\])\s*$'
)
_VOLATILE_TOKENS_RE = re.compile(
    r"(?i)"
    r"(?:\b20\d{2}-\d{2}-\d{2}(?:[t ]\d{1,2}:\d{2}(?::\d{2})?)?\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
    r"|第\s*\d+\s*(?:/\s*\d+\s*)?轮"
    r"|\bturn\s*\d+(?:\s*/\s*\d+)?\b"
    r"|#\d+\b"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|sec|secs|s|min|mins|m|hr|hrs|h|秒|分钟|小时|轮)\b)"
)


def split_goal_attachments(text: str) -> tuple[str, str]:
    """Separate trailing T3 attachment lines / <t3_context> blocks from a /goal objective."""
    if not isinstance(text, str) or not text:
        return ("", "")
    extras: list[str] = []

    def _collect(match: re.Match) -> str:
        chunk = match.group(0).strip()
        if chunk:
            extras.append(chunk)
        return "\n"

    cleaned = _T3_CONTEXT_BLOCK_RE.sub(_collect, text)
    cleaned = _T3_ATTACHMENT_LINE_RE.sub(_collect, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    suffix = "\n\n".join(extras).strip()
    return (cleaned, suffix)


_VERIFY_FLAG_RE = re.compile(
    r"""^\s*--verify(?:=|\s+)(?:"([^"]+)"|'([^']+)'|(\S+))\s*([\s\S]*)$"""
)
_CWD_FLAG_RE = re.compile(
    r"""^\s*--cwd(?:=|\s+)(?:"([^"]+)"|'([^']+)'|(\S+))\s*([\s\S]*)$"""
)
_MAX_FLAG_RE = re.compile(
    r"""^\s*--max(?:=|\s+)(\d+)\s*([\s\S]*)$"""
)
_PLAN_FLAG_RE = re.compile(
    r"""^\s*--plan(?:\s+([\s\S]*)|)$"""
)


def extract_verify_flag(text: str) -> tuple[str, str]:
    """Extract optional leading `--verify "<cmd>"` flag from a /goal objective string."""
    if not isinstance(text, str):
        return ("", "")
    m = _VERIFY_FLAG_RE.match(text)
    if not m:
        return ("", text.strip())
    cmd = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    rem = (m.group(4) or "").strip()
    return (cmd, rem)


def extract_goal_flags(text: str) -> tuple[dict, str]:
    """Extract leading `--plan`, `--verify`, `--cwd`, and `--max` flags in any order from a /goal objective."""
    opts: dict = {"verify_cmd": "", "verify_cwd": "", "max_turns": None, "plan_mode": False}
    if not isinstance(text, str):
        return (opts, "")
    rem = text.strip()
    while rem:
        m_p = _PLAN_FLAG_RE.match(rem)
        if m_p:
            opts["plan_mode"] = True
            rem = (m_p.group(1) or "").strip()
            continue
        m_v = _VERIFY_FLAG_RE.match(rem)
        if m_v:
            opts["verify_cmd"] = (m_v.group(1) or m_v.group(2) or m_v.group(3) or "").strip()
            rem = (m_v.group(4) or "").strip()
            continue
        m_c = _CWD_FLAG_RE.match(rem)
        if m_c:
            opts["verify_cwd"] = (m_c.group(1) or m_c.group(2) or m_c.group(3) or "").strip()
            rem = (m_c.group(4) or "").strip()
            continue
        m_m = _MAX_FLAG_RE.match(rem)
        if m_m:
            limit = int(m_m.group(1))
            if limit < 1 or limit > HARD_MAX_TURNS:
                raise ValueError(f"--max 仅支持 1 到 {HARD_MAX_TURNS} 之间的整数。")
            opts["max_turns"] = limit
            rem = (m_m.group(2) or "").strip()
            continue
        break
    return (opts, rem)


def _terminate_process_group(proc: subprocess.Popen, grace_seconds: float = 2.0) -> None:
    """Terminate a process group cleanly (SIGTERM -> grace -> SIGKILL)."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(OSError):
            proc.terminate()
    deadline = time.monotonic() + max(0.1, grace_seconds)
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=1.0)


def _build_verify_env() -> dict[str, str]:
    """Ensure non-login /bin/sh verify commands can find user-installed node/npm/pnpm/go/python."""
    env = dict(os.environ)
    home = os.path.expanduser("~")
    extra_dirs = [
        os.path.join(home, ".local", "bin"),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
        os.path.join(home, "Library", "pnpm"),
        os.path.join(home, ".volta", "bin"),
        os.path.join(home, ".bun", "bin"),
        os.path.join(home, "go", "bin"),
        os.path.join(home, ".cargo", "bin"),
    ]
    current = [d for d in env.get("PATH", "").split(":") if d]
    merged: list[str] = []
    for d in extra_dirs + current:
        if d and d not in merged and os.path.isdir(d):
            merged.append(d)
    if merged:
        env["PATH"] = ":".join(merged)
    return env


_PEER_VERIFY_HOSTS = ("win-mac", "lamac", "deemac")
_REMOTE_CWD_RE = re.compile(r"^(win-mac|lamac|deemac):(/.*)$", re.IGNORECASE)


def parse_remote_cwd(raw_cwd: str | None) -> tuple[str | None, str]:
    """Split an optional ``<node>:/path`` prefix into ``(node, path)``."""
    text = (raw_cwd or "").strip()
    m = _REMOTE_CWD_RE.match(text)
    if m:
        return (m.group(1).lower(), m.group(2))
    return (None, text)


def _local_verify_node_id() -> str:
    env_node = (os.environ.get("GEMINI_BRIDGE_NODE") or "").strip().lower()
    if env_node in _PEER_VERIFY_HOSTS:
        return env_node
    home = os.path.realpath(os.path.expanduser("~"))
    if home == "/Users/dee" or home.startswith("/Users/dee/"):
        return "deemac"
    try:
        import socket
        hn = socket.gethostname().lower()
        if "deemac" in hn:
            return "deemac"
        if "lamac" in hn or "macair1" in hn:
            return "lamac"
        if "win-mac" in hn or "winmac" in hn:
            return "win-mac"
    except OSError:
        pass
    return ""


def _candidate_verify_peers(path: str) -> list[str]:
    local_node = _local_verify_node_id()
    if path.startswith("/Users/layuncheng/") or path == "/Users/layuncheng":
        order = ["win-mac", "lamac"]
    elif path.startswith("/Users/dee/") or path == "/Users/dee":
        order = ["deemac"]
    else:
        order = ["win-mac", "lamac", "deemac"]
    return [h for h in order if h != local_node]


def _probe_remote_dir(host: str, path: str, timeout: float = 5.0) -> bool:
    try:
        res = subprocess.run(
            [
                "ssh",
                "-o", "BatchMode=yes",
                "-o", f"ConnectTimeout={max(2, int(timeout))}",
                host,
                f"test -d {shlex.quote(path)}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(3.0, timeout + 2.0),
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_verify_host_and_cwd(
    cwd: str | None,
    *,
    probe_timeout: float = 5.0,
) -> tuple[str | None, str]:
    """Resolve ``cwd`` to ``(remote_host_or_None, resolved_dir)`` across the 3-Mac cluster.

    Returns ``(None, "")`` when a non-empty ``cwd`` cannot be found locally or on any peer node.
    """
    explicit_host, path = parse_remote_cwd(cwd)
    if not path:
        return (None, os.path.expanduser("~"))
    local_node = _local_verify_node_id()
    if explicit_host:
        if explicit_host == local_node and os.path.isdir(path):
            return (None, path)
        if _probe_remote_dir(explicit_host, path, timeout=probe_timeout):
            return (explicit_host, path)
        return (None, "")
    if os.path.isdir(path):
        return (None, path)
    for peer in _candidate_verify_peers(path):
        if _probe_remote_dir(peer, path, timeout=probe_timeout):
            return (peer, path)
    return (None, "")


def is_host_verify_config_error(returncode: int, output: str, cwd: str | None = None) -> bool:
    """Return True when a verify failure is caused by a host-side path/template mismatch
    that the AI cannot resolve inside the target repository."""
    if returncode == 0:
        return False
    text = (output or "").strip()
    if text.startswith("HOST_VERIFY_CWD_MISSING:"):
        return True
    low = text.lower()
    explicit_host, raw_cwd = parse_remote_cwd(cwd)
    home_dir = os.path.realpath(os.path.expanduser("~"))
    is_non_repo_home = False
    if not raw_cwd:
        is_non_repo_home = True
    elif not explicit_host and os.path.isdir(raw_cwd):
        real_cwd = os.path.realpath(raw_cwd)
        if real_cwd == home_dir or (
            real_cwd in {os.path.join(home_dir, "Downloads"), os.path.join(home_dir, "Desktop")}
            and not os.path.isdir(os.path.join(real_cwd, ".git"))
        ):
            is_non_repo_home = True
    if is_non_repo_home and (
        ("enoent" in low and "package.json" in low)
        or "no such file or directory" in low
        or "go.mod file not found" in low
    ):
        return True
    return False


UI_LOOP_GATE = 'node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-run.mjs gate'
LEGACY_UI_LOOP_GATE = (
    'node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-preflight.mjs . --mode operate --with-skills'
    ' && node /ws/shared/qilaoshi-agent-loops/scripts/uiloop-gate.mjs .'
)


def loop_request_id(goal: dict) -> str:
    """Bind shared loop evidence to one Goal request. BugLoop already has its own ID."""
    objective = goal.get('objective', '')
    if '[Loop Preset Contract: bugloop]' in objective:
        return ''
    if not any(marker in objective for marker in ('[Loop Preset Contract: uiloop]', '[Loop Preset Contract: e2eloop:')):
        return ''
    verify = goal.get('verify_cmd', '')
    if '[Loop Preset Contract: uiloop]' in objective and verify not in (UI_LOOP_GATE, LEGACY_UI_LOOP_GATE):
        return ''
    if '[Loop Preset Contract: e2eloop:' in objective and 'project_verify.py e2e --scope' not in verify:
        return ''
    identity = json.dumps([goal.get('created_at'), objective, verify], ensure_ascii=False).encode()
    return hashlib.sha256(identity).hexdigest()[:32]


def ui_request_id(goal: dict) -> str:
    """Backward-compatible name used by the UI evidence path."""
    if '[Loop Preset Contract: uiloop]' not in goal.get('objective', ''):
        return ''
    return loop_request_id(goal)


def _loop_instructions(goal: dict) -> str:
    request = loop_request_id(goal)
    if not request:
        return ''
    if '[Loop Preset Contract: e2eloop:' in goal.get('objective', ''):
        return (f'E2E Loop request {request}. Before starting the E2E run, write this exact request ID to '
                '`.codex/loops/e2e-student/state/bridge-request-id`. Start a new run, run project_verify.py run --loop e2e '
                'and the E2E gate for this request. Do not reuse an older run-meta or receipt.\n')
    return (f'UI Loop request {request}. Before start set the top-level field '
            f'"bridgeRequestId":"{request}" in .uiloop/task.json. '
            'Resume only a session started for this request. Preserve prior work and archive a completed '
            'prior session before changing its task. If a different run is still open, report the blocker. '
            'Run start, the requested rounds, verify and a fresh independent review for this request. '
            'Never edit past evidence to make it match.\n')


def _ui_instructions(goal: dict) -> str:
    return _loop_instructions(goal)


# Run on the checkout host with the same Node used by the stock CLI. Its verify
# step already binds taskHash to the skill receipt and verifies the report bytes.
# The additional check binds that task to this Goal, even for unchanged source.
_UI_EVIDENCE = r'''
const fs = require('node:fs');
const [request, started, loop] = process.argv.slice(1);
const file = name => '.uiloop/' + name;
const read = name => JSON.parse(fs.readFileSync(file(name), 'utf8'));
try {
  if (loop === 'e2e') {
    const marker = '.codex/loops/e2e-student/state/bridge-request-id';
    const meta = '.codex/loops/e2e-student/state/.run-meta.json';
    const receipt = '.verify/e2e/receipt.json';
    const run = JSON.parse(fs.readFileSync(meta, 'utf8'));
    const proof = JSON.parse(fs.readFileSync(receipt, 'utf8'));
    const began = Math.floor(run.started_at_epoch * 1000);
    const verified = Date.parse(proof.at);
    const marked = Math.floor(fs.statSync(marker).mtimeMs);
    if (fs.readFileSync(marker, 'utf8').trim() !== request || marked < Number(started) ||
        run.loop !== 'e2e-student' || typeof run.run_id !== 'string' || !run.run_id.trim() ||
        typeof run.started_at_epoch !== 'number' || !Number.isFinite(began) || began < marked ||
        !Number.isFinite(verified) || verified < began || proof.e2eRun !== run.run_id ||
        !proof.id || [run, proof].some(v => v.bridgeRequestId !== undefined && v.bridgeRequestId !== request) ||
        fs.statSync(meta).mtimeMs < Number(started) ||
        fs.statSync(receipt).mtimeMs < Number(started)) throw Error('mismatch');
    process.exit(0);
  }
  const session = read('session.json');
  const raw = fs.readFileSync(file('task.json'));
  const hash = require('node:crypto').createHash('sha256').update(raw).digest('hex');
  const receipts = ['dom-probe.json', 'checker-verdict.json', 'skill-receipt.json'];
  const artifacts = [...receipts, 'uiloop-acceptance-report.html', 'session.json'];
  if (JSON.parse(raw).bridgeRequestId !== request || hash !== session.taskHash ||
      !session.id || session.complete !== true ||
      !receipts.every(name => read(name).runId === session.id) ||
      !artifacts.every(name => fs.statSync(file(name)).mtimeMs >= Number(started))) {
    throw Error('mismatch');
  }
} catch {
  console.error((loop === 'e2e' ? 'E2E_LOOP_STALE' : 'UI_LOOP_STALE') + ': missing or mismatched evidence for request ' + request);
  process.exit(1);
}
'''


def goal_verify_command(goal: dict) -> str:
    cmd = goal.get('verify_cmd') or ''
    request = loop_request_id(goal)
    if not request:
        return cmd
    loop = 'e2e' if '[Loop Preset Contract: e2eloop:' in goal.get('objective', '') else 'uiloop'
    guard = shlex.join(['node', '-e', _UI_EVIDENCE, request, str(int(goal['created_at'] * 1000)), loop])
    return f'{guard} && {cmd}'


def run_verify_command(
    verify_cmd: str,
    cwd: str | None = None,
    *,
    timeout: int = 120,
    cancelled: threading.Event | None = None,
) -> tuple[bool, int, str]:
    """Run an objective verification command before accepting [GOAL_STATUS: COMPLETE].

    Automatically routes over SSH to the owning peer Mac (win-mac/lamac/deemac) when
    ``cwd`` does not exist on the local host.
    """
    cmd = (verify_cmd or "").strip()
    if not cmd:
        return (True, 0, "")
    if cancelled is not None and cancelled.is_set():
        return (False, 130, "Verification command cancelled.")
    raw_cwd = (cwd or "").strip()
    remote_host, work_dir = resolve_verify_host_and_cwd(raw_cwd)
    if raw_cwd and not work_dir:
        return (
            False,
            2,
            f"HOST_VERIFY_CWD_MISSING: verification working directory does not exist on this host or reachable peer nodes: {raw_cwd}",
        )
    max_seconds = max(5, int(timeout))
    try:
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as out_f:
            if remote_host:
                remote_cmd = (
                    "export PATH=/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH; "
                    f"cd {shlex.quote(work_dir)} && {cmd}"
                )
                popen_argv = [
                    "ssh",
                    "-o", "BatchMode=yes",
                    "-o", "ConnectTimeout=8",
                    remote_host,
                    remote_cmd,
                ]
                popen_cwd = None
            else:
                popen_argv = ["/bin/sh", "-c", cmd]
                popen_cwd = work_dir
            proc = subprocess.Popen(
                popen_argv,
                cwd=popen_cwd,
                env=_build_verify_env(),
                stdout=out_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + max_seconds
            while proc.poll() is None:
                if cancelled is not None and cancelled.is_set():
                    _terminate_process_group(proc)
                    return (False, 130, "Verification command cancelled.")
                if time.monotonic() >= deadline:
                    _terminate_process_group(proc)
                    out_f.flush()
                    out_f.seek(0)
                    raw = out_f.read()
                    return (False, 124, f"Verification command timed out after {max_seconds}s.\n{raw[-1000:]}".strip())
                if cancelled is not None:
                    cancelled.wait(0.2)
                else:
                    time.sleep(0.2)
            out_f.flush()
            out_f.seek(0)
            out = (out_f.read() or "").strip()
            if len(out) > 2000:
                out = "...[truncated]\n" + out[-2000:]
            return (proc.returncode == 0, int(proc.returncode), out)
    except OSError as exc:
        return (False, 127, f"Failed to execute verification command: {exc}")


def build_verify_failed_prompt(goal: dict, verify_cmd: str, returncode: int, output: str) -> str:
    """Build continuation prompt when the model claimed COMPLETE but --verify failed."""
    next_turn = int(goal.get("iterations", 0)) + 1
    max_turns = int(goal.get("max_turns", DEFAULT_MAX_TURNS))
    obj = (goal.get("objective") or "").strip()
    if len(obj) > COMPACT_OBJECTIVE_CHARS:
        obj = " ".join(obj.split())[:COMPACT_OBJECTIVE_CHARS].rstrip() + "…"
    out_block = output.strip() or "(no output)"
    return (
        f"[Autonomous Goal Mode — Turn {next_turn}/{max_turns} · Verification Failed]\n"
        f"{_ui_instructions(goal)}"
        f"You ended the previous turn with `[GOAL_STATUS: COMPLETE]`, but the required hard verification command FAILED:\n"
        f"- Command: `{verify_cmd}`\n"
        f"- Exit code: `{returncode}`\n\n"
        f"<verify_output>\n{out_block}\n</verify_output>\n\n"
        "Diagnose the failure above, fix the root cause, re-verify until the command exits 0, "
        "and end your reply with the appropriate final-line `[GOAL_STATUS: CONTINUE|BLOCKED|COMPLETE]` marker.\n\n"
        f"<objective>\n{obj}\n</objective>\n"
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
    clean_rest, _ = split_goal_attachments(rest)
    check_text = clean_rest if clean_rest else rest
    lower = check_text.lower()
    if lower == "status" and not rest[len(check_text):].strip():
        return ("status", None)
    if lower in {"history", "log"} and not rest[len(check_text):].strip():
        return ("history", None)
    if lower == "plan" and not rest[len(check_text):].strip():
        return ("plan", None)
    plan_match = re.match(r"(?is)^plan\s+([\s\S]+)$", rest)
    if plan_match:
        return ("plan", plan_match.group(1).strip())
    if lower == "list" and not rest[len(check_text):].strip():
        return ("list", None)
    if lower == "pause" and not rest[len(check_text):].strip():
        return ("pause", None)
    if lower == "resume":
        return ("resume", None)
    resume_match = re.match(r"(?is)^resume\s+([\s\S]+)$", rest)
    if resume_match:
        return ("resume", resume_match.group(1).strip())
    if lower == "steer":
        raise ValueError("用法：`/goal steer <补充或纠正指令>`")
    steer_match = re.match(r"(?is)^steer\s+([\s\S]+)$", rest)
    if steer_match:
        note = steer_match.group(1).strip()
        if len(note) > MAX_OBJECTIVE_CHARS:
            raise ValueError(f"补充指令过长（{len(note)} 字符，上限 {MAX_OBJECTIVE_CHARS} 字符）。")
        return ("steer", note)
    if lower in {"clear", "off", "stop", "cancel"} and not rest[len(check_text):].strip():
        return ("clear", None)
    if lower in {"complete", "done"} and not rest[len(check_text):].strip():
        return ("complete", None)
    max_match = re.fullmatch(r"max\s+(\d+)", lower)
    if max_match and not rest[len(check_text):].strip():
        limit = int(max_match.group(1))
        if limit < 1 or limit > HARD_MAX_TURNS:
            raise ValueError(f"/goal max 仅支持 1 到 {HARD_MAX_TURNS} 之间的整数。")
        return ("max", limit)
    verify_match = re.match(r"(?is)^verify(?:\s+([\s\S]+))?$", rest)
    if verify_match:
        vcmd = (verify_match.group(1) or "").strip()
        if not vcmd:
            return ("verify_status", None)
        if vcmd.lower() in {"off", "none", "clear"}:
            return ("verify", "")
        return ("verify", vcmd)
    if len(check_text) > MAX_OBJECTIVE_CHARS:
        raise ValueError(
            f"目标描述过长（{len(check_text)} 字符，上限 {MAX_OBJECTIVE_CHARS} 字符）。"
            "建议把详细需求写入文件，在 /goal 中引用文件路径。"
        )
    return ("set", rest)


def normalize_reply_hash(text: str) -> str:
    cleaned = strip_goal_status_tag(text or "")
    normalized = " ".join(cleaned.split()).strip().lower()
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:16]


def normalize_reply_for_similarity(text: str) -> str:
    """Normalize reply text for fuzzy stagnation checks by removing volatile counters/timestamps."""
    cleaned = strip_goal_status_tag(text or "")
    cleaned = _VOLATILE_TOKENS_RE.sub(" ", cleaned)
    normalized = " ".join(cleaned.split()).strip().lower()
    return normalized[:_PREVIEW_MAX_CHARS]


def is_reply_stagnant(
    prev_hash: str,
    prev_preview: str,
    cur_hash: str,
    cur_preview: str,
    *,
    threshold: float = STAGNANT_SIMILARITY_THRESHOLD,
) -> bool:
    """Return True when two consecutive replies are identical or near-identical."""
    if prev_hash and cur_hash == prev_hash:
        return True
    if len(prev_preview) >= 10 and len(cur_preview) >= 10:
        ratio = difflib.SequenceMatcher(None, prev_preview, cur_preview).ratio()
        if ratio >= threshold:
            return True
    return False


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
    detail = re.sub(r"\\([\[\]_\\])", r"\1", (last.group(2) or "")).strip()
    return (kind, detail)


def is_transient_tool_disconnect_reply(text: str) -> bool:
    """Return True when a reply looks like a transient MCP/terminal tool disconnect rather than real stagnation."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_TRANSIENT_TOOL_ERROR_RE.search(text))


def is_tool_budget_exhausted_reply(text: str) -> bool:
    """Return True when a reply indicates Task Mode hit its per-turn tool-call/step limit."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_TOOL_BUDGET_EXHAUSTED_RE.search(text))


_GOAL_PLAN_BLOCK_RE = re.compile(
    r"(?is)`?\\?\[GOAL\\?_PLAN\\?\]`?\s*([\s\S]*?)\s*`?\\?\[/GOAL\\?_PLAN\\?\]`?"
)
_GOAL_PLAN_WRAPPER_RE = re.compile(
    r"(?im)^\s*`?\\?\[/?GOAL\\?_PLAN\\?\]`?\s*$"
)
_MILESTONE_LINE_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)])\s*(?:\\?\[(x|X|/|~|\s|done|completed|in_progress|pending)\\?\]|([✅🔄⏳☐⬜]))\s*(.+?)\s*$"
)


def _normalize_milestone_status(token: str) -> str:
    tok = (token or "").strip().lower()
    if tok in {"x", "done", "completed", "✅"}:
        return "completed"
    if tok in {"/", "~", "in_progress", "🔄"}:
        return "in_progress"
    return "pending"


def extract_goal_milestones(text: str) -> list[dict]:
    """Extract stage milestones from the last `[GOAL_PLAN]...[/GOAL_PLAN]` block in a reply."""
    if not isinstance(text, str) or not text.strip():
        return []
    matches = list(_GOAL_PLAN_BLOCK_RE.finditer(text))
    if not matches:
        return []
    body = matches[-1].group(1) or ""
    out: list[dict] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _MILESTONE_LINE_RE.match(line)
        if not m:
            continue
        status = _normalize_milestone_status(m.group(1) or m.group(2) or "")
        title = re.sub(r"\s+", " ", (m.group(3) or "").strip())
        if not title:
            continue
        if len(title) > 120:
            title = title[:119].rstrip() + "…"
        out.append({"title": title, "status": status})
        if len(out) >= MAX_MILESTONES:
            break
    return out


def parse_manual_milestones(text: str) -> list[dict]:
    """Parse user-supplied `/goal plan <item1>; <item2>; ...` or checklist lines into milestones."""
    if not isinstance(text, str) or not text.strip():
        return []
    out: list[dict] = []
    raw_items = re.split(r"[\n;；|]+", text.strip())
    for raw in raw_items:
        item = raw.strip()
        if not item:
            continue
        m = _MILESTONE_LINE_RE.match(item)
        if m:
            status = _normalize_milestone_status(m.group(1) or m.group(2) or "")
            title = re.sub(r"\s+", " ", (m.group(3) or "").strip())
        else:
            title = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", item).strip()
            status = "pending"
        if not title:
            continue
        if len(title) > 120:
            title = title[:119].rstrip() + "…"
        out.append({"title": title, "status": status})
        if len(out) >= MAX_MILESTONES:
            break
    return out


def format_goal_milestones_md(milestones: list[dict]) -> str:
    """Format milestones as a compact markdown checklist."""
    if not milestones:
        return ""
    marks = {"completed": "x", "in_progress": "/", "pending": " "}
    lines = []
    for item in milestones[:MAX_MILESTONES]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        mark = marks.get(str(item.get("status") or "pending"), " ")
        lines.append(f"- [{mark}] {title}")
    return "\n".join(lines)


def format_goal_plan_view(goal: dict | None) -> str:
    if not goal:
        return "当前会话没有设置 Goal，暂无阶段计划。"
    milestones = goal.get("milestones") if isinstance(goal.get("milestones"), list) else []
    if not milestones:
        return (
            "🎯 当前 Goal 尚未拆分阶段检查点。\n"
            "- 可发送 `/goal plan 阶段1; 阶段2; 阶段3` 手动设定，或在启动时使用 `/goal --plan <目标>` 自动拆解。"
        )
    done_cnt = sum(1 for m in milestones if isinstance(m, dict) and m.get("status") == "completed")
    badges = {"completed": "✅", "in_progress": "🔄", "pending": "⬜"}
    lines = [f"🗺️ **Goal 阶段检查点**（已完成 {done_cnt}/{len(milestones)}）："]
    for idx, m in enumerate(milestones, start=1):
        if not isinstance(m, dict):
            continue
        badge = badges.get(str(m.get("status") or "pending"), "⬜")
        lines.append(f"{idx}. {badge} {m.get('title', '')}")
    return "\n".join(lines)


def detect_turn_pacing_remediation(
    goal: dict | None,
    *,
    turn_elapsed: float,
    turn_tool_calls: int,
    budget_rollover: bool,
) -> list[str]:
    """Silently derive auto-remediation pacing rules when a turn runs too long or burns tool budget repeatedly."""
    hints: list[str] = []
    elapsed = max(0.0, float(turn_elapsed or 0.0))
    tc = max(0, int(turn_tool_calls or 0))
    if elapsed >= SLOW_TURN_THRESHOLD_S:
        hints.append(
            f"Previous turn took {format_duration(elapsed)} (slow-turn auto-remediation): "
            "detach any shell command expected to run >15s (`cmd > /tmp/job.log 2>&1 </dev/null &`), "
            "narrow this turn to 1 concrete milestone, and wrap up earlier with `[GOAL_STATUS: CONTINUE]`."
        )
    history = goal.get("turn_history") if isinstance(goal, dict) and isinstance(goal.get("turn_history"), list) else []
    prev_entry = history[-2] if len(history) >= 2 and isinstance(history[-2], dict) else None
    cur_high_burn = bool(budget_rollover) or tc >= TOOL_BUDGET_HIGH_WATERMARK
    prev_high_burn = bool(
        prev_entry
        and (
            prev_entry.get("outcome") == "rollover"
            or int(prev_entry.get("tool_calls") or 0) >= TOOL_BUDGET_HIGH_WATERMARK
        )
    )
    if cur_high_burn and prev_high_burn:
        hints.append(
            "Consecutive high tool-call turns detected (budget auto-remediation): "
            "consolidate multi-step checks/edits into a single compound script, batch independent reads/edits in parallel, "
            "or delegate wide fan-out exploration to subagents with independent tool budgets."
        )
    return hints


def strip_goal_status_tag(text: str) -> str:
    """Remove machine-readable [GOAL_STATUS: ...] and [GOAL_PLAN] wrapper markers for clean display."""
    if not isinstance(text, str):
        return ""
    cleaned = _STATUS_TAG_RE.sub("", text)
    cleaned = _STATUS_TAG_INLINE_RE.sub("", cleaned)
    cleaned = _GOAL_PLAN_WRAPPER_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned if cleaned else text.strip()


_CHECKPOINT_SIGNAL_RE = re.compile(
    r"(?i)(?:\[checkpoint\]|已完成|下一步|剩余|待办|阻塞|验证结果|done\s*:|remaining\s*:|next(?:\s+step)?\s*:)"
)


def extract_checkpoint_excerpt(reply_text: str, *, max_chars: int = 360) -> str:
    """Extract high-signal checkpoint lines (or fallback to tail lines) to anchor progress across compaction."""
    cleaned = strip_goal_status_tag(reply_text or "").strip()
    if not cleaned:
        return ""
    lines = [line.strip() for line in cleaned.splitlines() if line.strip() and not line.strip().startswith("```")]
    if not lines:
        return ""
    signal_lines = [line for line in lines if _CHECKPOINT_SIGNAL_RE.search(line)]
    chosen = signal_lines[-4:] if signal_lines else lines[-4:]
    joined = " | ".join(chosen)
    if len(joined) > max_chars:
        joined = "…" + joined[-(max_chars - 1):].lstrip()
    return joined


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds or 0)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def build_initial_prompt(goal: dict, *, attachment_suffix: str = "", plan_mode: bool = False) -> str:
    objective = goal["objective"]
    max_turns = goal["max_turns"]
    plan_rule = (
        "1b. Stage milestones (REQUIRED — `--plan` enabled): on Turn 1, decompose <objective> into 3–6 concrete stage milestones inside a `[GOAL_PLAN]` block:\n"
        "   [GOAL_PLAN]\n"
        "   - [x] Stage 1: <completed milestone>\n"
        "   - [/] Stage 2: <active milestone>\n"
        "   - [ ] Stage 3: <remaining milestone>\n"
        "   [/GOAL_PLAN]\n"
        "   Update this block whenever a milestone changes state so the live checklist stays accurate.\n"
        if plan_mode
        else (
            "1b. Stage milestones (recommended for multi-step goals): maintain a 3–6 item `[GOAL_PLAN]` checklist "
            "(`- [x]` done, `- [/]` in progress, `- [ ]` pending) wrapped in `[GOAL_PLAN]...[/GOAL_PLAN]` whenever stages change.\n"
        )
    )
    prompt = (
        "You are operating in persistent Goal Mode (adapted from Codex / claude-goal).\n"
        f"Turn budget for this run: up to {max_turns} autonomous turns.\n\n"
        f"{_ui_instructions(goal)}"
        "<objective>\n"
        f"{objective}\n"
        "</objective>\n\n"
        "Execution & completion-audit rules:\n"
        "1. Work methodically in verifiable checkpoints (observe -> decide -> act -> validate -> review). "
        "At the end of each non-final turn, state a concise checkpoint (`[CHECKPOINT] 已完成: ... | 剩余: ... | 下一步: ...`) so progress survives context compaction.\n"
        f"{plan_rule}"
        "2. Task Mode tool-budget pacing: each single turn has a hard per-turn tool-call/step limit, while Goal Mode automatically grants you a fresh tool budget whenever you end with `[GOAL_STATUS: CONTINUE]`. "
        "Batch independent reads/edits in parallel, combine multi-step shell checks into one compound command, delegate wide fan-out work to subagents (independent budgets), and proactively wrap up cleanly at a milestone with `[CHECKPOINT]` + `[GOAL_STATUS: CONTINUE]` before hitting the per-turn tool wall.\n"
        "3. Do NOT stop prematurely with a plan-only answer when you can execute the next step directly.\n"
        "4. Before declaring completion, run a concrete completion audit using observable evidence (files, tests, command outputs, or live checks) proving every requirement in <objective> is satisfied.\n"
        "5. Stop and ask the user ONLY for a genuine external blocker, missing credentials/info you cannot derive, or an irreversible high-risk decision (do NOT mark `BLOCKED` just for hitting the per-turn tool-call limit—use `CONTINUE` instead).\n"
        "6. End your reply with EXACTLY ONE status marker on its own final line:\n"
        "   - `[GOAL_STATUS: CONTINUE]` if more work or verification remains (Bridge will automatically send the next turn with a refreshed tool budget).\n"
        "   - `[GOAL_STATUS: COMPLETE]` ONLY after your completion audit confirms the objective is fully achieved.\n"
        "   - `[GOAL_STATUS: BLOCKED: <concise reason>]` if you cannot proceed without user input.\n"
    )
    if attachment_suffix:
        prompt = f"{prompt}\n{attachment_suffix}\n"
    return prompt


def build_continuation_prompt(
    goal: dict,
    *,
    is_resume: bool = False,
    unmarked_nudge: bool = False,
    tool_retry_nudge: bool = False,
    budget_rollover: bool = False,
    prev_tool_calls: int = 0,
    steer_note: str = "",
    last_checkpoint: str = "",
    attachment_suffix: str = "",
    auto_pace_hints: list[str] | None = None,
) -> str:
    next_turn = int(goal.get("iterations", 0)) + 1
    max_turns = int(goal.get("max_turns", DEFAULT_MAX_TURNS))
    elapsed = format_duration(float(goal.get("elapsed_seconds") or 0.0))
    header = (
        f"[Goal Mode Resumed — Turn {next_turn}/{max_turns}, elapsed {elapsed}]"
        if is_resume
        else f"[Goal Mode Continuation — Turn {next_turn}/{max_turns}, elapsed {elapsed}]"
    )
    objective = goal["objective"]
    use_full = (
        is_resume
        or bool(steer_note)
        or next_turn <= 2
        or (next_turn % FULL_OBJECTIVE_INTERVAL == 0)
        or len(objective) <= COMPACT_OBJECTIVE_CHARS
    )
    if use_full:
        obj_body = objective
    else:
        one_line = " ".join(objective.split())
        obj_body = one_line[:COMPACT_OBJECTIVE_CHARS].rstrip() + "… (full objective already in session history)"

    steer_block = (
        f"\n<user_steering>\n{steer_note.strip()}\n</user_steering>\n"
        if steer_note and steer_note.strip()
        else ""
    )
    milestones = goal.get("milestones") if isinstance(goal.get("milestones"), list) else []
    milestones_md = format_goal_milestones_md(milestones)
    milestones_block = (
        f"\n<milestones>\n{milestones_md}\n"
        "(Update the `[GOAL_PLAN]...[/GOAL_PLAN]` block whenever a milestone changes state.)\n"
        "</milestones>\n"
        if milestones_md
        else ""
    )
    pace_lines = [str(h).strip() for h in (auto_pace_hints or ()) if str(h or "").strip()]
    auto_pace_block = (
        "\n<auto_pace>\n" + "\n".join(f"- {h}" for h in pace_lines) + "\n</auto_pace>\n"
        if pace_lines
        else ""
    )
    history_entries = goal.get("turn_history") if isinstance(goal.get("turn_history"), list) else []
    recent_progress_block = ""
    if len(history_entries) >= 2 and (is_resume or budget_rollover or (next_turn % FULL_OBJECTIVE_INTERVAL == 0)):
        recent_lines = []
        for entry in history_entries[-4:]:
            if not isinstance(entry, dict):
                continue
            t_no = entry.get("turn", "?")
            t_out = entry.get("outcome", "continue")
            t_cp = str(entry.get("checkpoint") or "").strip()
            if t_cp:
                recent_lines.append(f"- Turn {t_no} [{t_out}]: {t_cp}")
        if recent_lines:
            recent_progress_block = "\n<recent_progress>\n" + "\n".join(recent_lines) + "\n</recent_progress>\n"
    checkpoint_block = (
        f"{milestones_block}{recent_progress_block}{auto_pace_block}"
        f"\n<previous_checkpoint>\n{last_checkpoint.strip()}\n</previous_checkpoint>\n"
        if last_checkpoint and last_checkpoint.strip() and (is_resume or budget_rollover or next_turn >= 3)
        else f"{milestones_block}{recent_progress_block}{auto_pace_block}"
    )

    if budget_rollover:
        calls_note = f" ({int(prev_tool_calls)} tool calls observed)" if int(prev_tool_calls or 0) > 0 else ""
        prompt = (
            f"{header}\n"
            f"Your previous turn hit Task Mode's per-turn tool-call/step cap{calls_note}; your tool budget is now refreshed for this new turn.\n"
            f"{steer_block}\n"
            "<objective>\n"
            f"{obj_body}\n"
            "</objective>\n"
            f"{checkpoint_block}\n"
            "Rules for this refreshed turn:\n"
            "- Pick up immediately from `<previous_checkpoint>`; do NOT re-read or repeat completed steps.\n"
            "- Batch independent reads/edits in parallel or combine multi-step shell checks into one script to conserve tool calls.\n"
            "- If substantial work still remains, wrap up cleanly BEFORE hitting the tool cap with `[CHECKPOINT] 已完成: ... | 剩余: ... | 下一步: ...` and `[GOAL_STATUS: CONTINUE]`.\n"
            "- End with EXACTLY ONE final-line status marker: `[GOAL_STATUS: CONTINUE]`, `[GOAL_STATUS: COMPLETE]`, or `[GOAL_STATUS: BLOCKED: <reason>]`.\n"
        )
    elif tool_retry_nudge:
        prompt = (
            f"{header}\n"
            "Your previous turn encountered a transient tool/device connection error or timeout.\n"
            "Before retrying: use the mounted unified Cloud Terminal MCP (`mesh_nodes` / `node` parameter), "
            "and for commands that may run >15s "
            "(SSH, tests, builds, E2E) add `ConnectTimeout=8` or run them detached (`> /tmp/job.log 2>&1 </dev/null &`).\n"
            "Retry the interrupted step once now. If the required tool/device is still unreachable after retrying, "
            "report the exact error and end with `[GOAL_STATUS: BLOCKED: <concise reason>]`; otherwise continue normally.\n\n"
            "<objective>\n"
            f"{obj_body}\n"
            "</objective>\n"
            f"{checkpoint_block}"
        )
    elif unmarked_nudge:
        prompt = (
            f"{header}\n"
            "Your previous reply omitted the required final-line `[GOAL_STATUS: ...]` marker.\n"
            "Do NOT repeat completed work. Immediately evaluate your current state against the objective:\n"
            "- If the objective is already fully satisfied and verified, reply briefly and end with `[GOAL_STATUS: COMPLETE]`.\n"
            "- If you are waiting for user input, confirmation, or an external blocker, end with `[GOAL_STATUS: BLOCKED: <reason>]`.\n"
            "- Otherwise execute the next concrete step and end with `[GOAL_STATUS: CONTINUE]`.\n\n"
            "<objective>\n"
            f"{obj_body}\n"
            "</objective>\n"
            f"{checkpoint_block}"
        )
    else:
        lead = (
            "Apply the user steering instruction below immediately and continue working toward the active objective without waiting for manual prompting."
            if steer_block
            else "Continue working toward the active objective below without waiting for manual prompting."
        )
        prompt = (
            f"{header}\n"
            f"{lead}\n"
            f"{steer_block}\n"
            "<objective>\n"
            f"{obj_body}\n"
            "</objective>\n"
            f"{checkpoint_block}\n"
            "Rules for this turn:\n"
            "- Pick up immediately from your previous checkpoint; do not repeat completed steps.\n"
            "- Run concrete verification (tests, build, diff, or observable checks) before declaring completion.\n"
            "- End with EXACTLY ONE final-line status marker: "
            "`[GOAL_STATUS: CONTINUE]`, `[GOAL_STATUS: COMPLETE]`, or `[GOAL_STATUS: BLOCKED: <reason>]`.\n"
        )
    prompt = _ui_instructions(goal) + prompt
    if attachment_suffix:
        prompt = f"{prompt}\n{attachment_suffix}\n"
    return prompt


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


def format_goal_turn_badge(turn_num: int, max_turns: int, elapsed_seconds: float = 0.0) -> str:
    """Compact live progress badge prefixed onto ACP tool_call titles during a Goal turn."""
    turn = max(1, int(turn_num))
    limit = max(1, int(max_turns))
    if float(elapsed_seconds or 0.0) >= 1.0:
        return f"[Goal 第 {turn}/{limit} 轮 · {format_duration(float(elapsed_seconds))}]"
    return f"[Goal 第 {turn}/{limit} 轮]"


def format_goal_turn_header(
    turn_num: int,
    max_turns: int,
    elapsed_seconds: float = 0.0,
    *,
    first_in_request: bool = False,
) -> str:
    """Markdown turn divider inserted at the start of every Goal-driven assistant reply."""
    turn = max(1, int(turn_num))
    limit = max(1, int(max_turns))
    if float(elapsed_seconds or 0.0) >= 1.0:
        header = f"**🎯 Goal 第 {turn}/{limit} 轮（累计耗时 {format_duration(float(elapsed_seconds))}）**"
    else:
        header = f"**🎯 Goal 第 {turn}/{limit} 轮**"
    return f"{header}\n\n" if first_in_request else f"\n\n{header}\n\n"


def build_goal_plan_entries(
    goal: dict,
    *,
    current_turn: int | None = None,
    stage_text: str = "",
    status_override: str | None = None,
    reason: str = "",
) -> list[dict]:
    """Build standard ACP `sessionUpdate: "plan"` entries for T3 Code's live Goal checklist."""
    status = str(status_override or goal.get("status") or "active")
    iterations = max(0, int(goal.get("iterations") or 0))
    max_turns = max(1, int(goal.get("max_turns") or DEFAULT_MAX_TURNS))
    elapsed = format_duration(float(goal.get("elapsed_seconds") or 0.0))
    objective = " ".join(str(goal.get("objective") or "").split())
    if len(objective) > 120:
        objective = objective[:119].rstrip() + "…"
    note = " ".join(str(reason or goal.get("last_reason") or "").split())
    if len(note) > 120:
        note = note[:119].rstrip() + "…"
    stage = " ".join(str(stage_text or "").split())
    if len(stage) > 120:
        stage = stage[:119].rstrip() + "…"

    milestones = [
        m for m in (goal.get("milestones") if isinstance(goal.get("milestones"), list) else [])
        if isinstance(m, dict) and str(m.get("title") or "").strip()
    ]

    def _append_milestone_entries(target: list[dict], *, force_status: str | None = None) -> None:
        for idx, m in enumerate(milestones[:MAX_MILESTONES], start=1):
            st = force_status or str(m.get("status") or "pending")
            if st not in {"completed", "in_progress", "pending", "cancelled"}:
                st = "pending"
            title = str(m.get("title") or "").strip()
            target.append({"content": f"M{idx}：{title}", "priority": "medium", "status": st})

    if status == "completed":
        entries = [
            {"content": f"🎯 目标：{objective}", "priority": "high", "status": "completed"},
            {
                "content": f"✅ 轮次进度：已完成 {iterations}/{max_turns} 轮（累计耗时 {elapsed}）",
                "priority": "high",
                "status": "completed",
            },
        ]
        _append_milestone_entries(entries, force_status="completed")
        if note:
            entries.append({"content": f"📌 验收说明：{note}", "priority": "medium", "status": "completed"})
        return entries

    if status == "cancelled":
        entries = [
            {"content": f"🎯 目标：{objective}", "priority": "high", "status": "cancelled"},
            {
                "content": f"🛑 已停止当前轮次（已完成 {iterations}/{max_turns} 轮 · 累计耗时 {elapsed}）",
                "priority": "high",
                "status": "completed" if iterations > 0 else "cancelled",
            },
        ]
        _append_milestone_entries(entries)
        return entries

    if status in {"paused", "blocked"}:
        label = _GOAL_STATUS_ZH.get(status, status)
        entries = [
            {"content": f"🎯 目标：{objective}", "priority": "high", "status": "pending"},
            {
                "content": f"📊 轮次进度：已完成 {iterations}/{max_turns} 轮（累计耗时 {elapsed}）",
                "priority": "high",
                "status": "completed" if iterations > 0 else "pending",
            },
        ]
        _append_milestone_entries(entries)
        entries.append(
            {
                "content": f"⏸️ {label}：{note or '发送 /goal resume 可继续推进'}",
                "priority": "medium",
                "status": "pending",
            }
        )
        return entries

    turn = max(1, int(current_turn if current_turn is not None else (iterations + 1)))
    entries = [
        {"content": f"🎯 目标：{objective}", "priority": "high", "status": "in_progress"},
        {
            "content": f"🔄 轮次进度：正在推进第 {turn}/{max_turns} 轮（已完成 {iterations} 轮 · 累计耗时 {elapsed}）",
            "priority": "high",
            "status": "in_progress",
        },
    ]
    _append_milestone_entries(entries)
    if stage:
        entries.append({"content": f"⚡ 当前阶段：{stage}", "priority": "medium", "status": "in_progress"})
    elif not milestones:
        checkpoint = extract_checkpoint_excerpt(goal.get("last_reply_preview") or "", max_chars=120)
        checkpoint_line = " ".join(checkpoint.split())
        if checkpoint_line:
            if len(checkpoint_line) > 120:
                checkpoint_line = checkpoint_line[:119].rstrip() + "…"
            entries.append({"content": f"📌 上轮进展：{checkpoint_line}", "priority": "medium", "status": "completed"})
    return entries


def format_goal_status(goal: dict | None) -> str:
    if not goal:
        return (
            "当前会话没有设置 Goal。\n"
            "用法：`/goal [--plan] <目标描述>` 启动自动推进，`/goal list` 查看所有活跃 Goal，或 `/goal max <N>` 调整最大续跑轮数。"
        )
    status_label = _GOAL_STATUS_ZH.get(goal["status"], goal["status"])
    elapsed = format_duration(float(goal.get("elapsed_seconds") or 0.0))
    total_tools = int(goal.get("total_tool_calls") or 0)
    rollovers = int(goal.get("rollover_count") or 0)
    telemetry_parts = [f"累计耗时 {elapsed}"]
    if total_tools > 0:
        telemetry_parts.append(f"工具调用 {total_tools} 次")
    if rollovers > 0:
        telemetry_parts.append(f"自动续杯 {rollovers} 次")
    lines = [
        f"🎯 **当前 Goal 状态**：{status_label}",
        f"- **目标**：{goal['objective']}",
        f"- **进度**：已完成 {goal['iterations']} / {goal['max_turns']} 轮（{' · '.join(telemetry_parts)}）",
    ]
    milestones = goal.get("milestones") if isinstance(goal.get("milestones"), list) else []
    if milestones:
        done_cnt = sum(1 for m in milestones if isinstance(m, dict) and m.get("status") == "completed")
        active_m = next((m.get("title") for m in milestones if isinstance(m, dict) and m.get("status") == "in_progress"), None)
        active_note = f"（当前：{active_m}）" if active_m else ""
        lines.append(f"- **阶段检查点**：已完成 {done_cnt}/{len(milestones)}{active_note}")
    if goal.get("verify_cmd"):
        vcwd_note = f"（目录：`{goal['verify_cwd']}`）" if goal.get("verify_cwd") else ""
        lines.append(f"- **硬验收**：`{goal['verify_cmd']}`{vcwd_note}")
    if goal.get("last_reason"):
        lines.append(f"- **说明**：{goal['last_reason']}")
    lines.append(
        "- **可用命令**：`/goal plan` | `/goal log` | `/goal steer <补充>` | `/goal verify [cmd|off]` | `/goal pause` | `/goal resume [补充]` | `/goal complete` | `/goal off` | `/goal max <N>` | `/goal list`"
    )
    return "\n".join(lines)


def format_goal_history(goal: dict | None) -> str:
    if not goal:
        return "当前会话没有设置 Goal，暂无推进日志。"
    entries = goal.get("turn_history") if isinstance(goal.get("turn_history"), list) else []
    if not entries:
        return f"🎯 当前 Goal 尚无轮次记录（状态：{_GOAL_STATUS_ZH.get(goal.get('status', ''), goal.get('status', ''))}）。"
    outcome_badges = {
        "complete": "✅ 完成",
        "continue": "🔄 推进",
        "rollover": "⚡ 配额续杯",
        "verify_fail": "🧪 验收失败",
        "blocked": "⏸️ 阻塞",
        "disconnect": "🔌 瞬断重试",
        "unmarked": "⚠️ 无标记",
    }
    lines = [f"📜 **Goal 推进日志**（最近 {len(entries)} 轮 / 共 {goal.get('iterations', 0)} 轮）："]
    for item in entries:
        if not isinstance(item, dict):
            continue
        turn_no = item.get("turn", "?")
        dur = format_duration(float(item.get("elapsed_s") or 0.0))
        tc = int(item.get("tool_calls") or 0)
        badge = outcome_badges.get(str(item.get("outcome") or "continue"), str(item.get("outcome") or "continue"))
        cp = str(item.get("checkpoint") or "").strip() or "（无摘要）"
        if len(cp) > 160:
            cp = cp[:159].rstrip() + "…"
        tc_part = f" · {tc} 次工具" if tc > 0 else ""
        lines.append(f"- **第 {turn_no} 轮** [{badge}]（{dur}{tc_part}）：{cp}")
    return "\n".join(lines)


def format_goal_list(goals: list[dict]) -> str:
    if not goals:
        return "当前本机没有未完成的 Goal（active / paused / blocked）。"
    lines = [f"🎯 **未完成的 Goal 列表**（共 {len(goals)} 个）："]
    for g in goals:
        status_label = _GOAL_STATUS_ZH.get(g.get("status", ""), g.get("status", ""))
        elapsed = format_duration(float(g.get("elapsed_seconds") or 0.0))
        obj = " ".join(str(g.get("objective") or "").split())
        if len(obj) > 80:
            obj = obj[:79].rstrip() + "…"
        scope = g.get("scope") or "-"
        reason = f" — {g['last_reason']}" if g.get("last_reason") else ""
        lines.append(
            f"- `[{status_label}]` `{scope}`（{g.get('iterations', 0)}/{g.get('max_turns', DEFAULT_MAX_TURNS)} 轮，{elapsed}）：{obj}{reason}"
        )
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
                    max_turns INTEGER NOT NULL DEFAULT 500,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                    last_reason TEXT NOT NULL DEFAULT '',
                    last_reply_hash TEXT NOT NULL DEFAULT '',
                    stagnant_streak INTEGER NOT NULL DEFAULT 0,
                    last_reply_preview TEXT NOT NULL DEFAULT '',
                    unmarked_streak INTEGER NOT NULL DEFAULT 0,
                    verify_cmd TEXT NOT NULL DEFAULT '',
                    verify_cwd TEXT NOT NULL DEFAULT '',
                    total_tool_calls INTEGER NOT NULL DEFAULT 0,
                    rollover_count INTEGER NOT NULL DEFAULT 0,
                    turn_history TEXT NOT NULL DEFAULT '[]',
                    milestones TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(goal)").fetchall()}
            if "last_reply_preview" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN last_reply_preview TEXT NOT NULL DEFAULT ''")
            if "unmarked_streak" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN unmarked_streak INTEGER NOT NULL DEFAULT 0")
            if "verify_cmd" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN verify_cmd TEXT NOT NULL DEFAULT ''")
            if "verify_cwd" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN verify_cwd TEXT NOT NULL DEFAULT ''")
            if "total_tool_calls" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN total_tool_calls INTEGER NOT NULL DEFAULT 0")
            if "rollover_count" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN rollover_count INTEGER NOT NULL DEFAULT 0")
            if "turn_history" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN turn_history TEXT NOT NULL DEFAULT '[]'")
            if "milestones" not in cols:
                conn.execute("ALTER TABLE goal ADD COLUMN milestones TEXT NOT NULL DEFAULT '[]'")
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
    def _parse_turn_history(raw) -> list[dict]:
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)][-MAX_TURN_HISTORY:]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [x for x in parsed if isinstance(x, dict)][-MAX_TURN_HISTORY:]
            except ValueError:
                pass
        return []

    @staticmethod
    def _parse_milestones(raw) -> list[dict]:
        items = raw
        if isinstance(raw, str) and raw.strip():
            try:
                items = json.loads(raw)
            except ValueError:
                items = []
        if not isinstance(items, list):
            return []
        out = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            if not title:
                continue
            st = str(entry.get("status") or "pending").strip().lower()
            if st not in {"completed", "in_progress", "pending"}:
                st = "pending"
            out.append({"title": title[:120], "status": st})
            if len(out) >= MAX_MILESTONES:
                break
        return out

    @staticmethod
    def _row_to_dict(row) -> dict:
        keys = set(row.keys())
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
            "last_reply_preview": (row["last_reply_preview"] or "") if "last_reply_preview" in keys else "",
            "unmarked_streak": int(row["unmarked_streak"]) if "unmarked_streak" in keys else 0,
            "verify_cmd": (row["verify_cmd"] or "") if "verify_cmd" in keys else "",
            "verify_cwd": (row["verify_cwd"] or "") if "verify_cwd" in keys else "",
            "total_tool_calls": int(row["total_tool_calls"]) if "total_tool_calls" in keys else 0,
            "rollover_count": int(row["rollover_count"]) if "rollover_count" in keys else 0,
            "turn_history": GoalStore._parse_turn_history(row["turn_history"]) if "turn_history" in keys else [],
            "milestones": GoalStore._parse_milestones(row["milestones"]) if "milestones" in keys else [],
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

    def set_goal(
        self,
        scope: str,
        objective: str,
        *,
        max_turns: int | None = None,
        verify_cmd: str = "",
        verify_cwd: str = "",
        old_scopes=(),
    ) -> dict:
        now = time.time()
        limit = int(max_turns) if max_turns is not None else DEFAULT_MAX_TURNS
        vcmd = (verify_cmd or "").strip()
        vcwd = (verify_cwd or "").strip()
        with self._connect() as conn:
            for old in self._clean_scopes(old_scopes):
                if old != scope:
                    conn.execute("DELETE FROM goal WHERE scope=?", (old,))
            conn.execute(
                """
                INSERT INTO goal (
                    scope, objective, status, iterations, max_turns,
                    created_at, updated_at, elapsed_seconds,
                    last_reason, last_reply_hash, stagnant_streak,
                    last_reply_preview, unmarked_streak, verify_cmd, verify_cwd
                ) VALUES (?, ?, 'active', 0, ?, ?, ?, 0.0, '', '', 0, '', 0, ?, ?)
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
                    stagnant_streak=0,
                    last_reply_preview='',
                    unmarked_streak=0,
                    verify_cmd=excluded.verify_cmd,
                    verify_cwd=excluded.verify_cwd,
                    total_tool_calls=0,
                    rollover_count=0,
                    turn_history='[]',
                    milestones='[]'
                """,
                (scope, objective.strip(), limit, now, now, vcmd, vcwd),
            )
            row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
            return self._row_to_dict(row)

    def set_milestones(self, scopes, milestones: list[dict]) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        now = time.time()
        norm = self._parse_milestones(milestones)
        payload = json.dumps(norm, ensure_ascii=False)
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is None:
                    continue
                conn.execute("UPDATE goal SET milestones=?, updated_at=? WHERE scope=?", (payload, now, scope))
                updated = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                return self._row_to_dict(updated)
        return None

    def set_verify_cmd(self, scopes, verify_cmd: str, *, verify_cwd: str | None = None) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        vcmd = (verify_cmd or "").strip()
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is not None:
                    if verify_cwd is not None:
                        conn.execute(
                            "UPDATE goal SET verify_cmd=?, verify_cwd=?, updated_at=? WHERE scope=?",
                            (vcmd, (verify_cwd or "").strip(), time.time(), scope),
                        )
                    elif not vcmd:
                        conn.execute(
                            "UPDATE goal SET verify_cmd='', verify_cwd='', updated_at=? WHERE scope=?",
                            (time.time(), scope),
                        )
                    else:
                        conn.execute("UPDATE goal SET verify_cmd=?, updated_at=? WHERE scope=?", (vcmd, time.time(), scope))
                    updated = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                    return self._row_to_dict(updated)
        return None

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
                    SET status=?, updated_at=?, last_reason=?, max_turns=?,
                        stagnant_streak=?, unmarked_streak=?
                    WHERE scope=?
                    """,
                    (
                        status,
                        now,
                        reason,
                        max_turns,
                        0 if status == "active" else int(row["stagnant_streak"]),
                        0 if status == "active" else int(row["unmarked_streak"]),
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
        unmarked: bool = False,
        skip_stagnation: bool = False,
        tool_calls: int = 0,
        outcome: str = "continue",
        is_rollover: bool = False,
    ) -> dict | None:
        cleaned = self._clean_scopes(scopes)
        if not cleaned:
            return None
        now = time.time()
        rhash = normalize_reply_hash(reply_text)
        preview = normalize_reply_for_similarity(reply_text)
        delta = max(0.0, float(elapsed_delta or 0.0))
        turn_tc = max(0, int(tool_calls or 0))
        checkpoint = extract_checkpoint_excerpt(reply_text, max_chars=240)
        parsed_milestones = extract_goal_milestones(reply_text)
        with self._connect() as conn:
            for scope in cleaned:
                row = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if row is None:
                    continue
                iterations = int(row["iterations"]) + 1
                elapsed = float(row["elapsed_seconds"]) + delta
                prev_hash = row["last_reply_hash"] or ""
                prev_preview = row["last_reply_preview"] or ""
                if skip_stagnation:
                    stagnant = int(row["stagnant_streak"])
                else:
                    stagnant = (
                        int(row["stagnant_streak"]) + 1
                        if is_reply_stagnant(prev_hash, prev_preview, rhash, preview)
                        else 0
                    )
                unmarked_streak = (int(row["unmarked_streak"]) + 1) if unmarked else 0
                next_status = status if status is not None else row["status"]
                total_tc = int(row["total_tool_calls"] or 0) + turn_tc
                rollover_count = int(row["rollover_count"] or 0) + (1 if is_rollover else 0)
                history = self._parse_turn_history(row["turn_history"])
                history.append({
                    "turn": iterations,
                    "outcome": str(outcome or "continue").strip() or "continue",
                    "tool_calls": turn_tc,
                    "elapsed_s": round(delta, 1),
                    "checkpoint": checkpoint,
                    "ts": round(now, 1),
                })
                if len(history) > MAX_TURN_HISTORY:
                    history = history[-MAX_TURN_HISTORY:]
                history_json = json.dumps(history, ensure_ascii=False)
                if parsed_milestones:
                    milestones_json = json.dumps(parsed_milestones, ensure_ascii=False)
                elif next_status == "completed":
                    cur_ms = self._parse_milestones(row["milestones"])
                    for item in cur_ms:
                        item["status"] = "completed"
                    milestones_json = json.dumps(cur_ms, ensure_ascii=False)
                else:
                    milestones_json = row["milestones"] or "[]"
                conn.execute(
                    """
                    UPDATE goal
                    SET iterations=?, elapsed_seconds=?, updated_at=?, status=?,
                        last_reason=?, last_reply_hash=?, stagnant_streak=?,
                        last_reply_preview=?, unmarked_streak=?,
                        total_tool_calls=?, rollover_count=?, turn_history=?, milestones=?
                    WHERE scope=?
                    """,
                    (
                        iterations,
                        elapsed,
                        now,
                        next_status,
                        reason,
                        rhash,
                        stagnant,
                        preview,
                        unmarked_streak,
                        total_tc,
                        rollover_count,
                        history_json,
                        milestones_json,
                        scope,
                    ),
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

    def list_goals(self, *, statuses=None, limit: int = 30) -> list[dict]:
        """List persisted goals ordered by most recently updated, optionally filtered by status."""
        with self._connect() as conn:
            if statuses:
                clean = [str(s).strip() for s in statuses if isinstance(s, str) and s.strip()]
                if not clean:
                    return []
                placeholders = ",".join("?" for _ in clean)
                rows = conn.execute(
                    f"SELECT * FROM goal WHERE status IN ({placeholders}) ORDER BY updated_at DESC LIMIT ?",
                    (*clean, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM goal ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [self._row_to_dict(row) for row in rows]

    def export_goals(self, *, scope: str | None = None) -> list[dict]:
        """Export persisted goals (all or for a single scope) for cross-node sync."""
        with self._connect() as conn:
            if scope:
                rows = conn.execute("SELECT * FROM goal WHERE scope=?", (scope.strip(),)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM goal ORDER BY updated_at DESC").fetchall()
            return [self._row_to_dict(row) for row in rows]

    def import_goals(self, goals: list[dict]) -> dict:
        """Idempotently merge incoming goal records by scope, keeping the freshest (updated_at, iterations)."""
        imported = 0
        updated = 0
        skipped = 0
        with self._connect() as conn:
            for entry in goals or ():
                if not isinstance(entry, dict):
                    skipped += 1
                    continue
                scope = str(entry.get("scope") or "").strip()
                objective = str(entry.get("objective") or "").strip()
                status = str(entry.get("status") or "").strip()
                if not scope or not objective or not status:
                    skipped += 1
                    continue
                inc_updated = float(entry.get("updated_at") or 0.0)
                inc_iters = int(entry.get("iterations") or 0)
                inc_history_json = json.dumps(self._parse_turn_history(entry.get("turn_history")), ensure_ascii=False)
                inc_milestones_json = json.dumps(self._parse_milestones(entry.get("milestones")), ensure_ascii=False)
                existing = conn.execute("SELECT * FROM goal WHERE scope=?", (scope,)).fetchone()
                if existing is not None:
                    cur_updated = float(existing["updated_at"] or 0.0)
                    cur_iters = int(existing["iterations"] or 0)
                    if (inc_updated, inc_iters) <= (cur_updated, cur_iters):
                        skipped += 1
                        continue
                    conn.execute(
                        """
                        UPDATE goal
                        SET objective=?, status=?, iterations=?, max_turns=?,
                            created_at=?, updated_at=?, elapsed_seconds=?,
                            last_reason=?, last_reply_hash=?, stagnant_streak=?,
                            last_reply_preview=?, unmarked_streak=?, verify_cmd=?, verify_cwd=?,
                            total_tool_calls=?, rollover_count=?, turn_history=?, milestones=?
                        WHERE scope=?
                        """,
                        (
                            objective,
                            status,
                            inc_iters,
                            int(entry.get("max_turns") or DEFAULT_MAX_TURNS),
                            float(entry.get("created_at") or inc_updated or time.time()),
                            inc_updated or time.time(),
                            float(entry.get("elapsed_seconds") or 0.0),
                            str(entry.get("last_reason") or ""),
                            str(entry.get("last_reply_hash") or ""),
                            int(entry.get("stagnant_streak") or 0),
                            str(entry.get("last_reply_preview") or ""),
                            int(entry.get("unmarked_streak") or 0),
                            str(entry.get("verify_cmd") or "").strip(),
                            str(entry.get("verify_cwd") or "").strip(),
                            max(0, int(entry.get("total_tool_calls") or 0)),
                            max(0, int(entry.get("rollover_count") or 0)),
                            inc_history_json,
                            inc_milestones_json,
                            scope,
                        ),
                    )
                    updated += 1
                else:
                    now = time.time()
                    conn.execute(
                        """
                        INSERT INTO goal (
                            scope, objective, status, iterations, max_turns,
                            created_at, updated_at, elapsed_seconds,
                            last_reason, last_reply_hash, stagnant_streak,
                            last_reply_preview, unmarked_streak, verify_cmd, verify_cwd,
                            total_tool_calls, rollover_count, turn_history, milestones
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope,
                            objective,
                            status,
                            inc_iters,
                            int(entry.get("max_turns") or DEFAULT_MAX_TURNS),
                            float(entry.get("created_at") or inc_updated or now),
                            inc_updated or now,
                            float(entry.get("elapsed_seconds") or 0.0),
                            str(entry.get("last_reason") or ""),
                            str(entry.get("last_reply_hash") or ""),
                            int(entry.get("stagnant_streak") or 0),
                            str(entry.get("last_reply_preview") or ""),
                            int(entry.get("unmarked_streak") or 0),
                            str(entry.get("verify_cmd") or "").strip(),
                            str(entry.get("verify_cwd") or "").strip(),
                            max(0, int(entry.get("total_tool_calls") or 0)),
                            max(0, int(entry.get("rollover_count") or 0)),
                            inc_history_json,
                            inc_milestones_json,
                        ),
                    )
                    imported += 1
        return {"imported": imported, "updated": updated, "skipped": skipped}
