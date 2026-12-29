import AppKit
import Carbon
import ApplicationServices
import CryptoKit

private let uiDiagThrottleLock = NSLock()
private var uiDiagLastDump: [String: TimeInterval] = [:]

extension AgentDisplay {
    func allowsActiveInput(_ window: AXUIElement) -> Bool {
        guard let target, valid(target), let frame = AutomaticConfirmation.axWindowFrame(window) else { return false }
        return DisplayInputPolicy.permitsActiveAX(idle: BridgeInputMode.hidIdle,
            buttonsDown: NSEvent.pressedMouseButtons != 0, window: frame, target: target)
    }
}

final class Gemini {
    let request: Request
    let armedURL: URL
    let support: URL
    let yieldCheck: (() -> Bool)?
    let cancelCheck: (() -> Bool)?
    var callFolder: URL { armedURL.deletingLastPathComponent() }
    var app: NSRunningApplication!
    var root: AXUIElement!
    var previousFrontmostApp: NSRunningApplication?
    var activatedForeground = false
    var savedMouseLocation: CGPoint?
    // A mode change may restrict an in-flight operation, never escalate it.
    let agentDisplay: AgentDisplay?
    let initialInputMode: BridgeInputMode
    var mayUseForeground: Bool {
        initialInputMode.allowsForeground && BridgeInputMode.load(support).allowsForeground
    }

    func blockedInput(_ operation: String) -> BridgeError {
        let record: [String: Any] = ["operation": operation, "time": Date().timeIntervalSince1970]
        if let data = try? JSONSerialization.data(withJSONObject: record) {
            try? data.write(to: support.appendingPathComponent("input-status.json"), options: .atomic)
        }
        return BridgeError("background_unavailable", "免打扰模式已阻止\(operation)。请检查 Gemini 窗口或在本机设置中切换工作模式。")
    }

    func requireForeground(_ operation: String) throws {
        guard mayUseForeground else { throw blockedInput(operation) }
    }

    func checkInputOwner() throws {
        guard !mayUseForeground, app.isActive || NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier else { return }
        // A frontmost app can be idle indefinitely. Only its actual window on
        // our live virtual display may take AX input, never a system keystroke.
        guard let current = window(), let main = mainWindow(), CFEqual(current, main),
              agentDisplay?.allowsActiveInput(main) == true else {
            throw blockedInput("操作正在前台使用或未移入专属虚拟屏的 Gemini 窗口")
        }
    }

    var pickerCopies: [URL] = []
    var submissionCheckpoint = ProcessInfo.processInfo.systemUptime
    var submissionTimings: [String: Int] = [:]

    func recordSubmissionStage(_ name: String) {
        let now = ProcessInfo.processInfo.systemUptime
        submissionTimings[name] = Int((now - submissionCheckpoint) * 1000)
        submissionCheckpoint = now
    }

