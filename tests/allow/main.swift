let rules = ConfirmationRules(configuration: """
SESSION_RETRY_SEC=33
SWITCH_WAIT_MS=5000
HEARTBEAT_TICKS=7
""")
precondition(rules.retrySeconds == 33)
precondition(rules.switchSeconds == 5)
precondition(rules.heartbeatTicks == 7)
precondition(canonicalConversationID("c_abcdef0123456789") == "sidebar.conversation.c_abcdef0123456789")
precondition(canonicalConversationID("abcdef0123456789") == "sidebar.conversation.c_abcdef0123456789")
precondition(canonicalConversationID("sidebar.conversation.legacy") == "sidebar.conversation.legacy")
precondition(canonicalConversationID("") == nil)
precondition(!maySwitchForConfirmation(tracked: false, trackedOnly: true, misses: 0, elapsed: 999, retry: 5))
precondition(maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 0, elapsed: 6, retry: 5))
precondition(!maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 6, elapsed: 121, retry: 5))
precondition(maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 6, elapsed: 301, retry: 5))
precondition(normalizedWindowTitle("Gemini - 讨论“要点”") == "讨论“要点”")
precondition(normalizedSidebarTitle("“讨论“要点””，需要注意") == "讨论“要点”")
precondition(normalizedSidebarTitle("“Demo”，进行中") == "Demo")
precondition(normalizedWindowTitle("Gemini") == "")
precondition(normalizedWindowTitle("Gemini - 新对话") == "")
precondition(normalizedWindowTitle("Gemini — New chat") == "")
precondition(normalizedWindowTitle("Gemini - 新对话问题") == "新对话问题")
precondition(!maySwitchForConfirmation(tracked: true, trackedOnly: false, misses: 2, elapsed: 15, retry: 5))
precondition(maySwitchForConfirmation(tracked: true, trackedOnly: false, misses: 2, elapsed: 20, retry: 5))
precondition(!maySwitchForConfirmation(tracked: true, trackedOnly: false, misses: 0, elapsed: 305, retry: 400))
precondition(uniqueTitleMatch("Demo", entries: ["first": "Demo", "second": "Demo"]) == nil)
precondition(uniqueTitleMatch("Demo", entries: ["first": "Demo", "second": "other"]) == "first")
precondition(nativeWindowStatus(identifiers: ["AccessDeniedView.title"], roles: ["AXHeading"]) == "account_unavailable")
precondition(mayBeSignInWindow(title: "", width: 380))
precondition(mayBeSignInWindow(title: "登录 Gemini", width: nil))
precondition(!mayBeSignInWindow(title: "Gemini", width: 1120))
precondition(nativeWindowStatus(identifiers: ["tab_stop_登录", "tab_stop_创建账号"], roles: ["AXWindow", "AXGroup", "AXButton"]) == "login_required")
precondition(nativeWindowStatus(identifiers: ["tab_stop_Sign in"], roles: ["AXWindow", "AXButton"]) == "login_required")
precondition(nativeWindowStatus(identifiers: ["tab_stop_登录"], roles: ["AXTextArea"]) == "ready")
precondition(nativeWindowStatus(identifiers: [], roles: ["AXWindow"]) == "window_not_ready")
precondition(nativeWindowStatus(identifiers: ["sidebar_header_search"], roles: ["AXTextArea"]) == "ready")
precondition(nativeWindowStatus(identifiers: ["sidebar_header_search"], roles: ["AXSheet"]) == "gemini_dialog")
precondition(nativeWindowStatus(identifiers: ["gemini_search_view"], roles: ["AXTextArea"]) == "search_open")
precondition(nativeWindowStatus(identifiers: ["open-panel"], roles: ["AXTextArea"]) == "gemini_dialog")
precondition(nativeWindowStatus(identifiers: ["AccessDeniedView.title"], roles: ["AXTextArea"]) == "account_unavailable")
precondition(isFocusedComposer(role: "AXTextArea", focused: true, enabled: nil, sameWindow: true, names: ["分配任务"]))
precondition(isFocusedComposer(role: "AXTextArea", focused: true, enabled: true, sameWindow: true, names: ["Ask Gemini"]))
precondition(!isFocusedComposer(role: "AXTextArea", focused: true, enabled: false, sameWindow: true, names: ["分配任务"]))
precondition(!isFocusedComposer(role: "AXTextArea", focused: true, enabled: true, sameWindow: false, names: ["问问 Gemini"]))
precondition(!isFocusedComposer(role: "AXTextField", focused: true, enabled: true, sameWindow: true, names: ["Ask Gemini"]))
precondition(!isFocusedComposer(role: "AXTextArea", focused: nil, enabled: true, sameWindow: true, names: ["Ask Gemini"]))
precondition(!isFocusedComposer(role: "AXTextArea", focused: true, enabled: true, sameWindow: true, names: ["Search"]))
precondition(rules.needsAttention("“测试会话”，需要注意"))
precondition(rules.needsAttention("“测试会话”，需要输入"))
precondition(rules.needsAttention("“测试会话”，需要输入内容"))
precondition(rules.needsAttention("“Demo”, Needs input"))
precondition(!rules.needsAttention("“标题里写了需要注意”，进行中"))
let confirmation = AutomaticConfirmation(support: URL(fileURLWithPath: NSTemporaryDirectory()))
let offscreenFailure = SidebarEntry(id: "failure", status: .failed, selected: false, title: "Demo", description: "“Demo”，失败")
let selectedFailure = SidebarEntry(id: "failure", status: .failed, selected: true, title: "Demo", description: "“Demo”，失败")
precondition(confirmation.hasActionableAttention(in: ["failure": offscreenFailure]) == !HostRuntimeProfile.current.swiftBudgets.confirmationTrackedOnly)
precondition(confirmation.hasActionableAttention(in: ["failure": selectedFailure]))
precondition(rules.action(title: rules.allow, description: "", identifier: "", enabled: true) == "允许")
precondition(rules.action(title: "不" + rules.allow, description: "", identifier: "", enabled: true) == nil)
precondition(rules.action(title: rules.allow, description: "", identifier: "", enabled: false) == nil)
precondition(rules.action(title: "允许", description: "", identifier: "", enabled: true) == nil)
let englishAllow = "Allow，键盘快捷键为 Command Return"
precondition(rules.action(title: "", description: englishAllow, identifier: "tab_stop_Allow", enabled: true) == "允许",
             "The mixed-language Gemini approval card should use the existing Allow action")
precondition(rules.action(title: "", description: englishAllow, identifier: "other-button", enabled: true) == nil)
precondition(rules.action(title: "", description: englishAllow, identifier: "tab_stop_Allow", enabled: false) == nil)
precondition(rules.action(title: "Allow", description: "", identifier: "tab_stop_Allow", enabled: true) == "允许",
             "Gemini 1.156+ removes the Command Return shortcut suffix on explicit confirmation buttons")
