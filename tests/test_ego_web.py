import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from api_web import _mcp_result
from ego_web import EgoBrowserDriver


class EgoWebTest(unittest.TestCase):
    def test_mcp_result_serializes_structured_content_with_bound(self):
        result = _mcp_result({"structuredContent": {"ok": True}})
        self.assertEqual(json.loads(result), {"ok": True})

    def test_driver_exposes_cancellation(self):
        driver = EgoBrowserDriver()
        self.assertTrue(callable(driver.cancel))
        driver.cancel("test")

    def test_browser_tool_loop_parses_fenced_tool_call(self):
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
