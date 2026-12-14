"""Media sniffing, cache extraction, and retention pruning for Gemini Desktop Bridge."""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
import re
import shutil
import sqlite3
import time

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
