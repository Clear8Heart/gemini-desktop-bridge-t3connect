import AppKit
import ApplicationServices

struct SidebarEntry {
    let id: String
    let status: SidebarTaskStatus
    let selected: Bool
    let title: String
    let description: String
}

struct WindowParkDirective: Equatable {
    let allowPark: Bool
    let reason: String
    let requireStreamingOnly: Bool
    let cooldownSeconds: TimeInterval

    static func suppress(reason: String = "suppressed") -> WindowParkDirective {
        WindowParkDirective(allowPark: false, reason: reason, requireStreamingOnly: true, cooldownSeconds: .infinity)
    }

    static func streamingDefault(cooldown: TimeInterval) -> WindowParkDirective {
        WindowParkDirective(allowPark: true, reason: "streaming_default", requireStreamingOnly: true, cooldownSeconds: cooldown)
    }
}

struct SidebarSnapshot {
    let entries: [String: SidebarEntry]
    let selectedID: String?
    let updatedAt: TimeInterval
    let windowFound: Bool
    let isFullScan: Bool
    let isTransientSkip: Bool
    let parkedTo: String?

    init(entries: [String: SidebarEntry], selectedID: String?, updatedAt: TimeInterval,
         windowFound: Bool, isFullScan: Bool = true, isTransientSkip: Bool = false, parkedTo: String? = nil) {
        self.entries = entries
        self.selectedID = selectedID
        self.updatedAt = updatedAt
        self.windowFound = windowFound
        self.isFullScan = isFullScan
        self.isTransientSkip = isTransientSkip
        self.parkedTo = parkedTo
    }

    static let empty = SidebarSnapshot(entries: [:], selectedID: nil, updatedAt: 0, windowFound: false)
    static let transientSkip = SidebarSnapshot(entries: [:], selectedID: nil, updatedAt: 0,
                                               windowFound: false, isFullScan: false, isTransientSkip: true)

    func merged(over previous: SidebarSnapshot) -> SidebarSnapshot {
        guard windowFound else { return isTransientSkip ? previous : .empty }
        if isFullScan { return self }
        var mergedEntries = previous.entries
        if parkedTo == "new_chat" {
            for (key, old) in mergedEntries where old.selected {
                mergedEntries[key] = SidebarEntry(
                    id: old.id, status: old.status, selected: false,
                    title: old.title, description: old.description
                )
            }
        } else if let newSelected = selectedID {
            for (key, old) in mergedEntries where old.selected && key != newSelected {
                mergedEntries[key] = SidebarEntry(
                    id: old.id, status: old.status, selected: false,
                    title: old.title, description: old.description
                )
            }
        }
        for (key, entry) in entries {
            mergedEntries[key] = entry
        }
        return SidebarSnapshot(
            entries: mergedEntries,
            selectedID: parkedTo == "new_chat" ? nil : (selectedID ?? previous.selectedID),
            updatedAt: updatedAt,
            windowFound: true,
            isFullScan: false,
            isTransientSkip: false,
            parkedTo: parkedTo
        )
    }

    func invalidating(conversationID: String) -> SidebarSnapshot {
        guard windowFound else { return self }
        var updated: [String: SidebarEntry] = [:]
        updated.reserveCapacity(entries.count)
        for (key, entry) in entries where key != conversationID {
            updated[key] = entry.selected
                ? SidebarEntry(id: entry.id, status: entry.status, selected: false,
                               title: entry.title, description: entry.description)
                : entry
        }
        return SidebarSnapshot(
            entries: updated,
            selectedID: selectedID == conversationID ? nil : selectedID,
            updatedAt: updatedAt,
            windowFound: true,
            isFullScan: false,
            isTransientSkip: false
        )
    }

    func clearingRunning(conversationID: String) -> SidebarSnapshot {
        guard windowFound,
              let existing = entries[conversationID],
              existing.status == .running else {
            return self
        }
        var updated = entries
        updated[conversationID] = SidebarEntry(
            id: existing.id,
            status: .unlabelled,
            selected: existing.selected,
            title: existing.title,
            description: existing.description
        )
        return SidebarSnapshot(
            entries: updated,
            selectedID: selectedID,
            updatedAt: updatedAt,
            windowFound: true,
            isFullScan: false,
            isTransientSkip: false,
            parkedTo: parkedTo
        )
    }
}

func maySwitchForConfirmation(tracked: Bool, trackedOnly: Bool, misses: Int,
                              elapsed: TimeInterval, retry: TimeInterval,
                              maxDelay: TimeInterval = 300) -> Bool {
    guard !trackedOnly || tracked else { return false }
    let delay = min(maxDelay, retry * Double(1 << min(max(0, misses), 6)))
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
    private(set) var lastTimeoutAt: TimeInterval = 0
    let delays: [TimeInterval]

    init(delays: [TimeInterval] = [0.5, 1.0, 2.0, 4.0, 6.0]) {
        self.delays = delays
    }

    var isActive: Bool { consecutiveTimeouts > 0 }

    func remaining(at now: TimeInterval, maxDelay: TimeInterval? = nil) -> TimeInterval {
        let target: TimeInterval
        if let cap = maxDelay, lastTimeoutAt > 0 {
            target = min(backoffUntil, lastTimeoutAt + cap)
        } else {
            target = backoffUntil
        }
        return max(0, target - now)
    }

    @discardableResult
    mutating func recordTimeout(at now: TimeInterval) -> TimeInterval {
        consecutiveTimeouts = min(5, consecutiveTimeouts + 1)
        lastTimeoutAt = now
        let delay = delays[min(delays.count - 1, max(0, consecutiveTimeouts - 1))]
        backoffUntil = max(backoffUntil, now + delay)
        return delay
    }

    mutating func recordHealthy() {
        consecutiveTimeouts = 0
        backoffUntil = 0
        lastTimeoutAt = 0
    }
}

