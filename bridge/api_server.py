#!/usr/bin/env python3
"""Optional authenticated HTTP and SSE adapter for Gemini Desktop Bridge."""

from __future__ import annotations

import argparse
import collections
import contextlib
import errno
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from journal_store import prefer_complete_markdown
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from journal_store import prefer_complete_markdown

SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "Gemini Desktop Bridge"
DEFAULT_SOCK = SUPPORT_DIR / "bridge.sock"
DEFAULT_KEY_FILE = SUPPORT_DIR / "api-key.json"
DEFAULT_SESSIONS_FILE = SUPPORT_DIR / "api-sessions.json"
DEFAULT_HOST = os.environ.get("GEMINI_API_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("GEMINI_API_PORT", "8787"))

MAX_QUEUE_DEPTH = int(os.environ.get("GEMINI_API_MAX_QUEUE", "4"))
RATE_LIMIT_PER_MIN = int(os.environ.get("GEMINI_API_RPM", "10"))
RATE_LIMIT_PER_HOUR = int(os.environ.get("GEMINI_API_RPH", "60"))
REQUEST_TIMEOUT_S = float(os.environ.get("GEMINI_API_TIMEOUT", "600"))
SSE_HEARTBEAT_S = 10.0

KNOWN_MODELS = [
    {"id": "gemini-neon-task", "model": "Neon", "mode": "task"},
    {"id": "gemini-task", "model": "Neon", "mode": "task"},
    {"id": "gemini-hydrogen-task", "model": "Hydrogen", "mode": "task"},
    {"id": "gemini-neon-chat", "model": "Neon", "mode": "chat"},
    {"id": "gemini-hydrogen-chat", "model": "Hydrogen", "mode": "chat"},
    {"id": "gemini-chat", "model": "Neon", "mode": "chat"},
]


def load_or_create_keys(path: Path) -> dict[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(
            isinstance(data.get(name), str) and data[name].isascii() and data[name].strip()
            for name in ("api_key", "chat_only_key")
        ) or data["api_key"] == data["chat_only_key"]:
            raise ValueError("Invalid API key file. Preserve the file and check both keys.")
        return data
    data = {
        "api_key": "gdb_" + secrets.token_urlsafe(32),
        "chat_only_key": "gdb_chat_" + secrets.token_urlsafe(24),
        "created_at": int(time.time()),
    }
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.chmod(path, 0o600)
    return data


class SessionStore:
    """Thread-safe map from client session key (e.g., OpenAI `user`) to Gemini conversation_id."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.data = {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str) -> str | None:
        with self.lock:
            return self.data.get(key)

    def set(self, key: str, conversation_id: str) -> None:
        with self.lock:
            if self.data.get(key) == conversation_id:
                return
            self.data[key] = conversation_id
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", encoding="utf-8", delete=False) as output:
                    tmp = Path(output.name)
                    json.dump(self.data, output, indent=2, ensure_ascii=False)
                tmp.replace(self.path)
            except OSError:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                print("Gemini API session map could not be persisted.", file=sys.stderr)


class RateLimiter:
    """Sliding-window rate limiter (per-minute and per-hour, isolated per scope bucket)."""

    def __init__(self, rpm: int, rph: int):
        self.rpm = rpm
        self.rph = rph
        self.lock = threading.Lock()
        self.buckets: dict[str, collections.deque[float]] = {}

    def check_and_record(self, bucket: str = "default") -> tuple[bool, int]:
        now = time.time()
        with self.lock:
            timestamps = self.buckets.setdefault(bucket, collections.deque())
            hour_ago = now - 3600.0
            while timestamps and timestamps[0] < hour_ago:
                timestamps.popleft()
            if len(timestamps) >= self.rph:
                retry = max(1, int(3600.0 - (now - timestamps[0])) + 1)
                return False, retry
            min_ago = now - 60.0
            recent = [t for t in timestamps if t >= min_ago]
            if len(recent) >= self.rpm:
                retry = max(1, int(60.0 - (now - recent[0])) + 1)
                return False, retry
            timestamps.append(now)
            return True, 0


def bridge_call(sock_path: Path, payload: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    end = time.monotonic() + timeout
    connection.settimeout(timeout)
    sent = False

    def failure(status, detail):
        if sent and payload.get("action") == "submit":
            return {"status": "submission_unknown", "may_have_submitted": True, "detail": detail}
        return {"status": status, "detail": detail}

    try:
        connection.connect(str(sock_path))
        connection.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        sent = True
        raw = bytearray()
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("Bridge response deadline exceeded")
            connection.settimeout(remaining)
            chunk = connection.recv(65536)
            if not chunk:
                if not raw:
                    return failure("empty_response", "Bridge daemon closed connection without data.")
                return failure("bridge_bad_json", "Incomplete Bridge response.")
            part, newline, _ = chunk.partition(b"\n")
            raw.extend(part)
            if len(raw) > 32 * 1024 * 1024:
                return failure("bridge_bad_json", "Bridge response too large.")
            if newline:
                break
        result = json.loads(raw.decode("utf-8"))
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            return failure("bridge_bad_json", "Invalid Bridge response.")
        return result
    except (socket.timeout, TimeoutError) as exc:
        return failure("helper_timeout", str(exc))
    except OSError as exc:
        return failure("bridge_unreachable", str(exc))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return failure("bridge_bad_json", str(exc))
    finally:
        connection.close()


def parse_model_and_mode(requested_model: str | None, explicit_mode: str | None) -> tuple[str | None, str]:
    raw = (requested_model or "gemini-neon-task").strip()
    lower = raw.lower()
    mode = (explicit_mode or "").strip().lower()
    if mode not in ("chat", "task"):
        if lower.endswith("-chat") or lower == "chat":
            mode = "chat"
        else:
            mode = "task"
    for item in KNOWN_MODELS:
        if item["id"] == lower:
            return item["model"], explicit_mode.lower() if explicit_mode in ("chat", "task") else item["mode"]
    cleaned = raw
    for prefix in ("gemini-",):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix):]
    for suffix in ("-chat", "-task"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[:-len(suffix)]
    if cleaned.lower() in ("", "chat", "task", "default"):
        return "Neon", mode
    return cleaned.capitalize(), mode


def extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                parts.append(str(part.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def build_prompt_from_messages(messages: list[dict[str, Any]], reusing_conversation: bool) -> str:
    if not messages:
        return ""
    if reusing_conversation:
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return extract_text_content(msg.get("content")).strip()
        return extract_text_content(messages[-1].get("content")).strip()
    system_parts: list[str] = []
    turns: list[tuple[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        text = extract_text_content(msg.get("content")).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            system_parts.append(text)
        else:
            turns.append((role, text))
    blocks: list[str] = []
    if system_parts:
        blocks.append("[System Instructions]\n" + "\n\n".join(system_parts))
    if len(turns) == 1 and turns[0][0] == "user":
        blocks.append(turns[0][1])
    elif turns:
        for role, text in turns:
            label = "User" if role == "user" else "Assistant"
            blocks.append(f"[{label}]\n{text}")
    return "\n\n".join(blocks).strip()


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3) if text else 0


class ApiState:
    def __init__(self, sock_path: Path, keys: dict[str, str], sessions: SessionStore, limiter: RateLimiter):
        self.sock_path = sock_path
        self.api_key = keys["api_key"]
        self.chat_only_key = keys["chat_only_key"]
        self.sessions = sessions
        self.limiter = limiter
        self.submit_lock = threading.Lock()
        self.queue_lock = threading.Lock()
        self.in_flight = 0
        self.active_turns: set[tuple[str, str]] = set()

    @contextlib.contextmanager
    def reserve_turn(self, user_key: str, conversation_id: str):
        keys = set()
        if user_key:
            keys.add(("user", user_key))
        if conversation_id:
            keys.add(("conversation", conversation_id.removeprefix("sidebar.conversation.").removeprefix("c_")))
        with self.queue_lock:
            available = self.active_turns.isdisjoint(keys)
            if available:
                self.active_turns.update(keys)
        try:
            yield available
        finally:
            if available:
                with self.queue_lock:
                    self.active_turns.difference_update(keys)

    def authenticate(self, token: str | None) -> str | None:
        if not token or not token.isascii():
            return None
        if hmac.compare_digest(token, self.api_key):
            return "full"
        if hmac.compare_digest(token, self.chat_only_key):
            return "chat_only"
        return None


class GeminiApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: ApiState

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[{ts}] {self.client_address[0]} {fmt % args}\n")
        sys.stderr.flush()

    def _send_json(self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self, status: int, message: str, err_type: str = "invalid_request_error",
                    code: str | None = None, extra_headers: dict[str, str] | None = None) -> None:
        self._send_json(
            status,
            {"error": {"message": message, "type": err_type, "code": code}},
            extra_headers=extra_headers,
        )

    def _extract_token(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        xkey = self.headers.get("X-API-Key")
        if xkey:
            return xkey.strip()
        return None

    def _require_auth(self) -> str | None:
        scope = self.state.authenticate(self._extract_token())
        if scope is None:
            self._send_error(HTTPStatus.UNAUTHORIZED, "Invalid or missing API key.", "authentication_error", "invalid_api_key")
            return None
        return scope

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "service": "gemini-desktop-api"})
            return
        if path == "/ready":
            if self._require_auth() is None:
                return
            probe = bridge_call(self.state.sock_path, {"action": "health", "deadline": time.time() + 3}, timeout=4)
            ready = probe.get("status") == "ready" and probe.get("app_pid") is not None
            self._send_json(HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE, {
                "ready": ready, "status": probe.get("status"), "allow": probe.get("allow"),
            })
            return
        if path == "/v1/models":
            scope = self._require_auth()
            if scope is None:
                return
            now = int(time.time())
            models = [
                {
                    "id": item["id"],
                    "object": "model",
                    "created": now,
                    "owned_by": "gemini-desktop-bridge",
                }
                for item in KNOWN_MODELS
                if scope == "full" or item["mode"] == "chat"
            ]
            self._send_json(HTTPStatus.OK, {"object": "list", "data": models})
            return
        if path == "/v1/sessions" or path.startswith("/v1/sessions/"):
            scope = self._require_auth()
            if scope is None:
                return
            if scope != "full":
                self._send_error(HTTPStatus.FORBIDDEN, "Session inspection requires a full-scope API key.", "permission_error", "insufficient_scope")
                return
            target = path[len("/v1/sessions/"):].strip("/") if path.startswith("/v1/sessions/") else ""
            if target and not re.fullmatch(r"gemini-[a-f0-9]{24}", target):
                self._send_error(HTTPStatus.BAD_REQUEST, f"Invalid session binding ID: {target}", "invalid_request_error", "invalid_session_id")
                return
            try:
                bridge_dir = str(Path(__file__).resolve().parent)
                if bridge_dir not in sys.path:
                    sys.path.insert(0, bridge_dir)
                import server as bridge_server
                with bridge_server.read_journal() as db:
                    if db is None:
                        self._send_json(HTTPStatus.OK, {"object": "list", "data": []})
                        return
                    convs = {}
                    latest_by_binding = {}
                    if target:
                        row = db.execute("SELECT id, item FROM conversation WHERE id=?", (target,)).fetchone()
                        if row:
                            convs[row[0]] = json.loads(row[1])
                        trow = db.execute(
                            "SELECT id, active, item FROM task WHERE json_extract(item, '$.binding_id')=? ORDER BY rowid DESC LIMIT 1",
                            (target,),
                        ).fetchone()
                        if trow:
                            item = json.loads(trow[2])
                            latest_by_binding[target] = {
                                "task_id": item.get("task_id") or trow[0],
                                "active": bool(trow[1]),
                                "status": item.get("status"),
                                "phase": item.get("phase"),
                                "code": item.get("code"),
                                "acp_delivered": bool(item.get("acp_delivered")),
                                "acp_track_detached": bool(item.get("acp_track_detached")),
                                "updated_at": item.get("updated_at") or item.get("submitted_at"),
                            }
                    else:
                        for cid, raw in db.execute("SELECT id, item FROM conversation"):
                            convs[cid] = json.loads(raw)
                        for tid, active, raw in db.execute("SELECT id, active, item FROM task ORDER BY rowid DESC LIMIT 200"):
                            item = json.loads(raw)
                            bid = item.get("binding_id")
                            if bid and bid not in latest_by_binding:
                                latest_by_binding[bid] = {
                                    "task_id": item.get("task_id") or tid,
                                    "active": bool(active),
                                    "status": item.get("status"),
                                    "phase": item.get("phase"),
                                    "code": item.get("code"),
                                    "acp_delivered": bool(item.get("acp_delivered")),
                                    "acp_track_detached": bool(item.get("acp_track_detached")),
                                    "updated_at": item.get("updated_at") or item.get("submitted_at"),
                                }
                def summarize(bid):
                    c = convs.get(bid) or {}
                    msgs = c.get("messages") or []
                    cursor = c.get("sync_cursor") or []
                    return {
                        "binding_id": bid,
                        "conversation_id": c.get("conversation_id"),
                        "title": c.get("title"),
                        "message_count": len(msgs),
                        "sync_cursor_count": len(cursor),
                        "unsynced_count": max(0, len(msgs) - len(cursor)),
                        "last_role": msgs[-1]["role"] if msgs else None,
                        "updated_at": c.get("updated_at"),
                        "latest_task": latest_by_binding.get(bid),
                    }
                if target:
                    if target not in convs and target not in latest_by_binding:
                        self._send_error(HTTPStatus.NOT_FOUND, f"Unknown session: {target}")
                        return
                    self._send_json(HTTPStatus.OK, summarize(target))
                    return
                all_ids = list(dict.fromkeys(list(latest_by_binding.keys()) + list(convs.keys())))
                self._send_json(HTTPStatus.OK, {"object": "list", "data": [summarize(bid) for bid in all_ids[:50]]})
            except Exception as exc:  # noqa: BLE001
                self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
            return
        self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")

    def do_POST(self) -> None:
        previous_close = self.close_connection
        self.close_connection = True
        path = self.path.split("?", 1)[0]
        if path != "/v1/chat/completions":
            self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
            return
        scope = self._require_auth()
        if scope is None:
            return
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            self._send_error(HTTPStatus.BAD_REQUEST, "A single Content-Length header is required.")
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_error(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header.")
            return
        if length <= 0 or length > 4 * 1024 * 1024:
            self._send_error(HTTPStatus.BAD_REQUEST, "Request body missing or exceeds 4MB limit.")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self._send_error(HTTPStatus.BAD_REQUEST, "Incomplete request body.")
                return
            self.close_connection = previous_close
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, f"Invalid JSON body: {exc}")
            return
        if not isinstance(body, dict):
            self._send_error(HTTPStatus.BAD_REQUEST, "JSON body must be an object.")
            return

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages or not all(isinstance(message, dict) for message in messages):
            self._send_error(HTTPStatus.BAD_REQUEST, "`messages` must be a non-empty list of objects.")
            return

        requested_model = str(body.get("model") or ("gemini-neon-chat" if scope == "chat_only" else "gemini-neon-task"))
        explicit_mode = body.get("mode")
        if explicit_mode is not None and (not isinstance(explicit_mode, str) or explicit_mode not in ("chat", "task")):
            self._send_error(HTTPStatus.BAD_REQUEST, "`mode` must be chat or task.")
            return
        gemini_model, mode = parse_model_and_mode(requested_model, explicit_mode)
        if mode == "task" and scope != "full":
            self._send_error(
                HTTPStatus.FORBIDDEN,
                "This API key is restricted to chat mode and cannot invoke task mode.",
                "permission_error",
                "task_mode_forbidden",
            )
            return

        allowed = True
        retry_after = 0
        with self.state.queue_lock:
            full = self.state.in_flight >= MAX_QUEUE_DEPTH
            if not full:
                allowed, retry_after = self.state.limiter.check_and_record(scope)
                if allowed:
                    self.state.in_flight += 1
        if full:
            self._send_error(HTTPStatus.TOO_MANY_REQUESTS, "Bridge busy. Retry shortly.",
                             "rate_limit_error", "queue_full", extra_headers={"Retry-After": "5"})
            return
        if not allowed:
            self._send_error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Rate limit exceeded. Try again later.",
                "rate_limit_error",
                "rate_limit_exceeded",
                extra_headers={"Retry-After": str(retry_after)},
            )
            return

        try:
            self._handle_completion(body, messages, requested_model, gemini_model, mode)
        finally:
            with self.state.queue_lock:
                self.state.in_flight = max(0, self.state.in_flight - 1)

    def _handle_completion(
        self,
        body: dict[str, Any],
        messages: list[dict[str, Any]],
        requested_model: str,
        gemini_model: str | None,
        mode: str,
    ) -> None:
        stream = bool(body.get("stream"))
        effort = body.get("effort")
        user_key = str(body.get("user") or "").strip()
        header_cid = (self.headers.get("X-Gemini-Conversation-Id") or "").strip()
        body_cid = str(body.get("conversation_id") or "").strip()

        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
        created = int(time.time())
        marker = f"[Gemini Bridge {uuid.uuid4().hex[:20]}]"
        deadline = time.time() + REQUEST_TIMEOUT_S

        with contextlib.ExitStack() as reservations:
            self.reservations = reservations
            if not reservations.enter_context(self.state.reserve_turn(user_key, "")):
                self._send_error(HTTPStatus.CONFLICT, "A turn is already running for this user.", code="turn_pending")
                return
            conversation_id = header_cid or body_cid or (self.state.sessions.get(user_key) if user_key else None)
            if conversation_id and not re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", conversation_id):
                self._send_error(HTTPStatus.BAD_REQUEST, "Invalid Gemini conversation ID.")
                return
            if conversation_id and not reservations.enter_context(self.state.reserve_turn("", conversation_id)):
                self._send_error(HTTPStatus.CONFLICT, "A turn is already running in this conversation.", code="turn_pending")
                return
            prompt = build_prompt_from_messages(messages, reusing_conversation=bool(conversation_id))
            if not prompt:
                self._send_error(HTTPStatus.BAD_REQUEST, "No non-empty text content found in messages.")
                return
            submit_req: dict[str, Any] = {
                "action": "submit",
                "message": prompt,
                "marker": marker,
                "mode": mode,
            }
            if conversation_id:
                submit_req["conversationID"] = conversation_id
            else:
                submit_req["captureConversation"] = True
            if gemini_model:
                submit_req["model"] = gemini_model
            if effort:
                submit_req["effort"] = effort

            with self.state.submit_lock:
                remaining = deadline - time.time()
                if remaining <= 0:
                    self._send_error(HTTPStatus.GATEWAY_TIMEOUT, "The request expired while waiting for the Gemini window.")
                    return
                submit_req["deadline"] = min(deadline, time.time() + 178.0)
                sub = bridge_call(self.state.sock_path, submit_req, timeout=min(180.0, remaining))
            if sub.get("may_have_submitted") is True and sub.get("status") not in {"running", "completed"}:
                sub = {**sub, "status": "submission_unknown"}
            if sub.get("status") not in {"running", "completed", "submission_unknown", "attention_required", "result_unavailable"}:
                status_code = HTTPStatus.TOO_MANY_REQUESTS if sub.get("status") == "busy" else HTTPStatus.BAD_GATEWAY
                self._send_error(
                    status_code,
                    sub.get("detail") or f"Bridge submit failed: {sub.get('status')}",
                    "server_error",
                    str(sub.get("status") or "submit_failed"),
                )
                return

            active_cid = sub.get("new_conversation_id") or sub.get("conversation_id") or conversation_id
            if active_cid and not conversation_id and not reservations.enter_context(self.state.reserve_turn("", active_cid)):
                self._send_error(HTTPStatus.CONFLICT, "The new conversation is already in use.", code="turn_pending")
                return
            if user_key and active_cid:
                self.state.sessions.set(user_key, active_cid)

            respond = self._stream_response if stream else self._non_stream_response
            respond(completion_id, created, requested_model, prompt, marker, active_cid, deadline,
                    mode=mode, submission=sub, user_key=user_key)

    def _poll_until_done(
        self,
        prompt: str,
        marker: str,
        cid: str | None,
        deadline: float,
        on_delta=None,
        on_heartbeat=None,
        *,
        mode: str = "task",
        submission: dict[str, Any] | None = None,
        user_key: str = "",
        on_conversation_id=None,
    ) -> tuple[str, str, str | None]:
        submission = submission or {}
        if submission.get("status") == "completed":
            text = prefer_complete_markdown(submission.get("reply_markdown"), submission.get("reply") or "")
            if on_delta is not None and text:
                on_delta(text)
            return "completed", text, cid
        anchor = {
            destination: submission[source]
            for source, destination in (
                ("prior_matches", "priorMatches"), ("previous_prompt_id", "previousPromptID"),
                ("previous_prompt_text", "previousPromptText"), ("previous_reply_hash", "previousReplyHash"),
            )
            if submission.get(source) is not None
        }
        emitted = ""
        last_beat = time.time()
        missing_since = None
        watch_registered_cid: str | None = None
        watch_version = 0
        use_watch = isinstance(self.state.sock_path, Path) and self.state.sock_path.exists()

        def ensure_watch_registered(target_cid: str | None) -> None:
            nonlocal watch_registered_cid, watch_version
            if not use_watch or not target_cid or watch_registered_cid == target_cid:
                return
            reg = bridge_call(
                self.state.sock_path,
                {
                    "action": "watch_register",
                    "conversationID": target_cid,
                    "watchPriority": 1,
                    "watchTTL": max(60.0, min(300.0, deadline - time.time() + 15.0)),
                    "mode": mode,
                    "marker": marker,
                    **anchor,
                    "message": prompt,
                    "deadline": min(deadline, time.time() + 5.0),
                },
                timeout=max(0.5, min(6.0, deadline - time.time())),
            )
            if reg.get("status") in {"ok", "ready"}:
                watch_registered_cid = target_cid
                if isinstance(reg.get("version"), int) and watch_version == 0:
                    watch_version = reg["version"]

        try:
            ensure_watch_registered(cid)
            while time.time() < deadline:
                poll_started = time.monotonic()
                res: dict[str, Any] | None = None
                if use_watch and cid and watch_registered_cid == cid and missing_since is None:
                    snap = bridge_call(
                        self.state.sock_path,
                        {
                            "action": "watch_snapshot",
                            "conversationID": cid,
                            "sinceVersion": watch_version,
                            "longPollMs": 2000,
                            "deadline": min(deadline, time.time() + 5.0),
                        },
                        timeout=max(0.5, min(6.0, deadline - time.time())),
                    )
                    if snap.get("status") in {"ready", "unchanged"}:
                        ver = int(snap.get("version") or 0)
                        if ver > watch_version:
                            watch_version = ver
                        payload = snap.get("payload")
                        if snap.get("status") == "ready" and isinstance(payload, dict) and payload.get("status"):
                            res = payload
                        elif on_heartbeat is not None and time.time() - last_beat >= SSE_HEARTBEAT_S:
                            on_heartbeat()
                            last_beat = time.time()
                        if res is None and snap.get("sidebar_status") in {"running", "generating"}:
                            continue
                if res is None:
                    res = bridge_call(
                        self.state.sock_path,
                        {
                            "action": "query",
                            "mode": mode,
                            "marker": marker,
                            **({"conversationID": cid} if cid else {"captureConversation": True}),
                            **anchor,
                            "message": prompt,
                            "longPollMs": 2000,
                            "deadline": min(deadline, time.time() + 20.0),
                        },
                        timeout=max(0.01, min(22.0, deadline - time.time())),
                    )
                status = str(res.get("status") or "")
                observed_id = res.get("new_conversation_id") or res.get("conversation_id")
                if not cid and observed_id:
                    if not self.reservations.enter_context(self.state.reserve_turn("", observed_id)):
                        return "turn_pending", "The recovered conversation is already in use.", None
                    cid = observed_id
                    if on_conversation_id is not None:
                        on_conversation_id(cid)
                    if user_key:
                        self.state.sessions.set(user_key, cid)
                    ensure_watch_registered(cid)
                text = prefer_complete_markdown(res.get("reply_markdown"), res.get("reply") or "")
                if text and len(text) > len(emitted) and text.startswith(emitted):
                    delta = text[len(emitted):]
                    emitted = text
                    if on_delta is not None:
                        on_delta(delta)
                        last_beat = time.time()
                elif on_heartbeat is not None and time.time() - last_beat >= SSE_HEARTBEAT_S:
                    on_heartbeat()
                    last_beat = time.time()

                if status == "completed":
                    final_text = prefer_complete_markdown(res.get("reply_markdown"), res.get("reply") or "") or emitted
                    if final_text.startswith(emitted) and len(final_text) > len(emitted) and on_delta is not None:
                        on_delta(final_text[len(emitted):])
                        emitted = final_text
                    return "completed", final_text, res.get("conversation_id") or cid
                if status in ("conversation_not_found", "result_unavailable", "ui_deadline", "window_unavailable",
                              "bridge_unreachable", "app_unresponsive", "helper_timeout"):
                    if missing_since is None:
                        missing_since = poll_started
                    if time.monotonic() - missing_since >= 90:
                        return status, res.get("detail") or "Gemini did not expose the submitted turn.", cid
                elif status in ("running", "pending", "waiting_for_input", "sidebar_waiting", "submission_pending", "submission_unknown",
                                "stop_pending", "helper_busy", "app_starting", "daemon_restarting", "attention_required"):
                    missing_since = None
                else:
                    return status or "error", res.get("detail") or f"Bridge returned {status}", res.get("conversation_id") or cid
                interval = 2.0 if missing_since is not None else 0.4
                delay = min(deadline - time.time(), interval - (time.monotonic() - poll_started))
                if delay > 0:
                    time.sleep(delay)
            return "timed_out", "Gemini task timed out before completion.", cid
        finally:
            if watch_registered_cid:
                bridge_call(
                    self.state.sock_path,
                    {
                        "action": "watch_unregister",
                        "conversationID": watch_registered_cid,
                        "deadline": time.time() + 3.0,
                    },
                    timeout=3.0,
                )

    def _non_stream_response(
        self,
        completion_id: str,
        created: int,
        requested_model: str,
        prompt: str,
        marker: str,
        cid: str | None,
        deadline: float,
        *,
        mode: str = "task",
        submission: dict[str, Any] | None = None,
        user_key: str = "",
    ) -> None:
        status, text, final_cid = self._poll_until_done(prompt, marker, cid, deadline, mode=mode,
                                                       submission=submission, user_key=user_key)
        if status != "completed":
            self._send_error(HTTPStatus.BAD_GATEWAY, text, "server_error", status)
            return
        ptok = estimate_tokens(prompt)
        ctok = estimate_tokens(text)
        extra = {"X-Gemini-Conversation-Id": final_cid} if final_cid else None
        self._send_json(
            HTTPStatus.OK,
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": requested_model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": ptok,
                    "completion_tokens": ctok,
                    "total_tokens": ptok + ctok,
                },
            },
            extra_headers=extra,
        )

    def _stream_response(
        self,
        completion_id: str,
        created: int,
        requested_model: str,
        prompt: str,
        marker: str,
        cid: str | None,
        deadline: float,
        *,
        mode: str = "task",
        submission: dict[str, Any] | None = None,
        user_key: str = "",
    ) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        if cid:
            self.send_header("X-Gemini-Conversation-Id", cid)
        self.end_headers()
        self.close_connection = True

        def send_chunk(delta: dict[str, Any], finish_reason: str | None = None) -> None:
            payload = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": requested_model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
            self.wfile.write(("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        def send_heartbeat() -> None:
            self.wfile.write(b": keep-alive\n\n")
            self.wfile.flush()

        pending = not submission or submission.get("status") != "completed"
        active_cid = cid

        def track_cid(new_cid: str) -> None:
            nonlocal active_cid
            active_cid = new_cid

        try:
            send_chunk({"role": "assistant", "content": ""})
            status, text, _ = self._poll_until_done(
                prompt,
                marker,
                cid,
                deadline,
                on_delta=lambda d: send_chunk({"content": d}),
                on_heartbeat=send_heartbeat,
                mode=mode,
                submission=submission,
                user_key=user_key,
                on_conversation_id=track_cid,
            )
            pending = False
            if status != "completed":
                send_chunk({"content": f"\n[Bridge error: {status}: {text}]"}, finish_reason="stop")
            else:
                send_chunk({}, finish_reason="stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            if pending and active_cid:
                bridge_call(self.state.sock_path, {
                    "action": "stop", "conversationID": active_cid, "marker": marker, "deadline": time.time() + 5,
                }, timeout=5.0)


def _bind_http_server(
    host: str,
    port: int,
    handler_cls: type[BaseHTTPRequestHandler],
    stop_event: threading.Event,
    *,
    server_cls=ThreadingHTTPServer,
    initial_delay: float = 1.0,
    max_delay: float = 15.0,
) -> ThreadingHTTPServer | None:
    """Bind ThreadingHTTPServer, waiting with exponential backoff when a specific IP is not yet assigned (Errno 49)."""
    server_cls.allow_reuse_address = True
    delay = max(0.05, float(initial_delay))
    warned = False
    while not stop_event.is_set():
        try:
            srv = server_cls((host, port), handler_cls)
            if warned:
                print(f"gemini-api-server bound to {host}:{port} after waiting for interface", flush=True)
            return srv
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL:
                raise
            if not warned:
                print(
                    f"gemini-api-server waiting for address {host}:{port} ({exc}); retrying with backoff",
                    file=sys.stderr,
                    flush=True,
                )
                warned = True
            stop_event.wait(delay)
            delay = min(float(max_delay), delay * 2.0)
    return None


def run_server(host: str, port: int, sock_path: Path, key_file: Path, sessions_file: Path) -> None:
    keys = load_or_create_keys(key_file)
    state = ApiState(
        sock_path=sock_path,
        keys=keys,
        sessions=SessionStore(sessions_file),
        limiter=RateLimiter(RATE_LIMIT_PER_MIN, RATE_LIMIT_PER_HOUR),
    )

    class BoundHandler(GeminiApiHandler):
        pass

    BoundHandler.state = state
    stop_event = threading.Event()
    server_box: list[ThreadingHTTPServer] = []

    def _shutdown(signum, _frame):
        stop_event.set()
        if server_box:
            threading.Thread(target=server_box[0].shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    server = _bind_http_server(host, port, BoundHandler, stop_event)
    if server is None:
        return
    server_box.append(server)

    print(
        f"gemini-api-server listening on http://{host}:{port} "
        f"(bridge={sock_path}, key_file={key_file}, rpm={RATE_LIMIT_PER_MIN}, rph={RATE_LIMIT_PER_HOUR})",
        flush=True,
    )
    server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenAI-compatible API server for Gemini Desktop Bridge.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--socket", type=Path, default=DEFAULT_SOCK)
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--sessions-file", type=Path, default=DEFAULT_SESSIONS_FILE)
    args = parser.parse_args()
    run_server(args.host, args.port, args.socket, args.key_file, args.sessions_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
