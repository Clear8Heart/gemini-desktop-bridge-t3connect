import AppKit
import ApplicationServices

struct ConfirmationRules {
    static let failedTurnID = "chat.failedTurnErrorView"
    private static let allowShortcut = "，键盘快捷键为 Command Return"
    private static let allowShortcuts = [
        allowShortcut,
        ", keyboard shortcut Command Return",
        ", keyboard shortcut is Command Return",
    ]
    private static let defaultAllow = "允许" + allowShortcut
    private static let alwaysAllowLabels = ["Always allow", "Always Allow", "始终允许", "一律允許"]
    private static let allowOnceLabels = ["Allow once", "Allow Once", "允许一次", "允許一次"]

    var allow = Self.defaultAllow
    var proceed = "继续，键盘快捷键为 Command Return"
    var attention = "需要注意"
    var retrySeconds: TimeInterval = 5
    var switchSeconds: TimeInterval = 2.5
    var postSwitchConfirmSeconds: TimeInterval = 1.2
    var heartbeatTicks = 25
    var virtualDisplayName = ""
    var virtualDisplayWidth: CGFloat = 1440
    var virtualDisplayHeight: CGFloat = 900
    var virtualDisplayYieldSeconds: TimeInterval = 180
    var idleParkEnabled = false
    var idleParkCooldownSeconds: TimeInterval = 30
    var idleParkConversationID = ""

    init(configuration: String = "") {
        for line in configuration.split(whereSeparator: \.isNewline) {
            let parts = line.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
            guard parts.count == 2, !parts[1].isEmpty else { continue }
            switch parts[0] {
            case "ALLOW_NEEDLE": allow = parts[1]
            case "CONTINUE_NEEDLE": proceed = parts[1]
            case "FLAG_NEEDLE": attention = parts[1]
            case "SESSION_RETRY_SEC":
                if let value = Int(parts[1]), value > 0 { retrySeconds = TimeInterval(value) }
            case "SWITCH_WAIT_MS":
                if let value = Int(parts[1]), value >= 0 { switchSeconds = TimeInterval(value) / 1000 }
            case "HEARTBEAT_TICKS":
                if let value = Int(parts[1]), value > 0 { heartbeatTicks = value }
            case "VIRTUAL_DISPLAY_NAME":
                virtualDisplayName = parts[1]
            case "VIRTUAL_DISPLAY_WIDTH":
                if let value = Int(parts[1]), value >= 800 { virtualDisplayWidth = CGFloat(value) }
            case "VIRTUAL_DISPLAY_HEIGHT":
                if let value = Int(parts[1]), value >= 600 { virtualDisplayHeight = CGFloat(value) }
            case "VIRTUAL_DISPLAY_YIELD_SEC":
                if let value = Int(parts[1]), value >= 0 { virtualDisplayYieldSeconds = TimeInterval(value) }
            case "IDLE_PARK_ENABLED":
                idleParkEnabled = ["1", "true", "yes", "on"].contains(parts[1].lowercased())
            case "IDLE_PARK_COOLDOWN_SEC":
                if let value = Int(parts[1]), value >= 5 { idleParkCooldownSeconds = TimeInterval(value) }
            case "IDLE_PARK_CONVERSATION_ID":
                idleParkConversationID = parts[1]
            default: break
            }
        }
    }

    private static func matchesLabeledButton(name: String, identifier: String, labels: [String]) -> Bool {
        let lowerID = identifier.lowercased()
        let lowerName = name.lowercased()
        for label in labels {
            let lowerLabel = label.lowercased()
            guard lowerID == "tab_stop_" + lowerLabel else { continue }
            if lowerName == lowerLabel { return true }
            if allowShortcuts.contains(where: { lowerName == lowerLabel + $0.lowercased() }) {
                return true
            }
        }
        return false
    }

    static func actionPriority(_ action: String) -> Int {
        switch action {
        case "始终允许": return 3
        case "允许", "继续", "重试": return 2
        case "允许一次": return 1
        default: return 0
        }
    }

    func action(title: String, description: String, identifier: String, enabled: Bool?) -> String? {
        guard enabled != false else { return nil }
        let name = (title.isEmpty ? description : title).trimmingCharacters(in: .whitespacesAndNewlines)
        let denied = ["拒绝", "拒絕", "不允许", "不允許", "取消", "删除", "安装", "Don't Allow", "Don’t Allow",
                      "Deny", "Cancel", "Delete", "Install", "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"]
        let isDenied = denied.contains { name.localizedCaseInsensitiveContains($0) }
        if allow == Self.defaultAllow, enabled == true, !isDenied,
           Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.alwaysAllowLabels) {
            return "始终允许"
        }
        let englishAllow = allow == Self.defaultAllow && enabled == true &&
            identifier == "tab_stop_Allow" && name == "Allow" + Self.allowShortcut
        if (name.contains(allow) || englishAllow), !isDenied {
            return "允许"
        }
        if allow == Self.defaultAllow, enabled == true, !isDenied,
           Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.allowOnceLabels) {
            return "允许一次"
        }
        let detail = description.trimmingCharacters(in: .whitespacesAndNewlines)
        guard enabled == true, identifier == "tab_stop_继续", detail == proceed,
              !denied.contains(where: { detail.localizedCaseInsensitiveContains($0) }) else { return nil }
        return "继续"
    }

    func needsAttention(_ description: String) -> Bool {
        if attention == "需要注意", SidebarTaskStatus(description: description) == .attention { return true }
        let text = description.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.hasPrefix("“") || text.hasPrefix("\""),
              let quote = text.lastIndex(where: { $0 == "”" || $0 == "\"" }), quote != text.startIndex else {
            return false
        }
        let suffix = text[text.index(after: quote)...].trimmingCharacters(in: .whitespaces)
        guard suffix.hasPrefix("，") || suffix.hasPrefix(",") else { return false }
        return suffix.dropFirst().trimmingCharacters(in: .whitespaces) == attention
    }

    func isNativeRetry(identifier: String, title: String, description: String,
                       inFailedTurn: Bool, enabled: Bool?) -> Bool {
        guard enabled == true else { return false }
        if ["thinking_block_resilience_retry_button", "chat.interruptedTurnRetryButton",
            "RESQUE_TURN_ACTION_RETRY"].contains(identifier) { return true }
        let knownCardIDs = ["", Self.failedTurnID, "tab_stop_重试", "tab_stop_Try again"]
        return inFailedTurn && knownCardIDs.contains(identifier) && [title, description].contains {
            ["重试", "Retry", "Try again"].contains($0.trimmingCharacters(in: .whitespacesAndNewlines))
        }
    }
}

