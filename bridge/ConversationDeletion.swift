import AppKit
import ApplicationServices
import SQLite3

struct DeleteTarget {
    static let prefix = "sidebar.conversation."
    let id: String
    let preview: Bool

    init(_ request: Request) throws {
        let inputs = [request.conversationID, request.conversation_id].compactMap { $0 }
        guard request.action == "delete", inputs.count == 1, let raw = inputs.first,
              request.conversationTitle == nil, request.windowTitle == nil, request.marker == nil,
              request.followSidebar != true, request.continueMarker == nil, request.recoveryMarker == nil,
              request.allowUnlabelledLookup != true, request.captureConversation != true, request.message == nil,
              raw.range(of: #"\A(?:sidebar\.conversation\.)?c_[0-9a-f]{16}\z"#, options: .regularExpression) != nil else {
            throw BridgeError("invalid_request", "Delete requires one exact sidebar conversation ID and no alternative selector.")
        }
        id = raw.hasPrefix(Self.prefix) ? raw : Self.prefix + raw
        preview = request.dryRun == true
        guard preview != (request.confirmed == true) else {
            throw BridgeError("confirmation_required", "Specify either dryRun=true or confirmed=true for this conversation.")
        }
    }

    func verifiesRemoval(before: Set<String>, after: Set<String>) -> Bool {
        before.contains(id) && !after.isEmpty && before.subtracting(after) == [id]
    }

    static func scrollFraction(index: Int, rows: Int, visible: Int) -> Double? {
        guard visible > 0, rows > visible, index >= 0, index < rows else { return nil }
        let offset = Double(index) - Double(visible - 1) / 2
        return min(1, max(0, offset / Double(rows - visible)))
    }

    static func idle(_ description: String) -> Bool {
        let text = description.trimmingCharacters(in: .whitespacesAndNewlines)
        switch SidebarTaskStatus(description: text) {
        case .running, .attention: return false
        case .ready, .failed: return true
        case .unlabelled: return !text.isEmpty && !text.hasPrefix("“") && !text.hasPrefix("\"")
        }
    }

    static func matchesSheet(title: String, message: String, confirm: String, cancel: String) -> Bool {
        switch (title, message, confirm, cancel) {
        case ("要删除此对话吗？", "此操作将从应用活动记录中删除提示、回答和反馈，以及你创建的所有内容。", "删除", "取消"),
             ("Delete this chat?", "This will delete prompts, responses, and feedback from your App Activity, plus any content you created.", "Delete", "Cancel"):
            return true
        default: return false
        }
    }

    func checkTracking(in support: URL) throws {
        let busy = BridgeError("conversation_busy", "A pending or unverified task protects this conversation.")
        let short = String(id.dropFirst(Self.prefix.count))
        let keys = [id, short, String(short.dropFirst(2))]
        let pins = support.appendingPathComponent("conversation-pins")
        if FileManager.default.fileExists(atPath: pins.path) {
            let files = try FileManager.default.contentsOfDirectory(at: pins, includingPropertiesForKeys: nil)
            for file in files where file.pathExtension == "json" {
                let pin: [String: Any]
                if let parsed = (try? Data(contentsOf: file)).flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) {
                    pin = parsed
                } else {
                    Thread.sleep(forTimeInterval: 0.05)
                    guard let parsed = (try? Data(contentsOf: file)).flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) else {
                        throw BridgeError("conversation_busy", "A pending or unverified task protects this conversation (unreadable pin: \(file.lastPathComponent)).")
                    }
                    pin = parsed
                }
                guard let expires = pin["expires_at"] as? Double,
                      let conversation = pin["conversation_id"] as? String else {
                    throw BridgeError("conversation_busy", "A pending or unverified task protects this conversation (invalid pin: \(file.lastPathComponent)).")
                }
                if expires > Date().timeIntervalSince1970 && keys.contains(conversation) { throw busy }
            }
        }
        let path = support.appendingPathComponent("tasks.sqlite3").path
        guard FileManager.default.fileExists(atPath: path) else { return }
        var database: OpaquePointer?
        defer { sqlite3_close(database) }
        if sqlite3_open_v2(path, &database, SQLITE_OPEN_READWRITE, nil) == SQLITE_OK {
            sqlite3_busy_timeout(database, 200)
            sqlite3_exec(database, "PRAGMA query_only=ON;", nil, nil, nil)
        } else {
            sqlite3_close(database)
            database = nil
            guard sqlite3_open_v2(path, &database, SQLITE_OPEN_READONLY, nil) == SQLITE_OK else { throw busy }
            sqlite3_busy_timeout(database, 200)
        }
        let sql = """
            SELECT 1 FROM task WHERE json_extract(item,'$.conversation_id') IN (?,?,?)
              AND (active=1 OR COALESCE(json_extract(item,'$.status'),'') NOT IN
                   ('completed','task_failed','released','not_submitted')) LIMIT 1
            """
        var statement: OpaquePointer?
        defer { sqlite3_finalize(statement) }
        guard sqlite3_prepare_v2(database, sql, -1, &statement, nil) == SQLITE_OK else { throw busy }
        for (index, key) in keys.enumerated() {
            guard sqlite3_bind_text(statement, Int32(index + 1), key, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self)) == SQLITE_OK else { throw busy }
        }
        guard sqlite3_step(statement) == SQLITE_DONE else { throw busy }
    }
}