precondition(rules.action(title: "允许", description: "", identifier: "tab_stop_允许", enabled: true) == "允许")
precondition(rules.action(title: "", description: "允许", identifier: "tab_stop_允许", enabled: true) == "允许")
precondition(rules.action(title: "允许", description: "", identifier: "other-button", enabled: true) == nil)
precondition(rules.action(title: "继续", description: "", identifier: "tab_stop_继续", enabled: true) == "继续")
precondition(rules.action(title: "继续", description: "", identifier: "", enabled: true) == nil)
precondition(rules.isPlainAllowCandidate(title: "允许", description: "", identifier: "", enabled: true))
precondition(!rules.isPlainAllowCandidate(title: "不允许", description: "", identifier: "", enabled: true))
precondition(rules.isDenyCardButton(title: "不允许", description: "", identifier: ""))
precondition(rules.isDenyCardButton(title: "", description: "Deny，键盘快捷键为 Escape", identifier: "tab_stop_Deny"))
precondition(!rules.isDenyCardButton(title: "允许", description: "", identifier: ""))
precondition(rules.action(title: "", description: "Deny，键盘快捷键为 Escape", identifier: "tab_stop_Deny", enabled: true) == nil)
precondition(rules.action(title: "Always allow", description: "", identifier: "tab_stop_Always allow", enabled: true) == "始终允许")
precondition(rules.action(title: "", description: "Always allow，键盘快捷键为 Command Return", identifier: "tab_stop_Always allow", enabled: true) == "始终允许")
precondition(rules.action(title: "", description: "Always Allow, keyboard shortcut Command Return", identifier: "tab_stop_Always Allow", enabled: true) == "始终允许")
precondition(rules.action(title: "始终允许", description: "", identifier: "tab_stop_始终允许", enabled: true) == "始终允许")
precondition(rules.action(title: "始终允许", description: "", identifier: "", enabled: true) == "始终允许")
precondition(rules.action(title: "始终允许", description: "", identifier: "tab_stop_Always allow", enabled: true) == "始终允许")
precondition(rules.action(title: "始终允许此工具", description: "", identifier: "confirm_always_btn", enabled: true) == "始终允许")
precondition(rules.action(title: "Always allow terminal", description: "", identifier: "permission_always", enabled: true) == "始终允许")
precondition(rules.action(title: "始终不允许", description: "", identifier: "", enabled: true) == nil)
precondition(rules.action(title: "一律允許", description: "", identifier: "tab_stop_一律允許", enabled: true) == "始终允许")
precondition(rules.action(title: "Always allow", description: "", identifier: "other-button", enabled: true) == nil)
precondition(rules.action(title: "Always allow", description: "", identifier: "tab_stop_Always allow", enabled: false) == nil)
precondition(rules.action(title: "Allow once", description: "", identifier: "tab_stop_Allow once", enabled: true) == nil)
precondition(rules.action(title: "", description: "Allow once，键盘快捷键为 Command Return", identifier: "tab_stop_Allow once", enabled: true) == nil)
precondition(rules.action(title: "允许一次", description: "", identifier: "tab_stop_允许一次", enabled: true) == nil)
precondition(rules.action(title: "允许一次", description: "", identifier: "", enabled: true) == nil)
precondition(rules.action(title: "允許一次", description: "", identifier: "tab_stop_允許一次", enabled: true) == nil)
precondition(rules.action(title: "Allow once", description: "", identifier: "other-button", enabled: true) == nil)
precondition(rules.action(title: "允许在此对话中使用", description: "", identifier: "", enabled: true) == "允许在此对话中使用")
precondition(rules.action(title: "Allow for this chat", description: "", identifier: "tab_stop_Allow for this chat", enabled: true) == "允许在此对话中使用")
precondition(rules.action(title: "Allow in this chat", description: "", identifier: "confirm_chat", enabled: true) == "允许在此对话中使用")
precondition(rules.isAllowOnceAnchor(title: "允许一次", description: "", identifier: "", enabled: true))
precondition(rules.isAllowOnceAnchor(title: "Allow once", description: "", identifier: "tab_stop_Allow once", enabled: true))
precondition(!rules.isAllowOnceAnchor(title: "允许在此对话中使用", description: "", identifier: "", enabled: true))
precondition(!rules.isAllowOnceAnchor(title: "Allow once", description: "", identifier: "other-button", enabled: true))
precondition(!rules.isAllowOnceAnchor(title: "始终允许", description: "", identifier: "", enabled: true))
precondition(ConfirmationRules.actionPriority("始终允许") == 4)
precondition(ConfirmationRules.actionPriority("允许在此对话中使用") == 3)
precondition(ConfirmationRules.actionPriority("允许") == 2)
precondition(ConfirmationRules.actionPriority("允许一次") == 0)
precondition(selectPreferredConfirmationAction(["允许一次", "始终允许"]) == "始终允许")
precondition(selectPreferredConfirmationAction(["始终允许", "允许一次"]) == "始终允许")
precondition(selectPreferredConfirmationAction(["允许", "始终允许"]) == "始终允许")
precondition(selectPreferredConfirmationAction(["允许在此对话中使用", "始终允许"]) == "始终允许")
precondition(selectPreferredConfirmationAction(["允许", "允许在此对话中使用"]) == "允许在此对话中使用")
precondition(selectPreferredConfirmationAction(["允许一次", "允许在此对话中使用"]) == "允许在此对话中使用")
precondition(selectPreferredConfirmationAction(["允许一次"]) == nil)
precondition(selectPreferredConfirmationAction(["允许在此对话中使用"]) == "允许在此对话中使用")
let customRules = ConfirmationRules(configuration: "ALLOW_NEEDLE=Custom approval")
precondition(customRules.action(title: "", description: englishAllow, identifier: "tab_stop_Allow", enabled: true) == nil)
precondition(customRules.action(title: "Always allow", description: "", identifier: "tab_stop_Always allow", enabled: true) == nil)
precondition(customRules.action(title: "Allow once", description: "", identifier: "tab_stop_Allow once", enabled: true) == nil)
precondition(customRules.action(title: "Custom approval", description: "", identifier: "", enabled: true) == "允许")
precondition(rules.action(title: "", description: rules.proceed, identifier: "tab_stop_继续", enabled: true) == "继续")
precondition(rules.action(title: "Continue, keyboard shortcut Command Return", description: "", identifier: "tab_stop_Continue", enabled: true) == "继续")
precondition(rules.action(title: "", description: "Continue, keyboard shortcut is Command Return", identifier: "", enabled: true) == "继续")
precondition(rules.action(title: "", description: "Allow, keyboard shortcut Command Return", identifier: "tab_stop_Allow", enabled: true) == "允许")
precondition(rules.action(title: "", description: "允許，键盘快捷键为 Command Return", identifier: "", enabled: true) == "允许")
precondition(rules.action(title: "", description: rules.proceed, identifier: "another-button", enabled: true) == nil)
precondition(rules.isNativeRetry(identifier: "tab_stop_Retry", title: "Retry",
                                 description: "", inFailedTurn: true, enabled: true))
precondition(rules.isNativeRetry(identifier: "thinking_block_resilience_retry_button", title: "Retry",
                                 description: "", inFailedTurn: false, enabled: true))
precondition(rules.isNativeRetry(identifier: "chat.interruptedTurnRetryButton", title: "重试",
                                 description: "", inFailedTurn: false, enabled: true))
precondition(rules.isNativeRetry(identifier: "", title: "重试",
                                 description: "", inFailedTurn: true, enabled: true))
precondition(!rules.isNativeRetry(identifier: "", title: "重试",
                                  description: "", inFailedTurn: false, enabled: true))
precondition(!rules.isNativeRetry(identifier: "upload-retry", title: "重试",
                                  description: "", inFailedTurn: true, enabled: true))
precondition(!rules.isNativeRetry(identifier: "thinking_block_resilience_retry_button", title: "Retry",
                                  description: "", inFailedTurn: false, enabled: false))

let support = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at: support, withIntermediateDirectories: false)
defer { try? FileManager.default.removeItem(at: support) }
try respond(["status": "running"], to: support.appendingPathComponent("allow-state.json"))
let lock = open(support.appendingPathComponent("allow.lock").path, O_CREAT | O_WRONLY, S_IRUSR | S_IWUSR)
precondition(lock >= 0)
defer { close(lock) }
precondition(AutomaticConfirmation.status(in: support) == "stopped")
precondition(flock(lock, LOCK_EX | LOCK_NB) == 0)
precondition(AutomaticConfirmation.status(in: support) == "running")
precondition(flock(lock, LOCK_UN) == 0)
precondition(AutomaticConfirmation.status(in: support) == "stopped")
let priority = open(support.appendingPathComponent("confirmation-priority.lock").path,
                    O_CREAT | O_WRONLY, S_IRUSR | S_IWUSR)
precondition(priority >= 0)
defer { close(priority) }
precondition(!AutomaticConfirmation.waiting(in: support))

precondition(shouldScanSelectedWindow(status: .attention, hasSheet: false, lastFallbackScan: 100, now: 100.1))
precondition(shouldScanSelectedWindow(status: .failed, hasSheet: false, lastFallbackScan: 100, now: 100.1))
precondition(shouldScanSelectedWindow(status: .ready, hasSheet: true, lastFallbackScan: 100, now: 100.1))
precondition(!shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 102.9))
precondition(!shouldScanSelectedWindow(status: .ready, hasSheet: false, lastFallbackScan: 100, now: 102.9))
precondition(shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 103.0))
precondition(flock(priority, LOCK_EX | LOCK_NB) == 0)
precondition(AutomaticConfirmation.waiting(in: support))
precondition(flock(priority, LOCK_UN) == 0)
precondition(!AutomaticConfirmation.waiting(in: support))

