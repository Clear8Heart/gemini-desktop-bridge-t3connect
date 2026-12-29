import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from api_web import _MCPClient, _mcp_result, _mcp_tools
from ego_web import EgoBrowserDriver


class EgoWebTest(unittest.TestCase):
    def test_mcp_result_serializes_structured_content_with_bound(self):
        result = _mcp_result({"structuredContent": {"ok": True}})
        self.assertEqual(json.loads(result), {"ok": True})

    def test_mcp_client_initializes_request_counter(self):
        client = _MCPClient("http://127.0.0.1:1", "Bearer test")
        self.assertEqual(client._next_id, 0)
        self.assertTrue(hasattr(client, "tools"))

    def test_mcp_tools_is_defined_and_converts_client_tools(self):
        client = Mock()
        client.tools.return_value = [{
            "name": "probe",
            "description": "probe",
            "inputSchema": {"type": "object"},
        }]
        self.assertEqual(_mcp_tools(client)[0]["function"]["name"], "probe")

    def test_driver_exposes_cancellation(self):
        driver = EgoBrowserDriver()
        self.assertTrue(callable(driver.cancel))
        driver.cancel("test")

    def test_ego_script_recovers_navigation_disconnects(self):
        script = EgoBrowserDriver()._script("gemini-neon-task", "hello", "high", 1000)
        self.assertIn("page.goto(\"https://gemini.google.com/app\"", script)
        self.assertIn("page.reload", script)


        driver = EgoBrowserDriver()
        responses = iter([
            {"content": '```tool_call\n{"name":"probe","arguments":{"value":1}}\n```',
             "reasoning_content": "", "tool_calls": []},
            {"content": "final answer", "reasoning_content": "", "tool_calls": []},
        ])
        driver.complete = Mock(side_effect=lambda *args, **kwargs: next(responses))
        owner = Mock()
        owner.call_with_retry.return_value = {"structuredContent": {"ok": True}}
        result = driver.complete_with_mcp(
            "task", "gemini-neon-task", "do it", "high", None, lambda: False,
            [{"type": "function", "function": {"name": "probe", "parameters": {}}}],
            {"probe": owner},
        )
        self.assertEqual(result["content"], "final answer")
        owner.call_with_retry.assert_called_once_with("probe", {"value": 1})


if __name__ == "__main__":
    unittest.main()
