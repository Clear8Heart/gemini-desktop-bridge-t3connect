import AppKit
import ApplicationServices
import Foundation

private func containsCancelFrame(_ data: Data) -> Bool {
    data.split(separator: 0x0A, omittingEmptySubsequences: true).contains { line in
        guard let payload = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any] else {
            return false
        }
        return payload["cancel"] as? Bool == true
    }
}

final class ClientRequest {
    let fd: Int32
    let request: Request
    private let stateLock = NSLock()
    private var cancelled = false
    private var finished = false
    private var recvBuffer: Data
    private let completion = DispatchSemaphore(value: 0)
    private var payload: [String: Any]?

    init(fd: Int32, request: Request, initialBuffer: Data = Data()) {
        self.fd = fd
        self.request = request
        self.recvBuffer = initialBuffer
    }

    var hasUnreadBytes: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return !recvBuffer.isEmpty
    }

    func isCancelled() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        if cancelled { return true }
        if containsCancelFrame(recvBuffer) {
            cancelled = true
            return true
        }
        if finished || fd < 0 { return false }
        var chunk = [UInt8](repeating: 0, count: 1024)
        while true {
            let count = Darwin.recv(fd, &chunk, chunk.count, MSG_DONTWAIT)
            if count > 0 {
                recvBuffer.append(chunk, count: count)
                if containsCancelFrame(recvBuffer) {
                    cancelled = true
                    return true
                }
                if recvBuffer.count > 8192 {
                    recvBuffer.removeFirst(recvBuffer.count - 1024)
                }
            } else if count == 0 {
                cancelled = true
                return true
            } else {
                if errno != EAGAIN && errno != EWOULDBLOCK {
                    cancelled = true
                    return true
                }
                break
            }
        }
        return false
    }

    func finish(with result: [String: Any]) {
        stateLock.lock()
        guard !finished else {
            stateLock.unlock()
            return
        }
        finished = true
        payload = result
        stateLock.unlock()
        completion.signal()
    }

    func wait() -> [String: Any] {
        completion.wait()
        stateLock.lock()
        defer { stateLock.unlock() }
        return payload ?? ["status": "helper_error", "detail": "Bridge daemon request finished without payload."]
    }
}

final class BridgeDaemon {
    struct ConfirmationSchedule {
        private var stalledScans = 0
        private(set) var reservesWindow = false

        mutating func scanned(actionable: Bool, madeProgress: Bool) {
            stalledScans = actionable && !madeProgress ? min(2, stalledScans + 1) : 0
            reservesWindow = actionable && stalledScans < 2
        }
    }

    struct QueryIdentity: Equatable {
        let marker: String
        let recoveryMarker: String?
        let allowUnlabelledLookup: Bool?
        let allowScrollReveal: Bool?
        let previousPromptID: String?
        let previousPromptText: String?
        let previousReplyHash: String?
        let recoverUniquePrompt: Bool?
        let requireTrailingPrompt: Bool?
        let verifyDelivery: Bool?
        let priorMatches: Int?

        init?(_ request: Request) {
            guard let marker = request.marker, !marker.isEmpty, request.action == "query" else { return nil }
            self.marker = marker
            recoveryMarker = request.recoveryMarker
            allowUnlabelledLookup = request.allowUnlabelledLookup
            allowScrollReveal = request.allowScrollReveal
            previousPromptID = request.previousPromptID
            previousPromptText = request.previousPromptText
            previousReplyHash = request.previousReplyHash
            recoverUniquePrompt = request.recoverUniquePrompt
            requireTrailingPrompt = request.requireTrailingPrompt
            verifyDelivery = request.verifyDelivery
            priorMatches = request.priorMatches
        }
    }

    private struct QueryCooldownEntry {
        let identity: QueryIdentity
        let finishedAt: TimeInterval
        let sidebarFingerprint: String
        let allowActionVersion: UInt64
        let payload: [String: Any]
    }

    private let support: URL
    private let socketURL: URL
    private let readOnlyFolder: URL
    private let allow: AutomaticConfirmation
    private let condition = NSCondition()
    private var highPriorityQueue: [ClientRequest] = []
    private var normalQueue: [ClientRequest] = []
    private var pendingSubmits = 0
    private var pendingStops = 0
    private var inFlightHighPriority = false
    private var inFlightStop = false
    private var draining = false
    private var inFlightUI = false
    private var activeHandlers = 0
    private var axEventPending = false
    private var lastAXWakeAt: TimeInterval = 0
    private var latestSidebar: SidebarSnapshot = .empty
    private var sidebarVersion: UInt64 = 0
    private var recentNonTerminalQueries: [String: QueryCooldownEntry] = [:]
    private var lastUnboundMiss: (marker: String, selection: String?, delay: TimeInterval, until: TimeInterval)?
    private var allowActionVersion: UInt64 = 0
    private var lastScrollRevealAt: [String: TimeInterval] = [:]
    private var lastActivityTime: TimeInterval = 0
    private var listenFD: Int32 = -1
    private var sigtermSource: DispatchSourceSignal?
    private var sigintSource: DispatchSourceSignal?

