import AppKit
import Carbon
import ApplicationServices
import CryptoKit

let geminiID = "com.google.GeminiMacOS"
let hostProfile = HostRuntimeProfile.current
let nativeLauncher = hostProfile.launcher.nativeLauncherPath.map {
    URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath)
} ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("bin/launch-gemini-native")
let usesNativeLauncher = hostProfile.usesNativeLauncher

final class TCCPermissionCache {
    static let shared = TCCPermissionCache()
    private let lock = NSLock()
    private var axValue: Bool?
    private var axCheckedAt: TimeInterval = 0
    private var kbValue: Bool?
    private var kbCheckedAt: TimeInterval = 0
    private let positiveTTL: TimeInterval
    private let negativeTTL: TimeInterval

    init(positiveTTL: TimeInterval = 30.0, negativeTTL: TimeInterval = 2.0) {
        self.positiveTTL = positiveTTL
        self.negativeTTL = negativeTTL
    }

    func axTrusted(
        now: TimeInterval = ProcessInfo.processInfo.systemUptime,
        forceRefresh: Bool = false,
        probe: () -> Bool = { AXIsProcessTrusted() }
    ) -> Bool {
        lock.lock()
        if !forceRefresh, let cached = axValue {
            let ttl = cached ? positiveTTL : negativeTTL
            if now >= axCheckedAt && (now - axCheckedAt) < ttl {
                lock.unlock()
                return cached
            }
        }
        lock.unlock()
        let fresh = probe()
        lock.lock()
        axValue = fresh
        axCheckedAt = now
        lock.unlock()
        return fresh
    }

    func keyboardAccess(
        now: TimeInterval = ProcessInfo.processInfo.systemUptime,
        forceRefresh: Bool = false,
        probe: () -> Bool = { CGPreflightPostEventAccess() }
    ) -> Bool {
        lock.lock()
        if !forceRefresh, let cached = kbValue {
            let ttl = cached ? positiveTTL : negativeTTL
            if now >= kbCheckedAt && (now - kbCheckedAt) < ttl {
                lock.unlock()
                return cached
            }
        }
        lock.unlock()
        let fresh = probe()
        lock.lock()
        kbValue = fresh
        kbCheckedAt = now
        lock.unlock()
        return fresh
    }

    func invalidateAX() {
        lock.lock()
        axValue = nil
        axCheckedAt = 0
        lock.unlock()
    }
}

func cachedAXIsProcessTrusted(forceRefresh: Bool = false) -> Bool {
    TCCPermissionCache.shared.axTrusted(forceRefresh: forceRefresh)
}

func cachedCGPreflightPostEventAccess(forceRefresh: Bool = false) -> Bool {
    TCCPermissionCache.shared.keyboardAccess(forceRefresh: forceRefresh)
}

func canonicalConversationID(_ raw: String?) -> String? {
    guard let raw, !raw.isEmpty else { return nil }
    if raw.hasPrefix("sidebar.conversation.") { return raw }
    return "sidebar.conversation." + (raw.hasPrefix("c_") ? raw : "c_" + raw)
}

