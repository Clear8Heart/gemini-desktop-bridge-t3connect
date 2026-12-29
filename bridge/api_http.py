"""Zero-dependency Python 3.9 loopback HTTP server for API Bridge 0.3.

Exposes make_server(port, service, authenticate) -> ThreadingHTTPServer bound
exclusively to 127.0.0.1. Delegates wire-format normalization and rendering to
bridge.api_formats and turn lifecycle operations to the injected service.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import queue
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit

if __package__:
    from . import api_formats
else:
    import api_formats

DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_POLL_INTERVAL = 0.2
DEFAULT_WAIT_TIMEOUT = 300.0
DEFAULT_KEEPALIVE_INTERVAL = 15.0

_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
_HOST_RE = re.compile(r"^(?P<host>\[::1\]|[A-Za-z0-9.-]+)(?::(?P<port>\d+))?$")

_STANDARD_PATHS = frozenset({
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
})
_FILE_RE = re.compile(r"/v1/files/([^/]+)")
_TURN_RE = re.compile(r"^/v1/turns/([^/]+)$")
_TURN_EVENTS_RE = re.compile(r"^/v1/turns/([^/]+)/events$")
_TURN_ACTION_RE = re.compile(r"^/v1/turns/([^/]+)/(cancel|input|steer)$")

_ACTIVE_STATUSES = frozenset({"queued", "running", "verifying_delivery"})
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _validate_host(host_header: str | None) -> bool:
    if not host_header:
        return False
    match = _HOST_RE.fullmatch(host_header.strip())
    if not match:
        return False
    host = match.group("host").lower()
    if host not in _ALLOWED_HOSTS:
        return False
    port_str = match.group("port")
    if port_str is not None:
        port = int(port_str)
        if port < 1 or port > 65535:
            return False
    return True


def _default_code(status: int) -> str:
    return {
        400: "invalid_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        413: "payload_too_large",
        429: "rate_limited",
        502: "bad_gateway",
        503: "service_unavailable",
        504: "gateway_timeout",
    }.get(status, "internal_error")


def _default_message(status: int) -> str:
    return {
        400: "Invalid request.",
        401: "Authentication required.",
        403: "Forbidden.",
        404: "Resource not found.",
        405: "Method not allowed.",
        409: "Request conflict.",
        413: "Request body too large.",
        429: "Too many requests.",
        502: "Upstream execution failed.",
        503: "Service unavailable.",
        504: "Request timed out.",
    }.get(status, "Internal server error.")


def _map_exception(exc: Exception) -> tuple[int, str, str]:
    raw_status = getattr(exc, "http_status", None)
    raw_code = getattr(exc, "code", None)
    if raw_status is not None or raw_code is not None:
        try:
            status = int(raw_status) if raw_status is not None else 500
        except (TypeError, ValueError):
            status = 500
        if status < 400 or status > 599:
            status = 500
        code = str(raw_code).strip() if isinstance(raw_code, str) and raw_code.strip() else _default_code(status)
        msg = str(exc).strip() if status < 500 or raw_status is not None else ""
        return status, code, msg or _default_message(status)
    if isinstance(exc, KeyError):
        return 404, "not_found", "Resource not found."
    if isinstance(exc, ValueError):
        return 400, "invalid_request", str(exc).strip() or "Invalid request."
    return 500, "internal_error", "Internal server error."


def _error_payload(
    path: str,
    status: int,
    code: str,
    message: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if path == "/v1/messages":
        err: dict[str, Any] = {"type": code, "code": code, "message": message}
        if extra:
            err.update(extra)
        return {"type": "error", "error": err}
    err_type = "invalid_request_error" if status < 500 else "server_error"
    err = {"message": message, "type": err_type, "code": code}
    if extra:
        err.update(extra)
    return {"error": err}


def _sse_frame(data: Any, *, event: str | None = None, event_id: str | int | None = None) -> bytes:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event is not None:
        lines.append(f"event: {event}")
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    lines.append(f"data: {payload}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _turn_failure_info(turn: dict[str, Any]) -> tuple[int, str, str, dict[str, Any]]:
    status = str(turn.get("status") or "failed")
    turn_id = str(turn.get("turn_id") or "")
    extra: dict[str, Any] = {}
    if turn_id:
        extra["turn_id"] = turn_id
    if status == "needs_input":
        question = turn.get("question")
        code = str(turn.get("code") or "needs_input")
        if question is not None:
            extra["question"] = question
            msg = question if isinstance(question, str) and question.strip() else "Turn requires user input."
        else:
            msg = "Turn requires user input."
        return 409, code, msg, extra
    if status == "cancelled":
        code = str(turn.get("code") or "turn_cancelled")
        msg = str(turn.get("text") or "").strip() or "Turn was cancelled."
        return 409, code, msg, extra
    code = str(turn.get("code") or "turn_failed")
    msg = str(turn.get("text") or "").strip() or "Turn failed."
    raw_http = turn.get("http_status")
    http_status = 502
    if isinstance(raw_http, int) and 400 <= raw_http <= 599:
        http_status = raw_http
    return http_status, code, msg, extra


class BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        port: int,
        service: Any,
        authenticate: Callable[[str], str | None],
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
        keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
    ) -> None:
        self.service = service
        self.authenticate = authenticate
        self.max_body_bytes = int(max_body_bytes)
        self.poll_interval = float(poll_interval)
        self.wait_timeout = float(wait_timeout)
        self.keepalive_interval = float(keepalive_interval)
        super().__init__(("127.0.0.1", int(port)), _BridgeRequestHandler)


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: BridgeHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any], *, driver=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            if driver:
                self.send_header('X-Bridge-Driver', driver)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_error_json(
        self,
        path: str,
        status: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self._send_json(status, _error_payload(path, status, code, message, extra=extra))

    def _begin_sse(self, driver=None) -> bool:
        try:
            self.send_response(200)
            if driver:
                self.send_header('X-Bridge-Driver', driver)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _write_sse(self, frame: bytes) -> bool:
        try:
            self.wfile.write(frame)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _check_security(self, path: str) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not _validate_host(hosts[0]):
            self._send_error_json(path, 403, "invalid_host", "Invalid Host header.")
            return False
        if self.headers.get("Origin") is not None:
            self._send_error_json(path, 403, "origin_forbidden", "Browser Origin requests are rejected.")
            return False
        return True

    def _authenticate(self, path: str) -> str | None:
        token: str | None = None
        auth_header = self.headers.get("Authorization")
        if auth_header:
            parts = auth_header.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                token = parts[1].strip()
        if token is None and path == "/v1/messages":
            api_key = self.headers.get("x-api-key")
            if api_key and api_key.strip():
                token = api_key.strip()
        if not token:
            self._send_error_json(path, 401, "unauthorized", "Missing or invalid credentials.")
            return None
        try:
            client = self.server.authenticate(token)
        except Exception as exc:
            status, code, msg = _map_exception(exc)
            self._send_error_json(path, status, code, msg)
            return None
        if not isinstance(client, str) or not client.strip():
            self._send_error_json(path, 401, "unauthorized", "Invalid credentials.")
            return None
        return client.strip()

    def _read_json_body(self, path: str, *, allow_empty: bool = False) -> dict[str, Any] | None:
        if self.headers.get("Transfer-Encoding"):
            self._send_error_json(path, 400, "invalid_request", "Transfer-Encoding is not supported; send Content-Length.")
            return None
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            if allow_empty:
                return {}
            self._send_error_json(path, 400, "invalid_request", "Request body is required.")
            return None
        try:
            length = int(raw_len.strip())
        except ValueError:
            self._send_error_json(path, 400, "invalid_request", "Invalid Content-Length header.")
            return None
        if length < 0:
            self._send_error_json(path, 400, "invalid_request", "Invalid Content-Length header.")
            return None
        if length > self.server.max_body_bytes:
            self._send_error_json(path, 413, "payload_too_large", "Request body exceeds size limit.")
            return None
        if length == 0:
            if allow_empty:
                return {}
            self._send_error_json(path, 400, "invalid_request", "Request body cannot be empty.")
            return None
        raw = self.rfile.read(length)
        if len(raw) > self.server.max_body_bytes:
            self._send_error_json(path, 413, "payload_too_large", "Request body exceeds size limit.")
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(path, 400, "invalid_json", "Request body must be valid UTF-8 JSON.")
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(path, 400, "invalid_request", "Request body must be a JSON object.")
            return None
        return parsed

    def _idempotency_key(self) -> str | None:
        raw = self.headers.get("Idempotency-Key")
        if raw is None:
            return None
        stripped = raw.strip()
        return stripped or None

    def _poll_until_settled(
        self,
        client: str,
        initial_turn: dict[str, Any],
        *,
        on_keepalive: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        turn = initial_turn
        turn_id = str(turn.get("turn_id") or "")
        deadline = time.monotonic() + self.server.wait_timeout
        last_keepalive = time.monotonic()
        while str(turn.get("status") or "") in _ACTIVE_STATUSES:
            now = time.monotonic()
            if now >= deadline:
                return None, False
            if on_keepalive is not None and now - last_keepalive >= self.server.keepalive_interval:
                if not on_keepalive():
                    return None, True
                last_keepalive = now
            remaining = deadline - now
            time.sleep(min(self.server.poll_interval, max(0.0, remaining)))
            turn = self.server.service.get(client, turn_id)
        return turn, False

    def _stream_chat(self, client, turn, pending):
        # Headers commit to an executor only after the first upstream delta or AX takeover.
        tid = turn['turn_id']
        deadline = time.monotonic()+self.server.wait_timeout
        opened = False
        while True:
            finished = turn['status'] not in _ACTIVE_STATUSES
            while not pending.empty():
                delta = pending.get_nowait()
                if not opened:
                    if not self._begin_sse('web2api_gemini'):
                        return
                    opened = True
                    delta = dict(delta,role='assistant')
                if not self._write_sse(_sse_frame(dict(id=tid,object='chat.completion.chunk',created=int(time.time()),
                        model=turn['model'],choices=[dict(index=0,delta=delta,finish_reason=None)]))):
                    return
            if finished:
                break
            if time.monotonic()>=deadline:
                if opened:
                    return self._write_sse(api_formats.error_event(self.path,tid,'turn_timeout','Turn timeout'))
                return self._send_error_json(self.path,504,'turn_timeout','Turn timeout',extra={'turn_id':tid})
            time.sleep(self.server.poll_interval)
            turn = self.server.service.get(client,tid)
        path = '/v1/chat/completions'
        if turn['status']!='completed':
            status,code,msg,extra = _turn_failure_info(turn)
            if opened:
                return self._write_sse(api_formats.error_event(path,tid,code,msg))
            return self._send_error_json(path,status,code,msg,extra=extra)
        if not opened and not self._begin_sse(turn.get('driver')):
            return
        frames = api_formats.stream(path,tid,turn['model'],'' if opened else turn['text'])
        if not opened and turn.get('reasoning_content'):
            frames.insert(1,_sse_frame(dict(id=tid,object='chat.completion.chunk',created=int(time.time()),
                model=turn['model'],choices=[dict(index=0,delta={'reasoning_content':turn['reasoning_content']},finish_reason=None)])))
        for frame in frames[1:] if opened else frames:
            if not self._write_sse(frame):
                return

    def _handle_standard_post(self, path: str, client: str) -> None:
        body = self._read_json_body(path)
        if body is None:
            return
        web = getattr(self.server.service,'web',None) if path=='/v1/chat/completions' else None
        pending = None
        try:
            if web:
                from api_web import normalize_suffix
                body = normalize_suffix(body)
            web_task_driver = getattr(web, 'primary', None) if web else None
            is_web_task_driver = web_task_driver in {'web2api_gemini', 'ego_browser_gemini'}
            normalized = api_formats.normalize(path, body, web_task=is_web_task_driver)
            if (is_web_task_driver and not normalized['session_id'] and
                    all(p['type']=='text' for p in normalized['parts'])):
                normalized['web_chat'] = True
                if not normalized.get('effort') and web.effort:
                    normalized['effort'] = web.effort
                if body.get('stream') is True:
                    pending = queue.SimpleQueue()
        except Exception as exc:
            status, code, msg = _map_exception(exc)
            self._send_error_json(path, status, code, msg)
            return

        wants_stream = body.get("stream") is True
        try:
            options = {'notify':pending.put} if pending is not None else {}
            turn = self.server.service.submit(client, self._idempotency_key(), normalized, **options)
        except Exception as exc:
            status, code, msg = _map_exception(exc)
            return self._send_error_json(path,status,code,msg)
        if pending is not None:
            return self._stream_chat(client,turn,pending)
        turn_id = str(turn.get('turn_id') or '')
        fallback_model = str(turn.get('model') or normalized.get('model') or 'gemini-auto')
        if not wants_stream:
            try:
                settled, _disconnected = self._poll_until_settled(client, turn)
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            if settled is None:
                self._send_error_json(
                    path,
                    504,
                    "turn_timeout",
                    "Timed out waiting for turn completion.",
                    extra={"turn_id": turn_id} if turn_id else None,
                )
                return
            if settled.get("status") == "completed":
                model = str(settled.get("model") or fallback_model)
                text = str(settled.get("text") or "")
                try:
                    payload = api_formats.completion(path, turn_id, model, text)
                except Exception as exc:
                    status, code, msg = _map_exception(exc)
                    self._send_error_json(path, status, code, msg)
                    return
                if web and settled.get('reasoning_content'):
                    payload['choices'][0]['message']['reasoning_content'] = settled['reasoning_content']
                self._send_json(200, payload,driver=settled.get('driver'))
                return
            http_status, code, msg, extra = _turn_failure_info(settled)
            self._send_error_json(path, http_status, code, msg, extra=extra)
            return

        if not self._begin_sse('macos_gemini' if web else None):
            return
        try:
            settled, disconnected = self._poll_until_settled(
                client,
                turn,
                on_keepalive=lambda: self._write_sse(b": keepalive\n\n"),
            )
        except Exception as exc:
            _status, code, msg = _map_exception(exc)
            self._write_sse(api_formats.error_event(path, turn_id or "unknown", code, msg))
            return
        if disconnected:
            return
        if settled is None:
            self._write_sse(
                api_formats.error_event(
                    path,
                    turn_id or "unknown",
                    "turn_timeout",
                    "Timed out waiting for turn completion.",
                )
            )
            return
        if settled.get("status") == "completed":
            model = str(settled.get("model") or fallback_model)
            text = str(settled.get("text") or "")
            try:
                frames = api_formats.stream(path, turn_id, model, text)
            except Exception as exc:
                _status, code, msg = _map_exception(exc)
                self._write_sse(api_formats.error_event(path, turn_id or "unknown", code, msg))
                return
            for frame in frames:
                if not self._write_sse(frame):
                    return
            return
        _http_status, code, msg, _extra = _turn_failure_info(settled)
        self._write_sse(api_formats.error_event(path, turn_id or "unknown", code, msg))

    def _handle_turn_events(self, path: str, query: str, client: str, turn_id: str) -> None:
        raw_after = self.headers.get("Last-Event-ID")
        if raw_after is None:
            qs = parse_qs(query)
            if "after" in qs and qs["after"]:
                raw_after = qs["after"][0]
        after = 0
        if raw_after is not None and str(raw_after).strip() != "":
            try:
                after = int(str(raw_after).strip())
            except ValueError:
                self._send_error_json(path, 400, "invalid_request", "Last-Event-ID must be a non-negative integer.")
                return
            if after < 0:
                self._send_error_json(path, 400, "invalid_request", "Last-Event-ID must be a non-negative integer.")
                return

        try:
            turn = self.server.service.get(client, turn_id)
            events = self.server.service.events(client, turn_id, after)
        except Exception as exc:
            status, code, msg = _map_exception(exc)
            self._send_error_json(path, status, code, msg)
            return

        if not self._begin_sse():
            return

        deadline = time.monotonic() + self.server.wait_timeout
        last_keepalive = time.monotonic()
        cursor = after

        while True:
            for ev in events:
                seq = ev.get("seq")
                if isinstance(seq, int) and seq > cursor:
                    cursor = seq
                ev_type = ev.get("type") or f"turn.{ev.get('status') or 'event'}"
                if not self._write_sse(_sse_frame(ev, event=str(ev_type), event_id=seq)):
                    return

            if str(turn.get("status") or "") in _TERMINAL_STATUSES:
                return

            now = time.monotonic()
            if now >= deadline:
                self._write_sse(
                    api_formats.error_event(
                        "/v1/turns",
                        turn_id,
                        "turn_timeout",
                        "Timed out waiting for turn events.",
                    )
                )
                return

            if now - last_keepalive >= self.server.keepalive_interval:
                if not self._write_sse(b": keepalive\n\n"):
                    return
                last_keepalive = now

            time.sleep(min(self.server.poll_interval, max(0.0, deadline - now)))
            try:
                turn = self.server.service.get(client, turn_id)
                events = self.server.service.events(client, turn_id, cursor)
            except Exception as exc:
                _status, code, msg = _map_exception(exc)
                self._write_sse(api_formats.error_event("/v1/turns", turn_id, code, msg))
                return

    def _handle_files(self, path: str, method: str, client: str, file_id: str | None) -> None:
        if method != ('GET' if file_id else 'POST'):
            self._send_error_json(path, 405, 'method_not_allowed', 'Method not allowed.')
            return
        files = getattr(self.server.service, 'files', None)
        if files is None:
            self._send_error_json(path, 503, 'files_unavailable', 'File storage is unavailable.')
            return
        try:
            if file_id is None:
                body = self._read_json_body(path)
                if body is not None:
                    self._send_json(201, files.upload(client, body))
                return
            meta, data = files.download(client, file_id)
        except Exception as exc:
            self._send_error_json(path, *_map_exception(exc))
            return
        try:
            self.send_response(200)
            self.send_header('Content-Type', meta['mime_type'])
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(meta['filename'], safe=''))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def _dispatch(self, method: str) -> None:
        parts = urlsplit(self.path)
        path = parts.path
        query = parts.query

        if not self._check_security(path):
            return

        web = getattr(self.server.service,'web',None)
        if path == "/health":
            if method != "GET":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            self._send_json(200, {"status": "ok", "service":"gemini-bridge", "version":"0.3.0",
                                  **(web.health() if web else {})})
            return

        client = self._authenticate(path)
        if client is None:
            return

        if path == "/ready":
            if method != "GET":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            try:
                result = self.server.service.ready()
                if web:
                    result = web.ready(result)
                    if self.server.service.draining:
                        result.update(ready=False,active_driver=None,fallback_active=False)
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            http_status = 503 if isinstance(result, dict) and result.get("ready") is False else 200
            self._send_json(http_status, result)
            return

        if path == "/v1/models":
            if method != "GET":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            try:
                remote = web.models() if web else []
                native = self.server.service.models(client) if not web or web.primary=='macos_gemini' or web.fallback else []
                models = remote + [row for row in native if row['id'] not in {m['id'] for m in remote}]
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            self._send_json(200, {"object": "list", "data": models},
                            driver=('web2api_gemini' if remote else 'macos_gemini') if web and models else None)
            return

        match = _FILE_RE.fullmatch(path)
        if path == '/v1/files' or match:
            self._handle_files(path, method, client, unquote(match.group(1)) if match else None)
            return

        job = re.fullmatch(r'/v1/superagent(?:/(job_[0-9a-f]{32})(?:/(events|cancel))?)?',path)
        if job:
            jobs = getattr(self.server.service, 'jobs', None)
            if jobs is None:
                return self._send_error_json(path,503,'jobs_unavailable','Job scheduler unavailable.')
            jid, operation = job.groups()
            try:
                if not jid and method=='POST':
                    body = self._read_json_body(path)
                    if body is None:
                        return
                    if getattr(self.server.service,'draining',False):
                        return self._send_error_json(path,503,'draining','This entry is draining.')
                    return self._send_json(202,jobs.submit(client,self._idempotency_key(),body))
                if jid and not operation and method=='GET':
                    return self._send_json(200,jobs.get(client,jid))
                if operation=='events' and method=='GET':
                    after = int(parse_qs(query).get('after',['0'])[0])
                    if after<0:
                        raise ValueError('Invalid cursor')
                    return self._send_json(200,{'events':jobs.events(client,jid,after)})
                if operation=='cancel' and method=='POST':
                    if self._read_json_body(path,allow_empty=True) is not None:
                        self._send_json(200,jobs.cancel(client,jid))
                    return
                self._send_error_json(path,405,'method_not_allowed','Method not allowed.')
            except Exception as exc:
                self._send_error_json(path,*_map_exception(exc))
            return
        if path in _STANDARD_PATHS:
            if method != "POST":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            self._handle_standard_post(path, client)
            return

        if path == "/v1/turns":
            if method != "POST":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            body = self._read_json_body(path)
            if body is None:
                return
            try:
                normalized = api_formats.normalize("/v1/turns", body)
                turn = self.server.service.submit(client, self._idempotency_key(), normalized)
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            self._send_json(202, turn)
            return

        match = _TURN_EVENTS_RE.match(path)
        if match:
            if method != "GET":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            self._handle_turn_events(path, query, client, unquote(match.group(1)))
            return

        match = _TURN_ACTION_RE.match(path)
        if match:
            if method != "POST":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            turn_id = unquote(match.group(1))
            action = match.group(2)
            body = self._read_json_body(path, allow_empty=(action == "cancel"))
            if body is None:
                return
            try:
                result = self.server.service.control(client, turn_id, action, body)
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            self._send_json(200, result)
            return

        match = _TURN_RE.match(path)
        if match:
            if method != "GET":
                self._send_error_json(path, 405, "method_not_allowed", "Method not allowed.")
                return
            turn_id = unquote(match.group(1))
            try:
                turn = self.server.service.get(client, turn_id)
            except Exception as exc:
                status, code, msg = _map_exception(exc)
                self._send_error_json(path, status, code, msg)
                return
            self._send_json(200, turn)
            return

        self._send_error_json(path, 404, "not_found", "Endpoint not found.")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")


def make_server(
    port: int,
    service: Any,
    authenticate: Callable[[str], str | None],
    *,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
    keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
) -> BridgeHTTPServer:
    """Create a loopback-only ThreadingHTTPServer for API Bridge 0.3."""
    return BridgeHTTPServer(
        port,
        service,
        authenticate,
        max_body_bytes=max_body_bytes,
        poll_interval=poll_interval,
        wait_timeout=wait_timeout,
        keepalive_interval=keepalive_interval,
    )
