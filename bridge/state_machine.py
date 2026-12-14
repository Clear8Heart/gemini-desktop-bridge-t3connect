"""Centralized finite-state convergence rules for Gemini Desktop Bridge."""

import os
import re
import time
from pathlib import Path

TERMINAL = {"completed", "task_failed", "not_submitted", "released"}
OBSERVED = {
    "running",
    "completed",
    "task_failed",
    "conversation_not_found",
    "result_unavailable",
    "attention_required",
}

IDLE_WITHOUT_REPLY_MAX_REVEALS = 3
IDLE_WITHOUT_REPLY_MAX_STREAM_DEFERRALS = 3
IDLE_WITHOUT_REPLY_STREAM_ACTIVE_SECONDS = 12.0
RESULT_UNAVAILABLE_MAX_REVEALS = 4
SUBMISSION_UNKNOWN_MISSING_SECONDS = 90
SUBMISSION_UNKNOWN_MISSING_CHECKS = 3
SUBMISSION_PRESSED_MISSING_SECONDS = 300
SUBMISSION_PRESSED_MISSING_CHECKS = 6
SUBMISSION_MISSING_CHECK_INTERVAL = 25
CONVERSATION_NOT_FOUND_SECONDS = 120
CONVERSATION_NOT_FOUND_MAX_CHECKS = 4
TRANSIENT_REPLY_STUCK_SECONDS = 60
TRANSIENT_REPLY_MAX_OBSERVATIONS = 6
NATIVE_RECOVERY_STARVATION_SECONDS = 300

_DIAG_TS_RE = re.compile(r"^(\d{8}-\d{6}\.\d{3})\s")
_DIAG_STREAM_MARKERS = (
    "RECV#",
    "[RemoteControl] Received tool call",
    "[ClientTools] Executing",
    "isMessageTreeCompleted=false",
)

CONVERGENCE_TRACKING_KEYS = (
    "idle_without_reply_since",
    "idle_without_reply_reveals",
    "idle_without_reply_stream_deferrals",
    "next_scroll_reveal",
    "result_unavailable_since",
    "result_unavailable_reveals",
    "submission_missing_since",
    "submission_missing_checks",
    "next_submission_missing_check",
    "not_found_since",
    "not_found_checks",
    "transient_reply_since",
    "transient_reply_count",
    "transient_reply_text",
    "native_recovery_starved_since",
)


def _has_recent_gemini_stream_activity(max_age_seconds=IDLE_WITHOUT_REPLY_STREAM_ACTIVE_SECONDS, *, now=None, logs_dir=None):
    """Return True if Gemini's newest diagnostic log shows active streaming/tool execution within max_age_seconds."""
    check_now = time.time() if now is None else now
    target_dir = Path(logs_dir) if logs_dir is not None else (Path.home() / "Library/Caches/com.google.GeminiMacOS/Logs")
    if not target_dir.is_dir():
        return False
    latest = None
    latest_mtime = -1.0
    try:
        for entry in target_dir.iterdir():
            name = entry.name
            if name.startswith("diagnostic") and name.endswith(".log"):
                st = entry.stat()
                if st.st_mtime > latest_mtime:
                    latest_mtime = st.st_mtime
                    latest = entry
    except OSError:
        return False
    if latest is None or (check_now - latest_mtime) > max_age_seconds:
        return False
    try:
        with latest.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 32768), os.SEEK_SET)
            text = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return False
    for line in reversed(text.splitlines()):
        if not any(marker in line for marker in _DIAG_STREAM_MARKERS):
            continue
        m_ts = _DIAG_TS_RE.match(line)
        if not m_ts:
            continue
        ts_raw = m_ts.group(1)
        try:
            ts = time.mktime(time.strptime(ts_raw[:15], "%Y%m%d-%H%M%S")) + int(ts_raw[16:19]) / 1000.0
        except Exception:
            continue
        age = check_now - ts
        if -5.0 <= age <= max_age_seconds:
            return True
        if age > max_age_seconds:
            return False
    return False


def clear_convergence_keys(item, *, include_stop=False):
    for key in CONVERGENCE_TRACKING_KEYS:
        item.pop(key, None)
    if include_stop:
        item.pop("stop_requested", None)


