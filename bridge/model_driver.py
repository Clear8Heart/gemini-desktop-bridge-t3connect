"""M5 · Pluggable ModelDriver interface and macOS AX Driver implementation.

Isolates all macOS Accessibility / BridgeDaemon UDS / GeminiDesktopBridge.app helper
mechanics behind a clean `ModelDriver` protocol so future backends (such as an official
Gemini CLI or Direct API driver) can replace the AX layer without changing M1–M4.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Protocol, runtime_checkable

import daemon_client

READ_ACTIONS = frozenset({"query", "snapshot"})
WATCH_REJECTED_STATUSES = daemon_client.WATCH_REJECTED_STATUSES
MAX_WATCH_BUFFER_BYTES = daemon_client.MAX_WATCH_BUFFER_BYTES
MAX_WATCH_BURST_EVENTS = daemon_client.MAX_WATCH_BURST_EVENTS


@runtime_checkable
class ModelDriver(Protocol):
    """Minimal transport/execution seam between Bridge runtime (M1-M4) and a Gemini backend."""

    name: str
    runtime_kind: str

    def socket_path(self) -> Path:
        """Path to local daemon socket if the driver uses one (or non-existent Path if N/A)."""
        ...

    def ping(self, timeout: float = 1.5) -> dict[str, Any] | None:
        """Lightweight health check that does not mutate UI or submit prompts."""
        ...

    def watch_register(
        self,
        conv_id: str,
        *,
        priority: int = 1,
        ttl: float = 60.0,
        marker: str | None = None,
        mode: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        ...

    def watch_unregister(self, conv_id: str) -> dict[str, Any] | None:
        ...

    def watch_snapshot(
        self,
        conv_id: str,
        *,
        since_version: int = 0,
        long_poll_ms: int = 2000,
    ) -> dict[str, Any] | None:
        ...

    def open_watch_stream(
        self,
        conv_id: str,
        *,
        priority: int = 2,
        ttl: float = 120.0,
        since_version: int = 0,
        marker: str | None = None,
        mode: str | None = None,
        extra: dict[str, Any] | None = None,
        duration: float = 280.0,
    ) -> daemon_client.DaemonWatchStream:
        ...

    def invoke_daemon(
        self,
        action: str,
        budget: float,
        *,
        cancelled: threading.Event | None = None,
        long_poll_ms: int = 0,
        **request: Any,
    ) -> dict[str, Any] | None:
        ...

    def invoke(
        self,
        action: str,
        budget: float,
        *,
        cancelled: threading.Event | None = None,
        long_poll_ms: int = 0,
        submission_pending_fn: Callable[[], bool] | None = None,
        read_anchor_fn: Callable[[Path], dict[str, Any]] | None = None,
        **request: Any,
    ) -> dict[str, Any]:
        ...

    def run_helper(self, folder: Path, helper: Path) -> None:
        ...


class MacOSAXDriver:
    """Current production driver: BridgeDaemon UDS + GeminiDesktopBridge.app AX helper."""

    name = "macos_ax"
    runtime_kind = "ax_daemon"

    def __init__(
        self,
        *,
        support_dir_fn: Callable[[], Path],
        default_support_dir: Path,
        daemon_sock_fn: Callable[[], Path],
        helper_path_fn: Callable[[], Path],
        server_script_path: Path,
        max_watch_buffer_bytes_fn: Callable[[], int] | None = None,
        max_watch_burst_events_fn: Callable[[], int] | None = None,
    ) -> None:
        self._support_dir_fn = support_dir_fn
        self._default_support_dir = default_support_dir
        self._daemon_sock_fn = daemon_sock_fn
        self._helper_path_fn = helper_path_fn
        self._server_script_path = server_script_path
        self._max_watch_buffer_bytes_fn = max_watch_buffer_bytes_fn or (lambda: MAX_WATCH_BUFFER_BYTES)
        self._max_watch_burst_events_fn = max_watch_burst_events_fn or (lambda: MAX_WATCH_BURST_EVENTS)

    def socket_path(self) -> Path:
        sock = self._daemon_sock_fn()
        if sock.parent != self._default_support_dir:
            return sock
        return self._support_dir_fn() / "bridge.sock"

    def ping(self, timeout: float = 1.5) -> dict[str, Any] | None:
        try:
            return self.invoke_daemon("ping", float(timeout))
        except (OSError, ValueError):
            return None

    def watch_register(
        self,
        conv_id: str,
        *,
        priority: int = 1,
        ttl: float = 60.0,
        marker: str | None = None,
        mode: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not conv_id:
            return None
        req: dict[str, Any] = {
            "conversationID": str(conv_id),
            "watchPriority": int(priority),
            "watchTTL": float(ttl),
        }
        if marker:
            req["marker"] = str(marker)
        if mode:
            req["mode"] = str(mode)
        if isinstance(extra, dict):
            for k, v in extra.items():
                if v is not None and k not in req:
                    req[k] = v
        try:
            return self.invoke_daemon("watch_register", 2.0, **req)
        except (OSError, ValueError):
            return None

    def watch_unregister(self, conv_id: str) -> dict[str, Any] | None:
        if not conv_id:
            return None
        try:
            return self.invoke_daemon("watch_unregister", 2.0, conversationID=str(conv_id))
        except (OSError, ValueError):
            return None

    def watch_snapshot(
        self,
        conv_id: str,
        *,
        since_version: int = 0,
        long_poll_ms: int = 2000,
    ) -> dict[str, Any] | None:
        if not conv_id:
            return None
        try:
            budget = max(2.0, (long_poll_ms / 1000.0) + 1.5)
            return self.invoke_daemon(
                "watch_snapshot",
                budget,
                long_poll_ms=int(long_poll_ms),
                conversationID=str(conv_id),
                sinceVersion=int(since_version),
            )
        except (OSError, ValueError):
            return None

    def open_watch_stream(
        self,
        conv_id: str,
        *,
        priority: int = 2,
        ttl: float = 120.0,
        since_version: int = 0,
        marker: str | None = None,
        mode: str | None = None,
        extra: dict[str, Any] | None = None,
        duration: float = 280.0,
    ) -> daemon_client.DaemonWatchStream:
        driver = self

        class _BoundWatchStream(daemon_client.DaemonWatchStream):
            def _max_buffer_bytes(self):
                return driver._max_watch_buffer_bytes_fn()

            def _max_burst_events(self):
                return driver._max_watch_burst_events_fn()

        return _BoundWatchStream(
            conv_id,
            priority=priority,
            ttl=ttl,
            since_version=since_version,
            marker=marker,
            mode=mode,
            extra=extra,
            duration=duration,
            socket_path_fn=self.socket_path,
        )

    def invoke_daemon(
        self,
        action: str,
        budget: float,
        *,
        cancelled: threading.Event | None = None,
        long_poll_ms: int = 0,
        **request: Any,
    ) -> dict[str, Any] | None:
        return daemon_client.invoke_daemon(
            action,
            budget,
            cancelled=cancelled,
            long_poll_ms=long_poll_ms,
            socket_path_fn=self.socket_path,
            **request,
        )

    def run_helper(self, folder: Path, helper: Path) -> None:
        """Own the request directory until both the helper app and its caller finish."""
        with (folder / "caller.lock").open("r+") as caller:
            try:
                request = ["--request", str(folder / "request.json")]
                launch = subprocess.run(
                    ["/usr/bin/open", "-W", "-g", "-n", str(helper), "--args", *request],
                    capture_output=True,
                    text=True,
                )
                response = folder / "response.json"
                if launch.returncode == 0 and response.is_file():
                    payload = json.loads(response.read_text(encoding="utf-8"))
                    if payload.get("status") == "accessibility_required":
                        launch = subprocess.run(
                            [str(helper / "Contents/MacOS/GeminiDesktopBridge"), *request],
                            capture_output=True,
                            text=True,
                        )
                result = {"returncode": launch.returncode, "detail": launch.stderr.strip()}
            except (OSError, ValueError) as error:
                result = {"returncode": -1, "detail": str(error)}
            try:
                pending = folder / "exit.tmp"
                pending.write_text(json.dumps(result), encoding="utf-8")
                pending.replace(folder / "exit.json")
            finally:
                fcntl.flock(caller, fcntl.LOCK_EX)
                shutil.rmtree(folder, ignore_errors=True)

    def invoke(
        self,
        action: str,
        budget: float,
        *,
        cancelled: threading.Event | None = None,
        long_poll_ms: int = 0,
        submission_pending_fn: Callable[[], bool] | None = None,
        read_anchor_fn: Callable[[Path], dict[str, Any]] | None = None,
        **request: Any,
    ) -> dict[str, Any]:
        if cancelled is not None and cancelled.is_set():
            return {
                "status": "submission_cancelled",
                "detail": "Gemini submission cancelled before sending.",
                "may_have_submitted": False,
            }
        if action in READ_ACTIONS and submission_pending_fn is not None and submission_pending_fn():
            return {"status": "submission_pending", "detail": "A Gemini submission is waiting for the window."}
        if not request.pop("_skip_daemon", False):
            daemon_result = self.invoke_daemon(
                action, budget, cancelled=cancelled, long_poll_ms=long_poll_ms, **request
            )
            if daemon_result is not None:
                return daemon_result

        helper = self._helper_path_fn()
        support = self._support_dir_fn()
        if not helper.is_dir():
            return {
                "status": "helper_missing",
                "detail": f"Install the helper at {helper}.",
                "may_have_submitted": False,
            }
        support.mkdir(mode=0o700, parents=True, exist_ok=True)
        deadline = time.time() + budget
        folder = Path(tempfile.mkdtemp(prefix="call-", dir=support))
        worker = None
        try:
            with (folder / "caller.lock").open("w") as caller:
                fcntl.flock(caller, fcntl.LOCK_EX)
                (folder / "request.json").write_text(
                    json.dumps(dict(request, action=action, deadline=deadline)),
                    encoding="utf-8",
                )
                try:
                    worker = subprocess.Popen(
                        [sys.executable, str(self._server_script_path), "--run-helper", str(folder), str(helper)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                except OSError as error:
                    return {
                        "status": "helper_launch_uncertain",
                        "detail": str(error),
                        "may_have_submitted": action == "submit",
                    }
                threading.Thread(target=worker.wait, daemon=True).start()
                response = folder / "response.json"
                exit_status = folder / "exit.json"
                cancel_file = folder / "cancelled"

                def load_response():
                    try:
                        res = json.loads(response.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        return None
                    if action == "submit" and request.get("conversationID") and read_anchor_fn is not None:
                        res.update(read_anchor_fn(folder))
                    return res

                wait_step = 0.03
                while time.time() < deadline + 2:
                    if cancelled is not None and cancelled.is_set() and not cancel_file.exists():
                        cancel_file.touch()
                    if response.is_file():
                        res = load_response()
                        if res is not None and (res.get("status") != "accessibility_required" or exit_status.is_file()):
                            return res
                    if exit_status.is_file():
                        if response.is_file():
                            res = load_response()
                            if res is not None:
                                return res
                        try:
                            exit_result = json.loads(exit_status.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            exit_result = {
                                "returncode": -1,
                                "detail": "The Accessibility helper exited with unreadable status.",
                            }
                        if exit_result["returncode"]:
                            return {
                                "status": "helper_launch_failed",
                                "detail": exit_result["detail"],
                                "may_have_submitted": action == "submit",
                            }
                        return {
                            "status": "helper_exited_without_response",
                            "detail": "The Accessibility helper exited without writing a response.",
                            "may_have_submitted": action == "submit" and (folder / "armed").is_file(),
                        }
                    time.sleep(wait_step)
                    wait_step = min(0.12, wait_step * 1.5)
                if action in {"submit", "answer-input"}:
                    cancel_file.touch()
                res = {
                    "status": "helper_timeout",
                    "detail": (
                        "No response from the Accessibility helper. Query the same task ID before attempting any new submission."
                        if action == "submit"
                        else "Gemini's Accessibility helper did not return before the read deadline. Query the same task ID to recover its reply."
                    ),
                    "may_have_submitted": action == "submit",
                }
                if action == "submit" and request.get("conversationID") and read_anchor_fn is not None:
                    res.update(read_anchor_fn(folder))
                return res
        finally:
            if worker is None:
                shutil.rmtree(folder, ignore_errors=True)


class OfficialCLIDriver:
    """Placeholder drop-in backend for a future official Gemini CLI / Direct API driver.

    Implement `ping`, `invoke`, and `invoke_daemon` to replace MacOSAXDriver without
    touching M1 (pool), M2 (/goal), M3 (journal/delivery), or M4 (host context).
    """

    name = "official_cli"
    runtime_kind = "cli_headless"

    def socket_path(self) -> Path:
        return Path("/nonexistent/gemini-official-cli.sock")

    def ping(self, timeout: float = 1.5) -> dict[str, Any] | None:
        return {"status": "unconfigured", "driver": self.name, "detail": "OfficialCLIDriver not enabled yet."}

    def watch_register(self, conv_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return None

    def watch_unregister(self, conv_id: str) -> dict[str, Any] | None:
        return None

    def watch_snapshot(self, conv_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return None

    def open_watch_stream(self, conv_id: str, **kwargs: Any) -> Any:
        raise NotImplementedError("OfficialCLIDriver streams directly from subprocess stdout.")

    def invoke_daemon(self, action: str, budget: float, **kwargs: Any) -> dict[str, Any] | None:
        return None

    def invoke(self, action: str, budget: float, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "driver_not_implemented",
            "driver": self.name,
            "detail": f"Action '{action}' is not yet implemented for {self.name}.",
            "may_have_submitted": False,
        }

    def run_helper(self, folder: Path, helper: Path) -> None:
        raise NotImplementedError("OfficialCLIDriver does not use macOS AX helper.")


_DRIVERS: dict[str, ModelDriver] = {}
_DEFAULT_DRIVER_NAME = "macos_ax"


def register_driver(driver: ModelDriver, *, default: bool = False) -> ModelDriver:
    """Register a ModelDriver implementation by name."""
    global _DEFAULT_DRIVER_NAME
    _DRIVERS[driver.name] = driver
    if default:
        _DEFAULT_DRIVER_NAME = driver.name
    return driver


def get_driver(name: str | None = None) -> ModelDriver:
    """Return the active ModelDriver (overridable via GEMINI_BRIDGE_DRIVER env var)."""
    chosen = (name or os.environ.get("GEMINI_BRIDGE_DRIVER") or _DEFAULT_DRIVER_NAME).strip()
    if chosen not in _DRIVERS:
        if chosen == "official_cli":
            return register_driver(OfficialCLIDriver())
        raise KeyError(f"Unknown ModelDriver '{chosen}' (registered: {sorted(_DRIVERS)})")
    return _DRIVERS[chosen]


def list_drivers() -> list[str]:
    return sorted(set(_DRIVERS) | {"official_cli"})