    init(support: URL) {
        self.support = support
        self.socketURL = support.appendingPathComponent("bridge.sock")
        self.readOnlyFolder = support.appendingPathComponent("daemon-readonly")
        try? FileManager.default.createDirectory(at: self.readOnlyFolder, withIntermediateDirectories: true)
        let logURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/gemini-desktop-bridge.allow.log")
        weak var daemonRef: BridgeDaemon?
        self.allow = AutomaticConfirmation(support: support, logURL: logURL) {
            daemonRef?.hasPendingAllowPreempt() ?? false
        }
        daemonRef = self
    }

    private func notifyAXEvent() {
        let now = ProcessInfo.processInfo.systemUptime
        condition.lock()
        if now - lastAXWakeAt >= 0.15 {
            lastAXWakeAt = now
            axEventPending = true
            condition.broadcast()
        }
        condition.unlock()
    }

    private func axObserverLoop() {
        let notifications: [CFString] = [
            kAXSelectedRowsChangedNotification as CFString,
            kAXCreatedNotification as CFString,
            kAXTitleChangedNotification as CFString,
            kAXFocusedWindowChangedNotification as CFString,
            kAXWindowCreatedNotification as CFString,
        ]
        var observedPID: pid_t = 0
        var observer: AXObserver?
        var appElement: AXUIElement?
        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        let callback: AXObserverCallback = { _, _, _, refcon in
            guard let refcon else { return }
            let daemon = Unmanaged<BridgeDaemon>.fromOpaque(refcon).takeUnretainedValue()
            daemon.notifyAXEvent()
        }
        while true {
            condition.lock()
            let stop = draining
            condition.unlock()
            if stop { break }
            let livePID = NSRunningApplication.runningApplications(withBundleIdentifier: geminiID).first?.processIdentifier ?? 0
            if livePID != observedPID {
                if let obs = observer {
                    CFRunLoopRemoveSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(obs), .defaultMode)
                }
                observer = nil
                appElement = nil
                observedPID = 0
                if livePID > 0, AXIsProcessTrusted() {
                    var newObs: AXObserver?
                    if AXObserverCreate(livePID, callback, &newObs) == .success, let obs = newObs {
                        let elem = AXUIElementCreateApplication(livePID)
                        for notif in notifications {
                            AXObserverAddNotification(obs, elem, notif, selfPtr)
                        }
                        CFRunLoopAddSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(obs), .defaultMode)
                        observer = obs
                        appElement = elem
                        observedPID = livePID
                    }
                }
            }
            if observer != nil {
                CFRunLoopRunInMode(.defaultMode, 0.5, false)
            } else {
                Thread.sleep(forTimeInterval: 0.5)
            }
        }
        if let obs = observer, let elem = appElement {
            for notif in notifications {
                AXObserverRemoveNotification(obs, elem, notif)
            }
            CFRunLoopRemoveSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(obs), .defaultMode)
        }
    }

    func hasPendingSubmits() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining || pendingSubmits > 0
    }

    func hasPendingStops() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining || pendingStops > 0 || inFlightStop
    }

    func hasPendingHighPriority() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining || pendingSubmits > 0 || pendingStops > 0 ||
            !highPriorityQueue.isEmpty || inFlightHighPriority
    }

    func hasPendingAllowPreempt() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining || pendingSubmits > 0 || pendingStops > 0 ||
            !highPriorityQueue.isEmpty || inFlightHighPriority || inFlightStop
    }

    private func isDraining() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining
    }

    private func beginShutdown() {
        condition.lock()
        let alreadyDraining = draining
        draining = true
        let queuedHigh = highPriorityQueue
        let queuedNormal = normalQueue
        highPriorityQueue.removeAll()
        normalQueue.removeAll()
        let removedSubmits = queuedHigh.filter { $0.request.action == "submit" }.count
        let removedStops = queuedHigh.filter { $0.request.action == "stop" }.count
        if !inFlightUI {
            pendingSubmits = 0
            pendingStops = 0
        } else {
            pendingSubmits = max(0, pendingSubmits - removedSubmits)
            pendingStops = max(0, pendingStops - removedStops)
        }
        let fdToClose = listenFD
        listenFD = -1
        condition.broadcast()
        condition.unlock()

        if !alreadyDraining {
            allow.log("BridgeDaemon draining")
            if fdToClose >= 0 { Darwin.close(fdToClose) }
            Darwin.unlink(socketURL.path)
            let restartPayload: [String: Any] = [
                "status": "daemon_restarting",
                "detail": "Bridge daemon is restarting.",
                "may_have_submitted": false,
                "retry_safe": true,
            ]
            for job in queuedHigh + queuedNormal {
                job.finish(with: restartPayload)
            }
        }
    }

    private func bindSocket() throws -> Int32 {
        Darwin.unlink(socketURL.path)
        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else {
            throw BridgeError("daemon_socket_failed", "Could not create bridge Unix socket (errno \(errno)).")
        }
        var reuse: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketURL.path.utf8CString)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count <= maxLen else {
            Darwin.close(fd)
            throw BridgeError("socket_path_too_long", "Bridge socket path exceeds sun_path limit.")
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { dest in
            for idx in 0..<pathBytes.count {
                dest[idx] = UInt8(bitPattern: pathBytes[idx])
            }
        }
        let bound = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0 else {
            let err = errno
            Darwin.close(fd)
            throw BridgeError("daemon_socket_failed", "Could not bind bridge Unix socket (errno \(err)).")
        }
        _ = Darwin.chmod(socketURL.path, 0o700)
        guard Darwin.listen(fd, 64) == 0 else {
            let err = errno
            Darwin.close(fd)
            Darwin.unlink(socketURL.path)
            throw BridgeError("daemon_socket_failed", "Could not listen on bridge Unix socket (errno \(err)).")
        }
        return fd
    }

    func run() throws {
        Darwin.signal(SIGPIPE, SIG_IGN)
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        let lock = open(support.appendingPathComponent("allow.lock").path,
                        O_CREAT | O_WRONLY | O_NOFOLLOW,
                        S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard lock >= 0 else {
            throw BridgeError("allow_lock_unavailable", "Could not open the Allow service lock.")
        }
        defer { close(lock) }

        var acquired = false
        for _ in 0..<15 {
            if flock(lock, LOCK_EX | LOCK_NB) == 0 {
                acquired = true
                break
            }
            if errno != EWOULDBLOCK { break }
            Thread.sleep(forTimeInterval: 0.2)
        }
        guard acquired else { return }

        let priority = open(support.appendingPathComponent("confirmation-priority.lock").path,
                            O_CREAT | O_WRONLY | O_NOFOLLOW,
                            S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard priority >= 0 else {
            throw BridgeError("allow_lock_unavailable", "Could not open the confirmation priority lock.")
        }
        defer { close(priority) }

        let fd = try bindSocket()
        condition.lock()
        listenFD = fd
        condition.unlock()
        defer {
            condition.lock()
            let remainingFD = listenFD
            listenFD = -1
            condition.unlock()
            if remainingFD >= 0 { Darwin.close(remainingFD) }
            Darwin.unlink(socketURL.path)
        }

        Darwin.signal(SIGTERM, SIG_IGN)
        Darwin.signal(SIGINT, SIG_IGN)
        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())
        term.setEventHandler { [weak self] in self?.beginShutdown() }
        term.resume()
        sigtermSource = term

        let intr = DispatchSource.makeSignalSource(signal: SIGINT, queue: .global())
        intr.setEventHandler { [weak self] in self?.beginShutdown() }
        intr.resume()
        sigintSource = intr

        allow.log("BridgeDaemon started pid=\(getpid())")
        Thread.detachNewThread { [weak self] in
            self?.acceptLoop()
        }
        Thread.detachNewThread { [weak self] in
            self?.axObserverLoop()
        }

        uiWorkerLoop(priorityLock: priority)

        let drainDeadline = Date(timeIntervalSinceNow: 15.0)
        condition.lock()
        while activeHandlers > 0 && Date() < drainDeadline {
            condition.wait(until: drainDeadline)
        }
        condition.unlock()
        allow.log("BridgeDaemon stopped")
    }

    private func acceptLoop() {
        while true {
            condition.lock()
            let fd = listenFD
            let stop = draining
            condition.unlock()
            if stop || fd < 0 { break }

            var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let polled = Darwin.poll(&pfd, 1, 200)
            if polled <= 0 { continue }

            var addr = sockaddr_un()
            var len = socklen_t(MemoryLayout<sockaddr_un>.size)
            let clientFD = withUnsafeMutablePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                    Darwin.accept(fd, sockPtr, &len)
                }
            }
            if clientFD < 0 { continue }

            var noSigPipe: Int32 = 1
            setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            condition.lock()
            if draining {
                condition.unlock()
                sendJSON([
                    "status": "daemon_restarting",
                    "detail": "Bridge daemon is restarting.",
                    "may_have_submitted": false,
                    "retry_safe": true,
                ], to: clientFD)
                Darwin.close(clientFD)
                continue
            }
            activeHandlers += 1
            condition.unlock()

            Thread.detachNewThread { [weak self] in
                self?.handleClient(clientFD)
            }
        }
    }

    private func readLine(from fd: Int32, timeoutMs: Int32 = 2000) -> (line: Data, remainder: Data)? {
        var empty = Data()
        return readLine(from: fd, pending: &empty, timeoutMs: timeoutMs)
    }

    private func readLine(from fd: Int32, pending: inout Data, timeoutMs: Int32 = 2000) -> (line: Data, remainder: Data)? {
        if let newline = pending.firstIndex(of: 0x0A) {
            let line = Data(pending[..<newline])
            let remainderStart = pending.index(after: newline)
            let rest = Data(pending[remainderStart...])
            pending = Data()
            return (line, rest)
        }
        var buffer = pending
        pending = Data()
        var chunk = [UInt8](repeating: 0, count: 4096)
        let deadline = Date().timeIntervalSince1970 + TimeInterval(timeoutMs) / 1000.0
        while Date().timeIntervalSince1970 < deadline {
            condition.lock()
            let stop = draining
            condition.unlock()
            if stop { return nil }
            let remainingMs = min(500, max(1, Int32((deadline - Date().timeIntervalSince1970) * 1000)))
            var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = Darwin.poll(&pfd, 1, remainingMs)
            if ready < 0 { return nil }
            if ready == 0 { continue }
            let count = Darwin.recv(fd, &chunk, chunk.count, 0)
            if count <= 0 { return nil }
            if let newline = chunk[..<count].firstIndex(of: 0x0A) {
                buffer.append(contentsOf: chunk[..<newline])
                let remainderStart = chunk.index(after: newline)
                return (buffer, Data(chunk[remainderStart..<count]))
            }
            buffer.append(contentsOf: chunk[..<count])
            if buffer.count > 16 * 1024 * 1024 { return nil }
        }
        return nil
    }

    @discardableResult
    private func sendJSON(_ payload: [String: Any], to fd: Int32) -> Bool {
        guard var data = try? JSONSerialization.data(withJSONObject: payload) else { return false }
        data.append(0x0A)
        var ok = true
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { ok = false; return }
            var offset = 0
            while offset < data.count {
                let written = Darwin.send(fd, base.advanced(by: offset), data.count - offset, 0)
                if written <= 0 { ok = false; break }
                offset += written
            }
        }
        return ok
    }

    private func requiresKeyboardEvents(_ request: Request) -> Bool {
        if request.action == "quota" { return true }
        if request.action == "submit" {
            // Any submission can fall back to paste or keyboard shortcuts.
            // Let the Python caller use the helper app when this daemon lacks
            // keyboard-event permission.
            return true
        }
        return false
    }

    private func canonicalKey(_ convID: String) -> String {
        canonicalConversationID(convID) ?? convID
    }

    private func sidebarEntry(for convID: String) -> SidebarEntry? {
        if let direct = latestSidebar.entries[convID] { return direct }
        if let canonical = canonicalConversationID(convID), let entry = latestSidebar.entries[canonical] {
            return entry
        }
        return nil
    }

    private func sidebarFingerprint(for convID: String) -> String {
        guard let entry = sidebarEntry(for: convID) else { return "missing" }
        return "\(entry.selected)|\(entry.status)|\(entry.description)"
    }

    private func cachedSidebarQueryResponse(_ request: Request) -> [String: Any]? {
        guard request.action == "query", let convID = request.conversationID, request.marker?.isEmpty == false else { return nil }
        let age = Date().timeIntervalSince1970 - latestSidebar.updatedAt
        guard latestSidebar.windowFound, age < 3.5, let entry = sidebarEntry(for: convID) else {
            return nil
        }
        let allowUnlabelled = request.allowUnlabelledLookup != false
        if entry.status == .running && ((request.recoveryMarker == nil && request.verifyDelivery != true) ||
                                      (!entry.selected && !allowUnlabelled)) {
            return ["status": "sidebar_waiting", "phase": "generating"]
        }
        if !entry.selected && !entry.status.hasResult && entry.status != .attention && !allowUnlabelled {
            return ["status": "sidebar_waiting", "phase": "awaiting_sidebar_status"]
        }
        return nil
    }

    private func unboundMarker(_ request: Request) -> String? {
        guard request.action == "query", request.nativeConversationID == nil, request.captureConversation == true,
              request.windowTitle?.isEmpty != false, let marker = request.marker, !marker.isEmpty else { return nil }
        return marker
    }

    private func shouldDeferUnboundLookup(_ request: Request, now: TimeInterval) -> Bool {
        guard let miss = lastUnboundMiss, now < miss.until, miss.marker == unboundMarker(request) else { return false }
        if let selected = latestSidebar.selectedID, selected != miss.selection { return false }
        return true
    }

    private func recordUnboundMiss(marker: String, now: TimeInterval) {
        let selection = latestSidebar.selectedID
        var delay: TimeInterval = 5
        if let last = lastUnboundMiss, last.marker == marker, last.selection == selection, now - last.until < 60 {
            delay = min(25, last.delay * 2)
        }
        lastUnboundMiss = (marker, selection, delay, now + delay)
    }

    private func handleClient(_ fd: Int32) {
        defer {
            Darwin.close(fd)
            condition.lock()
            activeHandlers = max(0, activeHandlers - 1)
            condition.broadcast()
            condition.unlock()
        }
        var firstRequest = true
        var pending = Data()
        while true {
            let timeoutMs: Int32 = firstRequest ? 2000 : 15000
            guard let frame = readLine(from: fd, pending: &pending, timeoutMs: timeoutMs) else { return }
            guard let request = try? JSONDecoder().decode(Request.self, from: frame.line) else {
                sendJSON(["status": "invalid_request", "detail": "Malformed daemon request.", "may_have_submitted": false], to: fd)
                return
            }
            firstRequest = false
            if !handleSingleRequest(fd: fd, frame: frame, pending: &pending, request: request) { return }
        }
    }

    private func handleSingleRequest(fd: Int32, frame: (line: Data, remainder: Data), pending: inout Data, request: Request) -> Bool {
        if request.action == "health" || request.action == "ping" {
            let state = !AXIsProcessTrusted() ? "accessibility_required" : (allow.paused ? "paused" : "running")
            pending = frame.remainder
            var result: [String: Any] = request.action == "health"
                ? nativeHealth(deadline: request.deadline) : ["status": "ready"]
            result["keyboard_events"] = CGPreflightPostEventAccess()
            result["allow"] = state
            result["daemon"] = true
            result["pid"] = getpid()
            condition.lock()
            result["ui_busy"] = inFlightUI
            result["queued"] = highPriorityQueue.count + normalQueue.count
            condition.unlock()
            result["ax_backoff_s"] = (allow.axBackoffRemaining * 10).rounded() / 10
            result["ax_consecutive_timeouts"] = allow.axConsecutiveTimeouts
            return sendJSON(result, to: fd)
        }
        if request.action == "sidebar-status" {
            pending = frame.remainder
            let now = Date().timeIntervalSince1970
            condition.lock()
            let snap = latestSidebar
            let version = sidebarVersion
            let busy = inFlightUI
            let queued = highPriorityQueue.count + normalQueue.count
            condition.unlock()
            let entries: [[String: Any]] = snap.entries.values
                .sorted { ($0.selected ? 0 : 1, $0.id) < ($1.selected ? 0 : 1, $1.id) }
                .map { entry in
                    [
                        "id": entry.id,
                        "status": "\(entry.status)",
                        "selected": entry.selected,
                        "title": entry.title,
                        "description": entry.description,
                    ]
                }
            var result: [String: Any] = [
                "status": "ready",
                "window_found": snap.windowFound,
                "updated_at": snap.updatedAt,
                "age_s": snap.updatedAt > 0 ? ((now - snap.updatedAt) * 10).rounded() / 10 : -1,
                "version": version,
                "ui_busy": busy,
                "queued": queued,
                "ax_backoff_s": (allow.axBackoffRemaining * 10).rounded() / 10,
                "ax_consecutive_timeouts": allow.axConsecutiveTimeouts,
                "entries": entries,
            ]
            if let selectedID = snap.selectedID {
                result["selected_id"] = selectedID
            }
            return sendJSON(result, to: fd)
        }
        guard AXIsProcessTrusted() else {
            _ = sendJSON([
                "status": "accessibility_required",
                "detail": "Enable Gemini Desktop Bridge in System Settings → Privacy & Security → Accessibility.",
                "may_have_submitted": false,
                "retry_safe": true,
            ], to: fd)
            return false
        }
        if requiresKeyboardEvents(request) && !CGPreflightPostEventAccess() {
            _ = sendJSON([
                "status": "keyboard_events_unavailable_in_daemon",
                "detail": "Bridge daemon lacks keyboard event access; falling back to helper app.",
                "may_have_submitted": false,
                "retry_safe": true,
            ], to: fd)
            return false
        }
        let job = ClientRequest(fd: fd, request: request, initialBuffer: frame.remainder)
        if request.action == "query", let rawConvID = request.conversationID {
            let convID = canonicalKey(rawConvID)
            let identity = QueryIdentity(request)
            let longPollSecs = TimeInterval(min(max(request.longPollMs ?? 0, 0), 5000)) / 1000.0
            let pollUntil = min(request.deadline - 0.5, Date().timeIntervalSince1970 + longPollSecs)
            condition.lock()
            lastActivityTime = Date().timeIntervalSince1970
            while true {
                if draining {
                    condition.unlock()
                    _ = sendJSON([
                        "status": "daemon_restarting",
                        "detail": "Bridge daemon is restarting.",
                        "may_have_submitted": false,
                        "retry_safe": true,
                    ], to: fd)
                    return false
                }
                if job.isCancelled() {
                    condition.unlock()
                    _ = sendJSON([
                        "status": "submission_cancelled",
                        "detail": "Gemini operation cancelled.",
                        "may_have_submitted": false,
                    ], to: fd)
                    return false
                }
                if pendingStops > 0 {
                    condition.unlock()
                    return sendJSON([
                        "status": "stop_pending",
                        "detail": "A Gemini stop request is waiting for the window.",
                    ], to: fd)
                }
                if pendingSubmits > 0 {
                    condition.unlock()
                    return sendJSON([
                        "status": "submission_pending",
                        "detail": "A Gemini submission is waiting for the window.",
                    ], to: fd)
                }
                if let fast = cachedSidebarQueryResponse(request) {
                    if Date().timeIntervalSince1970 >= pollUntil {
                        condition.unlock()
                        return sendJSON(fast, to: fd)
                    }
                    let slice = Date(timeIntervalSinceNow: min(0.05, max(0.01, pollUntil - Date().timeIntervalSince1970)))
                    condition.wait(until: slice)
                    continue
                }
                let now = Date().timeIntervalSince1970
                let cooldownSecs: TimeInterval = 2.0
                if longPollSecs > 0,
                   let recent = recentNonTerminalQueries[convID],
                   recent.identity == identity,
                   now - recent.finishedAt < cooldownSecs,
                   recent.sidebarFingerprint == sidebarFingerprint(for: convID),
                   recent.allowActionVersion == allowActionVersion {
                    let cooldownUntil = recent.finishedAt + cooldownSecs
                    if now >= pollUntil {
                        condition.unlock()
                        return sendJSON(recent.payload, to: fd)
                    }
                    let waitTarget = min(cooldownUntil, pollUntil)
                    let slice = Date(timeIntervalSinceNow: min(0.05, max(0.01, waitTarget - now)))
                    condition.wait(until: slice)
                    continue
                }
                break
            }
            condition.unlock()
        }

        let isHigh = ["submit", "answer-input", "stop"].contains(request.action)
        let isSubmit = request.action == "submit"
        let isStop = request.action == "stop"
        condition.lock()
        if draining {
            condition.unlock()
            _ = sendJSON([
                "status": "daemon_restarting",
                "detail": "Bridge daemon is restarting.",
                "may_have_submitted": false,
                "retry_safe": true,
            ], to: fd)
            return false
        }
        if shouldDeferUnboundLookup(request, now: ProcessInfo.processInfo.systemUptime) {
            condition.unlock()
            return sendJSON(["status": "sidebar_waiting", "phase": "sidebar_not_visible"], to: fd)
        }
        lastActivityTime = Date().timeIntervalSince1970
        if isHigh {
            if isSubmit { pendingSubmits += 1 }
            if isStop {
                pendingStops += 1
                highPriorityQueue.insert(job, at: 0)
            } else {
                highPriorityQueue.append(job)
            }
        } else {
            normalQueue.append(job)
        }
        condition.broadcast()
        condition.unlock()

        let result = job.wait()
        let sent = sendJSON(result, to: fd)
        return sent && !job.isCancelled() && !isSubmit && !job.hasUnreadBytes
    }

    private func uiWorkerLoop(priorityLock: Int32) {
        var previousState = ""
        var ticks = 0
        var lastAllowScanAt: TimeInterval = 0
        var confirmations = ConfirmationSchedule()
        var hasPins = false
        while true {
            condition.lock()
            if draining && highPriorityQueue.isEmpty && normalQueue.isEmpty {
                condition.unlock()
                break
            }
            var nextJob: ClientRequest?
            var isHigh = false
            var isSubmit = false
            let backoffRemaining = allow.axBackoffRemaining
            let axTriggered = axEventPending && backoffRemaining <= 0
            let urgentAllow = (allow.hasPendingSwitch || confirmations.reservesWindow) && backoffRemaining <= 0
            let sinceAllow = ProcessInfo.processInfo.systemUptime - lastAllowScanAt
            let normalInterval: TimeInterval = usesNativeLauncher ? (hasPins ? 1.5 : 5.0) : (hasPins ? 1.2 : 3.0)
            let allowInterval: TimeInterval = axTriggered ? 0.15 : (urgentAllow ? 0.25 : normalInterval)
            let allowPreemptsNormal = !draining && backoffRemaining <= 0 && sinceAllow >= allowInterval
            if !highPriorityQueue.isEmpty {
                nextJob = highPriorityQueue.removeFirst()
                isHigh = true
                isSubmit = nextJob?.request.action == "submit"
                inFlightStop = nextJob?.request.action == "stop"
                inFlightHighPriority = true
            } else if !normalQueue.isEmpty && !draining && !urgentAllow && !allowPreemptsNormal {
                nextJob = normalQueue.removeFirst()
            } else if !allowPreemptsNormal && !draining {
                let waitSecs = max(allowInterval - sinceAllow, backoffRemaining)
                condition.wait(until: Date(timeIntervalSinceNow: max(0.05, waitSecs)))
                condition.unlock()
                continue
            }
            if nextJob != nil {
                inFlightUI = true
                lastActivityTime = Date().timeIntervalSince1970
            } else {
                axEventPending = false
            }
            condition.unlock()

            if let job = nextJob {
                let unbound = unboundMarker(job.request)
                let allowDeadline: TimeInterval?
                if job.request.action == "query" {
                    if usesNativeLauncher && job.request.verifyDelivery == true && !urgentAllow {
                        allowDeadline = ProcessInfo.processInfo.systemUptime + 24
                    } else if hasPins && unbound != nil {
                        allowDeadline = ProcessInfo.processInfo.systemUptime + 12
                    } else if urgentAllow {
                        allowDeadline = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 4.0 : 2.0)
                    } else if hasPins {
                        allowDeadline = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 8.0 : 5.0)
                    } else {
                        allowDeadline = ProcessInfo.processInfo.systemUptime + (usesNativeLauncher ? 12.0 : 8.0)
                    }
                } else {
                    allowDeadline = nil
                }
                let result = runQueuedJob(job, allowDeadline: allowDeadline)
                condition.lock()
                if isSubmit { pendingSubmits = max(0, pendingSubmits - 1) }
                if job.request.action == "stop" { pendingStops = max(0, pendingStops - 1) }
                if job.request.action == "stop" { inFlightStop = false }
                if isHigh { inFlightHighPriority = false }
                inFlightUI = false
                lastActivityTime = Date().timeIntervalSince1970
                if let marker = unbound, ["conversation_not_found", "window_unavailable", "submission_pending", "ui_deadline"]
                    .contains(result["status"] as? String ?? "") {
                    recordUnboundMiss(marker: marker, now: ProcessInfo.processInfo.systemUptime)
                } else if unbound != nil || isHigh {
                    lastUnboundMiss = nil
                }
                if let rawConvID = job.request.conversationID {
                    let convID = canonicalKey(rawConvID)
                    if job.request.action == "query" {
                        let status = result["status"] as? String ?? ""
                        if let identity = QueryIdentity(job.request),
                           ["running", "attention_required", "result_unavailable", "conversation_not_found"].contains(status) {
                            let now = Date().timeIntervalSince1970
                            recentNonTerminalQueries = recentNonTerminalQueries.filter { now - $0.value.finishedAt < 2 }
                            recentNonTerminalQueries[convID] = QueryCooldownEntry(
                                identity: identity,
                                finishedAt: now,
                                sidebarFingerprint: sidebarFingerprint(for: convID),
                                allowActionVersion: allowActionVersion,
                                payload: result
                            )
                        } else {
                            recentNonTerminalQueries.removeValue(forKey: convID)
                            lastScrollRevealAt.removeValue(forKey: convID)
                        }
                    } else if ["submit", "answer-input", "stop"].contains(job.request.action) {
                        recentNonTerminalQueries.removeValue(forKey: convID)
                        if job.request.action != "answer-input" {
                            lastScrollRevealAt.removeValue(forKey: convID)
                        }
                        latestSidebar = .empty
                    }
                }
                condition.broadcast()
                condition.unlock()
                job.finish(with: result)
                continue
            }

            let trusted = AXIsProcessTrusted()
            let kbAccess = CGPreflightPostEventAccess()
            let state = !trusted ? "accessibility_required" : (allow.paused ? "paused" : "running")
            if state != previousState {
                try? respond([
                    "status": state, "pid": getpid(), "daemon": true,
                    "socket": socketURL.path, "keyboard_events": kbAccess,
                ], to: support.appendingPathComponent("allow-state.json"))
                allow.log("Allow \(state)")
                previousState = state
            }
            if state == "running" {
                let previousActions = allow.actionCount
                let snap = autoreleasepool { allow.scanCycle(priority: priorityLock) }
                lastAllowScanAt = ProcessInfo.processInfo.systemUptime
                confirmations.scanned(actionable: allow.hasActionableAttention(in: snap.entries),
                                      madeProgress: allow.actionCount != previousActions)
                ticks += 1
                if ticks % allow.rules.heartbeatTicks == 0 { allow.log("Allow heartbeat") }
                let allowActions = allow.actionCount
                condition.lock()
                var notifyClients = false
                if allowActions != allowActionVersion {
                    allowActionVersion = allowActions
                    recentNonTerminalQueries.removeAll()
                    notifyClients = true
                }
                if snap.windowFound {
                    latestSidebar = snap
                    sidebarVersion &+= 1
                    notifyClients = true
                } else if latestSidebar.windowFound {
                    latestSidebar = .empty
                    recentNonTerminalQueries.removeAll()
                    notifyClients = true
                }
                if notifyClients {
                    condition.broadcast()
                }
                condition.unlock()
            } else {
                allow.resetState(priority: priorityLock)
                confirmations.scanned(actionable: false, madeProgress: false)
                lastAllowScanAt = ProcessInfo.processInfo.systemUptime
            }

            let now = Date().timeIntervalSince1970
            hasPins = allow.hasActivePins()
            let pendingSwitch = allow.hasPendingSwitch
            let postBackoff = allow.axBackoffRemaining
            condition.lock()
            let recentActivity = (now - lastActivityTime < 10)
            let activeRecent = recentActivity || hasPins
            var sleepSecs: TimeInterval
            if state != "running" {
                sleepSecs = 2.0
            } else if pendingSwitch || confirmations.reservesWindow {
                sleepSecs = 0.25
            } else if activeRecent {
                sleepSecs = usesNativeLauncher ? 1.5 : 0.60
            } else {
                sleepSecs = usesNativeLauncher ? 5.0 : 2.0
            }
            if postBackoff > 0 {
                sleepSecs = max(sleepSecs, postBackoff)
            }
            if !draining && (!axEventPending || postBackoff > 0) && highPriorityQueue.isEmpty && normalQueue.isEmpty {
                condition.wait(until: Date(timeIntervalSinceNow: sleepSecs))
            }
            condition.unlock()
        }
    }

    private func runQueuedJob(_ job: ClientRequest, allowDeadline: TimeInterval?) -> [String: Any] {
        let readOnlyAction = ["query", "snapshot", "select", "models", "quota", "discover", "shared-folders"].contains(job.request.action)
        let folder: URL
        if readOnlyAction {
            folder = readOnlyFolder
        } else {
            folder = support.appendingPathComponent("daemon-call-\(UUID().uuidString)")
            do {
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            } catch {
                return ["status": "helper_error", "detail": String(describing: error), "may_have_submitted": false, "retry_safe": true]
            }
        }
        defer { if !readOnlyAction { try? FileManager.default.removeItem(at: folder) } }

        let isHigh = ["submit", "answer-input", "stop"].contains(job.request.action)
        if !isHigh && hasPendingStops() {
            return ["status": "stop_pending", "detail": "A Gemini stop request is waiting for the window."]
        }
        if !isHigh && hasPendingSubmits() {
            return ["status": "submission_pending", "detail": "A Gemini submission is waiting for the window."]
        }

        let lockFD = open(support.appendingPathComponent("helper.lock").path,
                          O_CREAT | O_WRONLY | O_NOFOLLOW,
                          S_IRUSR | S_IWUSR | S_IRGRP | S_IWGRP | S_IROTH | S_IWOTH)
        guard lockFD >= 0 else {
            return ["status": "helper_busy", "detail": "Could not open the shared Gemini UI lock.", "may_have_submitted": false, "retry_safe": true]
        }
        defer { close(lockFD) }

        let lockDeadline = job.request.action == "submit" ? job.request.deadline : min(job.request.deadline, Date().timeIntervalSince1970 + 8)
        var locked = false
        while Date().timeIntervalSince1970 < lockDeadline && !job.isCancelled() {
            if !isHigh && hasPendingStops() {
                return ["status": "stop_pending", "detail": "A Gemini stop request is waiting for the window."]
            }
            if !isHigh && hasPendingSubmits() {
                return ["status": "submission_pending", "detail": "A Gemini submission is waiting for the window."]
            }
            if flock(lockFD, LOCK_EX | LOCK_NB) == 0 {
                locked = true
                break
            }
            Thread.sleep(forTimeInterval: 0.03)
        }
        guard !job.isCancelled() else {
            return ["status": "submission_cancelled", "detail": "Gemini submission cancelled before sending.", "may_have_submitted": false, "retry_safe": true]
        }
        guard locked else {
            return ["status": "helper_busy", "detail": "Gemini Allow or another bridge operation is using the UI.", "may_have_submitted": false, "retry_safe": true]
        }
        defer { flock(lockFD, LOCK_UN) }

        var effectiveRequest = job.request
        if effectiveRequest.action == "query", effectiveRequest.allowScrollReveal == true,
           let rawConvID = effectiveRequest.conversationID {
            let convID = canonicalKey(rawConvID)
            let now = Date().timeIntervalSince1970
            condition.lock()
            if let prev = lastScrollRevealAt[convID], now - prev < 20.0 {
                effectiveRequest.allowScrollReveal = false
            } else {
                lastScrollRevealAt[convID] = now
            }
            condition.unlock()
        }
        let support = self.support
        var lastExternalCheck: TimeInterval = 0
        var cachedExternalSubmit = false
        var yieldedForConfirmation = false
        let result = executeBridgeAction(
            request: effectiveRequest,
            callFolder: folder,
            supportURL: support,
            yieldCheck: { [weak self] in
                if isHigh { return self?.hasPendingStops() == true }
                if self?.hasPendingHighPriority() == true { return true }
                let now = ProcessInfo.processInfo.systemUptime
                if let allowDeadline, job.request.action == "query", now >= allowDeadline {
                    yieldedForConfirmation = true
                    return true
                }
                if now - lastExternalCheck >= 0.05 {
                    lastExternalCheck = now
                    cachedExternalSubmit = submissionPending(in: support)
                }
                return cachedExternalSubmit
            },
            cancelCheck: { job.isCancelled() }
        )
        if yieldedForConfirmation && result["status"] as? String == "submission_pending" {
            return ["status": "helper_busy", "phase": "read_yielded",
                    "detail": "Gemini window read paused for the next confirmation scan."]
        }
        return result
    }
}
