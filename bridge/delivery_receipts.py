"""Match the delivered message delta before recording ChatStore UUIDs."""
from __future__ import annotations

import chatstore
from chatstore import bootstrap_synced_uuids, split_unsynced_turns


def _default_message_identity(msg: dict) -> tuple[str, str]:
    role = str(msg.get("role") or "").strip()
    text = str(msg.get("markdown") or msg.get("text") or "")
    return (role, " ".join(text.split()))


def _visible_receipt_messages(messages: list[dict] | None, *, is_internal_fn=None) -> list[dict]:
    if not isinstance(messages, list):
        return []
    visible: list[dict] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") not in {"user", "assistant"}:
            continue
        if not str(msg.get("markdown") or msg.get("text") or "").strip():
            continue
        nxt = messages[idx + 1] if idx + 1 < len(messages) else None
        if is_internal_fn is not None and is_internal_fn(msg, nxt):
            continue
        visible.append(msg)
    return visible


def _receipt_identity_list(messages: list[dict], *, identity_fn=None) -> list[tuple]:
    fn = identity_fn or _default_message_identity
    return [tuple(fn(m)) for m in messages]


def _compute_suffix_delta(
    prev_ids: list[tuple],
    cur_ids: list[tuple],
    cur_vis: list[dict],
) -> tuple[list[dict], bool, str]:
    if cur_ids == prev_ids:
        return [], True, "unchanged"
    if not prev_ids:
        return list(cur_vis), True, "from_empty_cursor"
    if len(cur_ids) >= len(prev_ids) and cur_ids[: len(prev_ids)] == prev_ids:
        return list(cur_vis[len(prev_ids) :]), True, "prefix_match"
    max_overlap = min(len(prev_ids), len(cur_ids))
    for overlap in range(max_overlap, 0, -1):
        if prev_ids[-overlap:] == cur_ids[:overlap]:
            return list(cur_vis[overlap:]), True, "sliding_window_match"
    return [], False, "cursor_disjoint"


def extract_delivered_delta(
    previous_cursor: list[dict] | None,
    current_messages: list[dict] | None,
    *,
    delivered_messages: list[dict] | None = None,
    delivered_turns_count: int | None = None,
    ran_tool_loop: bool = False,
    identity_fn=None,
    is_internal_fn=None,
) -> tuple[list[dict], bool, str]:
    """Resolve the exact contiguous newly delivered messages between previous_cursor and current_messages."""
    prev_vis = _visible_receipt_messages(previous_cursor, is_internal_fn=is_internal_fn)
    cur_vis = _visible_receipt_messages(current_messages, is_internal_fn=is_internal_fn)
    prev_ids = _receipt_identity_list(prev_vis, identity_fn=identity_fn)
    cur_ids = _receipt_identity_list(cur_vis, identity_fn=identity_fn)
    delta, contiguous, delta_reason = _compute_suffix_delta(prev_ids, cur_ids, cur_vis)

    if delivered_messages is not None:
        deliv_vis = _visible_receipt_messages(delivered_messages, is_internal_fn=is_internal_fn)
        if not deliv_vis:
            return [], False, "empty_delivered_messages"
        deliv_ids = _receipt_identity_list(deliv_vis, identity_fn=identity_fn)
        if delta_reason == "unchanged":
            if len(prev_ids) >= len(deliv_ids) and prev_ids[-len(deliv_ids) :] == deliv_ids:
                return [], True, "duplicate_already_in_cursor"
            if ran_tool_loop and prev_ids and prev_ids[-1] == deliv_ids[-1]:
                return [], True, "duplicate_tool_loop_already_in_cursor"
            return [], False, "delivered_not_in_messages"
        if not contiguous:
            return [], False, delta_reason
        delta_ids = _receipt_identity_list(delta, identity_fn=identity_fn)
        if delta_ids == deliv_ids:
            return deliv_vis, True, "exact_delivered_match"
        if ran_tool_loop and delta_ids and delta_ids[-1] == deliv_ids[-1]:
            return delta, True, "tool_loop_contiguous_match"
        return [], False, "delta_mismatch_with_delivered"

    if delta_reason == "unchanged":
        return [], True, "duplicate_cursor_unchanged"
    if not contiguous:
        return [], False, delta_reason
    if not delta:
        return [], True, "empty_delta"
    if delivered_turns_count is not None:
        cap = max(1, int(delivered_turns_count))
        if len(delta) > cap:
            return [], False, "delta_exceeds_delivered_count"
    return delta, True, "cursor_delta_match"