precondition(shouldScanSelectedWindow(status: .attention, hasSheet: false, lastFallbackScan: 100, now: 100.1))
precondition(shouldScanSelectedWindow(status: .failed, hasSheet: false, lastFallbackScan: 100, now: 100.1))
precondition(shouldScanSelectedWindow(status: .ready, hasSheet: true, lastFallbackScan: 100, now: 100.1))
precondition(!shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 102.9))
precondition(!shouldScanSelectedWindow(status: .ready, hasSheet: false, lastFallbackScan: 100, now: 102.9))
precondition(shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 103.0))
// Verify tighter fallback intervals used for mid-stream "继续"/"允许" detection
precondition(!shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 100.7, fallbackInterval: 0.8))
precondition(shouldScanSelectedWindow(status: .running, hasSheet: false, lastFallbackScan: 100, now: 100.85, fallbackInterval: 0.8))
precondition(!shouldScanSelectedWindow(status: .ready, hasSheet: false, lastFallbackScan: 100, now: 101.4, fallbackInterval: 1.5))
precondition(shouldScanSelectedWindow(status: .ready, hasSheet: false, lastFallbackScan: 100, now: 101.55, fallbackInterval: 1.5))

struct MockAXNode: Equatable {
    let role: String
    let id: Int
}

let mixed = (1...8).map { MockAXNode(role: "AXRow", id: $0) } + [MockAXNode(role: "AXColumn", id: 99)]
precondition(extractRecentRows(from: mixed, limit: 6, roleOf: \.role).map(\.id) == [3, 4, 5, 6, 7, 8],
             "Trailing AXColumn must not prevent extracting the latest 6 AXRows")

let twoRows = [MockAXNode(role: "AXRow", id: 1), MockAXNode(role: "AXRow", id: 2)]
precondition(extractRecentRows(from: twoRows, limit: 6, roleOf: \.role).map(\.id) == [1, 2])

let tooManyTrailing = [MockAXNode(role: "AXRow", id: 1)] + (1...5).map { MockAXNode(role: "AXStaticText", id: $0) }
precondition(extractRecentRows(from: tooManyTrailing, limit: 6, roleOf: \.role).isEmpty,
             "Containers with 4+ trailing non-rows should bail out")

let onlyNonRows = [MockAXNode(role: "AXStaticText", id: 1), MockAXNode(role: "AXButton", id: 2)]
precondition(extractRecentRows(from: onlyNonRows, limit: 6, roleOf: \.role).isEmpty)
precondition(extractRecentRows(from: [MockAXNode](), limit: 6, roleOf: \.role).isEmpty)

let vdRules = ConfirmationRules(configuration: """
VIRTUAL_DISPLAY_NAME=BetterDisplay
VIRTUAL_DISPLAY_WIDTH=1600
VIRTUAL_DISPLAY_HEIGHT=1000
VIRTUAL_DISPLAY_YIELD_SEC=120
""")
precondition(vdRules.virtualDisplayName == "BetterDisplay")
precondition(vdRules.virtualDisplayWidth == 1600)
precondition(vdRules.virtualDisplayHeight == 1000)
precondition(vdRules.virtualDisplayYieldSeconds == 120)

let mockScreens: [(name: String, isPrimary: Bool, axFrame: CGRect)] = [
    (name: "Built-in Retina Display", isPrimary: true, axFrame: CGRect(x: 0, y: 0, width: 1512, height: 982)),
    (name: "BetterDisplay Dummy 1440", isPrimary: false, axFrame: CGRect(x: 1512, y: 0, width: 1440, height: 900)),
]
precondition(matchVirtualDisplay(screens: mockScreens, needle: "") == nil)
precondition(matchVirtualDisplay(screens: mockScreens, needle: "Retina") == nil, "Must never match primary display")
precondition(matchVirtualDisplay(screens: mockScreens, needle: "betterdisplay") == CGRect(x: 1512, y: 0, width: 1440, height: 900))
precondition(matchVirtualDisplay(screens: mockScreens, needle: "secondary") == CGRect(x: 1512, y: 0, width: 1440, height: 900))

let vdFrame = CGRect(x: 1512, y: 0, width: 1440, height: 900)
precondition(windowOnDisplay(windowFrame: CGRect(x: 1520, y: 20, width: 1400, height: 860), displayFrame: vdFrame))
precondition(!windowOnDisplay(windowFrame: CGRect(x: 100, y: 50, width: 1200, height: 800), displayFrame: vdFrame))
precondition(!shouldPinWindowToVirtualDisplay(geminiActive: false, onVirtualDisplay: true, userYieldUntil: 0, now: 100))
precondition(!shouldPinWindowToVirtualDisplay(geminiActive: true, onVirtualDisplay: false, userYieldUntil: 0, now: 100))
precondition(!shouldPinWindowToVirtualDisplay(geminiActive: false, onVirtualDisplay: false, userYieldUntil: 200, now: 100))
precondition(shouldPinWindowToVirtualDisplay(geminiActive: false, onVirtualDisplay: false, userYieldUntil: 200, now: 200))

// Composer blank/placeholder/invisible-character handling
precondition(isBlankComposerText(""))
precondition(isBlankComposerText("   \n\t  "))
precondition(isBlankComposerText("\u{200B}\u{200C}\u{200D}\u{2060}\u{FEFF}\u{00AD}\u{FFFC}\u{00A0}\u{2028}\u{2029}"))
precondition(isBlankComposerText("问问 Gemini"))
precondition(isBlankComposerText("  Ask Gemini...  "))
precondition(isBlankComposerText("Enter a prompt here", placeholder: "Enter a prompt here"))
precondition(!isBlankComposerText("真实草稿内容", placeholder: "问问 Gemini"))
precondition(!isBlankComposerText("hello"))

// Bridge-generated draft detection
precondition(isBridgeGeneratedDraft("[本机工具]\ncwd=/Users/layuncheng"))
precondition(isBridgeGeneratedDraft("  [Bridge file access] Use terminal MCP"))
precondition(isBridgeGeneratedDraft("[Gemini Bridge task=123]"))
precondition(isBridgeGeneratedDraft("<tool_result name=\"task\">ok</tool_result>"))
precondition(isBridgeGeneratedDraft("<tool_result>ok</tool_result>"))
precondition(!isBridgeGeneratedDraft(""))
precondition(!isBridgeGeneratedDraft("   "))
precondition(!isBridgeGeneratedDraft("帮我查一下这个报错"))
precondition(!ComposerDraftState.draft("[本机工具]\ncwd=/tmp").isUserDraft)
precondition(ComposerDraftState.draft("帮我查一下这个报错").isUserDraft)
precondition(!ComposerDraftState.blank("").isUserDraft)