    init(_ request: Request, armedURL: URL, agentDisplay: AgentDisplay? = nil,
         yieldCheck: (() -> Bool)? = nil, cancelCheck: (() -> Bool)? = nil) throws {
        self.agentDisplay = agentDisplay
        self.request = request
        self.armedURL = armedURL
        self.support = armedURL.deletingLastPathComponent().deletingLastPathComponent()
        initialInputMode = BridgeInputMode.load(support)
        self.yieldCheck = yieldCheck
        self.cancelCheck = cancelCheck
        let hasFileAttachments = !(request.files ?? []).isEmpty
        let backgroundSubmit = request.action == "submit" &&
            (request.mode == "chat" || request.continueMarker != nil || request.conversationID != nil) &&
            !hasFileAttachments
        let needsForeground = initialInputMode == .foreground && !["query", "snapshot", "select", "answer-input", "discover"].contains(request.action) && !backgroundSubmit
        if NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).isEmpty {
            try openGemini(inBackground: !needsForeground)
        }
        app = try waitFor("launch_failed", "Gemini Desktop did not start.", seconds: 30) {
            NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first
        }
        root = AXUIElementCreateApplication(app.processIdentifier)
        let isSubmit = request.action == "submit"
        let isReadOnlyAX = ["query", "snapshot", "discover"].contains(request.action)
        let axTimeout: Float = usesNativeLauncher
            ? (isReadOnlyAX ? 2.0 : 8.0)
            : (needsForeground || isSubmit ? 2.5 : 1.3)
        AXUIElementSetMessagingTimeout(root, axTimeout)
        let startupRemaining: TimeInterval = (usesNativeLauncher ? app.launchDate.map { max(0, 50 - Date().timeIntervalSince($0)) } : nil) ?? 0
        if usesNativeLauncher && request.action == "query", startupRemaining > 5 {
            throw BridgeError("app_starting", "Gemini is starting. Bridge will check the original task again.")
        }
        if let current = window(), isGeminiLoginWindow(current) {
            throw BridgeError("login_required", "Sign in to Gemini Desktop on this Mac before submitting a task.")
        }
        if needsForeground { try activateGemini() }
        if !isReadOnlyAX { try checkInputOwner() }
        let initialWindowWait: TimeInterval = isSubmit
            ? max(needsForeground ? 30 : 12, startupRemaining)
            : (needsForeground ? 30 : 4)
        do {
            do {
                _ = try waitFor("window_unavailable", "Gemini has no accessible window. Unlock the Mac and check Gemini.", seconds: initialWindowWait) {
                    self.window()
                }
            } catch let error as BridgeError where error.code == "window_unavailable" {
                if request.action == "query" || request.action == "snapshot" || request.action == "select" { throw error }
                // Launch Services or a native launcher can have the app running with no visible window.
                // On recovery, explicitly bring the window up rather than running a no-op --background open.
                try openGemini(inBackground: false)
                try? activateGemini()
                let recoveryWait = max(15, startupRemaining)
                _ = try waitFor("window_unavailable", "Gemini has no accessible window. Unlock the Mac and check Gemini.", seconds: recoveryWait) { self.window() }
            }
        } catch {
            restoreFocusIfNeeded()
            throw error
        }
    }

    func checkCancellation() throws {
        if cancelCheck?() == true {
            throw BridgeError("submission_cancelled", "Gemini submission cancelled before sending.")
        }
        try checkSubmissionCancellation(in: callFolder)
    }

    func shouldYield() -> Bool {
        ["query", "snapshot", "select", "answer-input"].contains(request.action) &&
            (cancelCheck?() == true || (yieldCheck?() ?? submissionPending(in: support)))
    }

    func yieldToSubmission() throws {
        try checkCancellation()
        if ["query", "snapshot"].contains(request.action), Date().timeIntervalSince1970 >= request.deadline {
            throw BridgeError("ui_deadline", "Gemini did not finish the requested read in time (stage=\(queryStage)).")
        }
        if shouldYield() {
            throw BridgeError("submission_pending", "A Gemini submission is waiting for the window (stage=\(queryStage)).")
        }
    }

    func activateGemini() throws {
        try requireForeground("激活 Gemini")
        if app.isActive { return }
        if previousFrontmostApp == nil,
           let current = NSWorkspace.shared.frontmostApplication,
           current.bundleIdentifier != geminiID,
           current.processIdentifier != app.processIdentifier {
            previousFrontmostApp = current
        }
        activatedForeground = true
        if app.isHidden {
            _ = app.unhide()
        }
        _ = app.activate()
        _ = AXUIElementSetAttributeValue(root, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        if (try? waitFor("gemini_not_frontmost", "Gemini could not become the active app.", seconds: 0.6, {
            self.app.isActive ? true : nil
        })) == true { return }
        try openGemini(inBackground: false)
        try requireForeground("重新激活 Gemini")
        _ = app.activate()
        _ = AXUIElementSetAttributeValue(root, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        _ = try waitFor("gemini_not_frontmost", "Gemini could not become the active app.", seconds: hostProfile.swiftBudgets.frontmostWaitS) {
            self.app.isActive ? true : nil
        } as Bool
    }

    func restoreFocusIfNeeded() {
        guard mayUseForeground else { return }
        if let saved = savedMouseLocation {
            savedMouseLocation = nil
            CGWarpMouseCursorPosition(saved)
        }
        guard activatedForeground, let prev = previousFrontmostApp else { return }
        activatedForeground = false
        previousFrontmostApp = nil
        guard !prev.isTerminated, app.isActive else { return }
        _ = prev.activate(options: [])
    }

    func dumpUIDiagnostics(code: String, detail: String) {
        guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return }
        let diagCodes: Set<String> = [
            "folder_menu_missing", "folder_control_missing", "folder_menu_still_open",
            "composer_missing", "send_button_missing", "mode_control_missing",
            "model_control_missing", "window_unavailable", "ax_control_unavailable"
        ]
        guard diagCodes.contains(code) else { return }
        let diagKey = "\(request.action)|\(code)"
        let nowUptime = ProcessInfo.processInfo.systemUptime
        uiDiagThrottleLock.lock()
        let lastDump = uiDiagLastDump[diagKey] ?? -.infinity
        let shouldDump = nowUptime - lastDump >= 60.0
        if shouldDump { uiDiagLastDump[diagKey] = nowUptime }
        uiDiagThrottleLock.unlock()
        guard shouldDump else { return }
        let interestingRoles: Set<String> = [
            "AXButton", "AXPopUpButton", "AXMenuButton", "AXMenu", "AXMenuItem", "AXTextArea", "AXSheet"
        ]
        var elements: [[String: Any]] = []
        var winTitle = ""
        if let win = window() {
            winTitle = label(win, "AXTitle")
            let deadline = ProcessInfo.processInfo.systemUptime + 0.25
            var pending: [AXUIElement] = [win]
            while let item = pending.popLast(), elements.count < 40, ProcessInfo.processInfo.systemUptime < deadline {
                var raw: CFArray?
                guard AXUIElementCopyMultipleAttributeValues(item, ["AXRole", "AXChildren"] as CFArray, [], &raw) == .success,
                      let fields = raw as? [Any], fields.count == 2, let role = fields[0] as? String else { continue }
                if role == "AXOutline" { continue }
                if interestingRoles.contains(role) {
                    var entry: [String: Any] = ["role": role]
                    let aid = label(item, "AXIdentifier")
                    let title = label(item, "AXTitle")
                    let desc = label(item, "AXDescription")
                    if !aid.isEmpty { entry["id"] = aid }
                    if !title.isEmpty { entry["title"] = String(title.prefix(80)) }
                    if !desc.isEmpty { entry["desc"] = String(desc.prefix(80)) }
                    if let en = attr(item, "AXEnabled") as? Bool { entry["enabled"] = en }
                    elements.append(entry)
                }
                if let children = fields[1] as? [AXUIElement] {
                    pending.append(contentsOf: children.suffix(60))
                }
            }
        }
        let payload: [String: Any] = [
            "ts": ISO8601DateFormatter().string(from: Date()),
            "action": request.action,
            "code": code,
            "detail": detail,
            "window_title": winTitle,
            "elements": elements
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
              let line = String(data: data, encoding: .utf8) else { return }
        let logURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/gemini-desktop-bridge.ui-diag.log")
        RotatingLog(url: logURL, maxBytes: 2 * 1024 * 1024).write(line + "\n")
    }

    func openGemini(inBackground: Bool) throws {
        if let existing = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID)
            .first(where: { !$0.isTerminated }) {
            if !inBackground {
                _ = existing.activate(options: [.activateIgnoringOtherApps])
            }
            return
        }
        if !inBackground { try requireForeground("在前台打开 Gemini") }
        // LaunchServices can transiently return OSStatus -600 while Gemini is
        // already starting. Treat an existing live process as progress and let
        // the caller's window wait finish recovery instead of failing the task.
        let maxAttempts = 3
        var lastStatus = 1
        for attempt in 0..<maxAttempts {
            let launch = Process()
            launch.executableURL = usesNativeLauncher ? nativeLauncher : URL(fileURLWithPath: "/usr/bin/open")
            launch.arguments = usesNativeLauncher ? (inBackground ? ["--background"] : []) : (inBackground ? ["-g"] : []) + ["-b", geminiID]
            do {
                try launch.run()
            } catch {
                lastStatus = 1
                if attempt + 1 < maxAttempts {
                    Thread.sleep(forTimeInterval: 0.4 * Double(attempt + 1))
                    continue
                }
                throw BridgeError("launch_failed", "The launcher could not start Gemini Desktop.")
            }
            let exitDeadline = Date().timeIntervalSince1970 + 15.0
            while launch.isRunning {
                if Date().timeIntervalSince1970 >= exitDeadline {
                    launch.terminate()
                    lastStatus = 1
                    break
                }
                Thread.sleep(forTimeInterval: 0.05)
            }
            if !launch.isRunning {
                lastStatus = Int(launch.terminationStatus)
                if lastStatus == 0 { return }
            }

            // A non-zero LaunchServices result, especially -600, can race the
            // app launch. A live process is sufficient evidence to continue to
            // wait for its AX window. This avoids killing a healthy app or
            // escalating to foreground input during strict mode.
            if NSRunningApplication.runningApplications(withBundleIdentifier: geminiID)
                .contains(where: { !$0.isTerminated }) {
                return
            }
            if attempt + 1 < maxAttempts {
                Thread.sleep(forTimeInterval: 0.4 * Double(attempt + 1))
            }
        }
        throw BridgeError("launch_failed", "The launcher could not open Gemini Desktop (status=\(lastStatus)).")
    }

    func restartGeminiForRecovery(in main: AXUIElement, conversationID: String) throws {
        try checkInputOwner()
        guard !conversationButtons(main).contains(where: {
            label($0, "AXIdentifier") != conversationID &&
                SidebarTaskStatus(description: label($0, "AXDescription")) == .running
        }) else {
            throw BridgeError("recovery_restart_deferred", "Waiting for other Gemini tasks before restarting.")
        }
        try checkCancellation()
        let originalPID = app.processIdentifier
        guard Date().timeIntervalSince1970 + 15 < request.deadline, app.terminate() else {
            throw BridgeError("recovery_restart_failed", "Gemini did not accept the restart request.")
        }
        let quitDeadline = Date().timeIntervalSince1970 + 8
        while NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).contains(where: {
            $0.processIdentifier == originalPID
        }) {
            guard Date().timeIntervalSince1970 < quitDeadline else {
                throw BridgeError("recovery_restart_failed", "Gemini did not finish quitting.")
            }
            sleepBriefly()
        }
        try openGemini(inBackground: true)
        app = try waitFor("launch_failed", "Gemini did not start after restarting.", seconds: 25) {
            NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first
        }
        root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, Float(hostProfile.swiftBudgets.rootAXTimeoutS))
        cachedMainWindow = nil
        _ = try waitFor("window_unavailable", "Gemini did not reopen its window.", seconds: hostProfile.swiftBudgets.windowUnavailableWaitS) {
            self.mainWindow()
        } as AXUIElement
    }

    func waitFor<T>(_ code: String, _ detail: String, seconds: TimeInterval, _ probe: () -> T?) throws -> T {
        let end = min(request.deadline, Date().timeIntervalSince1970 + seconds)
        var attempt = 0
        repeat {
            try yieldToSubmission()
            if code != "launch_failed", let app, app.isTerminated || (kill(app.processIdentifier, 0) != 0 && errno == ESRCH) {
                throw BridgeError("app_restarted", "Gemini exited while Bridge was waiting for its window.")
            }
            if let value = probe() {
                try checkCancellation()
                return value
            }
            sleepAdaptive(attempt: attempt)
            attempt += 1
        } while Date().timeIntervalSince1970 < end
        throw BridgeError(code, detail)
    }

    func window() -> AXUIElement? {
        if let fields = batchAttrs(root, ["AXFocusedWindow", "AXWindows"]),
           let win = asAXElement(fields[0] as AnyObject) ?? (fields[1] as? [AXUIElement])?.first {
            return win
        }
        return asAXElement(attr(root, "AXFocusedWindow"))
            ?? asAXElement(attr(root, "AXMainWindow"))
            ?? (attr(root, "AXWindows") as? [AXUIElement])?.first
    }

    var cachedMainWindow: AXUIElement?
    var queryStage = "init"

    func mainWindow() -> AXUIElement? {
        if let cached = cachedMainWindow {
            let role: String
            let ident: String
            if let vals = batchAttrs(cached, ["AXRole", "AXIdentifier"]) {
                role = vals[0] as? String ?? ""
                ident = vals[1] as? String ?? ""
            } else {
                role = label(cached, "AXRole")
                ident = label(cached, "AXIdentifier")
            }
            if role == "AXWindow" && ident != "open-panel" {
                return cached
            }
        }
        let windows = attr(root, "AXWindows") as? [AXUIElement] ?? []
        if let named = windows.first(where: {
            if let vals = batchAttrs($0, ["AXTitle", "AXIdentifier"]) {
                return (vals[0] as? String ?? "").hasPrefix("Gemini") && (vals[1] as? String ?? "") != "open-panel"
            }
            return label($0).hasPrefix("Gemini") && label($0, "AXIdentifier") != "open-panel"
        }) {
            cachedMainWindow = named
            return named
        }
        let focused = asAXElement(attr(root, "AXFocusedWindow"))
        let candidates = [focused].compactMap { $0 } + windows.filter { candidate in
            focused.map { !CFEqual($0, candidate) } ?? true
        }
        let found = candidates.first {
            let role: String
            let ident: String
            let title: String
            if let vals = batchAttrs($0, ["AXRole", "AXIdentifier", "AXTitle"]) {
                role = vals[0] as? String ?? ""
                ident = vals[1] as? String ?? ""
                title = vals[2] as? String ?? ""
            } else {
                role = label($0, "AXRole")
                ident = label($0, "AXIdentifier")
                title = label($0)
            }
            return role == "AXWindow" && ident != "open-panel" &&
                (title.hasPrefix("Gemini") || sidebarOutline($0) != nil)
        }
        if let found { cachedMainWindow = found }
        return found
    }

    func items(skipRows: Bool = false) -> [AXUIElement] {
        window().map { nodes($0, skipRows: skipRows, deadline: request.deadline) } ?? []
    }

    func matchingButton(_ names: [String], seconds: TimeInterval = 4) throws -> AXUIElement {
        try waitFor("control_missing", "Gemini did not expose the expected control (\(names[0])). Check login, modal dialogs, and app language.", seconds: seconds) {
            button(self.items(), names)
        }
    }

    static func classifyAXPressError(_ result: AXError, verifyEffect: Bool) -> String? {
        if result == .success { return nil }
        if result == .apiDisabled { return "accessibility_required" }
        if verifyEffect && (result == .failure || result == .cannotComplete || result == .attributeUnsupported) {
            return nil
        }
        let transient: [AXError] = [.failure, .cannotComplete, .invalidUIElement, .attributeUnsupported, .actionUnsupported]
        return transient.contains(result) ? "ax_control_unavailable" : "ax_press_failed"
    }

    func press(_ item: AXUIElement, verifyEffect: Bool = false,
                       beforeAction: () throws -> Void = {}) throws {
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "The desktop operation ran out of time.")
        }
        try checkCancellation()
        try checkInputOwner()
        if !mayUseForeground {
            var pid: pid_t = 0
            guard AXUIElementGetPid(item, &pid) == .success, pid == app.processIdentifier else {
                throw blockedInput("操作归属不明的控件")
            }
        }
        try beforeAction()
        let result = AXUIElementPerformAction(item, "AXPress" as CFString)
        if let code = Self.classifyAXPressError(result, verifyEffect: verifyEffect) {
            throw BridgeError(code, "Gemini returned AX error \(result.rawValue).")
        }
    }

    @discardableResult
    func hover(_ item: AXUIElement) throws -> CGPoint {
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "The desktop operation ran out of time.")
        }
        try checkCancellation()
        guard app.isActive, cachedCGPreflightPostEventAccess() else {
            throw BridgeError(
                "keyboard_unavailable",
                "Gemini must be active and the bridge must have keyboard event permission."
            )
        }
        guard let rawPosition = attr(item, "AXPosition"),
              let rawSize = attr(item, "AXSize"),
              CFGetTypeID(rawPosition) == AXValueGetTypeID(),
              CFGetTypeID(rawSize) == AXValueGetTypeID() else {
            throw BridgeError("ax_control_unavailable", "Gemini did not expose the attachment bounds.")
        }
        var position = CGPoint.zero
        var size = CGSize.zero
        guard CFGetTypeID(rawPosition) == AXValueGetTypeID(),
              CFGetTypeID(rawSize) == AXValueGetTypeID(),
              AXValueGetValue(rawPosition as! AXValue, .cgPoint, &position),
              AXValueGetValue(rawSize as! AXValue, .cgSize, &size) else {
            throw BridgeError("ax_control_unavailable", "Gemini did not expose usable attachment bounds.")
        }
        let center = CGPoint(x: position.x + size.width / 2, y: position.y + size.height / 2)
        try requireForeground("移动鼠标")
        if savedMouseLocation == nil {
            savedMouseLocation = CGEvent(source: nil)?.location
        }
        CGWarpMouseCursorPosition(center)
        CGEvent(
            mouseEventSource: nil,
            mouseType: .mouseMoved,
            mouseCursorPosition: center,
            mouseButton: .left
        )?.post(tap: .cghidEventTap)
        sleepBriefly()
        return center
    }

    func key(_ code: CGKeyCode, flags: CGEventFlags = [],
                     tap: CGEventTapLocation = .cghidEventTap) throws {
        try checkCancellation()
        try requireForeground("发送全局按键")
        guard Date().timeIntervalSince1970 < request.deadline, app.isActive, cachedCGPreflightPostEventAccess() else {
            throw BridgeError("keyboard_unavailable", "Gemini must be active and the bridge must have keyboard event permission.")
        }
        for down in [true, false] {
            let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)
            event?.flags = flags
            event?.post(tap: tap)
        }
    }

    // Retain each pasteboard type and avoid restoring over an intervening user copy.
    func preserveClipboard() -> [NSPasteboardItem] {
        (NSPasteboard.general.pasteboardItems ?? []).map { original -> NSPasteboardItem in
            let copy = NSPasteboardItem()
            for type in original.types {
                if let data = original.data(forType: type) { copy.setData(data, forType: type) }
            }
            return copy
        }
    }

    func restoreClipboard(_ items: [NSPasteboardItem], change: Int) {
        let board = NSPasteboard.general
        guard board.changeCount == change else { return }
        board.clearContents()
        if !items.isEmpty { board.writeObjects(items) }
    }

    func paste(_ text: String) throws {
        try requireForeground("使用系统剪贴板粘贴")
        let board = NSPasteboard.general
        let saved = preserveClipboard()
        board.clearContents()
        board.setString(text, forType: .string)
        let change = board.changeCount
        defer { restoreClipboard(saved, change: change) }
        try key(9, flags: .maskCommand)
        if Thread.isMainThread {
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.4))
        } else {
            Thread.sleep(forTimeInterval: 0.4)
        }
    }

    func isFocused(_ element: AXUIElement) -> Bool {
        guard let focused = asAXElement(attr(root, "AXFocusedUIElement")) else { return false }
        return CFEqual(focused, element) ||
            (label(focused, "AXRole") == "AXWindow" && (attr(element, "AXFocused") as? Bool) == true)
    }

}

