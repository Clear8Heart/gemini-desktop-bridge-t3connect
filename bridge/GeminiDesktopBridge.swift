import AppKit
import Carbon
import ApplicationServices
import CryptoKit

let geminiID = "com.google.GeminiMacOS"
let nativeLauncher = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("bin/launch-gemini-native")
let usesNativeLauncher = FileManager.default.isExecutableFile(atPath: nativeLauncher.path)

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

func nativeWindowStatus(identifiers: Set<String>, roles: Set<String>) -> String {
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

func nativeHealth(deadline: TimeInterval) -> [String: Any] {
    guard AXIsProcessTrusted() else { return ["status": "accessibility_required"] }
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
    guard let fields = read(root, ["AXWindows", "AXFocusedUIElement"], timeout: 0.65),
          var pending = fields[0] as? [AXUIElement] else { return response }
    if pending.count == 1, let window = pending.first, let focus = asAXElement(fields[1] as AnyObject),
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
    let action: String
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
    var nativeConversationID: String? { canonicalConversationID(conversationID) }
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
    let followSidebar: Bool?
    var allowScrollReveal: Bool?
    let longPollMs: Int?
    let cachedReplyText: String?
    let inputQuestion: String?
    let inputOptions: [String]?
    let inputChoice: String?
    let windowTitle: String?
    let limit: Int?
    let deadline: TimeInterval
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
    guard AXUIElementCopyMultipleAttributeValues(item, keys as CFArray, [], &raw) == .success,
          let values = raw as? [Any], values.count == keys.count else { return nil }
    return values
}

func attr(_ item: AXUIElement, _ key: String) -> AnyObject? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(item, key as CFString, &value) == .success else { return nil }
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
        let owner = fields.role == "AXList" ? element : list
        let candidate = fields.role == "AXList" ? nil : (fields.role == "AXGroup" && row == nil ? element : row)
        for child in fields.children.reversed() {
            pending.append((child, owner, owner == nil ? nil : candidate, depth + 1))
        }
    }
    return nil
}

private var cachedSidebarWindow: AXUIElement?
private var cachedSidebarOutline: AXUIElement?