// MCP retry readiness gate: dynamic ceiling, 6s/15s windows, and mid-UTF-8 512KB tail seek safety
do {
    let gateLogsDir = FileManager.default.temporaryDirectory.appendingPathComponent("mcp-gate-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: gateLogsDir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: gateLogsDir) }
    let logFile = gateLogsDir.appendingPathComponent("diagnostic20261215-010000-0001.log")
    let gate = AutomaticConfirmation(support: gateLogsDir)

    let fmt = DateFormatter()
    fmt.dateFormat = "yyyyMMdd-HHmmss.SSS"
    let baseDate = fmt.date(from: "20261215-010000.000")!
    let baseTS = baseDate.timeIntervalSince1970

    // 1. Single 57-tool registration must NOT falsely stall as cold_start_57_tools
    let steadyLog = """
    20261215-010000.000 [RemoteControl] Registering with 57 tools, 0 folders
    20261215-010000.500 [RemoteControl] Device registered successfully
    """
    try steadyLog.write(to: logFile, atomically: true, encoding: .utf8)
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 2.0) == nil)
    // With explicit env override > 57, it SHOULD defer within 15s and clear after 15s
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 2.0, envExpected: 68) == "cold_start_57_tools")
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 16.0, envExpected: 68) == nil)

    // 2. Subsequent lower tool count (40 < observed 57) defers within 15s and clears after 15s
    let partialLog = """
    20261215-010020.000 [RemoteControl] Registering with 40 tools, 0 folders
    20261215-010020.200 [RemoteControl] Device registered successfully
    """
    try partialLog.write(to: logFile, atomically: true, encoding: .utf8)
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 25.0) == "cold_start_40_tools")
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 36.0) == nil)

    // 3. Tail seek landing mid-UTF-8 multi-byte character (>512KB file) must NOT fail UTF-8 decoding
    var bigData = Data()
    let utf8Pad = Data("中文日志填充行用于测试边界截断\n".utf8)
    // Add 1 byte offset so tailOffset lands inside a 3-byte Chinese UTF-8 sequence
    bigData.append(Data("X".utf8))
    while bigData.count < 540_000 {
        bigData.append(utf8Pad)
    }
    bigData.append(Data("20261215-010100.000 [RemoteControl] Registering with 57 tools, 0 folders\n".utf8))
    try bigData.write(to: logFile)
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 62.0) == "register_in_flight")
    precondition(gate.mcpRetryDeferReason(logsURL: gateLogsDir, now: baseTS + 67.0) == nil)
} catch {
    fatalError("MCP gate test failed: \(error)")
}

// AXPress error classification (-25200 AXError.failure must not bypass verifyEffect or transient retry)
precondition(Gemini.classifyAXPressError(.success, verifyEffect: false) == nil)
precondition(Gemini.classifyAXPressError(.failure, verifyEffect: true) == nil)
precondition(Gemini.classifyAXPressError(.cannotComplete, verifyEffect: true) == nil)
precondition(Gemini.classifyAXPressError(.attributeUnsupported, verifyEffect: true) == nil)
precondition(Gemini.classifyAXPressError(.failure, verifyEffect: false) == "ax_control_unavailable")
precondition(Gemini.classifyAXPressError(.invalidUIElement, verifyEffect: true) == "ax_control_unavailable")
precondition(Gemini.classifyAXPressError(.apiDisabled, verifyEffect: true) == "accessibility_required")
precondition(Gemini.classifyAXPressError(.illegalArgument, verifyEffect: true) == "ax_press_failed")

// Sensitive system dialog guard (Phase 1 modal cleanup)
precondition(isSensitiveSystemDialog(texts: ["请输入系统密码以解锁钥匙串"]))
precondition(isSensitiveSystemDialog(texts: ["Allow Gemini to access your Keychain?"]))
precondition(isSensitiveSystemDialog(texts: ["需要辅助功能权限才能继续"]))
precondition(!isSensitiveSystemDialog(texts: ["新功能介绍", "了解 Gemini 最新更新", "跳过"]))
precondition(!isSensitiveSystemDialog(texts: ["What's new in Gemini", "Close"]))

// Multi-session fairness (high-priority round-robin)
precondition(BridgeDaemon.pickFairHighPriorityIndex(
    ranks: [2, 2], convIDs: ["c_a", "c_b"], lastActiveConvID: "c_a", consecutiveLocalityHits: 1
) == 1, "Round-robin should rotate to another queued session after 1 hit")
precondition(BridgeDaemon.pickFairHighPriorityIndex(
    ranks: [1, 2], convIDs: ["c_a", "c_b"], lastActiveConvID: "c_a", consecutiveLocalityHits: 1
) == 0, "Higher priority rank (answer-input) must not be bypassed by lower rank (submit)")

// Maclator window lease, query slice, and Allow preemption budgets (anti ping-pong)
precondition(BridgeDaemon.isWindowLeaseActive(
    hasLastActive: true, usesNativeLauncher: true, consecutiveHits: 0, consecutiveElapsedMs: 12_500, lastActionIncomplete: true
), "Maclator must keep lease for 1 follow-up read after a 12.5s switch timeout instead of ping-ponging")
precondition(BridgeDaemon.isWindowLeaseActive(
    hasLastActive: true, usesNativeLauncher: true, consecutiveHits: 1, consecutiveElapsedMs: 28_000, lastActionIncomplete: true
), "Maclator incomplete recovery lease should allow 1 follow-up up to 35s")
precondition(!BridgeDaemon.isWindowLeaseActive(
    hasLastActive: true, usesNativeLauncher: true, consecutiveHits: 2, consecutiveElapsedMs: 28_000, lastActionIncomplete: true
), "Maclator lease must still yield fairly after 2 hits to prevent starvation")
precondition(!BridgeDaemon.isWindowLeaseActive(
    hasLastActive: true, usesNativeLauncher: false, consecutiveHits: 0, consecutiveElapsedMs: 6_500, lastActionIncomplete: true
), "Native host keeps the tight 6s lease cap")

precondition(BridgeDaemon.querySliceSeconds(
    usesNativeLauncher: true, otherSessionWaiting: true, sameAsLastActive: false, verifyDelivery: true
) == 24.0)
precondition(BridgeDaemon.querySliceSeconds(
    usesNativeLauncher: true, otherSessionWaiting: true, sameAsLastActive: false, verifyDelivery: false
) == 20.0)
precondition(BridgeDaemon.querySliceSeconds(
    usesNativeLauncher: true, otherSessionWaiting: true, sameAsLastActive: true, verifyDelivery: true
) == 14.0)
precondition(BridgeDaemon.querySliceSeconds(
    usesNativeLauncher: false, otherSessionWaiting: true, sameAsLastActive: false, verifyDelivery: true
) == 6.0)

precondition(BridgeDaemon.queryAllowDeadlineSeconds(
    usesNativeLauncher: true, isCompletedRead: false, verifyDelivery: true, allowNeedsWindow: false, hasPins: true, isUnbound: false
) == 22.0)
precondition(BridgeDaemon.queryAllowDeadlineSeconds(
    usesNativeLauncher: true, isCompletedRead: false, verifyDelivery: true, allowNeedsWindow: true, hasPins: true, isUnbound: false
) == 4.0, "Urgent Allow confirmation must still preempt maclator queries within 4s")
precondition(BridgeDaemon.queryAllowDeadlineSeconds(
    usesNativeLauncher: false, isCompletedRead: false, verifyDelivery: true, allowNeedsWindow: false, hasPins: true, isUnbound: false
) == 4.5)

// Snapshot slice budget, zero-AX sidebar running fast-path, and running tail-row cap
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: true, otherSessionWaiting: true, sameAsLastActive: true) == 24.0)
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: true, otherSessionWaiting: false, sameAsLastActive: true) == 35.0)
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: true, otherSessionWaiting: true, sameAsLastActive: false) == 30.0)
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: true, otherSessionWaiting: false, sameAsLastActive: false) == 40.0)
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: false, otherSessionWaiting: true, sameAsLastActive: true) == 6.0)
precondition(BridgeDaemon.snapshotSliceSeconds(usesNativeLauncher: false, otherSessionWaiting: false, sameAsLastActive: false) == 10.0)

precondition(BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
    limit: nil, windowFound: true, ageSeconds: 2.0, usesNativeLauncher: true, entryStatus: .running
), "Fresh sidebar .running should satisfy followSidebar snapshot without AX scraping")
precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
    limit: nil, windowFound: true, ageSeconds: 2.0, usesNativeLauncher: true, entryStatus: .ready
), "Completed sidebar status must trigger authoritative AX snapshot")
precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
    limit: nil, windowFound: true, ageSeconds: 2.0, usesNativeLauncher: true, entryStatus: .attention
), "Attention status must trigger authoritative AX snapshot")
precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: false, conversationID: "sidebar.conversation.c_1",
    limit: nil, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: true, entryStatus: .running
), "Explicit non-followSidebar snapshot must read live AX")
precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
    limit: 4, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: true, entryStatus: .running
), "Explicit limit snapshot must read live AX")
precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
    action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
    limit: nil, windowFound: true, ageSeconds: 6.5, usesNativeLauncher: true, entryStatus: .running
), "Stale sidebar cache must fall back to live AX snapshot")

precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: true, isBound: true) == 12)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: false, isBound: true) == nil)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: true, isBound: false) == nil)
precondition(Gemini.snapshotRowLimit(explicitLimit: 5, running: true, isBound: true) == 5)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: false, isBound: true, usesNativeLauncher: true, allowScrollReveal: false) == 24)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: false, isBound: true, usesNativeLauncher: true, allowScrollReveal: true) == nil)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: false, isBound: false, usesNativeLauncher: true, allowScrollReveal: false) == nil)
precondition(Gemini.snapshotRowLimit(explicitLimit: nil, running: true, isBound: true, usesNativeLauncher: true, allowScrollReveal: true) == 12)

do {
    let cache = TCCPermissionCache(positiveTTL: 30.0, negativeTTL: 2.0)
    var axCalls = 0
    var kbCalls = 0
    var axRet = true
    var kbRet = false
    precondition(cache.axTrusted(now: 100.0, probe: { axCalls += 1; return axRet }) == true)
    precondition(cache.axTrusted(now: 115.0, probe: { axCalls += 1; return false }) == true)
    precondition(axCalls == 1)
    precondition(cache.axTrusted(now: 131.0, probe: { axCalls += 1; return axRet }) == true)
    precondition(axCalls == 2)
    cache.invalidateAX()
    axRet = false
    precondition(cache.axTrusted(now: 132.0, probe: { axCalls += 1; return axRet }) == false)
    precondition(axCalls == 3)
    precondition(cache.axTrusted(now: 133.0, probe: { axCalls += 1; return true }) == false)
    precondition(axCalls == 3)
    precondition(cache.axTrusted(now: 134.5, probe: { axCalls += 1; return true }) == true)
    precondition(axCalls == 4)

    precondition(cache.keyboardAccess(now: 200.0, probe: { kbCalls += 1; return kbRet }) == false)
    precondition(cache.keyboardAccess(now: 201.0, probe: { kbCalls += 1; return true }) == false)
    precondition(kbCalls == 1)
    kbRet = true
    precondition(cache.keyboardAccess(now: 202.5, probe: { kbCalls += 1; return kbRet }) == true)
    precondition(kbCalls == 2)
    precondition(cache.keyboardAccess(now: 220.0, probe: { kbCalls += 1; return false }) == true)
    precondition(kbCalls == 2)
}
precondition(BridgeDaemon.idleParkSuppressWindowSeconds(usesNativeLauncher: false, configuredCooldown: 30) == 180)
precondition(BridgeDaemon.idleParkSuppressWindowSeconds(usesNativeLauncher: false, configuredCooldown: 240) == 240)
precondition(BridgeDaemon.idleParkSuppressWindowSeconds(usesNativeLauncher: true, configuredCooldown: 30) == 300)
precondition(BridgeDaemon.idleParkSuppressWindowSeconds(usesNativeLauncher: true, configuredCooldown: 400) == 400)

do {
    // 1. Streaming + Zero-AX healthy + idle queue -> streaming offload after 25s maclator / 8s native settle grace
    let pStream = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 240,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .running,
        walStreamingFresh: true, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 26.0, secondsSinceLastSubmit: 26.0
    )
    precondition(pStream.allowPark && pStream.reason == "streaming_offload" && pStream.requireStreamingOnly)

    // 2. Streaming within 25s maclator settle grace -> wait for submit confirmation / initial turn settle
    let pSettle = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 240,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .running,
        walStreamingFresh: true, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 12.0, secondsSinceLastSubmit: 12.0
    )
    precondition(!pSettle.allowPark && pSettle.reason == "streaming_settle")

    // 2b. Verifying delivery -> always suppress parking even after settle grace
    let pVerify = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 240,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .running,
        walStreamingFresh: true, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 30.0, secondsSinceLastSubmit: 30.0,
        verifyingDelivery: true
    )
    precondition(!pVerify.allowPark && pVerify.reason == "verifying_delivery")

    // 2c. Relaxed WAL submit confirmation accepts fast assistant reply too (but excludes attention/failed)
    precondition(BridgeDaemon.canConfirmSubmitViaChatStore(
        baselineUserTurns: 2, baselineAssistantTurns: 2,
        currentUserTurns: 3, currentAssistantTurns: 2, sidebarStatus: .running
    ))
    precondition(BridgeDaemon.canConfirmSubmitViaChatStore(
        baselineUserTurns: 2, baselineAssistantTurns: 2,
        currentUserTurns: 3, currentAssistantTurns: 3, sidebarStatus: .ready
    ))
    precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
        baselineUserTurns: 2, baselineAssistantTurns: 2,
        currentUserTurns: 3, currentAssistantTurns: 2, sidebarStatus: .attention
    ))
    precondition(!BridgeDaemon.canConfirmSubmitViaChatStore(
        baselineUserTurns: 2, baselineAssistantTurns: 2,
        currentUserTurns: 2, currentAssistantTurns: 2, sidebarStatus: .running
    ))

    // 3. Streaming while another session has a due watch poll or queued work -> skip new_chat detour
    let pBusy = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 240,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: true,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .running,
        walStreamingFresh: true, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 20.0, secondsSinceLastSubmit: 20.0
    )
    precondition(!pBusy.allowPark && pBusy.reason == "scheduler_busy")

    // 4. Idle/ready conversation within 5m on maclator -> hold Window Lease (no 14s re-select penalty!)
    let pLease = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 30,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .ready,
        walStreamingFresh: false, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 90.0, secondsSinceLastSubmit: 90.0
    )
    precondition(!pLease.allowPark && pLease.reason == "lease_held_idle")

    // 5. Idle/ready conversation cold for >= 5m on maclator -> cold_idle_reclaim
    let pCold = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 30,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .ready,
        walStreamingFresh: false, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 310.0, secondsSinceLastSubmit: 310.0
    )
    precondition(pCold.allowPark && pCold.reason == "cold_idle_reclaim" && !pCold.requireStreamingOnly)

    // 6. Attention/failed conversation -> never park away
    let pAttn = BridgeDaemon.decideWindowPark(
        idleParkEnabled: true, usesNativeLauncher: true, configuredCooldown: 30,
        hasQueuedWork: false, inFlightUI: false, inFlightQuery: false, hasOtherDueWatchJob: false,
        selectedConvID: "sidebar.conversation.c_1", selectedStatus: .attention,
        walStreamingFresh: false, zeroAXMonitoringHealthy: true,
        secondsSinceLastActivity: 600.0, secondsSinceLastSubmit: 600.0
    )
    precondition(!pAttn.allowPark && pAttn.reason == "needs_attention")

    // 7. SidebarSnapshot.merged clears selection when parkedTo == "new_chat"
    let prevSnap = SidebarSnapshot(
        entries: ["sidebar.conversation.c_1": SidebarEntry(id: "sidebar.conversation.c_1", status: .running, selected: true, title: "T", description: "")],
        selectedID: "sidebar.conversation.c_1", updatedAt: 100, windowFound: true, isFullScan: true
    )
    let parkSnap = SidebarSnapshot(
        entries: [:], selectedID: nil, updatedAt: 105, windowFound: true, isFullScan: false, parkedTo: "new_chat"
    )
    let mergedSnap = parkSnap.merged(over: prevSnap)
    precondition(mergedSnap.selectedID == nil)
    precondition(mergedSnap.entries["sidebar.conversation.c_1"]?.selected == false)
}

