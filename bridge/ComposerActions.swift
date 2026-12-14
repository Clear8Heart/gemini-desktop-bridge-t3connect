import AppKit
import Carbon
import ApplicationServices
import CryptoKit

extension Gemini {
    func checkForSheet(_ items: [AXUIElement]) throws {
        if items.contains(where: { label($0, "AXRole") == "AXSheet" }) {
            throw BridgeError("gemini_dialog", "Gemini has an open dialog. Review it in Gemini, then query the same task.")
        }
    }

    func composer(_ items: [AXUIElement]) -> AXUIElement? {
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

    func displayNames(for path: String) -> [String] {
        let raw = URL(fileURLWithPath: path).lastPathComponent
        let display = FileManager.default.displayName(atPath: path)
        return raw == display ? [raw] : [raw, display]
    }

    func currentFolderIsNamed(_ names: [String], _ items: [AXUIElement]) -> Bool {
        button(items, names) != nil && button(items, ["移除", "Remove"]) != nil
    }

    func removeFolderSelection(_ items: [AXUIElement]) -> AXUIElement? {
        items.first {
            label($0, "AXRole") == "AXButton" &&
            ["移除此选择", "Remove this selection"].contains(label($0, "AXHelp"))
        }
    }

    func folderButton(_ items: [AXUIElement]) -> AXUIElement? {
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

    func sharedFolderMenu(in main: AXUIElement, preloadedControls: [(AXUIElement, String)]? = nil) -> AXUIElement? {
        let controls = preloadedControls ?? pickerControls(in: main)
        return controls.first { element, role in
            role == "AXMenu" && nodes(element).contains {
                label($0, "AXIdentifier") == "performAction" &&
                !Set(labels($0)).isDisjoint(with: ["添加新文件夹…", "Add new folder…", "Add New Folder…", "Add new folder..."])
            }
        }?.0
    }

    func recoverSubmissionMenu<T>(_ codes: Set<String>, canRetry: () -> Bool = { true },
                                          restore: () throws -> Void, _ action: () throws -> T) throws -> T {
        do {
            return try action()
        } catch let error as BridgeError where codes.contains(error.code) && canRetry() {
            try checkCancellation()
            try restore()
            return try action()
        }
    }

    @discardableResult
    func closeSharedFolderMenu(in main: AXUIElement, preloadedControls: [(AXUIElement, String)]? = nil) throws -> Bool {
        guard let menu = sharedFolderMenu(in: main, preloadedControls: preloadedControls) else { return false }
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
            guard let remaining = sharedFolderMenu(in: main) else { return true }
            guard CFEqual(remaining, menu), window().map({ CFEqual($0, main) }) == true,
                  openPanel() == nil else { throw error }
            try checkForSheet(pickerElements(in: main))
            try key(53)
            _ = try waitFor(code, detail, seconds: 2, closed)
        }
        return true
    }

    func openSharedFolderMenu(in main: AXUIElement) throws -> AXUIElement {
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

    func sharedFolders(in menu: AXUIElement) -> [(element: AXUIElement, path: String, name: String)] {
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

    func currentSharedFolderChip(in main: AXUIElement) -> String? {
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

    func selectSharedFolder(_ path: String, in main: AXUIElement,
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

    func selectFolder(_ path: String) throws {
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

    func cancelOpenPanel(_ panel: AXUIElement) {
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

    func openPanel() -> AXUIElement? {
        (attr(root, "AXWindows") as? [AXUIElement])?.first {
            label($0, "AXIdentifier") == "open-panel"
        }
    }

    func panelFolder(_ panel: AXUIElement) -> URL? {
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

    func describeElement(_ element: AXUIElement) -> String {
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

    func appendTree(_ element: AXUIElement, depth: Int, into lines: inout [String]) {
        guard depth < 26 else { return }
        lines.append(String(repeating: "  ", count: depth) + describeElement(element))
        for child in attr(element, "AXChildren") as? [AXUIElement] ?? [] {
            appendTree(child, depth: depth + 1, into: &lines)
        }
    }

    func removePickerCopies() {
        for copy in pickerCopies {
            try? FileManager.default.removeItem(at: copy)
        }
        pickerCopies.removeAll()
    }

    func writePickerDump(_ reason: String) {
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

    func openAttachmentMenu() throws -> (menu: AXUIElement, file: AXUIElement) {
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

    func selectFile(_ path: String, checkTarget: () throws -> Void,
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


    func reopenConversation(marker: String) throws -> Bool {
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

    func prepareContinuation(_ parentMarker: String) throws {
        _ = try focusMainWindow()
        guard try hasMarker(parentMarker) || reopenConversation(marker: parentMarker) else {
            throw BridgeError("conversation_not_found", "The previous conversation is not visible in Gemini. Open it in Gemini and retry with a new task ID.")
        }
        _ = try waitFor("composer_missing", "Gemini did not expose the follow-up composer.", seconds: 4) {
            self.composer(self.items())
        }
    }

    func prepareComposer() throws {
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

    struct ModelOption {
        let element: AXUIElement
        let name: String
        let available: Bool
        let selected: Bool
    }

    private static let pickerLeafRoles: Set<String> = [
        "AXScrollBar", "AXImage", "AXSplitter", "AXStaticText"
    ]

    func pickerControls(in rootElement: AXUIElement, deadline: TimeInterval? = nil) -> [(AXUIElement, String)] {
        let limit = deadline ?? request.deadline
        var result: [(AXUIElement, String)] = []
        var stack: [(AXUIElement, Int)] = [(rootElement, 0)]
        let leafRoles = Self.pickerLeafRoles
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
            if depth + 1 < 12 && !leafRoles.contains(role) {
                for child in children.reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
        return result
    }

    func pickerElements(in rootElement: AXUIElement, deadline: TimeInterval? = nil) -> [AXUIElement] {
        pickerControls(in: rootElement, deadline: deadline).map { $0.0 }
    }

    var pickerElements: [AXUIElement] {
        mainWindow().map { pickerElements(in: $0) } ?? []
    }

    var popovers: [AXUIElement] {
        pickerElements.filter { label($0, "AXRole") == "AXPopover" }
    }

    func openPopover(_ control: () throws -> AXUIElement, code: String, detail: String) throws -> AXUIElement {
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

    func modelMenu() throws -> (AXUIElement, [ModelOption]) {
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

    var modelSelector: AXUIElement? {
        pickerElements.first { label($0, "AXIdentifier") == "tab_stop_model_selector" }
            ?? button(items(skipRows: true), ["tab_stop_model_selector"])
    }

    func closePopover(_ popover: AXUIElement) throws {
        guard popovers.contains(where: { CFEqual($0, popover) }) else { return }
        if AXUIElementPerformAction(popover, "AXCancel" as CFString) != .success {
            try activateGemini()
            if popovers.contains(where: { CFEqual($0, popover) }) {
                try key(53)
            }
        }
        try waitForPopoverToClose(popover)
    }

    func waitForPopoverToClose(_ popover: AXUIElement) throws {
        _ = try waitFor("picker_still_open", "Gemini did not close its picker.", seconds: 2) {
            self.popovers.contains { CFEqual($0, popover) } ? nil : true
        } as Bool
        sleepBriefly()
    }

    func readModels() throws -> [ModelOption] {
        let (popover, options) = try modelMenu()
        try closePopover(popover)
        return options
    }

    func effortControl(in popover: AXUIElement) -> AXUIElement? {
        button(nodes(popover), ["思考等级", "思考级别", "Thinking level"])
    }

    func effortValue(_ text: String) -> String {
        let level = text.split(whereSeparator: { "、,，:：".contains($0) }).first.map(String.init) ?? text
        switch level.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "最小", "minimal": return "minimal"
        case "低", "low": return "low"
        case "中", "medium": return "medium"
        case "高", "high": return "high"
        default: return level
        }
    }

    func effortOptions(in menu: AXUIElement, requested: String? = nil) throws -> [[String: Any]] {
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

    func readModelAndEffort() throws -> (model: String, effort: String?) {
        let (menu, options) = try modelMenu()
        defer { try? closePopover(menu) }
        let model = try selectedModel(in: options)
        let value = effortControl(in: menu).map { effortValue(label($0, "AXValue")) }
        try closePopover(menu)
        return (model, value)
    }

    func selectedModel(in options: [ModelOption]) throws -> String {
        guard let model = options.first(where: { $0.selected && $0.available }) else {
            throw BridgeError("model_unavailable", "Gemini's current model is unavailable. Select an available model in Gemini and retry.")
        }
        return model.name
    }

    func chooseModel(_ name: String) throws -> String {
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
        if button(visible, ["stop_button"]) != nil || composer(visible).map({ readComposerDraftState($0, retries: 0).isDraft }) == true {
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
        var focusedMain: AXUIElement?
        if let conversationID = request.nativeConversationID {
            var targetWindow = try focusMainWindow()
            try selectTaskForTracking(conversationID, in: targetWindow)
            if request.restartNativeRecovery == true, request.recoveryAfter != nil {
                try verifyNativeRecovery()
                try restartGeminiForRecovery(in: focusMainWindow(), conversationID: conversationID)
                targetWindow = try focusMainWindow()
                try selectTaskForTracking(conversationID, in: targetWindow)
                recordSubmissionStage("recovery_restart")
            }
            focusedMain = targetWindow
        } else if let continueMarker = request.continueMarker {
            try prepareContinuation(continueMarker)
        } else {
            try prepareComposer()
        }
        recordSubmissionStage("window_and_selection")
        let main = try focusedMain ?? focusMainWindow()
        var beforeControls = pickerControls(in: main)
        if try closeSharedFolderMenu(in: main, preloadedControls: beforeControls) {
            beforeControls = pickerControls(in: main)
        }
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
        func hasStopButton(in controls: [(AXUIElement, String)]) -> Bool {
            let candidates = controls.compactMap { ($0.1 == "AXButton" || $0.1.isEmpty) ? $0.0 : nil }
            return button(candidates, ["stop_button"]) != nil
        }
        if hasStopButton(in: beforeControls) {
            // A long Gemini turn can still be streaming while the bridge has no task to
            // track. Wait for it to finish instead of failing the new message outright.
            let idleSeconds = min(600, max(0, request.deadline - Date().timeIntervalSince1970 - 5))
            _ = try? waitFor("composer_busy", "Gemini is still running in the target conversation.",
                             seconds: idleSeconds) {
                let latest = self.pickerControls(in: main)
                if !hasStopButton(in: latest) {
                    beforeControls = latest
                    return true
                }
                return nil
            }
            guard !hasStopButton(in: beforeControls) else {
                throw BridgeError("composer_busy", "Gemini is still running in the target conversation.")
            }
        }
        if beforeControls.contains(where: { $0.1 == "AXSheet" }) {
            throw BridgeError("gemini_dialog", "Gemini has an open dialog. Review it in Gemini, then query the same task.")
        }
        let beforeTextAreas = beforeControls.compactMap { $0.1 == "AXTextArea" ? $0.0 : nil }
        let originalInput: AXUIElement
        if conversationMatches(), let immediateInput = composer(beforeTextAreas) {
            originalInput = immediateInput
        } else {
            originalInput = try waitFor("composer_changed", "Gemini did not expose the target task composer.", seconds: 12) {
                conversationMatches() ? self.composer(self.pickerControls(in: main).compactMap { $0.1 == "AXTextArea" ? $0.0 : nil }) : nil
            }
        }
        func clearBridgeDraft(_ targetInput: AXUIElement) throws {
            _ = AXUIElementSetAttributeValue(targetInput, "AXValue" as CFString, "" as CFString)
            if readComposerDraftState(targetInput, retries: 0).isBlank { return }
            if CGPreflightPostEventAccess() {
                try activateGemini()
                _ = AXUIElementSetAttributeValue(targetInput, "AXFocused" as CFString, kCFBooleanTrue)
                sleepBriefly()
                try key(0, flags: .maskCommand)
                try key(51)
                sleepBriefly()
            }
            guard readComposerDraftState(targetInput, retries: 1).isBlank else {
                throw BridgeError("draft_present", "Finish or clear the unsent draft in Gemini first.")
            }
        }
        switch readComposerDraftState(originalInput) {
        case .blank:
            break
        case .draft(let existing) where isBridgeGeneratedDraft(existing):
            try clearBridgeDraft(originalInput)
        case .draft:
            throw BridgeError("draft_present", "Finish or clear the unsent draft in Gemini first.")
        case .unreadable(let err):
            throw BridgeError("ax_control_unavailable", "Gemini did not expose the composer text (AX error \(err.rawValue)).")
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
                  readComposerDraftState(input).isBlank else {
                throw BridgeError("composer_changed", "The original Gemini composer did not return after reopening the menu.")
            }
        }
        let matchText = normalizedPrompt(message)
        let countDeadline = request.deadline - 2
        func recentMessageRowsFast(in window: AXUIElement, until deadline: TimeInterval) -> [AXUIElement] {
            var level = [(window, false)]
            for _ in 0..<10 {
                var next: [(AXUIElement, Bool)] = []
                for (item, inScroll) in level {
                    guard Date().timeIntervalSince1970 < deadline else { return [] }
                    guard let fields = batchAttrs(item, ["AXRole", "AXChildren"]),
                          fields.count == 2,
                          let role = fields[0] as? String,
                          let children = fields[1] as? [AXUIElement], !children.isEmpty else { continue }
                    guard ["AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXTable", "AXList", "AXUnknown"].contains(role) else { continue }
                    if inScroll, ["AXGroup", "AXTable", "AXList"].contains(role) {
                        var rows: [AXUIElement] = []
                        for child in children.reversed() {
                            guard Date().timeIntervalSince1970 < deadline else { break }
                            if label(child, "AXRole") == "AXRow" {
                                rows.append(child)
                                if rows.count >= 24 { break }
                            }
                        }
                        if !rows.isEmpty {
                            return rows.reversed()
                        }
                    }
                    next.append(contentsOf: children.map { ($0, inScroll || role == "AXScrollArea") })
                }
                if next.isEmpty { break }
                level = next
            }
            return []
        }
        var baseline: [String: Any] = [:]
        var usedFastBaseline = false
        if bound && request.skipBaselineScan == true
            && request.recoverStalledTurn != true
            && request.recoveryAfter == nil
            && (request.files ?? []).isEmpty {
            usedFastBaseline = true
            if let prevID = request.previousPromptID, !prevID.isEmpty {
                baseline["previousPromptID"] = prevID
            }
            if let prevText = request.previousPromptText, !prevText.isEmpty {
                baseline["previousPromptText"] = prevText
            }
        } else if bound && request.recoverStalledTurn != true && request.recoveryAfter == nil && (request.files ?? []).isEmpty {
            let fastDeadline = min(countDeadline, Date().timeIntervalSince1970 + 6.0)
            let recentRows = recentMessageRowsFast(in: main, until: fastDeadline)
            if !recentRows.isEmpty,
               let fastAnchor = try? submissionAnchor(prompt: matchText, in: recentRows, until: fastDeadline, assumeRows: true),
               fastAnchor["previousPromptID"] != nil || fastAnchor["previousPromptText"] != nil {
                baseline = fastAnchor
                usedFastBaseline = true
            }
        }
        let history = (bound && !usedFastBaseline) ? self.items(skipRows: true) : []
        if request.recoverStalledTurn == true {
            try verifyRecoveryTail(in: history, prompt: matchText, until: countDeadline)
        }
        if bound && request.recoveryAfter == nil && !usedFastBaseline {
            let fallbackAnchorDeadline = min(countDeadline, Date().timeIntervalSince1970 + (usesNativeLauncher ? 15.0 : 12.0))
            baseline = try submissionAnchor(prompt: matchText, in: history, until: fallbackAnchorDeadline)
        }
        if request.recoveryAfter != nil { try verifyNativeRecovery() }
        if bound, !(request.files ?? []).isEmpty {
            for row in history.reversed() where label(row, "AXRole") == "AXRow" {
                guard Date().timeIntervalSince1970 < countDeadline else { break }
                let content = nodes(row, deadline: countDeadline)
                if let copy = content.last(where: { isResponseCopyButton($0) }), let reply = readableReply(content, copy: copy),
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
        let initialText: String
        switch readComposerDraftState(input) {
        case .blank(let text):
            initialText = text
        case .draft(let existing) where isBridgeGeneratedDraft(existing):
            try clearBridgeDraft(input)
            initialText = ""
        case .draft:
            throw BridgeError("draft_present", "Finish or clear the unsent draft in Gemini first.")
        case .unreadable(let err):
            throw BridgeError("ax_control_unavailable", "Gemini did not expose the composer text before pasting (AX error \(err.rawValue)).")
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
            guard composer(controls).map({ CFEqual($0, input) }) == true, conversationMatches() else {
                throw BridgeError("composer_changed", "The Gemini composer changed before pasting.")
            }
            switch readComposerDraftState(input) {
            case .blank:
                break
            case .draft(let current) where current == prompt:
                break
            case .draft:
                throw BridgeError("composer_changed", "The Gemini composer changed before pasting.")
            case .unreadable(let err):
                throw BridgeError("ax_control_unavailable", "Gemini's composer value was unreadable before pasting (AXError \(err.rawValue)).")
            }
            _ = AXUIElementSetAttributeValue(input, "AXFocused" as CFString, kCFBooleanTrue)
            _ = try waitFor("composer_changed", "The Gemini composer could not be focused for pasting.", seconds: 1) {
                self.isFocused(input) && conversationMatches() ? true : nil
            } as Bool
            let focusedText: String
            switch readComposerDraftState(input) {
            case .blank(let raw):
                focusedText = raw
            case .draft(let current) where current == prompt:
                if !replacingBridgeDraft { return }
                focusedText = current
            case .draft:
                throw BridgeError("composer_changed", "Gemini's draft changed before pasting.")
            case .unreadable(let err):
                throw BridgeError("ax_control_unavailable", "Gemini's composer value was unreadable after focusing (AXError \(err.rawValue)).")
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
                send = try waitFor("composer_not_ready", detail, seconds: canPaste ? (usesNativeLauncher ? 2.0 : 1.0) : 20, enabledSubmit)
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
        switch readComposerDraftState(input) {
        case .draft(let current) where current == prompt:
            break
        case .unreadable(let err):
            throw BridgeError("ax_control_unavailable", "Gemini's composer value was unreadable before submission (AXError \(err.rawValue)).")
        default:
            throw BridgeError("composer_changed", "Gemini's composer changed before submission.")
        }
        guard composer(finalControls).map({ CFEqual($0, input) }) == true,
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

}