func selectIdleParkCandidate(entries: [String: SidebarEntry], tracked: Set<String>,
                             preferredID: String, selectedStatus: SidebarTaskStatus,
                             geminiActive: Bool, hasPendingSwitch: Bool,
                             hasFlagged: Bool, elapsedSincePark: TimeInterval,
                             cooldown: TimeInterval,
                             requireStreamingOnly: Bool = true) -> String? {
    guard !geminiActive, !hasPendingSwitch, !hasFlagged,
          (!requireStreamingOnly || selectedStatus == .running),
          selectedStatus != .attention, selectedStatus != .failed,
          elapsedSincePark >= cooldown else { return nil }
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
    private let logClockLock = NSLock()
    private let rotatingLog: RotatingLog?
    private let interruptedHook: (() -> Bool)?
    private let onThoughtCaptured: ((String, String, String) -> Void)?
    private let onPressMeasured: ((String, Int) -> Void)?
    var rules = ConfirmationRules()
    private var _actionCount: UInt64 = 0
    var actionCount: UInt64 {
        get {
            axBackoffLock.lock()
            defer { axBackoffLock.unlock() }
            return _actionCount
        }
        set {
            axBackoffLock.lock()
            _actionCount = newValue
            axBackoffLock.unlock()
        }
    }
    private var lastDiskInterruptCheck: TimeInterval = 0
    private var cachedDiskInterrupt = false
    private var lastPinsCheck: TimeInterval = 0
    private var cachedHasPins = false
    private var lastFallbackScan: [AXUIElement: TimeInterval] = [:]
    private var rowOffsets: [AXUIElement: Int] = [:]
    private var cachedSidebars: [AXUIElement: AXUIElement] = [:]
    private var cachedMessageContainers: [AXUIElement: AXUIElement] = [:]
    private var lastPress: [String: TimeInterval] = [:]
    private var lastVisit: [String: TimeInterval] = [:]
    private var emptyVisitCount: [String: Int] = [:]
    private var lastConfirmationSession: String?
    private var lastPinPrune: TimeInterval = 0
    private var _hasPendingSwitchAtomic = false
    private var pendingSwitch: (window: AXUIElement, id: String, expectedTitle: String, started: TimeInterval, deadline: TimeInterval)? {
        didSet {
            let active = pendingSwitch != nil
            axBackoffLock.lock()
            _hasPendingSwitchAtomic = active
            axBackoffLock.unlock()
        }
    }
    private var priorityLockHeldSince: TimeInterval?
    private var maxPriorityHoldSeconds: TimeInterval { usesNativeLauncher ? 12.0 : 8.0 }

    private func releasePriorityLock(_ priority: Int32) {
        priorityLockHeldSince = nil
        flock(priority, LOCK_UN)
    }
    let agentDisplay: AgentDisplay?
    private var lastDisplayPinCheck: TimeInterval = -.infinity
    private var displayPlacement = AgentDisplayPlacement()
    private var lastDisplayWindow: AXUIElement?
    private var lastIdleParkAt: TimeInterval = 0
    private var latestScannedRows: [AXUIElement] = []
    private let thoughtCaptureQueue = DispatchQueue(label: "gemini.bridge.thought-capture", qos: .utility)
    private let axBackoffLock = NSLock()
    private var axBackoff = AXUnresponsiveBackoff(
        delays: hostProfile.swiftBudgets.confirmationRetryDelaysS
    )

    private var _axBackoffCount: UInt64 = 0
    private var _axPressFailCount: UInt64 = 0
    private var _allowPressOkCount: UInt64 = 0
    private var _lastAxErrorCode: Int32 = 0
    private var _lastAxErrorAt: TimeInterval = 0

    var axBackoffRemaining: TimeInterval {
        axBackoffRemaining(urgent: false)
    }

    func axBackoffRemaining(urgent: Bool) -> TimeInterval {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        let cap: TimeInterval? = urgent ? (usesNativeLauncher ? 3.0 : 2.0) : nil
        return axBackoff.remaining(at: ProcessInfo.processInfo.systemUptime, maxDelay: cap)
    }

    var axConsecutiveTimeouts: Int {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        return axBackoff.consecutiveTimeouts
    }

    func observabilityMetrics() -> [String: Any] {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        var metrics: [String: Any] = [
            "ax_backoff_count": _axBackoffCount,
            "ax_press_fail_count": _axPressFailCount,
            "allow_press_ok_count": _allowPressOkCount,
            "last_ax_error_code": _lastAxErrorCode,
        ]
        if _lastAxErrorAt > 0 {
            metrics["last_ax_error_at"] = (_lastAxErrorAt * 10).rounded() / 10
        }
        return metrics
    }

    private func recordPressOutcome(_ outcome: AXError, isAllowConfirm: Bool) {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        if outcome == .success {
            if isAllowConfirm {
                _allowPressOkCount &+= 1
            }
        } else if isAllowConfirm || outcome != .attributeUnsupported {
            _axPressFailCount &+= 1
            _lastAxErrorCode = outcome.rawValue
            _lastAxErrorAt = Date().timeIntervalSince1970
        }
    }

    private func recordAXTimeout(reason: String) {
        let now = ProcessInfo.processInfo.systemUptime
        let wallNow = Date().timeIntervalSince1970
        axBackoffLock.lock()
        let delay = axBackoff.recordTimeout(at: now)
        let count = axBackoff.consecutiveTimeouts
        _axBackoffCount &+= 1
        _lastAxErrorCode = AXError.cannotComplete.rawValue
        _lastAxErrorAt = wallNow
        axBackoffLock.unlock()
        log("Allow ax_backoff reason=\(reason) consecutive=\(count) delay_ms=\(Int(delay * 1000))")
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

    init(support: URL, logURL: URL? = nil, interruptedHook: (() -> Bool)? = nil,
         onThoughtCaptured: ((String, String, String) -> Void)? = nil,
         onPressMeasured: ((String, Int) -> Void)? = nil) {
        self.support = support
        agentDisplay = CommandLine.arguments.dropFirst().elementsEqual(["--daemon"]) ? AgentDisplay(support: support) : nil
        self.rotatingLog = logURL.map { RotatingLog(url: $0) }
        self.interruptedHook = interruptedHook
        self.onThoughtCaptured = onThoughtCaptured
        self.onPressMeasured = onPressMeasured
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
        logClockLock.lock()
        let stamp = clock.string(from: Date())
        logClockLock.unlock()
        let line = "\(stamp) \(message)\n"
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
        DaemonRuntime.runLoop {
            let trusted = cachedAXIsProcessTrusted()
            let state = !trusted ? "accessibility_required" : (paused ? "paused" : "running")
            if state != previous {
                try? respond(["status": state, "pid": getpid()], to: support.appendingPathComponent("allow-state.json"))
                log("Allow \(state)")
                previous = state
            }
            if state == "running" {
                _ = scanCycle(priority: priority)
                ticks += 1
                if ticks % rules.heartbeatTicks == 0 { log("Allow heartbeat") }
            } else {
                resetState(priority: priority)
            }
            let interval = pendingSwitch == nil ? 0.4 : 0.12
            Thread.sleep(forTimeInterval: state == "running" ? interval : 2)
            return true
        }
    }

    func pruneStaleCaches(now: TimeInterval = Date().timeIntervalSince1970, maxAge: TimeInterval = 600.0) {
        if !lastPress.isEmpty {
            lastPress = lastPress.filter { (now - $0.value) < maxAge }
        }
        if !lastVisit.isEmpty {
            let staleKeys = lastVisit.filter { (now - $0.value) >= maxAge }.map(\.key)
            for key in staleKeys {
                lastVisit.removeValue(forKey: key)
                emptyVisitCount.removeValue(forKey: key)
            }
        }
        if !lastSkipAllowOnceLog.isEmpty {
            lastSkipAllowOnceLog = lastSkipAllowOnceLog.filter { (now - $0.value) < maxAge }
        }
        if !lastSplitDropdownAttempt.isEmpty {
            lastSplitDropdownAttempt = lastSplitDropdownAttempt.filter { (now - $0.value) < maxAge }
        }
    }

    func resetState(priority: Int32) {
        lastFallbackScan.removeAll()
        rowOffsets.removeAll()
        cachedSidebars.removeAll()
        cachedMessageContainers.removeAll()
        lastConfirmationSession = nil
        pendingSwitch = nil
        axBackoffLock.lock()
        lastPinsCheck = 0
        cachedHasPins = false
        axBackoffLock.unlock()
        recordAXHealthy()
        releasePriorityLock(priority)
    }

    var hasPendingSwitch: Bool {
        axBackoffLock.lock()
        defer { axBackoffLock.unlock() }
        return _hasPendingSwitchAtomic
    }

    func hasActionableAttention(in entries: [String: SidebarEntry]) -> Bool {
        if hasPendingSwitch { return true }
        let now = ProcessInfo.processInfo.systemUptime
        let flagged = entries.values.filter {
            $0.selected ? ($0.status == .attention || $0.status == .failed) :
                [$0.description, $0.title].contains(where: rules.needsAttentionOrFailed)
        }
        guard !flagged.isEmpty else { return false }
        let tracked = trackedSessions()
        return flagged.contains { entry in
            if entry.selected {
                return now - (lastVisit[entry.id] ?? -.infinity) >= 0.5
            }
            let isTracked = tracked.contains(entry.id)
            return maySwitchForConfirmation(tracked: isTracked, trackedOnly: hostProfile.swiftBudgets.confirmationTrackedOnly,
                                            misses: emptyVisitCount[entry.id] ?? 0,
                                            elapsed: now - (lastVisit[entry.id] ?? -.infinity),
                                            retry: rules.retrySeconds,
                                            maxDelay: isTracked ? 4.0 : 300)
        }
    }

    func hasActivePins() -> Bool {
        let uptime = ProcessInfo.processInfo.systemUptime
        axBackoffLock.lock()
        if uptime - lastPinsCheck < 2.0 {
            let cached = cachedHasPins
            axBackoffLock.unlock()
            return cached
        }
        axBackoffLock.unlock()
        let folder = support.appendingPathComponent("conversation-pins")
        let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        let now = Date().timeIntervalSince1970
        var active = false
        for file in files where file.pathExtension == "json" {
            guard let data = try? Data(contentsOf: file),
                  let pin = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let expiration = pin["expires_at"] as? TimeInterval, expiration > now else { continue }
            active = true
            break
        }
        axBackoffLock.lock()
        lastPinsCheck = uptime
        cachedHasPins = active
        axBackoffLock.unlock()
        return active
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
                  let expiration = pin["expires_at"] as? TimeInterval else {
                let mtime = (try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate)?.timeIntervalSince1970 ?? now
                if now - mtime > 3600 {
                    try? FileManager.default.removeItem(at: file)
                }
                continue
            }
            if expiration <= now {
                try? FileManager.default.removeItem(at: file)
            }
        }
    }

    private func sidebar(in window: AXUIElement) -> AXUIElement? {
        if let cached = cachedSidebars[window], label(cached, "AXRole") == "AXOutline" {
            return cached
        }
        let until = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 0.80 : 0.45)
        let found = findSidebar(in: window, depthLimit: 8) {
            !self.interrupted() && ProcessInfo.processInfo.systemUptime < until
        }
        if let found {
            cachedSidebars[window] = found
        } else {
            cachedSidebars.removeValue(forKey: window)
        }
        return found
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
        if let cached = cachedMessageContainers[window] {
            if let children = attr(cached, "AXChildren") as? [AXUIElement], !children.isEmpty {
                let rows = extractRecentRows(from: children, limit: 6) { label($0, "AXRole") }
                if !rows.isEmpty {
                    let hasSheet = windowHasSheet(window, until: min(until, ProcessInfo.processInfo.systemUptime + 0.12))
                    return (rows, hasSheet)
                }
            }
            cachedMessageContainers.removeValue(forKey: window)
        }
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
                if role == "AXSheet" || role == "AXDialog" { hasSheet = true }
                guard ["AXWindow", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXTable", "AXList", "AXUnknown"].contains(role) else { continue }
                if inScroll, ["AXGroup", "AXTable", "AXList"].contains(role) {
                    let rows = extractRecentRows(from: children, limit: 6) { label($0, "AXRole") }
                    if !rows.isEmpty {
                        cachedMessageContainers[window] = item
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
            if ["AXSheet", "AXDialog"].contains(role) { return true }
        }
        return false
    }

    private func confirmWhitelistedSheet(in window: AXUIElement, outline: AXUIElement, session: String,
                                         expectedTitle: String = "") -> Bool {
        let now = ProcessInfo.processInfo.systemUptime
        guard let children = attr(window, "AXChildren") as? [AXUIElement] else { return false }
        let sheets = children.filter {
            let role = label($0, "AXRole")
            return role == "AXSheet" || role == "AXDialog"
        }
        guard !sheets.isEmpty else { return false }
        let attrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXEnabled", "AXChildren"] as CFArray
        for sheet in sheets {
            let deadline = ProcessInfo.processInfo.systemUptime + 0.35
            var titleAndButtonTexts: [String] = []
            var allTexts: [String] = []
            var buttons: [(element: AXUIElement, action: String, priority: Int)] = []
            var bfs: [(AXUIElement, Int)] = [(sheet, 0)]
            var idx = 0
            var visited = 0
            while idx < bfs.count && visited < 120 && ProcessInfo.processInfo.systemUptime < deadline && !interrupted() {
                let (node, depth) = bfs[idx]
                idx += 1
                visited += 1
                var raw: CFArray?
                guard AXUIElementCopyMultipleAttributeValues(node, attrs, [], &raw) == .success,
                      let fields = raw as? [Any], fields.count == 7,
                      let role = fields[0] as? String else { continue }
                let id = fields[1] as? String ?? ""
                let title = fields[2] as? String ?? ""
                let desc = fields[3] as? String ?? ""
                let val = fields[4] as? String ?? ""
                let enabled = fields[5] as? Bool
                if role == "AXHeading" {
                    for t in [title, desc, val] where !t.isEmpty {
                        titleAndButtonTexts.append(t)
                        allTexts.append(t)
                    }
                } else if role == "AXStaticText" {
                    for t in [title, desc, val] where !t.isEmpty { allTexts.append(t) }
                } else if role == "AXButton" {
                    for t in [title, desc] where !t.isEmpty {
                        titleAndButtonTexts.append(t)
                        allTexts.append(t)
                    }
                    if let act = rules.action(title: title, description: desc, identifier: id, enabled: enabled) {
                        buttons.append((node, act, ConfirmationRules.actionPriority(act)))
                    } else if rules.isPlainAllowCandidate(title: title, description: desc, identifier: id, enabled: enabled) {
                        buttons.append((node, "允许", 2))
                    } else if rules.isPlainContinueCandidate(title: title, description: desc, identifier: id, enabled: enabled) {
                        buttons.append((node, "继续", 2))
                    }
                }
                if depth < 8, let kids = fields[6] as? [AXUIElement], !kids.isEmpty {
                    for child in kids.prefix(30) { bfs.append((child, depth + 1)) }
                }
            }
            guard rules.isWhitelistedFullAccessSheet(titleAndButtonTexts: titleAndButtonTexts, allTexts: allTexts),
                  let best = buttons.max(by: { $0.priority < $1.priority }) else { continue }
            let key = "\(session)|sheet:\(best.action)"
            guard now - (lastPress[key] ?? -.infinity) >= 1.5,
                  windowMatchesTarget(window, outline: outline, session: session, expectedTitle: expectedTitle),
                  !interrupted() else { continue }
            lastPress[key] = now
            AXUIElementSetMessagingTimeout(best.element, usesNativeLauncher ? 1.5 : 1.0)
            let outcome = AXUIElementPerformAction(best.element, "AXPress" as CFString)
            lastVisit[session] = ProcessInfo.processInfo.systemUptime
            recordPressOutcome(outcome, isAllowConfirm: true)
            if outcome == .success { emptyVisitCount.removeValue(forKey: session) }
            actionCount &+= 1
            let pressMilliseconds = Int((ProcessInfo.processInfo.systemUptime - now) * 1000)
            onPressMeasured?(best.action, pressMilliseconds)
            log("Allow \(best.action) \(session) via=full_access_sheet AXPress=\(outcome.rawValue) press_ms=\(pressMilliseconds)")
            if outcome == .success {
                let rowsSnapshot = latestScannedRows
                if !rowsSnapshot.isEmpty {
                    captureDisplayedThoughtAsync(rows: rowsSnapshot, session: session, action: best.action)
                }
            }
            return true
        }
        return false
    }

    private func scanConfirmation(in window: AXUIElement, outline: AXUIElement, session: String,
                                  status: SidebarTaskStatus, force: Bool, expectedTitle: String = "",
                                  allowBoundedFallback: Bool = true) -> Bool {
        let uptime = ProcessInfo.processInfo.systemUptime
        let fallbackInterval: TimeInterval = (status == .running) ? 0.8 : 1.5
        guard force || shouldScanSelectedWindow(
            status: status, hasSheet: false,
            lastFallbackScan: lastFallbackScan[window, default: -.infinity], now: uptime,
            fallbackInterval: fallbackInterval
        ) else {
            return false
        }
        lastFallbackScan[window] = uptime
        let rowBudget: TimeInterval = usesNativeLauncher ? 0.60 : 0.35
        let recentBudget: TimeInterval = usesNativeLauncher ? 0.80 : 0.45
        let boundedBudget: TimeInterval = usesNativeLauncher ? 0.70 : 0.35
        let found = recentMessageRows(in: window, until: uptime + rowBudget)
        latestScannedRows = found.rows
        if found.hasSheet {
            return confirmWhitelistedSheet(in: window, outline: outline, session: session, expectedTitle: expectedTitle)
        }
        if !found.rows.isEmpty {
            var recent = Scan(session: session, pending: found.rows.map { ($0, false) })
            if pressConfirmation(in: &recent, window: window, outline: outline, until: ProcessInfo.processInfo.systemUptime + recentBudget,
                                 recentOnly: true, expectedTitle: expectedTitle, checkSheet: false) { return true }
        }
        if allowBoundedFallback && (force || status == .attention || status == .failed) {
            var bounded = Scan(session: session, pending: [(window, false)])
            if pressConfirmation(in: &bounded, window: window, outline: outline, until: ProcessInfo.processInfo.systemUptime + boundedBudget,
                                 recentOnly: false, expectedTitle: expectedTitle, checkSheet: false) { return true }
            if !interrupted() { lastVisit[session] = ProcessInfo.processInfo.systemUptime }
        }
        return false
    }

    private func windowMatchesTarget(_ window: AXUIElement, outline: AXUIElement, session: String,
                                     expectedTitle: String) -> Bool {
        if !expectedTitle.isEmpty, normalizedWindowTitle(label(window)) == expectedTitle {
            return true
        }
        if let selected = selectedButton(in: outline) {
            return selected.id == session && windowMatchesSelection(window, selected)
        }
        return false
    }

    private func waitAndPressConfirmation(in window: AXUIElement, outline: AXUIElement, session: String,
                                          expectedTitle: String = "") -> Bool {
        let started = ProcessInfo.processInfo.systemUptime
        let deadline = started + rules.postSwitchConfirmSeconds
        let fastOnlyUntil = started + min(0.20, rules.postSwitchConfirmSeconds * 0.25)
        var attempt = 0
        while !interrupted() {
            let now = ProcessInfo.processInfo.systemUptime
            let allowFullFallback = now >= fastOnlyUntil || attempt >= 2
            if scanConfirmation(in: window, outline: outline, session: session, status: .attention, force: true,
                                expectedTitle: expectedTitle, allowBoundedFallback: allowFullFallback) {
                return true
            }
            attempt += 1
            guard ProcessInfo.processInfo.systemUptime < deadline,
                  windowMatchesTarget(window, outline: outline, session: session, expectedTitle: expectedTitle) else {
                break
            }
            Thread.sleep(forTimeInterval: 0.025)
        }
        return false
    }

    private func performConfirmationPress(element: AXUIElement, action: String, session: String,
                                          window: AXUIElement, outline: AXUIElement,
                                          expectedTitle: String = "", checkSheet: Bool = true) -> Bool {
        let key = "\(session)|\(action)"
        let now = ProcessInfo.processInfo.systemUptime
        if checkSheet && windowHasSheet(window, until: now + 0.25) { return false }
        guard windowMatchesTarget(window, outline: outline, session: session, expectedTitle: expectedTitle),
              !interrupted() else { return false }
        lastPress[key] = now
        lastConfirmationSession = session
        // Tight confirmation AXPress timeout: dismissing SwiftUI approval cards frequently returns
        // .cannotComplete (-25204) after the click already fired; do not stall 2.5-4s or poison axBackoff.
        AXUIElementSetMessagingTimeout(element, usesNativeLauncher ? 1.5 : 1.0)
        let outcome = AXUIElementPerformAction(element, "AXPress" as CFString)
        lastVisit[session] = ProcessInfo.processInfo.systemUptime
        recordPressOutcome(outcome, isAllowConfirm: true)
        if outcome == .success || outcome == .cannotComplete {
            emptyVisitCount.removeValue(forKey: session)
        }
        actionCount &+= 1
        let pressMilliseconds = Int((ProcessInfo.processInfo.systemUptime - now) * 1000)
        onPressMeasured?(action, pressMilliseconds)
        log("Allow \(action) \(session) AXPress=\(outcome.rawValue) press_ms=\(pressMilliseconds)")
        if outcome == .success {
            let rowsSnapshot = latestScannedRows
            if !rowsSnapshot.isEmpty {
                captureDisplayedThoughtAsync(rows: rowsSnapshot, session: session, action: action)
            }
        }
        return true
    }

    static func normalizeThoughtSnippets(_ items: [String], maxChars: Int = 4000) -> String {
        let ignoredExact: Set<String> = [
            "allow", "allow once", "allow always", "allow for this session", "allowed",
            "deny", "denied", "cancel", "continue", "reject", "rejected", "stop", "skip",
            "confirm", "approve", "approved", "decline",
            "允许", "允许一次", "始终允许", "本次会话允许", "已允许", "拒绝", "已拒绝",
            "取消", "继续", "停止", "跳过", "确认", "同意",
            "good response", "bad response", "copy response", "more actions",
            "已收起", "已展开", "collapsed", "expanded",
            "正在深入思考", "正在思考", "深度思考", "思考中", "思考过程",
            "显示思路", "隐藏思路", "查看思路", "收起思路", "展开思路",
            "thinking", "deep thinking", "show thinking", "hide thinking",
            "thought process", "thinking process", "reasoning",
            "working", "loading", "running", "processing",
            "运行命令", "执行命令", "调用工具", "工具调用", "等待确认", "需要确认",
            "run command", "running command", "tool call", "calling tool",
            "waiting for confirmation", "waiting for approval",
            "gemini cloud terminal mesh", "cloud terminal", "desktop commander",
            "整理您的研究步骤", "整理你的研究步骤",
        ]
        let ignoredPrefixes: [String] = [
            "正在核对", "核对你的", "核对您的", "整理你的", "整理您的",
        ]
        let statusSuffixTokens: Set<String> = [
            "允许", "已允许", "允许一次", "始终允许", "拒绝", "已拒绝", "取消", "确认", "等待确认",
            "allow", "allowed", "allow once", "allow always", "deny", "denied",
            "approved", "rejected", "pending", "confirm", "cancelled", "canceled",
        ]
        let trimNoiseChars = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "·•….:。"))

        func isBoilerplate(_ line: String) -> Bool {
            let low = line.lowercased()
            let stripped = low.trimmingCharacters(in: trimNoiseChars)
            if stripped.count < 2 { return true }
            if ignoredExact.contains(low) || ignoredExact.contains(stripped) { return true }
            if ignoredPrefixes.contains(where: { stripped.hasPrefix($0) }) { return true }
            for sep in ["·", "•"] {
                if let range = low.range(of: sep, options: .backwards) {
                    let tail = String(low[range.upperBound...]).trimmingCharacters(in: trimNoiseChars)
                    if statusSuffixTokens.contains(tail) { return true }
                }
            }
            if low.hasPrefix("thought for ") || low.hasPrefix("已思考") || low.hasPrefix("思考了") {
                if low.count <= 24 { return true }
            }
            return false
        }

        var seen: Set<String> = []
        var lines: [String] = []
        var totalChars = 0
        for raw in items {
            for part in raw.components(separatedBy: .newlines) {
                let cleaned = part.trimmingCharacters(in: .whitespacesAndNewlines)
                guard cleaned.count >= 2 else { continue }
                if isBoilerplate(cleaned) { continue }
                if seen.contains(cleaned) { continue }
                seen.insert(cleaned)
                let projected = totalChars + (lines.isEmpty ? 0 : 1) + cleaned.count
                if projected > maxChars {
                    let remaining = maxChars - totalChars - (lines.isEmpty ? 0 : 1)
                    if remaining >= 24 {
                        lines.append(String(cleaned.prefix(remaining)) + "…")
                    }
                    return lines.joined(separator: "\n")
                }
                lines.append(cleaned)
                totalChars = projected
            }
        }
        return lines.joined(separator: "\n")
    }

    private func captureDisplayedThoughtAsync(rows: [AXUIElement], session: String, action: String) {
        guard let callback = onThoughtCaptured, !rows.isEmpty else { return }
        let suffixRows = Array(rows.suffix(4).reversed())
        thoughtCaptureQueue.async { [weak self] in
            guard let self else { return }
            let scanDeadline = ProcessInfo.processInfo.systemUptime + 0.40
            let attrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXValue", "AXChildren"] as CFArray
            var snippets: [String] = []
            var rowSnippets: [[String]] = []
            var totalVisited = 0
            for row in suffixRows {
                guard ProcessInfo.processInfo.systemUptime < scanDeadline else { break }
                var hitUserBoundary = false
                var isCompletedAssistantRow = false
                var collected: [String] = []
                var bfs: [(AXUIElement, Int)] = [(row, 0)]
                var idx = 0
                var visited = 0
                while idx < bfs.count && visited < 120 && ProcessInfo.processInfo.systemUptime < scanDeadline {
                    let (node, depth) = bfs[idx]
                    idx += 1
                    visited += 1
                    totalVisited += 1
                    var raw: CFArray?
                    guard AXUIElementCopyMultipleAttributeValues(node, attrs, [], &raw) == .success,
                          let fields = raw as? [Any], fields.count == 6,
                          let role = fields[0] as? String else { continue }
                    let id = fields[1] as? String ?? ""
                    let title = fields[2] as? String ?? ""
                    let desc = fields[3] as? String ?? ""
                    let val = fields[4] as? String ?? ""

                    if id.contains("userMessage.expandButton") {
                        hitUserBoundary = true
                        break
                    }
                    if id == "copy-button" || id == "thumb-up-unselected" || id == "thumb-down-unselected" {
                        isCompletedAssistantRow = true
                        break
                    }
                    if role == "AXStaticText" {
                        let text = !val.isEmpty ? val : (!desc.isEmpty ? desc : title)
                        if !text.isEmpty { collected.append(text) }
                    }
                    if depth < 10, let kids = fields[5] as? [AXUIElement], !kids.isEmpty {
                        for child in kids.prefix(40) { bfs.append((child, depth + 1)) }
                    }
                }
                if hitUserBoundary { break }
                if !isCompletedAssistantRow && !collected.isEmpty {
                    rowSnippets.append(collected)
                }
            }
            for batch in rowSnippets.reversed() {
                snippets.append(contentsOf: batch)
            }
            let normalized = Self.normalizeThoughtSnippets(snippets)
            guard !normalized.isEmpty else {
                self.log("Thought capture empty \(session) action=\(action) rows=\(suffixRows.count) visited=\(totalVisited)")
                return
            }
            self.log("Thought captured \(session) action=\(action) chars=\(normalized.count)")
            callback(session, action, normalized)
        }
    }

    private var lastRetryDeferLog: TimeInterval = -.infinity
    private var lastSkipAllowOnceLog: [String: TimeInterval] = [:]
    private var lastSplitDropdownAttempt: [String: TimeInterval] = [:]
    private var observedMaxRegTools: Int = 0

    private static func parseDiagnosticTimestamp(_ line: Substring) -> TimeInterval? {
        guard line.count >= 19 else { return nil }
        let idx = line.startIndex
        guard line[line.index(idx, offsetBy: 8)] == "-",
              line[line.index(idx, offsetBy: 15)] == "." else { return nil }
        func digits(_ start: Int, _ len: Int) -> Int? {
            let s = line.index(idx, offsetBy: start)
            let e = line.index(s, offsetBy: len)
            return Int(line[s..<e])
        }
        guard let year = digits(0, 4), let month = digits(4, 2), let day = digits(6, 2),
              let hour = digits(9, 2), let minute = digits(11, 2), let second = digits(13, 2),
              let ms = digits(16, 3) else { return nil }
        var comps = DateComponents()
        comps.calendar = Calendar.current
        comps.timeZone = TimeZone.current
        comps.year = year; comps.month = month; comps.day = day
        comps.hour = hour; comps.minute = minute; comps.second = second
        guard let date = comps.date else { return nil }
        return date.timeIntervalSince1970 + Double(ms) / 1000.0
    }

    private func mcpRetryDeferReason() -> String? {
        let logsURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Caches/com.google.GeminiMacOS/Logs", isDirectory: true)
        let envExpected = ProcessInfo.processInfo.environment["GEMINI_BRIDGE_EXPECTED_MCP_TOOLS"]
            .flatMap { Int($0.trimmingCharacters(in: .whitespaces)) }
            .flatMap { $0 > 0 ? $0 : nil }
        return mcpRetryDeferReason(logsURL: logsURL, now: Date().timeIntervalSince1970, envExpected: envExpected)
    }

    func mcpRetryDeferReason(logsURL: URL, now: TimeInterval, envExpected: Int? = nil) -> String? {
        guard let logURL = DiagnosticLogDiscovery.newestLogURL(in: logsURL),
              let fh = try? FileHandle(forReadingFrom: logURL) else { return nil }
        defer { try? fh.close() }
        let fileSize = (try? fh.seekToEnd()) ?? 0
        let tailOffset = fileSize > 524288 ? fileSize - 524288 : 0
        try? fh.seek(toOffset: tailOffset)
        guard let data = try? fh.readToEnd() else { return nil }
        var text = String(decoding: data, as: UTF8.self)[...]
        if tailOffset > 0, let firstNL = text.firstIndex(of: "\n") {
            text = text[text.index(after: firstNL)...]
        }

        var lastRegStart: TimeInterval = 0
        var lastRegTools: Int = 0
        var maxRegTools: Int = 0
        var lastRegOk: TimeInterval = 0
        var lastErr: TimeInterval = 0

        for line in text.split(separator: "\n") {
            let isReg = line.contains("[RemoteControl] Registering with ")
            let isOk = line.contains("[RemoteControl] Device registered successfully")
            let isErr = line.contains("[RemoteControl] RegisterDevice failed:")
                || line.contains("com.google.iRPC.Error code=14")
                || line.contains("ToolMentionServiceError")
            guard isReg || isOk || isErr else { continue }
            guard let ts = Self.parseDiagnosticTimestamp(line) else { continue }
            if isReg {
                lastRegStart = ts
                if let range = line.range(of: "[RemoteControl] Registering with ") {
                    let after = line[range.upperBound...]
                    let numStr = after.prefix { $0.isNumber }
                    if let n = Int(numStr) {
                        lastRegTools = n
                        if n > maxRegTools { maxRegTools = n }
                    }
                }
            } else if isOk {
                lastRegOk = ts
            } else if isErr {
                lastErr = ts
            }
        }
        if maxRegTools > observedMaxRegTools {
            observedMaxRegTools = maxRegTools
        }

        if lastRegStart > lastRegOk && (now - lastRegStart) < 6.0 {
            return "register_in_flight"
        }
        if lastErr > lastRegOk && (now - lastErr) < 6.0 {
            return "recent_irpc_or_tool_error"
        }
        let expectedCeiling = envExpected ?? (observedMaxRegTools > 0 ? observedMaxRegTools : nil)
        if let ceiling = expectedCeiling, lastRegTools > 0, lastRegTools < ceiling, (now - lastRegStart) < 15.0 {
            return "cold_start_\(lastRegTools)_tools"
        }
        return nil
    }

    private func scanCardForPreferredConfirmation(
        anchor: AXUIElement,
        session: String,
        skipRoles: Set<String>,
        now: TimeInterval
    ) -> (best: (element: AXUIElement, action: String, priority: Int)?, siblingButtons: [String], hasDenySibling: Bool, splitDropdown: AXUIElement?, hasSensitiveExclusion: Bool) {
        var searchRoot: AXUIElement?
        var cursor: AXUIElement = anchor
        let stopContainerRoles: Set<String> = [
            "AXWindow", "AXScrollArea", "AXList", "AXTable", "AXOutline", "AXSplitGroup"
        ]
        for _ in 0..<6 {
            guard let parent = asAXElement(attr(cursor, "AXParent")) else { break }
            let parentRole = label(parent, "AXRole")
            if stopContainerRoles.contains(parentRole) { break }
            searchRoot = parent
            cursor = parent
            if parentRole == "AXRow" { break }
        }
        var siblingButtons: [String] = []
        var best: (element: AXUIElement, action: String, priority: Int)?
        var hasDenySibling = false
        var splitDropdown: AXUIElement?
        var hasSensitiveExclusion = false
        guard let rootNode = searchRoot else { return (nil, siblingButtons, false, nil, false) }
        let cardAttrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXEnabled", "AXChildren", "AXValue"] as CFArray
        let cardDeadline = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 1.2 : 0.45)
        var bfs: [(AXUIElement, Int)] = [(rootNode, 0)]
        var bfsIdx = 0
        var visitedCard = 0
        while bfsIdx < bfs.count && visitedCard < 120
                && ProcessInfo.processInfo.systemUptime < cardDeadline
                && !interrupted() {
            let (node, depth) = bfs[bfsIdx]
            bfsIdx += 1
            visitedCard += 1
            if CFEqual(node, anchor) { continue }
            var sibRaw: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(node, cardAttrs, [], &sibRaw) == .success,
                  let sibFields = sibRaw as? [Any], sibFields.count == 7,
                  let sibRole = sibFields[0] as? String else { continue }
            let sibTitle = sibFields[2] as? String ?? ""
            let sibDesc = sibFields[3] as? String ?? ""
            let sibVal = sibFields[6] as? String ?? ""
            if sibRole == "AXStaticText" || sibRole == "AXHeading" {
                if !hasSensitiveExclusion && rules.hasSensitiveCardExclusion(texts: [sibTitle, sibDesc, sibVal]) {
                    hasSensitiveExclusion = true
                }
            } else if sibRole == "AXButton" || sibRole == "AXMenuButton" || sibRole == "AXPopUpButton" {
                let sibID = sibFields[1] as? String ?? ""
                let sibEnabled = sibFields[4] as? Bool
                if !hasSensitiveExclusion && rules.hasSensitiveCardExclusion(texts: [sibTitle, sibDesc]) {
                    hasSensitiveExclusion = true
                }
                if siblingButtons.count < 8 {
                    let summary = "\(sibRole)(id=\(sibID),t=\(sibTitle),d=\(sibDesc))"
                    siblingButtons.append(summary)
                }
                if sibRole == "AXButton" && rules.isDenyCardButton(title: sibTitle, description: sibDesc, identifier: sibID) {
                    hasDenySibling = true
                }
                if splitDropdown == nil && rules.isSplitDropdownButton(title: sibTitle, description: sibDesc, identifier: sibID, enabled: sibEnabled) {
                    splitDropdown = node
                }
                if sibRole == "AXButton",
                   let sibAction = rules.action(title: sibTitle, description: sibDesc,
                                                identifier: sibID, enabled: sibEnabled) {
                    let sibKey = "\(session)|\(sibAction)"
                    if now - (lastPress[sibKey] ?? -.infinity) < 0.6 { continue }
                    let sibPriority = ConfirmationRules.actionPriority(sibAction)
                    if best == nil || sibPriority > best!.priority {
                        best = (node, sibAction, sibPriority)
                    }
                }
            } else if depth < 6, !skipRoles.contains(sibRole),
                      let sibChildren = sibFields[5] as? [AXUIElement], !sibChildren.isEmpty {
                for child in sibChildren.prefix(20) {
                    bfs.append((child, depth + 1))
                }
            }
        }
        return (best, siblingButtons, hasDenySibling, splitDropdown, hasSensitiveExclusion)
    }

    private func pressPreferredFromSplitDropdown(
        dropdown: AXUIElement,
        session: String,
        window: AXUIElement,
        outline: AXUIElement,
        expectedTitle: String,
        hasSensitiveExclusion: Bool = false
    ) -> Bool {
        guard !hasSensitiveExclusion else { return false }
        let now = ProcessInfo.processInfo.systemUptime
        if lastSplitDropdownAttempt.count > 64 {
            lastSplitDropdownAttempt = lastSplitDropdownAttempt.filter { now - $0.value < 300 }
        }
        guard now - (lastSplitDropdownAttempt[session] ?? -.infinity) >= 4.0, !interrupted() else {
            return false
        }
        guard windowMatchesTarget(window, outline: outline, session: session, expectedTitle: expectedTitle) else {
            return false
        }
        lastSplitDropdownAttempt[session] = now
        AXUIElementSetMessagingTimeout(dropdown, usesNativeLauncher ? 3.0 : 1.5)
        var openOutcome = AXUIElementPerformAction(dropdown, "AXPress" as CFString)
        if openOutcome == .actionUnsupported || openOutcome == .attributeUnsupported {
            openOutcome = AXUIElementPerformAction(dropdown, "AXShowMenu" as CFString)
        }
        guard openOutcome == .success || openOutcome == .attributeUnsupported || openOutcome == .cannotComplete else {
            return false
        }
        let menuAttrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXEnabled", "AXChildren"] as CFArray
        let skipMenuSubtrees: Set<String> = ["AXOutline", "AXTable", "AXList", "AXWebArea", "AXToolbar", "AXMenuBar", "AXRow"]
        let searchDeadline = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 0.65 : 0.45)
        var discoveredMenus: [AXUIElement] = []
        while ProcessInfo.processInfo.systemUptime < searchDeadline && !interrupted() {
            Thread.sleep(forTimeInterval: 0.06)
            var roots: [AXUIElement] = [dropdown, window]
            if let app = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first {
                let appRoot = AXUIElementCreateApplication(app.processIdentifier)
                if let appChildren = attr(appRoot, "AXChildren") as? [AXUIElement] {
                    for child in appChildren {
                        let role = label(child, "AXRole")
                        guard role == "AXMenu" || role == "AXPopover" else { continue }
                        let ownedByWindow = asAXElement(attr(child, "AXWindow")).map { CFEqual($0, window) } == true
                        let ownedByParent = asAXElement(attr(child, "AXParent")).map {
                            CFEqual($0, dropdown) || CFEqual($0, window)
                        } == true
                        if ownedByWindow || ownedByParent {
                            roots.append(child)
                        }
                    }
                }
            }
            var best: (element: AXUIElement, action: String, priority: Int)?
            var bfs: [(AXUIElement, Int, Bool)] = roots.map { ($0, 0, false) }
            var idx = 0
            var visited = 0
            while idx < bfs.count && visited < 180 && ProcessInfo.processInfo.systemUptime < searchDeadline && !interrupted() {
                let (node, depth, inMenu) = bfs[idx]
                idx += 1
                visited += 1
                var raw: CFArray?
                guard AXUIElementCopyMultipleAttributeValues(node, menuAttrs, [], &raw) == .success,
                      let fields = raw as? [Any], fields.count == 6,
                      let role = fields[0] as? String else { continue }
                if !inMenu && skipMenuSubtrees.contains(role) { continue }
                let isMenuContainer = role == "AXMenu" || role == "AXPopover"
                if isMenuContainer && discoveredMenus.count < 4
                    && !discoveredMenus.contains(where: { CFEqual($0, node) }) {
                    discoveredMenus.append(node)
                }
                let nowInMenu = inMenu || isMenuContainer
                if nowInMenu && (role == "AXMenuItem" || role == "AXButton") {
                    let id = fields[1] as? String ?? ""
                    let title = fields[2] as? String ?? ""
                    let desc = fields[3] as? String ?? ""
                    let enabled = fields[4] as? Bool
                    if rules.hasSensitiveCardExclusion(texts: [title, desc]) {
                        continue
                    }
                    if let act = rules.action(title: title, description: desc, identifier: id, enabled: enabled) {
                        let prio = ConfirmationRules.actionPriority(act)
                        if prio >= 3 && (best == nil || prio > best!.priority) {
                            best = (node, act, prio)
                            if prio >= 4 { break }
                        }
                    }
                }
                if depth < 5, let kids = fields[5] as? [AXUIElement], !kids.isEmpty {
                    let allowGroupDescent = depth < 3 && (role == "AXGroup" || role == "AXScrollArea" || role == "AXSplitGroup")
                    let shouldDescend = nowInMenu || role == "AXWindow" || role == "AXButton" || role == "AXMenuButton" || role == "AXPopUpButton" || allowGroupDescent
                    if shouldDescend {
                        for child in kids.prefix(25) {
                            bfs.append((child, depth + 1, nowInMenu))
                        }
                    }
                }
            }
            if let chosen = best {
                guard windowMatchesTarget(window, outline: outline, session: session, expectedTitle: expectedTitle),
                      !interrupted() else {
                    break
                }
                lastPress["\(session)|\(chosen.action)"] = ProcessInfo.processInfo.systemUptime
                lastConfirmationSession = session
                AXUIElementSetMessagingTimeout(chosen.element, usesNativeLauncher ? 1.5 : 1.0)
                let outcome = AXUIElementPerformAction(chosen.element, "AXPress" as CFString)
                lastVisit[session] = ProcessInfo.processInfo.systemUptime
                recordPressOutcome(outcome, isAllowConfirm: true)
                if outcome == .success { emptyVisitCount.removeValue(forKey: session) }
                actionCount &+= 1
                let pressMilliseconds = Int((ProcessInfo.processInfo.systemUptime - now) * 1000)
                onPressMeasured?(chosen.action, pressMilliseconds)
                log("Allow \(chosen.action) \(session) via=split_dropdown AXPress=\(outcome.rawValue) press_ms=\(pressMilliseconds)")
                return true
            }
        }
        // Best-effort dismissal so a newly opened NSMenu/AXPopover never stays stuck open blocking AX IPC.
        for menu in discoveredMenus {
            AXUIElementSetMessagingTimeout(menu, 1.0)
            _ = AXUIElementPerformAction(menu, "AXCancel" as CFString)
        }
        if discoveredMenus.isEmpty {
            AXUIElementSetMessagingTimeout(dropdown, 1.0)
            _ = AXUIElementPerformAction(dropdown, "AXCancel" as CFString)
        }
        if openOutcome == .cannotComplete {
            recordAXTimeout(reason: "AXPress_split_open=-25204")
        }
        return false
    }

    private func pressConfirmation(in scan: inout Scan, window: AXUIElement, outline: AXUIElement, until: TimeInterval,
                                   recentOnly: Bool, expectedTitle: String = "", checkSheet: Bool = true) -> Bool {
        let skipRoles: Set<String> = [
            "AXOutline", "AXColumn", "AXMenu", "AXPopover", "AXSheet", "AXDialog",
            "AXToolbar", "AXMenuBar", "AXStaticText", "AXImage", "AXTextArea",
            "AXScrollBar", "AXSplitter", "AXHeading", "AXLink", "AXWebArea"
        ]
        let attrs = ["AXRole", "AXIdentifier", "AXTitle", "AXDescription", "AXEnabled", "AXChildren"] as CFArray
        var bestCandidate: (element: AXUIElement, action: String, priority: Int)?
        var scanUntil = until
        while !interrupted(), ProcessInfo.processInfo.systemUptime < scanUntil,
              let (item, parentFailedTurn) = scan.pending.popLast() {
            var result: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(item, attrs, [], &result) == .success,
                  let fields = result as? [Any], fields.count == 6, let role = fields[0] as? String else { continue }
            guard !skipRoles.contains(role) else { continue }
            let identifier = fields[1] as? String ?? ""
            let inFailedTurn = parentFailedTurn || identifier == ConfirmationRules.failedTurnID
            if role == "AXButton" {
                let title = fields[2] as? String ?? ""
                let description = fields[3] as? String ?? ""
                let enabled = fields[4] as? Bool
                let retry = rules.isNativeRetry(identifier: identifier, title: title, description: description,
                                                inFailedTurn: inFailedTurn, enabled: enabled)
                let now = ProcessInfo.processInfo.systemUptime
                if let action = retry ? "重试" : rules.action(title: title, description: description,
                                                             identifier: identifier, enabled: enabled) {
                    let key = "\(scan.session)|\(action)"
                    if now - (lastPress[key] ?? -.infinity) < (retry ? 5 : 0.6) { continue }
                    if retry && trackedSessions(recoveryOnly: true).contains(scan.session) { continue }
                    if retry, let deferReason = mcpRetryDeferReason() {
                        if now - lastRetryDeferLog >= 5.0 {
                            lastRetryDeferLog = now
                            log("Allow defer_retry \(scan.session) reason=\(deferReason)")
                        }
                        continue
                    }
                    let priority = ConfirmationRules.actionPriority(action)
                    let cardScan = scanCardForPreferredConfirmation(
                        anchor: item, session: scan.session, skipRoles: skipRoles, now: now
                    )
                    if cardScan.hasSensitiveExclusion {
                        continue
                    }
                    if priority >= 4 || action == "继续" || action == "重试" {
                        return performConfirmationPress(element: item, action: action, session: scan.session,
                                                        window: window, outline: outline,
                                                        expectedTitle: expectedTitle, checkSheet: checkSheet)
                    }
                    // For "允许在此对话中使用" (priority 3) or "允许" (priority 2), prefer a higher-priority option
                    // discovered in the enclosing card ("始终允许"=4 > "允许在此对话中使用"=3 > "允许"=2).
                    if let preferred = cardScan.best, preferred.priority >= 4 {
                        return performConfirmationPress(element: preferred.element, action: preferred.action,
                                                        session: scan.session, window: window, outline: outline,
                                                        expectedTitle: expectedTitle, checkSheet: checkSheet)
                    }
                    if let preferred = cardScan.best, preferred.priority > priority {
                        if bestCandidate == nil || preferred.priority > bestCandidate!.priority {
                            bestCandidate = preferred
                            scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                        }
                    } else if bestCandidate == nil || priority > bestCandidate!.priority {
                        bestCandidate = (item, action, priority)
                        scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                    }
                } else if rules.isAllowOnceAnchor(title: title, description: description,
                                                  identifier: identifier, enabled: enabled) {
                    // Never click "允许一次" — use it only as a read-only anchor to locate
                    // "始终允许" (4), "允许在此对话中使用" (3), or "允许" (2) within the enclosing card,
                    // or expand a split-button dropdown ("更多授权选项") to select P4/P3.
                    let cardScan = scanCardForPreferredConfirmation(
                        anchor: item, session: scan.session, skipRoles: skipRoles, now: now
                    )
                    if cardScan.hasSensitiveExclusion {
                        continue
                    }
                    if let preferred = cardScan.best {
                        if preferred.priority >= 4 {
                            return performConfirmationPress(element: preferred.element, action: preferred.action,
                                                            session: scan.session, window: window, outline: outline,
                                                            expectedTitle: expectedTitle, checkSheet: checkSheet)
                        }
                        if bestCandidate == nil || preferred.priority > bestCandidate!.priority {
                            bestCandidate = preferred
                        }
                    } else if let dropdown = cardScan.splitDropdown,
                              pressPreferredFromSplitDropdown(dropdown: dropdown, session: scan.session,
                                                              window: window, outline: outline,
                                                              expectedTitle: expectedTitle,
                                                              hasSensitiveExclusion: cardScan.hasSensitiveExclusion) {
                        return true
                    } else if now - (lastSkipAllowOnceLog[scan.session] ?? -.infinity) >= 30.0 {
                        lastSkipAllowOnceLog[scan.session] = now
                        let summary = cardScan.siblingButtons.isEmpty ? "none" : cardScan.siblingButtons.joined(separator: "; ")
                        log("Allow skipped_allow_once \(scan.session) buttons=\(summary)")
                    }
                } else if rules.isPlainAllowCandidate(title: title, description: description,
                                                      identifier: identifier, enabled: enabled) {
                    // Gemini 1.156+ plain "允许"/"Allow" button without shortcut suffix or explicit AXIdentifier:
                    // accept only when the enclosing card also contains a paired Deny/"不允许"/"取消" button.
                    let key = "\(scan.session)|允许"
                    if now - (lastPress[key] ?? -.infinity) >= 0.6 {
                        let cardScan = scanCardForPreferredConfirmation(
                            anchor: item, session: scan.session, skipRoles: skipRoles, now: now
                        )
                        if cardScan.hasSensitiveExclusion {
                            continue
                        }
                        if let preferred = cardScan.best, preferred.priority >= 4 {
                            return performConfirmationPress(element: preferred.element, action: preferred.action,
                                                            session: scan.session, window: window, outline: outline,
                                                            expectedTitle: expectedTitle, checkSheet: checkSheet)
                        }
                        if let preferred = cardScan.best, preferred.priority > 2 {
                            if bestCandidate == nil || preferred.priority > bestCandidate!.priority {
                                bestCandidate = preferred
                                scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                            }
                        } else if cardScan.hasDenySibling {
                            if bestCandidate == nil || 2 > bestCandidate!.priority {
                                bestCandidate = (item, "允许", 2)
                                scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                            }
                        }
                    }
                } else if rules.isPlainContinueCandidate(title: title, description: description,
                                                         identifier: identifier, enabled: enabled) {
                    // Plain "继续"/"Continue"/"Resume" button without shortcut suffix or explicit AXIdentifier:
                    // accept only when the enclosing card also contains a paired Deny/Cancel/Not-now button
                    // and does NOT contain payment/wallet/shopping/age-verification consent terms.
                    let key = "\(scan.session)|继续"
                    if now - (lastPress[key] ?? -.infinity) >= 0.6 {
                        let cardScan = scanCardForPreferredConfirmation(
                            anchor: item, session: scan.session, skipRoles: skipRoles, now: now
                        )
                        if cardScan.hasSensitiveExclusion {
                            continue
                        }
                        if let preferred = cardScan.best, preferred.priority >= 4 {
                            return performConfirmationPress(element: preferred.element, action: preferred.action,
                                                            session: scan.session, window: window, outline: outline,
                                                            expectedTitle: expectedTitle, checkSheet: checkSheet)
                        }
                        if let preferred = cardScan.best, preferred.priority > 2 {
                            if bestCandidate == nil || preferred.priority > bestCandidate!.priority {
                                bestCandidate = preferred
                                scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                            }
                        } else if cardScan.hasDenySibling {
                            if bestCandidate == nil || 2 > bestCandidate!.priority {
                                bestCandidate = (item, "继续", 2)
                                scanUntil = max(scanUntil, now + (usesNativeLauncher ? 0.35 : 0.15))
                            }
                        }
                    }
                }
                continue
            }
            if let children = fields[5] as? [AXUIElement], !children.isEmpty {
                let ordered = recentOnly ? Array(children.suffix(24)) : Array(children.suffix(400))
                scan.pending.append(contentsOf: ordered.map { ($0, inFailedTurn) })
            }
        }
        if let candidate = bestCandidate {
            return performConfirmationPress(element: candidate.element, action: candidate.action, session: scan.session,
                                            window: window, outline: outline,
                                            expectedTitle: expectedTitle, checkSheet: checkSheet)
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

    private func incrementEmptyVisit(for id: String) {
        let cap = canonicalConversationID(id).map { trackedSessions().contains($0) } == true ? 3 : 6
        emptyVisitCount[id] = min(cap, (emptyVisitCount[id] ?? 0) + 1)
    }

    private func hasUnsentDraftOrDialog(_ window: AXUIElement, moving: Bool = false) -> Bool {
        let until = ProcessInfo.processInfo.systemUptime + 0.5
        if windowHasSheet(window, until: until) { return true }
        var pending = [window]
        while let item = pending.popLast() {
            guard !interrupted() else { return true }
            if ProcessInfo.processInfo.systemUptime >= until { return moving }
            var result: CFArray?
            guard AXUIElementCopyMultipleAttributeValues(item, ["AXRole", "AXChildren"] as CFArray, [], &result) == .success,
                  let values = result as? [Any], values.count == 2, let role = values.first as? String else {
                if moving { return true }
                continue
            }
            if moving && role == "AXTextArea" && !readComposerDraftState(item, retries: 0).isBlank { return true }
            if ["AXSheet", "AXDialog", "AXMenu", "AXPopover"].contains(role) { return true }
            if !["AXOutline", "AXRow", "AXColumn", "AXTable", "AXToolbar", "AXMenuBar"].contains(role),
               let children = values[1] as? [AXUIElement] {
                pending.append(contentsOf: children)
            }
        }
        return false
    }

    private func inspectSidebar(in outline: AXUIElement, window: AXUIElement) -> (flagged: [Button], entries: [String: SidebarEntry], buttons: [String: Button], completedAll: Bool) {
        let rows = (attr(outline, "AXVisibleRows") ?? attr(outline, "AXRows")) as? [AXUIElement] ?? []
        guard !rows.isEmpty else { return ([], [:], [:], false) }
        var offset = rowOffsets[window, default: 0] % rows.count
        let until = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 1.20 : 0.40)
        var candidates: [Button] = []
        var entries: [String: SidebarEntry] = [:]
        var buttons: [String: Button] = [:]
        var inspectedCount = 0
        for _ in rows.indices {
            guard !interrupted(), ProcessInfo.processInfo.systemUptime < until else { break }
            let row = rows[offset]
            offset = (offset + 1) % rows.count
            inspectedCount += 1
            if let button = task(in: row) {
                let status = SidebarTaskStatus(description: button.description)
                entries[button.id] = SidebarEntry(
                    id: button.id, status: status, selected: button.selected == true,
                    title: button.title, description: button.description
                )
                buttons[button.id] = button
                if button.selected != true, button.enabled != false,
                   [button.description, button.title].contains(where: rules.needsAttentionOrFailed) {
                    candidates.append(button)
                }
            }
        }
        rowOffsets[window] = offset
        return (candidates, entries, buttons, inspectedCount == rows.count)
    }

    private func windowMatchesSelection(_ window: AXUIElement, _ selected: Button) -> Bool {
        guard usesNativeLauncher else { return true }
        let title = normalizedWindowTitle(label(window))
        let name = normalizedSidebarTitle(selected.description.isEmpty ? selected.title : selected.description)
        return !title.isEmpty && title == name
    }

    private func switchToFlagged(in outline: AXUIElement, window: AXUIElement,
                                 candidates: [Button], geminiActive: Bool) -> Bool {
        guard pendingSwitch == nil, !candidates.isEmpty else { return false }
        let now = ProcessInfo.processInfo.systemUptime
        let tracked = trackedSessions()
        if lastVisit.count > 128 {
            lastVisit = lastVisit.filter { now - $0.value < 300 }
            emptyVisitCount = emptyVisitCount.filter { lastVisit[$0.key] != nil }
        }
        let ready = candidates.filter {
            let isTracked = tracked.contains($0.id)
            return maySwitchForConfirmation(tracked: isTracked, trackedOnly: usesNativeLauncher,
                                            misses: emptyVisitCount[$0.id] ?? 0,
                                            elapsed: now - (lastVisit[$0.id] ?? -.infinity),
                                            retry: rules.retrySeconds,
                                            maxDelay: isTracked ? 4.0 : 300)
        }
        guard !ready.isEmpty else { return false }
        guard let candidate = ready.min(by: { first, second in
            let firstVisit = lastVisit[first.id] ?? -.infinity
            let secondVisit = lastVisit[second.id] ?? -.infinity
            if firstVisit == secondVisit { return tracked.contains(first.id) && !tracked.contains(second.id) }
            return firstVisit < secondVisit
        }), !interrupted() else {
            return false
        }
        if geminiActive {
            guard !hasUnsentDraftOrDialog(window) else { return false }
        } else {
            guard !windowHasSheet(window, until: ProcessInfo.processInfo.systemUptime + 0.15) else { return false }
        }
        guard let verified = Button(candidate.element), verified.id == candidate.id, verified.enabled != false,
              verified.selected != true, [verified.description, verified.title].contains(where: rules.needsAttentionOrFailed) else {
            return false
        }
        let expectedTitle = normalizedSidebarTitle(verified.description.isEmpty ? verified.title : verified.description)
        let started = ProcessInfo.processInfo.systemUptime
        let outcome = AXUIElementPerformAction(candidate.element, "AXPress" as CFString)
        let afterPress = ProcessInfo.processInfo.systemUptime
        recordPressOutcome(outcome, isAllowConfirm: false)
        let switchProtection = usesNativeLauncher ? max(rules.switchSeconds, 8.0) : rules.switchSeconds
        pendingSwitch = (window, candidate.id, expectedTitle, started, afterPress + switchProtection)
        log("Allow switch \(candidate.id) AXPress=\(outcome.rawValue)")
        if outcome == .cannotComplete {
            pendingSwitch = nil
            lastVisit[candidate.id] = afterPress
            recordAXTimeout(reason: "AXPress_switch=-25204")
            return true
        }
        // SwiftUI sidebar conversation buttons routinely return .attributeUnsupported (-25205)
        // from AXPress even when the selection actually succeeds; fall through to confirmSwitch.
        Thread.sleep(forTimeInterval: usesNativeLauncher ? 0.18 : 0.03)
        let fastDeadline = afterPress + min(usesNativeLauncher ? 2.5 : 1.8, switchProtection)
        let pollStep: TimeInterval = usesNativeLauncher ? 0.12 : 0.025
        let fallbackPollIndex = usesNativeLauncher ? 10 : 3
        var pollIndex = 0
        var confirmed = false
        var retriedFallback = false
        while !interrupted(), ProcessInfo.processInfo.systemUptime < fastDeadline {
            let currentSession: String? = (expectedTitle.isEmpty || pollIndex % 4 == 3)
                ? selectedButton(in: outline)?.id : nil
            if confirmSwitch(session: currentSession, window: window) {
                confirmed = true
                let pressed = waitAndPressConfirmation(in: window, outline: outline, session: candidate.id,
                                                       expectedTitle: expectedTitle)
                if !pressed && !interrupted() {
                    incrementEmptyVisit(for: candidate.id)
                }
                break
            }
            if !retriedFallback && pollIndex == fallbackPollIndex &&
                (outcome == .attributeUnsupported || outcome == .actionUnsupported) &&
                selectedButton(in: outline)?.id != candidate.id {
                retriedFallback = true
                _ = AXUIElementPerformAction(candidate.element, "AXScrollToVisible" as CFString)
                _ = AXUIElementSetAttributeValue(candidate.element, "AXSelected" as CFString, kCFBooleanTrue)
                _ = AXUIElementPerformAction(candidate.element, "AXPress" as CFString)
            }
            pollIndex += 1
            Thread.sleep(forTimeInterval: pollStep)
        }
        if !confirmed && !interrupted() {
            let now = ProcessInfo.processInfo.systemUptime
            if now >= afterPress + switchProtection {
                pendingSwitch = nil
                lastVisit[candidate.id] = now
                incrementEmptyVisit(for: candidate.id)
            }
        }
        return true
    }

    private func confirmSwitch(session: String?, window: AXUIElement) -> Bool {
        guard let pending = pendingSwitch else { return false }
        let matchedBySelection = session == pending.id
        let matchedByTitle = session == nil && !pending.expectedTitle.isEmpty &&
            normalizedWindowTitle(label(window)) == pending.expectedTitle
        guard matchedBySelection || matchedByTitle else { return false }
        let milliseconds = Int((ProcessInfo.processInfo.systemUptime - pending.started) * 1000)
        log("Allow selected \(pending.id) switch_ms=\(milliseconds)\(matchedByTitle ? " via=title" : "")")
        pendingSwitch = nil
        return true
    }

    private func selectGeminiApplication(_ apps: [NSRunningApplication], target: AgentDisplayTarget?) -> NSRunningApplication? {
        guard apps.count > 1, let target else { return apps.first }
        let main = CGDisplayBounds(CGMainDisplayID())
        for app in apps {
            let root = AXUIElementCreateApplication(app.processIdentifier)
            AXUIElementSetMessagingTimeout(root, usesNativeLauncher ? 1.5 : 0.8)
            var rawWindows: CFTypeRef?
            guard AXUIElementCopyAttributeValue(root, "AXWindows" as CFString, &rawWindows) == .success,
                  let windows = rawWindows as? [AXUIElement] else { continue }
            for window in windows {
                guard let frame = Self.axWindowFrame(window) else { continue }
                let center = CGPoint(x: frame.midX, y: frame.midY)
                if main.contains(center) && !target.frame.contains(center) {
                    return app
                }
            }
        }
        return apps.first
    }

    private static func windowOnAnyActiveDisplay(_ frame: CGRect) -> Bool {
        var count: UInt32 = 0
        guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else { return false }
        var ids = Array(repeating: CGDirectDisplayID(0), count: Int(count))
        guard CGGetActiveDisplayList(count, &ids, &count) == .success else { return false }
        let center = CGPoint(x: frame.midX, y: frame.midY)
        return ids.contains { CGDisplayBounds($0).contains(center) }
    }

    @discardableResult
    func scanCycle(priority: Int32, suppressIdlePark: Bool = false, parkDirective: WindowParkDirective? = nil) -> SidebarSnapshot {
        let entryUptime = ProcessInfo.processInfo.systemUptime
        if let pending = pendingSwitch, entryUptime >= pending.deadline {
            pendingSwitch = nil
        }
        if let heldSince = priorityLockHeldSince, entryUptime - heldSince >= maxPriorityHoldSeconds {
            log("Allow force_release_priority_lock held_s=\(String(format: "%.2f", entryUptime - heldSince))")
            pendingSwitch = nil
            releasePriorityLock(priority)
        }
        var holdsPriority = false
        lastDiskInterruptCheck = 0
        pruneExpiredPinsIfNeeded()
        guard !interrupted() else {
            if priorityLockHeldSince != nil { releasePriorityLock(priority) }
            return .transientSkip
        }
        let display = agentDisplay
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID)
        guard let app = selectGeminiApplication(apps, target: agentDisplay?.target) else {
            if let display, let target = display.target {
                display.report(target, "等待 Gemini 启动", onDisplay: false, safeToRemove: true)
            }
            if priorityLockHeldSince != nil { releasePriorityLock(priority) }
            return .empty
        }
        let lock = open(support.appendingPathComponent("helper.lock").path, O_CREAT | O_WRONLY | O_NOFOLLOW,
                        S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard lock >= 0 else {
            if priorityLockHeldSince != nil { releasePriorityLock(priority) }
            return .transientSkip
        }
        defer { close(lock) }
        guard flock(priority, LOCK_EX | LOCK_NB) == 0 else { return .transientSkip }
        holdsPriority = true
        if priorityLockHeldSince == nil {
            priorityLockHeldSince = ProcessInfo.processInfo.systemUptime
        }
        defer {
            let exitUptime = ProcessInfo.processInfo.systemUptime
            if let pending = pendingSwitch, exitUptime >= pending.deadline {
                pendingSwitch = nil
            }
            if let heldSince = priorityLockHeldSince, exitUptime - heldSince >= maxPriorityHoldSeconds {
                log("Allow force_release_priority_lock held_s=\(String(format: "%.2f", exitUptime - heldSince))")
                pendingSwitch = nil
            }
            if holdsPriority && (pendingSwitch == nil || interrupted()) {
                releasePriorityLock(priority)
            }
        }
        guard flock(lock, LOCK_EX | LOCK_NB) == 0 else {
            return .transientSkip
        }
        guard !interrupted() else { return .transientSkip }
        let scanStarted = ProcessInfo.processInfo.systemUptime
        let timeoutsBefore = axConsecutiveTimeouts
        // Fast path during pendingSwitch: probe pending.window directly instead of AXWindows on root,
        // avoiding cascading exponential ax_backoff while SwiftUI finishes rendering the switched session.
        if let pending = pendingSwitch {
            AXUIElementSetMessagingTimeout(pending.window, usesNativeLauncher ? 2.5 : 0.8)
            if confirmSwitch(session: nil, window: pending.window) {
                recordAXHealthy()
                if let outline = sidebar(in: pending.window) {
                    let pressed = waitAndPressConfirmation(in: pending.window, outline: outline,
                                                           session: pending.id, expectedTitle: pending.expectedTitle)
                    if !pressed && !interrupted() {
                        incrementEmptyVisit(for: pending.id)
                    }
                }
                return .transientSkip
            }
            if ProcessInfo.processInfo.systemUptime < pending.deadline {
                return .transientSkip
            }
            lastVisit[pending.id] = ProcessInfo.processInfo.systemUptime
            incrementEmptyVisit(for: pending.id)
            pendingSwitch = nil
        }
        let root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, usesNativeLauncher ? 3.5 : 1.0)
        var rawWindows: CFTypeRef?
        let windowsErr = AXUIElementCopyAttributeValue(root, "AXWindows" as CFString, &rawWindows)
        if windowsErr == .apiDisabled {
            TCCPermissionCache.shared.invalidateAX()
            pendingSwitch = nil
            return .transientSkip
        }
        if windowsErr == .cannotComplete {
            if let pending = pendingSwitch, ProcessInfo.processInfo.systemUptime >= pending.deadline {
                pendingSwitch = nil
            }
            recordAXTimeout(reason: "AXWindows=-25204")
            return .transientSkip
        }
        guard windowsErr == .success, let windows = rawWindows as? [AXUIElement] else {
            pendingSwitch = nil
            return .transientSkip
        }
        if windows.isEmpty {
            if let display, let target = display.target {
                display.report(target, "等待 Gemini 窗口", onDisplay: false, safeToRemove: !app.isActive)
            }
            pendingSwitch = nil
            return .empty
        }
        if windows.count == 1, let window = windows.first, isGeminiLoginWindow(window) {
            // Login is an intentional manual interaction. Keep it on the user's
            // screen, and never count it as a private-display-ready main window.
            if let display, let target = display.target, let frame = Self.axWindowFrame(window) {
                let onDisplay = windowOnDisplay(windowFrame: frame, displayFrame: target.frame)
                display.report(target, "Gemini 需要登录，完成登录后自动移入虚拟屏", onDisplay: false,
                               safeToRemove: !onDisplay && !app.isActive)
            }
            pendingSwitch = nil
            return .empty
        }
        guard !windows.contains(where: { label($0, "AXIdentifier") == "open-panel" }) else {
            pendingSwitch = nil
            return .transientSkip
        }
        lastFallbackScan = lastFallbackScan.filter { windows.contains($0.key) }
        rowOffsets = rowOffsets.filter { windows.contains($0.key) }
        cachedSidebars = cachedSidebars.filter { windows.contains($0.key) }
        cachedMessageContainers = cachedMessageContainers.filter { windows.contains($0.key) }
        if let pending = pendingSwitch, !windows.contains(pending.window) { pendingSwitch = nil }
        var combinedEntries: [String: SidebarEntry] = [:]
        var activeSelectedID: String?
        var parkedTo: String?
        var sawSidebar = false
        var allWindowsFullyInspected = true
        let effectiveParkDirective = parkDirective ?? (
            suppressIdlePark
                ? .suppress(reason: "suppressed")
                : .streamingDefault(cooldown: rules.idleParkCooldownSeconds)
        )
        for window in windows {
            guard !interrupted() else {
                allWindowsFullyInspected = false
                break
            }
            guard let outline = sidebar(in: window) else {
                if let display, let target = display.target,
                   isCompactGeminiWindow(window) {
                    updateVirtualDisplayPin(for: window, app: app, root: root, display: display, target: target)
                }
                allWindowsFullyInspected = false
                continue
            }
            if windows.count == 1, let display, let target = display.target {
                updateVirtualDisplayPin(for: window, app: app, root: root, display: display, target: target)
            }
            sawSidebar = true
            let selected = selectedButton(in: outline)
            let session = selected?.id
            let selectedTitle = selected.map {
                normalizedSidebarTitle($0.description.isEmpty ? $0.title : $0.description)
            } ?? ""
            if activeSelectedID == nil { activeSelectedID = session }
            var selectedStatus = selected.map { SidebarTaskStatus(description: $0.description) } ?? .unlabelled
            if let selected {
                combinedEntries[selected.id] = SidebarEntry(
                    id: selected.id, status: selectedStatus, selected: true,
                    title: selected.title, description: selected.description
                )
            }
            if let pending = pendingSwitch {
                guard window == pending.window else {
                    allWindowsFullyInspected = false
                    continue
                }
                let now = ProcessInfo.processInfo.systemUptime
                if confirmSwitch(session: session, window: window) {
                    let pressed = waitAndPressConfirmation(in: window, outline: outline, session: pending.id,
                                                           expectedTitle: pending.expectedTitle)
                    if !pressed && !interrupted() {
                        incrementEmptyVisit(for: pending.id)
                    }
                    allWindowsFullyInspected = false
                    break
                }
                guard now >= pending.deadline else {
                    allWindowsFullyInspected = false
                    continue
                }
                pendingSwitch = nil
            }
            let rotate = session != nil && session == lastConfirmationSession
            if !rotate, let session, (selectedStatus == .attention || selectedStatus == .failed) {
                if scanConfirmation(in: window, outline: outline, session: session,
                                    status: selectedStatus, force: false, expectedTitle: selectedTitle) {
                    allWindowsFullyInspected = false
                    break
                }
            }
            let inspected = inspectSidebar(in: outline, window: window)
            if !inspected.completedAll {
                allWindowsFullyInspected = false
            }
            for (key, value) in inspected.entries where combinedEntries[key] == nil {
                combinedEntries[key] = value
            }
            if let session, let entry = combinedEntries[session] {
                selectedStatus = entry.status
            }
            if rotate && switchToFlagged(in: outline, window: window, candidates: inspected.flagged, geminiActive: app.isActive) {
                break
            }
            if let session, (rotate || (selectedStatus != .attention && selectedStatus != .failed)) {
                if scanConfirmation(in: window, outline: outline, session: session,
                                    status: selectedStatus, force: false, expectedTitle: selectedTitle) {
                    break
                }
            }
            if !rotate && switchToFlagged(in: outline, window: window, candidates: inspected.flagged, geminiActive: app.isActive) {
                break
            }
            if rules.idleParkEnabled, effectiveParkDirective.allowPark, !app.isActive, pendingSwitch == nil, inspected.flagged.isEmpty,
               let currentSession = session, selectedStatus != .attention, selectedStatus != .failed,
               (!effectiveParkDirective.requireStreamingOnly || selectedStatus == .running) {
                let now = ProcessInfo.processInfo.systemUptime
                let minParkInterval = effectiveParkDirective.cooldownSeconds
                let elapsed = lastIdleParkAt == 0 ? minParkInterval : (now - lastIdleParkAt)
                if elapsed >= minParkInterval, !hasUnsentDraftOrDialog(window), !interrupted() {
                    let preferNewChat = rules.idleParkConversationID.isEmpty
                        || rules.idleParkConversationID.lowercased() == "new_chat"
                    if preferNewChat, let newChatBtn = findNewChatButton(in: window) {
                        let outcome = AXUIElementPerformAction(newChatBtn, "AXPress" as CFString)
                        lastIdleParkAt = ProcessInfo.processInfo.systemUptime
                        recordPressOutcome(outcome, isAllowConfirm: false)
                        log("Allow idle_park reason=\(effectiveParkDirective.reason) from=\(currentSession) to=new_chat AXPress=\(outcome.rawValue)")
                        if outcome == .success {
                            parkedTo = "new_chat"
                            activeSelectedID = nil
                            if let old = combinedEntries[currentSession] {
                                combinedEntries[currentSession] = SidebarEntry(
                                    id: old.id, status: old.status, selected: false,
                                    title: old.title, description: old.description
                                )
                            }
                        } else if outcome == .cannotComplete {
                            recordAXTimeout(reason: "AXPress_park=-25204")
                        }
                        break
                    } else if !preferNewChat, let targetID = selectIdleParkCandidate(
                        entries: combinedEntries,
                        tracked: trackedSessions(),
                        preferredID: rules.idleParkConversationID,
                        selectedStatus: selectedStatus,
                        geminiActive: app.isActive,
                        hasPendingSwitch: pendingSwitch != nil,
                        hasFlagged: !inspected.flagged.isEmpty,
                        elapsedSincePark: elapsed,
                        cooldown: minParkInterval,
                        requireStreamingOnly: effectiveParkDirective.requireStreamingOnly
                    ), let targetButton = inspected.buttons[targetID], targetButton.enabled != false {
                        let outcome = AXUIElementPerformAction(targetButton.element, "AXPress" as CFString)
                        lastIdleParkAt = ProcessInfo.processInfo.systemUptime
                        recordPressOutcome(outcome, isAllowConfirm: false)
                        log("Allow idle_park reason=\(effectiveParkDirective.reason) from=\(currentSession) to=\(targetID) AXPress=\(outcome.rawValue)")
                        if outcome == .success {
                            parkedTo = targetID
                            activeSelectedID = targetID
                            if let old = combinedEntries[currentSession] {
                                combinedEntries[currentSession] = SidebarEntry(
                                    id: old.id, status: old.status, selected: false,
                                    title: old.title, description: old.description
                                )
                            }
                            if let dst = combinedEntries[targetID] {
                                combinedEntries[targetID] = SidebarEntry(
                                    id: dst.id, status: dst.status, selected: true,
                                    title: dst.title, description: dst.description
                                )
                            }
                        } else if outcome == .cannotComplete {
                            recordAXTimeout(reason: "AXPress_park=-25204")
                        }
                        break
                    }
                }
            }
        }
        guard sawSidebar, !interrupted() else {
            if !interrupted(), !windows.isEmpty, ProcessInfo.processInfo.systemUptime - scanStarted >= 1.2 {
                recordAXTimeout(reason: "sidebar_timeout")
            }
            return .transientSkip
        }
        if axConsecutiveTimeouts == timeoutsBefore {
            recordAXHealthy()
        }
        let isFull = allWindowsFullyInspected && !combinedEntries.isEmpty
        return SidebarSnapshot(entries: combinedEntries, selectedID: activeSelectedID,
                               updatedAt: Date().timeIntervalSince1970, windowFound: true,
                               isFullScan: isFull, parkedTo: parkedTo)
    }

    private func findNewChatButton(in window: AXUIElement) -> AXUIElement? {
        let deadline = ProcessInfo.processInfo.systemUptime + 0.35
        let names: Set<String> = ["发起新对话", "New chat", "Start a new chat"]
        var stack: [(AXUIElement, Int)] = [(window, 0)]
        var visited = 0
        while let (element, depth) = stack.popLast(), visited < 220,
              ProcessInfo.processInfo.systemUptime < deadline, !interrupted() {
            visited += 1
            let role = label(element, "AXRole")
            if role == "AXRow" || role == "AXList" || role == "AXOutline" {
                continue
            }
            if role == "AXButton" {
                let id = label(element, "AXIdentifier")
                let title = label(element, "AXTitle")
                let desc = label(element, "AXDescription")
                if id == "newChat_button" || names.contains(title) || names.contains(desc) {
                    if (attr(element, "AXEnabled") as? Bool) != false {
                        return element
                    }
                }
            }
            guard depth < 8 else { continue }
            if let children = attr(element, "AXChildren") as? [AXUIElement] {
                for child in children.reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
        return nil
    }

    static func axWindowFrame(_ window: AXUIElement) -> CGRect? {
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

    private func updateVirtualDisplayPin(for window: AXUIElement, app: NSRunningApplication,
                                         root: AXUIElement, display: AgentDisplay, target: AgentDisplayTarget) {
        let now = ProcessInfo.processInfo.systemUptime
        guard target != displayPlacement.lastTarget || now - lastDisplayPinCheck >= 2 else { return }
        lastDisplayPinCheck = now
        guard var frame = Self.axWindowFrame(window), display.valid(target) else { return }
        let main = CGDisplayBounds(CGMainDisplayID())
        func occupied() -> Bool {
            let front = app.isActive || NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier
            return DisplayInputPolicy.occupied(frontmost: front, idle: BridgeInputMode.hidIdle,
                                               buttonsDown: NSEvent.pressedMouseButtons != 0)
        }
        let active = occupied()
        if isCompactGeminiWindow(window) {
            guard !active, !target.returning, !app.isHidden, !app.isTerminated else {
                return display.report(target, "等待 Gemini 主窗口恢复尺寸", onDisplay: false)
            }
            var size = CGSize(width: min(rules.virtualDisplayWidth, target.frame.width),
                              height: min(rules.virtualDisplayHeight, target.frame.height))
            guard let value = AXValueCreate(.cgSize, &size),
                  AXUIElementSetAttributeValue(window, "AXSize" as CFString, value) == .success,
                  let resized = Self.axWindowFrame(window) else {
                return display.report(target, "Gemini 主窗口尺寸恢复失败", onDisplay: false)
            }
            frame = resized
            if isCompactGeminiWindow(window) {
                return display.report(target, "等待 Gemini 主窗口恢复尺寸", onDisplay: false)
            }
        }
        let onVirtual = windowOnDisplay(windowFrame: frame, displayFrame: target.frame)
        let onKnownDisplay = Self.windowOnAnyActiveDisplay(frame)
        if lastDisplayWindow != window { displayPlacement.wasOnDisplay = false }
        lastDisplayWindow = window
        let move = displayPlacement.shouldMove(to: target, onVirtual: onVirtual,
            onMain: windowOnDisplay(windowFrame: frame, displayFrame: main) || !onKnownDisplay,
            active: active, now: now, yieldSeconds: rules.virtualDisplayYieldSeconds)
        if target.returning && !onVirtual {
            return display.report(target, "已停止自动移入虚拟屏", onDisplay: false, safeToRemove: !active)
        }
        if !target.returning && onVirtual {
            return display.report(target, "Gemini 已在虚拟屏", onDisplay: true)
        }
        guard move, !app.isHidden, !app.isTerminated, NSEvent.pressedMouseButtons == 0 else {
            return display.report(target, "保留用户当前窗口位置", onDisplay: onVirtual)
        }
        var pid: pid_t = 0
        guard AXUIElementGetPid(window, &pid) == .success, pid == app.processIdentifier,
              usableGeminiWindow(window) else {
            return display.report(target, "等待普通、非模态的 Gemini 主窗口", onDisplay: onVirtual)
        }
        guard !hasUnsentDraftOrDialog(window, moving: true), !interrupted() else {
            return display.report(target, "正在等待草稿、弹窗或窗口占用解除", onDisplay: onVirtual)
        }
        guard let current = attr(root, "AXWindows") as? [AXUIElement],
              current.count == 1, current.first == window,
              !windowHasSheet(window, until: ProcessInfo.processInfo.systemUptime + 0.15),
              !app.isTerminated, display.valid(target),
              CGDisplayBounds(CGMainDisplayID()) == main, Self.axWindowFrame(window) == frame, !occupied() else {
            return display.report(target, "等待可移动的 Gemini 窗口", onDisplay: onVirtual)
        }
        let destination = target.returning ? main : target.frame
        var size = CGSize(width: min(target.returning ? frame.width : rules.virtualDisplayWidth, destination.width),
                          height: min(target.returning ? frame.height : rules.virtualDisplayHeight, destination.height))
        var origin = CGPoint(x: destination.midX - size.width / 2, y: destination.midY - size.height / 2)
        guard let position = AXValueCreate(.cgPoint, &origin),
              AXUIElementSetAttributeValue(window, "AXPosition" as CFString, position) == .success,
              let placed = Self.axWindowFrame(window), windowOnDisplay(windowFrame: placed, displayFrame: destination) else {
            return display.report(target, "窗口移动未确认，等待复查", onDisplay: onVirtual)
        }
        if placed.size != size, !occupied(), !interrupted(), display.valid(target),
           !windowHasSheet(window, until: ProcessInfo.processInfo.systemUptime + 0.15),
           let value = AXValueCreate(.cgSize, &size) {
            AXUIElementSetAttributeValue(window, "AXSize" as CFString, value)
        }
        guard let actual = Self.axWindowFrame(window), windowOnDisplay(windowFrame: actual, displayFrame: destination) else {
            return display.report(target, "窗口移动未确认，等待复查", onDisplay: onVirtual)
        }
        displayPlacement.wasOnDisplay = !target.returning
        display.report(target, target.returning ? "Gemini 已移回主屏" : "Gemini 已在虚拟屏", onDisplay: !target.returning)
    }
}