struct SidebarEntry {
    let id: String
    let status: SidebarTaskStatus
    let selected: Bool
    let title: String
    let description: String
}

struct SidebarSnapshot {
    let entries: [String: SidebarEntry]
    let selectedID: String?
    let updatedAt: TimeInterval
    let windowFound: Bool

    static let empty = SidebarSnapshot(entries: [:], selectedID: nil, updatedAt: 0, windowFound: false)
}

func maySwitchForConfirmation(tracked: Bool, trackedOnly: Bool, misses: Int,
                              elapsed: TimeInterval, retry: TimeInterval) -> Bool {
    guard !trackedOnly || tracked else { return false }
    let delay = min(300, retry * Double(1 << min(max(0, misses), 6)))
    return elapsed >= max(retry, delay)
}

func selectPreferredConfirmationAction(_ actions: [String]) -> String? {
    var best: (action: String, priority: Int)?
    for action in actions {
        let priority = ConfirmationRules.actionPriority(action)
        guard priority > 0 else { continue }
        if best == nil || priority > best!.priority {
            best = (action, priority)
        }
    }
    return best?.action
}

func shouldScanSelectedWindow(status: SidebarTaskStatus, hasSheet: Bool,
                              lastFallbackScan: TimeInterval, now: TimeInterval,
                              fallbackInterval: TimeInterval = 3.0) -> Bool {
    if status == .attention || status == .failed || hasSheet { return true }
    return now - lastFallbackScan >= fallbackInterval
}

func matchVirtualDisplay(screens: [(name: String, isPrimary: Bool, axFrame: CGRect)], needle: String) -> CGRect? {
    let trimmed = needle.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return nil }
    if trimmed.lowercased() == "secondary" {
        return screens.first(where: { !$0.isPrimary })?.axFrame
    }
    return screens.first(where: { !$0.isPrimary && $0.name.localizedCaseInsensitiveContains(trimmed) })?.axFrame
}

func windowOnDisplay(windowFrame: CGRect, displayFrame: CGRect) -> Bool {
    guard windowFrame.width > 0, windowFrame.height > 0, displayFrame.width > 0, displayFrame.height > 0 else {
        return false
    }
    let center = CGPoint(x: windowFrame.midX, y: windowFrame.midY)
    return displayFrame.contains(center)
}

func shouldPinWindowToVirtualDisplay(geminiActive: Bool, onVirtualDisplay: Bool,
                                     userYieldUntil: TimeInterval, now: TimeInterval) -> Bool {
    if onVirtualDisplay || geminiActive { return false }
    return now >= userYieldUntil
}

struct AXUnresponsiveBackoff {
    private(set) var consecutiveTimeouts = 0
    private(set) var backoffUntil: TimeInterval = 0

    var isActive: Bool { consecutiveTimeouts > 0 }

    func remaining(at now: TimeInterval) -> TimeInterval {
        max(0, backoffUntil - now)
    }

    @discardableResult
    mutating func recordTimeout(at now: TimeInterval) -> TimeInterval {
        consecutiveTimeouts = min(5, consecutiveTimeouts + 1)
        let delay = min(20.0, Double(1 << consecutiveTimeouts))
        backoffUntil = max(backoffUntil, now + delay)
        return delay
    }

    mutating func recordHealthy() {
        consecutiveTimeouts = 0
        backoffUntil = 0
    }
}

func selectIdleParkCandidate(entries: [String: SidebarEntry], tracked: Set<String>,
                             preferredID: String, selectedStatus: SidebarTaskStatus,
                             geminiActive: Bool, hasPendingSwitch: Bool,
                             hasFlagged: Bool, elapsedSincePark: TimeInterval,
                             cooldown: TimeInterval) -> String? {
    guard !geminiActive, !hasPendingSwitch, !hasFlagged,
          selectedStatus == .running, elapsedSincePark >= cooldown else { return nil }
    if let preferred = canonicalConversationID(preferredID),
       let entry = entries[preferred], !entry.selected,
       entry.status == .unlabelled || entry.status == .ready {
        return entry.id
    }
    let idle = entries.values
        .filter { !$0.selected && ($0.status == .unlabelled || $0.status == .ready) }
        .sorted { first, second in
            let firstUntracked = !tracked.contains(first.id)
            let secondUntracked = !tracked.contains(second.id)
            if firstUntracked != secondUntracked { return firstUntracked }
            let firstUnlabelled = first.status == .unlabelled
            let secondUnlabelled = second.status == .unlabelled
            if firstUnlabelled != secondUnlabelled { return firstUnlabelled }
            return first.id < second.id
        }
    return idle.first?.id
}

func extractRecentRows<Element>(from children: [Element], limit: Int = 6,
                                roleOf: (Element) -> String) -> [Element] {
    guard !children.isEmpty, limit > 0 else { return [] }
    var rows: [Element] = []
    var trailingNonRows = 0
    for child in children.reversed() {
        if roleOf(child) == "AXRow" {
            rows.append(child)
            if rows.count >= limit { break }
        } else if rows.isEmpty {
            trailingNonRows += 1
            if trailingNonRows >= 4 { break }
        }
    }
    return rows.reversed()
}