func normalizedWindowTitle(_ raw: String) -> String {
    var title = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    for prefix in ["Gemini - ", "Gemini — "] where title.hasPrefix(prefix) {
        title = String(title.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        break
    }
    return ["Gemini", "新对话", "New chat", "New conversation"].contains(title) ? "" : title
}

func normalizedSidebarTitle(_ raw: String) -> String {
    let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if let first = text.first, first == "“" || first == "\"",
       let end = text.lastIndex(of: first == "“" ? "”" : "\""), end != text.startIndex,
       end == text.index(before: text.endIndex) || SidebarTaskStatus(description: text) != .unlabelled {
        return String(text[text.index(after: text.startIndex)..<end])
    }
    return text
}

func uniqueTitleMatch(_ title: String, entries: [String: String]) -> String? {
    guard !title.isEmpty else { return nil }
    let matches = entries.filter { $0.value == title }
    return matches.count == 1 ? matches.first?.key : nil
}

let geminiLoginButtons: Set<String> = ["tab_stop_登录", "tab_stop_Sign in", "tab_stop_Sign In", "tab_stop_Log in"]

func mayBeSignInWindow(title: String, width: CGFloat?) -> Bool {
    // The sign-in sheet is compact, and its title can be localized or absent.
    if let width, width > 0, width < 600 { return true }
    return ["登录 Gemini", "Sign in to Gemini", "Log in to Gemini", "Welcome to Gemini", "欢迎使用 Gemini"].contains(title)
}

func isGeminiLoginWindow(_ window: AXUIElement) -> Bool {
    guard mayBeSignInWindow(title: label(window), width: AutomaticConfirmation.axWindowFrame(window)?.width) else { return false }
    // AX groups may be flattened by an inspector. Reuse the actual health walk.
    return nativeHealth(deadline: Date().timeIntervalSince1970 + 0.75)["status"] as? String == "login_required"
}

func nativeWindowStatus(identifiers: Set<String>, roles: Set<String>) -> String {
    if !identifiers.isDisjoint(with: geminiLoginButtons) && !roles.contains("AXTextArea") { return "login_required" }
    if identifiers.contains(where: { $0.hasPrefix("AccessDeniedView.") }) { return "account_unavailable" }
    if !roles.isDisjoint(with: ["AXSheet", "AXDialog"]) || identifiers.contains("open-panel") { return "gemini_dialog" }
    if identifiers.contains("gemini_search_view") { return "search_open" }
    if roles.contains("AXTextArea") || identifiers.contains("stop_button") { return "ready" }
    return "window_not_ready"
}

let chatComposerNames = ["问问 Gemini", "Ask Gemini"]
let taskComposerNames = ["分配任务", "描述任务", "接下来做什么？", "Assign a task", "Describe a task", "What should we do next?"]

func isFocusedComposer(role: String?, focused: Bool?, enabled: Bool?, sameWindow: Bool, names: [String]) -> Bool {
    role == "AXTextArea" && focused == true && enabled != false && sameWindow &&
        names.contains { chatComposerNames.contains($0) || taskComposerNames.contains($0) }
}

// Read-only admission for new work. Keep ping independent of AX, and do not
// open, raise, type into or move any window while a scheduler is probing it.
func submissionReadiness(support: URL, display: AgentDisplay?, deadline: TimeInterval, recentSidebar: Bool) -> String {
    guard cachedAXIsProcessTrusted() else { return "accessibility_required" }
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first else {
        return "app_not_running"
    }
    let root = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(root, 0.35)
    guard let fields = batchAttrs(root, ["AXWindows", "AXFocusedWindow"]),
          let windows = fields[0] as? [AXUIElement] else { return "submission_probe_unavailable" }
    guard let window = asAXElement(fields[1] as AnyObject) ?? windows.first else { return "window_not_ready" }
    AXUIElementSetMessagingTimeout(window, 0.25)
    if !recentSidebar || mayBeSignInWindow(title: label(window), width: AutomaticConfirmation.axWindowFrame(window)?.width) {
        let health = nativeHealth(deadline: deadline)["status"] as? String ?? "submission_probe_unavailable"
        guard health == "ready" else { return health }
    }
    guard let info = batchAttrs(window, ["AXModal", "AXIdentifier", "AXMinimized", "AXSheets"]),
          Date().timeIntervalSince1970 < deadline else { return "submission_probe_unavailable" }
    if info[0] as? Bool == true || info[1] as? String == "open-panel" ||
        (info[3] as? [AXUIElement])?.isEmpty == false { return "gemini_dialog" }
    if info[2] as? Bool == true && !BridgeInputMode.load(support).allowsForeground { return "window_not_ready" }
    if !BridgeInputMode.load(support).allowsForeground &&
        (app.isActive || NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier) {
        guard let display, display.allowsActiveInput(window) else { return "background_unavailable" }
    }
    return "ready"
}

func nativeHealth(deadline: TimeInterval) -> [String: Any] {
    guard cachedAXIsProcessTrusted() else { return ["status": "accessibility_required"] }
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first else {
        return ["status": "app_not_running"]
    }
    let root = AXUIElementCreateApplication(app.processIdentifier)
    let end = min(deadline, Date().timeIntervalSince1970 + 2.0)
    var identifiers = Set<String>()
    var roles = Set<String>()
    var response: [String: Any] = ["status": "app_unresponsive", "app_pid": app.processIdentifier]
    func read(_ node: AXUIElement, _ keys: [String], timeout: TimeInterval = 0.35) -> [Any]? {
        let remaining = end - Date().timeIntervalSince1970
        guard remaining > 0 else { return nil }
        AXUIElementSetMessagingTimeout(node, Float(max(0.01, min(timeout, remaining))))
        return batchAttrs(node, keys)
    }
    AXUIElementSetMessagingTimeout(root, Float(max(0.01, min(0.65, end - Date().timeIntervalSince1970))))
    var rawRoot: CFArray?
    let rootErr = AXUIElementCopyMultipleAttributeValues(root, ["AXWindows", "AXFocusedUIElement"] as CFArray, [], &rawRoot)
    if rootErr == .apiDisabled { TCCPermissionCache.shared.invalidateAX() }
    guard rootErr == .success,
          let fields = rawRoot as? [Any], fields.count == 2,
          var pending = fields[0] as? [AXUIElement] else {
        if rootErr != .success { response["ax_error"] = Int(rootErr.rawValue) }
        return response
    }
    if pending.count == 1, let window = pending.first, let focus = asAXElement(fields[1] as AnyObject),
       let windowFrame = AutomaticConfirmation.axWindowFrame(window),
       (windowFrame.width >= 600 && windowFrame.height >= 400 || mayBeSignInWindow(title: label(window), width: windowFrame.width)),
       let input = read(focus, ["AXRole", "AXFocused", "AXEnabled", "AXWindow", "AXDescription", "AXPlaceholderValue"]),
       let owner = asAXElement(input[3] as AnyObject),
       isFocusedComposer(role: input[0] as? String, focused: input[1] as? Bool, enabled: input[2] as? Bool,
                         sameWindow: CFEqual(window, owner), names: input[4...].compactMap { $0 as? String }),
       let info = read(window, ["AXSubrole", "AXModal", "AXMinimized", "AXIdentifier", "AXChildren"]),
       info[0] as? String == "AXStandardWindow", info[1] as? Bool == false, info[2] as? Bool == false,
       let children = info[4] as? [AXUIElement], !children.isEmpty, children.count <= 16 {
        if let identifier = info[3] as? String { identifiers.insert(identifier) }
        for child in children {
            guard let values = read(child, ["AXRole", "AXIdentifier"]), let role = values[0] as? String else {
                return response
            }
            roles.insert(role)
            if let identifier = values[1] as? String { identifiers.insert(identifier) }
        }
        roles.insert("AXTextArea")
        response["status"] = nativeWindowStatus(identifiers: identifiers, roles: roles)
        return response
    }
    var visited = 0
    while visited < 110, let node = pending.popLast() {
        guard Date().timeIntervalSince1970 < end else { return response }
        visited += 1
        guard let fields = read(node, ["AXRole", "AXIdentifier", "AXChildren"]),
              let role = fields[0] as? String else { return response }
        roles.insert(role)
        if let identifier = fields[1] as? String { identifiers.insert(identifier) }
        if ["AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXUnknown"].contains(role),
           let children = fields[2] as? [AXUIElement] {
            pending.append(contentsOf: children)
        }
    }
    let status = nativeWindowStatus(identifiers: identifiers, roles: roles)
    if pending.isEmpty || status != "ready" { response["status"] = status }
    return response
}

struct Request: Decodable {
    var action: String
    let mode: String?
    let model: String?
    let modelSelectorLabel: String?
    let effort: String?
    let directory: String?
    let sharedFolder: String?
    let sharedFolderLabel: String?
    let files: [String]?
    let message: String?
    let marker: String?
    let continueMarker: String?
    let recoveryMarker: String?
    let recoveryAfter: String?
    let restartNativeRecovery: Bool?
    let conversationID: String?
    let conversation_id: String?
    var nativeConversationID: String? { canonicalConversationID(conversationID ?? conversation_id) }
    let dryRun: Bool?
    let confirmed: Bool?
    let scrollToBottom: Bool?
    let conversationTitle: String?
    let captureConversation: Bool?
    let priorMatches: Int?
    let previousPromptID: String?
    let previousPromptText: String?
    let previousReplyHash: String?
    let recoverStalledTurn: Bool?
    let recoverUniquePrompt: Bool?
    let requireTrailingPrompt: Bool?
    let verifyDelivery: Bool?
    let allowUnlabelledLookup: Bool?
    let bypassSidebarCache: Bool?
    let followSidebar: Bool?
    var allowScrollReveal: Bool?
    let longPollMs: Int?
    let cachedReplyText: String?
    let inputQuestion: String?
    let inputOptions: [String]?
    let inputChoice: String?
    let inputChoices: [String]?
    let windowTitle: String?
    let limit: Int?
    let watchPriority: Int?
    let watchTTL: Double?
    let sinceVersion: UInt64?
    let sinceProgressVersion: UInt64?
    var skipBaselineScan: Bool?
    var deadline: TimeInterval
}

// A second display shares the login session's cursor, focus and pasteboard.
// Decide at the operation boundary, including fallback paths after an AX timeout.
enum BridgeInputMode: String {
    case strict, smart, foreground

    static func load(_ support: URL) -> Self {
        let file = support.appendingPathComponent("input-mode")
        let name = (try? String(contentsOf: file, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
        return name.flatMap(Self.init(rawValue:)) ?? .strict
    }

    func permitsForeground(idle: TimeInterval) -> Bool {
        self == .foreground || (self == .smart && idle.isFinite && idle >= 30)
    }

    var allowsForeground: Bool {
        if self != .smart { return self == .foreground }
        return permitsForeground(idle: Self.hidIdle)
    }

    static var hidIdle: TimeInterval {
        let types: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .mouseMoved, .leftMouseDown, .leftMouseUp,
            .rightMouseDown, .rightMouseUp, .otherMouseDown, .otherMouseUp, .scrollWheel,
            .leftMouseDragged, .rightMouseDragged, .otherMouseDragged]
        return types.map { CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: $0) }.min() ?? 0
    }
}

struct BridgeError: Error {
    let code: String
    let detail: String

    init(_ code: String, _ detail: String) {
        self.code = code
        self.detail = detail
    }
}

func checkSubmissionCancellation(in folder: URL) throws {
    if FileManager.default.fileExists(atPath: folder.appendingPathComponent("cancelled").path) {
        throw BridgeError("submission_cancelled", "Gemini submission cancelled before sending.")
    }
}

func batchAttrs(_ item: AXUIElement, _ keys: [String]) -> [Any]? {
    var raw: CFArray?
    let err = AXUIElementCopyMultipleAttributeValues(item, keys as CFArray, [], &raw)
    if err == .apiDisabled { TCCPermissionCache.shared.invalidateAX() }
    guard err == .success,
          let values = raw as? [Any], values.count == keys.count else { return nil }
    return values
}

func attr(_ item: AXUIElement, _ key: String) -> AnyObject? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(item, key as CFString, &value)
    if err == .apiDisabled { TCCPermissionCache.shared.invalidateAX() }
    guard err == .success else { return nil }
    return value
}

