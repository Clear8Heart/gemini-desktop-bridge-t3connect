import sys
from pathlib import Path
import unittest

BRIDGE_DIR = Path(__file__).resolve().parents[1] / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import acp
import journal_store
import server


class MarkdownTruncationTests(unittest.TestCase):
    def test_detects_ax_description_tail_truncation_and_falls_back_to_plain(self):
        prefix = "已全部完成既定 4 步收尾与验证：\n" + ("1. 回归测试通过 tests/test_app_production_wiring.py\n" * 28)
        tail = (
            "### 3. 重启并验证 8770 工作台服务\n"
            "已停止旧进程 PID 51591，使用带完整 FastAPI/Uvicorn 依赖的 Python 3.12.12 环境重新拉起 "
            "engine/aijob.py delivery management serve（新 PID: 85866）。\n"
            "健康检查 /health 返回 HTTP 200（代码改动均保留在工作区未提交）。"
        )
        plain = prefix + tail
        truncated_md = prefix + "### 3. 重启并验证 8770 工作台服务\n * 已停止"

        self.assertTrue(journal_store.is_truncated_markdown(truncated_md, plain))
        self.assertEqual(journal_store.prefer_complete_markdown(truncated_md, plain), plain)
        self.assertEqual(
            acp.reply_with_media({"reply": plain, "reply_markdown": truncated_md}),
            plain,
        )

    def test_preserves_complete_markdown_with_formatting(self):
        plain = (
            "已全部完成既定验证步骤：\n"
            "1. Live E2E 跑通，batch-19a8fa6b61cc89e4 正常收敛退出，无错误。\n"
            "2. 单元测试 106/106 全部通过，覆盖所有边界条件与回退逻辑。\n"
            "3. 已重启 8770 工作台服务并验证健康检查返回 HTTP 200。"
        )
        complete_md = (
            "已全部完成既定验证步骤：\n"
            "### 1. Live E2E 跑通\n"
            "- **batch-19a8fa6b61cc89e4** 正常收敛退出，无错误。\n"
            "### 2. 单元测试\n"
            "- **106/106 全部通过**，覆盖所有边界条件与回退逻辑。\n"
            "### 3. 服务验证\n"
            "- 已重启 `8770` 工作台服务并验证健康检查返回 `HTTP 200`。"
        )

        self.assertFalse(journal_store.is_truncated_markdown(complete_md, plain))
        self.assertEqual(journal_store.prefer_complete_markdown(complete_md, plain), complete_md)
        self.assertEqual(
            acp.reply_with_media({"reply": plain, "reply_markdown": complete_md}),
            complete_md,
        )

    def test_visible_messages_drops_truncated_markdown(self):
        plain = ("验证条目 " * 40) + "结尾锚点服务已恢复HTTP200"
        truncated_md = "验证条目 " * 25
        visible = journal_store.visible_messages({
            "messages": [
                {"role": "assistant", "text": plain, "markdown": truncated_md, "markdown_source": "copy"},
            ]
        })
        self.assertEqual(len(visible), 1)
        self.assertEqual(visible[0]["text"], plain)
        self.assertNotIn("markdown", visible[0])
        self.assertNotIn("markdown_source", visible[0])

    def test_best_message_text_recovers_already_stored_truncated_markdown(self):
        plain = ("日志记录说明 " * 30) + "最终状态健康检查返回200全部完成"
        truncated_md = "日志记录说明 " * 20
        msg = {"role": "assistant", "text": plain, "markdown": truncated_md}
        self.assertEqual(server.best_message_text(msg), plain)


if __name__ == "__main__":
    unittest.main()
