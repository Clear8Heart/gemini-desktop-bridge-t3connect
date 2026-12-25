"""Shared hot-reload watch, syntax validation, state serialization, and execv helpers."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable


def collect_watch_paths(candidates: list[Path]) -> list[Path]:
    """Deduplicate and filter existing watch paths in deterministic order."""
    seen: set[str] = set()
    paths: list[Path] = []
    for p in candidates:
        sp = str(p)
        if sp not in seen and p.exists():
            seen.add(sp)
            paths.append(p)
    return paths


def snapshot_paths(paths: list[Path]) -> dict[str, tuple[int, int] | None]:
    snap: dict[str, tuple[int, int] | None] = {}
    for p in paths:
        try:
            st = p.stat()
            snap[str(p)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[str(p)] = None
    return snap


def paths_changed(
    paths: list[Path],
    baseline: dict[str, tuple[int, int] | None],
    env_vars: tuple[str, ...] = (),
    disable_env_vars: tuple[str, ...] = (),
) -> bool:
    for env_var in (*env_vars, *disable_env_vars):
        if os.environ.get(env_var) == "0":
            return False
    return snapshot_paths(paths) != baseline


def syntax_ok(
    paths: list[Path],
    *,
    self_path: Path | None = None,
    required_path: Path | None = None,
    require_all_exist: bool = False,
    check_json: bool = False,
    log_fn: Callable[[str], None] | None = None,
    on_error: Callable[[Path, Exception], None] | None = None,
) -> bool:
    req = required_path or self_path
    req_resolved = req.resolve() if req is not None else None
    for p in paths:
        if not p.exists():
            if require_all_exist or (req_resolved is not None and p.resolve() == req_resolved):
                err = FileNotFoundError(f"watched file missing: {p}")
                if log_fn is not None:
                    log_fn(f"skipping reload: {err}")
                if on_error is not None:
                    on_error(p, err)
                return False
            continue
        try:
            source = p.read_text(encoding="utf-8")
            if p.suffix == ".py":
                compile(source, str(p), "exec")
            elif check_json and p.suffix == ".json":
                json.loads(source)
        except (OSError, SyntaxError, ValueError) as err:
            if log_fn is not None:
                log_fn(f"skipping reload due to {p.name}: {err}")
            if on_error is not None:
                on_error(p, err)
            return False
    return True


def execv_script(script_path: str | Path) -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    script = str(Path(script_path).resolve())
    os.execv(sys.executable, [sys.executable, "-B", script, *sys.argv[1:]])


class StdinLineReader:
    """Unbuffered fd-0 line reader whose unread remainder can be serialized across os.execv."""

    def __init__(self, initial_bytes: bytes = b"") -> None:
        self.buf = bytearray(initial_bytes)
        self.eof = False

    def readline(self) -> str:
        while True:
            nl = self.buf.find(b"\n")
            if nl != -1:
                line = bytes(self.buf[: nl + 1])
                del self.buf[: nl + 1]
                return line.decode("utf-8", errors="replace")
            if self.eof:
                if self.buf:
                    line = bytes(self.buf)
                    self.buf.clear()
                    return line.decode("utf-8", errors="replace")
                return ""
            chunk = os.read(0, 65536)
            if not chunk:
                self.eof = True
            else:
                self.buf.extend(chunk)


def save_hot_state(
    state_key: str,
    state_payload: Any,
    pending_line: str,
    remainder_bytes: bytes,
    *,
    prefix: str = "gemini-hot-",
) -> str:
    payload = {
        state_key: state_payload,
        "pending_line": pending_line,
        "remainder_b64": base64.b64encode(remainder_bytes).decode("ascii") if remainder_bytes else "",
    }
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def load_hot_state(env_var: str) -> dict | None:
    path = os.environ.pop(env_var, None)
    if not path:
        return None
    try:
        raw = Path(path).read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, ValueError):
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