func asAXElement(_ value: AnyObject?) -> AXUIElement? {
    guard let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return unsafeBitCast(value, to: AXUIElement.self)
}

func firstResolved<Element, Result>(_ elements: [Element], _ resolve: (Element) -> Result?) -> Result? {
    for element in elements {
        if let resolved = resolve(element) { return resolved }
    }
    return nil
}

func label(_ item: AXUIElement, _ key: String = "AXTitle") -> String {
    attr(item, key) as? String ?? ""
}

func isAttachmentPreview(_ labels: [String]) -> Bool {
    labels.contains { ["预览附件", "預覽附件", "preview attachment", "preview file"].contains($0.lowercased()) }
}

func usableGeminiWindow(_ window: AXUIElement, minimum: CGSize = CGSize(width: 600, height: 400)) -> Bool {
    guard let info = batchAttrs(window, ["AXSubrole", "AXModal", "AXMinimized", "AXFullScreen"]),
          info[0] as? String == "AXStandardWindow", info[1] as? Bool == false,
          info[2] as? Bool == false, info[3] as? Bool != true,
          let frame = AutomaticConfirmation.axWindowFrame(window) else { return false }
    return frame.width >= minimum.width && frame.height >= minimum.height
}

func isCompactGeminiWindow(_ window: AXUIElement) -> Bool {
    guard let frame = AutomaticConfirmation.axWindowFrame(window) else { return true }
    return frame.width < 600 || frame.height < 400
}

func attachmentAppeared(names: [String], before: [Set<String>], after: [Set<String>]) -> Bool {
    func count(_ items: [Set<String>]) -> Int {
        items.filter { !$0.isDisjoint(with: names) }.count
    }
    return count(after) > count(before)
}

func isAttachmentUploadRetry(role: String, description: String, help: String, target: String) -> Bool {
    let description = description.lowercased()
    return role == "AXButton" && help == target &&
        ["重新尝试上传", "重试上传", "retry upload", "retry attachment"]
            .contains(where: description.contains)
}

func isAttachmentUploadWarning(role: String, value: String, help: String, target: String) -> Bool {
    let value = value.lowercased()
    return role == "AXStaticText" && help == target && (value == "warning" || value == "警告")
}

func attachmentRow<Element>(in root: Element, named name: String, continuing: () -> Bool,
                            read: (Element) -> (role: String, value: String?, children: [Element])?)
    -> (list: Element, row: Element)? {
    var pending: [(Element, Element?, Element?, Int)] = [(root, nil, nil, 0)]
    while let (element, list, row, depth) = pending.popLast() {
        guard continuing() else { return nil }
        guard depth < 28, let fields = read(element) else { continue }
        if fields.role == "AXTextField", fields.value == name, let list, let row { return (list, row) }
        if ["AXOutline", "AXScrollBar", "AXImage", "AXSplitter", "AXButton"].contains(fields.role) { continue }
        // Only the file browser's ListView is promoted to AXFileList by the
        // caller. The Favorites sidebar also has the AXOutline role.
        let container = fields.role == "AXList" || fields.role == "AXFileList"
        let owner = container ? element : list
        let candidate = container ? nil : (fields.role == "AXRow" || (fields.role == "AXGroup" && row == nil) ? element : row)
        for child in fields.children.reversed() {
            pending.append((child, owner, owner == nil ? nil : candidate, depth + 1))
        }
    }
    return nil
}

private let sidebarCacheLock = NSLock()
private var cachedSidebarWindow: AXUIElement?
private var cachedSidebarOutline: AXUIElement?

func findSidebar(in window: AXUIElement, depthLimit: Int, continuing: () -> Bool) -> AXUIElement? {
    guard continuing() else { return nil }
    sidebarCacheLock.lock()
    let cachedW = cachedSidebarWindow
    let cachedO = cachedSidebarOutline
    sidebarCacheLock.unlock()
    if let cw = cachedW, let co = cachedO, CFEqual(cw, window) {
        var rawCached: CFArray?
        if AXUIElementCopyMultipleAttributeValues(co, ["AXRole", "AXWindow"] as CFArray, [], &rawCached) == .success,
           let fields = rawCached as? [Any], fields.count == 2,
           (fields[0] as? String) == "AXOutline" {
            let ownerRef = fields[1] as AnyObject
            if CFGetTypeID(ownerRef) == AXUIElementGetTypeID(), CFEqual(ownerRef, window) {
                return co
            }
        }
    }
    sidebarCacheLock.lock()
    cachedSidebarWindow = nil
    cachedSidebarOutline = nil
    sidebarCacheLock.unlock()
    var level = [window]
    for _ in 0...depthLimit {
        var next: [AXUIElement] = []
        for element in level {
            guard continuing() else { return nil }
            var raw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(element, ["AXRole", "AXChildren"] as CFArray, [], &raw) == .success,
                  let fields = raw as? [Any], fields.count == 2, let role = fields[0] as? String else { continue }
            if role == "AXOutline" {
                sidebarCacheLock.lock()
                cachedSidebarWindow = window
                cachedSidebarOutline = element
                sidebarCacheLock.unlock()
                return element
            }
            if ["AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXUnknown"].contains(role),
               let children = fields[1] as? [AXUIElement] {
                next.append(contentsOf: children)
            }
        }
        if next.isEmpty { break }
        level = next
    }
    return nil
}

