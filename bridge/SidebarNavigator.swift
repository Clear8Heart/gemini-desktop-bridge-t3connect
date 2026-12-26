import AppKit
import Carbon
import ApplicationServices
import CryptoKit

func matchesBoundWindowTitle(
    expectedID: String,
    requestConversationID: String?,
    requestConversationTitle: String?,
    requestWindowTitle: String?,
    actualWindowTitle: String
) -> Bool {
    guard canonicalConversationID(requestConversationID) == expectedID else { return false }
    let rawExpected = (requestConversationTitle ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
    let expected = !rawExpected.isEmpty
        ? normalizedSidebarTitle(rawExpected)
        : normalizedWindowTitle(requestWindowTitle ?? "")
    let actual = normalizedWindowTitle(actualWindowTitle)
    return !expected.isEmpty && !actual.isEmpty && actual == expected
}

enum DeepLinkTransport: Equatable {
    case workspaceWithAppleEventFallback
    case appleEventOnly
}

func preferredDeepLinkTransport(usesNativeLauncher: Bool, hasApplicationURL: Bool) -> DeepLinkTransport {
    if !usesNativeLauncher && hasApplicationURL {
        return .workspaceWithAppleEventFallback
    }
    return .appleEventOnly
}

func conversationDeepLinkHexID(from id: String) -> String? {
    var raw = id.trimmingCharacters(in: .whitespacesAndNewlines)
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

func conversationDeepLinkURL(for id: String) -> URL? {
    guard let hexID = conversationDeepLinkHexID(from: id) else { return nil }
    return URL(string: "googlegemini://conversation/\(hexID)")
}

private final class WorkspaceOpenBox: @unchecked Sendable {
    private let lock = NSLock()
    private var finished = false
    private var succeeded = false

    func complete(error: Error?) {
        lock.lock()
        succeeded = (error == nil)
        finished = true
        lock.unlock()
    }

    func state() -> (finished: Bool, succeeded: Bool) {
        lock.lock()
        defer { lock.unlock() }
        return (finished, succeeded)
    }
}

extension Gemini {
    func isSettingsWindow(_ window: AXUIElement) -> Bool {
        nodes(window, skipSidebar: false, skipRows: true, deadline: request.deadline, interrupted: shouldYield).contains {
            !shouldYield() && Date().timeIntervalSince1970 < request.deadline && label($0, "AXIdentifier") == "settings_search_field"
        }
    }

    func isSearchWindow(_ window: AXUIElement) -> Bool {
        nodes(window, skipSidebar: false, skipRows: true, deadline: request.deadline, interrupted: shouldYield).contains {
            !shouldYield() && Date().timeIntervalSince1970 < request.deadline && label($0, "AXIdentifier") == "gemini_search_view"
        }
    }

    func checkForSheet(in window: AXUIElement) throws {
        try yieldToSubmission()
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("window_unavailable", "Gemini did not expose its window controls.")
        }
        let fields = batchAttrs(window, ["AXSheets", "AXChildren"])
        let sheets = (fields?[0] as? [AXUIElement]) ?? (attr(window, "AXSheets") as? [AXUIElement]) ?? []
        let children = (fields?[1] as? [AXUIElement]) ?? (attr(window, "AXChildren") as? [AXUIElement]) ?? []
        guard !children.isEmpty || !sheets.isEmpty else {
            throw BridgeError("window_unavailable", "Gemini did not expose its window controls.")
        }
        var hasSheetOrDialog = !sheets.isEmpty
        if !hasSheetOrDialog {
            for child in children {
                let role = label(child, "AXRole")
                if role == "AXSheet" || role == "AXDialog" {
                    hasSheetOrDialog = true
                    break
                }
            }
        }
        if hasSheetOrDialog {
            if dismissNonDestructiveDialog(in: window) {
                return
            }
            throw BridgeError("gemini_dialog", "Gemini has an open dialog. Review it before continuing.")
        }
    }

    func focusMainWindow() throws -> AXUIElement {
        let initialFocused = window()
        if let focused = initialFocused { try checkForSheet(in: focused) }
        var candidate = mainWindow()
        var windowMutated = false
        if request.action == "submit" {
            if candidate == nil {
                guard openPanel() == nil else {
                    throw BridgeError("gemini_dialog", "Gemini has an open file picker. Finish or cancel it in Gemini.")
                }
                try openGemini(inBackground: false)
                windowMutated = true
            } else if let minimized = candidate, (attr(minimized, "AXMinimized") as? Bool) == true {
                try activateGemini()
                _ = AXUIElementSetAttributeValue(minimized, "AXMinimized" as CFString, kCFBooleanFalse)
                candidate = nil
                windowMutated = true
            }
        }
        let main = try candidate ?? waitFor(
            "window_unavailable", "Gemini's main window did not become accessible. Open Gemini and check that its main window is visible.",
            seconds: request.action == "submit" ? 45 : 4
        ) {
            guard let main = self.mainWindow(), (attr(main, "AXMinimized") as? Bool) != true else { return nil }
            return main
        }
        let focused: AXUIElement
        if !windowMutated, let initialFocused {
            focused = initialFocused
        } else {
            focused = try window() ?? waitFor(
                "window_unavailable", "Gemini's main window lost focus before submission.",
                seconds: request.action == "submit" ? 6 : 1
            ) { self.window() }
        }
        if CFEqual(focused, main) { return main }
        try requireForeground("将 Gemini 主窗口置顶")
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

    func isPrompt(_ item: AXUIElement, marker: String, role: String? = nil) -> Bool {
        guard ["AXHeading", "AXButton"].contains(role ?? label(item, "AXRole")),
              !shouldYield(), Date().timeIntervalSince1970 < request.deadline,
              let values = batchAttrs(item, ["AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue"]),
              !(values[0] as? String ?? "").hasPrefix("sidebar.") else { return false }
        return values.dropFirst().contains { ($0 as? String)?.hasPrefix(marker) == true }
    }

    func matchesBoundPrompt(_ item: AXUIElement, prompt: String) -> Bool {
        guard label(item, "AXRole") == "AXHeading",
              !label(item, "AXIdentifier").hasPrefix("sidebar.") else { return false }
        return labels(item).contains { matchesBoundPromptText($0, prompt: prompt) }
    }

    private static let taskPromptLeafRoles: Set<String> = [
        "AXStaticText", "AXButton", "AXImage", "AXScrollBar", "AXLink",
        "AXCheckBox", "AXTextField", "AXTextArea", "AXMenuButton"
    ]

    func taskPromptHeading(in element: AXUIElement, until deadline: TimeInterval, depth: Int = 0, preloadedChildren: [AXUIElement]? = nil) -> AXUIElement? {
        guard depth < 4, !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
        let children = preloadedChildren ?? (attr(element, "AXChildren") as? [AXUIElement] ?? [])
        let leafRoles = Self.taskPromptLeafRoles
        let canDescendAtDepth2 = depth == 2 && children.count <= 4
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
                if canDescendAtDepth2 {
                    if let vals = batchAttrs(child, ["AXRole", "AXIdentifier", "AXChildren"]) {
                        role = vals[0] as? String ?? ""
                        ident = vals[1] as? String ?? ""
                        grandChildren = vals[2] as? [AXUIElement] ?? []
                    } else {
                        role = label(child, "AXRole")
                        ident = role == "AXHeading" ? label(child, "AXIdentifier") : ""
                        grandChildren = nil
                    }
                } else if let vals = batchAttrs(child, ["AXRole", "AXIdentifier"]) {
                    role = vals[0] as? String ?? ""
                    ident = vals[1] as? String ?? ""
                    grandChildren = nil
                } else {
                    role = label(child, "AXRole")
                    ident = role == "AXHeading" ? label(child, "AXIdentifier") : ""
                    grandChildren = nil
                }
                if role == "AXHeading" {
                    if children.count == 1 || ident.hasPrefix("userMessage.") ||
                        isPrompt(child, marker: "[Gemini Bridge ") { return child }
                } else if canDescendAtDepth2 && !leafRoles.contains(role),
                          let heading = taskPromptHeading(in: child, until: deadline, depth: depth + 1, preloadedChildren: grandChildren) {
                    return heading
                }
            }
        }
        return nil
    }

    func hasMarker(_ marker: String, until: TimeInterval? = nil) -> Bool {
        let deadline = min(until ?? request.deadline, request.deadline)
        guard !shouldYield(), Date().timeIntervalSince1970 < deadline, let main = mainWindow() else { return false }
        let pairs = nodesWithRoles(main, deadline: deadline, interrupted: shouldYield)
        for (element, role) in pairs where role == "AXHeading" || role == "AXButton" {
            guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return false }
            if isPrompt(element, marker: marker, role: role) { return true }
        }
        return false
    }

    func recentPromptMatches(_ marker: String, in main: AXUIElement, until deadline: TimeInterval) -> Bool {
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

    func sidebarOutline(_ element: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        findSidebar(in: element, depthLimit: 12) {
            !self.shouldYield() && Date().timeIntervalSince1970 < (until ?? self.request.deadline)
        }
    }

    func sidebarConversationWithID(in row: AXUIElement, until: TimeInterval? = nil) -> (element: AXUIElement, id: String)? {
        guard !shouldYield(), Date().timeIntervalSince1970 < (until ?? request.deadline) else { return nil }
        let id: String
        let role: String
        let children: [AXUIElement]
        if let vals = batchAttrs(row, ["AXIdentifier", "AXRole", "AXChildren"]) {
            id = vals[0] as? String ?? ""
            if id.hasPrefix("sidebar.conversation.") { return (row, id) }
            role = vals[1] as? String ?? ""
            children = vals[2] as? [AXUIElement] ?? []
        } else {
            id = label(row, "AXIdentifier")
            if id.hasPrefix("sidebar.conversation.") { return (row, id) }
            role = label(row, "AXRole")
            children = attr(row, "AXChildren") as? [AXUIElement] ?? []
        }
        guard ["AXRow", "AXCell", "AXGroup", "AXUnknown"].contains(role) else { return nil }
        return firstResolved(children) {
            self.sidebarConversationWithID(in: $0, until: until)
        }
    }

    func sidebarConversation(in row: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        sidebarConversationWithID(in: row, until: until)?.element
    }

    func conversationButtons(_ window: AXUIElement) -> [AXUIElement] {
        guard let outline = sidebarOutline(window) else { return [] }
        let rows = attr(outline, "AXRows") as? [AXUIElement] ?? []
        if !rows.isEmpty { return rows.compactMap { sidebarConversation(in: $0) } }
        return nodes(outline, skipSidebar: false, deadline: request.deadline, interrupted: shouldYield).filter {
            label($0, "AXIdentifier").hasPrefix("sidebar.conversation.")
        }
    }

    func sidebarTask(_ id: String, in window: AXUIElement, until: TimeInterval? = nil, maxRows: Int? = nil) -> AXUIElement? {
        let deadline = until ?? request.deadline
        guard let outline = sidebarOutline(window, until: deadline) else { return nil }
        func find(_ rows: [AXUIElement]) -> AXUIElement? {
            firstResolved(rows) { row in
                guard let hit = self.sidebarConversationWithID(in: row, until: deadline),
                      hit.id == id else { return nil }
                return hit.element
            }
        }
        let visible = attr(outline, "AXVisibleRows") as? [AXUIElement] ?? []
        if let limit = maxRows {
            let source = !visible.isEmpty ? visible : (attr(outline, "AXRows") as? [AXUIElement] ?? [])
            var seenConversations = 0
            for row in source {
                guard !shouldYield(), Date().timeIntervalSince1970 < deadline else { return nil }
                guard let hit = self.sidebarConversationWithID(in: row, until: deadline) else { continue }
                if hit.id == id { return hit.element }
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

    func selectedSidebarRow(_ outline: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
        guard let rows = attr(outline, "AXSelectedRows") as? [AXUIElement], rows.count == 1 else { return nil }
        guard let selected = sidebarConversation(in: rows[0], until: until),
              (attr(selected, "AXSelected") as? Bool) != false else { return nil }
        return selected
    }

    func sidebarTitle(_ button: AXUIElement) -> String {
        let description = label(button, "AXDescription")
        return normalizedSidebarTitle(description.isEmpty ? label(button) : description)
    }

    func selectedConversation(_ window: AXUIElement, until: TimeInterval? = nil) -> AXUIElement? {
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

    func isSelected(_ id: String, in window: AXUIElement, target: AXUIElement? = nil,
                            until: TimeInterval? = nil, allowTitleFallback: Bool = false) -> Bool {
        guard !shouldYield(), Date().timeIntervalSince1970 < (until ?? request.deadline) else { return false }
        if let target {
            if !usesNativeLauncher, let vals = batchAttrs(target, ["AXIdentifier", "AXSelected"]) {
                guard (vals[0] as? String ?? "") == id else { return false }
                if (vals[1] as? Bool) == true { return true }
            } else if label(target, "AXIdentifier") != id {
                return false
            }
        }
        if let selected = selectedConversation(window, until: until) {
            return label(selected, "AXIdentifier") == id
        }
        guard allowTitleFallback, target == nil else { return false }
        return matchesBoundWindowTitle(
            expectedID: id,
            requestConversationID: request.conversationID,
            requestConversationTitle: request.conversationTitle,
            requestWindowTitle: request.windowTitle,
            actualWindowTitle: label(window)
        )
    }

    @discardableResult
    func scrollSidebarToTopIfScrolled(in main: AXUIElement) -> Bool {
        guard searchView() == nil, let outline = sidebarOutline(main),
              let scroll = asAXElement(attr(outline, "AXParent")), label(scroll, "AXRole") == "AXScrollArea",
              let bar = asAXElement(attr(scroll, "AXVerticalScrollBar")),
              let current = attr(bar, "AXValue") as? Double else { return false }
        let minValue = attr(bar, "AXMinValue") as? Double ?? 0.0
        guard current > minValue + 0.001 else { return false }
        guard AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: minValue)) == .success else {
            return false
        }
        sleepBriefly()
        return true
    }

    func firstNode(in root: AXUIElement, skipSidebar: Bool = true, skipRows: Bool = false,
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

    func searchView(excluding main: AXUIElement? = nil) -> AXUIElement? {
        guard let windows = attr(root, "AXWindows") as? [AXUIElement], !windows.isEmpty else {
            return nil
        }
        for window in windows {
            if let main, CFEqual(window, main) { continue }
            if !label(window, "AXTitle").isEmpty { continue }
            if let sv = firstNode(in: window, skipSidebar: true, maxDepth: 8, deadline: request.deadline, {
                label($0, "AXIdentifier") == "gemini_search_view"
            }) {
                return sv
            }
        }
        return nil
    }

    func dismissBridgeSearch(previous: [AXUIElement], ownedText: String, openedAt: TimeInterval) {
        let end = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 6.0 : 2.5)
        let maxStepTimeout = hostProfile.swiftBudgets.sidebarMaxStepTimeoutS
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

    func selectFromSearch(_ id: String, in main: AXUIElement) throws -> Bool {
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

    func openSearchCandidate(rowID: String, title: String, in main: AXUIElement,
                                     excluding tried: Set<String>) throws -> String? {
        guard searchView() == nil else { return nil }
        let control = firstNode(in: main, skipSidebar: false, skipRows: true, maxDepth: 12, deadline: request.deadline, {
            label($0, "AXIdentifier") == "sidebar_header_search"
        }) ??
            (mayUseForeground ? asAXElement(attr(root, "AXMenuBar")) : nil).flatMap { bar in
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
            var openedAt = ProcessInfo.processInfo.systemUptime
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
                guard !title.isEmpty, cachedCGPreflightPostEventAccess() else { return nil }
                try activateGemini()
                guard isFocused(field), label(field, "AXValue").isEmpty else { return nil }
                ownedText = title
                try paste(title)
                openedAt = ProcessInfo.processInfo.systemUptime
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

    func revealSidebarTask(_ id: String, in main: AXUIElement) throws -> AXUIElement? {
        guard searchView() == nil, let outline = sidebarOutline(main),
              let scroll = asAXElement(attr(outline, "AXParent")), label(scroll, "AXRole") == "AXScrollArea",
              let bar = asAXElement(attr(scroll, "AXVerticalScrollBar")) else { return nil }
        let until = min(request.deadline, Date().timeIntervalSince1970 + 4)
        let original = attr(bar, "AXValue") as? Double
        let minValue = attr(bar, "AXMinValue") as? Double ?? 0.0
        var found: AXUIElement?
        defer {
            if found == nil, let original, !shouldYield() {
                _ = AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: original))
            }
        }
        if let original, original > minValue + 0.001 {
            try yieldToSubmission()
            if AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: minValue)) == .success {
                sleepBriefly()
                found = sidebarTask(id, in: main, until: until)
                if let found { return found }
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

    func conversationHexID(from id: String) -> String? {
        conversationDeepLinkHexID(from: id)
    }

    private func openURLSilentlyViaWorkspace(_ url: URL, applicationURL: URL) -> Bool {
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = false
        cfg.hides = false
        cfg.addsToRecentItems = false
        let box = WorkspaceOpenBox()
        NSWorkspace.shared.open([url], withApplicationAt: applicationURL, configuration: cfg) { _, error in
            box.complete(error: error)
        }
        let deadline = min(request.deadline, Date().timeIntervalSince1970 + 2.0)
        while Date().timeIntervalSince1970 < deadline {
            if shouldYield() { return false }
            let status = box.state()
            if status.finished { return status.succeeded }
            sleepBriefly()
        }
        return false
    }

    private func sendDeepLinkAppleEventIfPermitted(_ url: URL) -> Bool {
        let target = NSAppleEventDescriptor(processIdentifier: app.processIdentifier)
        let permission = AEDeterminePermissionToAutomateTarget(
            target.aeDesc,
            AEEventClass(kInternetEventClass),
            AEEventID(kAEGetURL),
            false
        )
        guard permission == noErr else { return false }
        let event = NSAppleEventDescriptor(
            eventClass: AEEventClass(kInternetEventClass),
            eventID: AEEventID(kAEGetURL),
            targetDescriptor: target,
            returnID: AEReturnID(kAutoGenerateReturnID),
            transactionID: AETransactionID(kAnyTransactionID)
        )
        event.setParam(NSAppleEventDescriptor(string: url.absoluteString), forKeyword: AEKeyword(keyDirectObject))
        let status = AESendMessage(event.aeDesc, nil, AESendMode(kAENoReply), kAEDefaultTimeout)
        return status == noErr
    }

    func openConversationDeepLink(_ id: String, in window: AXUIElement, seconds: TimeInterval) -> Bool {
        guard let url = conversationDeepLinkURL(for: id) else { return false }
        let appURL = app.bundleURL ?? NSWorkspace.shared.urlForApplication(withBundleIdentifier: geminiID)
        let sent: Bool
        switch preferredDeepLinkTransport(usesNativeLauncher: usesNativeLauncher, hasApplicationURL: appURL != nil) {
        case .workspaceWithAppleEventFallback:
            if let appURL, openURLSilentlyViaWorkspace(url, applicationURL: appURL) {
                sent = true
            } else {
                sent = sendDeepLinkAppleEventIfPermitted(url)
            }
        case .appleEventOnly:
            sent = sendDeepLinkAppleEventIfPermitted(url)
        }
        guard sent else { return false }
        let matched: Bool = (try? waitFor("conversation_not_selected", "Gemini did not open the deep-linked conversation.", seconds: min(seconds, 2.5)) { () -> Bool? in
            guard let current = self.mainWindow(), CFEqual(current, window) else { return nil }
            if self.isSelected(id, in: current, allowTitleFallback: true) { return true }
            return nil
        }) ?? false
        return matched
    }

    func dismissOpenSearchIfNeeded(excluding main: AXUIElement? = nil) {
        guard let search = searchView(excluding: main) else { return }
        if let closeBtn = firstNode(in: search, skipSidebar: false, maxDepth: 8, deadline: min(request.deadline, Date().timeIntervalSince1970 + 1.0), {
            label($0, "AXIdentifier") == "gemini_search_close_button" && label($0, "AXRole") == "AXButton"
        }) {
            _ = AXUIElementPerformAction(closeBtn, "AXPress" as CFString)
            sleepBriefly()
        }
        if searchView(excluding: main) != nil, cachedCGPreflightPostEventAccess() {
            try? activateGemini()
            try? key(53)
            sleepBriefly()
        }
    }

    func selectConversation(_ id: String, in window: AXUIElement? = nil, knownTarget: AXUIElement? = nil,
                            skipInitialSelectionCheck: Bool = false) throws {
        let main = try window ?? focusMainWindow()
        if !skipInitialSelectionCheck && isSelected(id, in: main) { return }
        let code = "conversation_not_selected"
        func switchToTarget(in window: AXUIElement, seconds: TimeInterval) throws {
            try yieldToSubmission()
            // Step 1: Close any stale search bar so sidebar inspection and search are unblocked.
            dismissOpenSearchIfNeeded(excluding: window)
            // Step 2: Fast check of currently visible sidebar rows without scrolling or full outline walk.
            var target = knownTarget.flatMap { CFEqual(window, main) && label($0, "AXIdentifier") == id ? $0 : nil }
                ?? sidebarTask(id, in: window, maxRows: 24)
            // Step 3: If not in the visible rows, jump directly in-app via deep link before touching the sidebar scrollbar.
            if target == nil {
                if openConversationDeepLink(id, in: window, seconds: seconds) { return }
                let hasSidebar = sidebarOutline(window) != nil
                if hasSidebar {
                    if scrollSidebarToTopIfScrolled(in: window) {
                        if isSelected(id, in: window) { return }
                        target = sidebarTask(id, in: window, maxRows: 24)
                    }
                    if target == nil {
                        target = sidebarTask(id, in: window)
                    }
                    if target == nil {
                        target = try revealSidebarTask(id, in: window)
                    }
                }
                // Step 4: Exact title search + conversationID verification.
                if target == nil {
                    if try selectFromSearch(id, in: window) { return }
                }
            }
            guard let target else {
                try yieldToSubmission()
                if sidebarOutline(window) != nil {
                    throw BridgeError("conversation_deleted_or_missing", "The bound conversation is no longer present in Gemini sidebar or search.")
                }
                throw BridgeError("conversation_not_found", "Gemini did not expose the bound task in the sidebar or search. Open the original task in Gemini Desktop.")
            }
            try yieldToSubmission()
            let targetFields = batchAttrs(target, ["AXIdentifier", "AXDescription", "AXTitle"])
            let targetID = targetFields.map { $0[0] as? String ?? "" } ?? label(target, "AXIdentifier")
            guard targetID == id else {
                throw BridgeError(code, "The target sidebar row changed before selection.")
            }
            let targetDesc = targetFields.map { $0[1] as? String ?? "" } ?? label(target, "AXDescription")
            let targetTitle = targetFields.map { $0[2] as? String ?? "" } ?? label(target, "AXTitle")
            let expectedTitle = normalizedSidebarTitle(targetDesc.isEmpty ? targetTitle : targetDesc)
            try press(target, verifyEffect: true)
            _ = try waitFor(code, "Gemini did not confirm the bound conversation was selected.", seconds: seconds) {
                if !expectedTitle.isEmpty, normalizedWindowTitle(label(window)) == expectedTitle {
                    return true
                }
                return self.isSelected(id, in: window, target: target) ? true : nil
            } as Bool
        }
        do {
            let selectionWait: TimeInterval = request.action == "submit" ? 5
                : ((request.action == "query" || request.allowUnlabelledLookup == true) ? 8 : 6)
            try switchToTarget(in: main, seconds: selectionWait)
        } catch let error as BridgeError where (request.action == "submit" || request.action == "snapshot" || request.allowUnlabelledLookup == true)
            && (error.code == code || error.code == "ax_control_unavailable") {
            if mayUseForeground { try activateGemini() }
            let current = try focusMainWindow()
            if !isSelected(id, in: current) {
                try switchToTarget(in: current, seconds: 8)
            }
        }
    }

    func checkSwitchControls(in main: AXUIElement) throws {
        try yieldToSubmission()
        let fields = batchAttrs(main, ["AXSheets", "AXChildren"])
        let sheets = (fields?[0] as? [AXUIElement]) ?? (attr(main, "AXSheets") as? [AXUIElement]) ?? []
        let children = (fields?[1] as? [AXUIElement]) ?? (attr(main, "AXChildren") as? [AXUIElement]) ?? []
        if !sheets.isEmpty {
            throw BridgeError("gemini_dialog", "Review Gemini's open dialog before switching tasks.")
        }
        let blockingRoles: Set<String> = ["AXSheet", "AXDialog", "AXPopover", "AXMenu"]
        if !app.isActive {
            for child in children {
                if blockingRoles.contains(label(child, "AXRole")) {
                    throw BridgeError("gemini_dialog", "Review Gemini's open dialog before switching tasks.")
                }
            }
            return
        }
        guard !children.isEmpty else {
            throw BridgeError("window_unavailable", "Gemini's controls are unavailable.")
        }
        let skipRoles: Set<String> = [
            "AXOutline", "AXRow", "AXColumn", "AXTable", "AXList", "AXScrollArea",
            "AXWebArea", "AXMenuBar", "AXScrollBar", "AXStaticText", "AXImage",
            "AXTextArea", "AXTextField", "AXHeading", "AXLink", "AXCheckBox",
            "AXRadioButton", "AXProgressIndicator", "AXSplitter",
        ]
        var stack: [(AXUIElement, Int)] = children.map { ($0, 1) }
        while let (item, depth) = stack.popLast() {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < request.deadline else {
                throw BridgeError("ui_deadline", "Gemini's draft check timed out.")
            }
            let role: String
            let grandChildren: [AXUIElement]
            if depth < 4, let vals = batchAttrs(item, ["AXRole", "AXChildren"]) {
                role = vals[0] as? String ?? ""
                grandChildren = vals[1] as? [AXUIElement] ?? []
            } else {
                role = label(item, "AXRole")
                grandChildren = []
            }
            if blockingRoles.contains(role) {
                throw BridgeError("gemini_dialog", "Review Gemini's open dialog before switching tasks.")
            }
            if depth < 4 && !skipRoles.contains(role) && !grandChildren.isEmpty {
                for child in grandChildren {
                    stack.append((child, depth + 1))
                }
            }
        }
    }

    func selectTaskForTracking(_ id: String, in main: AXUIElement, knownTarget: AXUIElement? = nil) throws {
        try yieldToSubmission()
        if isSelected(id, in: main) { return }
        try checkSwitchControls(in: main)
        try selectConversation(id, in: main, knownTarget: knownTarget, skipInitialSelectionCheck: true)
    }

    func verifiedTask(_ visible: [AXUIElement]) -> Bool {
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
        guard let original = selectedConversation(main),
              button(visible, ["stop_button"]) == nil else {
            throw BridgeError("composer_busy", "Open an idle Gemini conversation before scanning the sidebar.")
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
        guard isSelected(id, in: main, allowTitleFallback: true) else {
            throw BridgeError("conversation_not_selected", "Gemini did not confirm the requested task.")
        }
        return ["status": "ready", "conversation_id": id]
    }

    /// Bound snapshots taken while a conversation is still generating only need a recent tail
    /// window to check progress and overlap with stored history. Under maclator, routine bound
    /// snapshots (without explicit deep-read `allowScrollReveal`) also cap at the last 24 rows so
    /// 80+ turn transcripts do not blow past AX deadlines; deep gap reads pass `allowScrollReveal`.
    static func snapshotRowLimit(
        explicitLimit: Int?,
        running: Bool,
        isBound: Bool,
        usesNativeLauncher: Bool = false,
        allowScrollReveal: Bool = false
    ) -> Int? {
        if let explicitLimit { return explicitLimit }
        if running && isBound { return 12 }
        if usesNativeLauncher && isBound && !allowScrollReveal { return 24 }
        return nil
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
        guard let main = mainWindow() else {
            throw BridgeError("conversation_not_selected", "Open the Gemini task and leave its sidebar visible.")
        }
        let selected = selectedConversation(main)
        let id: String
        let sidebarStatus: SidebarTaskStatus
        if let selected {
            id = label(selected, "AXIdentifier")
            if let expected = request.nativeConversationID, expected != id {
                return ["status": "not_selected", "detail": "Gemini switched away from the bound task before it could be read."]
            }
            sidebarStatus = SidebarTaskStatus(description: label(selected, "AXDescription"))
        } else if let expected = request.nativeConversationID {
            guard matchesBoundWindowTitle(
                expectedID: expected,
                requestConversationID: request.conversationID,
                requestConversationTitle: request.conversationTitle,
                requestWindowTitle: request.windowTitle,
                actualWindowTitle: label(main)
            ) else {
                throw BridgeError("conversation_not_selected", "Open the Gemini task and leave its sidebar visible.")
            }
            id = expected
            sidebarStatus = SidebarTaskStatus(description: "")
        } else {
            throw BridgeError("conversation_not_selected", "Open the Gemini task and leave its sidebar visible.")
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
        let windowTitle = label(main).replacingOccurrences(of: "^Gemini - ", with: "", options: .regularExpression)
        var waitingForInput = false
        var lastRowFailure: [String: Any]? = nil
        var messages: [[String: String]] = []
        var latestCopy: AXUIElement?
        var latestNeedsCopy = false
        var gaps = 0
        let rows = visiblePairs.filter { $0.1 == "AXRow" }
        let effectiveLimit = Self.snapshotRowLimit(
            explicitLimit: request.limit,
            running: running,
            isBound: request.conversationID != nil,
            usesNativeLauncher: usesNativeLauncher,
            allowScrollReveal: request.allowScrollReveal == true
        )
        let count = effectiveLimit.map { min(rows.count, max(1, $0)) } ?? rows.count
        for (row, _) in rows.suffix(count) {
            try yieldToSubmission()
            guard Date().timeIntervalSince1970 < request.deadline else {
                throw BridgeError("history_read_timeout", "Gemini took too long to expose this task's messages.")
            }
            let content = nodes(row, deadline: request.deadline, interrupted: shouldYield)
            try yieldToSubmission()
            if let copy = content.last(where: { isResponseCopyButton($0) }) {
                if let reply = readableReply(content, copy: copy) {
                    let cleanText = MarkdownReply.cleanAX(reply.text).trimmingCharacters(in: .whitespacesAndNewlines)
                    if isGeminiFailurePlaceholder(cleanText) {
                        lastRowFailure = turnFailure(in: content, replyText: cleanText, title: windowTitle)
                            ?? ["status": "task_failed", "code": "gemini_turn_error", "detail": cleanText]
                        latestCopy = nil
                        latestNeedsCopy = false
                        continue
                    }
                    if !cleanText.isEmpty || !reply.mediaURLs.isEmpty {
                        var message = ["role": "assistant", "text": cleanText]
                        if !reply.markdown.isEmpty, reply.markdown != cleanText { message["markdown"] = reply.markdown }
                        messages.append(message)
                        latestCopy = copy
                        latestNeedsCopy = reply.needsCopy
                        lastRowFailure = nil
                    } else {
                        latestCopy = nil
                        latestNeedsCopy = false
                        gaps += 1
                    }
                } else {
                    latestCopy = nil
                    latestNeedsCopy = false
                    gaps += 1
                }
            } else if isRowWaitingForInput(in: content) {
                waitingForInput = true
                lastRowFailure = nil
                latestCopy = nil
                latestNeedsCopy = false
                continue
            } else if let heading = taskPromptHeading(in: row, until: request.deadline),
               let rawText = labels(heading).first(where: { !$0.isEmpty }) {
                let text = MarkdownReply.cleanAX(rawText).trimmingCharacters(in: .whitespacesAndNewlines)
                if !text.isEmpty {
                    messages.append(["role": "user", "text": text])
                }
                lastRowFailure = turnFailure(in: content, replyText: nil, title: windowTitle)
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
                lastRowFailure = nil
                latestCopy = nil
                latestNeedsCopy = false
            } else if let failure = turnFailure(in: content, replyText: nil, title: windowTitle) {
                lastRowFailure = failure
                latestCopy = nil
                latestNeedsCopy = false
            }
        }
        guard Date().timeIntervalSince1970 < request.deadline else {
            throw BridgeError("history_read_timeout", "Gemini took too long to expose this task's messages.")
        }
        guard isSelected(id, in: main, allowTitleFallback: true) else {
            return ["status": "not_selected", "detail": "Gemini switched away from the bound task while it was being read."]
        }
        let status: String
        var extra: [String: Any] = [:]
        if running {
            status = "running"
        } else if waitingForInput {
            status = "attention_required"
            extra["phase"] = "user_input_required"
            extra["detail"] = "Gemini Desktop is waiting for user input on a task card."
        } else if let failure = lastRowFailure {
            status = "task_failed"
            if let phase = failure["phase"] { extra["phase"] = phase }
            if let code = failure["code"] { extra["code"] = code }
            if let detail = failure["detail"] { extra["detail"] = detail }
        } else if sidebarStatus == .failed {
            status = "task_failed"
            extra["code"] = "gemini_turn_error"
            extra["detail"] = "Gemini Desktop marked this conversation as failed."
        } else if sidebarStatus == .attention {
            status = "attention_required"
            extra["detail"] = "Gemini Desktop requires attention for this conversation."
        } else {
            status = "ready"
        }
        if status == "ready", latestNeedsCopy, let latestCopy, let last = messages.indices.last,
           let text = messages[last]["text"], text != request.cachedReplyText,
           let markdown = copiedReply(latestCopy, matching: text)?.markdown {
            messages[last]["markdown"] = markdown
            messages[last]["markdown_source"] = "copy"
        }
        var result: [String: Any] = [
            "status": status, "conversation_id": id, "truncated": count < rows.count,
            "title": windowTitle, "messages": messages, "unreadable_rows": gaps,
        ]
        for (k, v) in extra { result[k] = v }
        return result
    }

}
