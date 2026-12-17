"""Failover safety guards for ACPPoolRouter, including 4s origin-node terminal check before Goal failover."""

from __future__ import annotations

import concurrent.futures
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
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(probe_fn, session_id)
    try:
        info = fut.result(timeout=max(0.1, float(timeout_s)))
    except concurrent.futures.TimeoutError:
        return {"skip_failover": False, "reason": "origin_probe_timeout", "probe": None}
    except Exception as err:
        return {"skip_failover": False, "reason": f"origin_probe_error:{err}", "probe": None}
    finally:
        pool.shutdown(wait=False)
    if not isinstance(info, dict):
        return {"skip_failover": False, "reason": "origin_probe_empty", "probe": None}
    status = str(info.get("status") or info.get("task_status") or "").lower()
    if status in {"completed", "running"} or info.get("active") is True:
        return {"skip_failover": True, "reason": f"origin_{status or 'active'}", "probe": info}
    return {"skip_failover": False, "reason": f"origin_{status or 'unknown'}", "probe": info}
