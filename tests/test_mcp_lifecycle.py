import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))

from unittest.mock import Mock

from api_web import _MCPClient, _compact_mcp_messages, _mcp_configs, _mcp_tools_from_clients
from ego_web import EgoBrowserDriver  # noqa: E402
from web_errors import WebFailure  # noqa: E402


class _Response:
    status = 200

    def __init__(self, body):
        self.body = body

    def read(self, _limit=None):
        return self.body

    def getheader(self, name, default=None):
        if name.lower() == "content-type":
            return "application/json"
        if name.lower() == "mcp-session-id":
            return "test-session"
        return default


class _Connection:
    def __init__(self, response=None, entered=None):
        self.response = response or _Response(
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}).encode()
        )
        self.entered = entered
        self.closed = threading.Event()
        self.requests = []

    def request(self, method, path, body, headers):
        self.requests.append((method, path, body, headers))
        if self.entered:
            self.entered.set()

    def getresponse(self):
        ident = 1
        if self.requests:
            try:
                ident = json.loads(self.requests[-1][2]).get("id", 1)
            except (TypeError, ValueError):
                pass
        return _Response(json.dumps({"jsonrpc": "2.0", "id": ident, "result": {"tools": []}}).encode())

    def close(self):
        self.closed.set()


class MCPClientLifecycleTests(unittest.TestCase):
    def test_tools_does_not_deadlock_on_request_state_lock(self):
        client = _MCPClient("http://mcp.test/mcp", "Bearer test")
        connections = []

        def make_connection():
            conn = _Connection()
            connections.append(conn)
            return conn

        client._connection = make_connection
        result = []
        error = []
        thread = threading.Thread(target=lambda: self._run(client, result, error))
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive(), "MCP tools discovery deadlocked")
        self.assertEqual(error, [])
        self.assertEqual(result, [[]])
        self.assertEqual(len(connections), 3)

    def test_cancel_closes_active_request_without_waiting_for_request_lock(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingConnection(_Connection):
            def getresponse(self):
                entered.set()
                release.wait(3)
                return _Response(b'{"jsonrpc":"2.0","id":1,"result":{}}')

        client = _MCPClient("http://mcp.test/mcp", "Bearer test")
        conn = BlockingConnection(entered=entered)
        client._connection = lambda: conn
        error = []
        thread = threading.Thread(target=lambda: self._run_request(client, error))
        thread.start()
        self.assertTrue(entered.wait(1))
        client.cancel()
        release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(error, ["web_cancelled"])
        self.assertTrue(conn.closed.is_set())

    def test_discovery_failure_is_explicit(self):
        client = Mock()
        client.tools.side_effect = WebFailure("web_mcp_unreachable", retry=True)
        with self.assertRaises(WebFailure) as caught:
            _mcp_tools_from_clients([client])
        self.assertEqual(caught.exception.code, "web_mcp_discovery_failed")
        self.assertTrue(caught.exception.retry)

    def test_t3_config_requires_a_matching_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t3-acp-mcp.json"
            path.write_text(json.dumps({
                "endpoint": "http://127.0.0.1:3773/mcp",
                "authorization": "Bearer stale",
                "sessions": [{"thread_id": "other-thread", "endpoint": "http://127.0.0.1:3773/mcp", "authorization": "Bearer stale"}],
            }))
            with mock.patch.dict(os.environ, {
                "DESKTOP_ACP_WEB_MCP_ENABLED": "1",
                "DESKTOP_ACP_WEB_MCP_CONFIG": str(path),
                "DESKTOP_ACP_WEB_MCP_URL": "",
                "DESKTOP_ACP_WEB_MCP_AUTH": "",
            }, clear=False):
                configs = _mcp_configs(force=True)
                self.assertFalse(any("3773" in endpoint for endpoint, _ in configs))
                with mock.patch.dict(os.environ, {"T3CODE_THREAD_ID": "other-thread"}, clear=False):
                    configs = _mcp_configs(force=True)
                    self.assertTrue(any("3773" in endpoint for endpoint, _ in configs))


        messages = [{"role": "user", "content": "x" * 10000}]
        started = time.monotonic()
        compacted = _compact_mcp_messages(messages, max_bytes=1024)
        self.assertLess(time.monotonic() - started, 1)
        self.assertLessEqual(len(json.dumps(compacted).encode()), 2048)

    def test_ego_blocks_duplicate_calls_in_one_response(self):
        driver = EgoBrowserDriver()
        responses = iter([
            {"content": "```tool_call\n{\"name\":\"probe\",\"arguments\":{}}\n```", "reasoning_content": "", "tool_calls": []},
            {"content": "```tool_call\n{\"name\":\"probe\",\"arguments\":{}}\n```", "reasoning_content": "", "tool_calls": []},
            {"content": "done", "reasoning_content": "", "tool_calls": []},
        ])
        driver.complete = Mock(side_effect=lambda *args, **kwargs: next(responses))
        owner = Mock()
        owner.call_with_retry.return_value = {"ok": True}
        result = driver.complete_with_mcp(
            "task", "gemini-neon-task", "do it", "high", None, lambda: False,
            [{"type": "function", "function": {"name": "probe", "parameters": {}}}],
            {"probe": owner},
        )
        self.assertEqual(result["content"], "done")
        owner.call_with_retry.assert_called_once_with("probe", {})

    @staticmethod
    def _run(client, result, error):
        try:
            result.append(client.tools())
        except WebFailure as exc:
            error.append(exc.code)

    @staticmethod
    def _run_request(client, error):
        try:
            client._request("tools/list")
        except WebFailure as exc:
            error.append(exc.code)


if __name__ == "__main__":
    unittest.main()
