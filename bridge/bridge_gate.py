"""BridgeGate readiness module: UDS daemon health check + incremental diagnostic log cursor."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import subprocess
import time

DIAG_TAIL_BYTES = 524288
_DIAG_TS_RE = re.compile(r"^(\d{8}-\d{6}\.\d{3})\s")
_REG_TOOLS_RE = re.compile(r"\[RemoteControl\] Registering with (\d+) tools")
_MCP_CUSTOM_SERVERS_CACHE = {"checked_at": 0.0, "has_custom": False}
_OBSERVED_MAX_TOOLS = 0
_LOG_CURSOR_CACHE: dict[str, dict] = {}
NETWORK_BLOCK = "gemini_network_interrupted"
# Gemini can spend ~160 seconds on one reconnect. Allow the next failure
# to renew the hold, but never strand a node on an old or truncated log.
NETWORK_HOLD_SECONDS = 210.0
_STREAM_FAILURE = re.compile(r"\[Stream\] Failure diagnostics: errorDomain=com\.google\.iRPC\.Error, errorCode=(?:14|4)\b")


def read_config(path):
    try:
        data = path.read_bytes()
        obj = plistlib.loads(data) if path.suffix == '.plist' else json.loads(data)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def terminal_config(home):
    agent = read_config(home / 'Library/LaunchAgents/local.gemini-terminal-bridge.host.plist')
    env = agent.get('EnvironmentVariables', {})
    root = Path(env.get('GTB_ENDPOINT_DIR') or home / '.local/share/gemini-mcp/terminal-bridge').expanduser()
    file = read_config(Path(env.get('GTB_HOST_CONFIG') or root / 'host-config.json').expanduser())
    port = int(env.get('GTB_PORT') or file.get('port') or 3334)
    token = env.get('GTB_TOKEN_FILE') or file.get('tokenFile')
    mode = ('环境变量' if env.get('GTB_TOKEN') else '动态分配' if not token else
            '已配置' if Path(token).expanduser().is_file() else '文件缺失')
    return port, mode


def network_interrupted(state, now):
    last = (state or {}).get("network_outage_at", 0.0)
    return last > 0 and 0 <= now - last < NETWORK_HOLD_SECONDS


def request_network_probe():
    """Coalesce concurrent ACP workers into one non-destructive launchd wake-up."""
    home = Path.home()
    label = "local.mihomo-smart-selector"
    config = home / ".config/mihomo-smart-selector/config.json"
    if not config.is_file() or not (home / "Library/LaunchAgents" / (label + ".plist")).is_file():
        return False
    try:
        with config.with_name("bridge-probe").open("a+b") as marker:
            fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stat = os.fstat(marker.fileno())
            if stat.st_size and 0 <= time.time() - stat.st_mtime < 45:
                return False
            marker.truncate(0)
            marker.write(b"probe\n")
            marker.flush()
        # Without -k, launchd leaves an in-flight selector alone.
        proc = subprocess.run(
            ["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{label}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def reset_caches():
    """Reset in-memory caches (intended for tests)."""
    global _OBSERVED_MAX_TOOLS
    _MCP_CUSTOM_SERVERS_CACHE["checked_at"] = 0.0
    _MCP_CUSTOM_SERVERS_CACHE["has_custom"] = False
    _OBSERVED_MAX_TOOLS = 0
    _LOG_CURSOR_CACHE.clear()


def probe_daemon_readiness(ping_fn) -> dict:
    """Query BridgeDaemon over UDS as primary liveness/backpressure signal."""
    if not callable(ping_fn):
        return {"daemon_alive": False, "block_reason": None}
    try:
        ping = ping_fn(timeout=0.8)
    except TypeError:
        try:
            ping = ping_fn()
        except Exception:
            return {"daemon_alive": False, "block_reason": None}
    except Exception:
        return {"daemon_alive": False, "block_reason": None}
    if not isinstance(ping, dict):
        return {"daemon_alive": False, "block_reason": None}
    status = str(ping.get("status") or "")
    if status in {"restarting", "daemon_restarting"}:
        return {"daemon_alive": True, "block_reason": "daemon_restarting"}
    if status == "window_not_ready":
        return {
            "daemon_alive": True,
            "block_reason": "window_not_ready",
            "queued": int(ping.get("queued") or 0),
        }
    ax_backoff = ping.get("ax_backoff_s") or 0
    try:
        if float(ax_backoff) > 0:
            return {"daemon_alive": True, "block_reason": "daemon_ax_backoff"}
    except (TypeError, ValueError):
        pass
    return {
        "daemon_alive": True,
        "block_reason": None,
        "queued": int(ping.get("queued") or 0),
    }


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


def _parse_diagnostic_lines(text: str, state: dict) -> None:
    for line in text.splitlines():
        stream_failure = "Failure diagnostics:" in line and _STREAM_FAILURE.search(line)
        stream_data = bool(state.get("last_stream_failure")) and "[Stream]" in line and "RECV#" in line
        if (not stream_failure and not stream_data and "RemoteControl" not in line
                and "iRPC.Error code=14" not in line and "ToolMentionServiceError" not in line):
            continue
        m_ts = _DIAG_TS_RE.match(line)
        if not m_ts:
            continue
        ts_raw = m_ts.group(1)
        try:
            ts = time.mktime(time.strptime(ts_raw[:15], "%Y%m%d-%H%M%S")) + int(ts_raw[16:19]) / 1000.0
        except Exception:
            continue
        # One failed turn also produces loop-exit and RemoteControl errors. Count
        # only the canonical per-stream record, never the duplicate side effects.
        if stream_failure:
            previous = state.get("last_stream_failure", 0.0)
            if (previous and 0 <= ts - previous <= 3) or network_interrupted(state, ts):
                state["network_outage_at"] = ts
            state["last_stream_failure"] = ts
            state["last_err"] = ts
        elif stream_data or "[RemoteControl] Device registered successfully" in line:
            # Buffered frames can arrive a few milliseconds after the socket drops.
            if ts - state.get("last_stream_failure", 0.0) >= 1.0:
                state["network_outage_at"] = state["last_stream_failure"] = 0.0
        m_reg = _REG_TOOLS_RE.search(line)
        if m_reg:
            state["last_reg_start"] = ts
            tools = int(m_reg.group(1))
            state["last_reg_tools"] = tools
            if state["max_reg_tools"] is None or tools > state["max_reg_tools"]:
                state["max_reg_tools"] = tools
        elif "[RemoteControl] Device registered successfully" in line:
            state["last_reg_ok"] = ts
        elif ("[RemoteControl] RegisterDevice failed:" in line
              or "com.google.iRPC.Error code=14" in line
              or "ToolMentionServiceError" in line):
            state["last_err"] = ts


def read_gemini_mcp_gate_state(support_dir: Path, *, logs_dir: Path | None = None):
    global _OBSERVED_MAX_TOOLS
    target_logs = logs_dir if logs_dir is not None else (Path.home() / "Library/Caches/com.google.GeminiMacOS/Logs")
    if not target_logs.is_dir():
        return None
    latest = None
    latest_st = None
    try:
        for entry in target_logs.iterdir():
            name = entry.name
            if name.startswith("diagnostic") and name.endswith(".log"):
                st = entry.stat()
                if latest_st is None or st.st_mtime > latest_st.st_mtime:
                    latest_st = st
                    latest = entry
    except OSError:
        return None
    if latest is None or latest_st is None:
        return None

    cache_key = str(target_logs)
    cached = _LOG_CURSOR_CACHE.get(cache_key)
    same_file = (
        cached is not None
        and cached.get("path") == str(latest)
        and cached.get("inode") == latest_st.st_ino
        and latest_st.st_size >= cached.get("offset", 0)
    )

    log_gap = False
    if same_file:
        parsed = dict(cached["state"])
        prev_offset = cached["offset"]
        if latest_st.st_size > prev_offset:
            if (latest_st.st_size - prev_offset) > DIAG_TAIL_BYTES:
                log_gap = True
                parsed["last_reg_start"] = 0.0
                parsed["last_reg_tools"] = None
                parsed["last_reg_ok"] = 0.0
                parsed["last_err"] = 0.0
                parsed["last_stream_failure"] = parsed["network_outage_at"] = 0.0
            try:
                with latest.open("rb") as fh:
                    read_start = max(prev_offset, latest_st.st_size - DIAG_TAIL_BYTES)
                    fh.seek(read_start, os.SEEK_SET)
                    raw = fh.read()
            except OSError:
                return None
            last_nl = raw.rfind(b"\n")
            if last_nl >= 0:
                text = raw[:last_nl + 1].decode("utf-8", errors="ignore")
                new_offset = read_start + last_nl + 1
                _parse_diagnostic_lines(text, parsed)
                _LOG_CURSOR_CACHE[cache_key] = {
                    "path": str(latest),
                    "inode": latest_st.st_ino,
                    "offset": new_offset,
                    "state": dict(parsed),
                }
            elif log_gap:
                _LOG_CURSOR_CACHE[cache_key] = {
                    "path": str(latest),
                    "inode": latest_st.st_ino,
                    "offset": latest_st.st_size,
                    "state": dict(parsed),
                }
    else:
        parsed = {
            "last_reg_start": 0.0,
            "last_reg_tools": None,
            "max_reg_tools": None,
            "last_reg_ok": 0.0,
            "last_err": 0.0,
        }
        try:
            with latest.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                read_start = max(0, size - DIAG_TAIL_BYTES)
                fh.seek(read_start, os.SEEK_SET)
                raw = fh.read()
        except OSError:
            return None
        last_nl = raw.rfind(b"\n")
        if last_nl >= 0:
            text = raw[:last_nl + 1].decode("utf-8", errors="ignore")
            new_offset = read_start + last_nl + 1
        else:
            text = ""
            new_offset = read_start
        _parse_diagnostic_lines(text, parsed)
        _LOG_CURSOR_CACHE[cache_key] = {
            "path": str(latest),
            "inode": latest_st.st_ino,
            "offset": new_offset,
            "state": dict(parsed),
        }

    last_relaunch_at = 0.0
    wd_state = support_dir / "watchdog-state.json"
    if wd_state.is_file():
        try:
            wd_data = json.loads(wd_state.read_text(encoding="utf-8"))
            last_relaunch_at = float(wd_data.get("last_relaunch_at") or wd_data.get("last_restart_at") or 0.0)
        except Exception:
            last_relaunch_at = 0.0

    max_reg_tools = parsed["max_reg_tools"]
    if max_reg_tools is not None and max_reg_tools > _OBSERVED_MAX_TOOLS:
        _OBSERVED_MAX_TOOLS = max_reg_tools
    observed_max = max(_OBSERVED_MAX_TOOLS, max_reg_tools or 0) or None

    return {
        "last_reg_start": parsed["last_reg_start"],
        "last_reg_tools": parsed["last_reg_tools"],
        "max_reg_tools": observed_max,
        "last_reg_ok": parsed["last_reg_ok"],
        "last_err": parsed["last_err"],
        "network_outage_at": parsed.get("network_outage_at", 0.0),
        "last_relaunch_at": last_relaunch_at,
        **({"log_gap": True} if log_gap else {}),
    }


def read_watchdog_restarting(support_dir: Path | None = None, now: float | None = None) -> dict | None:
    """Read watchdog-restarting.json if present and not stale."""
    now_ts = time.time() if now is None else float(now)
    base = Path(support_dir) if support_dir is not None else (Path.home() / "Library/Application Support/Gemini Desktop Bridge")
    marker = base / "watchdog-restarting.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    started_at = float(data.get("started_at") or 0.0)
    expected_ready_at = float(data.get("expected_ready_at") or (started_at + 30.0))
    if started_at > 0 and (now_ts - started_at) > 90.0:
        return None
    if now_ts <= expected_ready_at + 15.0:
        return data
    return None


def write_watchdog_nudge(support_dir: Path, reason: str, *, host_node: str | None = None) -> Path:
    """Signal gemini_watchdog.py to perform an on-demand emergency check/restart."""
    target = Path(support_dir) / "watchdog-nudge.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": time.time(),
        "reason": str(reason or "unknown"),
    }
    if host_node:
        payload["host_node"] = host_node
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def is_screen_locked() -> bool:
    """Best-effort macOS screen lock detection; fails open (False) on unsupported/error environments."""
    try:
        import subprocess
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-n", "Root", "-d1"],
            check=False, capture_output=True, text=True, timeout=1.5,
        ).stdout
        if '"CGSSessionScreenIsLocked" = Yes' in out or '"CGSSessionScreenIsLocked"=Yes' in out:
            return True
    except Exception:
        pass
    return False


def explicit_foreground(support):
    # Only the native input owner can check idle state immediately before acting.
    try:
        return (support / 'input-mode').read_text(encoding='utf-8').strip() == 'foreground'
    except (OSError, UnicodeError):
        return False


def wake_display_and_app(bundle_id: str = "com.google.GeminiMacOS", *, timeout: float = 4.0, cancelled=None,
                         allow_foreground=False) -> dict:
    """Wake display via caffeinate -u -t 1 and open/activate Gemini app; report if screen is locked."""
    import subprocess
    if cancelled is not None and cancelled.is_set():
        return {"woke": False, "opened": False, "screen_locked": False}
    if not allow_foreground:
        return {"woke": False, "opened": False, "screen_locked": is_screen_locked()}
    woke = False
    try:
        proc = subprocess.run(
            ["/usr/bin/caffeinate", "-u", "-t", "1"],
            check=False, capture_output=True, text=True, timeout=max(1.5, min(2.5, timeout)),
        )
        woke = proc.returncode == 0
    except Exception:
        pass
    if cancelled is not None and cancelled.is_set():
        return {"woke": woke, "opened": False, "screen_locked": False}
    locked = is_screen_locked()
    opened = False
    if not locked and (cancelled is None or not cancelled.is_set()):
        service = f"gui/{os.getuid()}/local.gemini-desktop.app"
        service_plist = os.path.expanduser("~/Library/LaunchAgents/local.gemini-desktop.app.plist")
        try:
            if os.path.isfile(service_plist):
                proc = subprocess.run(
                    ["/bin/launchctl", "kickstart", service],
                    check=False, capture_output=True, text=True, timeout=timeout,
                )
            else:
                proc = subprocess.run(
                    ["/usr/bin/open", "-b", bundle_id],
                    check=False, capture_output=True, text=True, timeout=timeout,
                )
            opened = proc.returncode == 0
        except Exception:
            pass
    return {"woke": woke, "opened": opened, "screen_locked": locked}


def gate_max_wait_seconds(reason: str) -> float:
    """Return cancellable wait budget for a given BridgeGate block reason."""
    if reason == "watchdog_restarting":
        return 60.0
    if reason == "daemon_restarting":
        return 45.0
    if reason == "daemon_ax_backoff":
        return 30.0
    if reason == "post_relaunch_cooldown" or reason.startswith("cold_start_"):
        return 45.0
    if reason == "register_in_flight":
        return 15.0
    return 20.0


def mcp_gate_block_reason(state, now, expect_custom_mcp):
    if not state:
        return None
    if network_interrupted(state, now):
        return NETWORK_BLOCK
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