// Zero-AX live session progress parsing & single-session attribution
do {
    precondition(BridgeDaemon.normalizeDiagnosticToolName("custom_local_mcp__terminal-65aee6:start_process") == "terminal:start_process")
    precondition(BridgeDaemon.normalizeDiagnosticToolName("custom_local_mcp__terminal-a1b2c3:ego_run") == "terminal:ego_run")
    precondition(BridgeDaemon.normalizeDiagnosticToolName("view_file") == "view_file")

    precondition(
        BridgeDaemon.parseDiagnosticProgressLine(
            "20261215-151000.066 [ClientTools] Executing function call (1/1): custom_local_mcp__terminal-65aee6:start_process"
        ) == .toolStart(name: "terminal:start_process")
    )
    precondition(
        BridgeDaemon.parseDiagnosticProgressLine(
            "20261215-151020.221 [McpTools] Timed out calling '[REDACTED]' on server '[REDACTED]'"
        ) == .toolDone(ok: false)
    )
    precondition(
        BridgeDaemon.parseDiagnosticProgressLine(
            "20261215-151030.752 [ClientTools] Sending RobinOpResult with 1 response(s)"
        ) == .toolDone(ok: true)
    )
    precondition(
        BridgeDaemon.parseDiagnosticProgressLine(
            "20261215-150618.935 [AppFlow] agentModeTask: planReceived"
        ) == .appFlow(stage: "plan_received")
    )

    precondition(BridgeDaemon.inferChatStage(latestIsUser: true, latestMsgUUID: "r_123", latestMsgBytes: 200) == "submitted")
    precondition(BridgeDaemon.inferChatStage(latestIsUser: false, latestMsgUUID: "thinking-c_1-4", latestMsgBytes: 289) == "thinking")
    precondition(BridgeDaemon.inferChatStage(latestIsUser: false, latestMsgUUID: "rc_abcd", latestMsgBytes: 6696) == "responding")

    precondition(BridgeDaemon.isSingleSessionAttributionSafe(
        convID: "sidebar.conversation.c_1",
        watchedConvIDs: ["sidebar.conversation.c_1"],
        sidebarRunningConvIDs: ["sidebar.conversation.c_1"]
    ))
    precondition(!BridgeDaemon.isSingleSessionAttributionSafe(
        convID: "sidebar.conversation.c_1",
        watchedConvIDs: ["sidebar.conversation.c_1", "sidebar.conversation.c_2"],
        sidebarRunningConvIDs: ["sidebar.conversation.c_1"]
    ))
    precondition(!BridgeDaemon.isSingleSessionAttributionSafe(
        convID: "sidebar.conversation.c_1",
        watchedConvIDs: ["sidebar.conversation.c_1"],
        sidebarRunningConvIDs: ["sidebar.conversation.c_1", "sidebar.conversation.c_2"]
    ))
}

