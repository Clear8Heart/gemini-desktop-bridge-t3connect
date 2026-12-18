"""Unix domain socket client and WatchHub push stream for BridgeDaemon."""

from __future__ import annotations

import json
import select
import socket
import threading
import time

WATCH_REJECTED_STATUSES = frozenset({"conversation_not_found", "result_unavailable"})
MAX_WATCH_BUFFER_BYTES = 4 * 1024 * 1024
MAX_WATCH_BURST_EVENTS = 4096

_DAEMON_SOCK_LOCAL = threading.local()


def _close_cached_daemon_sock():
    sock = getattr(_DAEMON_SOCK_LOCAL, "sock", None)
    _DAEMON_SOCK_LOCAL.sock = None
    _DAEMON_SOCK_LOCAL.path = None
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


class DaemonWatchStream:
    """Single-connection persistent push stream from BridgeDaemon (`watch_subscribe`)."""

    def __init__(
        self,
        conv_id,
        *,
        priority=2,
        ttl=120.0,
        since_version=0,
        marker=None,
        mode=None,
        extra=None,
        duration=280.0,
        socket_path_fn=None,
    ):
        self.conv_id = str(conv_id)
        self.closed = True
        self._eof = False
        self._overflowed = False
        self._sock = None
        self._buf = bytearray()
        if socket_path_fn is None:
            return
        sock_path = socket_path_fn()
        if not conv_id or not sock_path.exists():
            return
        req = {
            "action": "watch_subscribe",
            "conversationID": self.conv_id,
            "watchPriority": int(priority),
            "watchTTL": float(ttl),
            "sinceVersion": int(since_version),
            "deadline": time.time() + float(duration),
        }
        if marker:
            req["marker"] = str(marker)
        if mode:
            req["mode"] = str(mode)
        if isinstance(extra, dict):
            for k, v in extra.items():
                if v is not None and k not in req:
                    req[k] = v
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(2.0)
            sock.connect(str(sock_path))
            sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            sock.setblocking(False)
            self._sock = sock
            self.closed = False
        except OSError:
            try:
                sock.close()
            except OSError:
                pass

    def _close_sock(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _max_buffer_bytes(self):
        return MAX_WATCH_BUFFER_BYTES

    def _max_burst_events(self):
        return MAX_WATCH_BURST_EVENTS

    def _drain_available(self, max_bytes=262144):
        """Read immediately available bytes from the non-blocking socket without waiting."""
        if self.closed or self._eof or self._sock is None:
            return False
        max_buf = self._max_buffer_bytes()
        total = 0
        got_any = False
        while total < max_bytes:
            try:
                chunk = self._sock.recv(65536)
            except BlockingIOError:
                break
            except OSError:
                self._eof = True
                self._close_sock()
                break
            if not chunk:
                self._eof = True
                self._close_sock()
                break
            self._buf.extend(chunk)
            got_any = True
            total += len(chunk)
            if len(self._buf) > max_buf:
                self._overflowed = True
                self.close()
                return False
        return got_any

    def _pop_all_events(self):
        events = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            raw = bytes(self._buf[:nl])
            del self._buf[:nl + 1]
            try:
                ev = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(ev, dict):
                events.append(ev)
        if len(self._buf) > self._max_buffer_bytes():
            self._overflowed = True
            self.close()
        return events

    def _drain_burst_events(self):
        """Drain all currently queued events across potentially >256KB socket bursts."""
        events = []
        max_buf = self._max_buffer_bytes()
        max_burst = self._max_burst_events()
        overflowed = False
        while not self.closed and len(events) < max_burst:
            got_more = self._drain_available()
            batch = self._pop_all_events()
            if batch:
                events.extend(batch)
            if getattr(self, "_overflowed", False):
                overflowed = True
                break
            if not got_more or self._eof or self.closed:
                break
            if not batch and len(self._buf) >= max_buf:
                overflowed = True
                self.close()
                break
        if overflowed:
            self._overflowed = False
            events.append({"event": "buffer_overflow"})
        return events

    def drain(self):
        """Discard any currently queued buffered events."""
        if self.closed:
            return 0
        events = self._drain_burst_events()
        for ev in events:
            if ev.get("event") in {"daemon_restarting", "timeout"} or ev.get("status") == "invalid_request":
                self.close()
                break
        if self._eof and b"\n" not in self._buf:
            self.close()
        return len(events)

    def next_event(self, timeout=5.0, *, cancelled=None):
        """Wait for the next pushed JSON event, coalescing any queued burst to the newest event."""
        if self.closed:
            return None
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            events = self._drain_burst_events()
            if events:
                should_close = False
                control_event = None
                latest_snapshot = None
                latest_progress = None
                progress_events = []
                latest_event = None
                for ev in events:
                    latest_event = ev
                    ev_type = ev.get("event")
                    if ev_type in {"daemon_restarting", "buffer_overflow"} or ev.get("status") == "invalid_request":
                        should_close = True
                        control_event = ev
                    elif ev_type == "timeout":
                        should_close = True
                    elif ev_type == "snapshot" and isinstance(ev.get("payload"), dict):
                        pst = ev["payload"].get("status")
                        if pst and pst not in WATCH_REJECTED_STATUSES:
                            latest_snapshot = ev
                    elif ev_type == "progress" and isinstance(ev.get("progress"), dict):
                        latest_progress = ev
                        progress_events.append(ev["progress"])
                if should_close or (self._eof and b"\n" not in self._buf):
                    self.close()
                if (latest_snapshot is not None
                        and latest_snapshot["payload"].get("status") in {"completed", "ready"}):
                    if progress_events:
                        latest_snapshot = dict(latest_snapshot, _progress_events=progress_events)
                    return latest_snapshot
                if control_event is not None:
                    return control_event
                if latest_snapshot is not None:
                    if progress_events:
                        latest_snapshot = dict(latest_snapshot, _progress_events=progress_events)
                    return latest_snapshot
                if latest_progress is not None:
                    if len(progress_events) > 1:
                        latest_progress = dict(latest_progress, _progress_events=progress_events)
                    return latest_progress
                return latest_event
            if self.closed or self._eof or self._sock is None:
                self.close()
                return None
            if cancelled is not None and cancelled.is_set():
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            try:
                ready, _, _ = select.select([self._sock], [], [], min(0.1, rem))
            except (OSError, ValueError):
                self.close()
                return None
            if not ready:
                continue
            self._drain_available()
            if (self.closed or self._eof) and b"\n" not in self._buf:
                self.close()
                return None

    def close(self):
        self.closed = True
        self._eof = True
        self._buf.clear()
        self._close_sock()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def invoke_daemon(action, budget, *, cancelled=None, long_poll_ms=0, socket_path_fn=None, **request):
    if socket_path_fn is None:
        return None
    sock_path = socket_path_fn()
    if not sock_path.exists():
        _close_cached_daemon_sock()
        return None
    payload_dict = dict(request, action=action, deadline=time.time() + budget)
    if long_poll_ms:
        payload_dict["longPollMs"] = int(long_poll_ms)
    line = (json.dumps(payload_dict, ensure_ascii=False) + "\n").encode("utf-8")
    changes_turn = action in {"submit", "answer-input", "stop"}
    keep_alive = not changes_turn
    sock_path_str = str(sock_path)

    def uncertain_outcome():
        return {
            "status": "helper_timeout",
            "detail": f"Bridge daemon did not confirm {action}. Query the same task ID before retrying.",
            "may_have_submitted": action == "submit",
            "retry_safe": False,
        }

    for attempt in range(2):
        sent_request = False
        reused = False
        sock = None
        if keep_alive and getattr(_DAEMON_SOCK_LOCAL, "path", None) == sock_path_str:
            sock = getattr(_DAEMON_SOCK_LOCAL, "sock", None)
            _DAEMON_SOCK_LOCAL.sock = None
            _DAEMON_SOCK_LOCAL.path = None
            if sock is not None:
                reused = True
        if sock is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        keep_socket = False
        try:
            if not reused:
                sock.settimeout(min(5.0, max(1.0, budget)))
                sock.connect(sock_path_str)
                sock.setblocking(False)
            view = memoryview(line)
            while view:
                if cancelled is not None and cancelled.is_set():
                    return {
                        "status": "submission_cancelled",
                        "detail": "Gemini submission cancelled before sending.",
                        "may_have_submitted": False,
                    }
                if time.time() >= payload_dict["deadline"]:
                    raise TimeoutError("Timed out writing request to bridge daemon")
                _, writable, _ = select.select([], [sock], [], 0.05)
                if writable:
                    try:
                        written = sock.send(view)
                    except BlockingIOError:
                        continue
                    if written <= 0:
                        raise OSError("Unix socket closed during write")
                    view = view[written:]
            sent_request = True
            cancel_sent = False
            buf = bytearray()
            wait_until = payload_dict["deadline"] + 2
            def _send_cancel_nonblocking():
                payload = memoryview(b'{"cancel":true}\n')
                end_at = time.monotonic() + 0.15
                while payload and time.monotonic() < end_at:
                    try:
                        _, wr, _ = select.select([], [sock], [], 0.05)
                        if not wr:
                            continue
                        n = sock.send(payload)
                        if n <= 0:
                            break
                        payload = payload[n:]
                    except BlockingIOError:
                        continue
                    except OSError:
                        break

            while time.time() < wait_until:
                if cancelled is not None and cancelled.is_set() and not cancel_sent:
                    _send_cancel_nonblocking()
                    cancel_sent = True
                remaining = max(0.01, min(0.05, wait_until - time.time()))
                readable, _, _ = select.select([sock], [], [], remaining)
                if not readable:
                    continue
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in buf:
                    break
            else:
                if changes_turn and not cancel_sent:
                    _send_cancel_nonblocking()
                if changes_turn:
                    return uncertain_outcome()
                return {
                    "status": "helper_timeout",
                    "detail": "Gemini's Accessibility helper did not return before the read deadline. Query the same task ID to recover its reply.",
                    "may_have_submitted": False,
                }
            if buf:
                if b"\n" not in buf:
                    if not changes_turn and attempt == 0:
                        time.sleep(0.05)
                        continue
                    if changes_turn:
                        return uncertain_outcome()
                    return None
                raw_line, newline, rest = buf.partition(b"\n")
                result = json.loads(raw_line.decode("utf-8"))
                if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                    raise ValueError("Invalid bridge daemon response")
                if result.get("status") == "daemon_restarting":
                    if changes_turn and result.get("may_have_submitted") is not False:
                        return uncertain_outcome()
                    if attempt == 0:
                        time.sleep(0.25)
                        continue
                    return None
                if (result.get("status") in {"keyboard_events_unavailable_in_daemon", "accessibility_required"}
                        and result.get("may_have_submitted") is False):
                    return None
                if (keep_alive and newline and not rest and not cancel_sent
                        and not (cancelled is not None and cancelled.is_set())):
                    _DAEMON_SOCK_LOCAL.sock = sock
                    _DAEMON_SOCK_LOCAL.path = sock_path_str
                    keep_socket = True
                return result
            if changes_turn:
                return uncertain_outcome()
            if attempt == 0:
                if not reused:
                    time.sleep(0.25)
                continue
            return None
        except (FileNotFoundError, ConnectionRefusedError, PermissionError, OSError, ValueError):
            if reused and attempt == 0:
                continue
            if not sent_request:
                if attempt == 0 and sock_path.exists():
                    time.sleep(0.25)
                    continue
                return None
            if changes_turn:
                return uncertain_outcome()
            return None
        finally:
            if not keep_socket:
                try:
                    sock.close()
                except OSError:
                    pass
    return None
