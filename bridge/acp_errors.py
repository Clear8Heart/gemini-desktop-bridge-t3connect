"""ACP retryable error classification and Chinese error localization."""

from __future__ import annotations

import re

RETRYABLE_NOT_SUBMITTED_CODES = frozenset({
    "gemini_not_frontmost",
    "window_unavailable",
    "gemini_main_window_not_focused",
    "conversation_not_selected",
    "composer_changed",
    "composer_missing",
    "composer_not_ready",
    "mode_missing",
    "new_chat_missing",
    "draft_present",
    "ax_control_unavailable",
    "control_missing",
    "folder_menu_missing",
    "folder_control_missing",
    "model_selector_missing",
    "model_not_selected",
    "effort_not_selected",
    "history_read_timeout",
    "submission_baseline_unavailable",
    "app_starting",
    "app_restarted",
    "daemon_restarting",
    "helper_busy",
    "submission_pending",
    "ui_deadline",
})

MAX_SUBMIT_TRANSIENT_RETRIES = 2

_ERROR_ZH_EXACT = {
    "Close Gemini's separate dialog and bring its main window forward.": "请先关闭 Gemini 的独立弹窗或搜索浮窗，并将主窗口切到前台。",
    "Gemini could not become the active app.": "无法将 Gemini 切换到前台，请检查桌面状态后重试。",
    "Gemini has no accessible window. Unlock the Mac and check Gemini.": "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。",
    "Gemini's main window did not become accessible. Open Gemini and check that its main window is visible.": "Gemini 主窗口未能就绪，请打开 Gemini 并确认主窗口可见。",
    "Gemini's main window lost focus before submission.": "发送前 Gemini 主窗口失去焦点，请重试。",
    "Gemini's main window is not accessible.": "无法访问 Gemini 主窗口。",
    "Bring Gemini's main window forward and retry.": "请将 Gemini 主窗口切到前台后重试。",
    "Gemini has an open dialog. Review it before continuing.": "Gemini 当前有未关闭的弹窗，请处理后再继续。",
    "Gemini has an open dialog. Review it in Gemini, then query the same task.": "Gemini 当前有未关闭的弹窗，请在 Gemini 中处理后再重试。",
    "Gemini has an open file picker. Finish or cancel it in Gemini.": "Gemini 当前打开了文件选择器，请先完成或取消。",
    "Close the existing file picker in Gemini and retry.": "请先关闭 Gemini 中已打开的文件选择器后重试。",
    "Could not verify that Gemini's file picker is closed.": "无法确认 Gemini 文件选择器已关闭。",
    "Gemini is starting. Bridge will check the original task again.": "Gemini 正在启动，Bridge 稍后会自动重新检查原任务。",
    "Gemini submission cancelled before sending.": "发送前已取消本次 Gemini 提交。",
    "Gemini did not finish the requested read in time.": "读取 Gemini 页面内容超时。",
    "A Gemini submission is waiting for the window.": "当前有另一条 Gemini 发送任务正在等待窗口。",
    "The launcher could not open Gemini Desktop.": "启动器无法打开 Gemini Desktop。",
    "Launch Services could not open Gemini Desktop.": "系统 Launch Services 无法打开 Gemini Desktop。",
    "Gemini exited while Bridge was waiting for its window.": "等待窗口期间 Gemini 进程已退出。",
    "The desktop operation ran out of time.": "桌面自动化操作超时。",
    "Gemini must be active and the bridge must have keyboard event permission.": "Gemini 必须处于前台，且 Bridge 需要具备键盘事件（辅助功能）权限。",
    "Gemini did not expose its window controls.": "Gemini 未暴露窗口控件，请检查辅助功能权限或窗口状态。",
    "Gemini's controls are unavailable.": "Gemini 界面控件暂不可用。",
    "Gemini did not expose the bound task in the sidebar or search. Open the original task in Gemini Desktop.": "在侧边栏和搜索中未找到绑定的会话，请在 Gemini Desktop 中手动打开原会话。",
    "Gemini has an unsent draft in the selected task.": "目标会话输入框中存在未发送的草稿，为避免覆盖已暂停发送。",
    "Gemini switched conversations before the message could be sent.": "发送前 Gemini 切换到了其他会话，已拦截发送以防发错会话。",
    "Gemini did not expose the target task composer.": "目标会话未暴露输入框，请确认会话已加载后重试。",
    "The original Gemini composer did not return after reopening the menu.": "重新打开菜单后原会话输入框未恢复，请重试。",
    "Gemini's draft changed before pasting.": "粘贴前输入框草稿内容发生变化，为避免覆盖已暂停发送。",
    "Gemini is still running in the target conversation.": "目标会话仍在生成回复，请等待当前轮次完成后再发送。",
    "Finish or clear the unsent draft in Gemini first.": "目标会话输入框中存在未发送的草稿，请先发送或清空。",
    "This task already has a prompt in progress.": "当前会话已有正在进行中的请求，请等待完成或取消后再发。",
    "Gemini did not submit the prompt.": "未能确认消息已提交到 Gemini。",
    "Gemini turn stopped in Gemini Desktop.": "该轮回复已在 Gemini Desktop 中停止。",
    "T3 Code stopped waiting. Bridge will keep tracking the original Gemini task in the background.": "T3 Code 已停止等待，Bridge 将继续在后台跟踪原 Gemini 任务。",
    "Invalid request": "无效的 ACP 请求。",
    "Invalid params": "无效的请求参数。",
    "Open Gemini's main window before refreshing folders.": "刷新共享文件夹前请先打开 Gemini 主窗口。",
    "Review Gemini's open dialog before switching tasks.": "切换会话前请先处理 Gemini 中的弹窗。",
    "Waiting for other Gemini tasks before restarting.": "正在等待其他 Gemini 任务结束后再重启。",
    "Gemini did not accept the restart request.": "Gemini 未接受重启请求。",
    "Gemini did not finish quitting.": "Gemini 未在规定时间内完成退出。",
    "Gemini did not start after restarting.": "Gemini 重启后未能正常启动。",
    "This exact folder is no longer in Gemini's shared folder menu.": "该目录已不在 Gemini 的共享文件夹菜单中。",
    "Gemini did not select the exact shared folder.": "Gemini 未能选中指定的共享文件夹。",
    "Gemini did not close the shared folder menu.": "Gemini 未能关闭共享文件夹菜单。",
    "Bridge could not read the referenced messages from the local T3 Code history.": "Bridge 无法读取本机 T3 Code 历史引用消息。",
    "Gemini may have received the message. Check the original conversation before sending it again.": "Gemini 可能已收到该消息，请先查看原会话确认后再决定是否重发。",
    "Gemini did not expose the submitted task yet. Query this task ID.": "Gemini 尚未展示刚提交的任务，请稍后查询该任务状态。",
    "Bridge attempted to send, but could not verify the submitted turn. Query the same task ID.": "Bridge 已尝试发送但未能确认本轮是否落盘，请查询同一任务 ID 确认。",
    "Gemini did not expose the folder menu.": "Gemini 未展开共享文件夹菜单，请重试。",
    "Gemini did not expose the model selector.": "Gemini 未暴露模型选择器，请重试。",
    "Gemini did not select the requested model.": "Gemini 未能切换到指定模型，请重试。",
    "Gemini did not select the requested effort level.": "Gemini 未能切换到指定思考强度，请重试。",
    "Gemini did not expose the message history in time.": "读取 Gemini 历史消息超时，请重试。",
    "Could not capture the submission baseline before sending.": "发送前未能获取会话基线状态，已暂停发送，请重试。",
    "Gemini did not open the new conversation composer.": "Gemini 未能打开新对话输入框，请重试。",
    "Gemini did not enter the requested mode.": "Gemini 未能切换到目标对话模式，请重试。",
}