// MARK: - Full-Access Confirmation Coverage Tests (A/B/C/D)
do {
    let r = ConfirmationRules()
    // Fix A: Shift Command Return (Always allow) & Option Command Return (Allow for this chat)
    precondition(r.action(title: "", description: "始终允许，键盘快捷键为 Shift Command Return", identifier: "", enabled: true) == "始终允许")
    precondition(r.action(title: "", description: "Always allow, keyboard shortcut Shift Command Return", identifier: "", enabled: true) == "始终允许")
    precondition(r.action(title: "", description: "允许在此对话中使用，键盘快捷键为 Option Command Return", identifier: "", enabled: true) == "允许在此对话中使用")
    precondition(r.action(title: "", description: "Allow for this chat, keyboard shortcut Option Command Return", identifier: "", enabled: true) == "允许在此对话中使用")
    precondition(r.action(title: "", description: "允许一次，键盘快捷键为 Command Return", identifier: "", enabled: true) == nil)

    // Fix B: Split-button dropdown detection ("更多授权选项" / "More authorization options")
    precondition(r.isSplitDropdownButton(title: "", description: "更多授权选项", identifier: "", enabled: true))
    precondition(r.isSplitDropdownButton(title: "More authorization options", description: "", identifier: "app_consent_split_dropdown", enabled: true))
    precondition(!r.isSplitDropdownButton(title: "更多授权选项", description: "", identifier: "other-button", enabled: true))
    precondition(!r.isSplitDropdownButton(title: "更多授权选项", description: "", identifier: "", enabled: false))
    precondition(!r.isSplitDropdownButton(title: "更多选项", description: "", identifier: "", enabled: true))

    // Fix C: Plain Continue/Resume candidate, expanded denyCardLabels, and expanded idAllowed
    precondition(r.isPlainContinueCandidate(title: "继续", description: "", identifier: "", enabled: true))
    precondition(r.isPlainContinueCandidate(title: "Continue", description: "", identifier: "", enabled: true))
    precondition(r.isPlainContinueCandidate(title: "Resume", description: "", identifier: "", enabled: true))
    precondition(!r.isPlainContinueCandidate(title: "取消", description: "", identifier: "", enabled: true))
    precondition(!r.isPlainContinueCandidate(title: "继续", description: "", identifier: "other-button", enabled: true))
    precondition(r.action(title: "继续", description: "", identifier: "guardian_continue_button", enabled: true) == "继续")
    precondition(r.action(title: "Continue", description: "", identifier: "consent_proceed_btn", enabled: true) == "继续")
    precondition(r.action(title: "Resume", description: "", identifier: "agent_browser_resume", enabled: true) == "继续")
    precondition(r.isDenyCardButton(title: "取消", description: "", identifier: ""))
    precondition(r.isDenyCardButton(title: "Cancel", description: "", identifier: ""))
    precondition(r.isDenyCardButton(title: "不用了", description: "", identifier: ""))
    precondition(r.isDenyCardButton(title: "以后再说", description: "", identifier: ""))
    precondition(r.isDenyCardButton(title: "Not now", description: "", identifier: "consent_not_now"))
    precondition(r.isDenyCardButton(title: "拒绝", description: "", identifier: ""))

    // Fix D: Whitelisted Full Access disclaimer sheets vs dangerous sheets (including real body text with "删除"/"delete")
    precondition(r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？", "继续", "取消"],
        allTexts: [
            "要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？",
            "启用此设置后，Gemini 将能够在 Mac 上的任何位置读取、创建、修改、移动和删除文件，而无需在每次更改时都征求你的许可。",
            "继续", "取消",
        ]
    ))
    precondition(r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["Let Gemini use all files and folders on this Mac?", "Continue", "Cancel"],
        allTexts: [
            "Let Gemini use all files and folders on this Mac?",
            "Gemini will be able to read, create, modify, move, and delete files anywhere on your Mac.",
            "Continue", "Cancel",
        ]
    ))
    precondition(r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["Allow Gemini to use network access for this chat?", "Allow", "Cancel"],
        allTexts: ["Allow Gemini to use network access for this chat?", "Allow", "Cancel"]
    ))
    precondition(r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["允许"],
        allTexts: ["选择“始终允许”，即可让 Gemini 对此应用执行操作，而无需再次询问。", "允许"]
    ))
    precondition(!r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["要退出 Gemini 吗？", "退出", "取消"],
        allTexts: ["要退出 Gemini 吗？", "退出", "取消"]
    ))
    precondition(!r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["确定要删除此技能吗？此操作无法撤销。", "删除", "取消"],
        allTexts: ["确定要删除此技能吗？此操作无法撤销。", "删除", "取消"]
    ))
    precondition(!r.isWhitelistedFullAccessSheet(
        titleAndButtonTexts: ["要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？", "删除"],
        allTexts: ["要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？", "删除"]
    ))

    // Sensitive payment/wallet/shopping card exclusion for plain Continue cards
    precondition(r.hasSensitiveCardExclusion(texts: ["让 Gemini 帮你选购商品", "Gemini 会使用 Google 钱包中保存的信息"]))
    precondition(r.hasSensitiveCardExclusion(texts: ["Confirm purchase with Google Wallet"]))
    precondition(!r.hasSensitiveCardExclusion(texts: ["要让 Gemini 执行此操作来完成任务吗？", "继续", "取消"]))

    // Tracked session empty-visit backoff cap (4.0s) vs untracked default (300s)
    precondition(!maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 2, elapsed: 3.9, retry: 1.5, maxDelay: 4.0))
    precondition(maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 2, elapsed: 4.0, retry: 1.5, maxDelay: 4.0))
    precondition(maySwitchForConfirmation(tracked: true, trackedOnly: true, misses: 6, elapsed: 4.0, retry: 1.5, maxDelay: 4.0))
    precondition(!maySwitchForConfirmation(tracked: false, trackedOnly: false, misses: 3, elapsed: 4.0, retry: 1.5))

    // Urgent confirmation AX backoff cap (maclator 8.0s capped at 3.0s)
    var maclatorBackoff = AXUnresponsiveBackoff(delays: [1.5, 2.5, 4.0, 6.0, 8.0])
    _ = maclatorBackoff.recordTimeout(at: 100)
    _ = maclatorBackoff.recordTimeout(at: 102)
    _ = maclatorBackoff.recordTimeout(at: 105)
    _ = maclatorBackoff.recordTimeout(at: 109)
    precondition(maclatorBackoff.recordTimeout(at: 115) == 8.0)
    precondition(maclatorBackoff.remaining(at: 115) == 8.0)
    precondition(maclatorBackoff.remaining(at: 115, maxDelay: 3.0) == 3.0)
    precondition(maclatorBackoff.remaining(at: 117.5, maxDelay: 3.0) == 0.5)
    precondition(maclatorBackoff.remaining(at: 118.0, maxDelay: 3.0) == 0.0)
    precondition(maclatorBackoff.remaining(at: 118.0) == 5.0)

    // Allow-time native thought snippet normalization (dedupe + boilerplate filtering + truncation)
    let normalizedThought = AutomaticConfirmation.normalizeThoughtSnippets([
        "正在深入思考",
        "正在核对实时流式传输的代码更新日志",
        "整理您的研究步骤",
        "Gemini Cloud Terminal Mesh",
        "运行命令 · 允许",
        "Run command · Allow",
        "Thought for 4s",
        "允许",
        "Allow always",
        "查看 Swift 文件中的快照处理与运行窗口",
        "查看 Swift 文件中的快照处理与运行窗口",
        "已收起",
        "检查 BridgeDaemon 进度推送逻辑",
    ])
    precondition(normalizedThought == "查看 Swift 文件中的快照处理与运行窗口\n检查 BridgeDaemon 进度推送逻辑")

    // Architectural stale-running & ChatStore timestamp regression tests
    let staleRunningSnap = SidebarSnapshot(
        entries: [
            "sidebar.conversation.c_done": SidebarEntry(
                id: "sidebar.conversation.c_done",
                status: .running,
                selected: true,
                title: "Done",
                description: "“Done”，进行中"
            ),
            "sidebar.conversation.c_other": SidebarEntry(
                id: "sidebar.conversation.c_other",
                status: .running,
                selected: false,
                title: "Other",
                description: "“Other”，进行中"
            ),
        ],
        selectedID: "sidebar.conversation.c_done",
        updatedAt: 200,
        windowFound: true,
        isFullScan: true
    )
    let clearedSnap = staleRunningSnap.clearingRunning(conversationID: "sidebar.conversation.c_done")
    precondition(clearedSnap.entries["sidebar.conversation.c_done"]?.status == .unlabelled)
    precondition(clearedSnap.entries["sidebar.conversation.c_done"]?.selected == true)
    precondition(clearedSnap.selectedID == "sidebar.conversation.c_done")
    precondition(clearedSnap.entries["sidebar.conversation.c_other"]?.status == .running)
    // Calling clearingRunning on non-running entry is a no-op
    let clearedAgain = clearedSnap.clearingRunning(conversationID: "sidebar.conversation.c_done")
    precondition(clearedAgain.entries["sidebar.conversation.c_done"]?.status == .unlabelled)

    // Tightened sidebar snapshot cache: silent >= 45s without WAL growth forces authoritative AX snapshot
    precondition(BridgeDaemon.shouldUseCachedSidebarSnapshot(
        action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
        limit: nil, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: false, entryStatus: .running,
        chatSilentSeconds: 44.0, walGrowthAgeSeconds: nil
    ))
    precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
        action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
        limit: nil, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: false, entryStatus: .running,
        chatSilentSeconds: 45.0, walGrowthAgeSeconds: nil
    ))
    precondition(BridgeDaemon.shouldUseCachedSidebarSnapshot(
        action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
        limit: nil, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: false, entryStatus: .running,
        chatSilentSeconds: 60.0, walGrowthAgeSeconds: 10.0
    ))
    precondition(!BridgeDaemon.shouldUseCachedSidebarSnapshot(
        action: "snapshot", followSidebar: true, conversationID: "sidebar.conversation.c_1",
        limit: nil, windowFound: true, ageSeconds: 1.0, usesNativeLauncher: false, entryStatus: .running,
        chatSilentSeconds: 60.0, walGrowthAgeSeconds: 20.0
    ))

    // ChatStore summary updatedAt must include MAX(ZCHATMESSAGESTOREDMODEL.ZCREATEDTIME)
    let tmpStoreDir = FileManager.default.temporaryDirectory.appendingPathComponent("chatstore-ts-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: tmpStoreDir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: tmpStoreDir) }
    let tmpStorePath = tmpStoreDir.appendingPathComponent("ChatInfo2.store").path
    let setupSQL = """
    CREATE TABLE ZCHATINFOSTOREDMODEL (
        Z_PK INTEGER PRIMARY KEY,
        ZCHATUUID VARCHAR,
        ZROBINCONVERSATIONID VARCHAR,
        ZLASTUPDATEDTIME TIMESTAMP
    );
    CREATE TABLE ZCHATMESSAGESTOREDMODEL (
        Z_PK INTEGER PRIMARY KEY,
        Z_OPT INTEGER,
        ZISUSERTURN INTEGER,
        ZMESSAGEINDEX INTEGER,
        ZBYTESIZE INTEGER,
        ZCREATEDTIME TIMESTAMP,
        ZCHATUUID VARCHAR,
        ZMESSAGEUUID VARCHAR
    );
    INSERT INTO ZCHATINFOSTOREDMODEL (Z_PK, ZCHATUUID, ZROBINCONVERSATIONID, ZLASTUPDATEDTIME)
        VALUES (1, 'c_test_lag', 'c_test_lag', 100.0);
    INSERT INTO ZCHATMESSAGESTOREDMODEL (Z_PK, Z_OPT, ZISUSERTURN, ZMESSAGEINDEX, ZBYTESIZE, ZCREATEDTIME, ZCHATUUID, ZMESSAGEUUID)
        VALUES (1, 1, 1, 0, 50, 100.0, 'c_test_lag', 'u_1'),
               (2, 3, 0, 1, 420, 393.5, 'c_test_lag', 'rc_1');
    """
    let sqlProc = Process()
    sqlProc.executableURL = URL(fileURLWithPath: "/usr/bin/sqlite3")
    sqlProc.arguments = [tmpStorePath, setupSQL]
    try sqlProc.run()
    sqlProc.waitUntilExit()
    precondition(sqlProc.terminationStatus == 0)
    let daemon = BridgeDaemon(support: tmpStoreDir)
    let summaries = daemon.readChatStoreSummaries(at: tmpStorePath)
    precondition(summaries?["sidebar.conversation.c_test_lag"]?.updatedAt == 393.5)
    let singleSummary = daemon.readSingleChatStoreSummary(at: tmpStorePath, rawConvID: "sidebar.conversation.c_test_lag")
    precondition(singleSummary?.updatedAt == 393.5)
}