final class RotatingLog {
    private let url: URL
    private let maxBytes: UInt64
    private let lock = NSLock()

    init(url: URL, maxBytes: UInt64 = 5 * 1024 * 1024) {
        self.url = url
        self.maxBytes = maxBytes
    }

    func write(_ line: String) {
        guard let data = line.data(using: .utf8) else { return }
        lock.lock()
        defer { lock.unlock() }
        let fm = FileManager.default
        try? fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let attrs = try? fm.attributesOfItem(atPath: url.path),
           let size = attrs[.size] as? UInt64, size >= maxBytes {
            let backup = URL(fileURLWithPath: url.path + ".1")
            try? fm.removeItem(at: backup)
            try? fm.moveItem(at: url, to: backup)
        }
        let fd = open(url.path, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, S_IRUSR | S_IWUSR | S_IRGRP | S_IROTH)
        guard fd >= 0 else { return }
        defer { close(fd) }
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var offset = 0
            while offset < data.count {
                let written = Darwin.write(fd, base.advanced(by: offset), data.count - offset)
                if written <= 0 { break }
                offset += written
            }
        }
    }
}

final class AutomaticConfirmation {
    private struct Button {
        let element: AXUIElement
        let title: String
        let description: String
        let id: String
        let enabled: Bool?
        let selected: Bool?

        init?(_ element: AXUIElement) {
            var result: CFArray?
            let keys = ["AXTitle", "AXDescription", "AXIdentifier", "AXEnabled", "AXSelected"]
            guard AXUIElementCopyMultipleAttributeValues(element, keys as CFArray, [], &result) == .success,
                  let values = result as? [Any], values.count == keys.count else { return nil }
            self.element = element
            title = values[0] as? String ?? ""
            description = values[1] as? String ?? ""
            id = values[2] as? String ?? ""
            enabled = values[3] as? Bool
            selected = values[4] as? Bool
        }
    }

    private struct Scan {
        var session: String
        var pending: [(element: AXUIElement, inFailedTurn: Bool)]
    }

    private let support: URL
    private let home = FileManager.default.homeDirectoryForCurrentUser
    private let clock = ISO8601DateFormatter()
    private let rotatingLog: RotatingLog?
    private let interruptedHook: (() -> Bool)?
    var rules = ConfirmationRules()
    private(set) var actionCount: UInt64 = 0
    private var lastDiskInterruptCheck: TimeInterval = 0
    private var cachedDiskInterrupt = false
    private var lastPinsCheck: TimeInterval = 0
    private var cachedHasPins = false
    private var lastFallbackScan: [AXUIElement: TimeInterval] = [:]
    private var rowOffsets: [AXUIElement: Int] = [:]
    private var lastPress: [String: TimeInterval] = [:]
    private var lastVisit: [String: TimeInterval] = [:]
    private var emptyVisitCount: [String: Int] = [:]
    private var lastConfirmationSession: String?
    private var lastPinPrune: TimeInterval = 0
    private var pendingSwitch: (window: AXUIElement, id: String, started: TimeInterval, deadline: TimeInterval)?
    private var lastDisplayPinCheck: TimeInterval = 0
    private var lastActiveYieldCheck: TimeInterval = 0
    private var userYieldUntil: TimeInterval = 0
    private var lastIdleParkAt: TimeInterval = 0
    private let axBackoffLock = NSLock()
    private var axBackoff = AXUnresponsiveBackoff()

    var axBackoffRemaining: TimeInterval {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        return axBackoff.remaining(at: ProcessInfo.processInfo.systemUptime)
    }

    var axConsecutiveTimeouts: Int {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        return axBackoff.consecutiveTimeouts
    }

    private func recordAXTimeout(reason: String) {
        let now = ProcessInfo.processInfo.systemUptime
        axBackoffLock.lock()
        let delay = axBackoff.recordTimeout(at: now)
        let count = axBackoff.consecutiveTimeouts
        axBackoffLock.unlock()
        log("Allow ax_backoff reason=\(reason) consecutive=\(count) delay_s=\(Int(delay))")
    }

    private func recordAXHealthy() {
        axBackoffLock.lock()
        let wasActive = axBackoff.isActive
        let previousCount = axBackoff.consecutiveTimeouts
        if wasActive {
            axBackoff.recordHealthy()
        }
        axBackoffLock.unlock()
        if wasActive {
            log("Allow ax_recovered after=\(previousCount)")
        }
    }

