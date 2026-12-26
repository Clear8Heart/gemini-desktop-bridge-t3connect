import AppKit
import ApplicationServices
import Foundation
import SQLite3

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
    private var waiters: [ClientRequest] = []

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

    /// Attach a duplicate in-flight or queued query caller so it reuses this request's AX result.
    func attachWaiter(_ waiter: ClientRequest) -> Bool {
        stateLock.lock()
        if finished {
            let result = payload ?? ["status": "helper_error", "detail": "Bridge daemon request finished without payload."]
            stateLock.unlock()
            waiter.finish(with: result)
            return true
        }
        if cancelled {
            stateLock.unlock()
            return false
        }
        waiters.append(waiter)
        stateLock.unlock()
        return true
    }

    private func isSelfCancelled() -> Bool {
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

    func isCancelled() -> Bool {
        let selfGone = isSelfCancelled()
        if !selfGone { return false }
        stateLock.lock()
        let attached = waiters
        stateLock.unlock()
        if attached.isEmpty { return true }
        return attached.allSatisfy { $0.isCancelled() }
    }

    func finish(with result: [String: Any]) {
        stateLock.lock()
        guard !finished else {
            stateLock.unlock()
            return
        }
        finished = true
        payload = result
        let attached = waiters
        waiters.removeAll()
        stateLock.unlock()
        completion.signal()
        for waiter in attached {
            waiter.finish(with: result)
        }
    }

    func wait() -> [String: Any] {
        completion.wait()
        stateLock.lock()
        defer { stateLock.unlock() }
        return payload ?? ["status": "helper_error", "detail": "Bridge daemon request finished without payload."]
    }
}

final class BridgeDaemon {
    struct BinaryIdentity: Equatable {
        let inode: UInt64
        let size: Int64
        let mtimeSec: Int64
        let mtimeNsec: Int64
    }

    static func readBinaryIdentity(path: String) -> BinaryIdentity? {
        guard !path.isEmpty else { return nil }
        var st = stat()
        guard stat(path, &st) == 0 else { return nil }
        return BinaryIdentity(
            inode: UInt64(st.st_ino),
            size: Int64(st.st_size),
            mtimeSec: Int64(st.st_mtimespec.tv_sec),
            mtimeNsec: Int64(st.st_mtimespec.tv_nsec)
        )
    }

    static func binaryIdentityChanged(initial: BinaryIdentity?, current: BinaryIdentity?) -> Bool {
        guard let initial, let current else { return false }
        return initial != current
    }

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

    struct QueryCooldownEntry {
        let identity: QueryIdentity
        let finishedAt: TimeInterval
        let sidebarFingerprint: String
        let allowActionVersion: UInt64
        let terminal: Bool
        let payload: [String: Any]
    }

    func queryCacheTTL(terminal: Bool, phase: String? = nil) -> TimeInterval {
        if usesNativeLauncher {
            if !terminal && phase == "waiting_for_input" {
                return 12.0
            }
            return terminal ? 4.0 : 5.0
        }
        return terminal ? 2.0 : 2.5
    }

    let support: URL
    let socketURL: URL
    let readOnlyFolder: URL
    let allow: AutomaticConfirmation
    let condition = NSCondition()
    let confirmCondition = NSCondition()
    private var confirmWakeSeq: UInt64 = 0
    private var confirmDraining = false
    let windowArbiter = WindowArbiter()
    let latencyTracker = ActionLatencyTracker()
    static func highPriorityRank(_ action: String) -> Int {
        switch action {
        case "stop": return 0
        case "answer-input": return 1
        case "submit": return 2
        default: return 3
        }
    }

    static func pickFairHighPriorityIndex(
        ranks: [Int],
        convIDs: [String?],
        lastActiveConvID: String?,
        consecutiveLocalityHits: Int
    ) -> Int {
        guard !ranks.isEmpty else { return 0 }
        let topRank = ranks[0]
        guard topRank > 0, let prevConv = lastActiveConvID else { return 0 }
        if consecutiveLocalityHits >= 1,
           let otherIdx = ranks.indices.first(where: { ranks[$0] == topRank && convIDs[$0] != prevConv }) {
            return otherIdx
        }
        return 0
    }

    /// Window-lease stickiness: on maclator a single conversation switch takes ~10-12s, so a 6s
    /// elapsed cap evicts a freshly-loaded conversation on its very first timeout/yield and causes
    /// infinite ping-pong thrashing between queued sessions.
    static func isWindowLeaseActive(
        hasLastActive: Bool,
        usesNativeLauncher: Bool,
        consecutiveHits: Int,
        consecutiveElapsedMs: Int,
        lastActionIncomplete: Bool
    ) -> Bool {
        guard hasLastActive else { return false }
        let baseElapsedMs = (usesNativeLauncher == hostProfile.usesNativeLauncher) ? hostProfile.swiftBudgets.windowLeaseBaseMs : (usesNativeLauncher ? 26_000 : 6_000)
        if consecutiveHits < 3 && consecutiveElapsedMs < baseElapsedMs {
            return true
        }
        if usesNativeLauncher && lastActionIncomplete && consecutiveHits < 2 && consecutiveElapsedMs < 35_000 {
            return true
        }
        return false
    }

    /// Per-query execution slice budget: ensures maclator queries (especially cross-session
    /// switches and verifying_delivery) can complete ~11s selection + ~5s AX read without
    /// hitting ui_deadline at 12s whenever another session is queued.
    static func querySliceSeconds(
        usesNativeLauncher: Bool,
        otherSessionWaiting: Bool,
        sameAsLastActive: Bool,
        verifyDelivery: Bool
    ) -> TimeInterval {
        guard usesNativeLauncher else {
            return otherSessionWaiting ? 6.0 : 10.0
        }
        if sameAsLastActive {
            return otherSessionWaiting ? 14.0 : 20.0
        }
        if verifyDelivery {
            return otherSessionWaiting ? 24.0 : 28.0
        }
        return otherSessionWaiting ? 20.0 : 28.0
    }

    /// Each extra attachment requires a separate open-panel round trip. Under
    /// maclator a single image can already consume most of a 45-second slice.
    static func submitSliceSeconds(usesNativeLauncher: Bool, otherSessionWaiting: Bool,
                                   fileCount: Int) -> TimeInterval {
        guard fileCount > 0 else {
            if usesNativeLauncher { return otherSessionWaiting ? 18 : 25 }
            return otherSessionWaiting ? 12 : 18
        }
        let extra = TimeInterval(min(fileCount, 10) - 1)
        return usesNativeLauncher ? 75 + 16 * extra : 45 + 8 * extra
    }

    /// Per-snapshot execution slice budget: snapshots traverse the visible transcript AX rows
    /// (unlike queries which can stop at the latest turn), so long conversations under maclator
    /// need wider slices than 14s to finish reading after a turn settles.
    static func snapshotSliceSeconds(
        usesNativeLauncher: Bool,
        otherSessionWaiting: Bool,
        sameAsLastActive: Bool
    ) -> TimeInterval {
        guard usesNativeLauncher else {
            return otherSessionWaiting ? 6.0 : 10.0
        }
        if sameAsLastActive {
            return otherSessionWaiting ? 24.0 : 35.0
        }
        return otherSessionWaiting ? 30.0 : 40.0
    }

    /// Zero-AX sidebar fast-path eligibility for followSidebar snapshot polls: while the
    /// background sidebar watcher already confirms a bound conversation is still `.running`,
    /// `/sync` and watch-daemon polls do not need to lock the UI and scrape every transcript row.
    static func shouldUseCachedSidebarSnapshot(
        action: String,
        followSidebar: Bool?,
        conversationID: String?,
        limit: Int?,
        windowFound: Bool,
        ageSeconds: TimeInterval,
        usesNativeLauncher: Bool,
        entryStatus: SidebarTaskStatus?,
        chatSilentSeconds: TimeInterval? = nil,
        walGrowthAgeSeconds: TimeInterval? = nil
    ) -> Bool {
        guard action == "snapshot",
              followSidebar == true,
              let convID = conversationID, !convID.isEmpty,
              limit == nil,
              windowFound else {
            return false
        }
        let maxAge: TimeInterval = usesNativeLauncher ? 6.0 : 3.5
        guard ageSeconds >= 0 && ageSeconds < maxAge else { return false }
        guard entryStatus == .running else { return false }
        if let silent = chatSilentSeconds {
            let recentWalGrowth = walGrowthAgeSeconds.map { $0 >= 0 && $0 < 15.0 } ?? false
            if !recentWalGrowth && silent >= 45.0 {
                return false
            }
        }
        return true
    }

    /// Activity quiet window required before cold-parking an idle/completed conversation.
    /// Under maclator, switching away and back costs ~13-14s of AX selection and often stalls
    /// AXWindows for several seconds, so keep idle multi-turn sessions leased for 5 minutes.
    static func idleParkSuppressWindowSeconds(
        usesNativeLauncher: Bool,
        configuredCooldown: TimeInterval
    ) -> TimeInterval {
        let floor: TimeInterval = (usesNativeLauncher == hostProfile.usesNativeLauncher) ? hostProfile.swiftBudgets.idleParkFloorS : (usesNativeLauncher ? 300.0 : 180.0)
        return max(floor, configuredCooldown)
    }