final class ConversationDeletion {
    private struct Inventory {
        var buttons: [String: AXUIElement] = [:]
        var menus: [AXUIElement] = []
        var selection: [AXUIElement] = []
        var targetRow: AXUIElement?
        var ids: Set<String> { Set(buttons.keys) }
    }

    private let target: DeleteTarget
    private let support: URL
    private let deadline: TimeInterval
    private let interrupted: () -> Bool
    private let root: AXUIElement
    private let window: AXUIElement
    private let outline: AXUIElement
    private let changed = BridgeError("delete_target_changed", "The exact Gemini sidebar row, window or selection changed.")
    private let unavailable = BridgeError("sidebar_unavailable", "Gemini did not expose a complete, unambiguous sidebar.")
    private let dialog = BridgeError("delete_dialog_mismatch", "Gemini did not expose the expected single-chat confirmation.")

    init(target: DeleteTarget, support: URL, deadline: TimeInterval, interrupted: @escaping () -> Bool) throws {
        self.target = target
        self.support = support
        let effectiveDeadline = min(deadline, Date().timeIntervalSince1970 + 15)
        self.deadline = effectiveDeadline
        self.interrupted = interrupted
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID)
        guard apps.count == 1, let app = apps.first else { throw unavailable }
        root = AXUIElementCreateApplication(app.processIdentifier)
        let rootTimeout = Float(usesNativeLauncher ? max(2.0, hostProfile.swiftBudgets.rootAXTimeoutS) : min(1.3, hostProfile.swiftBudgets.rootAXTimeoutS))
        AXUIElementSetMessagingTimeout(root, rootTimeout)
        guard let windows = attr(root, "AXWindows") as? [AXUIElement],
              let main = windows.first(where: { label($0, "AXSubrole") == "AXStandardWindow" }),
              let sidebar = findSidebar(in: main, depthLimit: 12, continuing: {
                  Date().timeIntervalSince1970 < effectiveDeadline && !interrupted()
              }), ["边栏", "Sidebar"].contains(label(sidebar, "AXDescription")) else { throw unavailable }
        window = main
        outline = sidebar
    }

    private func checkpoint() throws {
        guard Date().timeIntervalSince1970 < deadline, !interrupted() else {
            throw BridgeError("delete_interrupted", "The request expired, was cancelled, or another task needs Gemini.")
        }
    }

    private func children(_ element: AXUIElement) throws -> [AXUIElement] {
        guard let elements = attr(element, "AXChildren") as? [AXUIElement] else { throw unavailable }
        return elements
    }

    private func owns(_ parent: AXUIElement, _ item: AXUIElement) -> Bool {
        asAXElement(attr(item, "AXParent")).map { CFEqual(parent, $0) } == true
    }

    private func sheets() throws -> [AXUIElement] {
        guard let windows = attr(root, "AXWindows") as? [AXUIElement], windows.contains(window),
              windows.allSatisfy({ CFEqual($0, window) ||
                (label($0, "AXSubrole") == "AXUnknown" &&
                 (attr($0, "AXModal") as? Bool) == false &&
                 (attr($0, "AXChildren") as? [AXUIElement])?.isEmpty == true) }),
              attr(window, "AXMinimized") as? Bool == false, attr(window, "AXModal") as? Bool == false,
              asAXElement(attr(outline, "AXWindow")).map({ CFEqual($0, window) }) == true else { throw changed }
        let controls = try children(window)
        let roles = controls.map { label($0, "AXRole") }
        guard !controls.isEmpty, Set(roles).isDisjoint(with: ["", "AXMenu", "AXDialog", "AXPopover"]) else { throw dialog }
        return zip(controls, roles).compactMap { $0.1 == "AXSheet" ? $0.0 : nil }
    }

    private func inventoryOnce() throws -> Inventory {
        guard let rows = attr(outline, "AXRows") as? [AXUIElement], !rows.isEmpty,
              let selected = attr(outline, "AXSelectedRows") as? [AXUIElement], selected.count <= 1 else { throw unavailable }
        var snapshot = Inventory(selection: selected)
        for row in rows {
            try checkpoint()
            guard let cells = attr(row, "AXChildren") as? [AXUIElement], cells.count == 1,
                  let cell = cells.first, label(cell, "AXRole") == "AXCell" else { throw unavailable }
            for node in try children(cell) {
                guard let fields = batchAttrs(node, ["AXRole", "AXIdentifier", "AXDescription"]),
                      let role = fields[0] as? String else { throw unavailable }
                if role == "AXMenu" { snapshot.menus.append(node) }
                guard let id = fields[1] as? String, id.hasPrefix(DeleteTarget.prefix) else { continue }
                guard role == "AXButton", snapshot.buttons.updateValue(node, forKey: id) == nil else { throw changed }
                if id == target.id {
                    guard DeleteTarget.idle(fields[2] as? String ?? "") else {
                        throw BridgeError("conversation_busy", "The target is active or its status is unknown.")
                    }
                    snapshot.targetRow = row
                }
            }
        }
        guard !snapshot.buttons.isEmpty, let fresh = attr(outline, "AXRows") as? [AXUIElement],
              fresh == rows else { throw unavailable }
        try checkpoint()
        return snapshot
    }

    private func inventory() throws -> Inventory {
        for attempt in 0..<5 {
            try checkpoint()
            do {
                return try inventoryOnce()
            } catch let error as BridgeError where error.code == unavailable.code && attempt < 4 {
                Thread.sleep(forTimeInterval: 0.08)
            }
        }
        throw unavailable
    }

    private func checkIdle(_ button: AXUIElement, row: AXUIElement, selection: [AXUIElement]) throws {
        try checkpoint()
        try target.checkTracking(in: support)
        guard let current = attr(outline, "AXSelectedRows") as? [AXUIElement], current == selection else { throw changed }
        if selection.contains(row) || attr(button, "AXSelected") as? Bool == true || attr(row, "AXSelected") as? Bool == true {
            let items = nodes(window, skipRows: true, deadline: deadline, interrupted: interrupted)
            guard !items.isEmpty, !items.contains(where: {
                if label($0, "AXIdentifier") == "stop_button" { return true }
                guard label($0, "AXRole") == "AXTextArea" else { return false }
                guard let draft = attr($0, "AXValue") as? String else { return true }
                return !isBlankComposerText(draft)
            }) else { throw BridgeError("conversation_busy", "The target is running or has an unverified draft.") }
        }
        try checkpoint()
    }

    private func validate(_ button: AXUIElement, cell: AXUIElement, row: AXUIElement) throws {
        guard owns(cell, button), owns(row, cell), owns(outline, row),
              let selection = attr(outline, "AXSelectedRows") as? [AXUIElement], selection.count <= 1,
              asAXElement(attr(button, "AXWindow")).map({ CFEqual(window, $0) }) == true,
              attr(button, "AXEnabled") as? Bool == true, label(button, "AXRole") == "AXButton",
              label(button, "AXIdentifier") == target.id else { throw changed }
        guard DeleteTarget.idle(label(button, "AXDescription")) else {
            throw BridgeError("conversation_busy", "The target is active or its status is unknown.")
        }
        try checkpoint()
    }

    private func confirmation(_ sheet: AXUIElement) throws -> (confirm: AXUIElement, cancel: AXUIElement) {
        let items = try children(sheet)
        let texts = items.filter { label($0, "AXRole") == "AXStaticText" }.map { label($0, "AXValue") }
        guard items.count == 4, texts.count == 2, owns(window, sheet),
              let confirm = asAXElement(attr(sheet, "AXDefaultButton")),
              let cancel = asAXElement(attr(sheet, "AXCancelButton")),
              items.contains(confirm), items.contains(cancel),
              [confirm, cancel].allSatisfy({ owns(sheet, $0) && label($0, "AXRole") == "AXButton" && attr($0, "AXEnabled") as? Bool == true }),
              label(confirm, "AXIdentifier") == "action-button-1", label(cancel, "AXIdentifier") == "action-button-2",
              DeleteTarget.matchesSheet(title: texts[0], message: texts[1], confirm: label(confirm, "AXDescription"),
                                        cancel: label(cancel, "AXDescription")) else { throw dialog }
        return (confirm, cancel)
    }

    private func waitForOne(_ error: BridgeError, _ fetch: () throws -> [AXUIElement]) throws -> AXUIElement {
        let until = min(deadline, Date().timeIntervalSince1970 + 2)
        repeat {
            let found = try fetch()
            if found.count == 1 { return found[0] }
            if found.count > 1 { break }
            Thread.sleep(forTimeInterval: 0.05)
        } while Date().timeIntervalSince1970 < until
        throw error
    }

    func run() throws -> [String: Any] {
        guard try sheets().isEmpty else { throw dialog }
        let initial = try inventory()
        guard initial.menus.isEmpty else { throw dialog }
        guard let row = initial.targetRow, let button = initial.buttons[target.id] else {
            throw BridgeError("conversation_not_found", "That exact ID is absent from Gemini's loaded sidebar.")
        }
        guard let visible = attr(outline, "AXVisibleRows") as? [AXUIElement] else { throw unavailable }
        if visible.contains(row) { return try deleteVisible(initial) }
        try checkIdle(button, row: row, selection: initial.selection)
        guard let rows = attr(outline, "AXRows") as? [AXUIElement], let index = rows.firstIndex(of: row),
              let fraction = DeleteTarget.scrollFraction(index: index, rows: rows.count, visible: visible.count),
              let scroll = asAXElement(attr(outline, "AXParent")), label(scroll, "AXRole") == "AXScrollArea",
              let bar = asAXElement(attr(scroll, "AXVerticalScrollBar")),
              let start = attr(bar, "AXValue") as? Double, (0...1).contains(start),
              try sheets().isEmpty else { throw changed }
        try checkpoint()
        guard AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: fraction)) == .success else { throw unavailable }
        defer {
            if !interrupted(), (try? sheets())?.isEmpty == true,
               asAXElement(attr(scroll, "AXVerticalScrollBar")) == bar,
               let position = attr(bar, "AXValue") as? Double, abs(position - fraction) < 0.06 {
                _ = AXUIElementSetAttributeValue(bar, "AXValue" as CFString, NSNumber(value: start))
            }
        }
        Thread.sleep(forTimeInterval: 0.35)
        let refreshed = try inventory()
        guard refreshed.ids == initial.ids, refreshed.selection == initial.selection, refreshed.menus.isEmpty,
              let freshRow = refreshed.targetRow,
              (attr(outline, "AXVisibleRows") as? [AXUIElement])?.contains(freshRow) == true else { throw changed }
        return try deleteVisible(refreshed)
    }

    private func deleteVisible(_ initial: Inventory) throws -> [String: Any] {
        var names: CFArray?
        guard let button = initial.buttons[target.id], let row = initial.targetRow, let cell = asAXElement(attr(button, "AXParent")),
              label(row, "AXRole") == "AXRow", label(cell, "AXRole") == "AXCell",
              AXUIElementCopyActionNames(button, &names) == .success,
              (names as? [String])?.contains("AXShowMenu") == true else { throw changed }
        try checkIdle(button, row: row, selection: initial.selection)
        try validate(button, cell: cell, row: row)
        guard try sheets().isEmpty, try children(cell) == [button] else { throw changed }
        AXUIElementSetMessagingTimeout(button, usesNativeLauncher ? 1.2 : 0.4)
        try checkpoint()
        let shown = AXUIElementPerformAction(button, "AXShowMenu" as CFString)
        let menuError = BridgeError("delete_menu_mismatch", "The target cell did not expose exactly one Delete command.")
        let menu = try waitForOne(menuError) { try children(cell).filter { label($0, "AXRole") == "AXMenu" } }
        defer {
            if owns(cell, menu), (try? children(cell).contains(menu)) == true {
                _ = AXUIElementPerformAction(menu, "AXCancel" as CFString)
            }
        }
        let choices = try children(menu).filter { ["删除", "Delete"].contains(label($0)) }
        guard shown == .success || shown == .cannotComplete, owns(cell, menu),
              choices.count == 1, let choice = choices.first, owns(menu, choice),
              label(choice, "AXRole") == "AXMenuItem", label(choice, "AXIdentifier") == "performAction",
              attr(choice, "AXEnabled") as? Bool == true, try sheets().isEmpty else { throw menuError }
        try validate(button, cell: cell, row: row)
        guard AXUIElementPerformAction(choice, "AXPress" as CFString) == .success else { throw menuError }
        let sheet = try waitForOne(dialog, sheets)
        let actions = try confirmation(sheet)
        var pressed = false
        defer {
            if !pressed, (try? sheets()) == [sheet], let current = try? confirmation(sheet), CFEqual(current.cancel, actions.cancel) {
                _ = AXUIElementPerformAction(actions.cancel, "AXPress" as CFString)
            }
        }
        let current = try inventory()
        guard current.menus.isEmpty, current.ids == initial.ids, current.targetRow == row,
              current.buttons[target.id] == button else { throw changed }
        try checkIdle(button, row: row, selection: initial.selection)
        try validate(button, cell: cell, row: row)
        guard try sheets() == [sheet], Date().timeIntervalSince1970 + 2 < deadline else { throw dialog }
        let verified = try confirmation(sheet)
        guard CFEqual(verified.confirm, actions.confirm), CFEqual(verified.cancel, actions.cancel) else { throw dialog }
        try checkpoint()
        pressed = true
        let actionResult = AXUIElementPerformAction(target.preview ? verified.cancel : verified.confirm, "AXPress" as CFString)
        let until = min(deadline, Date().timeIntervalSince1970 + 5)
        var verifiedReads = 0
        repeat {
            Thread.sleep(forTimeInterval: 0.18)
            if let open = try? sheets(), open.isEmpty, let after = try? inventory(), after.menus.isEmpty,
               target.preview ? after.ids == initial.ids : target.verifiesRemoval(before: initial.ids, after: after.ids) {
                verifiedReads += 1
                if verifiedReads == 2 && actionResult == .success {
                    return ["status": target.preview ? "delete_preview" : "deleted", "conversation_id": target.id,
                            "sidebar_verified": true, "other_ids_preserved": true, "retry_safe": false]
                }
            } else {
                verifiedReads = 0
            }
        } while Date().timeIntervalSince1970 < until && !interrupted()
        return ["status": "delete_unconfirmed", "conversation_id": target.id, "may_have_deleted": !target.preview,
                "retry_safe": false, "detail": "Could not verify the sidebar change. Inspect Gemini before any further action."]
    }
}