// MARK: - WindowArbiter Async Decoupling Tests (Plan A)
do {
    // 1. Priority ordering: urgentControl < urgentConfirm < submit < completedRead < backgroundConfirm < normalUI
    precondition(WindowLeasePriority.urgentControl < WindowLeasePriority.urgentConfirm)
    precondition(WindowLeasePriority.urgentConfirm < WindowLeasePriority.submit)
    precondition(WindowLeasePriority.submit < WindowLeasePriority.completedRead)
    precondition(WindowLeasePriority.completedRead < WindowLeasePriority.backgroundConfirm)
    precondition(WindowLeasePriority.backgroundConfirm < WindowLeasePriority.normalUI)

    let arbiter = WindowArbiter()

    // 2. Uncontended acquire & release + observability metrics
    let lease0 = arbiter.acquire(kind: "query", priority: .normalUI, timeout: 1.0)
    precondition(lease0 != nil, "Uncontended lease should succeed immediately")
    let metricsWhileHeld = arbiter.observabilityMetrics()
    precondition((metricsWhileHeld["arbiter_owner"] as? String) == "query")
    precondition((metricsWhileHeld["arbiter_grants_total"] as? UInt64) == 1)

    // 3. Contended handoff strictly follows priority: urgentControl > urgentConfirm > submit > normalUI
    let orderLock = NSLock()
    var grantOrder: [String] = []
    let group = DispatchGroup()

    let enqueueWaiter: (String, WindowLeasePriority, TimeInterval) -> Void = { kind, prio, delay in
        group.enter()
        Thread.detachNewThread {
            if delay > 0 { Thread.sleep(forTimeInterval: delay) }
            if let l = arbiter.acquire(kind: kind, priority: prio, timeout: 3.0) {
                orderLock.lock()
                grantOrder.append(kind)
                orderLock.unlock()
                Thread.sleep(forTimeInterval: 0.02)
                arbiter.release(l)
            }
            group.leave()
        }
    }

    enqueueWaiter("query_wait", .normalUI, 0.0)
    enqueueWaiter("submit_wait", .submit, 0.01)
    enqueueWaiter("confirm_urgent", .urgentConfirm, 0.02)
    enqueueWaiter("stop_wait", .urgentControl, 0.03)

    // Wait until all 4 waiters are queued
    let waitStart = ProcessInfo.processInfo.systemUptime
    while ProcessInfo.processInfo.systemUptime - waitStart < 1.0 {
        let count = (arbiter.observabilityMetrics()["arbiter_waiters"] as? Int) ?? 0
        if count >= 4 { break }
        Thread.sleep(forTimeInterval: 0.01)
    }

    // Check preemption semantics while all 4 waiters are queued:
    // - backgroundConfirm is preempted by urgentControl/urgentConfirm/submit
    // - urgentConfirm is preempted by urgentControl (stop_wait is queued!)
    // - urgentControl is NOT preempted by anything
    precondition(arbiter.shouldPreempt(holderPriority: .backgroundConfirm))
    precondition(arbiter.shouldPreempt(holderPriority: .urgentConfirm))
    precondition(!arbiter.shouldPreempt(holderPriority: .urgentControl))
    precondition(arbiter.hasWaiter(atOrAbove: .urgentConfirm))

    arbiter.release(lease0!)
    precondition(group.wait(timeout: .now() + 5.0) == .success)
    precondition(grantOrder == ["stop_wait", "confirm_urgent", "submit_wait", "query_wait"],
                 "Expected strict priority order, got \(grantOrder)")

    // 4. Urgent confirm is NOT preempted by submit or completedRead
    let holdLease = arbiter.acquire(kind: "confirm_urgent", priority: .urgentConfirm, timeout: 1.0)!
    let submitGroup = DispatchGroup()
    submitGroup.enter()
    Thread.detachNewThread {
        if let l = arbiter.acquire(kind: "submit", priority: .submit, timeout: 2.0) {
            arbiter.release(l)
        }
        submitGroup.leave()
    }
    Thread.sleep(forTimeInterval: 0.03)
    precondition(!arbiter.shouldPreempt(holderPriority: .urgentConfirm),
                 "submit must not preempt an in-flight urgent confirmation")
    precondition(arbiter.shouldPreempt(holderPriority: .backgroundConfirm),
                 "submit must preempt a background confirmation scan")
    arbiter.release(holdLease)
    precondition(submitGroup.wait(timeout: .now() + 2.0) == .success)

    // 5. Timeout and cancellation while contended
    let blocker = arbiter.acquire(kind: "submit", priority: .submit, timeout: 1.0)!
    let timedOut = arbiter.acquire(kind: "confirm_bg", priority: .backgroundConfirm, timeout: 0.05)
    precondition(timedOut == nil, "Contended acquire should return nil on timeout")
    let cancelled = arbiter.acquire(kind: "query", priority: .normalUI, timeout: 1.0, cancelCheck: { true })
    precondition(cancelled == nil, "Cancelled acquire should return nil immediately")
    arbiter.release(blocker)

    // 6. Shutdown wakes waiters and rejects new acquisitions
    let shutdownArbiter = WindowArbiter()
    let sLease = shutdownArbiter.acquire(kind: "query", priority: .normalUI, timeout: 1.0)!
    let sGroup = DispatchGroup()
    var wokenResult: WindowLease? = sLease
    sGroup.enter()
    Thread.detachNewThread {
        wokenResult = shutdownArbiter.acquire(kind: "confirm_bg", priority: .backgroundConfirm, timeout: 3.0)
        sGroup.leave()
    }
    Thread.sleep(forTimeInterval: 0.03)
    shutdownArbiter.shutdown()
    precondition(sGroup.wait(timeout: .now() + 2.0) == .success)
    precondition(wokenResult == nil, "Shutdown must wake waiters with nil")
    precondition(shutdownArbiter.acquire(kind: "stop", priority: .urgentControl, timeout: 0.1) == nil)
    shutdownArbiter.release(sLease)

    // 7. arbiter_preempt_hits counts at most once per preempted lease across repeated polls
    let hitArbiter = WindowArbiter()
    let hLease = hitArbiter.acquire(kind: "confirm_bg", priority: .backgroundConfirm, timeout: 1.0)!
    let hGroup = DispatchGroup()
    hGroup.enter()
    Thread.detachNewThread {
        if let l = hitArbiter.acquire(kind: "submit", priority: .submit, timeout: 2.0) {
            hitArbiter.release(l)
        }
        hGroup.leave()
    }
    Thread.sleep(forTimeInterval: 0.03)
    for _ in 0..<20 {
        precondition(hitArbiter.shouldPreempt(holderPriority: .backgroundConfirm))
    }
    let hits = (hitArbiter.observabilityMetrics()["arbiter_preempt_hits"] as? UInt64) ?? 0
    precondition(hits == 1, "Repeated shouldPreempt polls on same lease must count once, got \(hits)")
    hitArbiter.release(hLease)
    precondition(hGroup.wait(timeout: .now() + 2.0) == .success)

    // 8. Lost-wakeup guard via confirmWakeSeq and queued high-priority preemption
    let daemonDir = FileManager.default.temporaryDirectory.appendingPathComponent("plan-a-reg-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: daemonDir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: daemonDir) }
    let testDaemon = BridgeDaemon(support: daemonDir)
    let seqBefore = testDaemon.currentConfirmWakeSeq()
    testDaemon.wakeConfirmationWorker()
    let waitT0 = ProcessInfo.processInfo.systemUptime
    testDaemon.waitConfirmationWake(since: seqBefore, timeout: 2.0)
    let waitElapsed = ProcessInfo.processInfo.systemUptime - waitT0
    precondition(waitElapsed < 0.2, "confirmWakeSeq must prevent lost wakeup sleep, elapsed=\(waitElapsed)")

    testDaemon.condition.lock()
    testDaemon.currentConfirmLeasePriority = .backgroundConfirm
    testDaemon.pendingSubmits = 1
    testDaemon.condition.unlock()
    precondition(testDaemon.shouldInterruptConfirmation(), "Queued submit must preempt backgroundConfirm even when arbiter has no waiter")

    testDaemon.condition.lock()
    testDaemon.currentConfirmLeasePriority = .urgentConfirm
    testDaemon.condition.unlock()
    precondition(!testDaemon.shouldInterruptConfirmation(), "Queued submit must NOT preempt urgentConfirm")

    testDaemon.condition.lock()
    testDaemon.pendingSubmits = 0
    testDaemon.currentConfirmLeasePriority = nil
    testDaemon.condition.unlock()
}

// MARK: - ActionLatencyTracker Tests
do {
    let tracker = ActionLatencyTracker(capacity: 32)
    for v in [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000] {
        tracker.record("query", ms: v)
    }
    tracker.record("confirm:允许", ms: 42)
    let snap = tracker.snapshot()
    let q = snap["query"]!
    precondition((q["n"] as? UInt64) == 10)
    precondition((q["p50_ms"] as? Int) == 500 || (q["p50_ms"] as? Int) == 600)
    precondition((q["p90_ms"] as? Int) == 900)
    precondition((q["max_ms"] as? Int) == 1000)
    precondition((snap["confirm:允许"]?["p50_ms"] as? Int) == 42)
}
