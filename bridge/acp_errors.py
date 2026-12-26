"""ACP retryable error classification, minimal user-facing error whitelist, and 6-field diagnostic sink."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import threading

RETRYABLE_NOT_SUBMITTED_CODES = frozenset({
    "background_unavailable",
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
    "app_unresponsive",
    "daemon_restarting",
    "watchdog_restarting",
    "helper_busy",
    "submission_pending",
    "ui_deadline",
})

MAX_SUBMIT_TRANSIENT_RETRIES = 5

DIAGNOSTIC_LOG_PATH = Path.home() / "Library" / "Logs" / "gemini-desktop-bridge.diagnostics.jsonl"
DIAGNOSTIC_LOG_MAX_BYTES = 2 * 1024 * 1024
_DIAG_LOCK = threading.Lock()


def diagnostic_log_path(log_path: str | Path | None = None) -> Path:
    if log_path is not None:
        return Path(log_path).expanduser()
    env_path = os.environ.get("GEMINI_BRIDGE_DIAG_LOG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DIAGNOSTIC_LOG_PATH


def record_diagnostic(
    *,
    task_id: str = "",
    host_node: str = "",
    phase: str = "",
    code: str = "",
    recovery_action: str = "",
    detail: str = "",
    log_path: str | Path | None = None,
) -> dict:
    """Append a structured 6-field diagnostic record to the rotating JSONL sink."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task_id": str(task_id or ""),
        "host_node": str(host_node or socket.gethostname()),
        "phase": str(phase or ""),
        "code": str(code or ""),
        "recovery_action": str(recovery_action or ""),
    }
    if detail:
        entry["detail"] = str(detail).strip()[:240]
    path = diagnostic_log_path(log_path)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _DIAG_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > DIAGNOSTIC_LOG_MAX_BYTES:
                backup = path.with_suffix(path.suffix + ".1")
                with contextlib.suppress(OSError):
                    path.replace(backup)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass
    return entry


def read_recent_diagnostics(limit: int = 20, *, log_path: str | Path | None = None) -> list[dict]:
    """Read up to `limit` most recent diagnostic JSONL entries."""
    path = diagnostic_log_path(log_path)
    if not path.is_file():
        return []
    entries: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines[-max(1, int(limit)):]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                entries.append(parsed)
        except ValueError:
            continue
    return entries


HARD_BLOCKER_CODES = frozenset({
    "background_unavailable",
    "accessibility_required",
    "screen_locked",
    "gemini_dialog",
    "login_required",
    "account_unavailable",
    "quota_exhausted",
    "user_input_required",
    "submission_unconfirmed",
})

_HARD_BLOCKER_MESSAGES = {
    "background_unavailable": "免打扰窗口正在自动恢复专属虚拟屏。Bridge 会等待窗口空闲并自动重试，不会使用全局鼠标、键盘或剪贴板。若恢复窗口耗尽仍失败，再查看 Gemini Bridge 设置中的最近阻止原因。",
    "accessibility_required": "缺少 macOS 辅助功能权限，请在「系统设置 → 隐私与安全性 → 辅助功能」中授权后重试。",
    "screen_locked": "Mac 当前处于锁屏状态，请解锁屏幕后重试。",
    "gemini_dialog": "Gemini 弹出需要人工确认的系统或应用弹窗，请处理后重试。",
    "login_required": "Gemini 需要重新登录账号，请在 Gemini Desktop 中完成登录后重试。",
    "account_unavailable": "当前 Gemini 账号不可用，请检查 Gemini Desktop 登录状态。",
    "quota_exhausted": "Gemini 当前额度已达上限，请稍后再试或切换模型。",
    "user_input_required": "Gemini 正在等待你的交互输入，请查看提示并完成选择。",
    "submission_unconfirmed": "Gemini 可能已收到该消息，为避免重复发送已暂停；请先查看原会话或使用 /sync 确认。",
}

_HARD_BLOCKER_PATTERNS = (
    ("background_unavailable", ("background_unavailable", "免打扰模式已阻止")),
    ("accessibility_required", ("accessibility_required", "accessibility permission", "keyboard event permission", "辅助功能权限")),
    ("screen_locked", ("screen_locked", "screen is locked", "unlock the mac", "锁屏")),
    ("gemini_dialog", ("gemini_dialog", "open dialog", "file picker", "系统或应用弹窗", "未关闭的弹窗", "文件选择器")),
    ("login_required", ("login_required", "sign in to gemini", "please sign in", "重新登录账号")),
    ("account_unavailable", ("account_unavailable", "账号不可用")),
    ("quota_exhausted", ("quota_exhausted", "quota exceeded", "usage limit reached", "rate limit exceeded", "额度已达上限")),
    ("user_input_required", ("user_input_required", "waiting for your answer", "等待你的交互输入")),
    ("submission_unconfirmed", ("submission_unconfirmed", "may have received the message", "could not verify the submitted turn", "可能已收到该消息")),
)