    /// Unified scheduler policy for Window Parking:
    /// 1. Never park while other sessions have queued work, in-flight UI/queries, or a due WatchHub poll.
    /// 2. While the displayed session is actively streaming (`.running` or WAL growing) and Zero-AX
    ///    monitoring (`ChatStoreWatcher` / diagnostic watcher) is healthy, proactively park to `new_chat`
    ///    after a brief post-submit settle window (5s maclator / 8s native) to cut SwiftUI/AttributeGraph/GPU redraws.
    /// 3. While the displayed session is idle/completed, hold the Window Lease for multi-turn locality
    ///    (5m maclator / 3m native) and only cold-park after true inactivity.
    static func decideWindowPark(
        idleParkEnabled: Bool,
        usesNativeLauncher: Bool,
        configuredCooldown: TimeInterval,
        hasQueuedWork: Bool,
        inFlightUI: Bool,
        inFlightQuery: Bool,
        hasOtherDueWatchJob: Bool,
        selectedConvID: String?,
        selectedStatus: SidebarTaskStatus?,
        walStreamingFresh: Bool,
        zeroAXMonitoringHealthy: Bool,
        secondsSinceLastActivity: TimeInterval,
        secondsSinceLastSubmit: TimeInterval,
        verifyingDelivery: Bool = false
    ) -> WindowParkDirective {
        guard idleParkEnabled else { return .suppress(reason: "disabled") }
        guard !hasQueuedWork && !inFlightUI && !inFlightQuery && !hasOtherDueWatchJob else {
            return .suppress(reason: "scheduler_busy")
        }
        guard let selectedConvID, !selectedConvID.isEmpty else {
            return .suppress(reason: "already_parked")
        }
        if selectedStatus == .attention || selectedStatus == .failed {
            return .suppress(reason: "needs_attention")
        }
        if verifyingDelivery {
            return .suppress(reason: "verifying_delivery")
        }
        let isStreaming = (selectedStatus == .running) || walStreamingFresh
        if isStreaming {
            if zeroAXMonitoringHealthy {
                let settleGrace: TimeInterval = (usesNativeLauncher == hostProfile.usesNativeLauncher) ? hostProfile.swiftBudgets.idleParkSettleGraceS : (usesNativeLauncher ? 25.0 : 8.0)
                if secondsSinceLastActivity >= settleGrace && secondsSinceLastSubmit >= settleGrace {
                    return WindowParkDirective(
                        allowPark: true,
                        reason: "streaming_offload",
                        requireStreamingOnly: true,
                        cooldownSeconds: settleGrace
                    )
                }
                return .suppress(reason: "streaming_settle")
            }
            let fallbackWindow = max(30.0, configuredCooldown)
            if secondsSinceLastActivity >= fallbackWindow && secondsSinceLastSubmit >= fallbackWindow {
                return WindowParkDirective(
                    allowPark: true,
                    reason: "streaming_offload_no_wal",
                    requireStreamingOnly: true,
                    cooldownSeconds: fallbackWindow
                )
            }
            return .suppress(reason: "streaming_wait_no_wal")
        }
        let coldIdleWindow = idleParkSuppressWindowSeconds(
            usesNativeLauncher: usesNativeLauncher,
            configuredCooldown: configuredCooldown
        )
        if secondsSinceLastActivity >= coldIdleWindow {
            return WindowParkDirective(
                allowPark: true,
                reason: "cold_idle_reclaim",
                requireStreamingOnly: false,
                cooldownSeconds: coldIdleWindow
            )
        }
        return .suppress(reason: "lease_held_idle")
    }

    /// Cooperative Allow-scan preemption budget for queries: preserves fast 4s preemption when an
    /// Allow button actually needs the window, while giving maclator background queries 16-22s so
    /// they do not abort mid-selection at 10s.
    static func queryAllowDeadlineSeconds(
        usesNativeLauncher: Bool,
        isCompletedRead: Bool,
        verifyDelivery: Bool,
        allowNeedsWindow: Bool,
        hasPins: Bool,
        isUnbound: Bool
    ) -> TimeInterval {
        if allowNeedsWindow {
            return usesNativeLauncher ? 4.0 : 1.0
        }
        if isCompletedRead {
            return usesNativeLauncher ? 18.0 : 8.0
        }
        if verifyDelivery {
            return usesNativeLauncher ? 22.0 : 4.5
        }
        if hasPins && isUnbound {
            return usesNativeLauncher ? 16.0 : 3.5
        }
        if hasPins {
            return usesNativeLauncher ? 16.0 : 4.0
        }
        return usesNativeLauncher ? 20.0 : 3.5
    }
    var highPriorityQueue: [ClientRequest] = []
    var normalQueue: [ClientRequest] = []
    var pendingSubmits = 0
    var pendingStops = 0
    var inFlightHighPriority = false
    var inFlightStop = false
    var draining = false
    private let axObserverGroup = DispatchGroup()
    private let workerGroup = DispatchGroup()
    var inFlightUI = false
    var inFlightQuery: (convID: String, identity: QueryIdentity, job: ClientRequest)?
    var lastActiveConvID: String?
    var consecutiveLocalityHits = 0
    var consecutiveLocalityElapsedMs = 0
    var activeHandlers = 0
    var axEventPending = false
    var lastAXWakeAt: TimeInterval = 0
    var diagnosticAllowPending = false
    var lastLightweightDiagAllowAt: TimeInterval = 0
    var diagnosticCompletionPending = false
    var confirmHintPending = false
    var currentConfirmLeasePriority: WindowLeasePriority?

    var lastDiagnosticLogAliveAt: TimeInterval = 0
    var chatStoreDirtyConvs: Set<String> = []
    var chatStoreSummaries: [String: ChatStoreSummary] = [:]
    var chatStoreLastBytesGrowthAt: [String: TimeInterval] = [:]
    var submitBaselineTurns: [String: (userTurns: Int, assistantTurns: Int, recordedAt: TimeInterval)] = [:]
    var lastChatStoreAliveAt: TimeInterval = 0
    var lastChatStoreWriteAt: TimeInterval = 0
    var activeChatStorePath: String?
    struct LiveThoughtSnapshot {
        var text: String
        var action: String
        var seq: UInt64
        var updatedAt: TimeInterval
    }

    var liveToolState = LiveToolState()
    var liveAppFlowStage: String = ""
    var liveAppFlowAt: TimeInterval = 0
    var liveProgressSeq: UInt64 = 0
    var liveThoughtsByConv: [String: LiveThoughtSnapshot] = [:]
    var recentMcpDetail: (tool: String, summary: String, phase: String, ms: Int, ok: Bool, at: TimeInterval)?
    var latestSidebar: SidebarSnapshot = .empty
    var sidebarVersion: UInt64 = 0
    var recentQueryResults: [String: QueryCooldownEntry] = [:]
    var watchedSessions: [String: WatchEntry] = [:]
    var watchSnapshotSeq: UInt64 = 0
    var completedReadCooldown: [String: TimeInterval] = [:]
    var lastUnboundMiss: (marker: String, selection: String?, delay: TimeInterval, until: TimeInterval)?
    var allowActionVersion: UInt64 = 0
    var lastScrollRevealAt: [String: TimeInterval] = [:]
    var lastCachePruneAt: TimeInterval = 0
    var lastMemoryReclaimAt: TimeInterval = 0
    var lastActivityTime: TimeInterval = 0
    var lastSubmitAt: TimeInterval = 0
    var lastParkedAt: TimeInterval = 0
    var lastParkReason: String = ""
    var lastAction: String = ""
    var lastActionStatus: String = ""
    var lastActionMs: Int = 0
    var lastActionAt: TimeInterval = 0
    let executablePath: String
    let initialBinaryIdentity: BinaryIdentity?
    var listenFD: Int32 = -1
    var sigtermSource: DispatchSourceSignal?
    var sigintSource: DispatchSourceSignal?

    init(support: URL) {
        self.support = support
        self.socketURL = support.appendingPathComponent("bridge.sock")
        self.readOnlyFolder = support.appendingPathComponent("daemon-readonly")
        try? FileManager.default.createDirectory(at: self.readOnlyFolder, withIntermediateDirectories: true)
        let execPath = Bundle.main.executablePath ?? CommandLine.arguments.first ?? ""
        self.executablePath = execPath
        self.initialBinaryIdentity = Self.readBinaryIdentity(path: execPath)
        let logURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/gemini-desktop-bridge.allow.log")
        weak var daemonRef: BridgeDaemon?
        self.allow = AutomaticConfirmation(
            support: support,
            logURL: logURL,
            interruptedHook: {
                daemonRef?.shouldInterruptConfirmation() ?? false
            },
            onThoughtCaptured: { session, action, text in
                daemonRef?.recordAllowThought(session: session, action: action, text: text)
            },
            onPressMeasured: { action, ms in
                daemonRef?.latencyTracker.record("confirm:\(action)", ms: ms)
            }
        )
        daemonRef = self
    }

    func recordAllowThought(session: String, action: String, text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let convID = canonicalKey(session)
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        condition.lock()
        if let prev = liveThoughtsByConv[convID],
           prev.text == trimmed,
           (uptimeNow - prev.updatedAt) < 1.0 {
            condition.unlock()
            return
        }
        liveProgressSeq &+= 1
        liveThoughtsByConv[convID] = LiveThoughtSnapshot(
            text: trimmed,
            action: action,
            seq: liveProgressSeq,
            updatedAt: uptimeNow
        )
        condition.broadcast()
        condition.unlock()
    }

    func isBinaryStale() -> Bool {
        guard let initial = initialBinaryIdentity else { return false }
        return Self.binaryIdentityChanged(initial: initial, current: Self.readBinaryIdentity(path: executablePath))
    }

    func pruneStaleCachesLocked(uptimeNow: TimeInterval) {
        guard (uptimeNow - lastCachePruneAt) >= 60.0 else { return }
        lastCachePruneAt = uptimeNow
        let wallNow = Date().timeIntervalSince1970
        if !submitBaselineTurns.isEmpty {
            submitBaselineTurns = submitBaselineTurns.filter { (uptimeNow - $0.value.recordedAt) < 120.0 }
        }
        if !chatStoreLastBytesGrowthAt.isEmpty {
            chatStoreLastBytesGrowthAt = chatStoreLastBytesGrowthAt.filter { (uptimeNow - $0.value) < 300.0 }
        }
        if !liveThoughtsByConv.isEmpty {
            liveThoughtsByConv = liveThoughtsByConv.filter { (uptimeNow - $0.value.updatedAt) < 600.0 }
        }
        if !completedReadCooldown.isEmpty {
            completedReadCooldown = completedReadCooldown.filter { $0.value > uptimeNow }
        }
        if !lastScrollRevealAt.isEmpty {
            lastScrollRevealAt = lastScrollRevealAt.filter { (uptimeNow - $0.value) < 300.0 }
        }
        if !recentQueryResults.isEmpty {
            recentQueryResults = recentQueryResults.filter { (wallNow - $0.value.finishedAt) < 60.0 }
        }
        if !watchedSessions.isEmpty {
            watchedSessions = watchedSessions.filter { $0.value.expiresAt > wallNow }
        }
        allow.pruneStaleCaches(now: wallNow)
        if (uptimeNow - lastMemoryReclaimAt) >= 300.0 {
            lastMemoryReclaimAt = uptimeNow
            DaemonRuntime.reclaimUnusedMemory()
        }
    }

