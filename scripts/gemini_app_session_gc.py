#!/usr/bin/env python3
"""Auto-paging batch cleaner for unused Gemini.app cloud conversations."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

APPLE_EPOCH = 978307200.0
CID_RE = re.compile(r"c_[0-9a-f]{16}")
HEX16_RE = re.compile(r"[0-9a-f]{16}")


def norm_cid(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    s = str(value).strip()
    for pref in ("conv:sidebar.conversation.", "sidebar.conversation.", "conv:", "robin:"):
        if s.startswith(pref):
            s = s[len(pref):]
    if HEX16_RE.fullmatch(s):
        s = "c_" + s
    return s if CID_RE.fullmatch(s) else None


def load_local_chat_store(home: Path) -> Dict[str, float]:
    pattern = str(home / "Library/Caches/com.google.GeminiMacOS/Gemini/*/ChatInfo2.store")
    stores = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p), reverse=True)
    result: Dict[str, float] = {}
    if not stores:
        return result
    conn = sqlite3.connect(f"file:{stores[0]}?mode=ro", uri=True)
    try:
        for ts, uuid, robin in conn.execute(
            "SELECT ZLASTUPDATEDTIME, ZCHATUUID, ZROBINCONVERSATIONID FROM ZCHATINFOSTOREDMODEL"
        ):
            c = norm_cid(uuid) or norm_cid(robin)
            if not c:
                continue
            unix_ts = (float(ts) + APPLE_EPOCH) if ts is not None else 0.0
            if unix_ts > result.get(c, -1.0):
                result[c] = unix_ts
    finally:
        conn.close()
    return result


def load_protected_and_extra_chats(
    home: Path,
    audit_files: List[str],
    keep_settled: bool,
) -> Tuple[Set[str], Dict[str, float]]:
    t3_protected_keys: Set[str] = set()
    key_to_cids: Dict[str, Set[str]] = {}
    protected_cids: Set[str] = set()
    extra_chats: Dict[str, float] = {}

    def register_t3_thread(tid: str, archived: bool, deleted: bool, settled: bool, native_ids: List[str]) -> None:
        if deleted or archived:
            return
        if not keep_settled and settled:
            return
        t3_protected_keys.add(f"thread:{tid}")
        t3_protected_keys.add(tid)
        for nid in native_ids:
            t3_protected_keys.add(nid)
            t3_protected_keys.add(f"binding:{nid}")
            t3_protected_keys.add(f"session:{nid}")

    def register_mapping(key: Optional[str], bid: Optional[str], cid: Optional[str], robin: Optional[str]) -> None:
        cs = [x for x in (norm_cid(cid), norm_cid(robin)) if x]
        for c in cs:
            if key:
                key_to_cids.setdefault(key, set()).add(c)
            if bid:
                key_to_cids.setdefault(bid, set()).add(c)
                key_to_cids.setdefault("binding:" + bid, set()).add(c)

    for path in audit_files:
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for tid, info in (data.get("t3_threads") or {}).items():
            register_t3_thread(
                tid,
                bool(info.get("archived")),
                bool(info.get("deleted")),
                bool(info.get("settled")),
                list(info.get("native_ids") or []),
            )
        for r in data.get("sticky_routes") or []:
            if len(r) >= 8:
                register_mapping(r[0], r[2], r[3], r[7])
        for bc in data.get("bridge_convs") or []:
            register_mapping(None, bc.get("binding_id"), bc.get("conversation_id"), bc.get("robin_id"))
        for p in data.get("pins") or []:
            c = norm_cid(p.get("conversation_id") or p.get("conversationID"))
            if c:
                protected_cids.add(c)
        for at in data.get("active_tasks") or []:
            c = norm_cid(at.get("conversation_id"))
            if c:
                protected_cids.add(c)
        for ch in data.get("chats") or []:
            c = norm_cid(ch.get("uuid")) or norm_cid(ch.get("robin"))
            if c:
                ts = float(ch.get("updated_at") or 0.0)
                if ts > extra_chats.get(c, -1.0):
                    extra_chats[c] = ts

    t3_db = home / ".t3/userdata/statev2.sqlite"
    if t3_db.exists():
        c = sqlite3.connect(f"file:{t3_db}?mode=ro", uri=True)
        try:
            native_by_tid: Dict[str, Set[str]] = {}
            for ptid, tid, psid in c.execute(
                "SELECT provider_thread_id, thread_id, provider_session_id "
                "FROM orchestration_v2_projection_provider_threads "
                "WHERE provider_instance_id LIKE '%gemini%' OR provider_thread_id LIKE '%gemini%'"
            ):
                for s in (ptid or "", psid or ""):
                    for m in re.findall(r"gemini-(?:acp-session-[0-9a-f-]+|[0-9a-f]{16,32})", s):
                        native_by_tid.setdefault(tid, set()).add(m)
            for psid, tid in c.execute(
                "SELECT provider_session_id, thread_id "
                "FROM orchestration_v2_projection_provider_sessions "
                "WHERE provider_instance_id LIKE '%gemini%' OR provider_session_id LIKE '%gemini%'"
            ):
                for m in re.findall(r"gemini-(?:acp-session-[0-9a-f-]+|[0-9a-f]{16,32})", psid or ""):
                    native_by_tid.setdefault(tid, set()).add(m)
            for tid, arch, deleted, pj in c.execute(
                "SELECT thread_id, archived_at, deleted_at, payload_json "
                "FROM orchestration_v2_projection_threads"
            ):
                d = json.loads(pj) if pj else {}
                register_t3_thread(
                    tid,
                    arch is not None,
                    deleted is not None,
                    bool(d.get("settledAt") or d.get("settled")),
                    sorted(native_by_tid.get(tid, ())),
                )
        finally:
            c.close()

    base = home / "Library/Application Support/Gemini Desktop Bridge"
    tasks_db = base / "tasks.sqlite3"
    if tasks_db.exists():
        c = sqlite3.connect(f"file:{tasks_db}?mode=ro", uri=True)
        try:
            for bid, item in c.execute("SELECT id, item FROM conversation"):
                d = json.loads(item)
                register_mapping(None, bid, d.get("conversation_id") or d.get("conversationID"), d.get("robin_conversation_id"))
            for item, in c.execute("SELECT item FROM task WHERE active=1"):
                d = json.loads(item)
                cid = norm_cid(d.get("conversation_id") or d.get("conversationID"))
                if cid:
                    protected_cids.add(cid)
        finally:
            c.close()

    pool_db = base / "pool-state.sqlite3"
    if pool_db.exists():
        c = sqlite3.connect(f"file:{pool_db}?mode=ro", uri=True)
        try:
            for row in c.execute(
                "SELECT key, binding_id, conversation_id, robin_conversation_id FROM sticky_routes"
            ):
                register_mapping(row[0], row[1], row[2], row[3])
        finally:
            c.close()

    now = time.time()
    for p in glob.glob(str(base / "conversation-pins/*.json")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                pd = json.load(f)
            if float(pd.get("expires_at") or 0) > now:
                cid = norm_cid(pd.get("conversation_id") or pd.get("conversationID"))
                if cid:
                    protected_cids.add(cid)
        except Exception:
            pass

    for k in t3_protected_keys:
        protected_cids.update(key_to_cids.get(k, ()))

    return protected_cids, extra_chats


def wait_until_daemon_idle(daemon_client, sock: Path, max_wait_s: float = 180.0) -> bool:
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        h = daemon_client.invoke_daemon("health", 8.0, socket_path_fn=lambda: sock)
        if not h:
            time.sleep(2.0)
            continue
        if not h.get("ui_busy") and int(h.get("queued") or 0) == 0 and h.get("arbiter_owner") == "idle":
            return True
        time.sleep(3.0)
    return False


def refresh_chats(home: Path, extra_files: List[str]) -> Dict[str, float]:
    chats = load_local_chat_store(home)
    for path in extra_files:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for ch in data.get("chats") or []:
                c = norm_cid(ch.get("uuid")) or norm_cid(ch.get("robin"))
                if c:
                    ts = float(ch.get("updated_at") or 0.0)
                    if ts > chats.get(c, -1.0):
                        chats[c] = ts
    return chats


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-paging cleaner for old unbound Gemini.app conversations.")
    ap.add_argument("--min-age-hours", type=float, default=48.0)
    ap.add_argument("--keep-settled", action="store_true")
    ap.add_argument("--audit-file", action="append", default=[])
    ap.add_argument("--extra-chats-file", action="append", default=[])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--confirmed", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-empty-scrolls", type=int, default=6)
    ap.add_argument("--pause-s", type=float, default=0.35)
    ap.add_argument("--initial-delay", type=float, default=0.0)
    ap.add_argument("--jsonl", type=str, default="")
    args = ap.parse_args()

    if args.dry_run == args.confirmed:
        print("ERROR: specify exactly one of --dry-run or --confirmed", file=sys.stderr)
        return 2

    if args.initial_delay > 0:
        print(f"[gc] sleeping {args.initial_delay:.1f}s before start...", flush=True)
        time.sleep(args.initial_delay)

    home = Path.home()
    base = home / "Library/Application Support/Gemini Desktop Bridge"
    sock = base / "bridge.sock"
    sys.path.insert(0, str(base))
    import daemon_client  # type: ignore

    now = time.time()
    cutoff = now - args.min_age_hours * 3600.0
    protected_cids, _ = load_protected_and_extra_chats(home, args.audit_file, keep_settled=args.keep_settled)
    chats = refresh_chats(home, args.extra_chats_file)

    print(
        f"[gc] mode={'DRY_RUN' if args.dry_run else 'CONFIRMED'} "
        f"known_chats={len(chats)} protected={len(protected_cids)} cutoff_h={args.min_age_hours}",
        flush=True,
    )

    stats = {
        "pages": 0,
        "attempted": 0,
        "deleted": 0,
        "dry_run_ok": 0,
        "skipped_busy": 0,
        "skipped_unknown_ts": 0,
        "not_found": 0,
        "retries": 0,
        "errors": 0,
    }
    skipped_forever: Set[str] = set()
    fail_counts: Dict[str, int] = {}
    empty_scrolls = 0
    consecutive_errors = 0
    need_scroll = False
    jsonl_fp = open(args.jsonl, "a", encoding="utf-8") if args.jsonl else None

    try:
        while True:
            if args.limit > 0 and (stats["deleted"] + stats["dry_run_ok"]) >= args.limit:
                print(f"[gc] reached limit={args.limit}, stopping.", flush=True)
                break
            if not wait_until_daemon_idle(daemon_client, sock, max_wait_s=180.0):
                print("[gc] daemon stayed busy >180s, pausing run.", flush=True)
                break

            page = daemon_client.invoke_daemon(
                "sidebar_page", 22.0, socket_path_fn=lambda: sock, scrollToBottom=need_scroll
            ) or {}
            if page.get("status") != "ready":
                consecutive_errors += 1
                stats["retries"] += 1
                print(f"[gc] sidebar_page retry #{consecutive_errors}: {page}", flush=True)
                if consecutive_errors >= 8:
                    print("[gc] too many consecutive sidebar_page failures, stopping.", flush=True)
                    break
                time.sleep(min(15.0, 2.5 * consecutive_errors))
                continue

            consecutive_errors = 0
            stats["pages"] += 1
            chats = refresh_chats(home, args.extra_chats_file)
            loaded_ids = [norm_cid(x) for x in (page.get("ids") or [])]
            loaded_ids = [c for c in loaded_ids if c and c not in skipped_forever]

            eligible: List[Tuple[str, float]] = []
            for c in loaded_ids:
                if c in protected_cids:
                    continue
                ts = chats.get(c)
                if ts is None:
                    stats["skipped_unknown_ts"] += 1
                    continue
                if ts < cutoff:
                    eligible.append((c, ts))

            eligible.sort(key=lambda item: item[1])
            print(
                f"[gc] page #{stats['pages']} (scroll={need_scroll}): visible={len(loaded_ids)} "
                f"total_rows={page.get('total_rows')} eligible={len(eligible)} deleted_so_far={stats['deleted']}",
                flush=True,
            )

            if not eligible:
                if not need_scroll:
                    need_scroll = True
                    continue
                empty_scrolls += 1
                if empty_scrolls >= args.max_empty_scrolls:
                    print(f"[gc] no eligible rows after {empty_scrolls} bottom-scrolls, done!", flush=True)
                    break
                time.sleep(1.5)
                continue

            empty_scrolls = 0
            need_scroll = False
            for cid, ts in eligible:
                if args.limit > 0 and (stats["deleted"] + stats["dry_run_ok"]) >= args.limit:
                    break
                if not wait_until_daemon_idle(daemon_client, sock, max_wait_s=120.0):
                    break
                full_id = "sidebar.conversation." + cid
                stats["attempted"] += 1
                kwargs = {"conversationID": full_id}
                if args.dry_run:
                    kwargs["dryRun"] = True
                else:
                    kwargs["confirmed"] = True

                res = daemon_client.invoke_daemon("delete", 22.0, socket_path_fn=lambda: sock, **kwargs) or {}
                st = res.get("status", "no_response")
                age_d = round((now - ts) / 86400.0, 2)
                rec = {"ts": time.time(), "cid": cid, "age_d": age_d, "status": st, "detail": res.get("detail", "")}
                if jsonl_fp:
                    jsonl_fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    jsonl_fp.flush()

                if st == "deleted":
                    stats["deleted"] += 1
                    consecutive_errors = 0
                    print(f"[gc] DELETED {cid} (age={age_d}d) [{stats['deleted']}]", flush=True)
                elif st == "delete_preview":
                    stats["dry_run_ok"] += 1
                    skipped_forever.add(cid)
                    print(f"[gc] DRY_RUN_OK {cid} (age={age_d}d) [{stats['dry_run_ok']}]", flush=True)
                elif st == "conversation_not_found":
                    stats["not_found"] += 1
                elif st in ("conversation_busy", "conversation_tracked", "delete_dialog_mismatch"):
                    stats["skipped_busy"] += 1
                    skipped_forever.add(cid)
                    print(f"[gc] SKIP_FOREVER {cid} ({st}): {res.get('detail', '')}", flush=True)
                else:
                    fail_counts[cid] = fail_counts.get(cid, 0) + 1
                    stats["retries"] += 1
                    if fail_counts[cid] >= 2:
                        skipped_forever.add(cid)
                        stats["errors"] += 1
                        print(f"[gc] SKIP_AFTER_2_FAILS {cid} ({st}): {res.get('detail', '')}", flush=True)
                    else:
                        print(f"[gc] RETRY_LATER {cid} ({st}, fail#{fail_counts[cid]}), backing off...", flush=True)
                        time.sleep(2.0)
                        break

                time.sleep(args.pause_s)
    finally:
        if jsonl_fp:
            jsonl_fp.close()

    print(f"[gc] DONE stats={json.dumps(stats)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
