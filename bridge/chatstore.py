"""Read-only ChatStore (ChatInfo2.store) metadata index and UUID sync watermark helpers."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path

DEFAULT_CHATSTORE_BASE = Path.home() / "Library/Caches/com.google.GeminiMacOS/Gemini"
APPLE_EPOCH_OFFSET = 978307200.0
BOOTSTRAP_TIMESTAMP_SLACK_SECONDS = 5.0
HISTORICAL_GAP_THRESHOLD = 10


def discover_chatstore_path(base_dir: Path | None = None) -> Path | None:
    """Return the most recently modified Gemini Desktop ChatInfo2.store path, or None."""
    base = Path(base_dir) if base_dir is not None else DEFAULT_CHATSTORE_BASE
    if not base.is_dir():
        return None
    best_path: Path | None = None
    best_mtime = -1.0
    try:
        entries = list(base.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.startswith("user") or not entry.is_dir():
            continue
        store = entry / "ChatInfo2.store"
        if not store.is_file():
            continue
        wal = Path(str(store) + "-wal")
        try:
            mtime = wal.stat().st_mtime if wal.is_file() else store.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best_mtime = mtime
            best_path = store
    return best_path


def canonical_conv_candidates(raw_conv_id: str | None) -> list[str]:
    """Build candidate ZCHATUUID / ZROBINCONVERSATIONID lookup keys from a Bridge conversation_id."""
    raw = str(raw_conv_id or "").strip()
    if not raw:
        return []
    stripped = raw[len("sidebar.conversation."):] if raw.startswith("sidebar.conversation.") else raw
    bare = stripped[2:] if stripped.startswith("c_") else stripped
    prefixed = stripped if stripped.startswith("c_") else f"c_{stripped}"
    candidates: list[str] = []
    for cand in (raw, stripped, bare, prefixed):
        if cand and cand not in candidates:
            candidates.append(cand)
    return candidates


def read_chatstore_turns(
    conv_id: str | None,
    *,
    store_path: Path | None = None,
    base_dir: Path | None = None,
) -> dict | None:
    """Read authoritative turn metadata (index, uuid, role, bytes, opt, created_at) from ChatInfo2.store."""
    candidates = canonical_conv_candidates(conv_id)
    if not candidates:
        return None
    path = Path(store_path) if store_path is not None else discover_chatstore_path(base_dir=base_dir)
    if path is None or not path.is_file():
        return None
    placeholders = ",".join("?" for _ in candidates)
    sql = f"""
        WITH target_chat AS (
            SELECT c.Z_PK, c.ZCHATUUID, c.ZLASTUPDATEDTIME
            FROM ZCHATINFOSTOREDMODEL c
            WHERE c.ZCHATUUID IN ({placeholders}) OR c.ZROBINCONVERSATIONID IN ({placeholders})
            ORDER BY c.ZLASTUPDATEDTIME DESC
            LIMIT 1
        )
        SELECT tc.ZCHATUUID, tc.ZLASTUPDATEDTIME,
               m.ZMESSAGEINDEX, m.ZMESSAGEUUID, m.ZISUSERTURN,
               m.ZBYTESIZE, m.Z_OPT, m.ZCREATEDTIME
        FROM target_chat tc
        LEFT JOIN ZCHATMESSAGESTOREDMODEL m ON m.ZCHATUUID = tc.ZCHATUUID
        ORDER BY m.ZMESSAGEINDEX ASC, m.Z_PK ASC
    """
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, timeout=0.25, uri=True)) as db:
            db.execute("PRAGMA busy_timeout = 100")
            rows = db.execute(sql, (*candidates, *candidates)).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return None
    if not rows:
        return None
    chat_uuid = str(rows[0][0] or "")
    updated_at = float(rows[0][1] or 0.0)
    turns: list[dict] = []
    for row in rows:
        msg_uuid = row[3]
        if not msg_uuid:
            continue
        turns.append({
            "index": int(row[2] if row[2] is not None else len(turns)),
            "uuid": str(msg_uuid),
            "role": "user" if int(row[4] or 0) == 1 else "assistant",
            "bytes": int(row[5] or 0),
            "opt": int(row[6] or 0),
            "created_at": float(row[7] or 0.0),
        })
    return {
        "chat_uuid": chat_uuid,
        "updated_at": updated_at,
        "turns": turns,
    }


def _turn_entry(turn: dict, ts: float) -> dict:
    return {
        "index": int(turn.get("index", 0)),
        "role": str(turn.get("role") or "assistant"),
        "opt": int(turn.get("opt", 0)),
        "bytes": int(turn.get("bytes", 0)),
        "synced_at": ts,
    }


def bootstrap_synced_uuids(
    conv_item: dict,
    turns: list[dict],
    *,
    now: float | None = None,
    align_tail: bool = False,
) -> dict[str, dict]:
    """Initialize synced_uuids once from legacy sync_cursor without creating historical holes."""
    existing = conv_item.get("synced_uuids")
    if isinstance(existing, dict):
        return existing
    if not turns:
        return {}
    ts = float(time.time() if now is None else now)
    if align_tail:
        return {
            turn["uuid"]: _turn_entry(turn, ts)
            for turn in turns
            if turn.get("uuid")
        }
    cursor = conv_item.get("sync_cursor")
    if not isinstance(cursor, list) or not cursor:
        return {}
    updated_at = float(conv_item.get("updated_at") or 0.0)
    if (
        updated_at > 0.0
        and len(turns) > len(cursor)
        and (
            len(cursor) >= HISTORICAL_GAP_THRESHOLD
            or (len(turns) - len(cursor)) > HISTORICAL_GAP_THRESHOLD
        )
    ):
        cutoff = updated_at + BOOTSTRAP_TIMESTAMP_SLACK_SECONDS
        ts_bootstrapped: dict[str, dict] = {}
        for turn in turns:
            uid = turn.get("uuid")
            created_at = float(turn.get("created_at") or 0.0)
            if not uid or created_at <= 0.0:
                continue
            if (created_at + APPLE_EPOCH_OFFSET) <= cutoff:
                ts_bootstrapped[uid] = _turn_entry(turn, ts)
        if ts_bootstrapped:
            return ts_bootstrapped
    user_quota = sum(1 for m in cursor if isinstance(m, dict) and m.get("role") == "user")
    assistant_quota = sum(1 for m in cursor if isinstance(m, dict) and m.get("role") == "assistant")
    bootstrapped: dict[str, dict] = {}
    u_seen = 0
    a_seen = 0
    for turn in turns:
        role = turn.get("role")
        if role == "user":
            if u_seen < user_quota:
                u_seen += 1
                bootstrapped[turn["uuid"]] = _turn_entry(turn, ts)
        elif role == "assistant":
            if a_seen < assistant_quota:
                a_seen += 1
                bootstrapped[turn["uuid"]] = _turn_entry(turn, ts)
    return bootstrapped


def max_synced_index(synced_uuids: dict | None) -> int:
    """Return the highest ChatStore turn index recorded in synced_uuids, or -1 if none."""
    if not isinstance(synced_uuids, dict) or not synced_uuids:
        return -1
    return max(
        (int(v.get("index", -1)) for v in synced_uuids.values() if isinstance(v, dict)),
        default=-1,
    )


def split_unsynced_turns(conv_item: dict, turns: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split unsynced turns into (historical_holes_below_watermark, frontier_turns_at_or_after_watermark)."""
    if not turns:
        return [], []
    synced = bootstrap_synced_uuids(conv_item, turns)
    max_idx = max_synced_index(synced)
    missing = compute_unsynced_turns({**conv_item, "synced_uuids": synced}, turns)
    if max_idx < 0:
        return [], missing
    historical_holes: list[dict] = []
    frontier: list[dict] = []
    for turn in missing:
        if int(turn.get("index", 0)) < max_idx:
            historical_holes.append(turn)
        else:
            frontier.append(turn)
    return historical_holes, frontier