func respond(_ payload: [String: Any], to path: URL) throws {
    try JSONSerialization.data(withJSONObject: payload).write(to: path, options: .atomic)
}

func readSubmissionAnchor(from armedURL: URL) -> [String: Any] {
    guard let data = try? Data(contentsOf: armedURL), !data.isEmpty,
          let raw = try? JSONSerialization.jsonObject(with: data) else { return [:] }
    if let count = raw as? Int { return ["prior_matches": count] }
    guard let anchor = raw as? [String: Any] else { return [:] }
    var mapped: [String: Any] = [:]
    if let val = anchor["previousPromptID"] as? String { mapped["previous_prompt_id"] = val }
    if let val = anchor["previousPromptText"] as? String { mapped["previous_prompt_text"] = val }
    if let val = anchor["previousReplyHash"] as? String { mapped["previous_reply_hash"] = val }
    if let val = anchor["priorMatches"] as? Int { mapped["prior_matches"] = val }
    return mapped
}

func executeBridgeAction(request: Request, callFolder: URL, supportURL: URL,
                         agentDisplay: AgentDisplay? = nil,
                         yieldCheck: (() -> Bool)? = nil, cancelCheck: (() -> Bool)? = nil) -> [String: Any] {
    let armedURL = callFolder.appendingPathComponent("armed")
    let submitting = request.action == "submit"
    do {
        if cancelCheck?() == true {
            throw BridgeError("submission_cancelled", "Gemini submission cancelled before sending.")
        }
        try checkSubmissionCancellation(in: callFolder)
        guard cachedAXIsProcessTrusted() else {
            throw BridgeError("accessibility_required", "Enable Gemini Desktop Bridge in System Settings → Privacy & Security → Accessibility.")
        }
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "The desktop operation expired before startup.")
        }
        var result: [String: Any]
        var activeGemini: Gemini?
        defer { activeGemini?.restoreFocusIfNeeded() }
        if request.action == "health" {
            result = nativeHealth(deadline: request.deadline)
            result["keyboard_events"] = cachedCGPreflightPostEventAccess()
            result["allow"] = AutomaticConfirmation.status(in: supportURL)
        } else if request.action == "delete" {
            let target = try DeleteTarget(request)
            let deleter = try ConversationDeletion(
                target: target,
                support: supportURL,
                deadline: request.deadline,
                interrupted: { cancelCheck?() == true || yieldCheck?() == true }
            )
            result = try deleter.run()
        } else {
            let gemini = try Gemini(request, armedURL: armedURL, agentDisplay: agentDisplay, yieldCheck: yieldCheck, cancelCheck: cancelCheck)
            activeGemini = gemini
            do {
                switch request.action {
                case "submit": result = try gemini.submit().merging(gemini.launchTime.map { ["submission_launch": $0] } ?? [:]) { value, _ in value }
                case "models": result = try gemini.listModels()
                case "quota": result = try gemini.usageQuota()
                case "query": result = try gemini.query().merging(gemini.launchTime.map { ["observed_launch": $0] } ?? [:]) { value, _ in value }
                case "answer-input": result = try gemini.answerTaskInput()
                case "stop": result = try gemini.stop()
                case "snapshot": result = try gemini.snapshot()
                case "select": result = try gemini.selectTask()
                case "discover": result = try gemini.discoverTasks()
                case "sidebar_page": result = try gemini.sidebarPage()
                default: throw BridgeError("invalid_request", "Unknown helper action.")
                }
            } catch let bridgeError as BridgeError {
                gemini.dumpUIDiagnostics(code: bridgeError.code, detail: bridgeError.detail)
                throw bridgeError
            }
        }
        if submitting && request.conversationID != nil {
            for (key, value) in readSubmissionAnchor(from: armedURL) {
                result[key] = value
            }
        }
        return result
    } catch {
        let bridgeError = error as? BridgeError ?? BridgeError("helper_error", String(describing: error))
        let files = FileManager.default
        var result: [String: Any] = [
            "status": bridgeError.code, "detail": bridgeError.detail,
            "may_have_submitted": files.fileExists(atPath: armedURL.path)
        ]
        if submitting {
            result["retry_safe"] = ["attachments-started", "draft-started"].allSatisfy {
                !files.fileExists(atPath: callFolder.appendingPathComponent($0).path)
            }
            if request.conversationID != nil {
                for (key, value) in readSubmissionAnchor(from: armedURL) {
                    result[key] = value
                }
            }
        }
        return result
    }
}