_ERROR_ZH_SUBSTRINGS = [
    ("Gemini has no accessible window", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("Gemini could not become the active app", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("Close Gemini's separate dialog", "请先关闭 Gemini 的独立弹窗或搜索浮窗，并将主窗口切到前台。"),
    ("accessibility permission", "缺少 macOS 辅助功能权限，请在系统设置中为 Gemini Desktop Bridge 授权。"),
    ("login_required", "Gemini 需要重新登录账号，请在 Gemini Desktop 中完成登录后重试。"),
    ("account_unavailable", "当前 Gemini 账号不可用，请检查 Gemini Desktop 登录状态。"),
    ("search_open", "Gemini 当前处于搜索浮窗状态，请关闭搜索栏后重试。"),
    ("window_unavailable", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("gemini_not_frontmost", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("gemini_dialog", "Gemini 当前有未关闭的弹窗，请处理后再继续。"),
    ("composer_missing", "未找到 Gemini 输入框，请确认主窗口已加载完成。"),
    ("send_button_missing", "未找到 Gemini 发送按钮，请检查输入框状态。"),
    ("model_unavailable", "请求的模型当前不可用，请在 Gemini 中检查可用模型列表。"),
    ("ui_deadline", "等待 Gemini 界面响应超时，请稍后重试。"),
    ("submission_cancelled", "本次发送已取消。"),
    ("helper_busy", "Bridge 正在处理其他桌面操作，请稍后重试。"),
]


def localize_error_zh(message):
    if not isinstance(message, str) or not message.strip():
        return "发生未知错误。"
    text = message.strip()
    if text in _ERROR_ZH_EXACT:
        return _ERROR_ZH_EXACT[text]
    m = re.match(r"^Gemini did not receive ([^.]+)\. (.+?) No reply exists for this turn\. Nothing was resent\.$", text)
    if m:
        tid, inner = m.group(1), localize_error_zh(m.group(2))
        return f"Gemini 未收到任务 {tid}：{inner} 本轮未生成回复，也未重复发送。"
    m = re.match(r"^Gemini returned AX error (-?\d+)\.$", text)
    if m:
        return f"Gemini 辅助功能接口返回错误码 {m.group(1)}，请检查窗口状态或重试。"
    m = re.match(r"^Attachment must be an existing regular file: (.+)$", text)
    if m:
        return f"附件必须是存在的普通文件：{m.group(1)}"
    m = re.match(r"^Gemini task ([^:]+): (.+)$", text)
    if m:
        tid, inner = m.group(1), localize_error_zh(m.group(2))
        return f"Gemini 任务 {tid} 异常：{inner}"
    for key, zh in _ERROR_ZH_SUBSTRINGS:
        if key in text:
            return zh
    return text