def select_turns_for_delivery_receipt(
    stored: dict,
    turns: list[dict] | None,
    *,
    delivered_messages: list[dict] | None = None,
    delivered_uuids=None,
    delivered_turns_count: int | None = None,
    previous_cursor: list[dict] | None = None,
    ran_tool_loop: bool = False,
    identity_fn=None,
    is_internal_fn=None,
    now: float | None = None,
) -> dict:
    """Pure selector returning which ChatStore turns (if any) are proven delivered.

    Never uses align_tail=True, turns[-2:], or missing[-2:]. Matches only from
    the head of the post-watermark frontier so concurrent newer Gemini App turns
    are never marked as delivered, historical holes below watermark are not
    confused with new deliveries, duplicate syncs are idempotent, and any
    ambiguity conservatively leaves watermarks unchanged.
    """
    prev_cursor = (
        list(stored.get("sync_cursor") or [])
        if previous_cursor is None
        else list(previous_cursor)
    )
    current_messages = list(stored.get("messages") or [])
    turn_list = list(turns or [])

    if isinstance(stored.get("synced_uuids"), dict):
        base_synced = dict(stored["synced_uuids"])
    else:
        bootstrap_view = {**stored, "sync_cursor": prev_cursor}
        base_synced = bootstrap_synced_uuids(
            bootstrap_view, turn_list, now=now, align_tail=False
        )

    if delivered_uuids is not None:
        requested_uuids: list[str] = []
        for raw_uid in delivered_uuids:
            uid = str(raw_uid or "").strip()
            if uid and uid not in requested_uuids:
                requested_uuids.append(uid)
        if not requested_uuids:
            return {
                "bootstrapped_synced_uuids": base_synced,
                "turns_to_mark": [],
                "advance_sync_cursor": False,
                "reason": "empty_delivered_uuids",
            }
        turns_by_uuid = {
            str(t.get("uuid")): t for t in turn_list if isinstance(t, dict) and t.get("uuid")
        }
        if any(uid not in turns_by_uuid for uid in requested_uuids):
            return {
                "bootstrapped_synced_uuids": base_synced,
                "turns_to_mark": [],
                "advance_sync_cursor": False,
                "reason": "unknown_delivered_uuid",
            }
        _, frontier = split_unsynced_turns(
            {**stored, "synced_uuids": base_synced}, turn_list
        )
        frontier_by_uuid = {str(t.get("uuid")): t for t in frontier if t.get("uuid")}
        new_uuids = [uid for uid in requested_uuids if uid in frontier_by_uuid]
        if not new_uuids:
            return {
                "bootstrapped_synced_uuids": base_synced,
                "turns_to_mark": [],
                "advance_sync_cursor": False,
                "reason": "duplicate_delivered_uuids",
            }
        frontier_head_uuids = [str(t.get("uuid")) for t in frontier[: len(new_uuids)]]
        if frontier_head_uuids != new_uuids:
            return {
                "bootstrapped_synced_uuids": base_synced,
                "turns_to_mark": [],
                "advance_sync_cursor": False,
                "reason": "non_contiguous_delivered_uuids",
            }
        return {
            "bootstrapped_synced_uuids": base_synced,
            "turns_to_mark": frontier[: len(new_uuids)],
            "advance_sync_cursor": True,
            "reason": "matched_explicit_uuids",
        }

    effective_delivered, is_contiguous, delta_reason = extract_delivered_delta(
        prev_cursor,
        current_messages,
        delivered_messages=delivered_messages,
        delivered_turns_count=delivered_turns_count,
        ran_tool_loop=ran_tool_loop,
        identity_fn=identity_fn,
        is_internal_fn=is_internal_fn,
    )
    if not effective_delivered or not is_contiguous:
        return {
            "bootstrapped_synced_uuids": base_synced,
            "turns_to_mark": [],
            "advance_sync_cursor": False,
            "reason": delta_reason,
        }
    if not turn_list:
        return {
            "bootstrapped_synced_uuids": base_synced,
            "turns_to_mark": [],
            "advance_sync_cursor": True,
            "reason": "no_chatstore_turns",
        }

    _, frontier = split_unsynced_turns(
        {**stored, "synced_uuids": base_synced}, turn_list
    )
    if not frontier:
        return {
            "bootstrapped_synced_uuids": base_synced,
            "turns_to_mark": [],
            "advance_sync_cursor": True,
            "reason": "empty_frontier",
        }

    expected_roles = [m.get("role") for m in effective_delivered]
    if (
        len(frontier) >= len(expected_roles)
        and [t.get("role") for t in frontier[: len(expected_roles)]] == expected_roles
    ):
        return {
            "bootstrapped_synced_uuids": base_synced,
            "turns_to_mark": frontier[: len(expected_roles)],
            "advance_sync_cursor": True,
            "reason": "matched_frontier_head",
        }

    if expected_roles == ["user", "assistant"] and frontier[0].get("role") == "assistant":
        first_uid = frontier[0].get("uuid")
        pos = next(
            (i for i, t in enumerate(turn_list) if t.get("uuid") == first_uid),
            -1,
        )
        if (
            pos > 0
            and turn_list[pos - 1].get("role") == "user"
            and turn_list[pos - 1].get("uuid") in base_synced
        ):
            return {
                "bootstrapped_synced_uuids": base_synced,
                "turns_to_mark": [frontier[0]],
                "advance_sync_cursor": True,
                "reason": "matched_frontier_assistant_after_synced_user",
            }

    return {
        "bootstrapped_synced_uuids": base_synced,
        "turns_to_mark": [],
        "advance_sync_cursor": False,
        "reason": "uncertain_frontier_mismatch",
    }


