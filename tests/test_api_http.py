"""Unit tests for bridge.api_http using an in-memory fake service on a loopback port."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import unittest
from typing import Any

from bridge.api_http import make_server


class ApiError(Exception):
    def __init__(self, message: str, *, http_status: int, code: str) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code


class FakeService:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.ready_payload: dict[str, Any] = {"ready": True, "reasons": []}
        self.ready_calls = 0
        self.models_by_client: dict[str, list[dict[str, Any]]] = {
            "alice": [{"id": "gemini-neon", "object": "model"}],
            "bob": [{"id": "gemini-carbon", "object": "model"}],
        }
        self.turns: dict[str, dict[str, Any]] = {}
        self.owners: dict[str, str] = {}
        self.turn_events: dict[str, list[dict[str, Any]]] = {}
        self.submitted: list[tuple[str, str | None, dict[str, Any]]] = []
        self.control_calls: list[tuple[str, str, str, dict[str, Any]]] = []
        self.submit_hook: Any = None
        self.get_hook: Any = None
        self._seq = 0

    def ready(self) -> dict[str, Any]:
        with self.lock:
            self.ready_calls += 1
            return dict(self.ready_payload)

    def models(self, client: str) -> list[dict[str, Any]]:
        return list(self.models_by_client.get(client, []))

    def submit(self, client: str, key: str | None, normalized: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.submitted.append((client, key, normalized))
            if self.submit_hook is not None:
                return self.submit_hook(client, key, normalized)
            self._seq += 1
            tid = f"turn_{self._seq}"
            turn = {
                "turn_id": tid,
                "model": normalized.get("model") or "gemini-neon",
                "status": "queued",
                "text": "",
                "code": None,
                "question": None,
                "session_id": normalized.get("session_id") or f"sess_{self._seq}",
            }
            self.turns[tid] = turn
            self.owners[tid] = client
            self.turn_events[tid] = [
                {"seq": 1, "turn_id": tid, "status": "queued", "type": "turn.queued"},
            ]
            return dict(turn)

    def get(self, client: str, turn_id: str) -> dict[str, Any]:
        with self.lock:
            if self.get_hook is not None:
                return self.get_hook(client, turn_id)
            if turn_id not in self.turns or self.owners.get(turn_id) != client:
                raise KeyError(turn_id)
            return dict(self.turns[turn_id])

    def events(self, client: str, turn_id: str, after: int) -> list[dict[str, Any]]:
        with self.lock:
            if turn_id not in self.turns or self.owners.get(turn_id) != client:
                raise KeyError(turn_id)
            return [dict(ev) for ev in self.turn_events.get(turn_id, []) if ev["seq"] > after]

    def control(self, client: str, turn_id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if turn_id not in self.turns or self.owners.get(turn_id) != client:
                raise KeyError(turn_id)
            self.control_calls.append((client, turn_id, action, body))
            if action == "cancel":
                self.turns[turn_id]["status"] = "cancelled"
            return {"turn_id": turn_id, "action": action, "accepted": True, "body": body}

    def update_turn(
        self,
        turn_id: str,
        *,
        status: str,
        text: str = "",
        code: str | None = None,
        question: str | None = None,
    ) -> None:
        with self.lock:
            turn = self.turns[turn_id]
            turn["status"] = status
            turn["text"] = text
            turn["code"] = code
            turn["question"] = question
            evs = self.turn_events[turn_id]
            next_seq = (evs[-1]["seq"] + 1) if evs else 1
            evs.append({
                "seq": next_seq,
                "turn_id": turn_id,
                "status": status,
                "type": f"turn.{status}",
                "text": text,
            })


class ApiHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.service = FakeService()

        def authenticate(token: str) -> str | None:
            if token == "tok-alice":
                return "alice"
            if token == "tok-bob":
                return "bob"
            if token == "tok-chat-old":
                raise ApiError("Chat-only token cannot run tasks.", http_status=403, code="chat_key_forbidden")
            return None

        self.server = make_server(
            0,
            self.service,
            authenticate,
            max_body_bytes=2048,
            poll_interval=0.01,
            wait_timeout=1.0,
            keepalive_interval=0.2,
        )
        self.host, self.port = self.server.server_address
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        req_headers = dict(headers or {})
        payload: bytes | None = raw_body
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _auth_headers(self, token: str = "tok-alice", extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {"Authorization": f"Bearer {token}"}
        if extra:
            hdrs.update(extra)
        return hdrs

    def test_binds_loopback_only(self) -> None:
        self.assertEqual(self.host, "127.0.0.1")
        self.assertGreater(self.port, 0)

    def test_health_no_auth_and_ready_and_models_require_auth(self) -> None:
        status, _, raw = self._request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"status": "ok", "service":"gemini-bridge", "version":"0.3.0"})
        self.assertEqual(self.service.ready_calls, 0)

        status, _, _ = self._request("GET", "/ready")
        self.assertEqual(status, 401)

        status, _, raw = self._request("GET", "/ready", headers=self._auth_headers())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ready"])

        self.service.ready_payload = {"ready": False, "reasons": ["window_unavailable"]}
        status, _, raw = self._request("GET", "/ready", headers=self._auth_headers())
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(raw)["reasons"], ["window_unavailable"])

        status, _, raw = self._request("GET", "/v1/models", headers=self._auth_headers("tok-bob"))
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["object"], "list")
        self.assertEqual(data["data"][0]["id"], "gemini-carbon")

    def test_security_rejects_origin_bad_host_and_oversized_body(self) -> None:
        status, _, raw = self._request("GET", "/health", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error"]["code"], "origin_forbidden")

        status, _, raw = self._request("GET", "/health", headers={"Host": "evil.example:8080"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error"]["code"], "invalid_host")

        status, _, raw = self._request("GET", "/health", headers={"Host": "127.0.0.1.evil.example"})
        self.assertEqual(status, 403)

        big = b"{" + b"a" * 3000 + b"}"
        status, _, raw = self._request(
            "POST",
            "/v1/turns",
            raw_body=big,
            headers=self._auth_headers(extra={"Content-Type": "application/json"}),
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(raw)["error"]["code"], "payload_too_large")
        self.assertEqual(len(self.service.submitted), 0)

    def test_auth_bearer_x_api_key_and_custom_auth_error(self) -> None:
        status, _, raw = self._request(
            "GET",
            "/v1/models",
            headers=self._auth_headers("tok-chat-old"),
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error"]["code"], "chat_key_forbidden")

        # x-api-key rejected on non-Anthropic route
        status, _, _ = self._request(
            "POST",
            "/v1/chat/completions",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "hi"}]},
            headers={"x-api-key": "tok-alice"},
        )
        self.assertEqual(status, 401)

        # x-api-key accepted on /v1/messages
        def immediate_complete(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            return {
                "turn_id": "turn_msg_1",
                "model": norm["model"] or "gemini-neon",
                "status": "completed",
                "text": "hello from anthropic",
                "code": None,
                "question": None,
            }

        self.service.submit_hook = immediate_complete
        status, _, raw = self._request(
            "POST",
            "/v1/messages",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "hi"}]},
            headers={"x-api-key": "tok-alice"},
        )
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["type"], "message")
        self.assertEqual(body["content"][0]["text"], "hello from anthropic")

    def test_native_turns_submit_get_events_resume_and_control(self) -> None:
        status, _, raw = self._request(
            "POST",
            "/v1/turns",
            body={"model": "gemini-neon", "input": "check tests"},
            headers=self._auth_headers(extra={"Idempotency-Key": "idem-123"}),
        )
        self.assertEqual(status, 202)
        turn = json.loads(raw)
        tid = turn["turn_id"]
        self.assertEqual(turn["status"], "queued")
        self.assertEqual(self.service.submitted[0][0], "alice")
        self.assertEqual(self.service.submitted[0][1], "idem-123")

        # Another client gets 404
        status, _, _ = self._request("GET", f"/v1/turns/{tid}", headers=self._auth_headers("tok-bob"))
        self.assertEqual(status, 404)

        # Control actions: input, steer, cancel (empty body allowed on cancel)
        status, _, raw = self._request(
            "POST",
            f"/v1/turns/{tid}/input",
            body={"question_id": "q1", "answers": ["yes"]},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["action"], "input")

        status, _, raw = self._request(
            "POST",
            f"/v1/turns/{tid}/steer",
            body={"text": "focus on unit tests"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["action"], "steer")

        # Update events and test SSE with Last-Event-ID resume
        self.service.update_turn(tid, status="running")
        self.service.update_turn(tid, status="completed", text="all green")

        status, hdrs, raw = self._request(
            "GET",
            f"/v1/turns/{tid}/events",
            headers=self._auth_headers(extra={"Last-Event-ID": "1"}),
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs["content-type"])
        sse_text = raw.decode("utf-8")
        self.assertNotIn("id: 1\n", sse_text)
        self.assertIn("id: 2\n", sse_text)
        self.assertIn("id: 3\n", sse_text)
        self.assertIn("all green", sse_text)

        status, _, raw = self._request("POST", f"/v1/turns/{tid}/cancel", headers=self._auth_headers())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["action"], "cancel")

    def test_standard_protocols_long_poll_and_stream(self) -> None:
        def advance_async(tid: str, final_text: str) -> None:
            time.sleep(0.02)
            self.service.update_turn(tid, status="running")
            time.sleep(0.02)
            self.service.update_turn(tid, status="verifying_delivery")
            time.sleep(0.02)
            self.service.update_turn(tid, status="completed", text=final_text)

        orig_submit = self.service.submit

        def submit_and_finish(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            self.service.submit_hook = None
            turn = orig_submit(client, key, norm)
            self.service.submit_hook = submit_and_finish
            threading.Thread(
                target=advance_async,
                args=(turn["turn_id"], "verified answer"),
                daemon=True,
            ).start()
            return turn

        self.service.submit_hook = submit_and_finish

        # OpenAI chat completions non-stream
        status, _, raw = self._request(
            "POST",
            "/v1/chat/completions",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "ping"}]},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["object"], "chat.completion")
        self.assertEqual(data["choices"][0]["message"]["content"], "verified answer")

        # OpenAI responses stream
        status, hdrs, raw = self._request(
            "POST",
            "/v1/responses",
            body={"model": "gemini-neon", "input": "ping", "stream": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs["content-type"])
        sse = raw.decode("utf-8")
        self.assertIn("event: response.completed", sse)
        self.assertIn("verified answer", sse)

        # Anthropic messages stream
        status, hdrs, raw = self._request(
            "POST",
            "/v1/messages",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "ping"}], "stream": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        sse = raw.decode("utf-8")
        self.assertIn("event: message_stop", sse)
        self.assertIn("verified answer", sse)

    def test_needs_input_fails_fast_and_failed_returns_error(self) -> None:
        def needs_input_submit(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            return {
                "turn_id": "turn_ni",
                "model": "gemini-neon",
                "status": "needs_input",
                "text": "",
                "code": "needs_input",
                "question": "Pick option A or B?",
            }

        self.service.submit_hook = needs_input_submit
        t0 = time.monotonic()
        status, _, raw = self._request(
            "POST",
            "/v1/chat/completions",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "run"}]},
            headers=self._auth_headers(),
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(status, 409)
        self.assertLess(elapsed, 0.3)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "needs_input")
        self.assertEqual(err["question"], "Pick option A or B?")

        # Streaming failure emits protocol-native SSE error, never [DONE]
        status, hdrs, raw = self._request(
            "POST",
            "/v1/chat/completions",
            body={"model": "gemini-neon", "messages": [{"role": "user", "content": "run"}], "stream": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs["content-type"])
        sse = raw.decode("utf-8")
        self.assertIn("event: error", sse)
        self.assertIn("needs_input", sse)
        self.assertNotIn("[DONE]", sse)

        # Failed turn returns non-2xx JSON
        def failed_submit(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            return {
                "turn_id": "turn_fail",
                "model": "gemini-neon",
                "status": "failed",
                "text": "Upstream delivery failed",
                "code": "delivery_failed",
                "question": None,
            }

        self.service.submit_hook = failed_submit
        status, _, raw = self._request(
            "POST",
            "/v1/responses",
            body={"model": "gemini-neon", "input": "run"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(raw)["error"]["code"], "delivery_failed")

    def test_disconnect_does_not_cancel_turn(self) -> None:
        status, _, raw = self._request(
            "POST",
            "/v1/turns",
            body={"model": "gemini-neon", "input": "long task"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 202)
        tid = json.loads(raw)["turn_id"]

        sock = socket.create_connection((self.host, self.port), timeout=2)
        req = (
            f"GET /v1/turns/{tid}/events HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Authorization: Bearer tok-alice\r\n\r\n"
        ).encode("ascii")
        with sock:
            sock.sendall(req)
            received = bytearray()
            while b'turn.queued' not in received and len(received) < 65536:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                received.extend(chunk)
            self.assertIn(b'turn.queued', received)

        time.sleep(0.08)
        self.assertEqual(self.service.control_calls, [])
        self.assertEqual(self.service.turns[tid]["status"], "queued")

    def test_exception_mapping_and_no_secret_leakage(self) -> None:
        # ValueError from api_formats.normalize -> 400
        status, _, raw = self._request(
            "POST",
            "/v1/chat/completions",
            body={"model": "gemini-chat", "messages": [{"role": "user", "content": "hi"}]},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 400)

        # Custom http_status/code -> honored
        def conflict_submit(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            raise ApiError("Idempotency conflict.", http_status=409, code="idempotency_conflict")

        self.service.submit_hook = conflict_submit
        status, _, raw = self._request(
            "POST",
            "/v1/turns",
            body={"model": "gemini-neon", "input": "hi"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw)["error"]["code"], "idempotency_conflict")

        # Unknown exception -> 500 with zero leakage
        def crash_submit(client: str, key: str | None, norm: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("/Users/dee/.secret/token.json failed loudly")

        self.service.submit_hook = crash_submit
        status, _, raw = self._request(
            "POST",
            "/v1/turns",
            body={"model": "gemini-neon", "input": "hi"},
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 500)
        text = raw.decode("utf-8")
        self.assertNotIn("secret", text)
        self.assertNotIn("token.json", text)
        self.assertNotIn("RuntimeError", text)
        self.assertEqual(json.loads(raw)["error"]["code"], "internal_error")


if __name__ == "__main__":
    unittest.main()