func nodesWithRoles(_ item: AXUIElement, skipSidebar: Bool = true, skipRows: Bool = false,
                    deadline: TimeInterval? = nil, interrupted: () -> Bool = { false }) -> [(AXUIElement, String)] {
    var result: [(AXUIElement, String)] = []
    let leafRoles: Set<String> = [
        "AXScrollBar", "AXImage", "AXSplitter",
        "AXStaticText", "AXTextArea", "AXTextField",
        "AXCheckBox", "AXRadioButton", "AXProgressIndicator",
    ]
    func visit(_ element: AXUIElement, depth: Int, preferRoleOnly: Bool = false) -> String {
        guard depth < 28, !interrupted(), deadline.map({ Date().timeIntervalSince1970 < $0 }) ?? true else { return "" }
        let role: String
        let children: [AXUIElement]
        if preferRoleOnly {
            role = label(element, "AXRole")
            guard !skipSidebar || role != "AXOutline" else { return role }
            result.append((element, role))
            guard !leafRoles.contains(role), depth == 0 || role != "AXMenuBar" else { return role }
            guard !skipRows || role != "AXRow" else { return role }
            children = attr(element, "AXChildren") as? [AXUIElement] ?? []
        } else {
            if let values = batchAttrs(element, ["AXRole", "AXChildren"]) {
                role = values[0] as? String ?? ""
                children = values[1] as? [AXUIElement] ?? []
            } else {
                role = label(element, "AXRole")
                children = attr(element, "AXChildren") as? [AXUIElement] ?? []
            }
            guard !skipSidebar || role != "AXOutline" else { return role }
            result.append((element, role))
            guard !leafRoles.contains(role), depth == 0 || role != "AXMenuBar" else { return role }
            guard !skipRows || role != "AXRow" else { return role }
        }
        if skipRows && (role == "AXTable" || role == "AXList"),
           let axRows = attr(element, "AXRows") as? [AXUIElement], !axRows.isEmpty {
            result.reserveCapacity(result.count + axRows.count)
            for row in axRows {
                result.append((row, "AXRow"))
            }
            return role
        }
        var sawRowChild = false
        for child in children {
            if interrupted() { return role }
            let childRole = visit(child, depth: depth + 1, preferRoleOnly: skipRows && sawRowChild)
            if childRole == "AXRow" { sawRowChild = true }
        }
        return role
    }
    _ = visit(item, depth: 0)
    return result
}

func nodes(_ item: AXUIElement, skipSidebar: Bool = true, skipRows: Bool = false,
           deadline: TimeInterval? = nil, interrupted: () -> Bool = { false }) -> [AXUIElement] {
    nodesWithRoles(item, skipSidebar: skipSidebar, skipRows: skipRows, deadline: deadline, interrupted: interrupted).map { $0.0 }
}

func submissionPending(in support: URL) -> Bool {
    for name in ["stop-priority.lock", "send-priority.lock"] {
        let lock = open(support.appendingPathComponent(name).path, O_RDONLY | O_NOFOLLOW)
        guard lock >= 0 else { continue }
        let held = flock(lock, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK
        if !held {
            _ = flock(lock, LOCK_UN)
        }
        close(lock)
        if held {
            return true
        }
    }
    return false
}

func labels(_ item: AXUIElement) -> [String] {
    let keys = ["AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]
    guard let values = batchAttrs(item, keys) else {
        return keys.map { label(item, $0) }
    }
    return values.map { $0 as? String ?? "" }
}

func isMatchingButton(_ item: AXUIElement, _ names: [String]) -> Bool {
    let keys = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]
    guard let values = batchAttrs(item, keys) else {
        guard ["AXButton", "AXMenuItem", "AXRadioButton"].contains(label(item, "AXRole")) else { return false }
        return names.contains(label(item, "AXIdentifier")) ||
            ["AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"].contains { names.contains(label(item, $0)) }
    }
    guard let role = values[0] as? String,
          ["AXButton", "AXMenuItem", "AXRadioButton"].contains(role) else { return false }
    if let identifier = values[1] as? String, names.contains(identifier) { return true }
    return values[2...5].contains { ($0 as? String).map { names.contains($0) } ?? false }
}

func button(_ items: [AXUIElement], _ names: [String]) -> AXUIElement? {
    items.first { isMatchingButton($0, names) }
}

private let inlineCopyButtonDescriptions: Set<String> = [
    "复制表格", "copy table", "複製表格",
    "复制代码", "copy code", "複製程式碼", "复制代码块", "copy code block",
]

func isInlineCopyButton(_ item: AXUIElement) -> Bool {
    guard isMatchingButton(item, ["copy-button"]) else { return false }
    let keys = ["AXTitle", "AXDescription", "AXValue"]
    let texts: [String]
    if let values = batchAttrs(item, keys) {
        texts = values.compactMap { $0 as? String }
    } else {
        texts = keys.map { label(item, $0) }
    }
    return texts.contains { raw in
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return inlineCopyButtonDescriptions.contains(lower)
    }
}

func isResponseCopyButton(_ item: AXUIElement) -> Bool {
    isMatchingButton(item, ["copy-button"]) && !isInlineCopyButton(item)
}

func normalizedPrompt(_ text: String) -> String {
    text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
}

private let composerKnownPlaceholders: Set<String> = [
    "问问 gemini", "ask gemini", "向 gemini 提问",
    "问问 gemini...", "ask gemini...", "问问 gemini…", "ask gemini…",
    "输入提示", "enter a prompt", "enter a prompt here"
]

func isBlankComposerText(_ text: String, placeholder: String? = nil) -> Bool {
    let cleaned = text
        .replacingOccurrences(of: "\u{200B}", with: "")
        .replacingOccurrences(of: "\u{200C}", with: "")
        .replacingOccurrences(of: "\u{200D}", with: "")
        .replacingOccurrences(of: "\u{2060}", with: "")
        .replacingOccurrences(of: "\u{FEFF}", with: "")
        .replacingOccurrences(of: "\u{00AD}", with: "")
        .replacingOccurrences(of: "\u{FFFC}", with: "")
        .replacingOccurrences(of: "\u{00A0}", with: " ")
        .replacingOccurrences(of: "\u{2028}", with: "\n")
        .replacingOccurrences(of: "\u{2029}", with: "\n")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    if cleaned.isEmpty { return true }
    if let placeholder {
        let cleanedPlaceholder = placeholder.trimmingCharacters(in: .whitespacesAndNewlines)
        if !cleanedPlaceholder.isEmpty && cleaned == cleanedPlaceholder { return true }
    }
    return composerKnownPlaceholders.contains(cleaned.lowercased())
}

private let bridgeGeneratedDraftPrefixes: [String] = [
    "[本机工具]",
    "[Bridge file access]",
    "[Gemini Bridge ",
    "<tool_result ",
    "<tool_result>",
]

func isBridgeGeneratedDraft(_ text: String) -> Bool {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return false }
    return bridgeGeneratedDraftPrefixes.contains { trimmed.hasPrefix($0) }
}