def should_trigger_scroll_reveal(item, now):
    if now < item.get("next_scroll_reveal", 0):
        return False
    for key in ("idle_without_reply_since", "result_unavailable_since", "submission_missing_since"):
        since = item.get(key)
        if since and now - since >= 10:
            return True
    return False


def evaluate_transient_reply(item, observed, now):
    """Rewrite transient status banners into waiting_for_input with a bounded failure cap."""
    reply_text = " ".join(observed.get("reply", "").split())
    if item.get("transient_reply_text") == reply_text:
        item["transient_reply_count"] = item.get("transient_reply_count", 0) + 1
        item.setdefault("transient_reply_since", now)
    else:
        item["transient_reply_text"] = reply_text
        item["transient_reply_since"] = now
        item["transient_reply_count"] = 1
    window_meta = {"window_title": observed["window_title"]} if observed.get("window_title") else {}
    if (
        item["transient_reply_count"] >= TRANSIENT_REPLY_MAX_OBSERVATIONS
        and now - item["transient_reply_since"] >= TRANSIENT_REPLY_STUCK_SECONDS
    ):
        for key in ("transient_reply_since", "transient_reply_count", "transient_reply_text"):
            item.pop(key, None)
        return {
            "status": "task_failed",
            "code": "gemini_transient_reply_stuck",
            "detail": f"Gemini remained stuck on transient status text ({reply_text}) without producing a reply.",
            **window_meta,
        }
    return {
        "status": "running",
        "phase": "waiting_for_input",
        **window_meta,
    }


