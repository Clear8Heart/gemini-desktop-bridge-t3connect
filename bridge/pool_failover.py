"""Failover safety guards for ACPPoolRouter, including 4s origin-node terminal check before Goal failover."""

from __future__ import annotations

import threading
from typing import Any, Callable


def verify_origin_before_goal_failover(
    probe_fn: Callable[[str], dict[str, Any] | None],
    session_id: str,
    *,
    timeout_s: float = 4.0,
) -> dict[str, Any]:
    """Probe origin node within timeout_s before Goal failover to prevent duplicate turns if origin already completed.

    Returns {"skip_failover": bool, "reason": str, "probe": dict | None}.
    """
    if not session_id:
        return {"skip_failover": False, "reason": "no_session", "probe": None}
    done = threading.Event()
    result_box: list[Any] = []
    error_box: list[BaseException] = []

    def _runner() -> None:
        try:
            result_box.append(probe_fn(session_id))
        except BaseException as err:
            error_box.append(err)
        finally:
            done.set()

    thread = threading.Thread(target=_runner, name="pool-origin-probe", daemon=True)
    thread.start()
    if not done.wait(timeout=max(0.1, float(timeout_s))):
        return {"skip_failover": False, "reason": "origin_probe_timeout", "probe": None}
    if error_box:
        return {"skip_failover": False, "reason": f"origin_probe_error:{error_box[0]}", "probe": None}
    info = result_box[0] if result_box else None
    if not isinstance(info, dict):
        return {"skip_failover": False, "reason": "origin_probe_empty", "probe": None}
    status = str(info.get("status") or info.get("task_status") or "").lower()
    if status in {"completed", "running"} or info.get("active") is True:
        return {"skip_failover": True, "reason": f"origin_{status or 'active'}", "probe": info}
    return {"skip_failover": False, "reason": f"origin_{status or 'unknown'}", "probe": info}