    func wakeConfirmationWorker(draining: Bool = false) {
        confirmCondition.lock()
        if draining { confirmDraining = true }
        confirmWakeSeq &+= 1
        confirmCondition.signal()
        confirmCondition.unlock()
    }

    func currentConfirmWakeSeq() -> UInt64 {
        confirmCondition.lock()
        defer { confirmCondition.unlock() }
        return confirmWakeSeq
    }

    func waitConfirmationWake(since seq: UInt64, timeout: TimeInterval) {
        confirmCondition.lock()
        defer { confirmCondition.unlock() }
        if confirmWakeSeq == seq && !confirmDraining {
            confirmCondition.wait(until: Date(timeIntervalSinceNow: max(0.03, timeout)))
        }
    }

    func notifyConfirmationHint() {
        condition.lock()
        confirmHintPending = true
        condition.unlock()
        wakeConfirmationWorker()
    }

    func notifyAXEvent() {
        let now = ProcessInfo.processInfo.systemUptime
        var shouldWakeConfirm = false
        condition.lock()
        if now - lastAXWakeAt >= 0.05 {
            lastAXWakeAt = now
            axEventPending = true
            shouldWakeConfirm = true
            condition.broadcast()
        }
        condition.unlock()
        if shouldWakeConfirm {
            wakeConfirmationWorker()
        }
    }

    func axObserverLoop() {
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
        var processCache = GeminiProcessCache(refreshInterval: 5.0)
        DaemonRuntime.runLoop {
            condition.lock()
            let stop = draining
            condition.unlock()
            if stop { return false }
            let livePID = processCache.currentPID(bundleID: geminiID)
            if livePID != observedPID {
                if let obs = observer {
                    CFRunLoopRemoveSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(obs), .defaultMode)
                }
                observer = nil
                appElement = nil
                observedPID = 0
                if livePID > 0, cachedAXIsProcessTrusted() {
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
            return true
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

    func isCompletedResultQueryLocked(_ request: Request) -> Bool {
        guard request.action == "query",
              let rawID = request.conversationID,
              let convID = canonicalConversationID(rawID),
              let entry = latestSidebar.entries[convID] else {
            return false
        }
        // Gemini Desktop clears the "准备就绪" badge as soon as a completed session is selected
        // (or if it finished while already selected), leaving its sidebar status `.unlabelled`.
        let readable = entry.status.hasResult ||
            (entry.status == .unlabelled && request.allowUnlabelledLookup != false)
        guard readable else { return false }
        let now = ProcessInfo.processInfo.systemUptime
        if let until = completedReadCooldown[convID], now < until {
            return false
        }
        return true
    }

    func shouldInterruptConfirmation() -> Bool {
        condition.lock()
        let stop = draining || pendingStops > 0 || inFlightStop
        let holderPriority = currentConfirmLeasePriority ?? .backgroundConfirm
        let hasQueuedUrgentControl = highPriorityQueue.contains {
            $0.request.action == "stop" || $0.request.action == "answer-input"
        }
        let hasQueuedHigh = pendingSubmits > 0 || !highPriorityQueue.isEmpty
        condition.unlock()
        if stop || hasQueuedUrgentControl { return true }
        if holderPriority >= .backgroundConfirm && hasQueuedHigh { return true }
        return windowArbiter.shouldPreempt(holderPriority: holderPriority)
    }

    func isDraining() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining
    }

    func beginShutdown() {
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

        windowArbiter.shutdown()
        wakeConfirmationWorker(draining: true)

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

    func bindSocket() throws -> Int32 {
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

        allow.log("BridgeDaemon started pid=\(getpid()) mode=async_arbiter")
        DaemonRuntime.spawnThread(name: "bridge.accept") { [weak self] in
            self?.acceptLoop()
        }
        axObserverGroup.enter()
        DaemonRuntime.spawnThread(name: "bridge.ax-observer") {
            defer { self.axObserverGroup.leave() }
            self.axObserverLoop()
        }
        DaemonRuntime.spawnThread(name: "bridge.diagnostic-log") { [weak self] in
            self?.diagnosticLogLoop()
        }
        workerGroup.enter()
        DaemonRuntime.spawnThread(name: "bridge.confirm-worker") {
            defer { self.workerGroup.leave() }
            self.confirmationWorkerLoop(priorityLock: priority)
        }

        schedulerWorkerLoop()

        let drainDeadline = Date(timeIntervalSinceNow: 15.0)
        condition.lock()
        while activeHandlers > 0 && Date() < drainDeadline {
            condition.wait(until: drainDeadline)
        }
        condition.unlock()
        // Wait for confirmationWorkerLoop to release priorityLock and exit before run() closes it.
        _ = workerGroup.wait(timeout: .now() + 5.0)
        // Wait for axObserverLoop to remove notifications and exit before run() returns
        // so its unretained refcon pointer can never dangle during teardown.
        _ = axObserverGroup.wait(timeout: .now() + 3.0)
        allow.log("BridgeDaemon stopped")
    }

    func acceptLoop() {
        DaemonRuntime.runLoop {
            condition.lock()
            let fd = listenFD
            let stop = draining
            condition.unlock()
            if stop || fd < 0 { return false }

            var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let polled = Darwin.poll(&pfd, 1, 200)
            if polled <= 0 { return true }

            var addr = sockaddr_un()
            var len = socklen_t(MemoryLayout<sockaddr_un>.size)
            let clientFD = withUnsafeMutablePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                    Darwin.accept(fd, sockPtr, &len)
                }
            }
            if clientFD < 0 { return true }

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
                return true
            }
            activeHandlers += 1
            condition.unlock()

            DaemonRuntime.spawnThread(name: "bridge.client-handler") { [weak self] in
                self?.handleClient(clientFD)
            }
            return true
        }
    }

    func readLine(from fd: Int32, timeoutMs: Int32 = 2000) -> (line: Data, remainder: Data)? {
        var empty = Data()
        return readLine(from: fd, pending: &empty, timeoutMs: timeoutMs)
    }