def compute_unsynced_turns(conv_item: dict, turns: list[dict]) -> list[dict]:
    """Return turns missing from synced_uuids or the tail assistant turn whose opt+bytes grew."""
    if not turns:
        return []
    synced = bootstrap_synced_uuids(conv_item, turns)
    max_synced_idx = max(
        (int(v.get("index", -1)) for v in synced.values() if isinstance(v, dict)),
        default=-1,
    )
    missing: list[dict] = []
    for turn in turns:
        uid = turn.get("uuid")
        if not uid:
            continue
        prev = synced.get(uid)
        if not isinstance(prev, dict):
            missing.append(turn)
            continue
        if (
            turn.get("role") == "assistant"
            and int(turn.get("index", 0)) >= max_synced_idx
            and int(turn.get("opt", 0)) > int(prev.get("opt", 0))
            and int(turn.get("bytes", 0)) > int(prev.get("bytes", 0))
        ):
            missing.append(turn)
    return missing


def record_synced_turns(conv_item: dict, turns: list[dict], *, now: float | None = None) -> bool:
    """Merge only explicitly delivered turns into conv_item['synced_uuids']."""
    if not turns:
        return False
    ts = float(time.time() if now is None else now)
    synced = dict(conv_item.get("synced_uuids") or {})
    changed = False
    for turn in turns:
        uid = turn.get("uuid")
        if not uid:
            continue
        entry = {
            "index": int(turn.get("index", 0)),
            "role": str(turn.get("role") or "assistant"),
            "opt": int(turn.get("opt", 0)),
            "bytes": int(turn.get("bytes", 0)),
            "synced_at": ts,
        }
        prev = synced.get(uid)
        if (
            not isinstance(prev, dict)
            or prev.get("opt") != entry["opt"]
            or prev.get("bytes") != entry["bytes"]
            or prev.get("index") != entry["index"]
        ):
            synced[uid] = entry
            changed = True
    if changed or "synced_uuids" not in conv_item:
        conv_item["synced_uuids"] = synced
        return True
    return False


def match_tail_messages_for_turns(
    missing_turns: list[dict],
    candidate_messages: list[dict],
    *,
    is_internal_fn=None,
) -> tuple[list[dict], list[dict]]:
    """Align the tail of missing_turns against the tail of visible candidate_messages by role."""
    if not missing_turns or not candidate_messages:
        return [], []
    visible: list[dict] = []
    for idx, msg in enumerate(candidate_messages):
        if not isinstance(msg, dict) or not (msg.get("markdown") or msg.get("text") or "").strip():
            continue
        nxt = candidate_messages[idx + 1] if idx + 1 < len(candidate_messages) else None
        if is_internal_fn is not None and is_internal_fn(msg, nxt):
            continue
        visible.append(msg)
    if not visible:
        return [], []
    matched_turns: list[dict] = []
    matched_msgs: list[dict] = []
    v_idx = len(visible) - 1
    for turn in reversed(missing_turns):
        t_role = turn.get("role")
        while v_idx >= 0 and visible[v_idx].get("role") != t_role:
            v_idx -= 1
        if v_idx < 0:
            break
        matched_turns.append(turn)
        matched_msgs.append(visible[v_idx])
        v_idx -= 1
    matched_turns.reverse()
    matched_msgs.reverse()
    return matched_turns, matched_msgs