#if !BRIDGE_PARSER_TEST
let arguments = CommandLine.arguments
if arguments.count == 2, ["--daemon", "--allow-daemon"].contains(arguments[1]) {
    let support = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Gemini Desktop Bridge")
    do {
        if arguments[1] == "--daemon" {
            try BridgeDaemon(support: support).run()
        } else {
            try AutomaticConfirmation(support: support).run()
        }
        exit(0)
    } catch {
        fputs("Gemini Desktop Bridge Daemon: \(error)\n", stderr)
        exit(1)
    }
}
guard arguments.count == 3, arguments[1] == "--request" else { exit(0) }
let requestURL = URL(fileURLWithPath: arguments[2])
let callFolder = requestURL.deletingLastPathComponent()
let responseURL = callFolder.appendingPathComponent("response.json")
let armedURL = callFolder.appendingPathComponent("armed")
let supportURL = callFolder.deletingLastPathComponent()
let helperLockURL = supportURL.appendingPathComponent("helper.lock")
var submitting = false
do {
    let request = try JSONDecoder().decode(Request.self, from: Data(contentsOf: requestURL))
    submitting = request.action == "submit"
    var lock: Int32 = -1
    defer { if lock >= 0 { close(lock) } }
    if request.action != "health" {
        let isRead = ["snapshot", "query", "answer-input"].contains(request.action)
        func checkWindowPriority() throws {
            if request.action != "submit" && submissionPending(in: supportURL) {
                throw BridgeError("submission_pending", "A Gemini submission is waiting for the window.")
            }
        }
        try checkWindowPriority()
        lock = open(helperLockURL.path, O_CREAT | O_WRONLY | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard lock >= 0 else { throw BridgeError("helper_busy", "Could not open the shared Gemini UI lock.") }
        let lockDeadline = isRead ? min(request.deadline, Date().timeIntervalSince1970 + 8) : request.deadline
        while true {
            try checkSubmissionCancellation(in: callFolder)
            try checkWindowPriority()
            if isRead && AutomaticConfirmation.waiting(in: supportURL) {
                guard Date().timeIntervalSince1970 < lockDeadline else {
                    throw BridgeError("confirmation_pending", "Gemini Allow is waiting to check for confirmation buttons.")
                }
            } else if flock(lock, LOCK_EX | LOCK_NB) == 0 {
                if !isRead || !AutomaticConfirmation.waiting(in: supportURL) { break }
                flock(lock, LOCK_UN)
            } else if errno != EWOULDBLOCK {
                throw BridgeError("helper_busy", "Could not acquire the shared Gemini UI lock.")
            }
            guard Date().timeIntervalSince1970 < lockDeadline else {
                throw BridgeError("helper_busy", "Gemini Allow or another bridge operation is using the UI.")
            }
            sleepBriefly()
        }
        try checkWindowPriority()
    }
    let result = executeBridgeAction(request: request, callFolder: callFolder, supportURL: supportURL)
    try respond(result, to: responseURL)
} catch {
    let error = error as? BridgeError ?? BridgeError("helper_error", String(describing: error))
    let files = FileManager.default
    var result: [String: Any] = [
        "status": error.code, "detail": error.detail,
        "may_have_submitted": files.fileExists(atPath: armedURL.path)
    ]
    if submitting {
        result["retry_safe"] = ["attachments-started", "draft-started"].allSatisfy {
            !files.fileExists(atPath: callFolder.appendingPathComponent($0).path)
        }
    }
    try? respond(result, to: responseURL)
}
#endif
