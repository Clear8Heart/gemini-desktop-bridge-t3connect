"""BridgeGate readiness module: UDS daemon health check + dynamic MCP tool-ceiling fallback."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import time

DIAG_TAIL_BYTES = 524288
_DIAG_TS_RE = re.compile(r"^(\d{8}-\d{6}\.\d{3})\s")
_REG_TOOLS_RE = re.compile(r"\[RemoteControl\] Registering with (\d+) tools")
_MCP_CUSTOM_SERVERS_CACHE = {"checked_at": 0.0, "has_custom": False}
_OBSERVED_MAX_TOOLS = 0


def has_custom_local_mcp_servers():
    now = time.monotonic()
    if _MCP_CUSTOM_SERVERS_CACHE["checked_at"] > 0.0 and now - _MCP_CUSTOM_SERVERS_CACHE["checked_at"] < 60.0:
        return _MCP_CUSTOM_SERVERS_CACHE["has_custom"]
    has_custom = False
    store = Path.home() / "Library/Application Support/com.google.GeminiMacOS/Data/custom-local-mcp-servers.store"
    if store.is_file():
        try:
            conn = sqlite3.connect(f"file:{store}?mode=ro&immutable=1", uri=True, timeout=1.0)
            try:
                cur = conn.execute("SELECT COUNT(*) FROM ZPERSISTENTCUSTOMLOCALMCPSERVER WHERE ZISBUNDLED = 0")
                row = cur.fetchone()
                has_custom = bool(row and int(row[0]) > 0)
            finally:
                conn.close()
        except Exception:
            has_custom = False
    _MCP_CUSTOM_SERVERS_CACHE["checked_at"] = now
    _MCP_CUSTOM_SERVERS_CACHE["has_custom"] = has_custom
    return has_custom


def read_gemini_mcp_gate_state(support_dir: Path, *, logs_dir: Path | None = None):
    global _OBSERVED_MAX_TOOLS
    target_logs = logs_dir if logs_dir is not None else (Path.home() / "Library/Caches/com.google.GeminiMacOS/Logs")
    if not target_logs.is_dir():
        return None
    latest = None
    latest_mtime = -1.0
    try:
        for entry in target_logs.iterdir():
            name = entry.name
            if name.startswith("diagnostic") and name.endswith(".log"):
                st = entry.stat()
                if st.st_mtime > latest_mtime:
                    latest_mtime = st.st_mtime
                    latest = entry
    except OSError:
        return None
    if latest is None:
        return None
    try:
        with latest.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - DIAG_TAIL_BYTES), os.SEEK_SET)
            text = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return None

    last_reg_start = 0.0
    last_reg_tools = None
    max_reg_tools = None
    last_reg_ok = 0.0
    last_err = 0.0
    for line in text.splitlines():
        if ("RemoteControl" not in line and "iRPC.Error code=14" not in line
                and "ToolMentionServiceError" not in line):
            continue
        m_ts = _DIAG_TS_RE.match(line)
        if not m_ts:
            continue
        ts_raw = m_ts.group(1)
        try:
            ts = time.mktime(time.strptime(ts_raw[:15], "%Y%m%d-%H%M%S")) + int(ts_raw[16:19]) / 1000.0
        except Exception:
            continue
        m_reg = _REG_TOOLS_RE.search(line)
        if m_reg:
            last_reg_start = ts
            last_reg_tools = int(m_reg.group(1))
            if max_reg_tools is None or last_reg_tools > max_reg_tools:
                max_reg_tools = last_reg_tools
        elif "[RemoteControl] Device registered successfully" in line:
            last_reg_ok = ts
        elif ("[RemoteControl] RegisterDevice failed:" in line
              or "com.google.iRPC.Error code=14" in line
              or "ToolMentionServiceError" in line):
            last_err = ts

    last_relaunch_at = 0.0
    wd_state = support_dir / "watchdog-state.json"
    if wd_state.is_file():
        try:
            wd_data = json.loads(wd_state.read_text(encoding="utf-8"))
            last_relaunch_at = float(wd_data.get("last_relaunch_at") or wd_data.get("last_restart_at") or 0.0)
        except Exception:
            last_relaunch_at = 0.0

    if max_reg_tools is not None and max_reg_tools > _OBSERVED_MAX_TOOLS:
        _OBSERVED_MAX_TOOLS = max_reg_tools
    observed_max = max(_OBSERVED_MAX_TOOLS, max_reg_tools or 0) or None

    return {
        "last_reg_start": last_reg_start,
        "last_reg_tools": last_reg_tools,
        "max_reg_tools": observed_max,
        "last_reg_ok": last_reg_ok,
        "last_err": last_err,
        "last_relaunch_at": last_relaunch_at,
    }


def mcp_gate_block_reason(state, now, expect_custom_mcp):
    if not state:
        return None
    reg_start = state["last_reg_start"]
    reg_ok = state["last_reg_ok"]
    reg_tools = state["last_reg_tools"]
    max_tools = state.get("max_reg_tools")
    last_err = state["last_err"]
    relaunch = state["last_relaunch_at"]
    if reg_start > reg_ok and (now - reg_start) < 6.0:
        return "register_in_flight"
    if last_err > reg_ok and (now - last_err) < 6.0:
        return "recent_irpc_or_tool_error"
    if expect_custom_mcp and reg_tools is not None:
        raw_expected = os.environ.get("GEMINI_BRIDGE_EXPECTED_MCP_TOOLS", "").strip()
        env_expected = int(raw_expected) if raw_expected.isdigit() and int(raw_expected) > 0 else None
        expected_ceiling = env_expected or max_tools
        in_relaunch = relaunch > 0 and (now - relaunch) < 25.0
        below_ceiling = expected_ceiling is not None and reg_tools < expected_ceiling
        if (in_relaunch and (expected_ceiling is None or reg_tools < expected_ceiling)) or (
            below_ceiling and (now - reg_start) < 15.0
        ):
            return f"cold_start_{reg_tools}_tools"
    if relaunch > 0 and (now - relaunch) < 15.0 and reg_ok < relaunch:
        return "post_relaunch_cooldown"
    return None