def apply_convergence(item, target, observed, *, raw_status, status, now, focus_contested=False):
    """Apply bounded convergence transitions for all non-terminal observation states."""
    is_sidebar_blind = raw_status == "sidebar_waiting" and (
        target.get("verifyDelivery") or observed.get("phase") in {"awaiting_sidebar_status", "sidebar_not_visible"}
    )
    window_meta = {"window_title": observed["window_title"]} if observed.get("window_title") else {}

    # 1. Track real liveness separately from sidebar-blind polls.
    if not is_sidebar_blind and (
        observed.get("status") == "completed"
        or (observed.get("status") == "running" and observed.get("phase") not in {"idle_without_reply", "recovery_waiting"})
        or item.get("native_stream_observed")
    ):
        item["last_liveness_at"] = now

    # 2. idle_without_reply convergence
    if observed.get("phase") == "idle_without_reply" and observed.get("status") == "running":
        item.setdefault("idle_without_reply_since", now)
        if target.get("allowScrollReveal"):
            reveals = item.get("idle_without_reply_reveals", 0) + 1
            item["idle_without_reply_reveals"] = reveals
            item["next_scroll_reveal"] = now + 20
            if reveals >= IDLE_WITHOUT_REPLY_MAX_REVEALS:
                was_stopped = bool(item.get("stop_requested"))
                stream_deferrals = item.get("idle_without_reply_stream_deferrals", 0)
                if (
                    not was_stopped
                    and stream_deferrals < IDLE_WITHOUT_REPLY_MAX_STREAM_DEFERRALS
                    and _has_recent_gemini_stream_activity(now=now)
                ):
                    item["idle_without_reply_stream_deferrals"] = stream_deferrals + 1
                    item["last_liveness_at"] = now
                else:
                    for key in (
                        "idle_without_reply_since",
                        "idle_without_reply_reveals",
                        "idle_without_reply_stream_deferrals",
                        "next_scroll_reveal",
                    ):
                        item.pop(key, None)
                    was_stopped = bool(item.pop("stop_requested", None))
                    observed = {
                        "status": "task_failed",
                        "code": "gemini_turn_stopped" if was_stopped else "gemini_idle_without_reply",
                        "detail": (
                            "Gemini stopped responding before producing a reply."
                            if was_stopped
                            else "Gemini became idle without producing a reply."
                        ),
                        **window_meta,
                    }
    elif not is_sidebar_blind:
        item.pop("idle_without_reply_since", None)
        item.pop("idle_without_reply_reveals", None)
        item.pop("idle_without_reply_stream_deferrals", None)
        if observed.get("status") != "result_unavailable" and not (item["status"] == "submission_unknown" and status == "conversation_not_found"):
            item.pop("next_scroll_reveal", None)

    # 3. result_unavailable / completed_reply_unavailable convergence
    if observed.get("status") == "result_unavailable":
        item.setdefault("result_unavailable_since", now)
        if target.get("allowScrollReveal"):
            reveals = item.get("result_unavailable_reveals", 0) + 1
            item["result_unavailable_reveals"] = reveals
            item["next_scroll_reveal"] = now + 20
            if reveals >= RESULT_UNAVAILABLE_MAX_REVEALS:
                for key in ("result_unavailable_since", "result_unavailable_reveals", "next_scroll_reveal"):
                    item.pop(key, None)
                observed = {
                    "status": "task_failed",
                    "code": "reply_unavailable",
                    "detail": observed.get("detail") or "Gemini finished the turn but its reply could not be read.",
                    **window_meta,
                }
    elif not is_sidebar_blind:
        item.pop("result_unavailable_since", None)
        item.pop("result_unavailable_reveals", None)

    # 4. submission_unknown + conversation_not_found convergence
    if item["status"] == "submission_unknown" and status == "conversation_not_found":
        send_pressed = isinstance(item.get("submission_timings_ms"), dict) and "press" in item["submission_timings_ms"]
        item.setdefault("submission_missing_since", now)
        if target.get("allowScrollReveal"):
            item["next_scroll_reveal"] = now + 20
        contested_unbound = not item.get("conversation_id") and focus_contested
        can_count = (
            not contested_unbound
            and now >= item.get("next_submission_missing_check", 0)
            and (
                (bool(item.get("conversation_id")) and (target.get("allowUnlabelledLookup") or target.get("allowScrollReveal")))
                or not item.get("conversation_id")
            )
        )
        if can_count:
            item["submission_missing_checks"] = item.get("submission_missing_checks", 0) + 1
            item["next_submission_missing_check"] = now + SUBMISSION_MISSING_CHECK_INTERVAL
        min_checks = SUBMISSION_PRESSED_MISSING_CHECKS if send_pressed else SUBMISSION_UNKNOWN_MISSING_CHECKS
        min_seconds = SUBMISSION_PRESSED_MISSING_SECONDS if send_pressed else SUBMISSION_UNKNOWN_MISSING_SECONDS
        if (
            item.get("submission_missing_checks", 0) >= min_checks
            and now - item["submission_missing_since"] >= min_seconds
        ):
            for key in ("submission_missing_since", "submission_missing_checks", "next_submission_missing_check", "next_scroll_reveal"):
                item.pop(key, None)
            observed = {
                "status": "task_failed",
                "code": "submission_unconfirmed",
                "detail": "Gemini may have received the message. Check the original conversation before sending it again.",
                **window_meta,
            }
        else:
            observed["status"] = "submission_unknown"
    elif not is_sidebar_blind:
        item.pop("submission_missing_since", None)
        item.pop("submission_missing_checks", None)
        item.pop("next_submission_missing_check", None)

    # 5. conversation_not_found (non-reopen / exhausted recovery) convergence
    if observed.get("status") == "conversation_not_found":
        item.setdefault("not_found_since", now)
        if target.get("allowUnlabelledLookup") or not item.get("conversation_id"):
            item["not_found_checks"] = item.get("not_found_checks", 0) + 1
        recovery_exhausted = bool(item.get("recovery_attempted")) and not item.get("recovery_retry_safe")
        if (
            item.get("not_found_checks", 0) >= CONVERSATION_NOT_FOUND_MAX_CHECKS
            and now - item["not_found_since"] >= CONVERSATION_NOT_FOUND_SECONDS
        ) or (recovery_exhausted and item.get("not_found_checks", 0) >= 2):
            item.pop("not_found_since", None)
            item.pop("not_found_checks", None)
            observed = {
                "status": "task_failed",
                "code": "conversation_not_found",
                "detail": observed.get("detail") or "The bound Gemini conversation could not be found.",
                **window_meta,
            }
    elif not is_sidebar_blind:
        item.pop("not_found_since", None)
        item.pop("not_found_checks", None)

    return observed