    func readLine(from fd: Int32, pending: inout Data, timeoutMs: Int32 = 2000) -> (line: Data, remainder: Data)? {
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
    func sendJSON(_ payload: [String: Any], to fd: Int32) -> Bool {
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

    func requiresKeyboardEvents(_ request: Request) -> Bool {
        guard BridgeInputMode.load(support).allowsForeground else { return false }
        if request.action == "quota" { return true }
        if request.action == "submit" {
            // Any submission can fall back to paste or keyboard shortcuts.
            // Let the Python caller use the helper app when this daemon lacks
            // keyboard-event permission.
            return true
        }
        return false
    }

    func handleClient(_ fd: Int32) {
        defer {
            Darwin.close(fd)
            condition.lock()
            activeHandlers = max(0, activeHandlers - 1)
            condition.broadcast()
            condition.unlock()
        }
        var firstRequest = true
        var pending = Data()
        DaemonRuntime.runLoop {
            let timeoutMs: Int32 = firstRequest ? 2000 : 15000
            guard let frame = readLine(from: fd, pending: &pending, timeoutMs: timeoutMs) else { return false }
            guard let request = try? JSONDecoder().decode(Request.self, from: frame.line) else {
                sendJSON(["status": "invalid_request", "detail": "Malformed daemon request.", "may_have_submitted": false], to: fd)
                return false
            }
            firstRequest = false
            return handleSingleRequest(fd: fd, frame: frame, pending: &pending, request: request)
        }
    }

    func handleSingleRequest(fd: Int32, frame: (line: Data, remainder: Data), pending: inout Data, request: Request) -> Bool {
        if request.action == "watch_register" {
            pending = frame.remainder
            guard let rawConvID = request.conversationID, !rawConvID.isEmpty else {
                return sendJSON(["status": "invalid_request", "detail": "watch_register requires conversationID."], to: fd)
            }
            let convID = canonicalKey(rawConvID)
            let priority = min(max(request.watchPriority ?? 1, 0), 2)
            let ttl = min(max(request.watchTTL ?? 60.0, 10.0), 300.0)
            let now = Date().timeIntervalSince1970
            condition.lock()
            lastActivityTime = now
            watchedSessions = watchedSessions.filter { $0.value.expiresAt > now }
            if var existing = watchedSessions[convID] {
                existing.priority = priority
                existing.expiresAt = max(existing.expiresAt, now + ttl)
                if request.marker?.isEmpty == false {
                    if !Self.sameWatchTarget(existing.sampleRequest, request) {
                        existing.lastPayload = nil
                        recentQueryResults.removeValue(forKey: convID)
                        watchSnapshotSeq &+= 1
                        existing.snapshotVersion = watchSnapshotSeq
                    }
                    existing.sampleRequest = request
                }
                watchedSessions[convID] = existing
            } else {
                watchSnapshotSeq &+= 1
                watchedSessions[convID] = WatchEntry(
                    convID: convID,
                    rawConvID: rawConvID,
                    priority: priority,
                    expiresAt: now + ttl,
                    lastPolledAt: 0,
                    snapshotVersion: watchSnapshotSeq,
                    lastPayload: nil,
                    sampleRequest: request.marker?.isEmpty == false ? request : nil
                )
            }
            let ver = watchedSessions[convID]?.snapshotVersion ?? watchSnapshotSeq
            let count = watchedSessions.count
            condition.broadcast()
            condition.unlock()
            return sendJSON(["status": "ok", "conv_id": convID, "version": ver, "watched_count": count], to: fd)
        }
        if request.action == "watch_unregister" {
            pending = frame.remainder
            guard let rawConvID = request.conversationID, !rawConvID.isEmpty else {
                return sendJSON(["status": "invalid_request", "detail": "watch_unregister requires conversationID."], to: fd)
            }
            let convID = canonicalKey(rawConvID)
            condition.lock()
            watchedSessions.removeValue(forKey: convID)
            let count = watchedSessions.count
            condition.unlock()
            return sendJSON(["status": "ok", "conv_id": convID, "watched_count": count], to: fd)
        }
        if request.action == "watch_snapshot" {
            pending = frame.remainder
            guard let rawConvID = request.conversationID, !rawConvID.isEmpty else {
                return sendJSON(["status": "invalid_request", "detail": "watch_snapshot requires conversationID."], to: fd)
            }
            let convID = canonicalKey(rawConvID)
            let sinceVer = request.sinceVersion ?? 0
            let sinceProgressVer = request.sinceProgressVersion ?? 0
            let longPollSecs = TimeInterval(min(max(request.longPollMs ?? 0, 0), 5000)) / 1000.0
            let pollUntil = min(request.deadline - 0.5, Date().timeIntervalSince1970 + longPollSecs)
            condition.lock()
            while true {
                let now = Date().timeIntervalSince1970
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                let entry = watchedSessions[convID]
                let ver = entry?.snapshotVersion ?? 0
                let payload = watchPayloadLocked(for: convID, entry: entry)
                let sbEntry = sidebarEntry(for: convID)
                let sbStatus = sbEntry.map { "\($0.status)" } ?? ""
                let progressInfo = buildProgressPayloadLocked(
                    for: convID,
                    now: now,
                    uptimeNow: uptimeNow,
                    subscribeStartedUptime: 0,
                    sidebarStatus: sbStatus
                )
                let progressVer = liveProgressSeq
                if draining {
                    condition.unlock()
                    return sendJSON(["status": "daemon_restarting", "version": ver], to: fd)
                }
                let hasFreshVersion = payload != nil && (sinceVer == 0 || ver > sinceVer)
                let hasFreshThought = progressInfo != nil &&
                    ((progressInfo?.payload["thought_seq"] as? UInt64 ?? 0) > sinceProgressVer)
                let hasFreshProgress = progressInfo != nil &&
                    ((sinceProgressVer > 0 && progressVer > sinceProgressVer) || hasFreshThought)
                if hasFreshVersion || hasFreshProgress || now >= pollUntil {
                    var resp: [String: Any] = [
                        "status": hasFreshVersion ? "ready" : "unchanged",
                        "conv_id": convID,
                        "version": ver,
                        "cached": true,
                        "sidebar_version": sidebarVersion,
                        "progress_version": progressVer,
                    ]
                    for (k, v) in chatActivityFieldsLocked(for: convID, now: now) {
                        resp[k] = v
                    }
                    if let sbEntry {
                        resp["sidebar_status"] = sbStatus
                        resp["sidebar_selected"] = sbEntry.selected
                    }
                    if hasFreshVersion, let payload {
                        resp["payload"] = payload
                    }
                    if let pInfo = progressInfo {
                        resp["progress"] = pInfo.payload
                    }
                    condition.unlock()
                    return sendJSON(resp, to: fd)
                }
                let slice = Date(timeIntervalSinceNow: min(0.1, max(0.02, pollUntil - now)))
                condition.wait(until: slice)
            }
        }
        if request.action == "watch_subscribe" {
            pending = frame.remainder
            guard let rawConvID = request.conversationID, !rawConvID.isEmpty else {
                return sendJSON(["status": "invalid_request", "detail": "watch_subscribe requires conversationID."], to: fd)
            }
            let convID = canonicalKey(rawConvID)
            let priority = min(max(request.watchPriority ?? 2, 0), 2)
            let ttl = min(max(request.watchTTL ?? 120.0, 15.0), 600.0)
            let startNow = Date().timeIntervalSince1970
            let streamDeadline = min(request.deadline, startNow + 300.0)
            condition.lock()
            watchedSessions = watchedSessions.filter { $0.value.expiresAt > startNow }
            if var existing = watchedSessions[convID] {
                existing.priority = max(existing.priority, priority)
                existing.expiresAt = max(existing.expiresAt, startNow + ttl)
                if request.marker?.isEmpty == false {
                    if !Self.sameWatchTarget(existing.sampleRequest, request) {
                        existing.lastPayload = nil
                        recentQueryResults.removeValue(forKey: convID)
                        watchSnapshotSeq &+= 1
                        existing.snapshotVersion = watchSnapshotSeq
                    }
                    existing.sampleRequest = request
                }
                watchedSessions[convID] = existing
            } else {
                watchSnapshotSeq &+= 1
                watchedSessions[convID] = WatchEntry(
                    convID: convID,
                    rawConvID: rawConvID,
                    priority: priority,
                    expiresAt: startNow + ttl,
                    lastPolledAt: 0,
                    snapshotVersion: watchSnapshotSeq,
                    lastPayload: nil,
                    sampleRequest: request.marker?.isEmpty == false ? request : nil
                )
            }
            condition.broadcast()
            condition.unlock()

            var lastSentVer = request.sinceVersion ?? 0
            var lastSentSidebarVer: UInt64 = 0
            var lastSentSidebarStatus = ""
            var lastSentProgressSig = ""
            var lastSentProgressBytes: Int64 = -1
            var lastSentProgressAt: TimeInterval = 0
            let subscribeStartedUptime = ProcessInfo.processInfo.systemUptime
            var lastHeartbeatAt = startNow
            var peekByte: UInt8 = 0
            while true {
                var pfd = pollfd(fd: fd, events: Int16(POLLIN | POLLHUP | POLLERR), revents: 0)
                if Darwin.poll(&pfd, 1, 0) > 0 {
                    if (pfd.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 { return false }
                    if (pfd.revents & Int16(POLLIN)) != 0 {
                        let peeked = Darwin.recv(fd, &peekByte, 1, MSG_PEEK)
                        if peeked <= 0 { return false }
                    }
                }
                let now = Date().timeIntervalSince1970
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                condition.lock()
                if draining {
                    let ver = watchedSessions[convID]?.snapshotVersion ?? lastSentVer
                    condition.unlock()
                    sendJSON(["event": "daemon_restarting", "status": "daemon_restarting", "conv_id": convID, "version": ver], to: fd)
                    return false
                }
                if var entry = watchedSessions[convID], entry.expiresAt - now < 30.0 {
                    entry.expiresAt = now + ttl
                    watchedSessions[convID] = entry
                }
                let entry = watchedSessions[convID]
                let ver = entry?.snapshotVersion ?? 0
                let payload = watchPayloadLocked(for: convID, entry: entry)
                let sbEntry = sidebarEntry(for: convID)
                let sbStatus = sbEntry.map { "\($0.status)" } ?? ""
                let sbVer = sidebarVersion
                let hasNewPayload = payload != nil && ver > lastSentVer
                let hasSidebarChange = sbVer > lastSentSidebarVer && !sbStatus.isEmpty && sbStatus != lastSentSidebarStatus
                let progressInfo = buildProgressPayloadLocked(
                    for: convID,
                    now: now,
                    uptimeNow: uptimeNow,
                    subscribeStartedUptime: subscribeStartedUptime,
                    sidebarStatus: sbStatus
                )
                let progressVer = liveProgressSeq
                let hasProgressChange: Bool
                if let pInfo = progressInfo {
                    if pInfo.sig != lastSentProgressSig {
                        hasProgressChange = true
                    } else if pInfo.bytes != lastSentProgressBytes &&
                        abs(pInfo.bytes - lastSentProgressBytes) >= 512 &&
                        (now - lastSentProgressAt) >= 1.5 {
                        hasProgressChange = true
                    } else {
                        hasProgressChange = false
                    }
                } else {
                    hasProgressChange = false
                }
                let activityFields = chatActivityFieldsLocked(for: convID, now: now)
                let needsHeartbeat = (now - lastHeartbeatAt) >= 15.0
                if hasNewPayload, let payload {
                    condition.unlock()
                    var msg: [String: Any] = [
                        "event": "snapshot",
                        "status": "ready",
                        "conv_id": convID,
                        "version": ver,
                        "sidebar_version": sbVer,
                        "payload": payload,
                    ]
                    for (k, v) in activityFields { msg[k] = v }
                    if let sbEntry {
                        msg["sidebar_status"] = sbStatus
                        msg["sidebar_selected"] = sbEntry.selected
                    }
                    if !sendJSON(msg, to: fd) { return false }
                    lastSentVer = ver
                    lastSentSidebarVer = sbVer
                    lastSentSidebarStatus = sbStatus
                    lastHeartbeatAt = now
                    continue
                }
                if hasProgressChange, let pInfo = progressInfo {
                    condition.unlock()
                    var msg: [String: Any] = [
                        "event": "progress",
                        "status": "unchanged",
                        "conv_id": convID,
                        "version": ver,
                        "sidebar_version": sbVer,
                        "progress_version": progressVer,
                        "progress": pInfo.payload,
                    ]
                    for (k, v) in activityFields { msg[k] = v }
                    if !sbStatus.isEmpty { msg["sidebar_status"] = sbStatus }
                    if !sendJSON(msg, to: fd) { return false }
                    lastSentProgressSig = pInfo.sig
                    lastSentProgressBytes = pInfo.bytes
                    lastSentProgressAt = now
                    lastHeartbeatAt = now
                    continue
                }
                if hasSidebarChange {
                    condition.unlock()
                    var msg: [String: Any] = [
                        "event": "sidebar",
                        "status": "unchanged",
                        "conv_id": convID,
                        "version": ver,
                        "sidebar_version": sbVer,
                        "sidebar_status": sbStatus,
                    ]
                    for (k, v) in activityFields { msg[k] = v }
                    if let sbEntry {
                        msg["sidebar_selected"] = sbEntry.selected
                    }
                    if !sendJSON(msg, to: fd) { return false }
                    lastSentSidebarVer = sbVer
                    lastSentSidebarStatus = sbStatus
                    lastHeartbeatAt = now
                    continue
                }
                if now >= streamDeadline {
                    condition.unlock()
                    sendJSON(["event": "timeout", "status": "unchanged", "conv_id": convID, "version": lastSentVer], to: fd)
                    return false
                }
                if needsHeartbeat {
                    condition.unlock()
                    var msg: [String: Any] = [
                        "event": "heartbeat",
                        "status": "unchanged",
                        "conv_id": convID,
                        "version": ver,
                        "sidebar_version": sbVer,
                    ]
                    for (k, v) in activityFields { msg[k] = v }
                    if !sbStatus.isEmpty { msg["sidebar_status"] = sbStatus }
                    if !sendJSON(msg, to: fd) { return false }
                    lastHeartbeatAt = now
                    continue
                }
                let slice = Date(timeIntervalSinceNow: min(0.2, max(0.02, streamDeadline - now)))
                condition.wait(until: slice)
                condition.unlock()
            }
        }
        if request.action == "submit-readiness" {
            pending = frame.remainder
            condition.lock()
            let recent = latestSidebar.windowFound && Date().timeIntervalSince1970 - latestSidebar.updatedAt < 15
            condition.unlock()
            let state = submissionReadiness(support: support, display: allow.agentDisplay,
                                            deadline: request.deadline, recentSidebar: recent)
            return sendJSON(["status": state, "pid": getpid()], to: fd)
        }
        if request.action == "health" || request.action == "ping" {
            let state = !cachedAXIsProcessTrusted() ? "accessibility_required" : (allow.paused ? "paused" : "running")
            pending = frame.remainder
            var result: [String: Any] = request.action == "health"
                ? nativeHealth(deadline: request.deadline) : ["status": "ready"]
            result["keyboard_events"] = cachedCGPreflightPostEventAccess()
            result["allow"] = state
            result["daemon"] = true
            result["pid"] = getpid()
            result["submission_probe"] = true
            result["binary_stale"] = isBinaryStale()
            let uptimeNow = ProcessInfo.processInfo.systemUptime
            let wallNow = Date().timeIntervalSince1970
            condition.lock()
            if request.action == "health",
               result["status"] as? String == "app_unresponsive",
               allow.axConsecutiveTimeouts == 0,
               latestSidebar.windowFound,
               latestSidebar.updatedAt > 0,
               wallNow - latestSidebar.updatedAt < 10.0 {
                result["status"] = "ready"
                result["health_cached"] = true
            }
            result["ui_busy"] = inFlightUI
            result["queued"] = highPriorityQueue.count + normalQueue.count
            result["diag_watcher_active"] = lastDiagnosticLogAliveAt > 0 &&
                (uptimeNow - lastDiagnosticLogAliveAt) < 60.0
            result["chat_store_active"] = lastChatStoreAliveAt > 0 &&
                (uptimeNow - lastChatStoreAliveAt) < 120.0
            if lastChatStoreWriteAt > 0 {
                result["chat_store_write_age_s"] = ((uptimeNow - lastChatStoreWriteAt) * 10).rounded() / 10
            }
            result["chat_store_tracked"] = chatStoreSummaries.count
            result["live_progress_seq"] = liveProgressSeq
            if liveToolState.phase == "running" && uptimeNow - liveToolState.updatedAt < 180.0 {
                result["live_tool"] = liveToolState.tool
                if !liveToolState.detail.isEmpty {
                    result["live_tool_detail"] = liveToolState.detail
                }
            }
            if let leaseConv = lastActiveConvID {
                result["window_lease_conv"] = leaseConv
            }
            result["window_parked"] = (lastActiveConvID == nil && latestSidebar.windowFound)
            if !lastParkReason.isEmpty {
                result["last_park_reason"] = lastParkReason
            }
            if let selectedConv = latestSidebar.selectedID ?? lastActiveConvID {
                result["last_selected_conversation_id"] = selectedConv
            }
            if !lastAction.isEmpty {
                result["last_action"] = lastAction
                result["last_action_status"] = lastActionStatus
                result["last_action_ms"] = lastActionMs
                result["last_action_at"] = (lastActionAt * 10).rounded() / 10
            }
            condition.unlock()
            result["confirmation_async"] = true
            result["ax_backoff_s"] = (allow.axBackoffRemaining * 10).rounded() / 10
            result["ax_consecutive_timeouts"] = allow.axConsecutiveTimeouts
            for (k, v) in allow.observabilityMetrics() {
                result[k] = v
            }
            for (k, v) in windowArbiter.observabilityMetrics() {
                result[k] = v
            }
            let latencySnap = latencyTracker.snapshot()
            if !latencySnap.isEmpty {
                result["latency_ms"] = latencySnap
            }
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
            let chatAlive = lastChatStoreAliveAt > 0
            let chatSummaries = chatAlive ? chatStoreSummaries : [:]
            condition.unlock()
            let entries: [[String: Any]] = snap.entries.values
                .sorted { ($0.selected ? 0 : 1, $0.id) < ($1.selected ? 0 : 1, $1.id) }
                .map { entry in
                    var dict: [String: Any] = [
                        "id": entry.id,
                        "status": "\(entry.status)",
                        "selected": entry.selected,
                        "title": entry.title,
                        "description": entry.description,
                    ]
                    if let canon = canonicalConversationID(entry.id),
                       let summary = chatSummaries[canon],
                       summary.updatedAt > 0 {
                        let chatUpdatedUnix = Date(timeIntervalSinceReferenceDate: summary.updatedAt).timeIntervalSince1970
                        dict["chat_updated_at"] = chatUpdatedUnix
                        dict["chat_silent_seconds"] = max(0.0, now - chatUpdatedUnix)
                    }
                    return dict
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
        guard cachedAXIsProcessTrusted() else {
            _ = sendJSON([
                "status": "accessibility_required",
                "detail": "Enable Gemini Desktop Bridge in System Settings → Privacy & Security → Accessibility.",
                "may_have_submitted": false,
                "retry_safe": true,
            ], to: fd)
            return false
        }
        if requiresKeyboardEvents(request) && !cachedCGPreflightPostEventAccess() {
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
                // Zero-AX delivery verification via ChatInfo2.store WAL: if a new user turn was
                // persisted after submit and no assistant reply row exists yet, confirm running without AX.
                if request.verifyDelivery == true,
                   let baseline = submitBaselineTurns[convID],
                   ProcessInfo.processInfo.systemUptime - baseline.recordedAt < 120.0,
                   let summary = chatStoreSummaries[convID],
                   summary.userTurns > baseline.userTurns,
                   summary.assistantTurns == baseline.assistantTurns {
                    let sbStatus = latestSidebar.entries[convID]?.status
                    let needsImmediateAX = sbStatus?.hasResult == true || sbStatus == .attention || sbStatus == .failed
                    if !needsImmediateAX {
                        submitBaselineTurns.removeValue(forKey: convID)
                        let walResp: [String: Any] = [
                            "status": "running",
                            "phase": "wal_delivery_confirmed",
                            "turn_observed": true,
                            "conversation_id": rawConvID,
                        ]
                        condition.unlock()
                        return sendJSON(walResp, to: fd)
                    }
                }
                if request.verifyDelivery != true,
                   let recent = recentQueryResults[convID],
                   recent.identity == identity,
                   recent.sidebarFingerprint == sidebarFingerprint(for: convID),
                   recent.allowActionVersion == allowActionVersion {
                    let recentPhase = recent.payload["phase"] as? String
                    let cooldownSecs = queryCacheTTL(terminal: recent.terminal, phase: recentPhase)
                    if now - recent.finishedAt < cooldownSecs {
                        if longPollSecs == 0 || recent.terminal || now >= pollUntil {
                            condition.unlock()
                            return sendJSON(recent.payload, to: fd)
                        }
                        let cooldownUntil = recent.finishedAt + cooldownSecs
                        let waitTarget = min(cooldownUntil, pollUntil)
                        let slice = Date(timeIntervalSinceNow: min(0.05, max(0.01, waitTarget - now)))
                        condition.wait(until: slice)
                        continue
                    }
                }
                break
            }
            condition.unlock()
        }
        if request.action == "snapshot", request.followSidebar == true,
           let rawConvID = request.conversationID, !rawConvID.isEmpty {
            condition.lock()
            lastActivityTime = Date().timeIntervalSince1970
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
            if let fast = cachedSidebarSnapshotResponse(request) {
                condition.unlock()
                return sendJSON(fast, to: fd)
            }
            condition.unlock()
        }

        let isHigh = ["submit", "answer-input", "stop"].contains(request.action)
        let isSubmit = request.action == "submit"
        let isStop = request.action == "stop"
        var coalesced = false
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
            if isStop { pendingStops += 1 }
            let rank = Self.highPriorityRank(request.action)
            if let insertIdx = highPriorityQueue.firstIndex(where: { Self.highPriorityRank($0.request.action) > rank }) {
                highPriorityQueue.insert(job, at: insertIdx)
            } else {
                highPriorityQueue.append(job)
            }
        } else {
            if request.action == "query", let rawConvID = request.conversationID, let identity = QueryIdentity(request) {
                let convID = canonicalKey(rawConvID)
                if let active = inFlightQuery, active.convID == convID, active.identity == identity, active.job.attachWaiter(job) {
                    coalesced = true
                } else if let existing = normalQueue.first(where: {
                    $0.request.action == "query"
                    && $0.request.conversationID.map(canonicalKey) == convID
                    && QueryIdentity($0.request) == identity
                }), existing.attachWaiter(job) {
                    coalesced = true
                }
            }
            if !coalesced {
                normalQueue.append(job)
            }
        }
        if !coalesced {
            condition.broadcast()
        }
        condition.unlock()

        var result = job.wait()
        if isSubmit,
           let rawConvID = request.conversationID,
           (result["status"] as? String) == "submission_unknown",
           (result["phase"] as? String) == "verifying_delivery",
           !job.isCancelled() {
            result = confirmBoundSubmitViaChatStore(
                result: result,
                rawConvID: rawConvID,
                deadline: request.deadline,
                isCancelled: { job.isCancelled() }
            )
        }
        let sent = sendJSON(result, to: fd)
        return sent && !job.isCancelled() && !isSubmit && !job.hasUnreadBytes
    }

    /// Unified Control Plane loop: dispatches queued client actions and WatchHub polls
    /// asynchronously, acquiring a short WindowLease from `windowArbiter` only around the
    /// physical AX execution critical section. Completely decoupled from local Allow scanning.
    func schedulerWorkerLoop() {
        var lastBinaryCheckAt: TimeInterval = 0
        DaemonRuntime.runLoop {
            condition.lock()
            if draining && highPriorityQueue.isEmpty && normalQueue.isEmpty {
                condition.unlock()
                return false
            }
            var nextJob: ClientRequest?
            var isHigh = false
            var isSubmit = false
            var isCompletedRead = false
            let backoffRemaining = allow.axBackoffRemaining(urgent: false)
            let diagComplete = diagnosticCompletionPending && backoffRemaining <= 0
            let completedQueryIndex: Int?
            if !draining {
                if let preferredConv = lastActiveConvID,
                   let localIdx = normalQueue.firstIndex(where: {
                       $0.request.conversationID.map(canonicalKey) == preferredConv &&
                       isCompletedResultQueryLocked($0.request)
                   }) {
                    completedQueryIndex = localIdx
                } else {
                    completedQueryIndex = normalQueue.firstIndex(where: { isCompletedResultQueryLocked($0.request) })
                }
            } else {
                completedQueryIndex = nil
            }
            let lastActionIncomplete = ["ui_deadline", "helper_busy", "conversation_not_found"].contains(lastActionStatus)
            let leaseActive = Self.isWindowLeaseActive(
                hasLastActive: lastActiveConvID != nil,
                usesNativeLauncher: usesNativeLauncher,
                consecutiveHits: consecutiveLocalityHits,
                consecutiveElapsedMs: consecutiveLocalityElapsedMs,
                lastActionIncomplete: lastActionIncomplete
            )
            if !highPriorityQueue.isEmpty {
                let ranks = highPriorityQueue.map { Self.highPriorityRank($0.request.action) }
                let convIDs = highPriorityQueue.map { $0.request.conversationID.map(canonicalKey) }
                let pickIdx = Self.pickFairHighPriorityIndex(
                    ranks: ranks,
                    convIDs: convIDs,
                    lastActiveConvID: lastActiveConvID,
                    consecutiveLocalityHits: consecutiveLocalityHits
                )
                nextJob = highPriorityQueue.remove(at: pickIdx)
                if nextJob?.request.conversationID.map(canonicalKey) == lastActiveConvID {
                    consecutiveLocalityHits += 1
                } else {
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
                isHigh = true
                isSubmit = nextJob?.request.action == "submit"
                inFlightStop = nextJob?.request.action == "stop"
                inFlightHighPriority = true
            } else if let idx = completedQueryIndex, !allow.hasPendingSwitch, backoffRemaining <= 0 {
                nextJob = normalQueue.remove(at: idx)
                isCompletedRead = true
                if nextJob?.request.conversationID.map(canonicalKey) == lastActiveConvID {
                    consecutiveLocalityHits += 1
                } else {
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
            } else if !normalQueue.isEmpty && !draining && backoffRemaining <= 0 {
                if let preferredConv = lastActiveConvID, leaseActive,
                   let localIdx = normalQueue.firstIndex(where: { $0.request.conversationID.map(canonicalKey) == preferredConv }) {
                    nextJob = normalQueue.remove(at: localIdx)
                    consecutiveLocalityHits += 1
                } else if let prevConv = lastActiveConvID, !leaseActive,
                          let otherIdx = normalQueue.firstIndex(where: { $0.request.conversationID.map(canonicalKey) != prevConv }) {
                    nextJob = normalQueue.remove(at: otherIdx)
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                } else {
                    nextJob = normalQueue.removeFirst()
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
            } else if !draining && backoffRemaining <= 0,
                      let watchJob = nextDueWatchJobLocked(now: Date().timeIntervalSince1970, accelerated: diagComplete) {
                diagnosticCompletionPending = false
                nextJob = watchJob
                if watchJob.request.conversationID.map(canonicalKey) == lastActiveConvID {
                    consecutiveLocalityHits += 1
                } else {
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
            }

            guard let job = nextJob else {
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                let shouldCheckBinary = !draining && !inFlightUI && highPriorityQueue.isEmpty && normalQueue.isEmpty && (uptimeNow - lastBinaryCheckAt >= 15.0)
                if shouldCheckBinary {
                    lastBinaryCheckAt = uptimeNow
                    if isBinaryStale() {
                        condition.unlock()
                        allow.log("BridgeDaemon binary_updated_on_disk; initiating graceful restart")
                        beginShutdown()
                        return true
                    }
                }
                if !draining {
                    let waitSecs = backoffRemaining > 0 ? min(0.5, backoffRemaining) : 0.25
                    condition.wait(until: Date(timeIntervalSinceNow: max(0.03, waitSecs)))
                }
                condition.unlock()
                return true
            }

            var submitPointQueryTarget: (storePath: String, rawConvID: String, convID: String)?
            inFlightUI = true
            if isSubmit, let rawConvID = job.request.conversationID {
                let convID = canonicalKey(rawConvID)
                if let summary = chatStoreSummaries[convID] {
                    submitBaselineTurns[convID] = (
                        userTurns: summary.userTurns,
                        assistantTurns: summary.assistantTurns,
                        recordedAt: ProcessInfo.processInfo.systemUptime
                    )
                } else {
                    submitBaselineTurns.removeValue(forKey: convID)
                    if let storePath = activeChatStorePath {
                        submitPointQueryTarget = (storePath, rawConvID, convID)
                    }
                }
            }
            if job.request.action == "query", let rawConvID = job.request.conversationID, let identity = QueryIdentity(job.request) {
                inFlightQuery = (convID: canonicalKey(rawConvID), identity: identity, job: job)
            }
            lastActivityTime = Date().timeIntervalSince1970
            condition.unlock()

            if let target = submitPointQueryTarget,
               let summary = readSingleChatStoreSummary(at: target.storePath, rawConvID: target.rawConvID) {
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                condition.lock()
                chatStoreSummaries[target.convID] = summary
                submitBaselineTurns[target.convID] = (
                    userTurns: summary.userTurns,
                    assistantTurns: summary.assistantTurns,
                    recordedAt: uptimeNow
                )
                condition.unlock()
            }

            let leasePriority: WindowLeasePriority
            switch job.request.action {
            case "stop", "answer-input":
                leasePriority = .urgentControl
            case "submit":
                leasePriority = .submit
            default:
                leasePriority = isCompletedRead ? .completedRead : .normalUI
            }
            let nowWall = Date().timeIntervalSince1970
            let remainingReqSecs = max(0.2, job.request.deadline - nowWall)
            let leaseWaitTimeout: TimeInterval = isHigh ? min(remainingReqSecs, 15.0) : min(remainingReqSecs, 8.0)

            let unbound = unboundMarker(job.request)
            let allowDeadline: TimeInterval?
            if job.request.action == "query" {
                let urgentConfirmWaiting = allow.hasPendingSwitch || windowArbiter.hasWaiter(atOrAbove: .urgentConfirm)
                let allowBudget = Self.queryAllowDeadlineSeconds(
                    usesNativeLauncher: usesNativeLauncher,
                    isCompletedRead: isCompletedRead,
                    verifyDelivery: job.request.verifyDelivery == true,
                    allowNeedsWindow: urgentConfirmWaiting,
                    hasPins: allow.hasActivePins(),
                    isUnbound: unbound != nil
                )
                allowDeadline = ProcessInfo.processInfo.systemUptime + allowBudget
            } else {
                allowDeadline = nil
            }

            let jobStarted = ProcessInfo.processInfo.systemUptime
            let result: [String: Any]
            var signalConfirmHint = false
            if let lease = windowArbiter.acquire(
                kind: job.request.action,
                priority: leasePriority,
                timeout: leaseWaitTimeout,
                cancelCheck: { job.isCancelled() }
            ) {
                let jobResult = runQueuedJob(job, lease: lease, allowDeadline: allowDeadline)
                if job.request.action == "query" {
                    let st = jobResult["status"] as? String ?? ""
                    let phase = jobResult["phase"] as? String ?? ""
                    if ["attention_required", "sidebar_waiting", "failed", "submission_unknown", "idle_without_reply"].contains(st)
                        || phase == "read_yielded" {
                        signalConfirmHint = true
                    }
                }
                if signalConfirmHint && !isDraining() {
                    // Signal confirmationWorkerLoop before releasing the lease so it claims
                    // `.urgentConfirm` on the immediate next handoff while the session is active.
                    notifyConfirmationHint()
                }
                windowArbiter.release(lease)
                result = jobResult
            } else if job.isCancelled() {
                result = ["status": "submission_cancelled", "detail": "Gemini request cancelled while waiting for window lease.", "may_have_submitted": false, "retry_safe": true]
            } else if isDraining() {
                result = ["status": "daemon_restarting", "detail": "Bridge daemon is restarting.", "may_have_submitted": false, "retry_safe": true]
            } else {
                result = ["status": "helper_busy", "detail": "Gemini window arbiter lease timed out.", "may_have_submitted": false, "retry_safe": true]
            }
            let jobElapsedMs = Int((ProcessInfo.processInfo.systemUptime - jobStarted) * 1000)

            condition.lock()
            inFlightQuery = nil
            lastAction = job.request.action
            lastActionStatus = result["status"] as? String ?? ""
            lastActionMs = jobElapsedMs
            lastActionAt = Date().timeIntervalSince1970
            if job.request.action == "submit" {
                lastSubmitAt = lastActionAt
            }
            if let rawConvID = job.request.conversationID ?? job.request.conversation_id {
                let convKey = canonicalKey(rawConvID)
                if convKey == lastActiveConvID {
                    consecutiveLocalityElapsedMs += jobElapsedMs
                } else {
                    lastActiveConvID = convKey
                    consecutiveLocalityElapsedMs = jobElapsedMs
                }
            }
            if isCompletedRead, let rawConvID = job.request.conversationID,
               let convID = canonicalConversationID(rawConvID) {
                let st = result["status"] as? String ?? ""
                if ["helper_busy", "result_unavailable", "window_unavailable", "conversation_not_found"].contains(st) {
                    completedReadCooldown[convID] = ProcessInfo.processInfo.systemUptime + 4.0
                } else if ["running", "attention_required"].contains(st) {
                    completedReadCooldown[convID] = ProcessInfo.processInfo.systemUptime + 8.0
                } else {
                    completedReadCooldown.removeValue(forKey: convID)
                }
            }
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
                    let now = Date().timeIntervalSince1970
                    let status = result["status"] as? String ?? ""
                    let isWatchPushable = Self.isWatchPushableStatus(status)
                    let isCacheable = isWatchPushable || status == "result_unavailable"
                    let isTerminal = ["completed", "ready", "task_failed"].contains(status)
                    if isTerminal && latestSidebar.entries[convID]?.status == .running {
                        latestSidebar = latestSidebar.clearingRunning(conversationID: convID)
                        sidebarVersion &+= 1
                    }
                    if var watched = watchedSessions[convID] {
                        watched.lastPolledAt = now
                        let targetMatches = watched.sampleRequest == nil || Self.sameWatchTarget(watched.sampleRequest, job.request)
                        if isWatchPushable && targetMatches {
                            watched.lastPayload = result
                            watchSnapshotSeq &+= 1
                            watched.snapshotVersion = watchSnapshotSeq
                        }
                        watchedSessions[convID] = watched
                    }
                    if let identity = QueryIdentity(job.request), isCacheable {
                        recentQueryResults = recentQueryResults.filter { now - $0.value.finishedAt < 15.0 }
                        recentQueryResults[convID] = QueryCooldownEntry(
                            identity: identity,
                            finishedAt: now,
                            sidebarFingerprint: sidebarFingerprint(for: convID),
                            allowActionVersion: allowActionVersion,
                            terminal: isTerminal,
                            payload: result
                        )
                    } else {
                        recentQueryResults.removeValue(forKey: convID)
                        lastScrollRevealAt.removeValue(forKey: convID)
                    }
                } else if job.request.action == "snapshot" {
                    let status = result["status"] as? String ?? ""
                    let isCached = result["sidebar_cached"] as? Bool == true
                    if status == "ready" && !isCached && latestSidebar.entries[convID]?.status == .running {
                        latestSidebar = latestSidebar.clearingRunning(conversationID: convID)
                        sidebarVersion &+= 1
                    }
                } else if ["submit", "answer-input", "stop"].contains(job.request.action) {
                    recentQueryResults.removeValue(forKey: convID)
                    if var watched = watchedSessions[convID] {
                        watched.lastPayload = nil
                        watchSnapshotSeq &+= 1
                        watched.snapshotVersion = watchSnapshotSeq
                        watchedSessions[convID] = watched
                    }
                    if isSubmit {
                        let st = result["status"] as? String ?? ""
                        if st != "submission_unknown" {
                            submitBaselineTurns.removeValue(forKey: convID)
                        }
                    }
                    if job.request.action != "answer-input" {
                        lastScrollRevealAt.removeValue(forKey: convID)
                    }
                    latestSidebar = latestSidebar.invalidating(conversationID: convID)
                }
            }
            condition.broadcast()
            condition.unlock()
            job.finish(with: result)
            return true
        }
    }

    /// Autonomous Local Confirmation Agent loop: runs on its own dedicated thread, driven
    /// solely by local AXObserver / DiagnosticObserver / scheduler hint signals and an adaptive
    /// background cadence. Acquires short leases from `windowArbiter` and broadcasts sidebar
    /// and `allowActionVersion` updates back to `WatchHub` without blocking upstream scheduling.
    func confirmationWorkerLoop(priorityLock: Int32) {
        // Normal startup never enters resetState (pause or shutdown).
        allow.agentDisplay?.start()
        var previousState = ""
        var ticks = 0
        var confirmations = ConfirmationSchedule()
        var hasPins = false

        DaemonRuntime.runLoop {
            if isDraining() {
                allow.resetState(priority: priorityLock)
                return false
            }

            let trusted = cachedAXIsProcessTrusted()
            let kbAccess = cachedCGPreflightPostEventAccess()
            let state = !trusted ? "accessibility_required" : (allow.paused ? "paused" : "running")
            if state != previousState {
                try? respond([
                    "status": state, "pid": getpid(), "daemon": true,
                    "socket": socketURL.path, "keyboard_events": kbAccess,
                    "confirmation_async": true,
                ], to: support.appendingPathComponent("allow-state.json"))
                allow.log("Allow \(state)")
                previousState = state
            }

            if state != "running" {
                let pauseWakeSeq = currentConfirmWakeSeq()
                allow.resetState(priority: priorityLock)
                confirmations.scanned(actionable: false, madeProgress: false)
                waitConfirmationWake(since: pauseWakeSeq, timeout: 2.0)
                return true
            }

            let preReadWakeSeq = currentConfirmWakeSeq()
            condition.lock()
            let diagAllow = diagnosticAllowPending
            let hintPending = confirmHintPending
            let allowNeedsWindow = allow.hasPendingSwitch || confirmations.reservesWindow
            // Routine AX notifications (kAXCreated/kAXTitleChanged during streaming) must NOT
            // escalate to .urgentConfirm — only explicit confirmation signals reserve urgent priority.
            let urgent = allowNeedsWindow || diagAllow || hintPending
            let backoffRemaining = allow.axBackoffRemaining(urgent: urgent)
            condition.unlock()

            if backoffRemaining > 0 {
                waitConfirmationWake(since: preReadWakeSeq, timeout: max(0.05, min(2.0, backoffRemaining)))
                return true
            }

            let leasePriority: WindowLeasePriority = urgent ? .urgentConfirm : .backgroundConfirm
            let leaseKind = urgent ? "confirm_urgent" : "confirm_bg"
            let leaseTimeout: TimeInterval = urgent ? 3.0 : 0.35
            var leaseTimedOut = false

            if let lease = windowArbiter.acquire(
                kind: leaseKind,
                priority: leasePriority,
                timeout: leaseTimeout,
                cancelCheck: { [weak self] in self?.isDraining() ?? true }
            ) {
                condition.lock()
                axEventPending = false
                diagnosticAllowPending = false
                confirmHintPending = false
                currentConfirmLeasePriority = leasePriority
                let wallNow = Date().timeIntervalSince1970
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                let selectedConv = latestSidebar.selectedID.map(canonicalKey) ?? lastActiveConvID
                let selectedStatus = selectedConv.flatMap { latestSidebar.entries[$0]?.status }
                let walStreamingFresh: Bool = {
                    guard let conv = selectedConv, let growthAt = chatStoreLastBytesGrowthAt[conv] else { return false }
                    return (uptimeNow - growthAt) < 8.0
                }()
                let zeroAXHealthy = (lastChatStoreAliveAt > 0 && (uptimeNow - lastChatStoreAliveAt) < 120.0)
                    || (lastDiagnosticLogAliveAt > 0 && (uptimeNow - lastDiagnosticLogAliveAt) < 60.0)
                let otherDueWatch = hasOtherDueWatchJobLocked(now: wallNow, excluding: selectedConv)
                let verifyingDelivery: Bool = {
                    guard let conv = selectedConv, let base = submitBaselineTurns[conv] else { return false }
                    return (uptimeNow - base.recordedAt) < 120.0
                }()
                let parkDirective = Self.decideWindowPark(
                    idleParkEnabled: allow.rules.idleParkEnabled,
                    usesNativeLauncher: usesNativeLauncher,
                    configuredCooldown: allow.rules.idleParkCooldownSeconds,
                    hasQueuedWork: !highPriorityQueue.isEmpty || !normalQueue.isEmpty,
                    inFlightUI: inFlightUI,
                    inFlightQuery: inFlightQuery != nil,
                    hasOtherDueWatchJob: otherDueWatch,
                    selectedConvID: selectedConv,
                    selectedStatus: selectedStatus,
                    walStreamingFresh: walStreamingFresh,
                    zeroAXMonitoringHealthy: zeroAXHealthy,
                    secondsSinceLastActivity: lastActivityTime > 0 ? max(0, wallNow - lastActivityTime) : .infinity,
                    secondsSinceLastSubmit: lastSubmitAt > 0 ? max(0, wallNow - lastSubmitAt) : .infinity,
                    verifyingDelivery: verifyingDelivery
                )
                condition.unlock()

                let previousActions = allow.actionCount
                let snap = autoreleasepool { allow.scanCycle(priority: priorityLock, parkDirective: parkDirective) }

                condition.lock()
                currentConfirmLeasePriority = nil
                condition.unlock()
                windowArbiter.release(lease)

                let allowActions = allow.actionCount
                let madeProgress = allowActions != previousActions
                ticks += 1
                if ticks % allow.rules.heartbeatTicks == 0 { allow.log("Allow heartbeat") }

                condition.lock()
                var notifyClients = false
                if allowActions != allowActionVersion {
                    allowActionVersion = allowActions
                    recentQueryResults.removeAll()
                    notifyClients = true
                }
                if snap.windowFound {
                    latestSidebar = snap.merged(over: latestSidebar)
                    if let parkedTarget = snap.parkedTo {
                        lastParkedAt = ProcessInfo.processInfo.systemUptime
                        lastParkReason = parkDirective.reason
                        lastActiveConvID = (parkedTarget == "new_chat") ? nil : canonicalKey(parkedTarget)
                        consecutiveLocalityHits = 0
                        consecutiveLocalityElapsedMs = 0
                    } else if let selectedID = snap.selectedID {
                        lastActiveConvID = canonicalKey(selectedID)
                    } else if snap.isFullScan {
                        lastActiveConvID = nil
                    }
                    sidebarVersion &+= 1
                    notifyClients = true
                } else if !snap.isTransientSkip && latestSidebar.windowFound {
                    latestSidebar = .empty
                    lastActiveConvID = nil
                    recentQueryResults.removeAll()
                    notifyClients = true
                }
                let mergedEntries = latestSidebar.entries
                if notifyClients {
                    condition.broadcast()
                }
                condition.unlock()

                if !snap.isTransientSkip || madeProgress {
                    confirmations.scanned(
                        actionable: allow.hasActionableAttention(in: snap.isTransientSkip ? mergedEntries : snap.entries),
                        madeProgress: madeProgress
                    )
                }
            } else {
                leaseTimedOut = true
            }

            let now = Date().timeIntervalSince1970
            hasPins = allow.hasActivePins()
            let pendingSwitch = allow.hasPendingSwitch
            let postReadWakeSeq = currentConfirmWakeSeq()
            condition.lock()
            let hasImmediateSignal = diagnosticAllowPending || confirmHintPending
            let axWakePending = axEventPending
            let urgentConfirmationPost = pendingSwitch || confirmations.reservesWindow || diagnosticAllowPending || confirmHintPending
            let postBackoff = allow.axBackoffRemaining(urgent: urgentConfirmationPost)
            let recentActivity = (now - lastActivityTime < 10)
            let activeRecent = recentActivity || hasPins
            let diagHealthyPost = lastDiagnosticLogAliveAt > 0 && (ProcessInfo.processInfo.systemUptime - lastDiagnosticLogAliveAt) < 60.0
            var sleepSecs: TimeInterval
            if pendingSwitch {
                sleepSecs = usesNativeLauncher ? 0.20 : 0.08
            } else if confirmations.reservesWindow {
                sleepSecs = 0.08
            } else if axWakePending {
                sleepSecs = usesNativeLauncher ? 0.40 : 0.20
            } else if activeRecent {
                sleepSecs = usesNativeLauncher ? (diagHealthyPost ? 1.0 : 0.40) : (diagHealthyPost ? 0.5 : 0.25)
            } else {
                sleepSecs = usesNativeLauncher ? 2.5 : 1.5
            }
            let uptimePost = ProcessInfo.processInfo.systemUptime
            pruneStaleCachesLocked(uptimeNow: uptimePost)
            let postParkSettle = lastParkedAt > 0
                ? max(0.0, (usesNativeLauncher ? 4.0 : 1.5) - (uptimePost - lastParkedAt))
                : 0.0
            if postParkSettle > 0 {
                sleepSecs = max(sleepSecs, postParkSettle)
            }
            if postBackoff > 0 {
                sleepSecs = max(sleepSecs, postBackoff)
            }
            let stop = draining
            condition.unlock()

            if !stop {
                if !hasImmediateSignal || postBackoff > 0 {
                    waitConfirmationWake(since: postReadWakeSeq, timeout: sleepSecs)
                } else if leaseTimedOut {
                    waitConfirmationWake(since: postReadWakeSeq, timeout: 0.05)
                }
            }
            return true
        }
    }

    func runQueuedJob(_ job: ClientRequest, lease: WindowLease, allowDeadline: TimeInterval?) -> [String: Any] {
        let readOnlyAction = ["query", "snapshot", "select", "models", "quota", "discover"].contains(job.request.action)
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

        let maxExternalLockWait: TimeInterval = isHigh ? 2.0 : 1.0
        let lockDeadline = min(job.request.deadline, Date().timeIntervalSince1970 + maxExternalLockWait)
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
            if windowArbiter.shouldPreempt(holderPriority: lease.priority) {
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
        let jobConvKey = (effectiveRequest.conversationID ?? effectiveRequest.conversation_id).map(canonicalKey)
        condition.lock()
        let otherSessionWaiting = highPriorityQueue.contains(where: { ($0.request.conversationID ?? $0.request.conversation_id).map(canonicalKey) != jobConvKey })
            || normalQueue.contains(where: { ($0.request.conversationID ?? $0.request.conversation_id).map(canonicalKey) != jobConvKey })
        let sameAsLastActive = jobConvKey != nil && jobConvKey == lastActiveConvID
        condition.unlock()
        let sliceNow = Date().timeIntervalSince1970
        let maxSliceSeconds: TimeInterval?
        switch effectiveRequest.action {
        case "query", "select":
            maxSliceSeconds = Self.querySliceSeconds(
                usesNativeLauncher: usesNativeLauncher,
                otherSessionWaiting: otherSessionWaiting,
                sameAsLastActive: sameAsLastActive,
                verifyDelivery: effectiveRequest.verifyDelivery == true
            )
        case "snapshot":
            maxSliceSeconds = Self.snapshotSliceSeconds(
                usesNativeLauncher: usesNativeLauncher,
                otherSessionWaiting: otherSessionWaiting,
                sameAsLastActive: sameAsLastActive
            )
        case "submit":
            maxSliceSeconds = Self.submitSliceSeconds(
                usesNativeLauncher: usesNativeLauncher,
                otherSessionWaiting: otherSessionWaiting,
                fileCount: effectiveRequest.files?.count ?? 0
            )
        default:
            maxSliceSeconds = nil
        }
        if let maxSliceSeconds {
            effectiveRequest.deadline = min(effectiveRequest.deadline, sliceNow + maxSliceSeconds)
        }
        if effectiveRequest.action == "submit",
           effectiveRequest.skipBaselineScan == nil,
           let rawConvID = effectiveRequest.conversationID, !rawConvID.isEmpty,
           effectiveRequest.recoverStalledTurn != true,
           effectiveRequest.recoveryAfter == nil,
           (effectiveRequest.files ?? []).isEmpty {
            let convID = canonicalKey(rawConvID)
            let uptimeNow = ProcessInfo.processInfo.systemUptime
            condition.lock()
            let walFresh = lastChatStoreAliveAt > 0 && (uptimeNow - lastChatStoreAliveAt) < 60.0 && chatStoreSummaries[convID] != nil
            condition.unlock()
            let hasCachedAnchor = !(effectiveRequest.previousPromptID ?? "").isEmpty
                || !(effectiveRequest.previousPromptText ?? "").isEmpty
            if walFresh || hasCachedAnchor {
                effectiveRequest.skipBaselineScan = true
            }
        }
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
        let actionStarted = ProcessInfo.processInfo.systemUptime
        let result = executeBridgeAction(
            request: effectiveRequest,
            callFolder: folder,
            supportURL: support,
            agentDisplay: allow.agentDisplay,
            yieldCheck: { [weak self] in
                guard let self else { return true }
                if job.request.action == "stop" {
                    return self.isDraining()
                }
                if isHigh {
                    return self.hasPendingStops() || (lease.priority > .urgentControl && self.windowArbiter.hasWaiter(atOrAbove: .urgentControl))
                }
                if self.hasPendingHighPriority() { return true }
                let now = ProcessInfo.processInfo.systemUptime
                if self.windowArbiter.hasWaiter(atOrAbove: .urgentConfirm) {
                    let urgentBudget: TimeInterval = usesNativeLauncher ? 4.0 : 1.0
                    if now >= actionStarted + urgentBudget {
                        yieldedForConfirmation = true
                        return true
                    }
                }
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
        let finalResult: [String: Any]
        let yieldedStage: String
        if yieldedForConfirmation && result["status"] as? String == "submission_pending" {
            let rawDetail = result["detail"] as? String ?? ""
            if let range = rawDetail.range(of: "stage="), let end = rawDetail[range.upperBound...].firstIndex(of: ")") {
                yieldedStage = String(rawDetail[range.upperBound..<end])
            } else {
                yieldedStage = ""
            }
            finalResult = ["status": "helper_busy", "phase": "read_yielded",
                           "detail": "Gemini window read paused for the next confirmation scan."]
        } else {
            yieldedStage = ""
            finalResult = result
        }
        let elapsedMs = Int((ProcessInfo.processInfo.systemUptime - actionStarted) * 1000)
        latencyTracker.record(effectiveRequest.action, ms: elapsedMs)
        let recordedStatus = finalResult["status"] as? String ?? ""
        let recordedPhase = finalResult["phase"] as? String ?? ""
        if effectiveRequest.action == "query" {
            if recordedStatus == "completed" {
                latencyTracker.record("query:completed", ms: elapsedMs)
            } else if recordedPhase == "read_yielded" {
                latencyTracker.record("query:read_yielded", ms: elapsedMs)
            }
        }
        if elapsedMs >= 1500 {
            let finalStatus = finalResult["status"] as? String ?? "unknown"
            let phase = finalResult["phase"] as? String ?? ""
            let conv = effectiveRequest.conversationID ?? ""
            var stageSummary = ""
            if let timings = finalResult["submission_timings_ms"] as? [String: Int], !timings.isEmpty {
                stageSummary = " stages=" + timings.sorted { $0.value > $1.value }.map { "\($0.key):\($0.value)" }.joined(separator: ",")
            }
            allow.log("BridgeDaemon slow action=\(effectiveRequest.action) status=\(finalStatus)\(phase.isEmpty ? "" : " phase=\(phase)")\(yieldedStage.isEmpty ? "" : " stage=\(yieldedStage)")\(conv.isEmpty ? "" : " conv=\(conv)") elapsed_ms=\(elapsedMs)\(stageSummary)")
        }
        return finalResult
    }
}