enum ComposerDraftState {
    case blank(String)
    case draft(String)
    case unreadable(AXError)

    var isBlank: Bool {
        if case .blank = self { return true }
        return false
    }

    var isDraft: Bool {
        if case .draft = self { return true }
        return false
    }

    var isUserDraft: Bool {
        if case .draft(let text) = self { return !isBridgeGeneratedDraft(text) }
        return false
    }
}

func readComposerDraftState(_ input: AXUIElement, retries: Int = 1) -> ComposerDraftState {
    var lastError: AXError = .failure
    for attempt in 0...max(0, retries) {
        var raw: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(input, "AXValue" as CFString, &raw)
        switch err {
        case .success:
            let text = raw as? String ?? ""
            if isBlankComposerText(text) {
                return .blank(text)
            }
            let placeholder = attr(input, "AXPlaceholderValue") as? String
            if isBlankComposerText(text, placeholder: placeholder) {
                return .blank(text)
            }
            return .draft(text)
        case .noValue, .attributeUnsupported:
            return .blank("")
        default:
            lastError = err
            if attempt < retries {
                Thread.sleep(forTimeInterval: 0.15)
            }
        }
    }
    return .unreadable(lastError)
}

func replyFingerprint(_ text: String) -> String {
    SHA256.hash(data: Data(normalizedPrompt(MarkdownReply.cleanAX(text)).utf8)).map { String(format: "%02x", $0) }.joined()
}