    static func waiting(in support: URL) -> Bool {
        let lock = open(support.appendingPathComponent("confirmation-priority.lock").path, O_RDONLY | O_NOFOLLOW)
        guard lock >= 0 else { return false }
        defer { close(lock) }
        return flock(lock, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK
    }

    init(support: URL, logURL: URL? = nil, interruptedHook: (() -> Bool)? = nil) {
        self.support = support
        self.rotatingLog = logURL.map { RotatingLog(url: $0) }
        self.interruptedHook = interruptedHook
        let config = (try? String(contentsOf: home.appendingPathComponent(".gemini-allow.conf"), encoding: .utf8)) ?? ""
        rules = ConfirmationRules(configuration: config)
    }

    static func status(in support: URL) -> String {
        let lock = open(support.appendingPathComponent("allow.lock").path, O_RDONLY | O_NOFOLLOW)
        guard lock >= 0 else { return "stopped" }
        defer { close(lock) }
        guard flock(lock, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK else { return "stopped" }
        let state = support.appendingPathComponent("allow-state.json")
        guard let data = try? Data(contentsOf: state),
              let fields = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let status = fields["status"] as? String else { return "starting" }
        return status
    }

    var paused: Bool {
        FileManager.default.fileExists(atPath: home.appendingPathComponent(".gemini-allow.STOP").path)
    }

    private func interrupted() -> Bool {
        if interruptedHook?() == true { return true }
        let uptime = ProcessInfo.processInfo.systemUptime
        if uptime - lastDiskInterruptCheck >= 0.05 {
            lastDiskInterruptCheck = uptime
            cachedDiskInterrupt = submissionPending(in: support) || paused
        }
        return cachedDiskInterrupt
    }

    func log(_ message: String) {
        let line = "\(clock.string(from: Date())) \(message)\n"
        if let rotatingLog {
            rotatingLog.write(line)
        } else if let data = line.data(using: .utf8) {
            FileHandle.standardOutput.write(data)
        }
    }

    func run() throws {
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        let lock = open(support.appendingPathComponent("allow.lock").path, O_CREAT | O_WRONLY | O_NOFOLLOW,
                        S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard lock >= 0 else { throw BridgeError("allow_lock_unavailable", "Could not open the Allow service lock.") }
        defer { close(lock) }
        guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { return }
        let priority = open(support.appendingPathComponent("confirmation-priority.lock").path,
                            O_CREAT | O_WRONLY | O_NOFOLLOW,
                            S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard priority >= 0 else { throw BridgeError("allow_lock_unavailable", "Could not open the confirmation priority lock.") }
        defer { close(priority) }
        var previous = ""
        var ticks = 0
        while true {
            let trusted = AXIsProcessTrusted()
            let state = !trusted ? "accessibility_required" : (paused ? "paused" : "running")
            if state != previous {
                try respond(["status": state, "pid": getpid()], to: support.appendingPathComponent("allow-state.json"))
                log("Allow \(state)")
                previous = state
            }
            if state == "running" {
                _ = autoreleasepool { scanCycle(priority: priority) }
                ticks += 1
                if ticks % rules.heartbeatTicks == 0 { log("Allow heartbeat") }
            } else {
                resetState(priority: priority)
            }
            let interval = pendingSwitch == nil ? 0.4 : 0.12
            Thread.sleep(forTimeInterval: state == "running" ? interval : 2)
        }
    }

    func resetState(priority: Int32) {
        lastFallbackScan.removeAll()
        rowOffsets.removeAll()
        lastConfirmationSession = nil
        pendingSwitch = nil
        lastPinsCheck = 0
        cachedHasPins = false
        recordAXHealthy()
        flock(priority, LOCK_UN)
    }

    var hasPendingSwitch: Bool { pendingSwitch != nil }

    func hasActionableAttention(in entries: [String: SidebarEntry]) -> Bool {
        if hasPendingSwitch { return true }
        let now = ProcessInfo.processInfo.systemUptime
        let flagged = entries.values.filter {
            $0.selected ? ($0.status == .attention || $0.status == .failed) :
                [$0.description, $0.title].contains(where: rules.needsAttention)
        }
        guard !flagged.isEmpty else { return false }
        let tracked = usesNativeLauncher ? trackedSessions() : []
        return flagged.contains { entry in
            if entry.selected {
                return now - (lastVisit[entry.id] ?? -.infinity) >= 1.5
            }
            return maySwitchForConfirmation(tracked: tracked.contains(entry.id), trackedOnly: usesNativeLauncher,
                                            misses: emptyVisitCount[entry.id] ?? 0,
                                            elapsed: now - (lastVisit[entry.id] ?? -.infinity), retry: rules.retrySeconds)
        }
    }

    func hasActivePins() -> Bool {
        let uptime = ProcessInfo.processInfo.systemUptime
        if uptime - lastPinsCheck < 2.0 {
            return cachedHasPins
        }
        lastPinsCheck = uptime
        let folder = support.appendingPathComponent("conversation-pins")
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        let now = Date().timeIntervalSince1970
        for file in files where file.pathExtension == "json" {
            guard let data = try? Data(contentsOf: file),
                  let pin = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let expiration = pin["expires_at"] as? TimeInterval, expiration > now else { continue }
            cachedHasPins = true
            return true
        }
        cachedHasPins = false
        return false
    }

    private func pruneExpiredPinsIfNeeded() {
        let now = Date().timeIntervalSince1970
        guard now - lastPinPrune >= 60 else { return }
        lastPinPrune = now
        let folder = support.appendingPathComponent("conversation-pins")
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        for file in files where file.pathExtension == "json" {
            guard let data = try? Data(contentsOf: file),
                  let pin = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let expiration = pin["expires_at"] as? TimeInterval else { continue }
            if expiration <= now {
                try? FileManager.default.removeItem(at: file)
            }
        }
    }

    private func sidebar(in window: AXUIElement) -> AXUIElement? {
        let until = ProcessInfo.processInfo.systemUptime + 0.35
        return findSidebar(in: window, depthLimit: 8) {
            !self.interrupted() && ProcessInfo.processInfo.systemUptime < until
        }
    }

    private func task(in row: AXUIElement, depth: Int = 0) -> Button? {
        guard depth < 6, !interrupted() else { return nil }
        guard let fields = batchAttrs(row, ["AXRole", "AXChildren"]) else { return nil }
        if fields[0] as? String == "AXButton", let details = Button(row),
           details.id.hasPrefix("sidebar.conversation.") { return details }
        return firstResolved(fields[1] as? [AXUIElement] ?? []) {
            self.task(in: $0, depth: depth + 1)
        }
    }

    private func selectedButton(in outline: AXUIElement) -> Button? {
        guard let rows = attr(outline, "AXSelectedRows") as? [AXUIElement], rows.count == 1,
              let current = task(in: rows[0]), current.selected != false else { return nil }
        return current
    }

    private func recentMessageRows(in window: AXUIElement, until: TimeInterval) -> (rows: [AXUIElement], hasSheet: Bool) {
        var level = [(window, false)]
        var hasSheet = false
        for _ in 0..<10 {
            var next: [(AXUIElement, Bool)] = []
            for (item, inScroll) in level {
                guard !interrupted(), ProcessInfo.processInfo.systemUptime < until else { return ([], hasSheet) }
                var raw: CFArray?
                guard AXUIElementCopyMultipleAttributeValues(item, ["AXRole", "AXChildren"] as CFArray, [], &raw) == .success,
                      let fields = raw as? [Any], fields.count == 2, let role = fields[0] as? String,
                      let children = fields[1] as? [AXUIElement], !children.isEmpty else { continue }
                if role == "AXSheet" { hasSheet = true }
                guard ["AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXTable", "AXList", "AXUnknown"].contains(role) else { continue }
                if inScroll, ["AXGroup", "AXTable", "AXList"].contains(role) {
                    let rows = extractRecentRows(from: children, limit: 6) { label($0, "AXRole") }
                    if !rows.isEmpty {
                        return (rows, hasSheet)
                    }
                }
                next.append(contentsOf: children.map { ($0, inScroll || role == "AXScrollArea") })
            }
            if next.isEmpty { break }
            level = next
        }
        return ([], hasSheet)
    }

    private func windowHasSheet(_ window: AXUIElement, until: TimeInterval) -> Bool {
        guard let children = attr(window, "AXChildren") as? [AXUIElement] else { return true }
        for child in children {
            guard !interrupted(), ProcessInfo.processInfo.systemUptime < until else { return true }
            guard let role = attr(child, "AXRole") as? String else { return true }
            if ["AXSheet", "AXDialog", "AXPopover"].contains(role) { return true }
        }
        return false
    }

    private func scanConfirmation(in window: AXUIElement, outline: AXUIElement, session: String,
                                  status: SidebarTaskStatus, force: Bool) -> Bool {
        let uptime = ProcessInfo.processInfo.systemUptime
        guard force || shouldScanSelectedWindow(
            status: status, hasSheet: false,
            lastFallbackScan: lastFallbackScan[window, default: -.infinity], now: uptime
        ) else {
            return false
        }
        lastFallbackScan[window] = uptime
        let found = recentMessageRows(in: window, until: uptime + 0.50)
        guard !found.hasSheet else { return false }
        if !found.rows.isEmpty {
            var recent = Scan(session: session, pending: found.rows.map { ($0, false) })
            if pressConfirmation(in: &recent, window: window, outline: outline, until: ProcessInfo.processInfo.systemUptime + 0.60,
                                 recentOnly: true) { return true }
        }
        if force || status == .attention || status == .failed {
            var bounded = Scan(session: session, pending: [(window, false)])
            if pressConfirmation(in: &bounded, window: window, outline: outline, until: ProcessInfo.processInfo.systemUptime + 0.45,
                                 recentOnly: false) { return true }
            if !interrupted() { lastVisit[session] = ProcessInfo.processInfo.systemUptime }
        }
        return false
    }

    private func waitAndPressConfirmation(in window: AXUIElement, outline: AXUIElement, session: String) -> Bool {
        let deadline = ProcessInfo.processInfo.systemUptime + rules.postSwitchConfirmSeconds
        while !interrupted() {
            if scanConfirmation(in: window, outline: outline, session: session, status: .attention, force: true) {
                return true
            }
            guard ProcessInfo.processInfo.systemUptime < deadline, selectedButton(in: outline)?.id == session else {
                break
            }
            Thread.sleep(forTimeInterval: 0.08)
        }
        return false
    }

    private func performConfirmationPress(button: Button, action: String, session: String,
                                          window: AXUIElement, outline: AXUIElement) -> Bool {
        let key = "\(session)|\(action)"
        let now = ProcessInfo.processInfo.systemUptime
        guard !windowHasSheet(window, until: now + 0.5),
              let selected = selectedButton(in: outline), selected.id == session,
              windowMatchesSelection(window, selected), !interrupted() else { return false }
        lastPress[key] = now
        lastConfirmationSession = session
        let outcome = AXUIElementPerformAction(button.element, "AXPress" as CFString)
        lastVisit[session] = ProcessInfo.processInfo.systemUptime
        if outcome == .success { emptyVisitCount.removeValue(forKey: session) }
        if outcome == .cannotComplete { recordAXTimeout(reason: "AXPress_confirm=-25204") }
        actionCount &+= 1
        let pressMilliseconds = Int((ProcessInfo.processInfo.systemUptime - now) * 1000)
        log("Allow \(action) \(session) AXPress=\(outcome.rawValue) press_ms=\(pressMilliseconds)")
        return true
    }

    private func pressConfirmation(in scan: inout Scan, window: AXUIElement, outline: AXUIElement, until: TimeInterval,
                                   recentOnly: Bool) -> Bool {
        var bestCandidate: (button: Button, action: String, priority: Int)?
        while !interrupted(), ProcessInfo.processInfo.systemUptime < until,
              let (item, parentFailedTurn) = scan.pending.popLast() {
            var result: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(item, ["AXRole", "AXIdentifier", "AXChildren"] as CFArray, [], &result) == .success,
                  let fields = result as? [Any], fields.count == 3, let role = fields[0] as? String else { continue }
            guard !["AXOutline", "AXColumn", "AXMenu", "AXPopover", "AXSheet", "AXDialog", "AXToolbar", "AXMenuBar"].contains(role) else { continue }
            let inFailedTurn = parentFailedTurn || fields[1] as? String == ConfirmationRules.failedTurnID
            if role == "AXButton", let button = Button(item) {
                let retry = rules.isNativeRetry(identifier: button.id, title: button.title, description: button.description,
                                                inFailedTurn: inFailedTurn, enabled: button.enabled)
                if let action = retry ? "重试" : rules.action(title: button.title, description: button.description,
                                                             identifier: button.id, enabled: button.enabled) {
                    let key = "\(scan.session)|\(action)"
                    let now = ProcessInfo.processInfo.systemUptime
                    if now - (lastPress[key] ?? -.infinity) < (retry ? 5 : 1) { continue }
                    if retry && trackedSessions(recoveryOnly: true).contains(scan.session) { continue }
                    let priority = ConfirmationRules.actionPriority(action)
                    if priority >= 3 {
                        return performConfirmationPress(button: button, action: action, session: scan.session,
                                                        window: window, outline: outline)
                    }
                    if bestCandidate == nil || priority > bestCandidate!.priority {
                        bestCandidate = (button, action, priority)
                    }
                }
            }
            if let children = fields[2] as? [AXUIElement] {
                let ordered = recentOnly ? Array(children.suffix(24)) : Array(children.suffix(400))
                scan.pending.append(contentsOf: ordered.map { ($0, inFailedTurn) })
            }
        }
        if let candidate = bestCandidate {
            return performConfirmationPress(button: candidate.button, action: candidate.action, session: scan.session,
                                            window: window, outline: outline)
        }
        return false
    }

    private func trackedSessions(recoveryOnly: Bool = false) -> Set<String> {
        let folder = support.appendingPathComponent("conversation-pins")
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        let now = Date().timeIntervalSince1970
        return Set(files.compactMap { file in
            guard file.pathExtension == "json", let data = try? Data(contentsOf: file),
                  let pin = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let expiration = pin["expires_at"] as? TimeInterval, expiration > now,
                  !recoveryOnly || pin["bridge_handles_retry"] as? Bool == true else { return nil }
            return canonicalConversationID(pin["conversation_id"] as? String)
        })
    }

    private func hasUnsentDraftOrDialog(_ window: AXUIElement) -> Bool {
        let until = ProcessInfo.processInfo.systemUptime + 0.5
        if windowHasSheet(window, until: until) { return true }
        var pending = [window]
        while let item = pending.popLast() {
            guard !interrupted() else { return true }
            if ProcessInfo.processInfo.systemUptime >= until { return false }
            var result: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(item, ["AXRole", "AXChildren"] as CFArray, [], &result) == .success,
                  let values = result as? [Any], values.count == 2, let role = values.first as? String else { continue }
            if ["AXSheet", "AXDialog", "AXMenu", "AXPopover"].contains(role) { return true }
            if role == "AXTextArea", (attr(item, "AXEnabled") as? Bool) != false {
                if let value = attr(item, "AXValue") as? String, !isBlankComposerText(value) { return true }
            }
            if !["AXOutline", "AXRow", "AXColumn", "AXTable", "AXToolbar", "AXMenuBar"].contains(role),
               let children = values[1] as? [AXUIElement] {
                pending.append(contentsOf: children)
            }
        }
        return false
    }

    private func inspectSidebar(in outline: AXUIElement, window: AXUIElement) -> (flagged: [Button], entries: [String: SidebarEntry], buttons: [String: Button]) {
        let rows = (attr(outline, "AXVisibleRows") ?? attr(outline, "AXRows")) as? [AXUIElement] ?? []
        guard !rows.isEmpty else { return ([], [:], [:]) }
        var offset = rowOffsets[window, default: 0] % rows.count
        let until = ProcessInfo.processInfo.systemUptime + 0.20
        var candidates: [Button] = []
        var entries: [String: SidebarEntry] = [:]
        var buttons: [String: Button] = [:]
        for _ in rows.indices {
            guard !interrupted(), ProcessInfo.processInfo.systemUptime < until else { break }
            let row = rows[offset]
            offset = (offset + 1) % rows.count
            if let button = task(in: row) {
                let status = SidebarTaskStatus(description: button.description)
                entries[button.id] = SidebarEntry(
                    id: button.id, status: status, selected: button.selected == true,
                    title: button.title, description: button.description
                )
                buttons[button.id] = button
                if button.selected != true, button.enabled != false,
                   [button.description, button.title].contains(where: rules.needsAttention) {
                    candidates.append(button)
                }
            }
        }
        rowOffsets[window] = offset
        return (candidates, entries, buttons)
    }

    private func windowMatchesSelection(_ window: AXUIElement, _ selected: Button) -> Bool {
        guard usesNativeLauncher else { return true }
        let title = normalizedWindowTitle(label(window))
        let name = normalizedSidebarTitle(selected.description.isEmpty ? selected.title : selected.description)
        return !title.isEmpty && title == name
    }

    private func switchToFlagged(in outline: AXUIElement, window: AXUIElement, session: String?,
                                 candidates: [Button]) -> Bool {
        guard pendingSwitch == nil, !candidates.isEmpty else { return false }
        let now = ProcessInfo.processInfo.systemUptime
        let tracked = trackedSessions()
        if lastVisit.count > 128 {
            lastVisit = lastVisit.filter { now - $0.value < 300 }
            emptyVisitCount = emptyVisitCount.filter { lastVisit[$0.key] != nil }
        }
        let ready = candidates.filter {
            maySwitchForConfirmation(tracked: tracked.contains($0.id), trackedOnly: usesNativeLauncher,
                                     misses: emptyVisitCount[$0.id] ?? 0,
                                     elapsed: now - (lastVisit[$0.id] ?? -.infinity), retry: rules.retrySeconds)
        }
        guard !ready.isEmpty else { return false }
        guard let candidate = ready.min(by: { first, second in
            let firstVisit = lastVisit[first.id] ?? -.infinity
            let secondVisit = lastVisit[second.id] ?? -.infinity
            if firstVisit == secondVisit { return tracked.contains(first.id) && !tracked.contains(second.id) }
            return firstVisit < secondVisit
        }), !hasUnsentDraftOrDialog(window), selectedButton(in: outline)?.id == session, !interrupted(),
        let verified = Button(candidate.element), verified.id == candidate.id, verified.enabled != false,
        verified.selected != true, [verified.description, verified.title].contains(where: rules.needsAttention) else {
            return false
        }
        let started = ProcessInfo.processInfo.systemUptime
        let outcome = AXUIElementPerformAction(candidate.element, "AXPress" as CFString)
        let afterPress = ProcessInfo.processInfo.systemUptime
        lastVisit[candidate.id] = afterPress
        emptyVisitCount[candidate.id] = min(6, (emptyVisitCount[candidate.id] ?? 0) + 1)
        pendingSwitch = (window, candidate.id, started, afterPress + rules.switchSeconds)
        log("Allow switch \(candidate.id) AXPress=\(outcome.rawValue)")
        if outcome == .cannotComplete {
            pendingSwitch = nil
            recordAXTimeout(reason: "AXPress_switch=-25204")
            return true
        }
        if outcome == .attributeUnsupported {
            pendingSwitch = nil
            emptyVisitCount[candidate.id] = min(6, (emptyVisitCount[candidate.id] ?? 1) + 1)
            return true
        }
        let fastDeadline = afterPress + min(usesNativeLauncher ? 2.0 : 1.0, rules.switchSeconds)
        while !interrupted(), ProcessInfo.processInfo.systemUptime < fastDeadline {
            if confirmSwitch(session: selectedButton(in: outline)?.id) {
                _ = waitAndPressConfirmation(in: window, outline: outline, session: candidate.id)
                break
            }
            Thread.sleep(forTimeInterval: usesNativeLauncher ? 0.025 : 0.06)
        }
        return true
    }

    private func confirmSwitch(session: String?) -> Bool {
        guard let pending = pendingSwitch, session == pending.id else { return false }
        let milliseconds = Int((ProcessInfo.processInfo.systemUptime - pending.started) * 1000)
        log("Allow selected \(pending.id) switch_ms=\(milliseconds)")
        pendingSwitch = nil
        return true
    }

    @discardableResult
    func scanCycle(priority: Int32) -> SidebarSnapshot {
        if let pending = pendingSwitch, ProcessInfo.processInfo.systemUptime >= pending.deadline {
            pendingSwitch = nil
        }
        lastDiskInterruptCheck = 0
        pruneExpiredPinsIfNeeded()
        guard !interrupted(), let app = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first else {
            flock(priority, LOCK_UN)
            return .empty
        }
        let lock = open(support.appendingPathComponent("helper.lock").path, O_CREAT | O_WRONLY | O_NOFOLLOW,
                        S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard lock >= 0 else {
            flock(priority, LOCK_UN)
            return .empty
        }
        defer { close(lock) }
        guard flock(priority, LOCK_EX | LOCK_NB) == 0 else { return .empty }
        guard flock(lock, LOCK_EX | LOCK_NB) == 0 else {
            flock(priority, LOCK_UN)
            return .empty
        }
        defer {
            if let pending = pendingSwitch, ProcessInfo.processInfo.systemUptime >= pending.deadline {
                pendingSwitch = nil
            }
            if pendingSwitch == nil || interrupted() { flock(priority, LOCK_UN) }
        }
        guard !interrupted() else { return .empty }
        let scanStarted = ProcessInfo.processInfo.systemUptime
        let timeoutsBefore = axConsecutiveTimeouts
        let root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, 0.8)
        var rawWindows: CFTypeRef?
        let windowsErr = AXUIElementCopyAttributeValue(root, "AXWindows" as CFString, &rawWindows)
        if windowsErr == .cannotComplete {
            pendingSwitch = nil
            recordAXTimeout(reason: "AXWindows=-25204")
            return .empty
        }
        guard windowsErr == .success, let windows = rawWindows as? [AXUIElement],
              !windows.contains(where: { label($0, "AXIdentifier") == "open-panel" }) else {
            pendingSwitch = nil
            return .empty
        }
        lastFallbackScan = lastFallbackScan.filter { windows.contains($0.key) }
        rowOffsets = rowOffsets.filter { windows.contains($0.key) }
        if let pending = pendingSwitch, !windows.contains(pending.window) { pendingSwitch = nil }
        var combinedEntries: [String: SidebarEntry] = [:]
        var activeSelectedID: String?
        var sawSidebar = false
        for window in windows {
            guard !interrupted() else { break }
            if !rules.virtualDisplayName.isEmpty {
                updateVirtualDisplayPin(for: window, geminiActive: app.isActive)
            }
            guard let outline = sidebar(in: window) else { continue }
            sawSidebar = true
            let selected = selectedButton(in: outline)
            let session = selected?.id
            if activeSelectedID == nil { activeSelectedID = session }
            var selectedStatus = selected.map { SidebarTaskStatus(description: $0.description) } ?? .unlabelled
            if let selected {
                combinedEntries[selected.id] = SidebarEntry(
                    id: selected.id, status: selectedStatus, selected: true,
                    title: selected.title, description: selected.description
                )
            }
            if let pending = pendingSwitch {
                guard window == pending.window else { continue }
                let now = ProcessInfo.processInfo.systemUptime
                if confirmSwitch(session: session) {
                    _ = waitAndPressConfirmation(in: window, outline: outline, session: pending.id)
                    break
                }
                guard now >= pending.deadline else { continue }
                pendingSwitch = nil
            }
            let inspected = inspectSidebar(in: outline, window: window)
            for (key, value) in inspected.entries where combinedEntries[key] == nil {
                combinedEntries[key] = value
            }
            if let session, let entry = combinedEntries[session] {
                selectedStatus = entry.status
            }
            let rotate = session != nil && session == lastConfirmationSession
            if rotate && switchToFlagged(in: outline, window: window, session: session, candidates: inspected.flagged) {
                break
            }
            if let session {
                if scanConfirmation(in: window, outline: outline, session: session,
                                    status: selectedStatus, force: false) {
                    break
                }
            }
            if !rotate && switchToFlagged(in: outline, window: window, session: session, candidates: inspected.flagged) {
                break
            }
            if rules.idleParkEnabled, !app.isActive, pendingSwitch == nil, inspected.flagged.isEmpty,
               selectedStatus == .running {
                let now = ProcessInfo.processInfo.systemUptime
                let elapsed = lastIdleParkAt == 0 ? rules.idleParkCooldownSeconds : (now - lastIdleParkAt)
                if let targetID = selectIdleParkCandidate(
                    entries: combinedEntries,
                    tracked: trackedSessions(),
                    preferredID: rules.idleParkConversationID,
                    selectedStatus: selectedStatus,
                    geminiActive: app.isActive,
                    hasPendingSwitch: pendingSwitch != nil,
                    hasFlagged: !inspected.flagged.isEmpty,
                    elapsedSincePark: elapsed,
                    cooldown: rules.idleParkCooldownSeconds
                ), let targetButton = inspected.buttons[targetID], targetButton.enabled != false,
                !hasUnsentDraftOrDialog(window), !interrupted() {
                    let outcome = AXUIElementPerformAction(targetButton.element, "AXPress" as CFString)
                    lastIdleParkAt = ProcessInfo.processInfo.systemUptime
                    log("Allow idle_park from=\(session ?? "none") to=\(targetID) AXPress=\(outcome.rawValue)")
                    if outcome == .cannotComplete {
                        recordAXTimeout(reason: "AXPress_park=-25204")
                    }
                    break
                }
            }
        }
        guard sawSidebar, !interrupted() else {
            if !interrupted(), !windows.isEmpty, ProcessInfo.processInfo.systemUptime - scanStarted >= 1.2 {
                recordAXTimeout(reason: "sidebar_timeout")
            }
            return .empty
        }
        if axConsecutiveTimeouts == timeoutsBefore {
            recordAXHealthy()
        }
        return SidebarSnapshot(entries: combinedEntries, selectedID: activeSelectedID,
                               updatedAt: Date().timeIntervalSince1970, windowFound: true)
    }

    private func targetVirtualDisplayFrame() -> CGRect? {
        let screens = NSScreen.screens
        guard let primary = screens.first(where: { $0.frame.origin == .zero }) ?? screens.first else { return nil }
        let primaryHeight = primary.frame.height
        let mapped: [(name: String, isPrimary: Bool, axFrame: CGRect)] = screens.map { screen in
            let f = screen.frame
            let axRect = CGRect(x: f.origin.x, y: primaryHeight - (f.origin.y + f.height), width: f.width, height: f.height)
            return (name: screen.localizedName, isPrimary: screen === primary, axFrame: axRect)
        }
        return matchVirtualDisplay(screens: mapped, needle: rules.virtualDisplayName)
    }

    private func axWindowFrame(_ window: AXUIElement) -> CGRect? {
        guard let rawPos = attr(window, "AXPosition"), let rawSize = attr(window, "AXSize"),
              CFGetTypeID(rawPos) == AXValueGetTypeID(), CFGetTypeID(rawSize) == AXValueGetTypeID() else {
            return nil
        }
        var pos = CGPoint.zero
        var size = CGSize.zero
        guard CFGetTypeID(rawPos) == AXValueGetTypeID(), CFGetTypeID(rawSize) == AXValueGetTypeID(),
              AXValueGetValue(rawPos as! AXValue, .cgPoint, &pos), AXValueGetValue(rawSize as! AXValue, .cgSize, &size) else {
            return nil
        }
        return CGRect(origin: pos, size: size)
    }

    private func updateVirtualDisplayPin(for window: AXUIElement, geminiActive: Bool) {
        let now = ProcessInfo.processInfo.systemUptime
        if geminiActive {
            guard now - lastActiveYieldCheck >= 2.0 || lastActiveYieldCheck == 0 else { return }
            lastActiveYieldCheck = now
        } else {
            guard now - lastDisplayPinCheck >= 12.0 || lastDisplayPinCheck == 0 else { return }
            lastDisplayPinCheck = now
        }
        guard let displayFrame = targetVirtualDisplayFrame(), let winFrame = axWindowFrame(window) else {
            return
        }
        let onVirtual = windowOnDisplay(windowFrame: winFrame, displayFrame: displayFrame)
        if geminiActive && !onVirtual {
            userYieldUntil = now + rules.virtualDisplayYieldSeconds
            return
        }
        guard shouldPinWindowToVirtualDisplay(geminiActive: geminiActive, onVirtualDisplay: onVirtual,
                                              userYieldUntil: userYieldUntil, now: now) else { return }
        var targetSize = CGSize(width: min(rules.virtualDisplayWidth, displayFrame.width),
                                height: min(rules.virtualDisplayHeight, displayFrame.height))
        var targetOrigin = CGPoint(
            x: displayFrame.origin.x + max(0, (displayFrame.width - targetSize.width) / 2),
            y: displayFrame.origin.y + max(0, (displayFrame.height - targetSize.height) / 2)
        )
        if let posVal = AXValueCreate(.cgPoint, &targetOrigin) {
            AXUIElementSetAttributeValue(window, "AXPosition" as CFString, posVal)
        }
        if let sizeVal = AXValueCreate(.cgSize, &targetSize) {
            AXUIElementSetAttributeValue(window, "AXSize" as CFString, sizeVal)
        }
        log("Allow pin_virtual_display target=\(rules.virtualDisplayName) frame=\(Int(targetOrigin.x)),\(Int(targetOrigin.y)),\(Int(targetSize.width))x\(Int(targetSize.height))")
    }
}