def apply_delivery_receipt(
    stored: dict,
    turns: list[dict] | None,
    *,
    delivered_messages: list[dict] | None = None,
    delivered_uuids=None,
    delivered_turns_count: int | None = None,
    previous_cursor: list[dict] | None = None,
    ran_tool_loop: bool = False,
    identity_fn=None,
    is_internal_fn=None,
    now: float | None = None,
) -> dict:
    """Apply a verified delivery receipt in-place to stored and return the decision plan."""
    plan = select_turns_for_delivery_receipt(
        stored,
        turns,
        delivered_messages=delivered_messages,
        delivered_uuids=delivered_uuids,
        delivered_turns_count=delivered_turns_count,
        previous_cursor=previous_cursor,
        ran_tool_loop=ran_tool_loop,
        identity_fn=identity_fn,
        is_internal_fn=is_internal_fn,
        now=now,
    )
    if "synced_uuids" not in stored and (
        plan["turns_to_mark"] or plan["bootstrapped_synced_uuids"]
    ):
        stored["synced_uuids"] = dict(plan["bootstrapped_synced_uuids"])
    if plan["turns_to_mark"]:
        chatstore.record_synced_turns(stored, plan["turns_to_mark"], now=now)
    if plan["advance_sync_cursor"]:
        stored["sync_cursor"] = list(stored.get("messages") or [])
        stored.pop("sync_tail_recovered", None)
    return plan
