"""SQLite submission journal, conversation bindings, and message merge/tail recovery."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

NATIVE_TURN_ERROR = "gemini_turn_error"
TASK_EVENTS_MAX_ROWS = 2000
_INITIALIZED_DBS: set = set()

TRANSIENT_STATUS_REPLIES = {
    "正在等待输入", "等待输入", "正在深入思考", "正在思考", "思考中", "正在运行", "正在启动",
    "waiting for input", "waiting for your input", "thinking", "deep thinking", "running", "starting",
}


class BridgeBusy(RuntimeError):
    pass


@contextlib.contextmanager
def journal(support_dir: Path, *, wait_seconds=0):
    support_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_seconds
    with (support_dir / "server.lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeBusy("The bridge is busy. Retry the same operation and task ID shortly.") from error
                time.sleep(min(0.12, remaining))
        db_path = support_dir / "tasks.sqlite3"
        with contextlib.closing(sqlite3.connect(db_path, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            try:
                st = db_path.stat()
                db_key = (str(db_path), st.st_dev, st.st_ino)
            except OSError:
                db_key = None
            if db_key is None or db_key not in _INITIALIZED_DBS:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("CREATE TABLE IF NOT EXISTS task (id TEXT PRIMARY KEY, item TEXT NOT NULL, active INTEGER NOT NULL)")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active ON task(active) WHERE active = 1")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_binding ON task(json_extract(item, '$.binding_id'))")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_conv ON task(json_extract(item, '$.conversation_id'))")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_acp_session ON task(json_extract(item, '$.acp_session'))")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_status ON task(json_extract(item, '$.status'))")
                db.execute("CREATE TABLE IF NOT EXISTS conversation (id TEXT PRIMARY KEY, item TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS model_catalog (mode TEXT PRIMARY KEY, item TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS shared_folder (path TEXT PRIMARY KEY, name TEXT NOT NULL)")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS watch ("
                    "binding_id TEXT PRIMARY KEY, mode TEXT NOT NULL, created_at REAL NOT NULL, "
                    "last_checked_at REAL NOT NULL DEFAULT 0, last_changed_at REAL NOT NULL DEFAULT 0, "
                    "next_check_at REAL NOT NULL DEFAULT 0)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS task_events ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, ts REAL NOT NULL, "
                    "actor TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, "
                    "phase TEXT, code TEXT, detail TEXT)"
                )
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, id)")
                try:
                    st = db_path.stat()
                    _INITIALIZED_DBS.add((str(db_path), st.st_dev, st.st_ino))
                except OSError:
                    pass
            yield db


@contextlib.contextmanager
def read_journal(support_dir: Path):
    path = support_dir / "tasks.sqlite3"
    if not path.is_file():
        yield None
        return
    # Avoid `?mode=ro` as primary open: when a non-Apple SQLite writer (e.g. Homebrew python3)
    # closes a WAL-mode DB cleanly, it unlinks `-wal` and `-shm`; Apple's /usr/bin/python3
    # SQLite then raises `SQLITE_CANTOPEN: unable to open database file` on first SELECT
    # because a read-only handle refuses to create `-shm`. Opening with `mode=rw` (which never
    # creates a missing DB) + `PRAGMA query_only=ON` permits `-shm` creation while strictly
    # blocking all writes, falling back to `mode=ro` only if the file/dir is read-only.
    conn = None
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", timeout=5.0, uri=True)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        # Probe read immediately so a read-only directory (unable to create -shm) triggers mode=ro fallback here.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", timeout=5.0, uri=True)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
    except Exception:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        raise
    with contextlib.closing(conn) as db:
        yield db


def model_catalog_record(db, mode):
    row = db.execute("SELECT item FROM model_catalog WHERE mode=?", (mode,)).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def model_catalog(db, mode):
    record = model_catalog_record(db, mode)
    models = record.get("models")
    return models if isinstance(models, list) else []


def save_model_catalog(db, mode, result, *, updated_at=None, app_version=None):
    prev_models = model_catalog(db, mode)
    previous_efforts = {m["label"]: m.get("efforts", []) for m in prev_models if isinstance(m, dict) and "label" in m}
    prev_sig = [(m.get("label"), bool(m.get("available"))) for m in prev_models if isinstance(m, dict)]
    models = result.get("models") or []
    for model in models:
        if not model.get("selected") and model.get("label") in previous_efforts:
            model["efforts"] = previous_efforts[model["label"]]
    new_sig = [(m.get("label"), bool(m.get("available"))) for m in models if isinstance(m, dict)]
    payload = dict(result)
    payload["updated_at"] = float(time.time() if updated_at is None else updated_at)
    if app_version:
        payload["app_version"] = str(app_version)
    db.execute(
        "INSERT INTO model_catalog VALUES (?, ?) ON CONFLICT(mode) DO UPDATE SET item=excluded.item",
        (mode, json.dumps(payload, ensure_ascii=False)),
    )
    return prev_sig != new_sig


def model_selector_label(db, mode, requested):
    labels = {option["label"] for option in model_catalog(db, mode)}
    if requested not in labels:
        return None

    def short_label(label):
        return re.split(r"[\s、，,]+", label.strip())[-1]

    short = short_label(requested)
    return short if short and sum(short_label(label) == short for label in labels) == 1 else None


def read_model_catalog_record(support_dir: Path, mode):
    with read_journal(support_dir) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_catalog'").fetchone():
            return {}
        return model_catalog_record(db, mode)


def read_model_catalog(support_dir: Path, mode):
    record = read_model_catalog_record(support_dir, mode)
    models = record.get("models")
    return models if isinstance(models, list) else []


def read_shared_folders(support_dir: Path):
    with read_journal(support_dir) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_folder'").fetchone():
            return {}
        return dict(db.execute("SELECT path, name FROM shared_folder ORDER BY name COLLATE NOCASE, path"))


def read_bindings(support_dir: Path):
    with read_journal(support_dir) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation'").fetchone():
            return []
        return [json.loads(row[0]) for row in db.execute("SELECT item FROM conversation")]


def default_shared_folder(support_dir: Path):
    try:
        return (support_dir / "default-shared-folder").read_text(encoding="utf-8").rstrip("\n")
    except FileNotFoundError:
        return None


def set_default_shared_folder(support_dir: Path, path):
    path = os.path.normpath(str(Path(path).expanduser()))
    if path not in read_shared_folders(support_dir):
        raise ValueError("Choose an exact path returned by --folders before setting a default.")
    with tempfile.NamedTemporaryFile(dir=support_dir, mode="w", encoding="utf-8", delete=False) as file:
        file.write(path + "\n")
    Path(file.name).replace(support_dir / "default-shared-folder")
    return path


def failure_placeholder(text):
    normalized = " ".join(text.replace("\ufffc", "").replace("\u2060", "").split())
    compact = re.sub(r"[，。！？,.!?]", "", normalized)
    return (compact == "Something went wrong Please try again later"
            or compact.replace(" ", "") == "出了点问题请稍后重试")


def transient_status_reply(text):
    if not isinstance(text, str) or len(text.encode("utf-8")) >= 128:
        return False
    normalized = " ".join(text.replace("\ufffc", "").replace("\u2060", "").split())
    compact = re.sub(r"[，。！？,.!?…]", "", normalized)
    return compact.lower() in TRANSIENT_STATUS_REPLIES or compact.replace(" ", "") in TRANSIENT_STATUS_REPLIES


def normalize_failed_reply(item):
    if item["status"] == "completed" and failure_placeholder(item.get("reply", "")):
        item.update(status="task_failed", code=NATIVE_TURN_ERROR, detail=item.pop("reply"))
        item.pop("reply_markdown", None)
        item.pop("acp_delivered", None)
    if item.get("code") == NATIVE_TURN_ERROR:
        item["native_failure_observed"] = True


def pin_conversation(support_dir: Path, item):
    if not item.get("conversation_id"):
        return
    pins = support_dir / "conversation-pins"
    pins.mkdir(exist_ok=True)
    now = time.time()
    conv_id = item["conversation_id"]
    task_id = item["task_id"]
    for existing in pins.glob("*.json"):
        try:
            data = json.loads(existing.read_text(encoding="utf-8"))
            if (data.get("expires_at", 0) <= now
                    or (data.get("conversation_id") == conv_id and data.get("task_id") != task_id)):
                existing.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    pin = pins / (task_id + ".json")
    pending = pin.with_suffix(".tmp")
    fields = {key: item[key] for key in ("task_id", "conversation_id", "expires_at")}
    # D1: Bridge owns native retry from Attempt 0 while task is pinned/active
    fields["bridge_handles_retry"] = True
    pending.write_text(json.dumps(fields), encoding="utf-8")
    pending.replace(pin)


def binding(db, binding_id):
    row = db.execute("SELECT item FROM conversation WHERE id=?", (binding_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown Gemini conversation binding. Bind a selected task on the Mac first.")
    item = json.loads(row[0])
    for key in ("messages", "sync_cursor"):
        if key in item:
            item[key] = [
                message for message in item[key]
                if message["role"] != "assistant" or not failure_placeholder(message["text"])
            ]
    return item


def save_conversation(db, item):
    with db:
        db.execute(
            "INSERT INTO conversation VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET item=excluded.item",
            (item["binding_id"], json.dumps(item, ensure_ascii=False)),
        )


def conversation_binding_id(native_id):
    return "gemini-" + hashlib.sha256(native_id.encode()).hexdigest()[:24]


def _alnum_chars(text):
    return "".join(ch for ch in (text or "") if ch.isalnum())


def is_truncated_markdown(markdown, plain):
    """Return True when markdown drops a material portion/tail of its plain text."""
    plain_alnum = _alnum_chars(plain)
    if not plain_alnum:
        return False
    md_alnum = _alnum_chars(markdown)
    if not md_alnum:
        return True
    if len(plain_alnum) < 40:
        return False
    if len(md_alnum) < int(len(plain_alnum) * 0.92):
        return True
    if len(plain_alnum) >= 80 and len(md_alnum) + 20 < len(plain_alnum):
        tail_anchor = plain_alnum[-12:]
        if tail_anchor not in md_alnum[-120:]:
            return True
    return False


def prefer_complete_markdown(markdown, plain):
    """Return markdown when complete relative to plain text, else fall back to plain."""
    clean_plain = re.sub(r"[\ufffc\u2060]", "", plain or "").strip() if isinstance(plain, str) else ""
    clean_md = markdown.strip() if isinstance(markdown, str) else ""
    if not clean_md:
        return clean_plain
    if clean_plain and is_truncated_markdown(clean_md, clean_plain):
        return clean_plain
    return clean_md


def best_message_text(message):
    if not isinstance(message, dict):
        return ""
    return prefer_complete_markdown(message.get("markdown"), message.get("text") or "")


def visible_messages(snapshot):
    messages = []
    for message in snapshot["messages"]:
        text = message["text"]
        if message["role"] == "user":
            text = re.sub(r"^\[Gemini Bridge [a-f0-9]{20}\]\s*", "", text)
        elif message["role"] == "assistant" and failure_placeholder(text):
            continue
        if text:
            item = {"role": message["role"], "text": text}
            if item["role"] == "assistant" and message.get("markdown"):
                if not is_truncated_markdown(message["markdown"], text):
                    item["markdown"] = message["markdown"]
                    if message.get("markdown_source") == "copy":
                        item["markdown_source"] = "copy"
            messages.append(item)
    return messages


def message_identity(message):
    cleaned = re.sub(r"[\ufffc\u2060\u200b]", "", message["text"])
    return message["role"], " ".join(cleaned.split())


def _normalized_lines(text):
    cleaned = re.sub(r"[\ufffc\u2060\u200b]", "", text or "")
    return [
        " ".join(line.split())
        for line in cleaned.splitlines()
        if line.strip()
    ]


def assistant_text_subset_match(previous, current):
    """Return True when one assistant text is a passive-AX subset of the other."""
    if previous.get("role") != "assistant" or current.get("role") != "assistant":
        return False
    prev_lines = _normalized_lines(previous.get("text"))
    curr_lines = _normalized_lines(current.get("text"))
    if not prev_lines or not curr_lines or len(prev_lines) == len(curr_lines):
        return False
    shorter, longer = (prev_lines, curr_lines) if len(prev_lines) < len(curr_lines) else (curr_lines, prev_lines)
    if sum(len(line) for line in shorter) < 40:
        return False
    if shorter[0] != longer[0] and shorter[-1] != longer[-1]:
        return False
    if len(shorter) == 1 and not (shorter[0] == longer[0] and shorter[-1] == longer[-1]):
        return False
    pos = 0
    for line in shorter:
        try:
            pos = longer.index(line, pos) + 1
        except ValueError:
            return False
    return True


def _messages_equivalent(previous, current, *, allow_assistant_subset=False):
    if message_identity(previous) == message_identity(current):
        return True
    return allow_assistant_subset and assistant_text_subset_match(previous, current)


def _sequences_equivalent(old_slice, new_slice, *, allow_assistant_subset=False):
    if len(old_slice) != len(new_slice):
        return False
    exact_hits = 0
    for previous, current in zip(old_slice, new_slice):
        if message_identity(previous) == message_identity(current):
            exact_hits += 1
        elif not (allow_assistant_subset and assistant_text_subset_match(previous, current)):
            return False
    if allow_assistant_subset and len(old_slice) > 1 and exact_hits == 0:
        return False
    return True


def prompt_matches(messages, prompt):
    normalized = " ".join(re.sub(r"[\ufffc\u2060\u200b]", "", prompt).split())
    return sum(
        message["role"] == "user"
        and " ".join(re.sub(r"[\ufffc\u2060\u200b]", "", message["text"]).split()) == normalized
        for message in messages
    )


def merge_messages(existing, visible, running):
    if not visible:
        return existing
    if not existing:
        return visible

    def _merge_pair(previous, current):
        if previous.get("markdown_source") == "copy" and current.get("markdown_source") != "copy":
            return previous
        if (previous.get("role") == current.get("role") == "assistant"
                and current.get("markdown_source") != "copy"
                and len(previous.get("text") or "") > len(current.get("text") or "")
                and assistant_text_subset_match(previous, current)):
            return previous
        return {**previous, **current}

    def overlay(offset, overlap):
        updated = [
            _merge_pair(previous, current)
            for previous, current in zip(existing[offset:], visible[:overlap])
        ]
        remaining = existing[offset + overlap:] if overlap == len(visible) else visible[overlap:]
        return existing[:offset] + updated + remaining

    for allow_subset in (False, True):
        if len(visible) >= len(existing) and _sequences_equivalent(
            existing, visible[:len(existing)], allow_assistant_subset=allow_subset
        ):
            return overlay(0, len(existing))
        if len(existing) >= len(visible) and _sequences_equivalent(
            existing[-len(visible):], visible, allow_assistant_subset=allow_subset
        ):
            return overlay(len(existing) - len(visible), len(visible))
        for offset in range(len(existing) - len(visible)):
            if _sequences_equivalent(
                existing[offset:offset + len(visible)], visible, allow_assistant_subset=allow_subset
            ):
                return overlay(offset, len(visible))
        for overlap in range(min(len(existing), len(visible)), 0, -1):
            if allow_subset and overlap == 1 and len(existing) > 1 and len(visible) > 1:
                continue
            if _sequences_equivalent(
                existing[-overlap:], visible[:overlap], allow_assistant_subset=allow_subset
            ):
                return overlay(len(existing) - overlap, overlap)
        if (not running and len(visible) == len(existing) and len(visible) > 1
                and _sequences_equivalent(existing[:-1], visible[:-1], allow_assistant_subset=allow_subset)
                and visible[-1]["role"] == existing[-1]["role"] == "assistant"):
            return overlay(0, len(visible) - 1)
    return None


def recover_visible_tail(existing, visible):
    """Append content exposed after a verified suffix of the stored history."""
    if len(existing) < 2 or len(visible) < 2:
        return None
    maximum = min(12, len(existing))
    for allow_subset in (False, True):
        for size in range(maximum, 1, -1):
            suffix = existing[-size:]
            if any(
                _sequences_equivalent(existing[index:index + size], suffix, allow_assistant_subset=allow_subset)
                for index in range(len(existing) - size)
            ):
                continue
            positions = [
                index for index in range(len(visible) - size + 1)
                if _sequences_equivalent(suffix, visible[index:index + size], allow_assistant_subset=allow_subset)
            ]
            if len(positions) == 1:
                end = positions[0] + size
                return existing + visible[end:]
    return None


def expose_conversation(item, status):
    public = {
        key: value for key, value in item.items()
        if key not in {
            "conversation_id",
            "sync_cursor",
            "synced_uuids",
            "sync_tail_recovered",
            "acp_selection",
            "reconciled_rolled_back_ordinal",
            "reconciled_zero_asst_thread",
        }
    }
    public["status"] = status
    return public


def remember_conversation(db, snapshot):
    if snapshot.get("status") not in {"ready", "running"}:
        return snapshot
    native_id = snapshot["conversation_id"]
    binding_id = conversation_binding_id(native_id)
    existing = db.execute("SELECT 1 FROM conversation WHERE id=?", (binding_id,)).fetchone()
    if existing:
        return update_conversation(db, binding(db, binding_id), snapshot)
    if isinstance(native_id, str) and native_id.startswith("sidebar.conversation.c_"):
        raw_hex = native_id[len("sidebar.conversation.c_"):]
        legacy = db.execute(
            "SELECT id FROM conversation WHERE json_extract(item, '$.conversation_id') IN (?, ?) LIMIT 1",
            (raw_hex, native_id),
        ).fetchone()
        if legacy:
            return update_conversation(db, binding(db, legacy[0]), snapshot)
    item = {
        "binding_id": binding_id, "conversation_id": native_id,
        "title": snapshot["title"], "messages": visible_messages(snapshot),
        "unreadable_rows": snapshot["unreadable_rows"], "updated_at": time.time(),
    }
    save_conversation(db, item)
    return expose_conversation(item, snapshot["status"])


def update_conversation(db, item, snapshot):
    status = snapshot.get("status")
    if status not in {"ready", "running"}:
        return {**expose_conversation(item, status), "detail": snapshot.get("detail")}
    native_id = snapshot.get("conversation_id")
    if native_id != item["conversation_id"] and not (
        isinstance(native_id, str) and native_id.startswith("sidebar.conversation.c_")
        and item["conversation_id"] in {native_id.removeprefix("sidebar.conversation."), native_id.removeprefix("sidebar.conversation.c_")}
    ):
        return expose_conversation(item, "not_selected")
    visible = visible_messages(snapshot)
    messages = merge_messages(item["messages"], visible, status == "running")
    if messages is None:
        messages = recover_visible_tail(item["messages"], visible)
        if messages is not None and len(messages) > len(item["messages"]):
            item["sync_tail_recovered"] = True
    if messages is None:
        return {
            **expose_conversation(item, "history_gap"),
            "live_status": status,
            "live_visible_messages": visible,
            "detail": "Gemini exposed only part of the conversation. Bridge kept the last verified history.",
        }
    changes = {
        "messages": messages, "title": snapshot["title"],
        "unreadable_rows": snapshot["unreadable_rows"],
        "conversation_id": native_id,
    }
    cleared_gap = bool(item.pop("sync_gap_delivered", None))
    if cleared_gap or any(item[key] != value for key, value in changes.items()):
        item.update(changes, updated_at=time.time())
        save_conversation(db, item)
    return expose_conversation(item, status)


def read_task(db, task_id):
    row = db.execute("SELECT item FROM task WHERE id=?", (task_id,)).fetchone() if db is not None else None
    return json.loads(row[0]) if row else None


def acp_first_task(db, session):
    row = db.execute(
        "SELECT item FROM task WHERE json_extract(item, '$.acp_session')=? "
        "AND json_extract(item, '$.status') NOT IN ('not_submitted', 'released') ORDER BY rowid DESC LIMIT 1",
        (session,),
    ).fetchone() if db is not None else None
    item = json.loads(row[0]) if row else None
    if (item and item["status"] == "task_failed" and item.get("code") == "submission_unconfirmed"
            and not item.get("binding_id") and not item.get("conversation_id")):
        return None
    return item


def unconfirmed_bound_failure(item):
    return (
        item["status"] == "task_failed" and item.get("binding_id") and item.get("conversation_id")
        and item.get("prompt_text") and not item.get("turn_observed")
        and item.get("code") in {"submission_unconfirmed", "conversation_not_found"}
    )


def newer_bound_turn(db, item):
    return db.execute(
        "SELECT 1 FROM task WHERE rowid > (SELECT rowid FROM task WHERE id=?) "
        "AND json_extract(item, '$.binding_id')=? "
        "AND json_extract(item, '$.status') NOT IN ('not_submitted', 'released') LIMIT 1",
        (item["task_id"], item["binding_id"]),
    ).fetchone() is not None


# --- Media store (merged from media_store.py) ---

GEMINI_CACHE = Path.home() / "Library/Caches/com.google.GeminiMacOS"
GEMINI_MEDIA_URLS = ("https://lh3.googleusercontent.com/gg-dl/", "https://lh3.googleusercontent.com/gg/")
MAX_MEDIA_ITEMS = 12
MAX_MEDIA_BYTES = 40 * 1024 * 1024
MEDIA_RETENTION_SECONDS = 14 * 24 * 3600
CACHE_FILE = re.compile(r"[0-9A-Fa-f-]{36}")
DEFAULT_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
DEFAULT_MAX_TRACKING_SECONDS = 24 * 60 * 60


def sniff_media(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if data.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    return None


def prune_media_outputs(root, now, *, retention_seconds=MEDIA_RETENTION_SECONDS):
    try:
        for folder in root.iterdir():
            if folder.is_dir() and now - folder.stat().st_mtime > retention_seconds:
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


def prune_acp_attachments(root, now, *, keep_task_ids=(), max_age_seconds=DEFAULT_MAX_TRACKING_SECONDS):
    keep = set(keep_task_ids)
    try:
        for folder in root.iterdir():
            if (folder.is_dir() and folder.name not in keep
                    and now - folder.stat().st_mtime > max_age_seconds):
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


def collect_generated_media(
    task_id,
    reply_urls,
    *,
    cache=None,
    output=None,
    support_dir=None,
    task_id_re=DEFAULT_TASK_ID_RE,
    default_cache=GEMINI_CACHE,
):
    """Read cached bytes for image URLs obtained from the actual Gemini reply."""
    cache = Path(cache) if cache else default_cache
    database = cache / "Cache.db"
    urls = list(dict.fromkeys(
        url for url in reply_urls if isinstance(url, str) and url.startswith(GEMINI_MEDIA_URLS)
    ))[:MAX_MEDIA_ITEMS]
    if not urls or not database.is_file() or not task_id_re.fullmatch(task_id):
        return []
    placeholders = ", ".join("?" for _ in urls)
    try:
        with contextlib.closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=1, uri=True)) as db:
            rows = db.execute(
                "SELECT r.request_key, d.isDataOnFS, d.receiver_data FROM cfurl_cache_response r "
                "JOIN cfurl_cache_receiver_data d ON d.entry_ID=r.entry_ID "
                f"WHERE r.request_key IN ({placeholders}) ORDER BY r.entry_ID DESC",
                urls,
            ).fetchall()
    except sqlite3.Error:
        return []
    found = {}
    for request_key, on_disk, payload in rows:
        if request_key in found:
            continue
        try:
            if on_disk:
                name = payload.decode() if isinstance(payload, bytes) else str(payload)
                path = cache / "fsCachedData" / name
                if not CACHE_FILE.fullmatch(name) or not path.is_file() or path.stat().st_size > MAX_MEDIA_BYTES:
                    continue
                data = path.read_bytes()
            else:
                data = bytes(payload or b"")
        except (OSError, UnicodeError):
            continue
        kind = sniff_media(data) if 0 < len(data) <= MAX_MEDIA_BYTES else None
        if kind is not None:
            found[request_key] = (data, kind)
    if not found:
        return []
    if output:
        root = Path(output)
    elif support_dir is not None:
        root = Path(support_dir) / "outputs"
    else:
        root = Path.home() / "Library/Application Support/Gemini Desktop Bridge/outputs"
    folder = root / task_id
    folder.mkdir(parents=True, exist_ok=True)
    prune_media_outputs(root, time.time())
    media = []
    seen = set()
    for request_key in urls:
        if request_key not in found:
            continue
        data, (mime, ext) = found[request_key]
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        kind_name = "image" if mime.startswith("image/") else "file"
        target = folder / f"gemini-{kind_name}-{len(media) + 1}.{ext}"
        target.write_bytes(data)
        media.append({
            "path": str(target), "name": target.name, "mime_type": mime, "bytes": len(data),
            "digest": digest, "url": request_key,
        })
    return media