func isGeminiFailurePlaceholder(_ text: String) -> Bool {
    guard text.utf8.count < 256 else { return false }
    let normalized = normalizedPrompt(MarkdownReply.cleanAX(text))
    let compact = normalized.replacingOccurrences(of: #"[，。！？,.!?]"#, with: "", options: .regularExpression)
    return compact == "Something went wrong Please try again later" ||
        compact.replacingOccurrences(of: " ", with: "") == "出了点问题请稍后重试"
}

func isGeminiStoppedResponseMarker(_ text: String) -> Bool {
    guard text.utf8.count < 128 else { return false }
    let normalized = normalizedPrompt(MarkdownReply.cleanAX(text))
    let compact = normalized.replacingOccurrences(of: #"[，。！？,.!?]"#, with: "", options: .regularExpression)
    return compact == "You stopped this response" ||
        compact.replacingOccurrences(of: " ", with: "") == "你已让系统停止回答"
}

func isGeminiWaitingForInputStatus(_ text: String) -> Bool {
    guard text.utf8.count < 128 else { return false }
    let normalized = normalizedPrompt(MarkdownReply.cleanAX(text))
    let compact = normalized.replacingOccurrences(of: #"[，。！？,.!?…]"#, with: "", options: .regularExpression)
    let lower = compact.lowercased()
    let tight = compact.replacingOccurrences(of: " ", with: "")
    return ["waiting for input", "waiting for your input", "needs input", "needs your input", "input required"].contains(lower) ||
        ["正在等待输入", "等待输入", "需要输入", "需要输入内容", "需要輸入", "需要輸入內容", "等待确认", "等待確認"].contains(tight)
}

func isGeminiThinkingStatus(_ text: String) -> Bool {
    guard text.utf8.count < 128 else { return false }
    let normalized = normalizedPrompt(MarkdownReply.cleanAX(text))
    let compact = normalized.replacingOccurrences(of: #"[，。！？,.!?…]"#, with: "", options: .regularExpression)
    let lower = compact.lowercased()
    return ["thinking", "deep thinking", "running", "starting"].contains(lower) ||
        ["正在深入思考", "正在思考", "思考中", "正在运行", "正在启动"].contains(compact.replacingOccurrences(of: " ", with: ""))
}

func isGeminiTransientStatusText(_ text: String) -> Bool {
    isGeminiStoppedResponseMarker(text) || isGeminiWaitingForInputStatus(text) || isGeminiThinkingStatus(text)
}

func matchesBoundPromptText(_ candidate: String, prompt: String) -> Bool {
    let cleanCandidate = normalizedPrompt(MarkdownReply.cleanAX(candidate))
    let cleanPrompt = normalizedPrompt(MarkdownReply.cleanAX(prompt))
    guard !cleanCandidate.isEmpty, !cleanPrompt.isEmpty else { return false }
    if cleanCandidate == cleanPrompt { return true }
    let prefix = cleanCandidate.trimmingCharacters(in: CharacterSet(charactersIn: "…."))
    if prefix.count >= 80 && prefix.count < cleanCandidate.count && cleanPrompt.hasPrefix(prefix) {
        return true
    }
    // Rich link chips (e.g. URLs pasted from T3) can drop or insert whitespace around links.
    let compactCandidate = cleanCandidate.replacingOccurrences(of: " ", with: "")
    let compactPrompt = cleanPrompt.replacingOccurrences(of: " ", with: "")
    if compactPrompt.count >= 16 && (compactCandidate == compactPrompt ||
        (prefix.count >= 80 && compactPrompt.hasPrefix(prefix.replacingOccurrences(of: " ", with: "")))) {
        return true
    }
    return false
}

struct UnanchoredPromptMatcher {
    let priorMatches: Int
    let recoverUniquePrompt: Bool
    let requireTrailing: Bool
    private(set) var matches = 0
    private(set) var promptIndex: Int?

    init(priorMatches: Int, recoverUniquePrompt: Bool, requireTrailing: Bool = false) {
        self.priorMatches = priorMatches
        self.recoverUniquePrompt = recoverUniquePrompt
        self.requireTrailing = requireTrailing
    }

    mutating func observe(index: Int, matchesPrompt: Bool) -> Bool {
        if recoverUniquePrompt && promptIndex != nil {
            promptIndex = nil
            return false
        }
        if matchesPrompt {
            matches += 1
            if matches > priorMatches {
                promptIndex = index
            }
        } else if requireTrailing && promptIndex != nil {
            // Before the newly submitted turn has been observed, an older match followed
            // by a different prompt heading cannot be our brand-new trailing submission.
            promptIndex = nil
        }
        return true
    }
}

struct TurnRowSignal {
    let hasFailure: Bool
    let isWaitingForInput: Bool
    let isThinking: Bool
    let hasCopyButton: Bool
    let hasExplicitStoppedMarker: Bool
    let hasReadableReply: Bool
    let hasArtifactPreview: Bool
}

enum TurnObservationOutcome: Equatable {
    case failure
    case stoppedEmpty
    case completed(rowIndex: Int, viaCopyButton: Bool)
    case waitingForInput
    case thinking
    case sidebarAttention
    case idle
}

enum TurnStateClassifier {
    static func classify(rows: [TurnRowSignal], sidebarStatus: SidebarTaskStatus, toolbarDone: Bool,
                         allowScrollReveal: Bool, hasInitialError: Bool) -> (outcome: TurnObservationOutcome, done: Bool, artifactOnly: Bool) {
        // Stale toolbar "已完成" from a previous turn must never override an active/attention sidebar status.
        let done = (sidebarStatus != .running && sidebarStatus != .attention) && (sidebarStatus.hasResult || toolbarDone)
        var hasError = hasInitialError
        var stoppedEmpty = false
        var candidate: (index: Int, viaCopy: Bool)?
        var artifactOnly = false
        var waitingForInput = false
        var thinking = false

        for (idx, row) in rows.enumerated() {
            if row.hasFailure {
                hasError = true
                stoppedEmpty = false
                candidate = nil
                artifactOnly = false
                waitingForInput = false
                thinking = false
                continue
            }
            if row.isWaitingForInput {
                waitingForInput = true
                thinking = false
                candidate = nil
                artifactOnly = false
                continue
            }
            if row.hasCopyButton, row.hasReadableReply || ((done || allowScrollReveal) && !hasError) {
                hasError = false
                stoppedEmpty = false
                candidate = (idx, true)
                artifactOnly = !row.hasReadableReply && row.hasArtifactPreview
                waitingForInput = false
                thinking = false
            } else if row.hasExplicitStoppedMarker {
                waitingForInput = false
                thinking = false
                if row.hasReadableReply {
                    hasError = false
                    stoppedEmpty = false
                    candidate = (idx, false)
                    artifactOnly = false
                } else {
                    hasError = false
                    stoppedEmpty = true
                    candidate = nil
                    artifactOnly = false
                }
            } else if row.isThinking {
                thinking = true
                candidate = nil
                artifactOnly = false
            }
        }

        if hasError { return (.failure, done, artifactOnly) }
        if stoppedEmpty { return (.stoppedEmpty, done, false) }
        if let candidate {
            return (.completed(rowIndex: candidate.index, viaCopyButton: candidate.viaCopy), done, artifactOnly)
        }
        if waitingForInput { return (.waitingForInput, done, false) }
        if thinking { return (.thinking, done, false) }
        if sidebarStatus == .attention { return (.sidebarAttention, done, false) }
        return (.idle, done, artifactOnly)
    }
}

enum ReplyBody {
    static func taskNodes<Element>(_ content: [Element], copy: Element,
                                   children: (Element) -> [Element], matches: (Element, Element) -> Bool) -> [Element] {
        guard let row = content.first else { return [] }
        for cell in children(row) {
            for message in children(cell) {
                let siblings = children(message)
                if let footer = siblings.lastIndex(where: { sibling in
                    matches(sibling, copy) || children(sibling).contains { matches($0, copy) }
                }) {
                    return Array(siblings[..<footer])
                }
            }
        }
        return generalTaskNodes(row: row, copy: copy, children: children, matches: matches)
    }

    private static func pathToCopy<Element>(_ current: Element, copy: Element, depth: Int,
                                            children: (Element) -> [Element],
                                            matches: (Element, Element) -> Bool) -> [Element]? {
        if matches(current, copy) { return [current] }
        guard depth < 10 else { return nil }
        for child in children(current) {
            if let sub = pathToCopy(child, copy: copy, depth: depth + 1, children: children, matches: matches) {
                return [current] + sub
            }
        }
        return nil
    }

    private static func generalTaskNodes<Element>(row: Element, copy: Element,
                                                  children: (Element) -> [Element],
                                                  matches: (Element, Element) -> Bool) -> [Element] {
        guard let path = pathToCopy(row, copy: copy, depth: 0, children: children, matches: matches),
              path.count >= 2 else { return [] }
        if path.count >= 3 {
            for index in stride(from: path.count - 3, through: 0, by: -1) {
                let siblings = children(path[index])
                let branch = path[index + 1]
                if let footerIndex = siblings.lastIndex(where: { matches($0, branch) }), footerIndex > 0 {
                    return Array(siblings[..<footerIndex])
                }
            }
        }
        let parentSiblings = children(path[path.count - 2])
        if let footerIndex = parentSiblings.lastIndex(where: { matches($0, copy) }), footerIndex > 0 {
            return Array(parentSiblings[..<footerIndex])
        }
        return []
    }

    static func needsClipboardMarkdown(roles: [String], identifiers: [String], rawText: String) -> Bool {
        if rawText.isEmpty || rawText.contains("\u{FFFC}") || rawText.contains("\u{2060}") { return true }
        if rawText.contains("\n") || rawText.count >= 80 { return true }
        if roles.contains(where: { ["AXLink", "AXTable", "AXList"].contains($0) }) { return true }
        return identifiers.contains {
            $0 == "copy-table-button" || $0.hasPrefix("code-widget-") || $0.hasPrefix("copy-button-copy-button")
        }
    }
}

enum MarkdownReply {
    static func imageSource(_ value: Any?) -> String? {
        let source = (value as? URL)?.absoluteString ?? value as? String
        guard let source, source.hasPrefix("https://lh3.googleusercontent.com/gg/") ||
                source.hasPrefix("https://lh3.googleusercontent.com/gg-dl/") else { return nil }
        return source
    }

    static func cleanAX(_ text: String) -> String {
        text.replacingOccurrences(of: "\u{FFFC}", with: "").replacingOccurrences(of: "\u{2060}", with: "")
    }

    static func alnumScalars(_ text: String) -> String {
        String(String.UnicodeScalarView(text.unicodeScalars.lazy.filter { CharacterSet.alphanumerics.contains($0) }))
    }

    static func isTruncatedMarkdown(_ markdown: String, comparedTo plain: String) -> Bool {
        let plainAlnum = alnumScalars(plain)
        let mdAlnum = alnumScalars(markdown)
        if plainAlnum.isEmpty { return false }
        if mdAlnum.isEmpty { return true }
        if plainAlnum.count < 40 { return false }
        if mdAlnum.count < Int(Double(plainAlnum.count) * 0.92) {
            return true
        }
        if plainAlnum.count >= 80 && mdAlnum.count + 20 < plainAlnum.count {
            let tailAnchor = String(plainAlnum.suffix(12))
            let mdTail = String(mdAlnum.suffix(120))
            if !mdTail.contains(tailAnchor) {
                return true
            }
        }
        return false
    }

    static func preferCompleteMarkdown(_ markdown: String?, plain: String) -> String? {
        guard let markdown = markdown?.trimmingCharacters(in: .whitespacesAndNewlines),
              !markdown.isEmpty else { return nil }
        let cleanPlain = cleanAX(plain).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanPlain.isEmpty else { return markdown }
        if isTruncatedMarkdown(markdown, comparedTo: cleanPlain) {
            return nil
        }
        return markdown
    }

    static func fromHTML(_ html: String) -> (markdown: String?, mediaURLs: [String])? {
        guard let document = try? XMLDocument(xmlString: html, options: [.documentTidyHTML, .nodeLoadExternalEntitiesNever]),
              let body = try? document.nodes(forXPath: "//*[local-name()='body']").first else { return nil }
        let text = render(body).trimmingCharacters(in: .whitespacesAndNewlines)
        let images = (try? body.nodes(forXPath: ".//*[local-name()='img']")) ?? []
        let sources = images.compactMap { imageSource(($0 as? XMLElement)?.attribute(forName: "src")?.stringValue) }
        return (text.isEmpty ? nil : text, sources)
    }

    private static func render(_ node: XMLNode) -> String {
        if node.kind == .text {
            return (node.stringValue ?? "").replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
                .replacingOccurrences(of: #"([\\`*_\[\]<>~])"#, with: #"\\$1"#, options: .regularExpression)
        }
        guard let element = node as? XMLElement else { return "" }
        let children = element.children ?? []
        let tag = element.localName ?? ""
        func contents() -> String { children.map(render).joined() }
        func block(_ text: String) -> String { "\n\n" + text.trimmingCharacters(in: .whitespacesAndNewlines) + "\n\n" }
        switch tag {
        case "head", "script", "style": return ""
        case "h1", "h2", "h3", "h4", "h5", "h6":
            return block(String(repeating: "#", count: Int(tag.dropFirst()) ?? 1) + " " + contents())
        case "p", "div", "section": return block(contents())
        case "br": return "  \n"
        case "hr": return block("---")
        case "b", "strong": return "**" + contents().trimmingCharacters(in: .whitespacesAndNewlines) + "**"
        case "i", "em": return "*" + contents().trimmingCharacters(in: .whitespacesAndNewlines) + "*"
        case "s", "del", "strike": return "~~" + contents().trimmingCharacters(in: .whitespacesAndNewlines) + "~~"
        case "a":
            let text = contents().trimmingCharacters(in: .whitespacesAndNewlines)
            guard let href = element.attribute(forName: "href")?.stringValue,
                  let url = URL(string: href), let scheme = url.scheme?.lowercased(),
                  ["http", "https", "mailto"].contains(scheme), !text.isEmpty else { return text }
            return "[\(text)](<\(url.absoluteString)>)"
        case "img": return element.attribute(forName: "alt")?.stringValue ?? ""
        case "code":
            let text = (element.stringValue ?? "").replacingOccurrences(of: "\n", with: " ")
            let delimiter = fence(for: text, minimum: 1)
            let padding = text.hasPrefix("`") || text.hasSuffix("`") || text.hasPrefix(" ") || text.hasSuffix(" ") ? " " : ""
            return delimiter + padding + text + padding + delimiter
        case "pre":
            let code = children.first { $0.localName == "code" } as? XMLElement
            var text = code?.stringValue ?? element.stringValue ?? ""
            if text.hasSuffix("\n") { text.removeLast() }
            let kind = code?.attribute(forName: "class")?.stringValue?.split(separator: " ").first { $0.hasPrefix("language-") }
            let language = kind.map { String($0.dropFirst("language-".count)) } ?? ""
            let delimiter = fence(for: text, minimum: 3)
            return block("\(delimiter)\(language)\n\(text)\n\(delimiter)")
        case "blockquote":
            let text = contents().trimmingCharacters(in: .whitespacesAndNewlines)
            return block(text.components(separatedBy: "\n").map { "> " + $0 }.joined(separator: "\n"))
        case "ul", "ol":
            let start = min(max(element.attribute(forName: "start")?.stringValue.flatMap(Int.init) ?? 1, 0), 999_999_999)
            let rows = children.filter { $0.localName == "li" }.enumerated().map { index, child in
                let prefix = tag == "ol" ? "\(start + index). " : "- "
                let text = render(child).trimmingCharacters(in: .whitespacesAndNewlines)
                    .replacingOccurrences(of: "\n\\s*\n(?=\\s*(?:- |[0-9]+\\. ))", with: "\n", options: .regularExpression)
                let lines = text.components(separatedBy: "\n")
                let indent = String(repeating: " ", count: prefix.count)
                return prefix + lines.joined(separator: "\n" + indent)
            }
            return block(rows.joined(separator: "\n"))
        case "table":
            let rows = children.flatMap { child in
                ["thead", "tbody", "tfoot"].contains(child.localName ?? "") ? child.children ?? [] : [child]
            }.filter { $0.localName == "tr" }.map { row in
                (row.children ?? []).filter { ["th", "td"].contains($0.localName ?? "") }.map { cell in
                    render(cell).trimmingCharacters(in: .whitespacesAndNewlines)
                        .replacingOccurrences(of: "\\s*\\n\\s*", with: " ", options: .regularExpression)
                        .replacingOccurrences(of: "|", with: "\\|")
                }
            }
            guard let width = rows.map(\.count).max(), width > 0 else { return contents() }
            func tableLine(_ cells: [String]) -> String {
                let padded = cells + Array(repeating: "", count: width - cells.count)
                return "| " + padded.joined(separator: " | ") + " |"
            }
            let header = [tableLine(rows[0]), tableLine(Array(repeating: "---", count: width))]
            let data = rows.dropFirst().map(tableLine)
            return block((header + data).joined(separator: "\n"))
        default: return contents()
        }
    }

    private static func fence(for text: String, minimum: Int) -> String {
        var delimiter = String(repeating: "`", count: minimum)
        while text.contains(delimiter) { delimiter += "`" }
        return delimiter
    }
}

struct ReadableReply {
    let text: String
    let markdown: String
    let needsCopy: Bool
    let mediaURLs: [String]
}

enum SidebarTaskStatus {
    case running, ready, attention, failed, unlabelled

    init(description: String) {
        let label = description.trimmingCharacters(in: .whitespacesAndNewlines)
        guard label.first == "“" || label.first == "\"",
              let separator = label.lastIndex(where: { $0 == "”" || $0 == "\"" }),
              separator != label.startIndex else {
            self = .unlabelled
            return
        }
        let suffix = label[label.index(after: separator)...].trimmingCharacters(in: .whitespaces)
        guard suffix.first == "，" || suffix.first == "," else {
            self = .unlabelled
            return
        }
        switch suffix.dropFirst().trimmingCharacters(in: .whitespaces).lowercased() {
        case "进行中", "正在运行", "正在启动", "in progress", "running", "starting": self = .running
        case "准备就绪", "已完成", "ready", "completed", "done": self = .ready
        case "需要注意", "需要确认", "需要输入", "需要输入内容", "需要輸入", "需要輸入內容",
             "needs attention", "attention required", "needs input", "input required": self = .attention
        case "失败", "任务失败", "已取消", "failed", "canceled", "cancelled": self = .failed
        default: self = .unlabelled
        }
    }

    var hasResult: Bool { self == .ready || self == .failed }
}

func isNativeQuestionAnswerSummary(_ text: String) -> Bool {
    let lines = text.split(whereSeparator: \.isNewline)
    guard lines.count >= 3, let title = lines.first, text.contains("\n\n") else { return false }
    return title.range(of: #"^(?:回答了\s*[1-9]\d*\s*个问题|Answered [1-9]\d* questions?)$"#,
                       options: .regularExpression) != nil
}

func conversationSearchRowID(for conversationID: String) -> String? {
    let prefix = "sidebar.conversation."
    guard conversationID.hasPrefix(prefix), conversationID.count > prefix.count else { return nil }
    return "gemini_search_row_" + conversationID.dropFirst(prefix.count)
}

func isConversationSearchCandidate(_ candidate: String, expectedID: String, title: String, labels: [String]) -> Bool {
    guard candidate.hasPrefix("gemini_search_row_") else { return false }
    if candidate == expectedID { return true }
    let phrase = normalizedPrompt(title)
    return !phrase.isEmpty && labels.contains { normalizedPrompt($0).localizedCaseInsensitiveContains(phrase) }
}

func canDismissBridgeSearch(newWindow: Bool, currentText: String?, ownedText: String, userInteracted: Bool) -> Bool {
    guard newWindow, !userInteracted, let currentText else { return false }
    return currentText.isEmpty || currentText == ownedText
}

func verifiedFirstConversation(_ id: String, previousID: String?,
                               markerVisible: () -> Bool, selectedID: () -> String?) -> String? {
    guard conversationSearchRowID(for: id) != nil, id != previousID,
          markerVisible(), selectedID() == id else { return nil }
    return id
}

func sleepBriefly() {
    if Thread.isMainThread {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.035))
    } else {
        Thread.sleep(forTimeInterval: 0.035)
    }
}

func sleepAdaptive(attempt: Int) {
    let delay: TimeInterval = attempt < 4 ? 0.01 : (attempt < 12 ? 0.025 : 0.06)
    if Thread.isMainThread {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: delay))
    } else {
        Thread.sleep(forTimeInterval: delay)
    }
}

func parseQuotaLabels(_ labelGroups: [[String]]) -> (fiveHour: [String: Any], weekly: [String: Any]) {
    let text = labelGroups.flatMap { group in
        var seen = Set<String>()
        return group.filter { !$0.isEmpty && seen.insert($0).inserted }
    }.joined(separator: " ")
    // Google labels the five-hour card "Current usage" in this desktop UI.
    let fiveHour = #"(?i)(?:五小时限额|5\s*小时限额|5[- ]hour (?:limit(?:s)?|usage)|five[- ]hour (?:limit(?:s)?|usage)|当前用量|current usage)\s*[:：]?\s*"#
    let weekly = #"(?i)(?:每周限额|weekly limit(?:s)?|weekly usage)\s*[:：]?\s*"#
    let used = #"(?i)(?:已使用\s*(\d{1,3})\s*%|(\d{1,3})\s*%\s*used|used\s*(\d{1,3})\s*%)"#
    let remaining = #"(?i)(?:剩余\s*(\d{1,3})\s*%|(\d{1,3})\s*%\s*(?:remaining|left))"#
    let reset = #"(?i)(?:重置时间\s*[:：]?|reset time\s*:?|resets?\s*(?:at|on|:)?)[ \t]*([^\n%]{0,80}?\d{1,2}:\d{2}(?:[ \t]*[ap]\.?m\.?)?)"#
    func groups(_ pattern: String, _ text: String) -> [String] {
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) else { return [] }
        return (1..<match.numberOfRanges).compactMap { Range(match.range(at: $0), in: text).map { String(text[$0]) } }
    }
    let footer = #"(?i)使用 AI 点数|高级设置|AI (?:points|credits)|advanced settings|learn more"#

    func quotaSection(_ text: String, heading: String, stopAt boundaries: [String]) -> String? {
        guard let start = text.range(of: heading, options: .regularExpression) else { return nil }
        let rest = text[start.upperBound...]
        let boundary = boundaries.compactMap {
            rest.range(of: $0, options: .regularExpression)?.lowerBound
        }.min() ?? rest.endIndex
        return rest[..<boundary].trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func fields(_ section: String?) -> [String: Any] {
        let text = section ?? ""
        let usedPercent = groups(used, text).compactMap(Int.init).first { (0...100).contains($0) }
        let shownRemaining = groups(remaining, text).compactMap(Int.init).first { (0...100).contains($0) }
        let remainingPercent = shownRemaining ?? usedPercent.map { 100 - $0 }
        let resetText = groups(reset, text).first?.trimmingCharacters(in: .whitespacesAndNewlines)
        return [
            "status": remainingPercent != nil && resetText != nil ? "ready" : "quota_fields_unavailable",
            "remaining_percent": remainingPercent as Any? ?? NSNull(),
            "remaining_source": shownRemaining != nil ? "displayed" : (usedPercent != nil ? "100_minus_displayed_used_percent" : "unavailable"),
            "used_percent": usedPercent as Any? ?? NSNull(),
            "reset_display": resetText as Any? ?? NSNull()
        ]
    }

    return (
        fields(quotaSection(text, heading: fiveHour, stopAt: [weekly, footer])),
        fields(quotaSection(text, heading: weekly, stopAt: [fiveHour, footer]))
    )
}