_INTERNAL_NOISE_TOKENS = (
    "ax error",
    "helper_busy",
    "helper_timeout",
    "helper_exited_without_response",
    "helper_launch_failed",
    "helper_launch_uncertain",
    "composer_missing",
    "composer_changed",
    "composer_not_ready",
    "control_missing",
    "ax_control_unavailable",
    "daemon_restarting",
    "daemon_unavailable",
    "watchdog_restarting",
    "ui_deadline",
    "submission_baseline_unavailable",
    "history_read_timeout",
    "send_button_missing",
    "window_unavailable",
    "gemini_not_frontmost",
    "app_unresponsive",
    "gemini_main_window_not_focused",
    "model_selector_missing",
    "folder_menu_missing",
    "conversation_not_selected",
    "did not expose its window controls",
    "controls are unavailable",
    "desktop operation ran out of time",
    "did not finish the requested read in time",
)

GENERIC_TRANSIENT_USER_MESSAGE = (
    "Gemini Desktop 暂时未能响应，已自动重试但仍未恢复，请稍后重试或使用 /sync 检查状态。"
)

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
    "Clear the existing draft in Gemini composer before sending a Bridge task.": "Gemini 输入框中存在未发送的草稿，为避免覆盖已暂停发送；请先清空草稿后再试。",
    "Could not clear the existing draft in Gemini composer.": "无法自动清空 Gemini 输入框中的残留草稿，请先手动清空后再试。",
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
    "Mac screen is locked. Unlock the Mac and retry.": "Mac 当前处于锁屏状态，请解锁屏幕后重试。",
}

_ERROR_ZH_SUBSTRINGS = [
    ("screen_locked", "Mac 当前处于锁屏状态，请解锁屏幕后重试。"),
    ("Gemini has no accessible window", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("Gemini could not become the active app", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("Close Gemini's separate dialog", "请先关闭 Gemini 的独立弹窗或搜索浮窗，并将主窗口切到前台。"),
    ("accessibility permission", "缺少 macOS 辅助功能权限，请在系统设置中为 Gemini Desktop Bridge 授权。"),
    ("login_required", "Gemini 需要重新登录账号，请在 Gemini Desktop 中完成登录后重试。"),
    ("account_unavailable", "当前 Gemini 账号不可用，请检查 Gemini Desktop 登录状态。"),
    ("quota_exhausted", "Gemini 当前额度已达上限，请稍后再试或切换模型。"),
    ("search_open", "Gemini 当前处于搜索浮窗状态，请关闭搜索栏后重试。"),
    ("window_unavailable", "未找到可用的 Gemini 窗口，请确认 Mac 未锁屏且 Gemini 已打开。"),
    ("gemini_not_frontmost", "无法将 Gemini 切换到前台，请检查桌面状态后重试。"),
    ("gemini_dialog", "Gemini 当前有未关闭的弹窗，请处理后再继续。"),
    ("composer_missing", "未找到 Gemini 输入框，请确认主窗口已加载完成。"),
    ("send_button_missing", "未找到 Gemini 发送按钮，请检查输入框状态。"),
    ("model_unavailable", "请求的模型当前不可用，请在 Gemini 中检查可用模型列表。"),
    ("watchdog_restarting", "Gemini Desktop 正在自动重启恢复中，请稍后重试。"),
    ("ui_deadline", "等待 Gemini 界面响应超时，请稍后重试。"),
    ("submission_cancelled", "本次发送已取消。"),
    ("helper_busy", "Bridge 正在处理其他桌面操作，请稍后重试。"),
]


def detect_hard_blocker(message: str, *, code: str | None = None) -> str | None:
    """Return canonical hard-blocker code if the error requires direct user intervention."""
    if code and code in HARD_BLOCKER_CODES:
        return code
    lower = (message or "").lower()
    for blocker_code, tokens in _HARD_BLOCKER_PATTERNS:
        if any(tok in lower for tok in tokens):
            return blocker_code
    return None


def is_internal_noise_error(message: str, *, code: str | None = None) -> bool:
    """Return True if the error is an internal Bridge/AX/daemon technical failure."""
    if code and code in RETRYABLE_NOT_SUBMITTED_CODES:
        return True
    lower = (message or "").lower()
    return any(tok in lower for tok in _INTERNAL_NOISE_TOKENS)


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


def format_user_error(
    message: str,
    *,
    code: str | None = None,
    task_id: str = "",
    phase: str = "acp_error",
    record: bool = True,
    log_path: str | Path | None = None,
) -> str:
    """Apply the minimal user-facing error whitelist while sinking raw diagnostics."""
    raw = (message or "").strip()
    if not raw:
        return "发生未知错误。"
    blocker = detect_hard_blocker(raw, code=code)
    if blocker:
        if record:
            record_diagnostic(
                task_id=task_id,
                phase=phase,
                code=blocker,
                recovery_action="surface_hard_blocker",
                detail=raw,
                log_path=log_path,
            )
        return _HARD_BLOCKER_MESSAGES[blocker]
    if is_internal_noise_error(raw, code=code):
        if record:
            record_diagnostic(
                task_id=task_id,
                phase=phase,
                code=code or "internal_transient",
                recovery_action="suppress_internal_noise",
                detail=raw,
                log_path=log_path,
            )
        return GENERIC_TRANSIENT_USER_MESSAGE
    return localize_error_zh(raw)