func findSidebar(in window: AXUIElement, depthLimit: Int, continuing: () -> Bool) -> AXUIElement? {
    guard continuing() else { return nil }
    if let cw = cachedSidebarWindow, let co = cachedSidebarOutline,
       CFEqual(cw, window), label(co, "AXRole") == "AXOutline" {
        return co
    }
    cachedSidebarWindow = nil
    cachedSidebarOutline = nil
    var level = [window]
    for _ in 0...depthLimit {
        var next: [AXUIElement] = []
        for element in level {
            guard continuing() else { return nil }
            var raw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(element, ["AXRole", "AXChildren"] as CFArray, [], &raw) == .success,
                  let fields = raw as? [Any], fields.count == 2, let role = fields[0] as? String else { continue }
            if role == "AXOutline" {
                cachedSidebarWindow = window
                cachedSidebarOutline = element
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
    let leafRoles: Set<String> = ["AXScrollBar", "AXImage", "AXSplitter"]
    func visit(_ element: AXUIElement, depth: Int) {
        guard depth < 28, !interrupted(), deadline.map({ Date().timeIntervalSince1970 < $0 }) ?? true else { return }
        let role: String
        let children: [AXUIElement]
        if let values = batchAttrs(element, ["AXRole", "AXChildren"]) {
            role = values[0] as? String ?? ""
            children = values[1] as? [AXUIElement] ?? []
        } else {
            role = label(element, "AXRole")
            children = attr(element, "AXChildren") as? [AXUIElement] ?? []
        }
        guard !skipSidebar || role != "AXOutline" else { return }
        result.append((element, role))
        guard !leafRoles.contains(role), depth == 0 || role != "AXMenuBar" else { return }
        guard !skipRows || role != "AXRow" else { return }
        for child in children {
            if interrupted() { return }
            visit(child, depth: depth + 1)
        }
    }
    visit(item, depth: 0)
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

func normalizedPrompt(_ text: String) -> String {
    text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
}

func isBlankComposerText(_ text: String) -> Bool {
    text.replacingOccurrences(of: "\u{200B}", with: "")
        .replacingOccurrences(of: "\u{2060}", with: "")
        .replacingOccurrences(of: "\u{FEFF}", with: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .isEmpty
}

func replyFingerprint(_ text: String) -> String {
    SHA256.hash(data: Data(normalizedPrompt(text).utf8)).map { String(format: "%02x", $0) }.joined()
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
    return lower == "waiting for input" ||
        lower == "waiting for your input" ||
        compact.replacingOccurrences(of: " ", with: "") == "正在等待输入" ||
        compact.replacingOccurrences(of: " ", with: "") == "等待输入"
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
        if roles.contains(where: { ["AXLink", "AXTable", "AXList"].contains($0) }) { return true }
        return identifiers.contains { $0.hasPrefix("code-widget-") || $0.hasPrefix("copy-button-copy-button") }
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

private struct ReadableReply {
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
        case "需要注意", "需要确认", "needs attention", "attention required": self = .attention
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

final class Gemini {
    private let request: Request
    private let armedURL: URL
    private let support: URL
    private let yieldCheck: (() -> Bool)?
    private let cancelCheck: (() -> Bool)?
    private var callFolder: URL { armedURL.deletingLastPathComponent() }
    private var app: NSRunningApplication!
    private var root: AXUIElement!
    private var previousFrontmostApp: NSRunningApplication?
    private var activatedForeground = false
    private var savedMouseLocation: CGPoint?
    private var pickerCopies: [URL] = []
    private var submissionCheckpoint = ProcessInfo.processInfo.systemUptime
    private var submissionTimings: [String: Int] = [:]

    private func recordSubmissionStage(_ name: String) {
        let now = ProcessInfo.processInfo.systemUptime
        submissionTimings[name] = Int((now - submissionCheckpoint) * 1000)
        submissionCheckpoint = now
    }

    init(_ request: Request, armedURL: URL,
         yieldCheck: (() -> Bool)? = nil, cancelCheck: (() -> Bool)? = nil) throws {
        self.request = request
        self.armedURL = armedURL
        self.support = armedURL.deletingLastPathComponent().deletingLastPathComponent()
        self.yieldCheck = yieldCheck
        self.cancelCheck = cancelCheck
        let hasFileAttachments = !(request.files ?? []).isEmpty
        let backgroundSubmit = request.action == "submit" &&
            (request.mode == "chat" || request.continueMarker != nil || request.conversationID != nil) &&
            !hasFileAttachments
        let needsForeground = !["query", "snapshot", "select", "answer-input", "discover", "shared-folders"].contains(request.action) && !backgroundSubmit
        if NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).isEmpty {
            try openGemini(inBackground: !needsForeground)
        }
        app = try waitFor("launch_failed", "Gemini Desktop did not start.", seconds: 30) {
            NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first
        }
        root = AXUIElementCreateApplication(app.processIdentifier)
        let isSubmit = request.action == "submit"
        AXUIElementSetMessagingTimeout(root, usesNativeLauncher ? 8.0 : (needsForeground || isSubmit ? 2.5 : 1.3))
        let startupRemaining: TimeInterval = (usesNativeLauncher ? app.launchDate.map { max(0, 50 - Date().timeIntervalSince($0)) } : nil) ?? 0
        if usesNativeLauncher && request.action == "query", startupRemaining > 5 {
            throw BridgeError("app_starting", "Gemini is starting. Bridge will check the original task again.")
        }
        if needsForeground { try activateGemini() }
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

    private func checkCancellation() throws {
        if cancelCheck?() == true {
            throw BridgeError("submission_cancelled", "Gemini submission cancelled before sending.")
        }
        try checkSubmissionCancellation(in: callFolder)
    }

    private func shouldYield() -> Bool {
        ["query", "snapshot", "select", "answer-input"].contains(request.action) &&
            (cancelCheck?() == true || (yieldCheck?() ?? submissionPending(in: support)))
    }

    private func yieldToSubmission() throws {
        try checkCancellation()
        if ["query", "snapshot"].contains(request.action), Date().timeIntervalSince1970 >= request.deadline {
            throw BridgeError("ui_deadline", "Gemini did not finish the requested read in time.")
        }
        if shouldYield() {
            throw BridgeError("submission_pending", "A Gemini submission is waiting for the window.")
        }
    }

    private func activateGemini() throws {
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
        _ = app.activate()
        _ = AXUIElementSetAttributeValue(root, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        _ = try waitFor("gemini_not_frontmost", "Gemini could not become the active app.", seconds: usesNativeLauncher ? 8 : 4) {
            self.app.isActive ? true : nil
        } as Bool
    }

    func restoreFocusIfNeeded() {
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

    private func openGemini(inBackground: Bool) throws {
        let launch = Process()
        launch.executableURL = usesNativeLauncher ? nativeLauncher : URL(fileURLWithPath: "/usr/bin/open")
        launch.arguments = usesNativeLauncher ? (inBackground ? ["--background"] : []) : (inBackground ? ["-g"] : []) + ["-b", geminiID]
        try launch.run()
        launch.waitUntilExit()
        guard launch.terminationStatus == 0 else {
            throw BridgeError("launch_failed", "The launcher could not open Gemini Desktop.")
        }
    }

    private func restartGeminiForRecovery(in main: AXUIElement, conversationID: String) throws {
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
        AXUIElementSetMessagingTimeout(root, usesNativeLauncher ? 8.0 : 1.3)
        cachedMainWindow = nil
        _ = try waitFor("window_unavailable", "Gemini did not reopen its window.", seconds: usesNativeLauncher ? 60 : 25) {
            self.mainWindow()
        } as AXUIElement
    }

    private func waitFor<T>(_ code: String, _ detail: String, seconds: TimeInterval, _ probe: () -> T?) throws -> T {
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

    private func window() -> AXUIElement? {
        if let fields = batchAttrs(root, ["AXFocusedWindow", "AXWindows"]),
           let win = asAXElement(fields[0] as AnyObject) ?? (fields[1] as? [AXUIElement])?.first {
            return win
        }
        return asAXElement(attr(root, "AXFocusedWindow"))
            ?? asAXElement(attr(root, "AXMainWindow"))
            ?? (attr(root, "AXWindows") as? [AXUIElement])?.first
    }

    private var cachedMainWindow: AXUIElement?

    private func mainWindow() -> AXUIElement? {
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

    private func items(skipRows: Bool = false) -> [AXUIElement] {
        window().map { nodes($0, skipRows: skipRows, deadline: request.deadline) } ?? []
    }

    private func matchingButton(_ names: [String], seconds: TimeInterval = 4) throws -> AXUIElement {
        try waitFor("control_missing", "Gemini did not expose the expected control (\(names[0])). Check login, modal dialogs, and app language.", seconds: seconds) {
            button(self.items(), names)
        }
    }

    private func press(_ item: AXUIElement, verifyEffect: Bool = false,
                       beforeAction: () throws -> Void = {}) throws {
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "The desktop operation ran out of time.")
        }
        try checkCancellation()
        try beforeAction()
        let result = AXUIElementPerformAction(item, "AXPress" as CFString)
        if result != .success && !(verifyEffect && (result == .cannotComplete || result == .attributeUnsupported)) {
            let transient: [AXError] = [.cannotComplete, .invalidUIElement, .attributeUnsupported, .actionUnsupported]
            let code = transient.contains(result) ? "ax_control_unavailable" : "ax_press_failed"
            throw BridgeError(code, "Gemini returned AX error \(result.rawValue).")
        }
    }

    @discardableResult
    private func hover(_ item: AXUIElement) throws -> CGPoint {
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "The desktop operation ran out of time.")
        }
        try checkCancellation()
        guard app.isActive, CGPreflightPostEventAccess() else {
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

    private func key(_ code: CGKeyCode, flags: CGEventFlags = [],
                     tap: CGEventTapLocation = .cghidEventTap) throws {
        try checkCancellation()
        guard Date().timeIntervalSince1970 < request.deadline, app.isActive, CGPreflightPostEventAccess() else {
            throw BridgeError("keyboard_unavailable", "Gemini must be active and the bridge must have keyboard event permission.")
        }
        for down in [true, false] {
            let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)
            event?.flags = flags
            event?.post(tap: tap)
        }
    }

    // Retain each pasteboard type and avoid restoring over an intervening user copy.
    private func preserveClipboard() -> [NSPasteboardItem] {
        (NSPasteboard.general.pasteboardItems ?? []).map { original -> NSPasteboardItem in
            let copy = NSPasteboardItem()
            for type in original.types {
                if let data = original.data(forType: type) { copy.setData(data, forType: type) }
            }
            return copy
        }
    }

    private func restoreClipboard(_ items: [NSPasteboardItem], change: Int) {
        let board = NSPasteboard.general
        guard board.changeCount == change else { return }
        board.clearContents()
        if !items.isEmpty { board.writeObjects(items) }
    }

    private func paste(_ text: String) throws {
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

    private func isFocused(_ element: AXUIElement) -> Bool {
        guard let focused = asAXElement(attr(root, "AXFocusedUIElement")) else { return false }
        return CFEqual(focused, element) ||
            (label(focused, "AXRole") == "AXWindow" && (attr(element, "AXFocused") as? Bool) == true)
    }

    private func checkForSheet(_ items: [AXUIElement]) throws {
        if items.contains(where: { label($0, "AXRole") == "AXSheet" }) {
            throw BridgeError("gemini_dialog", "Gemini has an open dialog. Review it in Gemini, then query the same task.")
        }
    }

    private func composer(_ items: [AXUIElement]) -> AXUIElement? {
        let names = request.mode == "chat" ? chatComposerNames : taskComposerNames
        if let matched = items.first(where: {
            label($0, "AXRole") == "AXTextArea" && !Set(labels($0)).isDisjoint(with: names)
        }) {
            return matched
        }
        guard request.continueMarker != nil || request.conversationID != nil else { return nil }
        let textAreas = items.filter {
            guard label($0, "AXRole") == "AXTextArea", (attr($0, "AXEnabled") as? Bool) != false else { return false }
            return request.conversationID == nil || ancestorRow($0) == nil
        }
        return textAreas.count == 1 ? textAreas[0] : nil
    }

    private func displayNames(for path: String) -> [String] {
        let raw = URL(fileURLWithPath: path).lastPathComponent
        let display = FileManager.default.displayName(atPath: path)
        return raw == display ? [raw] : [raw, display]
    }

    private func currentFolderIsNamed(_ names: [String], _ items: [AXUIElement]) -> Bool {
        button(items, names) != nil && button(items, ["移除", "Remove"]) != nil
    }

    private func removeFolderSelection(_ items: [AXUIElement]) -> AXUIElement? {
        items.first {
            label($0, "AXRole") == "AXButton" &&
            ["移除此选择", "Remove this selection"].contains(label($0, "AXHelp"))
        }
    }

    private func folderButton(_ items: [AXUIElement]) -> AXUIElement? {
        let names = ["文件夹", "Folders", "Folder"]
        if let control = button(items, names) ?? items.first(where: {
            label($0, "AXRole") == "AXButton" && names.contains(label($0, "AXHelp"))
        }) {
            return control
        }
        guard let remove = removeFolderSelection(items), let parent = asAXElement(attr(remove, "AXParent")),
           let siblings = attr(parent, "AXChildren") as? [AXUIElement],
           let index = siblings.firstIndex(where: { CFEqual($0, remove) }), index + 1 < siblings.count,
           let folderName = labels(siblings[index + 1]).first(where: { !$0.isEmpty }),
           label(siblings[index + 1], "AXRole") == "AXButton",
           label(siblings[index + 1], "AXHelp") == folderName else { return nil }
        return siblings[index + 1]
    }

    private func sharedFolderMenu(in main: AXUIElement) -> AXUIElement? {
        pickerElements(in: main).first {
            label($0, "AXRole") == "AXMenu" && nodes($0).contains {
                label($0, "AXIdentifier") == "performAction" &&
                !Set(labels($0)).isDisjoint(with: ["添加新文件夹…", "Add new folder…", "Add New Folder…", "Add new folder..."])
            }
        }
    }

    private func recoverSubmissionMenu<T>(_ codes: Set<String>, canRetry: () -> Bool = { true },
                                          restore: () throws -> Void, _ action: () throws -> T) throws -> T {
        do {
            return try action()
        } catch let error as BridgeError where codes.contains(error.code) && canRetry() {
            try checkCancellation()
            try restore()
            return try action()
        }
    }

    private func closeSharedFolderMenu(in main: AXUIElement) throws {
        guard let menu = sharedFolderMenu(in: main) else { return }
        let code = "folder_menu_still_open"
        let detail = "Gemini did not close the shared folder menu."
        try checkCancellation()
        _ = AXUIElementPerformAction(menu, "AXCancel" as CFString)
        func closed() -> Bool? {
            sharedFolderMenu(in: main) == nil ? true : nil
        }
        do {
            _ = try waitFor(code, detail, seconds: 0.6, closed)
        } catch let error as BridgeError where error.code == code {
            try activateGemini()
            guard let remaining = sharedFolderMenu(in: main) else { return }
            guard CFEqual(remaining, menu), window().map({ CFEqual($0, main) }) == true,
                  openPanel() == nil else { throw error }
            try checkForSheet(pickerElements(in: main))
            try key(53)
            _ = try waitFor(code, detail, seconds: 2, closed)
        }
    }

    private func openSharedFolderMenu(in main: AXUIElement) throws -> AXUIElement {
        try closeSharedFolderMenu(in: main)
        func control() throws -> AXUIElement {
            try waitFor("folder_control_missing", "Gemini did not expose the task folder button.", seconds: 6) {
                self.folderButton(self.pickerElements(in: main))
            }
        }
        let code = "folder_menu_missing"
        let detail = "Gemini did not expose the shared folder menu."
        try press(control(), verifyEffect: true)
        do {
            return try waitFor(code, detail, seconds: 2) { self.sharedFolderMenu(in: main) }
        } catch let error as BridgeError where error.code == code {
            if let menu = sharedFolderMenu(in: main) { return menu }
            let freshControl = try control()
            if let menu = sharedFolderMenu(in: main) { return menu }
            try press(freshControl, verifyEffect: true)
        }
        return try waitFor(code, detail, seconds: 6) {
            self.sharedFolderMenu(in: main)
        }
    }

    private func sharedFolders(in menu: AXUIElement) -> [(element: AXUIElement, path: String, name: String)] {
        nodes(menu).compactMap { element in
            guard label(element, "AXRole") == "AXMenuItem", (attr(element, "AXEnabled") as? Bool) != false else { return nil }
            let value = label(element, "AXValue")
            let name = label(element)
            guard !name.isEmpty, value == "~" || value.hasPrefix("~/") || value.hasPrefix("/") else { return nil }
            let path = NSString(string: NSString(string: value).expandingTildeInPath).standardizingPath
            guard path.hasPrefix("/"), path != "/" else { return nil }
            return (element, path, name)
        }
    }

    func listSharedFolders() throws -> [String: Any] {
        guard let main = mainWindow() else {
            throw BridgeError("window_unavailable", "Open Gemini's main window before refreshing folders.")
        }
        let visible = pickerElements(in: main)
        try checkForSheet(visible)
        if folderButton(visible) == nil {
            throw BridgeError("folder_control_missing", "Open an idle Gemini task (or the new Task composer) before refreshing folders.")
        }
        let menu = try openSharedFolderMenu(in: main)
        let folders = sharedFolders(in: menu).map { ["path": $0.path, "name": $0.name] }
        try closeSharedFolderMenu(in: main)
        return ["status": "ready", "folders": folders]
    }

    private func currentSharedFolderChip(in main: AXUIElement) -> String? {
        let controls = pickerElements(in: main)
        guard !controls.contains(where: {
            label($0, "AXRole") == "AXMenu" && nodes($0, deadline: request.deadline, interrupted: shouldYield).contains {
                label($0, "AXIdentifier") == "performAction" &&
                !Set(labels($0)).isDisjoint(with: ["添加新文件夹…", "Add new folder…", "Add New Folder…", "Add new folder..."])
            }
        }),
              removeFolderSelection(controls) != nil,
              let folderBtn = folderButton(controls) else { return nil }
        let help = label(folderBtn, "AXHelp")
        return help.isEmpty ? labels(folderBtn).first(where: { !$0.isEmpty }) : help
    }

    private func selectSharedFolder(_ path: String, in main: AXUIElement,
                                    checkTarget: () throws -> Void) throws {
        if let expectedLabel = request.sharedFolderLabel, currentSharedFolderChip(in: main) == expectedLabel {
            return
        }
        var menu = try openSharedFolderMenu(in: main)
        var needsCleanup = true
        defer {
            if needsCleanup, sharedFolderMenu(in: main).map({ CFEqual($0, menu) }) == true {
                _ = AXUIElementPerformAction(menu, "AXCancel" as CFString)
            }
        }
        var folders = sharedFolders(in: menu)
        guard folders.filter({ $0.path == path }).count == 1 else {
            throw BridgeError("shared_folder_unavailable", "This exact folder is no longer in Gemini's shared folder menu.")
        }
        func selectedPaths() -> Set<String> {
            Set(folders.filter { (attr($0.element, "AXSelected") as? Bool) == true }.map(\.path))
        }
        let existing = selectedPaths()
        if existing == [path] {
            try closeSharedFolderMenu(in: main)
            needsCleanup = false
            return
        }
        if !existing.isEmpty {
            try closeSharedFolderMenu(in: main)
            try checkTarget()
            guard let remove = removeFolderSelection(pickerElements(in: main)) else {
                throw BridgeError("shared_folder_not_selected", "Gemini did not expose a way to clear the previous folder selection.")
            }
            try press(remove, verifyEffect: true)
            _ = try waitFor("shared_folder_not_selected", "Gemini did not clear the previous folder selection.", seconds: 3) {
                self.removeFolderSelection(self.pickerElements(in: main)) == nil ? true : nil
            } as Bool
            menu = try openSharedFolderMenu(in: main)
            folders = sharedFolders(in: menu)
            guard selectedPaths().isEmpty else {
                throw BridgeError("shared_folder_not_selected", "Gemini kept the previous folder selection.")
            }
        }
        guard let target = folders.first(where: { $0.path == path }) else {
            throw BridgeError("shared_folder_unavailable", "This exact folder is no longer in Gemini's shared folder menu.")
        }
        try press(target.element, verifyEffect: true, beforeAction: checkTarget)
        _ = try waitFor("folder_menu_still_open", "Gemini did not close the shared folder menu.", seconds: 3) {
            self.sharedFolderMenu(in: main) == nil ? true : nil
        } as Bool
        if let expectedLabel = request.sharedFolderLabel {
            _ = try waitFor("shared_folder_not_selected", "Gemini did not select the exact shared folder.", seconds: 3) {
                self.currentSharedFolderChip(in: main) == expectedLabel ? true : nil
            } as Bool
        } else {
            sleepBriefly()
            menu = try openSharedFolderMenu(in: main)
            folders = sharedFolders(in: menu)
            guard selectedPaths() == [path] else {
                throw BridgeError("shared_folder_not_selected", "Gemini did not select the exact shared folder.")
            }
            try closeSharedFolderMenu(in: main)
        }
        needsCleanup = false
    }

    private func selectFolder(_ path: String) throws {
        let names = displayNames(for: path)
        try press(matchingButton(["文件夹", "Folders", "Folder"]), verifyEffect: true)
        let addFolder = try matchingButton(["添加新文件夹…", "添加新文件夹", "Add new folder…", "Add new folder...", "Add New Folder…"])
        guard let originalWindows = attr(root, "AXWindows") as? [AXUIElement] else {
            throw BridgeError("picker_missing", "Could not inspect Gemini windows before opening the directory picker.")
        }
        func openedPanel() -> AXUIElement? {
            let candidates = (attr(root, "AXWindows") as? [AXUIElement] ?? []).filter { candidate in
                label(candidate, "AXIdentifier") == "open-panel" &&
                !originalWindows.contains { CFEqual($0, candidate) }
            }
            return candidates.count == 1 ? candidates[0] : nil
        }
        var ownedPanel: AXUIElement?
        var attached = false
        defer {
            if !attached,
               let panel = ownedPanel ?? openedPanel(),
               (attr(root, "AXWindows") as? [AXUIElement])?.contains(where: { CFEqual($0, panel) }) == true {
                cancelOpenPanel(panel)
            }
        }
        try press(addFolder)
        let panel = try waitFor("picker_missing", "Gemini did not open the directory picker.", seconds: 5) {
            openedPanel().flatMap { button(nodes($0), ["OKButton"]) != nil ? $0 : nil }
        }
        ownedPanel = panel
        try key(5, flags: [.maskCommand, .maskShift])
        try key(0, flags: .maskCommand)
        try paste(path)
        try key(36)
        let choose = try waitFor("directory_not_selected", "The open panel did not navigate to the requested directory.", seconds: 5) {
            guard let current = self.window(), CFEqual(current, panel) else { return nil as AXUIElement? }
            let items = nodes(current)
            guard !items.contains(where: { label($0, "AXRole") == "AXSheet" }) else { return nil }
            let navigated = items.contains {
                label($0, "AXIdentifier") == "where popup" && names.contains(label($0, "AXValue"))
            }
            return navigated ? button(items, ["OKButton"]) : nil
        }
        try press(choose)
        _ = try waitFor("directory_not_attached", "Gemini did not attach the directory.", seconds: 6) {
            let items = self.items()
            if self.currentFolderIsNamed(names, items) { return true }
            let sheet = items.first { label($0, "AXRole") == "AXSheet" }
            if let sheet {
                let all = nodes(sheet)
                let confirmation = all.contains { item in
                    label(item, "AXRole") == "AXStaticText" && labels(item).contains { text in
                        names.contains { text.contains($0) } &&
                        (text.contains("要允许 Gemini 访问") || text.localizedCaseInsensitiveContains("allow Gemini to access"))
                    }
                }
                if confirmation, let allow = button(all, ["允许", "Allow"]) {
                    try? self.press(allow)
                }
            }
            return nil
        } as Bool
        attached = true
    }

    private func cancelOpenPanel(_ panel: AXUIElement) {
        // AX cleanup is scoped to this picker and can run after the request deadline.
        if let cancel = button(nodes(panel), ["CancelButton"]),
           AXUIElementPerformAction(cancel, "AXPress" as CFString) == .success {
            sleepBriefly()
            if openPanel().map({ CFEqual($0, panel) }) != true { return }
        }
        let deadline = Date().addingTimeInterval(1)
        if let sheet = nodes(panel).first(where: { label($0, "AXRole") == "AXSheet" }) {
            if let cancel = button(nodes(sheet), ["CloseButton", "CancelButton", "关闭", "取消", "Cancel"]) {
                _ = AXUIElementPerformAction(cancel, "AXPress" as CFString)
            } else {
                _ = AXUIElementPerformAction(sheet, "AXCancel" as CFString)
            }
            sleepBriefly()
            if nodes(panel).contains(where: { CFEqual($0, sheet) }),
               app.isActive, CGPreflightPostEventAccess() {
                _ = AXUIElementPerformAction(panel, "AXRaise" as CFString)
                sleepBriefly()
                let sheetFocused = nodes(sheet).contains { element in
                    (attr(element, "AXFocused") as? Bool) == true || isFocused(element)
                }
                if app.isActive, sheetFocused {
                    for down in [true, false] {
                        CGEvent(keyboardEventSource: nil, virtualKey: 53, keyDown: down)?
                            .post(tap: .cghidEventTap)
                    }
                }
            }
        }
        repeat {
            let controls = nodes(panel)
            if !controls.contains(where: { label($0, "AXRole") == "AXSheet" }),
               let cancel = button(controls, ["CancelButton", "取消", "Cancel"]) {
                _ = AXUIElementPerformAction(cancel, "AXPress" as CFString)
                return
            }
            sleepBriefly()
        } while Date() < deadline
    }

    private func openPanel() -> AXUIElement? {
        (attr(root, "AXWindows") as? [AXUIElement])?.first {
            label($0, "AXIdentifier") == "open-panel"
        }
    }

    private func panelFolder(_ panel: AXUIElement) -> URL? {
        let manager = FileManager.default
        if let raw = attr(panel, "AXDocument"), CFGetTypeID(raw) == CFURLGetTypeID() {
            let url = unsafeBitCast(raw, to: CFURL.self) as URL
            var isDirectory: ObjCBool = false
            if manager.fileExists(atPath: url.path, isDirectory: &isDirectory) {
                return isDirectory.boolValue ? url : url.deletingLastPathComponent()
            }
        }
        guard let popup = nodes(panel, skipSidebar: false).first(where: { label($0, "AXIdentifier") == "where popup" }) else {
            return nil
        }
        let name = label(popup, "AXValue")
        guard !name.isEmpty else { return nil }
        let localized: [String: FileManager.SearchPathDirectory] = [
            "文稿": .documentDirectory, "下载": .downloadsDirectory, "桌面": .desktopDirectory,
            "应用程序": .applicationDirectory, "音乐": .musicDirectory, "图片": .picturesDirectory,
            "照片": .picturesDirectory, "影片": .moviesDirectory,
        ]
        let directories: [FileManager.SearchPathDirectory] = [
            .documentDirectory, .downloadsDirectory, .desktopDirectory, .applicationDirectory,
            .picturesDirectory, .moviesDirectory, .musicDirectory,
        ]
        if name == manager.displayName(atPath: NSHomeDirectory()) || name == (NSHomeDirectory() as NSString).lastPathComponent {
            return URL(fileURLWithPath: NSHomeDirectory())
        }
        if let directory = localized[name],
           let url = manager.urls(for: directory, in: .userDomainMask).first {
            return url
        }
        for directory in directories {
            if let url = manager.urls(for: directory, in: .userDomainMask).first,
               manager.displayName(atPath: url.path) == name ||
                (url.path as NSString).lastPathComponent == name {
                return url
            }
        }
        return nil
    }

    private func describeElement(_ element: AXUIElement) -> String {
        let role = label(element, "AXRole")
        let parts: [(String, String)] = [
            ("id", label(element, "AXIdentifier")),
            ("title", label(element, "AXTitle")),
            ("desc", label(element, "AXDescription")),
            ("value", label(element, "AXValue")),
            ("help", label(element, "AXHelp")),
        ]
        var fields = [role]
        for (name, value) in parts where !value.isEmpty {
            fields.append("\(name)=\(value)")
        }
        if let selected = attr(element, "AXSelected") as? Bool, selected {
            fields.append("selected")
        }
        if let enabled = attr(element, "AXEnabled") as? Bool, !enabled {
            fields.append("disabled")
        }
        return fields.joined(separator: " | ")
    }

    private func appendTree(_ element: AXUIElement, depth: Int, into lines: inout [String]) {
        guard depth < 26 else { return }
        lines.append(String(repeating: "  ", count: depth) + describeElement(element))
        for child in attr(element, "AXChildren") as? [AXUIElement] ?? [] {
            appendTree(child, depth: depth + 1, into: &lines)
        }
    }

    private func removePickerCopies() {
        for copy in pickerCopies {
            try? FileManager.default.removeItem(at: copy)
        }
        pickerCopies.removeAll()
    }

    private func writePickerDump(_ reason: String) {
        var lines = ["# \(reason)", "time: \(Date())"]
        let windows = attr(root, "AXWindows") as? [AXUIElement] ?? []
        lines.append("windows: \(windows.count)")
        if let focused = asAXElement(attr(root, "AXFocusedWindow")) {
            lines.append("focused: \(describeElement(focused))")
        }
        for window in windows {
            lines.append("window: \(describeElement(window))")
        }
        for window in windows {
            lines.append("--- tree for \(label(window, "AXIdentifier")) ---")
            appendTree(window, depth: 0, into: &lines)
        }
        try? lines.joined(separator: "\n").write(
            to: support.appendingPathComponent("picker-dump.txt"), atomically: true, encoding: .utf8)
    }

    private func openAttachmentMenu() throws -> (menu: AXUIElement, file: AXUIElement) {
        let code = "attachment_menu_missing"
        let detail = "Gemini did not expose the file attachment option."
        func fileOption() -> (AXUIElement, AXUIElement)? {
            for menu in pickerElements where label(menu, "AXRole") == "AXMenu" {
                if let file = button(nodes(menu, deadline: request.deadline), ["文件", "Files"]),
                   label(file, "AXRole") == "AXMenuItem", (attr(file, "AXEnabled") as? Bool) == true {
                    return (menu, file)
                }
            }
            return nil
        }
        if let open = fileOption() { return open }
        let attach = try waitFor(code, detail, seconds: 4) {
            button(self.pickerElements, ["附加", "Attach"])
        }
        try press(attach, verifyEffect: true)
        do {
            return try waitFor(code, detail, seconds: 2, fileOption)
        } catch let error as BridgeError where error.code == code {
            if let open = fileOption() { return open }
        }
        if let open = fileOption() { return open }
        try key(32, flags: .maskCommand)
        return try waitFor(code, detail, seconds: 6, fileOption)
    }

    private func selectFile(_ path: String, checkTarget: () throws -> Void,
                            beforeAttach: () throws -> Void) throws -> String {
        let url = URL(fileURLWithPath: path)
        guard (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else {
            throw BridgeError("file_not_found", "Attachment must be an existing regular file: \(path)")
        }
        guard openPanel() == nil else {
            throw BridgeError("gemini_dialog", "Close the existing file picker in Gemini and retry.")
        }
        let normalizedPath = url.resolvingSymlinksInPath().path
        let names = displayNames(for: normalizedPath)
        var targetNames = names
        func attachmentCount(in items: [AXUIElement]) -> Int {
            items.filter { element in
                ["AXImage", "AXStaticText", "AXBusyIndicator"].contains(label(element, "AXRole")) &&
                    !Set(labels(element) + [label(element, "AXHelp")]).isDisjoint(with: targetNames)
            }.count
        }
        let initialAttachmentCount = attachmentCount(in: items(skipRows: true))
        let (menu, file) = try openAttachmentMenu()
        guard let originalWindows = attr(root, "AXWindows") as? [AXUIElement],
              !originalWindows.contains(where: { label($0, "AXIdentifier") == "open-panel" }) else {
            throw BridgeError("gemini_dialog", "Could not verify that Gemini's file picker is closed.")
        }
        var ownedPanel: AXUIElement?
        func newPanel() -> AXUIElement? {
            guard let windows = attr(root, "AXWindows") as? [AXUIElement] else { return nil }
            let panels = windows.filter { candidate in
                !originalWindows.contains(where: { CFEqual($0, candidate) }) &&
                    label(candidate, "AXIdentifier") == "open-panel"
            }
            return panels.count == 1 ? panels.first : nil
        }
        var requestedPanel = false
        defer {
            if requestedPanel, let panel = ownedPanel ?? newPanel(), openPanel().map({ CFEqual($0, panel) }) == true {
                cancelOpenPanel(panel)
            }
            if pickerElements.contains(where: { CFEqual($0, menu) }) {
                _ = AXUIElementPerformAction(menu, "AXCancel" as CFString)
            }
        }
        try press(file, verifyEffect: true) { requestedPanel = true }
        let panel = try waitFor("file_picker_missing", "Gemini did not open the file picker.", seconds: usesNativeLauncher ? 12 : 5) {
            ownedPanel = newPanel()
            return ownedPanel
        }
        // Gemini's open panel is a column browser hosted by AppKit, and keyboard
        // events posted by the helper never reach it. Select the attachment through
        // the panel's own accessibility tree instead, copying the file into the
        // folder the panel shows when the folder cannot be set directly.
        func listItem(in current: AXUIElement) -> (list: AXUIElement, row: AXUIElement)? {
            attachmentRow(in: current, named: targetNames[0], continuing: {
                Date().timeIntervalSince1970 < request.deadline && cancelCheck?() != true
            }) { element in
                if let fields = batchAttrs(element, ["AXRole", "AXChildren", "AXValue"]),
                   let role = fields[0] as? String {
                    return (role, fields[2] as? String, fields[1] as? [AXUIElement] ?? [])
                }
                guard let role = attr(element, "AXRole") as? String else { return nil }
                return (role, attr(element, "AXValue") as? String, attr(element, "AXChildren") as? [AXUIElement] ?? [])
            }
        }
        func openButton(in current: AXUIElement) -> AXUIElement? {
            let controls = nodes(current, skipSidebar: false)
            guard let candidate = button(controls, ["OKButton", "OpenButton", "打开", "Open"]),
                  (attr(candidate, "AXEnabled") as? Bool) == true else { return nil }
            return candidate
        }
        var navigated = false
        let directory = url.deletingLastPathComponent()
        if AXUIElementSetAttributeValue(panel, "AXDocument" as CFString, directory as CFURL) == .success {
            sleepBriefly()
            if let current = openPanel(), CFEqual(current, panel),
               nodes(current, skipSidebar: false).contains(where: {
                   label($0, "AXRole") == "AXTextField" && label($0, "AXValue") == targetNames[0]
               }) {
                navigated = true
            }
        }
        if !navigated {
            guard let folder = panelFolder(panel) else {
                writePickerDump("unknown panel folder")
                throw BridgeError("file_picker_folder_unknown", "The file picker did not report its current folder.")
            }
            var target = folder.appendingPathComponent(targetNames[0])
            var index = 1
            while FileManager.default.fileExists(atPath: target.path) {
                let copied = folder.appendingPathComponent(targetNames[0])
                let stem = copied.deletingPathExtension().lastPathComponent
                target = folder.appendingPathComponent("\(stem)-\(index).\(copied.pathExtension)")
                index += 1
            }
            try FileManager.default.copyItem(at: url, to: target)
            pickerCopies.append(target)
            targetNames = [target.lastPathComponent]
        }
        let match: (list: AXUIElement, row: AXUIElement)
        do {
            match = try waitFor("file_list_missing", "The file picker did not list the attachment.", seconds: 8) {
                guard let current = self.openPanel(), CFEqual(current, panel) else { return nil }
                return listItem(in: current)
            }
        } catch {
            writePickerDump("attachment missing from list")
            throw error
        }
        var choose: AXUIElement?
        guard let current = openPanel(), CFEqual(current, panel) else {
            throw BridgeError("file_picker_missing", "Gemini's file picker changed before selection.")
        }
        let row = match.row
        _ = AXUIElementSetAttributeValue(match.list, "AXSelectedChildren" as CFString, [row] as CFArray)
        func targetSelected() -> Bool {
            if let selected = attr(match.list, "AXSelectedChildren") as? [AXUIElement] {
                return selected.count == 1 && CFEqual(selected[0], row)
            }
            return attr(row, "AXSelected") as? Bool == true
        }
        sleepBriefly()
        if let current = openPanel(), CFEqual(current, panel), targetSelected() {
            choose = openButton(in: current)
        }
        if choose == nil {
            guard openPanel().map({ CFEqual($0, panel) }) == true else {
                throw BridgeError("file_picker_missing", "Gemini's file picker changed during selection.")
            }
            _ = AXUIElementPerformAction(row, "AXPress" as CFString)
            sleepBriefly()
            choose = (try? waitFor("file_not_selected", "The file picker did not select the requested attachment.", seconds: 3) {
                guard let current = self.openPanel(), CFEqual(current, panel), targetSelected() else { return nil as AXUIElement? }
                return openButton(in: current)
            }) ?? nil
        }
        guard let choose else {
            writePickerDump("attachment not selected")
            throw BridgeError("file_not_selected", "The file picker did not select the requested attachment.")
        }
        try checkTarget()
        guard openPanel().map({ CFEqual($0, panel) }) == true, targetSelected() else {
            throw BridgeError("file_picker_missing", "Gemini's file picker changed before opening the attachment.")
        }
        try press(choose, verifyEffect: true, beforeAction: beforeAttach)
        _ = try waitFor("file_not_attached", "Gemini did not show the attachment in the composer: \(targetNames[0])", seconds: 8) {
            guard self.openPanel() == nil else { return nil as Bool? }
            let current = self.items(skipRows: true)
            return self.composer(current) != nil &&
                attachmentCount(in: current) > initialAttachmentCount ? true : nil
        } as Bool
        return targetNames[0]
    }

    private func isSettingsWindow(_ window: AXUIElement) -> Bool {
        nodes(window, skipSidebar: false, skipRows: true, deadline: request.deadline, interrupted: shouldYield).contains {
            !shouldYield() && Date().timeIntervalSince1970 < request.deadline && label($0, "AXIdentifier") == "settings_search_field"
        }
    }

    private func isSearchWindow(_ window: AXUIElement) -> Bool {
        nodes(window, skipSidebar: false, skipRows: true, deadline: request.deadline, interrupted: shouldYield).contains {
            !shouldYield() && Date().timeIntervalSince1970 < request.deadline && label($0, "AXIdentifier") == "gemini_search_view"
        }
    }

    private func checkForSheet(in window: AXUIElement) throws {
        let controls = pickerControls(in: window)
        try yieldToSubmission()
        guard !controls.isEmpty, Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("window_unavailable", "Gemini did not expose its window controls.")
        }
        if controls.contains(where: { $0.1 == "AXSheet" || $0.1 == "AXDialog" }) {
            throw BridgeError("gemini_dialog", "Gemini has an open dialog. Review it before continuing.")
        }
    }

    private func focusMainWindow() throws -> AXUIElement {
        if let focused = window() { try checkForSheet(in: focused) }
        var candidate = mainWindow()
        if request.action == "submit" {
            if candidate == nil {
                guard openPanel() == nil else {
                    throw BridgeError("gemini_dialog", "Gemini has an open file picker. Finish or cancel it in Gemini.")
                }
                try openGemini(inBackground: false)
            } else if let minimized = candidate, (attr(minimized, "AXMinimized") as? Bool) == true {
                try activateGemini()
                _ = AXUIElementSetAttributeValue(minimized, "AXMinimized" as CFString, kCFBooleanFalse)
                candidate = nil
            }
        }
        let main = try candidate ?? waitFor(
            "window_unavailable", "Gemini's main window did not become accessible. Open Gemini and check that its main window is visible.",
            seconds: request.action == "submit" ? 45 : 4
        ) {
            guard let main = self.mainWindow(), (attr(main, "AXMinimized") as? Bool) != true else { return nil }
            return main
        }
        let focused = try window() ?? waitFor(
            "window_unavailable", "Gemini's main window lost focus before submission.",
            seconds: request.action == "submit" ? 6 : 1
        ) { self.window() }
        if CFEqual(focused, main) { return main }
        if isSettingsWindow(focused) {
            try checkForSheet(in: main)
            _ = AXUIElementPerformAction(main, "AXRaise" as CFString)
            _ = try waitFor("gemini_main_window_not_focused", "Bring Gemini's main window forward and retry.", seconds: 3) {
                self.window().map { CFEqual($0, main) } == true ? true : nil
            } as Bool
            return main
        }
        if isSearchWindow(focused) {
            try checkForSheet(in: main)
            try? key(53)
            _ = AXUIElementPerformAction(main, "AXRaise" as CFString)
            if (try? waitFor("gemini_main_window_not_focused", "Bring Gemini's main window forward and retry.", seconds: 2) {
                self.window().map { CFEqual($0, main) } == true ? true : nil
            }) == true { return main }
            _ = AXUIElementPerformAction(main, "AXRaise" as CFString)
            _ = try waitFor("gemini_main_window_not_focused", "Bring Gemini's main window forward and retry.", seconds: 2) {
                self.window().map { CFEqual($0, main) } == true ? true : nil
            } as Bool
            return main
        }
        throw BridgeError("gemini_dialog", "Close Gemini's separate dialog and bring its main window forward.")
    }

    private func isPrompt(_ item: AXUIElement, marker: String, role: String? = nil) -> Bool {
        guard ["AXHeading", "AXButton"].contains(role ?? label(item, "AXRole")),
              !shouldYield(), Date().timeIntervalSince1970 < request.deadline,
              let values = batchAttrs(item, ["AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]),
              !(values[0] as? String ?? "").hasPrefix("sidebar.") else { return false }
        return values.dropFirst().contains { ($0 as? String)?.hasPrefix(marker) == true }
    }

    private func matchesBoundPrompt(_ item: AXUIElement, prompt: String) -> Bool {
        guard label(item, "AXRole") == "AXHeading",
              !label(item, "AXIdentifier").hasPrefix("sidebar.") else { return false }
        return labels(item).contains { matchesBoundPromptText($0, prompt: prompt) }
    }

    private func taskPromptHeading(in element: AXUIElement, until deadline: TimeInterval, depth: Int = 0, preloadedChildren: [AXUIElement]? = nil) -> AXUIElement? {
        guard depth < 4, !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
        let children = preloadedChildren ?? (attr(element, "AXChildren") as? [AXUIElement] ?? [])
        let leafRoles: Set<String> = ["AXStaticText", "AXButton", "AXImage", "AXScrollBar", "AXLink", "AXCheckBox", "AXTextField", "AXTextArea", "AXMenuButton"]
        for child in children {
            guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
            if depth < 2 {
                if let vals = batchAttrs(child, ["AXRole", "AXChildren"]) {
                    let role = vals[0] as? String ?? ""
                    if leafRoles.contains(role) { continue }
                    let grandChildren = vals[1] as? [AXUIElement] ?? []
                    if grandChildren.isEmpty { continue }
                    if let heading = taskPromptHeading(in: child, until: deadline, depth: depth + 1, preloadedChildren: grandChildren) { return heading }
                } else {
                    if let heading = taskPromptHeading(in: child, until: deadline, depth: depth + 1) { return heading }
                }
            } else {
                let role: String
                let ident: String
                let grandChildren: [AXUIElement]?
                if let vals = batchAttrs(child, ["AXRole", "AXIdentifier", "AXChildren"]) {
                    role = vals[0] as? String ?? ""
                    ident = vals[1] as? String ?? ""
                    grandChildren = vals[2] as? [AXUIElement] ?? []
                } else {
                    role = label(child, "AXRole")
                    ident = role == "AXHeading" ? label(child, "AXIdentifier") : ""
                    grandChildren = nil
                }
                if role == "AXHeading" {
                    if children.count == 1 || ident.hasPrefix("userMessage.") ||
                        isPrompt(child, marker: "[Gemini Bridge ") { return child }
                } else if children.count == 1 && !leafRoles.contains(role),
                          let heading = taskPromptHeading(in: child, until: deadline, depth: depth + 1, preloadedChildren: grandChildren) {
                    return heading
                }
            }
        }
        return nil
    }

    private func hasMarker(_ marker: String, until: TimeInterval? = nil) -> Bool {
        let deadline = min(until ?? request.deadline, request.deadline)
        guard !shouldYield(), Date().timeIntervalSince1970 < deadline, let main = mainWindow() else { return false }
        let pairs = nodesWithRoles(main, deadline: deadline, interrupted: shouldYield)
        for (element, role) in pairs where role == "AXHeading" || role == "AXButton" {
            guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return false }
            if isPrompt(element, marker: marker, role: role) { return true }
        }
        return false
    }

    private func recentPromptMatches(_ marker: String, in main: AXUIElement, until deadline: TimeInterval) -> Bool {
        let rows = nodesWithRoles(main, skipRows: true, deadline: deadline, interrupted: shouldYield)
            .reversed().lazy.filter { $0.1 == "AXRow" }.prefix(6)
        for (row, _) in rows {
            guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return false }
            if let heading = taskPromptHeading(in: row, until: deadline) {
                return isPrompt(heading, marker: marker, role: "AXHeading")
            }
        }
        return false
    }

    private func sidebarOutline(_ element: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        findSidebar(in: element, depthLimit: 12) {
            !self.shouldYield() && Date().timeIntervalSince1970 < (until ?? self.request.deadline)
        }
    }

    private func sidebarConversation(in row: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        guard !shouldYield(), Date().timeIntervalSince1970 < (until ?? request.deadline) else { return nil }
        let id: String
        let role: String
        let children: [AXUIElement]
        if let vals = batchAttrs(row, ["AXIdentifier", "AXRole", "AXChildren"]) {
            id = vals[0] as? String ?? ""
            if id.hasPrefix("sidebar.conversation.") { return row }
            role = vals[1] as? String ?? ""
            children = vals[2] as? [AXUIElement] ?? []
        } else {
            id = label(row, "AXIdentifier")
            if id.hasPrefix("sidebar.conversation.") { return row }
            role = label(row, "AXRole")
            children = attr(row, "AXChildren") as? [AXUIElement] ?? []
        }
        guard ["AXRow", "AXCell", "AXGroup", "AXUnknown"].contains(role) else { return nil }
        return firstResolved(children) {
            self.sidebarConversation(in: $0, until: until)
        }
    }

    private func conversationButtons(_ window: AXUIElement) -> [AXUIElement] {
        guard let outline = sidebarOutline(window) else { return [] }
        let rows = attr(outline, "AXRows") as? [AXUIElement] ?? []
        if !rows.isEmpty { return rows.compactMap { sidebarConversation(in: $0) } }
        return nodes(outline, skipSidebar: false, deadline: request.deadline, interrupted: shouldYield).filter {
            label($0, "AXIdentifier").hasPrefix("sidebar.conversation.")
        }
    }

    private func sidebarTask(_ id: String, in window: AXUIElement, until: TimeInterval? = nil, maxRows: Int? = nil) -> AXUIElement? {
        let deadline = until ?? request.deadline
        guard let outline = sidebarOutline(window, until: deadline) else { return nil }
        func find(_ rows: [AXUIElement]) -> AXUIElement? {
            firstResolved(rows) { row in
                guard let task = self.sidebarConversation(in: row, until: deadline),
                      label(task, "AXIdentifier") == id else { return nil }
                return task
            }
        }
        let visible = attr(outline, "AXVisibleRows") as? [AXUIElement] ?? []
        if let limit = maxRows {
            let source = !visible.isEmpty ? visible : (attr(outline, "AXRows") as? [AXUIElement] ?? [])
            var seenConversations = 0
            for row in source {
                guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
                guard let task = self.sidebarConversation(in: row, until: deadline) else { continue }
                if label(task, "AXIdentifier") == id { return task }
                seenConversations += 1
                if seenConversations >= limit { break }
            }
            return nil
        }
        if let task = find(visible) { return task }
        guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
        let rows = attr(outline, "AXRows") as? [AXUIElement] ?? []
        if let task = find(rows.filter { !visible.contains($0) }) { return task }
        return nodes(outline, skipSidebar: false, deadline: deadline, interrupted: shouldYield).first {
            label($0, "AXIdentifier") == id
        }
    }

    private func selectedSidebarRow(_ outline: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        guard let rows = attr(outline, "AXSelectedRows") as? [AXUIElement], rows.count == 1 else { return nil }
        guard let selected = sidebarConversation(in: rows[0], until: until),
              (attr(selected, "AXSelected") as? Bool) != false else { return nil }
        return selected
    }

    private func sidebarTitle(_ button: AXUIElement) -> String {
        let description = label(button, "AXDescription")
        return normalizedSidebarTitle(description.isEmpty ? label(button) : description)
    }

    private func selectedConversation(_ window: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        let deadline = min(until ?? request.deadline, request.deadline)
        guard let outline = sidebarOutline(window, until: deadline) else { return nil }
        let outlineSelected = selectedSidebarRow(outline, until: deadline)
        if !usesNativeLauncher, let outlineSelected { return outlineSelected }
        let winTitle = normalizedWindowTitle(label(window))
        if let selected = outlineSelected, winTitle.isEmpty || sidebarTitle(selected) == winTitle {
            return selected
        }
        guard !usesNativeLauncher || !winTitle.isEmpty else { return nil }
        let visible = attr(outline, "AXVisibleRows") as? [AXUIElement] ?? []
        let rows = !visible.isEmpty ? visible : (attr(outline, "AXRows") as? [AXUIElement] ?? [])
        var match: AXUIElement?
        for row in rows.prefix(usesNativeLauncher ? 16 : rows.count) {
            guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
            guard let button = sidebarConversation(in: row, until: deadline),
                  (attr(button, "AXSelected") as? Bool) == true,
                  !usesNativeLauncher || sidebarTitle(button) == winTitle else { continue }
            guard match == nil else { return nil }
            match = button
        }
        return match
    }

    private func isSelected(_ id: String, in window: AXUIElement, target: AXUIElement? = nil,
                            until: TimeInterval? = nil) -> Bool {
        guard !shouldYield(), Date().timeIntervalSince1970 < (until ?? request.deadline) else { return false }
        if let target, label(target, "AXIdentifier") != id { return false }
        guard let selected = selectedConversation(window, until: until) else { return false }
        return label(selected, "AXIdentifier") == id
    }

    private func firstNode(in root: AXUIElement, skipSidebar: Bool = true, skipRows: Bool = false,
                           maxDepth: Int = 18, deadline: TimeInterval? = nil,
                           _ predicate: (AXUIElement) -> Bool) -> AXUIElement? {
        var stack: [(AXUIElement, Int)] = [(root, 0)]
        while let (el, depth) = stack.popLast() {
            if shouldYield() { return nil }
            if let deadline, Date().timeIntervalSince1970 >= deadline { return nil }
            if predicate(el) { return el }
            guard depth < maxDepth else { continue }
            let role = label(el, "AXRole")
            if skipSidebar && (role == "AXOutline" || label(el, "AXIdentifier") == "sidebar") { continue }
            if skipRows && role == "AXRow" { continue }
            if let children = attr(el, "AXChildren") as? [AXUIElement], !children.isEmpty {
                for child in children.reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
        return nil
    }

    private func searchView() -> AXUIElement? {
        for window in (attr(root, "AXWindows") as? [AXUIElement] ?? []) {
            if !label(window, "AXTitle").isEmpty { continue }
            if let sv = firstNode(in: window, skipSidebar: true, maxDepth: 8, deadline: request.deadline, {
                label($0, "AXIdentifier") == "gemini_search_view"
            }) {
                return sv
            }
        }
        return nil
    }

    private func dismissBridgeSearch(previous: [AXUIElement], ownedText: String, openedAt: TimeInterval) {
        let end = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 6.0 : 2.5)
        let maxStepTimeout = usesNativeLauncher ? 2.5 : 0.7
        func read(_ element: AXUIElement, _ keys: [String]) -> [Any]? {
            let remaining = end - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else { return nil }
            AXUIElementSetMessagingTimeout(element, Float(max(0.01, min(remaining, maxStepTimeout))))
            return batchAttrs(element, keys)
        }
        let application = AXUIElementCreateApplication(app.processIdentifier)
        guard let windows = read(application, ["AXWindows"])?.first as? [AXUIElement] else { return }
        for panel in windows where !previous.contains(panel) {
            guard let info = read(panel, ["AXTitle", "AXChildren"]), (info[0] as? String ?? "").isEmpty,
                  var pending = info[1] as? [AXUIElement] else { continue }
            var field: AXUIElement?
            var close: AXUIElement?
            var searchViewFound = false
            var visited = 0
            while !pending.isEmpty && visited < 40 && ProcessInfo.processInfo.systemUptime < end {
                let item = pending.removeFirst()
                visited += 1
                guard let values = read(item, ["AXRole", "AXIdentifier", "AXChildren"]) else { continue }
                let role = values[0] as? String ?? ""
                switch values[1] as? String {
                case "gemini_search_view": searchViewFound = true
                case "gemini_search_text_field" where role == "AXTextField": field = item
                case "gemini_search_close_button" where role == "AXButton": close = item
                default: break
                }
                if searchViewFound && field != nil && close != nil { break }
                if ["AXGroup", "AXUnknown", "AXSplitGroup", "AXScrollArea"].contains(role) {
                    pending.append(contentsOf: values[2] as? [AXUIElement] ?? [])
                }
            }
            guard searchViewFound, let field, let close,
                  let details = read(close, ["AXWindow", "AXIdentifier"]),
                  let owner = asAXElement(details[0] as AnyObject), CFEqual(owner, panel),
                  details[1] as? String == "gemini_search_close_button",
                  let text = read(field, ["AXValue", "AXWindow"]),
                  let fieldOwner = asAXElement(text[1] as AnyObject), CFEqual(fieldOwner, panel) else { continue }
            let elapsed = ProcessInfo.processInfo.systemUptime - openedAt
            let userInteracted = [CGEventType.keyDown, .leftMouseDown, .rightMouseDown].contains {
                CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: $0) < elapsed
            }
            guard canDismissBridgeSearch(newWindow: !previous.contains(panel), currentText: text[0] as? String,
                                         ownedText: ownedText, userInteracted: userInteracted) else { return }
            _ = AXUIElementPerformAction(close, "AXPress" as CFString)
            return
        }
    }

    private func selectFromSearch(_ id: String, in main: AXUIElement) throws -> Bool {
        guard let rowID = conversationSearchRowID(for: id), searchView() == nil else { return false }
        let title = (request.conversationTitle ?? request.windowTitle?.replacingOccurrences(
            of: "^Gemini - ", with: "", options: .regularExpression) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let previous = selectedConversation(main).map { label($0, "AXIdentifier") }
        let until = min(request.deadline, Date().timeIntervalSince1970 + 15)
        var tried = Set<String>()
        var selected = false
        defer {
            if !selected, !tried.isEmpty, !shouldYield(), let previous, let current = mainWindow(),
               !isSelected(previous, in: current), let original = sidebarTask(previous, in: current) {
                try? press(original, verifyEffect: true)
            }
        }
        while Date().timeIntervalSince1970 < until, let current = mainWindow() {
            guard let candidate = try openSearchCandidate(rowID: rowID, title: title, in: current, excluding: tried)
            else { break }
            tried.insert(candidate)
            if (try? waitFor("conversation_not_selected", "Gemini did not select the bound task.", seconds: 2, {
                guard let current = self.mainWindow(), self.isSelected(id, in: current) else { return nil as Bool? }
                return true
            })) == true {
                selected = true
                return true
            }
            try yieldToSubmission()
        }
        return false
    }

    private func openSearchCandidate(rowID: String, title: String, in main: AXUIElement,
                                     excluding tried: Set<String>) throws -> String? {
        guard searchView() == nil else { return nil }
        let control = firstNode(in: main, skipSidebar: false, skipRows: true, maxDepth: 12, deadline: request.deadline, {
            label($0, "AXIdentifier") == "sidebar_header_search"
        }) ??
            asAXElement(attr(root, "AXMenuBar")).flatMap { bar in
                (attr(bar, "AXChildren") as? [AXUIElement] ?? []).first {
                    ["对话", "Conversation", "Conversations"].contains(label($0))
                }
                    .flatMap { button(nodes($0, deadline: request.deadline), ["搜索", "Search"]) }
            }
        guard let control else { return nil }
        let code = "conversation_search_unavailable"
        let detail = "Gemini search did not expose the bound task."
        do {
            try yieldToSubmission()
            guard let previous = attr(root, "AXWindows") as? [AXUIElement], previous.contains(main) else { return nil }
            let openedAt = ProcessInfo.processInfo.systemUptime
            var ownedText = ""
            var attempted = false
            var closed = false
            defer {
                if attempted && !closed {
                    dismissBridgeSearch(previous: previous, ownedText: ownedText, openedAt: openedAt)
                }
            }
            try press(control, verifyEffect: true) { attempted = true }
            let search = try waitFor(code, detail, seconds: 2.5) { self.searchView() }
            guard let field = firstNode(in: search, skipSidebar: false, maxDepth: 8, deadline: request.deadline, {
                label($0, "AXIdentifier") == "gemini_search_text_field" && label($0, "AXRole") == "AXTextField"
            }), let panel = asAXElement(attr(field, "AXWindow")), !previous.contains(panel),
                attr(field, "AXValue") as? String == "" else { return nil }
            func matchingRow() -> AXUIElement? {
                let until = min(request.deadline, Date().timeIntervalSince1970 + 0.8)
                return firstNode(in: search, skipSidebar: false, maxDepth: 12, deadline: until) { row in
                    let candidate = label(row, "AXIdentifier")
                    guard candidate.hasPrefix("gemini_search_row_"), !tried.contains(candidate),
                          label(row, "AXRole") == "AXButton" else { return false }
                    return isConversationSearchCandidate(candidate, expectedID: rowID, title: title, labels: labels(row))
                }
            }
            let target: AXUIElement
            if let recent = matchingRow() {
                target = recent
            } else {
                guard !title.isEmpty, CGPreflightPostEventAccess() else { return nil }
                try activateGemini()
                guard isFocused(field), label(field, "AXValue").isEmpty else { return nil }
                ownedText = title
                try paste(title)
                target = try waitFor(code, detail, seconds: 4) {
                    label(field, "AXValue") == title ? matchingRow() : nil
                }
            }
            try yieldToSubmission()
            let candidate = label(target, "AXIdentifier")
            guard candidate.hasPrefix("gemini_search_row_"), !tried.contains(candidate),
                  label(field, "AXValue") == ownedText else { return nil }
            try press(target, verifyEffect: true)
            closed = (try? waitFor(code, detail, seconds: 1) {
                guard let windows = attr(self.root, "AXWindows") as? [AXUIElement] else { return nil as Bool? }
                return windows.contains(panel) ? nil : true
            }) == true
            return candidate
        } catch let error as BridgeError where [code, "ax_control_unavailable", "keyboard_unavailable",
                                                "gemini_not_frontmost"].contains(error.code) {
            return nil
        }
    }

    private func revealSidebarTask(_ id: String, in main: AXUIElement) throws -> AXUIElement? {
        guard searchView() == nil, let outline = sidebarOutline(main),
              let scroll = asAXElement(attr(outline, "AXParent")), label(scroll, "AXRole") == "AXScrollArea",
              let bar = asAXElement(attr(scroll, "AXVerticalScrollBar")) else { return nil }
        let until = min(request.deadline, Date().timeIntervalSince1970 + 4)
        let original = attr(bar, "AXValue") as? Double
        var found: AXUIElement?
        defer {
            if found == nil, let original, !shouldYield() {
                _ = AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: original))
            }
        }
        let moreNames = ["显示更多会话", "查看更多会话", "Show more conversations", "Load more conversations",
                         "显示更多", "查看更多", "加载更多", "Show more", "Load more"]
        var expanded = false
        for _ in 0..<5 {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < until else { break }
            let position = attr(bar, "AXValue") as? Double
            var pressedMore = false
            let tail = (attr(outline, "AXRows") as? [AXUIElement] ?? []).suffix(2)
            func rowControls(_ element: AXUIElement, depth: Int = 0) -> [AXUIElement] {
                guard depth < 5 else { return [] }
                let children = attr(element, "AXChildren") as? [AXUIElement] ?? []
                return [element] + children.flatMap { rowControls($0, depth: depth + 1) }
            }
            let controls = (attr(scroll, "AXChildren") as? [AXUIElement] ?? []) +
                (attr(outline, "AXChildren") as? [AXUIElement] ?? []) +
                tail.flatMap { rowControls($0) }
            if !expanded, let more = button(controls, moreNames) {
                try press(more, verifyEffect: true)
                expanded = true
                pressedMore = true
            } else {
                let scrolled = AXUIElementPerformAction(scroll, "AXScrollDownByPage" as CFString)
                guard scrolled == .success || scrolled == .cannotComplete else { break }
            }
            sleepBriefly()
            found = sidebarTask(id, in: main, until: until)
            if let found { return found }
            if !pressedMore, let position, position >= 1, (attr(bar, "AXValue") as? Double) == position { break }
        }
        return nil
    }

    private func conversationHexID(from id: String) -> String? {
        var raw = id
        if raw.hasPrefix("sidebar.conversation.") {
            raw = String(raw.dropFirst("sidebar.conversation.".count))
        }
        if raw.hasPrefix("c_") {
            raw = String(raw.dropFirst(2))
        }
        guard !raw.isEmpty,
              raw.unicodeScalars.allSatisfy({ CharacterSet.alphanumerics.contains($0) || $0 == "_" || $0 == "-" }) else {
            return nil
        }
        return raw
    }

    private func openConversationDeepLink(_ id: String, in window: AXUIElement, seconds: TimeInterval) -> Bool {
        guard let hexID = conversationHexID(from: id) else { return false }
        let urlStr = "googlegemini://conversation/\(hexID)"
        let target = NSAppleEventDescriptor(processIdentifier: app.processIdentifier)
        let event = NSAppleEventDescriptor(
            eventClass: AEEventClass(kInternetEventClass),
            eventID: AEEventID(kAEGetURL),
            targetDescriptor: target,
            returnID: AEReturnID(kAutoGenerateReturnID),
            transactionID: AETransactionID(kAnyTransactionID)
        )
        event.setParam(NSAppleEventDescriptor(string: urlStr), forKeyword: AEKeyword(keyDirectObject))
        let status = AESendMessage(event.aeDesc, nil, AESendMode(kAENoReply), kAEDefaultTimeout)
        guard status == noErr else { return false }
        let expectedTitle = (request.conversationTitle ?? request.windowTitle?.replacingOccurrences(
            of: "Gemini - ", with: ""
        ))?.trimmingCharacters(in: .whitespacesAndNewlines)
        let matched: Bool = (try? waitFor("conversation_not_selected", "Gemini did not open the deep-linked conversation.", seconds: min(seconds, 6)) { () -> Bool? in
            guard let current = self.mainWindow(), CFEqual(current, window) else { return nil }
            if self.isSelected(id, in: current) { return true }
            if let expectedTitle, !expectedTitle.isEmpty {
                let winTitle = label(current, "AXTitle")
                if winTitle == "Gemini - \(expectedTitle)" || winTitle == expectedTitle {
                    return true
                }
            }
            return nil
        }) ?? false
        return matched
    }

    private func selectConversation(_ id: String, in window: AXUIElement? = nil, knownTarget: AXUIElement? = nil) throws {
        let main = try window ?? focusMainWindow()
        if isSelected(id, in: main) { return }
        let code = "conversation_not_selected"
        func switchToTarget(in window: AXUIElement, seconds: TimeInterval) throws {
            try yieldToSubmission()
            var target = knownTarget.flatMap { CFEqual(window, main) && label($0, "AXIdentifier") == id ? $0 : nil }
                ?? sidebarTask(id, in: window, maxRows: usesNativeLauncher ? 10 : nil)
            if target == nil {
                if openConversationDeepLink(id, in: window, seconds: seconds) { return }
                if try selectFromSearch(id, in: window) { return }
                target = sidebarTask(id, in: window)
                if target == nil {
                    target = try revealSidebarTask(id, in: window)
                }
            }
            guard let target else {
                try yieldToSubmission()
                throw BridgeError("conversation_not_found", "Gemini did not expose the bound task in the sidebar or search. Open the original task in Gemini Desktop.")
            }
            try yieldToSubmission()
            guard label(target, "AXIdentifier") == id else {
                throw BridgeError(code, "The target sidebar row changed before selection.")
            }
            try press(target, verifyEffect: true)
            _ = try waitFor(code, "Gemini did not confirm the bound conversation was selected.", seconds: seconds) {
                guard let current = self.mainWindow(), CFEqual(current, window) else { return nil as Bool? }
                return self.isSelected(id, in: current, target: target) ? true : nil
            } as Bool
        }
        do {
            let selectionWait: TimeInterval = request.action == "submit" ? 6
                : ((request.action == "query" || request.allowUnlabelledLookup == true) ? 20 : 12)
            try switchToTarget(in: main, seconds: selectionWait)
        } catch let error as BridgeError where request.action == "submit" && error.code == code {
            try activateGemini()
            let current = try focusMainWindow()
            if !isSelected(id, in: current) {
                try switchToTarget(in: current, seconds: 120)
            }
        }
    }

    private func checkSwitchControls(in main: AXUIElement) throws {
        try yieldToSubmission()
        let controls = nodesWithRoles(main, skipRows: true, deadline: request.deadline, interrupted: shouldYield)
        try yieldToSubmission()
        guard !controls.isEmpty else { throw BridgeError("window_unavailable", "Gemini's controls are unavailable.") }
        if controls.contains(where: { ["AXSheet", "AXDialog", "AXPopover", "AXMenu"].contains($0.1) }) {
            throw BridgeError("gemini_dialog", "Review Gemini's open dialog before switching tasks.")
        }
        if controls.contains(where: {
            $0.1 == "AXTextArea" && (attr($0.0, "AXEnabled") as? Bool) != false &&
                !isBlankComposerText(label($0.0, "AXValue"))
        }) {
            throw BridgeError("draft_present", "Gemini has an unsent draft in the selected task.")
        }
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("ui_deadline", "Gemini's draft check timed out.")
        }
    }

    private func selectTaskForTracking(_ id: String, in main: AXUIElement, knownTarget: AXUIElement? = nil) throws {
        try yieldToSubmission()
        if isSelected(id, in: main) { return }
        try checkSwitchControls(in: main)
        try selectConversation(id, in: main, knownTarget: knownTarget)
    }

    private func verifiedTask(_ visible: [AXUIElement]) -> Bool {
        let toolbar = visible.first { label($0, "AXRole") == "AXToolbar" }.map { nodes($0) } ?? []
        let statuses = ["已完成", "Completed", "Done", "正在启动", "Starting",
                        "正在运行", "Running", "失败", "Failed", "已取消", "Cancelled"]
        return folderButton(visible) != nil || composer(visible) != nil || button(toolbar, statuses) != nil
    }

    func discoverTasks() throws -> [String: Any] {
        guard let main = mainWindow(), window().map({ CFEqual($0, main) }) == true else {
            throw BridgeError("window_unavailable", "Open Gemini's main window before scanning its tasks.")
        }
        let visible = pickerElements(in: main)
        try checkForSheet(visible)
        let inputGroup = modelSelector.flatMap { asAXElement(attr($0, "AXParent")) }
        let draft = inputGroup.flatMap { group in
            (attr(group, "AXChildren") as? [AXUIElement])?.first { label($0, "AXRole") == "AXScrollArea" }
        }.map { nodes($0, skipRows: true, deadline: request.deadline) }
        guard let original = selectedConversation(main),
              button(visible, ["stop_button"]) == nil,
              !((draft ?? []).contains(where: {
                  label($0, "AXRole") == "AXTextArea" &&
                  !isBlankComposerText(label($0, "AXValue"))
              })) else {
            throw BridgeError("composer_busy", "Open an idle Gemini conversation with an empty composer before scanning the sidebar.")
        }
        let originalID = label(original, "AXIdentifier")
        let candidates = conversationButtons(main).map { label($0, "AXIdentifier") }
        var discoveries: [[String: Any]] = []
        var skipped = 0
        var attempted = 0
        for id in candidates.prefix(request.limit ?? 8) {
            guard Date().timeIntervalSince1970 < request.deadline - 6 else { break }
            attempted += 1
            do {
                try selectConversation(id, in: main)
                let result = try snapshot()
                if result["conversation_id"] as? String == id {
                    discoveries.append(result)
                } else {
                    skipped += 1
                }
            } catch {
                skipped += 1
            }
        }
        try? selectConversation(originalID, in: main)
        return ["status": "ready", "tasks": discoveries, "attempted": attempted, "skipped": skipped,
                "visible": candidates.count, "restored": isSelected(originalID, in: main)]
    }

    func selectTask() throws -> [String: Any] {
        guard let id = request.nativeConversationID, let main = mainWindow() else {
            throw BridgeError("invalid_request", "Select requires an open Gemini window and a conversation ID.")
        }
        try selectTaskForTracking(id, in: main)
        guard isSelected(id, in: main) else {
            throw BridgeError("conversation_not_selected", "Gemini did not confirm the requested task.")
        }
        return ["status": "ready", "conversation_id": id]
    }

    func snapshot() throws -> [String: Any] {
        try yieldToSubmission()
        if request.followSidebar == true, let id = request.nativeConversationID, let main = mainWindow(),
           !isSelected(id, in: main) {
            if request.allowUnlabelledLookup == true {
                try selectTaskForTracking(id, in: main)
            } else if let task = sidebarTask(id, in: main),
                      SidebarTaskStatus(description: label(task, "AXDescription")).hasResult {
                try selectTaskForTracking(id, in: main)
            }
        }
        guard let main = mainWindow(), let selected = selectedConversation(main) else {
            throw BridgeError("conversation_not_selected", "Open the Gemini task and leave its sidebar visible.")
        }
        let id = label(selected, "AXIdentifier")
        if let expected = request.nativeConversationID, expected != id {
            return ["status": "not_selected", "detail": "Gemini switched away from the bound task before it could be read."]
        }
        let visiblePairs = nodesWithRoles(main, skipRows: true, deadline: request.deadline, interrupted: shouldYield)
        let visible = visiblePairs.map { $0.0 }
        try yieldToSubmission()
        if visiblePairs.contains(where: { $0.1 == "AXSheet" }) {
            throw BridgeError("gemini_dialog", "Gemini has an open dialog.")
        }
        guard request.conversationID != nil || verifiedTask(visible) else {
            throw BridgeError("task_mode_unverified", "Select a native Gemini task with a visible task composer before binding.")
        }
        let running = visiblePairs.contains { $0.1 == "AXButton" && label($0.0, "AXIdentifier") == "stop_button" }
        var waitingForInput = SidebarTaskStatus(description: label(selected, "AXDescription")) == .attention
        var messages: [[String: String]] = []
        var latestCopy: AXUIElement?
        var latestNeedsCopy = false
        var gaps = 0
        let rows = visiblePairs.filter { $0.1 == "AXRow" }
        let count = request.limit.map { min(rows.count, max(1, $0)) } ?? rows.count
        for (row, _) in rows.suffix(count) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < request.deadline else {
                throw BridgeError("history_read_timeout", "Gemini took too long to expose this task's messages.")
            }
            let content = nodes(row, deadline: request.deadline, interrupted: shouldYield)
            try yieldToSubmission()
            if isRowWaitingForInput(in: content) {
                waitingForInput = true
                latestCopy = nil
                latestNeedsCopy = false
                continue
            }
            if let copy = content.last(where: { isMatchingButton($0, ["copy-button"]) }) {
                if let reply = readableReply(content, copy: copy) {
                    if isGeminiFailurePlaceholder(reply.text) {
                        latestCopy = nil
                        latestNeedsCopy = false
                        continue
                    }
                    var message = ["role": "assistant", "text": reply.text]
                    if reply.markdown != reply.text { message["markdown"] = reply.markdown }
                    messages.append(message)
                    latestCopy = copy
                    latestNeedsCopy = reply.needsCopy
                } else {
                    latestCopy = nil
                    latestNeedsCopy = false
                    gaps += 1
                }
            } else if let heading = taskPromptHeading(in: row, until: request.deadline),
               let text = labels(heading).first(where: { !$0.isEmpty }) {
                messages.append(["role": "user", "text": text])
                latestCopy = nil
                latestNeedsCopy = false
            } else if let stopped = stoppedResponseFooter(in: content) {
                if let reply = readableReply(content, copy: stopped),
                   !isGeminiFailurePlaceholder(reply.text) {
                    let text = MarkdownReply.cleanAX(reply.text).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !text.isEmpty {
                        var message = ["role": "assistant", "text": text]
                        if !reply.markdown.isEmpty, reply.markdown != text { message["markdown"] = reply.markdown }
                        messages.append(message)
                    }
                }
                latestCopy = nil
                latestNeedsCopy = false
            }
        }
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("history_read_timeout", "Gemini took too long to expose this task's messages.")
        }
        guard isSelected(id, in: main) else {
            return ["status": "not_selected", "detail": "Gemini switched away from the bound task while it was being read."]
        }
        let active = running || waitingForInput
        if !active, latestNeedsCopy, let latestCopy, let last = messages.indices.last,
           let text = messages[last]["text"], text != request.cachedReplyText,
           let markdown = copiedReply(latestCopy, matching: text)?.markdown {
            messages[last]["markdown"] = markdown
            messages[last]["markdown_source"] = "copy"
        }
        return ["status": active ? "running" : "ready", "conversation_id": id, "truncated": count < rows.count,
                "title": label(main).replacingOccurrences(of: "^Gemini - ", with: "", options: .regularExpression),
                "messages": messages, "unreadable_rows": gaps]
    }

    private func readableReply(_ content: [AXUIElement], copy: AXUIElement) -> ReadableReply? {
        let body = request.mode == "task"
            ? ReplyBody.taskNodes(content, copy: copy, children: { attr($0, "AXChildren") as? [AXUIElement] ?? [] },
                                  matches: { CFEqual($0, $1) })
            : content
        var roles: [String] = []
        var identifiers: [String] = []
        var mediaURLs: [String] = []
        let fragments = body.compactMap { element -> (text: String, markdown: String)? in
            let role: String
            let identifier: String
            let title: String
            let description: String
            let val: String
            let placeholder: String
            let children: [AXUIElement]
            if let values = batchAttrs(element, [
                "AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue", "AXChildren"
            ]) {
                role = values[0] as? String ?? ""
                identifier = values[1] as? String ?? ""
                title = values[2] as? String ?? ""
                description = values[3] as? String ?? ""
                val = values[4] as? String ?? ""
                placeholder = values[5] as? String ?? ""
                children = values[6] as? [AXUIElement] ?? []
            } else {
                role = label(element, "AXRole")
                guard !role.isEmpty else { return nil }
                identifier = label(element, "AXIdentifier")
                title = label(element, "AXTitle")
                description = label(element, "AXDescription")
                val = label(element, "AXValue")
                placeholder = label(element, "AXPlaceholderValue")
                children = attr(element, "AXChildren") as? [AXUIElement] ?? []
            }
            roles.append(role)
            identifiers.append(identifier)
            if role == "AXImage", let source = MarkdownReply.imageSource(attr(element, "AXURL")) {
                mediaURLs.append(source)
            }
            if role == "AXButton" {
                if identifier.hasPrefix("copy-button-copy-button") ||
                    (identifier.hasPrefix("code-widget-") && identifier.contains("-code-widget-")) {
                    return [description, val, placeholder].first { !$0.isEmpty }.map { ($0, $0) }
                }
            }
            guard ["AXTextArea", "AXStaticText"].contains(role) else { return nil }
            for child in children {
                let childRole = label(child, "AXRole")
                if !childRole.isEmpty { roles.append(childRole) }
                if childRole == "AXImage", let source = MarkdownReply.imageSource(attr(child, "AXURL")) {
                    mediaURLs.append(source)
                }
            }
            guard let text = [val, description, title].first(where: { !$0.isEmpty }) else {
                return nil
            }
            if role == "AXStaticText" && isGeminiTransientStatusText(text) {
                return nil
            }
            let markdown = role == "AXStaticText" && !description.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                ? description : text
            return (text, markdown)
        }
        let rawText = fragments.map(\.text).joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        let markdown = MarkdownReply.cleanAX(fragments.map(\.markdown).joined(separator: "\n"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawText.isEmpty || !mediaURLs.isEmpty else { return nil }
        let needsCopy = roles.contains("AXImage") ||
            ReplyBody.needsClipboardMarkdown(roles: roles, identifiers: identifiers, rawText: rawText)
        return ReadableReply(text: rawText, markdown: markdown, needsCopy: needsCopy, mediaURLs: mediaURLs)
    }

    private func copiedReply(_ copy: AXUIElement, matching text: String?) -> (text: String, markdown: String?, mediaURLs: [String])? {
        guard request.deadline - Date().timeIntervalSince1970 >= 5 else { return nil }
        func signature(_ text: String) -> String {
            String(String.UnicodeScalarView(text.unicodeScalars.lazy.filter { CharacterSet.alphanumerics.contains($0) }.prefix(32)))
        }
        let expected = text.map(signature)
        let board = NSPasteboard.general
        let prior = board.changeCount
        let original = preserveClipboard()
        guard board.changeCount == prior,
              (try? press(copy, verifyEffect: expected != nil)) != nil,
              let change: Int = try? waitFor("clipboard_unavailable", "Gemini did not copy the response.", seconds: 4, {
                  board.changeCount != prior ? board.changeCount : nil
              }) else { return nil }
        defer { restoreClipboard(original, change: change) }
        let plain = board.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard expected.map({ signature(plain) == $0 }) != false,
              board.changeCount == change else { return nil }
        let html = board.string(forType: .html).flatMap(MarkdownReply.fromHTML).flatMap { formatted in
            if let expected, signature(formatted.markdown ?? "") != expected {
                return nil as (markdown: String?, mediaURLs: [String])?
            }
            return formatted
        }
        guard board.changeCount == change, expected.flatMap({ $0.isEmpty ? nil : $0 }) != nil || html != nil,
              !plain.isEmpty || !(html?.mediaURLs ?? []).isEmpty else { return nil }
        return (plain, html?.markdown, html?.mediaURLs ?? [])
    }

    private func reopenConversation(marker: String) throws -> Bool {
        guard let title = request.windowTitle, title.hasPrefix("Gemini - ") || title.hasPrefix("Gemini — ") else { return false }
        let name = normalizedWindowTitle(title)
        guard !name.isEmpty, let main = mainWindow(), let focused = window(), CFEqual(main, focused) else { return false }
        try checkSwitchControls(in: main)
        func matchingControls(in root: AXUIElement, role: String) throws -> [AXUIElement] {
            let pairs = nodesWithRoles(root, skipSidebar: false, deadline: request.deadline, interrupted: shouldYield)
            var matches: [AXUIElement] = []
            for (element, candidateRole) in pairs where candidateRole == role {
                try yieldToSubmission()
                if labels(element).contains(name) { matches.append(element) }
                if matches.count > 1 { break }
            }
            return matches
        }
        var matches = try sidebarOutline(main).map { try matchingControls(in: $0, role: "AXButton") } ?? []
        try yieldToSubmission()
        if matches.isEmpty, let menuBar = asAXElement(attr(root, "AXMenuBar")),
           let menus = attr(menuBar, "AXChildren") as? [AXUIElement],
           let conversations = menus.first(where: {
               !self.shouldYield() && Date().timeIntervalSince1970 < self.request.deadline &&
               !Set(labels($0)).isDisjoint(with: ["对话", "Conversation", "Conversations"])
           }) {
            matches = try matchingControls(in: conversations, role: "AXMenuItem")
        }
        try yieldToSubmission()
        guard matches.count == 1 else { return false }
        try press(matches[0])
        let end = min(request.deadline, Date().timeIntervalSince1970 + 4)
        do {
            return try waitFor("conversation_not_found", "Could not reopen the task.", seconds: 4) {
                self.hasMarker(marker, until: end) ? true : nil
            }
        } catch let error as BridgeError where error.code == "conversation_not_found" {
            return false
        }
    }

    private func prepareContinuation(_ parentMarker: String) throws {
        _ = try focusMainWindow()
        guard try hasMarker(parentMarker) || reopenConversation(marker: parentMarker) else {
            throw BridgeError("conversation_not_found", "The previous conversation is not visible in Gemini. Open it in Gemini and retry with a new task ID.")
        }
        _ = try waitFor("composer_missing", "Gemini did not expose the follow-up composer.", seconds: 4) {
            self.composer(self.items())
        }
    }

    private func prepareComposer() throws {
        let main = try focusMainWindow()
        try closeSharedFolderMenu(in: main)
        let initial = nodes(main, skipSidebar: false, skipRows: true, deadline: request.deadline)
        let newChatNames = ["发起新对话", "New chat", "Start a new chat"]
        let newChat = button(initial, ["newChat_button"]) ??
            button(initial.filter { label($0, "AXIdentifier").isEmpty }, newChatNames) ??
            asAXElement(attr(root, "AXMenuBar")).flatMap { menuBar in
                button(nodes(menuBar, skipSidebar: false, deadline: request.deadline), newChatNames)
            }
        guard let newChat else {
            if button(initial, ["登录", "Sign in", "Sign In", "登录 Google 账号"]) != nil {
                throw BridgeError("login_required", "Sign in to Gemini Desktop and retry with a new task ID.")
            }
            throw BridgeError("new_chat_missing", "Gemini did not expose New chat. Check whether you are signed in.")
        }
        try press(newChat, verifyEffect: true)
        let modeButton = request.mode == "chat" ? "chat-input-mode-ask" : "chat-input-mode-assign"
        let newComposer = try waitFor("mode_missing", "Gemini did not open the new conversation composer.", seconds: 12) {
            let visible = self.pickerElements
            return button(visible, [modeButton]).map { (control: $0, hasMode: self.composer(visible) != nil) }
        }
        if !newComposer.hasMode {
            try press(newComposer.control, verifyEffect: true)
        }
        _ = try waitFor("mode_missing", "Gemini did not enter the requested mode.", seconds: 12) {
            let visible = self.pickerElements
            guard button(visible, [modeButton]) != nil else { return nil as AXUIElement? }
            return self.composer(visible)
        }
    }

    private struct ModelOption {
        let element: AXUIElement
        let name: String
        let available: Bool
        let selected: Bool
    }

    private func pickerControls(in rootElement: AXUIElement, deadline: TimeInterval? = nil) -> [(AXUIElement, String)] {
        let limit = deadline ?? request.deadline
        var result: [(AXUIElement, String)] = []
        var stack: [(AXUIElement, Int)] = [(rootElement, 0)]
        while let (element, depth) = stack.popLast() {
            guard depth < 12, !shouldYield(), Date().timeIntervalSince1970 < limit else { break }
            let role: String
            let children: [AXUIElement]
            if let values = batchAttrs(element, ["AXRole", "AXChildren"]) {
                role = values[0] as? String ?? ""
                children = values[1] as? [AXUIElement] ?? []
            } else {
                role = label(element, "AXRole")
                children = attr(element, "AXChildren") as? [AXUIElement] ?? []
            }
            guard !["AXOutline", "AXRow", "AXTable"].contains(role) else { continue }
            result.append((element, role))
            if depth + 1 < 12 {
                for child in children.reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
        return result
    }

    private func pickerElements(in rootElement: AXUIElement, deadline: TimeInterval? = nil) -> [AXUIElement] {
        pickerControls(in: rootElement, deadline: deadline).map { $0.0 }
    }

    private var pickerElements: [AXUIElement] {
        mainWindow().map { pickerElements(in: $0) } ?? []
    }

    private var popovers: [AXUIElement] {
        pickerElements.filter { label($0, "AXRole") == "AXPopover" }
    }

    private func openPopover(_ control: () throws -> AXUIElement, code: String, detail: String) throws -> AXUIElement {
        let existing = popovers
        func opened() -> AXUIElement? {
            popovers.first { candidate in !existing.contains { CFEqual($0, candidate) } }
        }
        try press(control(), verifyEffect: true)
        do {
            return try waitFor(code, detail, seconds: 2, opened)
        } catch let error as BridgeError where error.code == code {
            if let popover = opened() { return popover }
            let refreshed = try control()
            if let popover = opened() { return popover }
            try press(refreshed, verifyEffect: true)
            return try waitFor(code, detail, seconds: 5, opened)
        }
    }

    private func modelMenu() throws -> (AXUIElement, [ModelOption]) {
        let missing = "model_menu_missing"
        func selector() throws -> AXUIElement {
            try waitFor("model_selector_missing", "Gemini did not expose a model selector.", seconds: 4) {
                self.modelSelector
            }
        }
        func openModelPicker() throws -> AXUIElement {
            try openPopover(selector, code: missing, detail: "Gemini did not expose the model picker.")
        }
        let popover: AXUIElement
        do {
            popover = try openModelPicker()
        } catch let error as BridgeError where request.action == "submit" && !app.isActive &&
            [missing, "model_selector_missing"].contains(error.code) {
            try activateGemini()
            let main = try focusMainWindow()
            if let id = request.nativeConversationID, !isSelected(id, in: main) {
                throw BridgeError("composer_changed", "Gemini switched tasks before the model picker could reopen.")
            }
            popover = try openModelPicker()
        }
        let rows = nodes(popover).filter {
            label($0, "AXRole") == "AXButton" && attr($0, "AXValue") == nil
        }
        let options = rows.compactMap { item -> ModelOption? in
            guard let name = labels(item).first(where: { !$0.isEmpty }),
                  let available = attr(item, "AXEnabled") as? Bool else { return nil }
            let selected = (attr(item, "AXSelected") as? Bool) == true
            return ModelOption(element: item, name: name, available: available, selected: selected)
        }
        guard !options.isEmpty, options.count == rows.count,
              Set(options.map(\.name)).count == options.count,
              options.filter(\.selected).count == 1 else {
            try? closePopover(popover)
            throw BridgeError("model_menu_unrecognized", "Gemini's actual model rows or selected state could not be verified.")
        }
        return (popover, options)
    }

    private var modelSelector: AXUIElement? {
        pickerElements.first { label($0, "AXIdentifier") == "tab_stop_model_selector" }
            ?? button(items(skipRows: true), ["tab_stop_model_selector"])
    }

    private func closePopover(_ popover: AXUIElement) throws {
        guard popovers.contains(where: { CFEqual($0, popover) }) else { return }
        if AXUIElementPerformAction(popover, "AXCancel" as CFString) != .success {
            try activateGemini()
            if popovers.contains(where: { CFEqual($0, popover) }) {
                try key(53)
            }
        }
        try waitForPopoverToClose(popover)
    }

    private func waitForPopoverToClose(_ popover: AXUIElement) throws {
        _ = try waitFor("picker_still_open", "Gemini did not close its picker.", seconds: 2) {
            self.popovers.contains { CFEqual($0, popover) } ? nil : true
        } as Bool
        sleepBriefly()
    }

    private func readModels() throws -> [ModelOption] {
        let (popover, options) = try modelMenu()
        try closePopover(popover)
        return options
    }

    private func effortControl(in popover: AXUIElement) -> AXUIElement? {
        button(nodes(popover), ["思考等级", "思考级别", "Thinking level"])
    }

    private func effortValue(_ text: String) -> String {
        let level = text.split(whereSeparator: { "、,，:：".contains($0) }).first.map(String.init) ?? text
        switch level.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "最小", "minimal": return "minimal"
        case "低", "low": return "low"
        case "中", "medium": return "medium"
        case "高", "high": return "high"
        default: return level
        }
    }

    private func effortOptions(in menu: AXUIElement, requested: String? = nil) throws -> [[String: Any]] {
        guard let control = effortControl(in: menu) else {
            if requested != nil {
                throw BridgeError("effort_unavailable", "The selected Gemini model in this mode has no thinking-level picker.")
            }
            return []
        }
        let picker = try openPopover({ control }, code: "effort_menu_missing", detail: "Gemini did not expose the thinking-level picker.")
        defer { try? closePopover(picker) }
        let rows = nodes(picker).filter {
            label($0, "AXRole") == "AXButton" && (attr($0, "AXEnabled") as? Bool) == true
        }.compactMap { row -> (element: AXUIElement, name: String, value: String, selected: Bool)? in
            guard let name = labels(row).first(where: { !$0.isEmpty }) else { return nil }
            return (row, name, effortValue(name), (attr(row, "AXSelected") as? Bool) == true)
        }
        guard rows.filter(\.selected).count == 1, Set(rows.map(\.value)).count == rows.count else {
            throw BridgeError("effort_menu_unrecognized", "Gemini's thinking-level choices or selected state could not be verified.")
        }
        if let requested {
            guard let row = rows.first(where: { $0.value == requested || $0.name == requested }) else {
                throw BridgeError("effort_unavailable", "Available thinking levels: \(rows.map(\.value).joined(separator: ", ")).")
            }
            if !row.selected {
                try press(row.element, verifyEffect: true)
                try waitForPopoverToClose(picker)
            }
            return [["value": row.value, "label": row.name]]
        }
        return rows.map { ["value": $0.value, "label": $0.name, "selected": $0.selected] }
    }

    private func readModelAndEffort() throws -> (model: String, effort: String?) {
        let (menu, options) = try modelMenu()
        defer { try? closePopover(menu) }
        let model = try selectedModel(in: options)
        let value = effortControl(in: menu).map { effortValue(label($0, "AXValue")) }
        try closePopover(menu)
        return (model, value)
    }

    private func selectedModel(in options: [ModelOption]) throws -> String {
        guard let model = options.first(where: { $0.selected && $0.available }) else {
            throw BridgeError("model_unavailable", "Gemini's current model is unavailable. Select an available model in Gemini and retry.")
        }
        return model.name
    }

    private func chooseModel(_ name: String) throws -> String {
        if let expected = request.modelSelectorLabel {
            let controls = pickerElements
            if !controls.contains(where: { label($0, "AXRole") == "AXPopover" }),
               let selector = controls.first(where: { label($0, "AXIdentifier") == "tab_stop_model_selector" }),
               (attr(selector, "AXEnabled") as? Bool) == true,
               label(selector, "AXDescription").split(whereSeparator: { "、，,".contains($0) }).first?
                .trimmingCharacters(in: .whitespacesAndNewlines) == expected {
                return name
            }
        }
        let (menu, options) = try modelMenu()
        defer { try? closePopover(menu) }
        guard let option = options.first(where: { $0.name == name && $0.available }) else {
            throw BridgeError("model_unavailable", "The requested model is unavailable in this Gemini mode.")
        }
        if option.selected {
            try closePopover(menu)
            return name
        }
        let modelName = name.split(whereSeparator: { $0.isWhitespace || "、，,".contains($0) }).last.map(String.init)
        let uniqueName = modelName.map { suffix in options.filter { $0.name.hasSuffix(suffix) }.count == 1 } == true
        try press(option.element, verifyEffect: true)
        try waitForPopoverToClose(menu)
        if let modelName, uniqueName {
            _ = try waitFor("model_not_selected", "Gemini did not select the requested model in this mode.", seconds: 3) {
                guard let selector = self.modelSelector else { return nil as Bool? }
                let words = label(selector, "AXDescription").split(whereSeparator: {
                    $0.isWhitespace || "、，,".contains($0)
                })
                return words.first.map(String.init) == modelName ? true : nil
            }
        } else {
            guard try selectedModel(in: readModels()) == name else {
                throw BridgeError("model_not_selected", "Gemini did not select the requested model in this mode.")
            }
        }
        return name
    }

    func usageQuota() throws -> [String: Any] {
        let titles = ["用量限额", "Usage limits", "Usage Limits"]
        func windows() -> [AXUIElement]? {
            attr(root, "AXWindows") as? [AXUIElement]
        }
        guard let originalWindows = windows() else {
            throw BridgeError("quota_settings_unavailable", "Could not inspect Gemini's windows before opening settings.")
        }
        let existing = originalWindows.first(where: isSettingsWindow)
        func openedSettings() -> AXUIElement? {
            windows()?.first { candidate in
                !originalWindows.contains { CFEqual($0, candidate) } && isSettingsWindow(candidate)
            }
        }
        var openingRequested = false
        var ownedWindow: AXUIElement?
        defer {
            if openingRequested {
                // Cleanup can run after the operation deadline. Only use the
                // native close control of the exact window opened by this call.
                if let target = ownedWindow ?? openedSettings(),
                   windows()?.contains(where: { CFEqual($0, target) }) == true,
                   let close = asAXElement(attr(target, "AXCloseButton")) {
                    let status = AXUIElementPerformAction(close, "AXPress" as CFString)
                    if status != .success {
                        NSLog("Gemini Desktop Bridge could not close its settings window (AX %d).", status.rawValue)
                    }
                }
            }
        }
        let settings: AXUIElement
        if let existing {
            settings = existing
        } else {
            try key(43, flags: .maskCommand)
            openingRequested = true
            settings = try waitFor("quota_settings_unavailable", "Gemini's settings window did not open.", seconds: 5) {
                openedSettings()
            }
            ownedWindow = settings
        }
        let row = try waitFor("quota_page_unavailable", "Gemini Settings has no visible Usage limits page.", seconds: 4) {
            nodes(settings, skipSidebar: false).first {
                label($0, "AXRole") == "AXRow" && nodes($0).contains {
                    !Set(labels($0)).isDisjoint(with: titles)
                }
            }
        }
        if (attr(row, "AXSelected") as? Bool) != true {
            let selected = AXUIElementSetAttributeValue(row, "AXSelected" as CFString, kCFBooleanTrue)
            if selected != .success { try press(row) }
        }
        var periods = parseQuotaLabels([])
        _ = try? waitFor("quota_fields_unavailable", "Gemini did not expose both usage periods.", seconds: 7) {
            let labelGroups = nodes(settings).filter {
                ["AXStaticText", "AXGroup", "AXHeading", "AXProgressIndicator"].contains(label($0, "AXRole"))
            }.map(labels)
            periods = parseQuotaLabels(labelGroups)
            return (periods.fiveHour["status"] as? String) == "ready" &&
                (periods.weekly["status"] as? String) == "ready" ? true : nil
        } as Bool
        // Keep the original top-level fields, including status, scoped to weekly usage.
        var result = periods.weekly
        result["five_hour"] = periods.fiveHour
        result["weekly"] = periods.weekly
        return result
    }

    func listModels() throws -> [String: Any] {
        let visible = items()
        let previous = mainWindow().flatMap { selectedConversation($0) }.map { label($0, "AXIdentifier") }
        let inBoundTask = request.mode == "task" && previous != nil && composer(visible) != nil
        if button(visible, ["stop_button"]) != nil || composer(visible).map({ !isBlankComposerText(label($0, "AXValue")) }) == true {
            throw BridgeError("composer_busy", "Finish the current Gemini turn or draft before refreshing the model list.")
        }
        defer {
            if !inBoundTask, let previous, Date().timeIntervalSince1970 < request.deadline {
                try? selectConversation(previous)
            }
        }
        if !inBoundTask { try prepareComposer() }
        let (menu, options) = try modelMenu()
        defer { try? closePopover(menu) }
        let initial = try selectedModel(in: options)
        let efforts = request.mode == "chat" ? [] : try effortOptions(in: menu)
        try closePopover(menu)
        return [
            "status": "ready",
            "mode": request.mode ?? "task",
            "selected": initial,
            "models": options.filter(\.available).map { option -> [String: Any] in
                ["label": option.name, "available": true, "selected": option.selected,
                 "efforts": option.selected ? efforts : []]
            }
        ]
    }

    func submit() throws -> [String: Any] {
        guard let message = request.message, let marker = request.marker else {
            throw BridgeError("invalid_request", "The message and task marker are required.")
        }
        var retainPickerCopies = false
        defer {
            if !retainPickerCopies { removePickerCopies() }
        }
        let continuing = request.continueMarker != nil || request.conversationID != nil
        if let conversationID = request.nativeConversationID {
            try selectTaskForTracking(conversationID, in: focusMainWindow())
            if request.restartNativeRecovery == true, request.recoveryAfter != nil {
                try verifyNativeRecovery()
                try restartGeminiForRecovery(in: focusMainWindow(), conversationID: conversationID)
                try selectTaskForTracking(conversationID, in: focusMainWindow())
                recordSubmissionStage("recovery_restart")
            }
        } else if let continueMarker = request.continueMarker {
            try prepareContinuation(continueMarker)
        } else {
            try prepareComposer()
        }
        recordSubmissionStage("window_and_selection")
        let main = try focusMainWindow()
        try closeSharedFolderMenu(in: main)
        let bound = request.conversationID != nil
        func sidebarSelection(until: TimeInterval?) -> String? {
            sidebarOutline(main, until: until).flatMap { selectedSidebarRow($0, until: until) }
                .map { label($0, "AXIdentifier") }
        }
        let originalSelection = continuing ? nil : sidebarSelection(until: nil)
        func conversationMatches(until: TimeInterval? = nil) -> Bool {
            guard mainWindow().map({ CFEqual($0, main) }) == true else { return false }
            if let id = request.nativeConversationID {
                return isSelected(id, in: main, until: until)
            }
            if let marker = request.continueMarker {
                return hasMarker(marker, until: until)
            }
            return sidebarSelection(until: until) == originalSelection
        }
        func stopButtonPresent() -> Bool {
            button(pickerElements(in: main), ["stop_button"]) != nil
        }
        if stopButtonPresent() {
            // A long Gemini turn can still be streaming while the bridge has no task to
            // track. Wait for it to finish instead of failing the new message outright.
            let idleSeconds = min(600, max(0, request.deadline - Date().timeIntervalSince1970 - 5))
            _ = try? waitFor("composer_busy", "Gemini is still running in the target conversation.",
                             seconds: idleSeconds) { stopButtonPresent() ? nil : true }
            guard !stopButtonPresent() else {
                throw BridgeError("composer_busy", "Gemini is still running in the target conversation.")
            }
        }
        let before = pickerElements(in: main)
        try checkForSheet(before)
        let originalInput = try waitFor("composer_changed", "Gemini did not expose the target task composer.", seconds: 12) {
            conversationMatches() ? self.composer(self.pickerElements(in: main)) : nil
        }
        guard isBlankComposerText(label(originalInput, "AXValue")) else {
            throw BridgeError("draft_present", "Finish or clear the unsent draft in Gemini first.")
        }
        func checkTarget() throws {
            if conversationMatches() { return }
            let grace = min(1.5, max(0, request.deadline - Date().timeIntervalSince1970))
            if grace > 0, (try? waitFor("composer_changed", "Gemini switched conversations before the message could be sent.", seconds: grace) {
                conversationMatches() ? true : nil
            }) != nil {
                return
            }
            throw BridgeError("composer_changed", "Gemini switched conversations before the message could be sent.")
        }
        func restoreComposer() throws {
            try activateGemini()
            guard openPanel() == nil else {
                throw BridgeError("gemini_dialog", "Finish or cancel the open picker in Gemini.")
            }
            let current = try focusMainWindow()
            if let id = request.nativeConversationID {
                try selectTaskForTracking(id, in: current)
            }
            try checkTarget()
            let controls = pickerElements(in: main)
            try checkForSheet(controls)
            guard let input = composer(controls), bound || CFEqual(input, originalInput),
                  isBlankComposerText(label(input, "AXValue")) else {
                throw BridgeError("composer_changed", "The original Gemini composer did not return after reopening the menu.")
            }
        }
        let matchText = normalizedPrompt(message)
        let countDeadline = request.deadline - 2
        let history = bound ? self.items(skipRows: true) : []
        if request.recoverStalledTurn == true {
            try verifyRecoveryTail(in: history, prompt: matchText, until: countDeadline)
        }
        var baseline: [String: Any] = bound && request.recoveryAfter == nil
            ? try submissionAnchor(prompt: matchText, in: history, until: countDeadline) : [:]
        if request.recoveryAfter != nil { try verifyNativeRecovery() }
        if bound, !(request.files ?? []).isEmpty {
            for row in history.reversed() where label(row, "AXRole") == "AXRow" {
                guard Date().timeIntervalSince1970 < countDeadline else { break }
                let content = nodes(row, deadline: countDeadline)
                if let copy = button(content, ["copy-button"]), let reply = readableReply(content, copy: copy),
                   !isGeminiFailurePlaceholder(reply.text) {
                    baseline["previousReplyHash"] = replyFingerprint(reply.text)
                    break
                }
            }
        }
        recordSubmissionStage("previous_turn")
        try checkTarget()
        if let sharedFolder = request.sharedFolder {
            try recoverSubmissionMenu(
                ["folder_control_missing", "folder_menu_missing", "folder_menu_still_open", "ax_control_unavailable"],
                restore: restoreComposer
            ) {
                try selectSharedFolder(sharedFolder, in: main, checkTarget: checkTarget)
            }
        } else if !continuing, let directory = request.directory {
            try selectFolder(directory)
        }
        try checkTarget()
        let model = request.model != nil ? try chooseModel(request.model!) : nil
        var applied: [String: Any] = [:]
        if let folder = request.sharedFolder { applied["selected_shared_folder"] = folder }
        if let model { applied["selected_model"] = model }
        if let effort = request.effort {
            let (menu, options) = try modelMenu()
            defer { try? closePopover(menu) }
            let targetModel = try model ?? selectedModel(in: options)
            let choice = try effortOptions(in: menu, requested: effort).first?["value"] as? String
            try closePopover(menu)
            let verified = try readModelAndEffort()
            guard let choice, verified.effort == choice, verified.model == targetModel else {
                throw BridgeError("effort_not_selected", "Gemini did not retain the requested thinking level and model.")
            }
            if model == nil { applied["selected_model"] = targetModel }
            applied["selected_effort"] = choice
        }
        let attachmentsStarted = callFolder.appendingPathComponent("attachments-started")
        var stagedAttachments: [(source: String, target: String)] = []
        for file in request.files ?? [] {
            try checkTarget()
            var openedFile = false
            try recoverSubmissionMenu(
                ["attachment_menu_missing", "file_picker_missing", "path_input_missing", "file_not_selected",
                 "keyboard_unavailable", "ax_control_unavailable"],
                canRetry: { !openedFile }, restore: restoreComposer
            ) {
                let target = try selectFile(file, checkTarget: checkTarget) {
                    try Data().write(to: attachmentsStarted, options: .atomic)
                    openedFile = true
                }
                stagedAttachments.append((source: file, target: target))
            }
        }
        recordSubmissionStage("options")
        let items = pickerElements
        try checkForSheet(items)
        let attached = continuing || (request.directory.map { currentFolderIsNamed(displayNames(for: $0), items) } ?? true)
        guard let input = composer(items), attached, conversationMatches(), button(items, ["stop_button"]) == nil else {
            throw BridgeError("composer_changed", "Gemini no longer has the expected task composer and directory.")
        }
        guard let initialText = attr(input, "AXValue") as? String, isBlankComposerText(initialText) else {
            throw BridgeError("draft_present", "Finish or clear the unsent draft in Gemini first.")
        }
        let normalizedMessage = message.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let prompt = bound ? normalizedMessage : "\(marker)\n\(normalizedMessage)"
        guard request.deadline - Date().timeIntervalSince1970 > 2, conversationMatches() else {
            throw BridgeError("composer_changed", "The target task is no longer ready to send.")
        }
        let draftURL = callFolder.appendingPathComponent("draft-started")
        var sendAttempted = false
        defer {
            if !sendAttempted {
                try? FileManager.default.removeItem(at: armedURL)
                let until = Date().timeIntervalSince1970 + 2
                let controls = pickerElements(in: main, deadline: until)
                if composer(controls).map({ CFEqual($0, input) }) == true,
                   !controls.contains(where: { label($0, "AXRole") == "AXSheet" }),
                   conversationMatches(until: until),
                   let current = attr(input, "AXValue") as? String {
                    if current == prompt {
                        _ = AXUIElementSetAttributeValue(input, "AXValue" as CFString, initialText as CFString)
                    }
                    if attr(input, "AXValue") as? String == initialText {
                        try? FileManager.default.removeItem(at: draftURL)
                    }
                }
            }
        }
        func pasteDraft(replacingBridgeDraft: Bool = false) throws {
            try activateGemini()
            let controls = pickerElements(in: main)
            try checkForSheet(controls)
            guard composer(controls).map({ CFEqual($0, input) }) == true, conversationMatches(),
                  let current = attr(input, "AXValue") as? String, isBlankComposerText(current) || current == prompt else {
                throw BridgeError("composer_changed", "The Gemini composer changed before pasting.")
            }
            _ = AXUIElementSetAttributeValue(input, "AXFocused" as CFString, kCFBooleanTrue)
            _ = try waitFor("composer_changed", "The Gemini composer could not be focused for pasting.", seconds: 1) {
                self.isFocused(input) && conversationMatches() ? true : nil
            } as Bool
            let focusedText = label(input, "AXValue")
            if focusedText == prompt && !replacingBridgeDraft { return }
            guard focusedText == prompt || isBlankComposerText(focusedText) else {
                throw BridgeError("composer_changed", "Gemini's draft changed before pasting.")
            }
            if !focusedText.isEmpty { try key(0, flags: .maskCommand) }
            try checkTarget()
            try paste(prompt)
        }
        try Data().write(to: draftURL, options: .atomic)
        try checkCancellation()
        if AXUIElementSetAttributeValue(input, "AXValue" as CFString, prompt as CFString) != .success ||
            label(input, "AXValue") != prompt {
            try pasteDraft()
        }
        func attachmentElement(_ target: String, role: String, in items: [AXUIElement]) -> AXUIElement? {
            items.first { element in
                label(element, "AXRole") == role &&
                    ["AXHelp", "AXTitle", "AXDescription", "AXValue"].contains { label(element, $0) == target }
            }
        }
        func uploadRetryButton(_ target: String, in items: [AXUIElement]) -> AXUIElement? {
            items.first {
                isAttachmentUploadRetry(
                    role: label($0, "AXRole"),
                    description: labels($0).joined(separator: " "),
                    help: label($0, "AXHelp"),
                    target: target
                )
            }
        }
        func uploadFailed(_ target: String, in items: [AXUIElement]) -> Bool {
            if uploadRetryButton(target, in: items) != nil { return true }
            return items.contains {
                isAttachmentUploadWarning(
                    role: label($0, "AXRole"),
                    value: label($0, "AXValue"),
                    help: label($0, "AXHelp"),
                    target: target
                )
            }
        }
        func retryUpload(_ target: String, in items: [AXUIElement]) throws -> Bool {
            if let retry = uploadRetryButton(target, in: items) {
                try press(retry, verifyEffect: true, beforeAction: checkTarget)
                return true
            }
            guard let image = attachmentElement(target, role: "AXImage", in: items) else { return false }
            try activateGemini()
            try checkTarget()
            let point = try hover(image)
            let current = pickerElements
            if let retry = uploadRetryButton(target, in: current) {
                try press(retry, verifyEffect: true, beforeAction: checkTarget)
                return true
            }
            guard let visible = attachmentElement(target, role: "AXImage", in: current), CFEqual(image, visible),
                  uploadFailed(target, in: current) else { return false }
            try checkTarget()
            try checkCancellation()
            for event in [CGEventType.leftMouseDown, .leftMouseUp] {
                CGEvent(mouseEventSource: nil, mouseType: event, mouseCursorPosition: point,
                        mouseButton: .left)?.post(tap: .cghidEventTap)
            }
            do {
                return try waitFor("attachment_retry_no_effect", "Gemini did not restart the upload.", seconds: 1.5) {
                    let controls = self.pickerElements
                    return attachmentElement(target, role: "AXBusyIndicator", in: controls) != nil ||
                        !uploadFailed(target, in: controls) ? true : nil
                }
            } catch let error as BridgeError where error.code == "attachment_retry_no_effect" {
                return false
            }
        }
        func removeAttachment(_ target: String) throws {
            let controls = pickerElements
            try checkTarget()
            if let chip = attachmentElement(target, role: "AXImage", in: controls) ??
                attachmentElement(target, role: "AXStaticText", in: controls) {
                try activateGemini()
                try hover(chip)
            }
            let remove = try waitFor(
                "attachment_remove_missing",
                "Gemini did not expose the remove control for the failed attachment.",
                seconds: 3
            ) {
                self.pickerElements.first {
                    let role = label($0, "AXRole")
                    let description = labels($0).joined(separator: " ").lowercased()
                    return role == "AXButton" && label($0, "AXHelp") == target &&
                        (description.contains("移除附件") || description.contains("remove attachment"))
                }
            }
            try press(remove, verifyEffect: true, beforeAction: checkTarget)
            _ = try waitFor(
                "attachment_remove_failed",
                "Gemini did not remove the failed attachment.",
                seconds: 4
            ) {
                let current = self.pickerElements
                return ["AXImage", "AXStaticText", "AXBusyIndicator"].allSatisfy {
                    attachmentElement(target, role: $0, in: current) == nil
                } ? true : nil
            } as Bool
        }
        func reattach(_ source: String) throws -> String {
            try selectFile(source, checkTarget: checkTarget) {
                try Data().write(to: attachmentsStarted, options: .atomic)
            }
        }

        func waitForAttachmentSubmit() throws -> AXUIElement {
            let uploadDeadline = min(request.deadline - 2, Date().timeIntervalSince1970 + 300)
            var attempts: [String: Int] = [:]
            while true {
                try checkCancellation()
                try checkTarget()
                let controls = pickerElements
                if let index = stagedAttachments.firstIndex(where: {
                    uploadFailed($0.target, in: controls)
                }) {
                    let attachment = stagedAttachments[index]
                    let attempt = attempts[attachment.source, default: 0]
                    if attempt < 2 {
                        attempts[attachment.source] = attempt + 1
                        if try !retryUpload(attachment.target, in: controls) {
                            try removeAttachment(attachment.target)
                            let replacement = try reattach(attachment.source)
                            stagedAttachments[index].target = replacement
                        }
                        recordSubmissionStage("attachment_retry_\(attempt + 1)")
                        let pause = Double(attempt + 1) * 2
                        Thread.sleep(forTimeInterval: pause)
                        continue
                    }
                    do {
                        try removeAttachment(attachment.target)
                    } catch {
                        retainPickerCopies = true
                    }
                    let name = URL(fileURLWithPath: attachment.source).lastPathComponent
                    throw BridgeError(
                        "attachment_upload_failed",
                        "Gemini could not upload \(name) after retrying. " +
                            (retainPickerCopies
                                ? "The attachment was left in the composer for a manual retry."
                                : "The failed attachment was removed; resend the task.")
                    )
                }
                if !stagedAttachments.contains(where: {
                    attachmentElement($0.target, role: "AXBusyIndicator", in: controls) != nil
                }), let control = button(controls, ["send_button"]),
                    (attr(control, "AXEnabled") as? Bool) == true {
                    return control
                }
                guard Date().timeIntervalSince1970 < uploadDeadline else {
                    throw BridgeError(
                        "composer_not_ready",
                        "Gemini did not finish uploading its attachments before the submission deadline."
                    )
                }
                Thread.sleep(forTimeInterval: 0.25)
            }
        }
        let send: AXUIElement
        if stagedAttachments.isEmpty {
            let detail = "Gemini did not enable Submit for the current draft."
            let canPaste = CGPreflightPostEventAccess()
            func enabledSubmit() -> AXUIElement? {
                guard let control = button(self.pickerElements(in: main), ["send_button"]),
                      (attr(control, "AXEnabled") as? Bool) == true else { return nil }
                return control
            }
            do {
                send = try waitFor("composer_not_ready", detail, seconds: canPaste ? 1 : 20, enabledSubmit)
            } catch let error as BridgeError where error.code == "composer_not_ready" && canPaste {
                // Some composers update AXValue before Gemini processes the text edit.
                try pasteDraft(replacingBridgeDraft: true)
                recordSubmissionStage("composer_paste")
                send = try waitFor("composer_not_ready", detail, seconds: 19, enabledSubmit)
            }
        } else {
            send = try waitForAttachmentSubmit()
        }
        if request.recoverStalledTurn == true {
            try verifyRecoveryTail(in: self.items(skipRows: true), prompt: matchText, until: countDeadline)
        }
        if request.recoveryAfter != nil { try verifyNativeRecovery() }
        let finalControls = pickerElements(in: main)
        try checkForSheet(finalControls)
        guard label(input, "AXValue") == prompt,
              composer(finalControls).map({ CFEqual($0, input) }) == true,
              button(finalControls, ["send_button"]).map({ CFEqual($0, send) }) == true,
              button(finalControls, ["stop_button"]) == nil,
              conversationMatches() else {
            throw BridgeError("composer_changed", "Gemini's composer changed before submission.")
        }
        recordSubmissionStage("composer")
        let priorSelectedID = (!bound && request.captureConversation == true)
            ? selectedConversation(main).map { label($0, "AXIdentifier") }
            : nil
        let arm = bound ? try JSONSerialization.data(withJSONObject: baseline) : Data()
        try press(send, verifyEffect: bound || request.captureConversation == true) {
            try arm.write(to: armedURL, options: .atomic)
            try checkCancellation()
            sendAttempted = true
        }
        recordSubmissionStage("press")
        applied["submission_timings_ms"] = submissionTimings
        if bound {
            applied["status"] = "submission_unknown"
            applied["phase"] = "verifying_delivery"
            return applied
        }
        if request.captureConversation == true && request.mode == "task" {
            let captureWait = usesNativeLauncher ? 20.0 : 4.0
            let captureDeadline = min(request.deadline, Date().timeIntervalSince1970 + captureWait)
            if let newID: String = try? waitFor("submission_unconfirmed", "", seconds: captureWait, {
                guard let current = self.mainWindow(),
                      let selected = self.selectedConversation(current, until: captureDeadline) else { return nil }
                return verifiedFirstConversation(label(selected, "AXIdentifier"), previousID: priorSelectedID) {
                    self.recentPromptMatches(marker, in: current, until: captureDeadline)
                } selectedID: {
                    guard let latest = self.mainWindow(), CFEqual(current, latest),
                          let verified = self.selectedConversation(latest, until: captureDeadline) else { return nil }
                    return label(verified, "AXIdentifier")
                }
            }) {
                return applied.merging([
                    "status": "running",
                    "new_conversation_id": newID,
                    "window_title": label(mainWindow() ?? main),
                ]) { current, _ in current }
            }
        }
        do {
            let observation: [String: Any] = try waitFor("submission_unconfirmed", "Gemini did not expose the submitted task yet. Query this task ID.", seconds: usesNativeLauncher ? 15.0 : 6.0) {
                self.observation(marker: marker)
            }
            return observation.merging(applied) { current, _ in current }
        } catch {
            applied["status"] = "submission_unknown"
            applied["detail"] = "Bridge attempted to send, but could not verify the submitted turn. Query the same task ID."
            return applied
        }
    }

    var launchTime: TimeInterval? { app.launchDate?.timeIntervalSince1970 }

    private func verifyNativeRecovery() throws {
        let result = try boundObservation(promptText: "", priorMatches: nil, canRevealReply: false)
        guard let expected = request.recoveryAfter, result?["recovery_tail"] as? String == expected else {
            throw BridgeError("recovery_tail_changed", "Gemini no longer shows the verified failed turn at the end of the task.")
        }
    }

    private func verifyRecoveryTail(in items: [AXUIElement], prompt: String, until deadline: TimeInterval) throws {
        let changed = BridgeError("recovery_tail_changed", "Gemini no longer ends at the previous turn. The T3 turn was not resent.")
        for row in items.reversed() {
            guard Date().timeIntervalSince1970 < deadline else { throw changed }
            guard label(row, "AXRole") == "AXRow",
                  let heading = taskPromptHeading(in: row, until: deadline) else { continue }
            let samePreviousTurn = request.previousPromptID.map { label(heading, "AXIdentifier") == $0 }
                ?? request.previousPromptText.map { previous in labels(heading).contains { normalizedPrompt($0) == previous } }
                ?? false
            guard samePreviousTurn, !matchesBoundPrompt(heading, prompt: prompt),
                  Date().timeIntervalSince1970 < deadline else { throw changed }
            return
        }
        throw changed
    }

    private func submissionAnchor(prompt: String, in items: [AXUIElement], until deadline: TimeInterval) throws -> [String: Any] {
        var matches = 0
        var firstHeading = true
        for item in items.reversed() {
            guard Date().timeIntervalSince1970 < deadline else {
                throw BridgeError("submission_baseline_unavailable", "Gemini did not expose the previous turn before sending.")
            }
            guard label(item, "AXRole") == "AXRow",
                  let heading = taskPromptHeading(in: item, until: deadline) else { continue }
            if labels(heading).contains(where: isNativeQuestionAnswerSummary) { continue }
            if firstHeading {
                let id = label(heading, "AXIdentifier")
                if id.hasPrefix("userMessage."), id.count > "userMessage.".count,
                   !["userMessage.expandButton", "userMessage.expandButton-userMessage.expandButton"].contains(id) {
                    return ["previousPromptID": id]
                }
                if !matchesBoundPrompt(heading, prompt: prompt),
                   let text = labels(heading).map(normalizedPrompt).first(where: { !$0.isEmpty }) {
                    return ["previousPromptText": text]
                }
                firstHeading = false
            }
            if matchesBoundPrompt(heading, prompt: prompt) { matches += 1 }
        }
        guard Date().timeIntervalSince1970 < deadline else {
            throw BridgeError("submission_baseline_unavailable", "Gemini did not expose the previous turn before sending.")
        }
        return ["priorMatches": matches]
    }

    private func turnFailure(in content: [AXUIElement], replyText: String?, title: String) -> [String: Any]? {
        let placeholder = replyText.flatMap { isGeminiFailurePlaceholder($0) ? $0 : nil }
        guard replyText == nil || placeholder != nil else { return nil }
        let rules = ConfirmationRules()
        let card = content.first { label($0, "AXIdentifier") == ConfirmationRules.failedTurnID }
        func hasRetry(in items: [AXUIElement], inFailedTurn: Bool) -> Bool {
            items.contains { item in
                guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline,
                      label(item, "AXRole") == "AXButton" else { return false }
                let id = label(item, "AXIdentifier")
                return rules.isNativeRetry(identifier: id, title: inFailedTurn ? label(item) : "",
                                           description: inFailedTurn ? label(item, "AXDescription") : "",
                                           inFailedTurn: inFailedTurn, enabled: attr(item, "AXEnabled") as? Bool)
            }
        }
        let canRetry = hasRetry(in: content, inFailedTurn: false) ||
            hasRetry(in: content.filter { label($0, "AXIdentifier") == ConfirmationRules.failedTurnID },
                     inFailedTurn: true) ||
            (card.map { hasRetry(in: nodes($0, deadline: request.deadline, interrupted: shouldYield),
                                 inFailedTurn: true) } ?? false)
        guard card != nil || canRetry || placeholder != nil else { return nil }
        var result: [String: Any] = [
            "status": canRetry ? "attention_required" : "task_failed",
            "window_title": title, "code": "gemini_turn_error",
            "detail": canRetry ? (placeholder ?? "Gemini displayed a native turn error.") :
                "Gemini reported an error and did not expose a native retry button for this turn."
        ]
        if canRetry { result["phase"] = "native_retry" }
        return result
    }

    private func stoppedResponseFooter(in content: [AXUIElement]) -> AXUIElement? {
        content.last { element in
            label(element, "AXRole") == "AXStaticText" &&
                labels(element).contains(where: isGeminiStoppedResponseMarker)
        }
    }

    private func isRowWaitingForInput(in content: [AXUIElement]) -> Bool {
        let rules = ConfirmationRules()
        let confirmIDs: Set<String> = [
            "tab_stop_允许", "tab_stop_取消", "tab_stop_继续", "tab_stop_提交",
            "tab_stop_始终允许", "tab_stop_允许一次", "tab_stop_一律允許", "tab_stop_允許一次",
            "tab_stop_Allow", "tab_stop_Always allow", "tab_stop_Always Allow",
            "tab_stop_Allow once", "tab_stop_Allow Once",
            "tab_stop_Cancel", "tab_stop_Deny", "tab_stop_Continue", "tab_stop_Submit",
        ]
        for element in content {
            let role: String
            let id: String
            let title: String
            let desc: String
            let valText: String?
            let enabled: Bool?
            if let values = batchAttrs(element, ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXEnabled"]) {
                role = values[0] as? String ?? ""
                id = values[1] as? String ?? ""
                title = values[2] as? String ?? ""
                desc = values[3] as? String ?? ""
                valText = values[4] as? String
                enabled = values[5] as? Bool
            } else {
                role = label(element, "AXRole")
                guard !role.isEmpty else { continue }
                id = label(element, "AXIdentifier")
                title = label(element, "AXTitle")
                desc = label(element, "AXDescription")
                valText = attr(element, "AXValue") as? String
                enabled = attr(element, "AXEnabled") as? Bool
            }
            if role == "AXStaticText" {
                let texts = [title, desc, valText ?? ""].filter { !$0.isEmpty }
                if texts.contains(where: isGeminiWaitingForInputStatus) { return true }
            } else if role == "AXButton" {
                guard enabled != false else { continue }
                if confirmIDs.contains(id) { return true }
                if rules.action(title: title, description: desc, identifier: id, enabled: enabled) != nil {
                    return true
                }
            }
        }
        return false
    }

    private func isRowThinking(in content: [AXUIElement]) -> Bool {
        content.contains { element in
            let role = label(element, "AXRole")
            guard role == "AXHeading" || role == "AXStaticText" else { return false }
            return labels(element).contains(where: isGeminiThinkingStatus)
        }
    }

    private func recordReplyMedia(_ urls: [String], conversationID: String?, in main: AXUIElement,
                                  result: inout [String: Any]) {
        guard !urls.isEmpty, let id = conversationID, id.hasPrefix("sidebar.conversation."),
              let marker = request.marker, !shouldYield(), let current = mainWindow(),
              CFEqual(current, main), isSelected(id, in: current, until: request.deadline),
              !shouldYield() else { return }
        let source: [String: Any] = ["conversation_id": id, "task_marker": marker, "urls": urls]
        result["reply_media_source"] = source
    }

    private func completedReply(_ copy: AXUIElement, readable reply: ReadableReply?,
                                conversationID: String?, in main: AXUIElement, done: Bool,
                                promptVerified: Bool = true) -> [String: Any]? {
        let canPressCopy = isMatchingButton(copy, ["copy-button"])
        let shouldCopy = reply == nil || reply!.needsCopy
        let copied: (text: String, markdown: String?, mediaURLs: [String])?
        if canPressCopy && shouldCopy && (reply != nil || (done && label(copy, "AXIdentifier") == "copy-button")),
           let id = conversationID, isSelected(id, in: main) {
            copied = copiedReply(copy, matching: reply?.text)
        } else {
            copied = nil
        }
        guard let rawText = reply?.text ?? copied?.text else { return nil }
        let text = MarkdownReply.cleanAX(rawText).trimmingCharacters(in: .whitespacesAndNewlines)
        let mediaURLs = promptVerified ? (copied?.mediaURLs ?? []) + (reply?.mediaURLs ?? []) : []
        guard !text.isEmpty || !mediaURLs.isEmpty else { return nil }
        if isGeminiFailurePlaceholder(text) {
            return turnFailure(in: [], replyText: text, title: label(main))
        }
        var completed: [String: Any] = ["status": "completed", "reply": text, "window_title": label(main)]
        if let markdown = copied?.markdown ?? reply?.markdown, !markdown.isEmpty, markdown != text {
            completed["reply_markdown"] = markdown
        }
        recordReplyMedia(mediaURLs, conversationID: conversationID, in: main, result: &completed)
        return completed
    }

    private func replyAfterAttachment(baseline: String, rows: [AXUIElement], in main: AXUIElement,
                                      until deadline: TimeInterval) throws -> [String: Any]? {
        var candidate: (AXUIElement, ReadableReply)?
        for row in rows.reversed() {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return nil }
            let content = nodes(row, deadline: deadline, interrupted: shouldYield)
            try yieldToSubmission()
            guard let copy = button(content, ["copy-button"]), let reply = readableReply(content, copy: copy),
                  !isGeminiFailurePlaceholder(reply.text) else {
                if taskPromptHeading(in: row, until: deadline) != nil { return nil }
                continue
            }
            if replyFingerprint(reply.text) == baseline {
                return candidate.flatMap {
                    completedReply($0.0, readable: $0.1, conversationID: request.nativeConversationID,
                                   in: main, done: true, promptVerified: false)
                }
            }
            guard candidate == nil else { return nil }
            candidate = (copy, reply)
        }
        return nil
    }

    private func recoveryGenerating(rows: ArraySlice<AXUIElement>, title: String, until deadline: TimeInterval) throws -> [String: Any] {
        var result: [String: Any] = ["status": "running", "phase": "recovery_waiting", "window_title": title]
        for row in rows {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { break }
            if let heading = taskPromptHeading(in: row, until: deadline) {
                if labels(heading).contains(where: isNativeQuestionAnswerSummary) { continue }
                break
            }
            let content = nodes(row, deadline: deadline, interrupted: shouldYield)
            guard !content.contains(where: { label($0, "AXIdentifier") == ConfirmationRules.failedTurnID }) else { continue }
            for element in content where label(element, "AXRole") == "AXStaticText" {
                guard label(element, "AXIdentifier").isEmpty else { continue }
                let text = normalizedPrompt(MarkdownReply.cleanAX(label(element, "AXValue")))
                guard text.count >= 12, !isGeminiFailurePlaceholder(text), !isGeminiTransientStatusText(text) else { continue }
                let sample: [String: Any] = ["prefix": replyFingerprint(String(text.prefix(12))), "chars": text.count]
                result["stream_sample"] = sample
            }
        }
        return result
    }

    private func revealLatestReply(near prompt: AXUIElement, in window: AXUIElement) throws -> Bool {
        guard let id = request.nativeConversationID, isSelected(id, in: window) else { return false }
        var element = prompt
        for _ in 0..<10 {
            try yieldToSubmission()
            if label(element, "AXRole") == "AXScrollArea",
               let scroll = asAXElement(attr(element, "AXVerticalScrollBar")),
               let value = attr(scroll, "AXValue") as? Double {
                let end = attr(scroll, "AXMaxValue") as? Double ?? 1
                guard value < end, isSelected(id, in: window) else { return false }
                try yieldToSubmission()
                return AXUIElementSetAttributeValue(scroll, "AXValue" as CFString, NSNumber(value: end)) == .success
            }
            guard let parent = asAXElement(attr(element, "AXParent")) else { return false }
            element = parent
        }
        return false
    }

    private func boundObservation(promptText: String, priorMatches: Int?, canRevealReply: Bool = true,
                                  marker: String? = nil, sidebarStatus: SidebarTaskStatus = .unlabelled) throws -> [String: Any]? {
        guard let main = mainWindow() else { return nil }
        let deadline = request.deadline - 1.5
        if let id = request.nativeConversationID, !isSelected(id, in: main, until: deadline) { return nil }
        let waiting = ["status": "result_unavailable", "detail": "Gemini did not finish exposing this turn before the read deadline."]
        var rows: [AXUIElement] = []
        var controls: [AXUIElement] = []
        var toolbarRoot: AXUIElement?
        var hasSheet = false
        for (item, role) in nodesWithRoles(main, skipRows: true, deadline: deadline, interrupted: shouldYield) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            switch role {
            case "AXRow": rows.append(item)
            case "AXToolbar": if toolbarRoot == nil { toolbarRoot = item }
            case "AXSheet": hasSheet = true
            case "AXButton", "AXMenuItem", "AXRadioButton", "": controls.append(item)
            default: break
            }
        }
        typealias Heading = (identifier: String, texts: [String])
        var cachedHeadings: [Int: Heading?] = [:]
        func headingForRow(_ index: Int) -> Heading? {
            if let hit = cachedHeadings[index] { return hit }
            guard let element = taskPromptHeading(in: rows[index], until: deadline) else {
                cachedHeadings.updateValue(nil, forKey: index)
                return nil
            }
            let keys = ["AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]
            let fields = batchAttrs(element, keys)
            let identifier = fields.map { $0[0] as? String ?? "" } ?? label(element, "AXIdentifier")
            guard !identifier.hasPrefix("sidebar.") else { return nil }
            let texts = fields.map { $0.dropFirst().compactMap { $0 as? String } } ?? labels(element)
            let heading = (identifier, texts)
            cachedHeadings[index] = heading
            return heading
        }
        var matches = 0
        var promptIndex: Int?
        var latestPromptIndex: Int?
        let anchored = marker == nil && (request.previousPromptID != nil || request.previousPromptText != nil)
        var sawAnchor = !anchored
        var recovering = request.recoveryMarker != nil
        var unanchoredMatcher = UnanchoredPromptMatcher(
            priorMatches: priorMatches ?? 0,
            recoverUniquePrompt: request.recoverUniquePrompt == true,
            requireTrailing: request.requireTrailingPrompt == true || request.verifyDelivery == true
        )
        if !recovering, request.action == "query", request.mode == "task", let taskMarker = request.marker {
            let recoveryPrefix = String(taskMarker.dropLast()) + " recovery "
            for index in rows.indices.reversed() {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                guard let heading = headingForRow(index),
                      !heading.texts.contains(where: isNativeQuestionAnswerSummary) else { continue }
                if heading.texts.contains(where: { $0.hasPrefix(recoveryPrefix) }) {
                    promptIndex = index
                    recovering = true
                    sawAnchor = true
                }
                break
            }
        }
        let fromTail = anchored || marker != nil || request.recoveryAfter != nil
        let indices = promptIndex != nil ? [] : (fromTail ? Array(rows.indices.reversed()) : Array(rows.indices))
        for index in indices {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            guard let heading = headingForRow(index) else { continue }
            if let expected = request.recoveryAfter {
                if heading.texts.contains(where: isNativeQuestionAnswerSummary) { continue }
                guard heading.texts.contains(where: { !$0.isEmpty && replyFingerprint($0) == expected }) else { return nil }
                promptIndex = index
                break
            }
            if let marker {
                if heading.texts.contains(where: { $0.hasPrefix(marker) }) {
                    promptIndex = index
                    break
                }
                continue
            }
            if anchored {
                let matchesID = request.previousPromptID.map { heading.identifier == $0 } ?? false
                let matchesText = request.previousPromptText.map { text in
                    heading.texts.contains { normalizedPrompt($0) == text }
                } ?? false
                if matchesID || matchesText {
                    sawAnchor = true
                    break
                }
            }
            if heading.texts.contains(where: isNativeQuestionAnswerSummary) { continue }
            let matchesPrompt = heading.texts.contains { matchesBoundPromptText($0, prompt: promptText) }
            if anchored {
                if latestPromptIndex == nil { latestPromptIndex = index }
                if matchesPrompt {
                    promptIndex = index
                    matches += 1
                }
                continue
            }
            guard unanchoredMatcher.observe(index: index, matchesPrompt: matchesPrompt) else {
                return nil
            }
            promptIndex = unanchoredMatcher.promptIndex
            matches = unanchoredMatcher.matches
        }
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < deadline else { return waiting }
        let title = label(main)
        let recoverable = request.recoverUniquePrompt == true && matches == 1 && promptIndex == latestPromptIndex
        if request.verifyDelivery == true && !recovering && marker == nil {
            if anchored {
                guard matches == 1, promptIndex == latestPromptIndex else { return nil }
            } else {
                guard let priorMatches, matches > priorMatches, matches - priorMatches == 1 else { return nil }
            }
            guard sawAnchor || recoverable, promptIndex != nil else { return nil }
            if sidebarStatus == .running && !hasSheet {
                return ["status": "running", "phase": "generating", "window_title": title]
            }
        }
        let toolbar = toolbarRoot.map { nodes($0, deadline: deadline, interrupted: shouldYield) } ?? []
        let toolbarDone = button(toolbar, ["已完成", "Completed", "Done"]) != nil
        guard sawAnchor || recoverable, let promptIndex else {
            if let baseline = request.previousReplyHash,
               button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"]) == nil,
               button(controls, ["stop_button"]) == nil,
               !hasSheet {
                return try replyAfterAttachment(baseline: baseline, rows: rows, in: main, until: deadline)
            }
            return nil
        }
        let failed = button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"])
        func recoverableFailure(_ failure: [String: Any]) throws -> [String: Any] {
            guard request.mode == "task", request.conversationID != nil else { return failure }
            for index in rows.indices.dropFirst(promptIndex).reversed() {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                guard let heading = headingForRow(index),
                      let text = heading.texts.first(where: { !$0.isEmpty }),
                      !isNativeQuestionAnswerSummary(text) else { continue }
                guard index == promptIndex else { return failure }
                var result = failure
                result["recovery_tail"] = replyFingerprint(text)
                return result
            }
            return failure
        }
        if hasSheet {
            return ["status": "attention_required", "window_title": title]
        }
        if button(controls, ["stop_button"]) != nil {
            if recovering {
                return try recoveryGenerating(rows: rows.dropFirst(promptIndex + 1), title: title, until: deadline)
            }
            return ["status": "running", "window_title": title]
        }
        let promptContent = nodes(rows[promptIndex], deadline: deadline, interrupted: shouldYield)
        let promptError = turnFailure(in: promptContent, replyText: nil, title: title)
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < deadline else { return waiting }
        if let promptError, promptError["phase"] as? String == "native_retry" { return try recoverableFailure(promptError) }
        var hasInitialError = promptError != nil
        var signals: [TurnRowSignal] = []
        var rowMeta: [(footer: AXUIElement?, reply: ReadableReply?, failure: [String: Any]?)] = []
        var continuation: (index: Int, prompt: String)?
        for index in rows.indices.dropFirst(promptIndex + 1) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            if let heading = headingForRow(index) {
                if heading.texts.contains(where: isNativeQuestionAnswerSummary) {
                    hasInitialError = false
                    signals.removeAll()
                    rowMeta.removeAll()
                    continue
                }
                let soFar = TurnStateClassifier.classify(
                    rows: signals, sidebarStatus: sidebarStatus, toolbarDone: toolbarDone,
                    allowScrollReveal: request.allowScrollReveal == true, hasInitialError: hasInitialError
                )
                if soFar.done, soFar.artifactOnly, let cue = heading.texts.map(normalizedPrompt).first(where: { !$0.isEmpty }),
                   ["继续", "Continue"].contains(cue) {
                    continuation = (index, cue)
                }
                break
            }
            let content = nodes(rows[index], deadline: deadline, interrupted: shouldYield)
            try yieldToSubmission()
            if isRowWaitingForInput(in: content) {
                let failure = turnFailure(in: content, replyText: nil, title: title)
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                signals.append(TurnRowSignal(
                    hasFailure: failure != nil, isWaitingForInput: failure == nil, isThinking: false,
                    hasCopyButton: false, hasExplicitStoppedMarker: false, hasReadableReply: false, hasArtifactPreview: false
                ))
                rowMeta.append((footer: nil, reply: nil, failure: failure))
                continue
            }
            let copy = content.last { isMatchingButton($0, ["copy-button"]) }
            let stopped = copy == nil ? stoppedResponseFooter(in: content) : nil
            let replyFooter = copy ?? stopped
            let reply = replyFooter.flatMap { readableReply(content, copy: $0) }
            let failure = turnFailure(in: content, replyText: reply?.text, title: title)
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return waiting }
            let thinking = copy == nil && stopped == nil && failure == nil ? isRowThinking(in: content) : false
            let artifact = copy != nil && reply == nil ? (button(content, ["复制你的本地文件预览图"]) != nil) : false
            signals.append(TurnRowSignal(
                hasFailure: failure != nil, isWaitingForInput: false, isThinking: thinking,
                hasCopyButton: copy != nil, hasExplicitStoppedMarker: stopped != nil,
                hasReadableReply: reply != nil, hasArtifactPreview: artifact
            ))
            rowMeta.append((footer: replyFooter, reply: reply, failure: failure))
        }
        let classified = TurnStateClassifier.classify(
            rows: signals, sidebarStatus: sidebarStatus, toolbarDone: toolbarDone,
            allowScrollReveal: request.allowScrollReveal == true, hasInitialError: hasInitialError
        )
        let done = classified.done
        switch classified.outcome {
        case .failure:
            if let failure = rowMeta.reversed().compactMap(\.failure).first ?? (hasInitialError ? promptError : nil) {
                return try recoverableFailure(failure)
            }
        case .stoppedEmpty:
            return [
                "status": "task_failed",
                "window_title": title,
                "code": "gemini_turn_stopped",
                "detail": "Gemini stopped responding before producing a reply."
            ]
        case .completed(let rowIndex, _):
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            let meta = rowMeta[rowIndex]
            if let footer = meta.footer,
               let result = completedReply(footer, readable: meta.reply,
                                           conversationID: request.nativeConversationID, in: main, done: done) {
                return result
            }
        case .waitingForInput:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            return ["status": "running", "phase": "waiting_for_input", "window_title": title]
        case .thinking:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            return ["status": "running", "phase": "generating", "window_title": title]
        case .sidebarAttention:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
            return ["status": "attention_required", "phase": "sidebar_attention", "window_title": title]
        case .idle:
            if request.recoveryAfter != nil { return nil }
            if let failed {
                return ["status": "task_failed", "window_title": title,
                        "detail": labels(failed).filter { !$0.isEmpty }.joined(separator: " ")]
            }
        }
        if let continuation {
            for row in rows.dropFirst(continuation.index + 1) {
                try yieldToSubmission()
                guard Date().timeIntervalSince1970 < deadline else { return waiting }
                if taskPromptHeading(in: row, until: deadline) != nil { break }
                let content = nodes(row, deadline: deadline, interrupted: shouldYield)
                guard !isRowWaitingForInput(in: content), !isRowThinking(in: content),
                      let replyFooter = content.last(where: { isMatchingButton($0, ["copy-button"]) }) ??
                        stoppedResponseFooter(in: content),
                      let reply = readableReply(content, copy: replyFooter),
                      turnFailure(in: content, replyText: reply.text, title: title) == nil,
                      var result = completedReply(replyFooter, readable: reply, conversationID: request.nativeConversationID,
                                                  in: main, done: done) else { continue }
                let markdown = result["reply_markdown"] as? String ?? reply.markdown
                result["reply_markdown"] = "> 来自 Gemini 原生会话的「\(continuation.prompt)」续接。\n\n" + markdown
                result["reply_to_native_prompt"] = continuation.prompt
                return result
            }
        }
        if done || request.allowScrollReveal == true {
            if canRevealReply, deadline - Date().timeIntervalSince1970 > 5,
               try revealLatestReply(near: rows[promptIndex], in: main) {
                sleepBriefly()
                if let revealed = try boundObservation(promptText: promptText, priorMatches: priorMatches,
                                                       canRevealReply: false, marker: marker,
                                                       sidebarStatus: sidebarStatus) {
                    return revealed
                }
            }
            if done {
                return ["status": "result_unavailable", "phase": "completed_reply_unavailable",
                        "detail": "Gemini marked this task completed, but the reply was not readable."]
            }
        }
        return ["status": "running", "phase": "idle_without_reply", "window_title": title]
    }

    private func observation(marker: String) -> [String: Any]? {
        guard let main = mainWindow() else { return nil }
        let selected: String?
        if let id = request.nativeConversationID {
            guard isSelected(id, in: main, until: request.deadline) else { return nil }
            selected = id
        } else {
            selected = selectedConversation(main).map { label($0, "AXIdentifier") }
        }
        let pairs = nodesWithRoles(main, deadline: request.deadline, interrupted: shouldYield)
        guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline,
              let promptIndex = pairs.firstIndex(where: { isPrompt($0.0, marker: marker, role: $0.1) }) else { return nil }
        let items = pairs.map { $0.0 }
        let toolbar = pairs.first { $0.1 == "AXToolbar" }.map {
            nodes($0.0, deadline: request.deadline, interrupted: shouldYield)
        } ?? []
        let failed = button(toolbar, ["失败", "任务失败", "Failed", "Canceled", "Cancelled", "已取消"])
        let complete = button(toolbar, ["已完成", "Completed", "Done"])
        let stop = pairs.first {
            $0.1 == "AXButton" && !shouldYield() && Date().timeIntervalSince1970 < request.deadline &&
                isMatchingButton($0.0, ["stop_button"])
        }
        let prompt = items[promptIndex]
        // Older virtualized rows can omit AXParent even when they remain in AXChildren.
        let promptRow = ancestorRow(prompt) ?? pairs[..<promptIndex].reversed().first { candidate in
            candidate.1 == "AXRow" && nodesWithRoles(candidate.0, deadline: request.deadline, interrupted: shouldYield)
                .contains { isPrompt($0.0, marker: marker, role: $0.1) }
        }?.0
        let tail = items.dropFirst(promptIndex + 1)
        let nextPrompt = tail.indices.first { index in
            guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return true }
            let (item, role) = pairs[index]
            return isPrompt(item, marker: "[Gemini Bridge ", role: role) ||
                (label(item, "AXIdentifier").hasPrefix("userMessage.") &&
                    !labels(item).contains(where: isNativeQuestionAnswerSummary))
        }
        guard !shouldYield(), Date().timeIntervalSince1970 < request.deadline else { return nil }
        let turnItems = nextPrompt.map { tail[..<$0] } ?? tail
        let copy = turnItems.last { item in
            guard isMatchingButton(item, ["copy-button"]), let row = ancestorRow(item) else { return false }
            return promptRow.map { !CFEqual($0, row) } ?? false
        }
        let title = label(main)
        let turnSlice = Array(turnItems)
        let rowWaiting = stop == nil && isRowWaitingForInput(in: turnSlice)
        let stoppedFooter = stop == nil && copy == nil && request.mode == "task" && !rowWaiting
            ? stoppedResponseFooter(in: turnSlice)
            : nil
        let stoppedRowNodes = stoppedFooter.flatMap(ancestorRow).map {
            nodes($0, deadline: request.deadline, interrupted: shouldYield)
        }
        let stoppedWaiting = stoppedRowNodes.map { isRowWaitingForInput(in: $0) } ?? false
        let stoppedReply = (stoppedWaiting ? nil : stoppedFooter).flatMap { footer in
            stoppedRowNodes.flatMap { readableReply($0, copy: footer) }
        }
        let copyRow = stop == nil && request.mode == "task"
            ? copy.flatMap(ancestorRow).map { nodes($0, deadline: request.deadline, interrupted: shouldYield) }
            : nil
        let taskReply = copy.flatMap { control in copyRow.flatMap { readableReply($0, copy: control) } }
        let chatReply = request.mode != "task" && stop == nil && failed == nil && !rowWaiting &&
            (complete != nil || request.mode == "chat" || request.conversationID != nil) ? copy.flatMap(replyText) : nil
        var result: [String: Any] = ["status": "running", "window_title": title]
        if stop == nil, let failure = turnFailure(in: copyRow ?? stoppedRowNodes ?? turnSlice,
                                                  replyText: request.mode == "task" ? (taskReply?.text ?? stoppedReply?.text) : chatReply?.text,
                                                  title: title) {
            result = failure
        } else if failed != nil {
            result["status"] = "task_failed"
            result["detail"] = failed.map { labels($0).filter { !$0.isEmpty }.joined(separator: " ") }
        } else if stop == nil && rowWaiting {
            result["phase"] = "waiting_for_input"
        } else if stop == nil && stoppedFooter != nil && !stoppedWaiting && request.mode == "task" {
            if let reply = stoppedReply {
                let cleanText = MarkdownReply.cleanAX(reply.text).trimmingCharacters(in: .whitespacesAndNewlines)
                if !cleanText.isEmpty {
                    result["status"] = "completed"
                    result["reply"] = cleanText
                    if !reply.markdown.isEmpty, reply.markdown != cleanText { result["reply_markdown"] = reply.markdown }
                    recordReplyMedia(reply.mediaURLs, conversationID: selected, in: main, result: &result)
                } else {
                    result = [
                        "status": "task_failed",
                        "window_title": title,
                        "code": "gemini_turn_stopped",
                        "detail": "Gemini stopped responding before producing a reply."
                    ]
                }
            } else {
                result = [
                    "status": "task_failed",
                    "window_title": title,
                    "code": "gemini_turn_stopped",
                    "detail": "Gemini stopped responding before producing a reply."
                ]
            }
        } else if stop == nil && (complete != nil || ((request.mode == "chat" || request.conversationID != nil) && copy != nil)) {
            if request.mode == "task", let copy,
               let completed = completedReply(copy, readable: taskReply, conversationID: selected,
                                              in: main, done: complete != nil) {
                result = completed
            } else if let reply = chatReply {
                result["status"] = "completed"
                result["reply"] = reply.text
                recordReplyMedia(reply.mediaURLs, conversationID: selected, in: main, result: &result)
            } else {
                result["status"] = "result_unavailable"
                result["detail"] = "Gemini marked the task completed but no readable response was exposed. Query again."
            }
        } else {
            result["phase"] = toolbar.compactMap {
                labels($0).first { ["正在启动", "Starting", "正在运行", "Running"].contains($0) }
            }.first ?? "generating"
            if let modal = pairs.first(where: { $0.1 == "AXSheet" })?.0 {
                result["status"] = "attention_required"
                result["detail"] = nodesWithRoles(modal, deadline: request.deadline, interrupted: shouldYield)
                    .filter { $0.1 == "AXStaticText" }.flatMap { labels($0.0) }.filter { !$0.isEmpty }.joined(separator: "\n")
            }
        }
        if request.captureConversation == true {
            guard let selected, conversationSearchRowID(for: selected) != nil,
                  let latest = mainWindow(), CFEqual(main, latest), isSelected(selected, in: latest) else { return nil }
            result["new_conversation_id"] = selected
        }
        return result
    }

    private func ancestorRow(_ element: AXUIElement) -> AXUIElement? {
        var current = element
        for _ in 0..<12 {
            if label(current, "AXRole") == "AXRow" { return current }
            guard let parent = asAXElement(attr(current, "AXParent")) else { break }
            current = parent
        }
        return nil
    }

    private func replyText(_ copy: AXUIElement) -> (text: String, mediaURLs: [String])? {
        var fragments: [String] = []
        var roles: [String] = []
        var identifiers: [String] = []
        var mediaURLs: [String] = []
        func collect(_ element: AXUIElement, depth: Int = 0) {
            guard depth < 28 else { return }
            let role = label(element, "AXRole")
            let identifier = label(element, "AXIdentifier")
            roles.append(role)
            identifiers.append(identifier)
            guard !["AXButton", "AXMenuButton", "AXMenu", "AXToolbar"].contains(role) else { return }
            if role == "AXImage", let source = MarkdownReply.imageSource(attr(element, "AXURL")) {
                mediaURLs.append(source)
            }
            if role == "AXStaticText", let content = labels(element).first(where: {
                !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }) {
                if !isGeminiTransientStatusText(content) {
                    fragments.append(content)
                }
                return
            }
            for child in attr(element, "AXChildren") as? [AXUIElement] ?? [] { collect(child, depth: depth + 1) }
        }
        if let row = ancestorRow(copy) { collect(row) }
        let axText = fragments.isEmpty ? nil : fragments.joined(separator: "\n")
        let needsCopy = roles.contains("AXImage") ||
            ReplyBody.needsClipboardMarkdown(roles: roles, identifiers: identifiers, rawText: axText ?? "")
        let copied = app.isActive && needsCopy ? copiedReply(copy, matching: axText) : nil
        let text = MarkdownReply.cleanAX(copied?.text ?? axText ?? "")
        mediaURLs = (copied?.mediaURLs ?? []) + mediaURLs
        return text.isEmpty && mediaURLs.isEmpty ? nil : (text, mediaURLs)
    }

    private struct TaskInputCard {
        let submit: AXUIElement
        let question: String
        let choices: [(text: String, button: AXUIElement)]
        var options: [String] { choices.map(\.text) }
    }

    private func taskInputCard(in window: AXUIElement) throws -> TaskInputCard? {
        let deadline = min(request.deadline, Date().timeIntervalSince1970 + 5)
        var containers = [window]
        var index = 0
        var card: AXUIElement?
        var submit: AXUIElement?
        while index < containers.count, Date().timeIntervalSince1970 < deadline {
            try yieldToSubmission()
            let element = containers[index]
            index += 1
            var raw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(element, ["AXRole", "AXIdentifier", "AXChildren"] as CFArray,
                                                        [], &raw) == .success,
                  let fields = raw as? [Any], fields.count == 3, let role = fields[0] as? String else { continue }
            if role == "AXButton", let id = fields[1] as? String, ["tab_stop_提交", "tab_stop_Submit"].contains(id) {
                card = asAXElement(attr(element, "AXParent"))
                submit = element
                break
            }
            if ["AXWindow", "AXGroup", "AXSplitGroup", "AXUnknown"].contains(role),
               let children = fields[2] as? [AXUIElement] {
                containers.append(contentsOf: children)
            }
        }
        guard let card, let submit else { return nil }
        var headings: [String] = []
        var questionTexts: [String] = []
        var choices: [(text: String, button: AXUIElement)] = []
        var numbers = Set<Int>()
        for element in nodes(card, skipRows: true, deadline: deadline, interrupted: shouldYield) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < deadline else { return nil }
            let role = label(element, "AXRole")
            if role == "AXHeading" {
                if let heading = labels(element).map({ $0.trimmingCharacters(in: .whitespacesAndNewlines) }).first(where: {
                    !$0.isEmpty
                }), !headings.contains(heading) {
                    headings.append(heading)
                }
            }
            if role == "AXStaticText" {
                for text in labels(element)
                    .map({ $0.trimmingCharacters(in: .whitespacesAndNewlines) })
                    where !text.isEmpty
                        && !isGeminiTransientStatusText(text)
                        && text.range(of: #"^\d+,\s+\S"#, options: .regularExpression) == nil
                        && !questionTexts.contains(text) {
                    questionTexts.append(text)
                }
            }
            if role == "AXButton",
               let option = labels(element).map({ $0.trimmingCharacters(in: .whitespacesAndNewlines) }).first(where: {
                $0.range(of: #"^\d+,\s+\S"#, options: .regularExpression) != nil
            }), let number = option.split(separator: ",", maxSplits: 1).first.flatMap({ Int($0) }) {
                guard numbers.insert(number).inserted else { return nil }
                choices.append((option, element))
            }
        }
        try yieldToSubmission()
        guard choices.count >= 2, numbers == Set(1...choices.count) else { return nil }
        var question = ""
        if headings.count == 1, let heading = headings.first {
            let suffix = ", " + choices.map {
                $0.text.split(separator: ",", maxSplits: 1)[1].trimmingCharacters(in: .whitespaces)
            }.joined(separator: ", ")
            question = heading.hasSuffix(suffix) ? String(heading.dropLast(suffix.count)) : heading
        }
        if question.isEmpty {
            question = questionTexts.first ?? ""
        }
        guard !question.isEmpty else { return nil }
        return TaskInputCard(submit: submit, question: question, choices: choices)
    }

    private func inputChoiceSelected(_ choice: AXUIElement) -> Bool? {
        if let selected = attr(choice, "AXSelected") as? Bool { return selected }
        switch label(choice, "AXValue").lowercased() {
        case "已选中", "选中", "selected": return true
        case "未选中", "not selected", "unselected": return false
        default: return nil
        }
    }

    func answerTaskInput() throws -> [String: Any] {
        let changed = BridgeError("task_input_changed", "The original Gemini question could not be verified.")
        guard let id = request.nativeConversationID, let question = request.inputQuestion, !question.isEmpty,
              let options = request.inputOptions, let answer = request.inputChoice, let main = mainWindow() else {
            throw changed
        }
        try selectTaskForTracking(id, in: main)
        func verifiedCard() throws -> TaskInputCard {
            guard let selected = selectedConversation(main), label(selected, "AXIdentifier") == id,
                  SidebarTaskStatus(description: label(selected, "AXDescription")) == .attention,
                  let card = try taskInputCard(in: main), card.question == question, card.options == options,
                  isSelected(id, in: main, target: selected) else { throw changed }
            return card
        }
        let card = try verifiedCard()
        guard let choice = card.choices.first(where: { $0.text == answer }),
              (attr(choice.button, "AXEnabled") as? Bool) == true else { throw changed }
        if inputChoiceSelected(choice.button) != true {
            try press(choice.button) {
                guard self.isSelected(id, in: main) else { throw changed }
                try self.yieldToSubmission()
            }
        }
        let needsSubmit: Bool = try waitFor("task_input_not_ready", "Gemini's question did not acknowledge the option.",
                                            seconds: 5) {
            guard let current = self.selectedConversation(main),
                  self.isSelected(id, in: main, target: current) else { return nil }
            let status = SidebarTaskStatus(description: label(current, "AXDescription"))
            if status == .running || status.hasResult { return false }
            return self.inputChoiceSelected(choice.button) == true ? true : nil
        }
        if !needsSubmit { return ["status": "input_selected"] }
        let updated = try verifiedCard()
        guard let selected = updated.choices.first(where: { $0.text == answer }),
              (attr(updated.submit, "AXEnabled") as? Bool) == true else { throw changed }
        guard inputChoiceSelected(selected.button) == true else { throw changed }
        try press(updated.submit) {
            guard self.isSelected(id, in: main) else { throw changed }
            try self.yieldToSubmission()
        }
        return ["status": "input_submitted"]
    }

    func stop() throws -> [String: Any] {
        guard let id = request.nativeConversationID, !id.isEmpty else {
            throw BridgeError("conversation_not_selected", "Gemini could not identify the task to stop.")
        }
        try activateGemini()
        var main = try focusMainWindow()
        try selectTaskForTracking(id, in: main)
        main = mainWindow() ?? main
        guard isSelected(id, in: main) else {
            throw BridgeError("conversation_not_selected", "Gemini switched away from the task before it could be stopped.")
        }

        let before = pickerElements(in: main)
        try checkForSheet(before)
        guard let stop = button(before, ["stop_button"]) else {
            return ["status": "not_running", "conversation_id": id, "window_title": label(main)]
        }
        try press(stop, verifyEffect: true) {
            guard self.isSelected(id, in: main) else {
                throw BridgeError("conversation_not_selected", "Gemini switched away from the task before it could be stopped.")
            }
        }
        let _: Bool = try waitFor("stop_not_confirmed", "Gemini did not acknowledge the stop request.", seconds: 5,
                                  { () -> Bool? in
            guard let current = self.mainWindow(), self.isSelected(id, in: current) else {
                return nil
            }
            let visible = self.pickerElements(in: current)
            return button(visible, ["stop_button"]) == nil ? true : nil
        })

        main = mainWindow() ?? main
        let status = SidebarTaskStatus(description: selectedConversation(main).map { label($0, "AXDescription") } ?? "")
        if let observed = try boundObservation(
            promptText: normalizedPrompt(request.message ?? ""),
            priorMatches: request.priorMatches,
            marker: request.marker,
            sidebarStatus: status
        ) {
            return observed
        }
        if let marker = request.marker, let observed = observation(marker: marker) {
            return observed
        }
        return ["status": "stopped", "conversation_id": id, "window_title": label(main)]
    }

    func query() throws -> [String: Any] {
        try yieldToSubmission()
        guard let marker = request.marker else { throw BridgeError("invalid_request", "Missing task marker.") }
        if let conversationID = request.nativeConversationID {
            var main: AXUIElement
            if let immediate = mainWindow() {
                main = immediate
            } else {
                main = try waitFor("window_unavailable", "Gemini's main window is not accessible.", seconds: usesNativeLauncher ? 10.0 : 2.5) {
                    self.cachedMainWindow = nil
                    return self.mainWindow()
                }
            }
            var visible = sidebarTask(conversationID, in: main, maxRows: request.allowUnlabelledLookup == false ? 16 : nil)
            try yieldToSubmission()
            if visible == nil, request.allowUnlabelledLookup != false {
                do {
                    try selectTaskForTracking(conversationID, in: main)
                    main = mainWindow() ?? main
                    if let selected = selectedConversation(main), label(selected, "AXIdentifier") == conversationID {
                        visible = selected
                    }
                } catch let error as BridgeError where error.code == "conversation_not_found" {
                    return ["status": error.code, "detail": error.detail]
                }
            }
            try yieldToSubmission()
            guard let task = visible else {
                return ["status": "sidebar_waiting", "phase": "sidebar_not_visible"]
            }
            let taskID: String
            let taskDesc: String
            if let fields = batchAttrs(task, ["AXIdentifier", "AXDescription"]) {
                taskID = fields[0] as? String ?? ""
                taskDesc = fields[1] as? String ?? ""
            } else {
                taskID = label(task, "AXIdentifier")
                taskDesc = label(task, "AXDescription")
            }
            guard taskID == conversationID else {
                return ["status": "sidebar_waiting", "phase": "sidebar_not_visible"]
            }
            let status = SidebarTaskStatus(description: taskDesc)
            if status == .running, request.recoveryMarker == nil, request.verifyDelivery != true {
                return ["status": "sidebar_waiting", "phase": "generating"]
            }
            var isCurrent = isSelected(conversationID, in: main)
            if status == .running, !isCurrent, request.allowUnlabelledLookup == false {
                return ["status": "sidebar_waiting", "phase": "generating"]
            }
            if status == .attention && request.verifyDelivery != true {
                let flagged = ["status": "attention_required", "phase": "sidebar_attention"]
                if !isCurrent {
                    guard request.allowUnlabelledLookup != false else { return flagged }
                    try selectTaskForTracking(conversationID, in: main, knownTarget: task)
                }
                let card = try taskInputCard(in: main)
                guard isSelected(conversationID, in: main) else { return flagged }
                isCurrent = true
                if let card {
                    return ["status": "attention_required", "phase": "user_input_required",
                            "input_question": card.question, "input_options": card.options]
                }
            }
            if !isCurrent {
                guard status.hasResult || request.allowUnlabelledLookup != false else {
                    return ["status": "sidebar_waiting", "phase": "awaiting_sidebar_status"]
                }
                let focused = try focusMainWindow()
                try selectTaskForTracking(conversationID, in: focused, knownTarget: CFEqual(focused, main) ? task : nil)
                main = focused
            }
            if let recoveryMarker = request.recoveryMarker {
                if var result = try boundObservation(promptText: "", priorMatches: nil, marker: recoveryMarker, sidebarStatus: status),
                   isSelected(conversationID, in: main) {
                    if ["running", "attention_required", "completed", "task_failed"].contains(result["status"] as? String ?? "") {
                        result["turn_observed"] = true
                    }
                    return result
                }
                return ["status": "running", "phase": "recovery_waiting", "window_title": label(main)]
            }
            let result: [String: Any]?
            if let prompt = request.message,
               request.priorMatches != nil || request.previousPromptID != nil || request.previousPromptText != nil ||
                request.previousReplyHash != nil {
                result = try boundObservation(promptText: normalizedPrompt(prompt), priorMatches: request.priorMatches, sidebarStatus: status)
            } else if request.mode == "task" {
                result = try boundObservation(promptText: "", priorMatches: nil, marker: marker, sidebarStatus: status) ?? observation(marker: marker)
            } else {
                result = observation(marker: marker)
            }
            try yieldToSubmission()
            if var result, let latest = mainWindow(), CFEqual(main, latest), isSelected(conversationID, in: latest) {
                if ["running", "attention_required", "completed", "task_failed"].contains(result["status"] as? String ?? "") ||
                    result["phase"] as? String == "completed_reply_unavailable" {
                    result["turn_observed"] = true
                }
                return result
            }
            if status == .attention && request.verifyDelivery != true {
                return ["status": "attention_required", "phase": "sidebar_attention"]
            }
            return ["status": "conversation_not_found", "detail": "Gemini has not exposed the submitted turn in the bound conversation yet."]
        }
        if let observation = observation(marker: marker) { return observation }
        try yieldToSubmission()
        if try reopenConversation(marker: marker), let observation = observation(marker: marker) {
            return observation
        }
        try yieldToSubmission()
        return ["status": "conversation_not_found", "detail": "The task is not visible in Gemini. Open its original task conversation and query the same task ID."]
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
                         yieldCheck: (() -> Bool)? = nil, cancelCheck: (() -> Bool)? = nil) -> [String: Any] {
    let armedURL = callFolder.appendingPathComponent("armed")
    let submitting = request.action == "submit"
    do {
        if cancelCheck?() == true {
            throw BridgeError("submission_cancelled", "Gemini submission cancelled before sending.")
        }
        try checkSubmissionCancellation(in: callFolder)
        guard AXIsProcessTrusted() else {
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
            result["keyboard_events"] = CGPreflightPostEventAccess()
            result["allow"] = AutomaticConfirmation.status(in: supportURL)
        } else {
            let gemini = try Gemini(request, armedURL: armedURL, yieldCheck: yieldCheck, cancelCheck: cancelCheck)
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
                case "shared-folders": result = try gemini.listSharedFolders()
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
