"""Host client adapter boundary isolating local T3 Code SQLite/env coupling from ACP core."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import sqlite3


class HostClientAdapter:
    """Minimal 6-method interface for host client integration (T3 Code or headless/remote)."""

    def is_remote(self) -> bool:
        return False

    def current_thread_id(self) -> str:
        return ""

    def userdata_dir(self) -> Path | None:
        return None

    def resolve_thread_id(self, session: str, *, persist: bool = True) -> str:
        return ""

    def thread_status(self, session: str) -> dict:
        return {"binding_id": session, "t3_status": "remote", "running": False, "auto_sync": False}

    def supports_local_watch(self) -> bool:
        return False


class NullAdapter(HostClientAdapter):
    """No-op adapter for remote SSH / non-T3 ACP clients."""

    def is_remote(self) -> bool:
        return True

    def thread_status(self, session: str) -> dict:
        return {"binding_id": session, "t3_status": "remote", "running": False, "auto_sync": False}

    def supports_local_watch(self) -> bool:
        return False


class T3LocalAdapter(HostClientAdapter):
    """Local T3 Code adapter backed by ~/.t3/userdata/statev2.sqlite and T3CODE_THREAD_ID."""

    def __init__(self, *, userdata_fn, resolve_thread_fn, watch_pid_fn=None):
        self._userdata_fn = userdata_fn
        self._resolve_thread_fn = resolve_thread_fn
        self._watch_pid_fn = watch_pid_fn

    def is_remote(self) -> bool:
        return False

    def current_thread_id(self) -> str:
        return os.environ.get("T3CODE_THREAD_ID", "").strip()

    def userdata_dir(self) -> Path | None:
        return self._userdata_fn()

    def resolve_thread_id(self, session: str, *, persist: bool = True) -> str:
        return self._resolve_thread_fn(session, persist=persist)

    def thread_status(self, session: str) -> dict:
        database = self._userdata_fn() / "statev2.sqlite"
        thread = self._resolve_thread_fn(session)
        status = "missing"
        if database.is_file():
            try:
                with contextlib.closing(
                    sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", timeout=0.25, uri=True)
                ) as db:
                    row = db.execute(
                        "SELECT provider_instance_id, deleted_at FROM orchestration_v2_projection_threads WHERE thread_id=?",
                        (thread,),
                    ).fetchone()
                    if row is not None:
                        status = "deleted" if row[1] else ("active" if row[0] else "idle")
            except sqlite3.Error:
                status = "unreadable"
        auto_sync = bool(self._watch_pid_fn(session)) if self._watch_pid_fn else False
        return {
            "binding_id": session,
            "thread_id": thread,
            "t3_status": status,
            "running": status == "active",
            "auto_sync": auto_sync,
        }

    def supports_local_watch(self) -> bool:
        return True


def select_adapter(*, remote: bool, userdata_fn=None, resolve_thread_fn=None, watch_pid_fn=None) -> HostClientAdapter:
    if remote or userdata_fn is None or resolve_thread_fn is None:
        return NullAdapter()
    return T3LocalAdapter(
        userdata_fn=userdata_fn,
        resolve_thread_fn=resolve_thread_fn,
        watch_pid_fn=watch_pid_fn,
    )
