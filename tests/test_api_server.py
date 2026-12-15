import contextlib
import io
import json
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
import api_server


class BridgeProtocolTest(unittest.TestCase):
    def completion_handler(self):
        handler = object.__new__(api_server.GeminiApiHandler)
        handler.state = api_server.ApiState(Path("/unused"), {"api_key": "full", "chat_only_key": "chat"},
                                            mock.Mock(), api_server.RateLimiter(10, 60))
        handler.state.sessions.get.return_value = None
        handler.headers = {}
        handler._send_json = mock.Mock()
        return handler

    def test_new_conversation_id_is_reused_by_query_and_client(self):
        handler = self.completion_handler()
        with mock.patch.object(api_server, "bridge_call", side_effect=[
            {"status": "running", "new_conversation_id": "sidebar.conversation.c_abc"},
            {"status": "completed", "reply": "received"},
        ]) as call:
            handler._handle_completion({"user": "one"}, [{"role": "user", "content": "hello"}], "test", None, "task")
        handler.state.sessions.set.assert_called_once_with("one", "sidebar.conversation.c_abc")
        query = call.call_args_list[1].args[1]
        self.assertRegex(query["marker"], r"^\[Gemini Bridge [a-f0-9]{20}\]$")
        self.assertEqual(query["conversationID"], "sidebar.conversation.c_abc")
        self.assertEqual(query["mode"], "task")
        self.assertEqual(query["marker"], call.call_args_list[0].args[1]["marker"])
        self.assertEqual(handler._send_json.call_args.kwargs["extra_headers"]["X-Gemini-Conversation-Id"],
                         "sidebar.conversation.c_abc")

    def test_bound_sse_query_keeps_zero_and_anchor_fields(self):
        handler = self.completion_handler()
        handler.send_response = handler.send_header = handler.end_headers = mock.Mock()
        handler.wfile = mock.Mock()
        with mock.patch.object(api_server, "bridge_call", side_effect=[
            {"status": "running", "prior_matches": 0, "previous_prompt_id": "last", "previous_reply_hash": "abc"},
            {"status": "completed", "reply": "new turn"},
        ]) as call:
            handler._handle_completion({"conversation_id": "c_a", "stream": True},
                                       [{"role": "user", "content": "repeat"}], "test", None, "task")
        query = call.call_args_list[1].args[1]
        self.assertEqual(query["priorMatches"], 0)
        self.assertEqual(query["previousPromptID"], "last")
        self.assertEqual(query["previousReplyHash"], "abc")
        self.assertEqual(query["mode"], "task")
        self.assertIn(b"new turn", b"".join(entry.args[0] for entry in handler.wfile.write.call_args_list))

    def test_late_binding_after_uncertain_send_never_replays_submission(self):
        handler = self.completion_handler()
        with mock.patch.object(api_server, "bridge_call", side_effect=[
            {"status": "submission_unknown"},
            {"status": "running", "new_conversation_id": "c_recovered"},
            {"status": "completed", "reply": "received"},
        ]) as call, mock.patch.object(api_server.time, "sleep"):
            handler._handle_completion({"user": "one"}, [{"role": "user", "content": "hello"}], "test", None, "chat")
        self.assertEqual([entry.args[1]["action"] for entry in call.call_args_list], ["submit", "query", "query"])
        self.assertTrue(call.call_args_list[1].args[1]["captureConversation"])
        self.assertEqual(call.call_args_list[2].args[1]["conversationID"], "c_recovered")
        handler.state.sessions.set.assert_called_once_with("one", "c_recovered")

    def test_already_completed_submit_does_not_query_again(self):
        handler = self.completion_handler()
        with mock.patch.object(api_server, "bridge_call", return_value={
            "status": "completed", "new_conversation_id": "c_a", "reply": "instant",
        }) as call:
            handler._handle_completion({}, [{"role": "user", "content": "hello"}], "test", None, "chat")
        call.assert_called_once()
        self.assertEqual(handler._send_json.call_args.args[0], 200)
        self.assertEqual(handler._send_json.call_args.args[1]["choices"][0]["message"]["content"], "instant")

    def test_turn_reservations_block_aliases_and_release_after_failure(self):
        handler = self.completion_handler()
        messages = [{"role": "user", "content": "hello"}]
        with handler.state.reserve_turn("one", "sidebar.conversation.c_abc") as held, \
             mock.patch.object(api_server, "bridge_call", return_value={"status": "completed", "reply": "ok"}) as call:
            self.assertTrue(held)
            for body in [{"user": "one"}, {"conversation_id": "abc"}, {"conversation_id": "c_abc"}]:
                handler._handle_completion(body, messages, "test", None, "task")
                self.assertEqual(handler._send_json.call_args.args[0], 409)
            call.assert_not_called()
            handler._handle_completion({"user": "other", "conversation_id": "c_other"}, messages, "test", None, "task")
            call.assert_called_once()
        with mock.patch.object(api_server, "bridge_call", side_effect=OSError("disconnected")), self.assertRaises(OSError):
            handler._handle_completion({"user": "one", "conversation_id": "c_abc"}, messages, "test", None, "task")
        self.assertFalse(handler.state.active_turns)

    def test_disconnect_after_sending_is_uncertain(self):
        self.assertEqual(self.exchange([b"bad\n"], "submit")["status"], "submission_unknown")
        self.assertEqual(self.exchange([b'{"status":"running"}'], "submit", close=True)["status"], "submission_unknown")

    def test_key_file_is_preserved_and_session_file_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            keys = Path(directory) / "keys.json"
            keys.write_text('{"api_key":"existing"}')
            with self.assertRaises(ValueError):
                api_server.load_or_create_keys(keys)
            self.assertEqual(keys.read_text(), '{"api_key":"existing"}')
            path = Path(directory) / "sessions.json"
            api_server.SessionStore(path).set("one", "c_a")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(api_server.SessionStore(path).get("one"), "c_a")

    def test_http_readiness_and_chat_scope(self):
        class Handler(api_server.GeminiApiHandler):
            log_message = mock.Mock()

        Handler.state = self.completion_handler().state
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            client = HTTPConnection(*server.server_address, timeout=3)
            try:
                with mock.patch.object(api_server, "bridge_call", side_effect=[
                    {"status": "ready"}, {"status": "ready", "app_pid": 42},
                    {"status": "completed", "reply": "received"},
                ]) as call:
                    for token, expected in [("", 401), ("chat", 503), ("full", 200)]:
                        client.request("GET", "/ready", headers={"X-API-Key": token})
                        response = client.getresponse()
                        response.read()
                        self.assertEqual(response.status, expected)
                    for mode, expected in [("task", 403), ("chat", 200)]:
                        body = {"messages": [{"role": "user", "content": "hi"}], "mode": mode}
                        client.request("POST", "/v1/chat/completions", json.dumps(body), {"X-API-Key": "chat"})
                        response = client.getresponse()
                        response.read()
                        self.assertEqual(response.status, expected)
                    self.assertEqual(call.call_count, 3)
                    self.assertEqual(call.call_args.args[1]["mode"], "chat")
            finally:
                client.close()
                server.shutdown()
                worker.join(2)

    def exchange(self, packets, action="health", close=False):
        with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / "daemon"
            listener.bind(str(path))
            listener.listen()
            done = threading.Event()

            def respond():
                with listener.accept()[0] as peer:
                    peer.recv(1024)
                    for packet in packets:
                        peer.sendall(packet)
                        time.sleep(0.005)
                    if not close:
                        done.wait(1)

            worker = threading.Thread(target=respond, daemon=True)
            worker.start()
            try:
                return api_server.bridge_call(path, {"action": action}, timeout=0.3)
            finally:
                done.set()
                worker.join(2)

    def test_fragmented_keepalive_frame(self):
        result = {"status": "ready", "reply": "测试\n第二行"}
        frame = json.dumps(result, ensure_ascii=False).encode() + b"\n"
        split = frame.index("测".encode()) + 1
        self.assertEqual(self.exchange([frame[:split], frame[split:]]), result)

    def test_rejects_bad_frames(self):
        for packet in [b"[]\n", b"{bad}\n", b'{"status":"\xff"}\n']:
            with self.subTest(packet=packet):
                self.assertEqual(self.exchange([packet])["status"], "bridge_bad_json")

    def test_waiting_does_not_end_poll(self):
        handler = object.__new__(api_server.GeminiApiHandler)
        handler.state = mock.Mock()
        with mock.patch.object(api_server, "bridge_call", side_effect=[
            {"status": "sidebar_waiting", "phase": "generating"},
            {"status": "submission_pending"},
            {"status": "completed", "reply": "done"},
        ]) as call, mock.patch.object(api_server.time, "sleep") as delay:
            response = handler._poll_until_done("hello", "marker", "c_a", time.time() + 10)
        self.assertEqual(response, ("completed", "done", "c_a"))
        self.assertEqual(call.call_count, 3)
        self.assertEqual(delay.call_count, 2)

    def test_disconnect_only_stops_identified_task(self):
        handler = object.__new__(api_server.GeminiApiHandler)
        handler.state = mock.Mock()
        handler.send_response = handler.send_header = handler.end_headers = mock.Mock()
        handler.wfile = mock.Mock()
        handler.wfile.write.side_effect = BrokenPipeError
        with mock.patch.object(api_server, "bridge_call") as call:
            for cid in [None, "c_a"]:
                handler._stream_response("id", 1, "test", "hello", "marker", cid, time.time() + 10)
            call.assert_called_once()
            frame = call.call_args.args[1]
            self.assertEqual(frame["conversationID"], "c_a")
            self.assertEqual(frame["action"], "stop")
            self.assertGreater(frame["deadline"], time.time())

    def test_disconnect_stops_newly_discovered_conversation(self):
        handler = object.__new__(api_server.GeminiApiHandler)
        handler.state = mock.Mock()
        handler.state.reserve_turn.return_value = contextlib.nullcontext(True)
        handler.reservations = contextlib.ExitStack()
        handler.send_response = handler.send_header = handler.end_headers = mock.Mock()
        writes = []

        def fail_on_delta(chunk):
            writes.append(chunk)
            if len(writes) >= 2:
                raise BrokenPipeError

        handler.wfile = mock.Mock()
        handler.wfile.write.side_effect = fail_on_delta
        calls = []

        def fake_bridge_call(_sock, payload, timeout=120.0):
            calls.append(payload)
            if payload["action"] == "query":
                return {"status": "running", "conversation_id": "c_new", "reply": "partial"}
            return {"status": "stopped"}

        with mock.patch.object(api_server, "bridge_call", side_effect=fake_bridge_call):
            handler._stream_response("id", 1, "test", "hello", "marker", None, time.time() + 10)
        stop_calls = [c for c in calls if c["action"] == "stop"]
        self.assertEqual(len(stop_calls), 1)
        self.assertEqual(stop_calls[0]["conversationID"], "c_new")

    def test_bridge_call_timeout_returns_helper_timeout(self):
        self.assertEqual(self.exchange([], close=False)["status"], "helper_timeout")

    def test_rate_limiter_isolates_scope_buckets(self):
        limiter = api_server.RateLimiter(rpm=1, rph=10)
        self.assertEqual(limiter.check_and_record("chat_only")[0], True)
        self.assertEqual(limiter.check_and_record("chat_only")[0], False)
        self.assertEqual(limiter.check_and_record("full")[0], True)

    def test_queue_full_does_not_consume_rate_limit_quota(self):
        state = api_server.ApiState(
            sock_path=Path("/tmp/unused.sock"),
            keys={"api_key": "k_full", "chat_only_key": "k_chat"},
            sessions=api_server.SessionStore(Path("/tmp/unused_sessions.json")),
            limiter=api_server.RateLimiter(rpm=1, rph=10),
        )
        state.in_flight = api_server.MAX_QUEUE_DEPTH
        handler = object.__new__(api_server.GeminiApiHandler)
        handler.state = state
        handler.path = "/v1/chat/completions"
        handler.close_connection = False
        body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        handler.headers = mock.MagicMock()
        handler.headers.get.side_effect = lambda k, d=None: {
            "Authorization": "Bearer k_full",
            "Content-Length": str(len(body)),
        }.get(k, d)
        handler.headers.get_all.side_effect = lambda k, d=None: [str(len(body))] if k == "Content-Length" else (d or [])
        handler.rfile = io.BytesIO(body)
        errors = []
        handler._send_error = lambda status, msg, err_type="invalid_request_error", code=None, extra_headers=None: errors.append((status, code))
        handler.do_POST()
        self.assertEqual(errors, [(api_server.HTTPStatus.TOO_MANY_REQUESTS, "queue_full")])
        self.assertEqual(state.limiter.check_and_record("full")[0], True)

    def test_sessions_endpoint_scope_validation_and_lookup(self):
        import server as bridge_server
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_support = bridge_server.SUPPORT
            orig_db = getattr(bridge_server, "DB", None)
            bridge_server.SUPPORT = tmp_path
            if orig_db is not None:
                bridge_server.DB = tmp_path / "tasks.sqlite3"
            try:
                b1 = "gemini-111111111111111111111111"
                with bridge_server.journal() as db:
                    bridge_server.save_conversation(db, {
                        "binding_id": b1, "title": "T1",
                        "messages": [{"role": "user", "text": "u1"}, {"role": "assistant", "text": "a1"}],
                        "sync_cursor": [{"role": "user", "text": "u1"}],
                    })
                    bridge_server.save(db, {
                        "task_id": "t-1", "binding_id": b1, "status": "completed",
                        "reply": "a1", "acp_delivered": False, "created_at": 100.0, "updated_at": 101.0,
                    })
                state = api_server.ApiState(
                    sock_path=tmp_path / "unused.sock",
                    keys={"api_key": "k_full", "chat_only_key": "k_chat"},
                    sessions=api_server.SessionStore(tmp_path / "sessions.json"),
                    limiter=api_server.RateLimiter(rpm=60, rph=600),
                )

                def call_get(path, token):
                    handler = object.__new__(api_server.GeminiApiHandler)
                    handler.state = state
                    handler.path = path
                    handler.headers = mock.MagicMock()
                    handler.headers.get.side_effect = lambda k, d=None: {"Authorization": f"Bearer {token}"}.get(k, d)
                    out = []
                    handler._send_json = lambda status, payload: out.append((int(status), payload))
                    handler._send_error = lambda status, msg, err_type="invalid_request_error", code=None, extra_headers=None: out.append((int(status), {"error": msg, "code": code}))
                    handler.do_GET()
                    return out[0]

                self.assertEqual(call_get("/v1/sessions", "k_chat")[0], 403)
                self.assertEqual(call_get(f"/v1/sessions/{b1}", "k_chat")[0], 403)
                self.assertEqual(call_get("/v1/sessions/not-a-valid-id", "k_full")[0], 400)
                self.assertEqual(call_get("/v1/sessions/gemini-999999999999999999999999", "k_full")[0], 404)
                code, body = call_get(f"/v1/sessions/{b1}", "k_full")
                self.assertEqual(code, 200)
                self.assertEqual(body["binding_id"], b1)
                self.assertEqual(body["unsynced_count"], 1)
                self.assertEqual(body["latest_task"]["task_id"], "t-1")
                code_all, body_all = call_get("/v1/sessions", "k_full")
                self.assertEqual(code_all, 200)
                self.assertEqual(len(body_all["data"]), 1)
            finally:
                bridge_server.SUPPORT = orig_support
                if orig_db is not None:
                    bridge_server.DB = orig_db

    def test_bind_http_server_retries_on_eaddrnotavail(self):
        import errno as _errno

        attempts = {"n": 0}
        sentinel = object()

        def fake_server_cls(addr, handler):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise OSError(_errno.EADDRNOTAVAIL, "Can't assign requested address")
            return sentinel

        stop_ev = threading.Event()
        srv = api_server._bind_http_server(
            "100.64.0.1",
            8765,
            api_server.GeminiApiHandler,
            stop_ev,
            server_cls=fake_server_cls,
            initial_delay=0.01,
            max_delay=0.02,
        )
        self.assertIs(srv, sentinel)
        self.assertEqual(attempts["n"], 3)

        # Stops cleanly when stop_event is already set
        stop_ev.set()
        self.assertIsNone(
            api_server._bind_http_server(
                "100.64.0.1",
                8765,
                api_server.GeminiApiHandler,
                stop_ev,
                server_cls=fake_server_cls,
                initial_delay=0.01,
                max_delay=0.02,
            )
        )
