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

    private struct QueryCooldownEntry {
        let identity: QueryIdentity
        let finishedAt: TimeInterval
        let sidebarFingerprint: String
        let allowActionVersion: UInt64
        let terminal: Bool
        let payload: [String: Any]
    }

    private struct WatchEntry {
        let convID: String
        let rawConvID: String
        var priority: Int
        var expiresAt: TimeInterval
        var lastPolledAt: TimeInterval
        var snapshotVersion: UInt64
        var lastPayload: [String: Any]?
        var sampleRequest: Request?
    }

    private func queryCacheTTL(terminal: Bool, phase: String? = nil) -> TimeInterval {
        if usesNativeLauncher {
            if !terminal && phase == "waiting_for_input" {
                return 12.0
            }
            return terminal ? 4.0 : 5.0
        }
        return terminal ? 2.0 : 2.5
    }

    private func watchPollInterval(priority: Int) -> TimeInterval {
        if priority >= 2 {
            return usesNativeLauncher ? 5.0 : 2.5
        }
        if priority == 1 {
            return usesNativeLauncher ? 10.0 : 5.0
        }
        return usesNativeLauncher ? 18.0 : 8.0
    }

    private struct ChatStoreSummary {
        let updatedAt: Double
        let totalMessages: Int
        let userTurns: Int
        let assistantTurns: Int
        let maxIndex: Int
        let totalBytes: Int64
        let latestMsgIsUser: Bool
        let latestMsgUUID: String
        let latestMsgBytes: Int64
        let latestMsgOpt: Int
    }

    enum DiagnosticProgressSignal: Equatable {
        case toolStart(name: String)
        case toolDone(ok: Bool)
        case appFlow(stage: String)
    }

    private struct LiveToolState {
        var seq: UInt64 = 0
        var tool: String = ""
        var phase: String = ""
        var detail: String = ""
        var startedAt: TimeInterval = 0
        var durationMs: Int = 0
        var ok: Bool = true
        var updatedAt: TimeInterval = 0
    }

    static func normalizeDiagnosticToolName(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        if trimmed.hasPrefix("custom_local_mcp__") {
            let rest = String(trimmed.dropFirst("custom_local_mcp__".count))
            if let colon = rest.firstIndex(of: ":") {
                var server = String(rest[..<colon])
                let tool = String(rest[rest.index(after: colon)...])
                if let dash = server.lastIndex(of: "-") {
                    let suffix = server[server.index(after: dash)...]
                    if suffix.count == 6 && suffix.allSatisfy({ $0.isHexDigit }) {
                        server = String(server[..<dash])
                    }
                }
                return "\(server):\(tool)"
            }
            return rest
        }
        return trimmed
    }

    /// Appends raw bytes into `remainder`, extracts all newline-terminated lines, and decodes
    /// each complete line as UTF-8 so multi-byte characters split across fixed read buffers are
    /// never corrupted into U+FFFD.
    static func consumeCompleteUTF8Lines(
        remainder: inout [UInt8],
        chunk: ArraySlice<UInt8>,
        maxRemainderBytes: Int = 8192
    ) -> [String] {
        if !chunk.isEmpty {
            remainder.append(contentsOf: chunk)
        }
        var lines: [String] = []
        var lineStart = 0
        for idx in remainder.indices {
            if remainder[idx] == 0x0A {
                var lineEnd = idx
                if lineEnd > lineStart && remainder[lineEnd - 1] == 0x0D {
                    lineEnd -= 1
                }
                if lineEnd > lineStart {
                    lines.append(String(decoding: remainder[lineStart..<lineEnd], as: UTF8.self))
                }
                lineStart = idx + 1
            }
        }
        if lineStart > 0 {
            remainder.removeFirst(lineStart)
        }
        if remainder.count > maxRemainderBytes {
            remainder.removeAll(keepingCapacity: true)
        }
        return lines
    }

    static func parseDiagnosticProgressLine(_ line: String) -> DiagnosticProgressSignal? {
        if let range = line.range(of: "[ClientTools] Executing function call (") {
            let tail = line[range.upperBound...]
            if let colon = tail.range(of: "): ") {
                let rawName = String(tail[colon.upperBound...])
                let normalized = normalizeDiagnosticToolName(rawName)
                if !normalized.isEmpty {
                    return .toolStart(name: normalized)
                }
            }
        }
        if line.contains("[ClientTools] Sending RobinOpResult") {
            return .toolDone(ok: true)
        }
        if line.contains("[McpTools] Timed out calling") {
            return .toolDone(ok: false)
        }
        if line.contains("[AppFlow] agentModeTask: planReceived") {
            return .appFlow(stage: "plan_received")
        }
        if line.contains("[AppFlow] agentModeTask: started") {
            return .appFlow(stage: "starting")
        }
        return nil
    }

    static func inferChatStage(latestIsUser: Bool, latestMsgUUID: String, latestMsgBytes: Int64) -> String {
        if latestIsUser {
            return "submitted"
        }
        if latestMsgUUID.hasPrefix("thinking-") {
            return "thinking"
        }
        if latestMsgUUID.hasPrefix("rc_") || latestMsgBytes > 0 {
            return "responding"
        }
        return ""
    }

    static func isSingleSessionAttributionSafe(
        convID: String,
        watchedConvIDs: Set<String>,
        sidebarRunningConvIDs: Set<String>
    ) -> Bool {
        if !watchedConvIDs.subtracting([convID]).isEmpty {
            return false
        }
        if !sidebarRunningConvIDs.subtracting([convID]).isEmpty {
            return false
        }
        return true
    }

    /// Returns true if another watched session (other than `selectedConvID`) is already due or
    /// about to become due within `lookahead` seconds and is not WAL-streaming-gated.
    private func hasOtherDueWatchJobLocked(now: TimeInterval, excluding selectedConvID: String?, lookahead: TimeInterval = 3.0) -> Bool {
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        for entry in watchedSessions.values {
            guard entry.expiresAt > now, entry.sampleRequest != nil else { continue }
            if let sel = selectedConvID, entry.convID == sel { continue }
            let isDirty = chatStoreDirtyConvs.contains(entry.convID)
            if !isDirty,
               let growthAt = chatStoreLastBytesGrowthAt[entry.convID],
               uptimeNow - growthAt < 2.0 {
                let sbStatus = latestSidebar.entries[entry.convID]?.status
                if sbStatus == nil || sbStatus == .running || sbStatus == .unlabelled {
                    continue
                }
            }
            let baseInterval = watchPollInterval(priority: entry.priority)
            let interval = isDirty ? min(baseInterval, 0.5) : baseInterval
            if (now - entry.lastPolledAt) + lookahead >= interval {
                return true
            }
        }
        return false
    }

    private func nextDueWatchJobLocked(now: TimeInterval, accelerated: Bool = false) -> ClientRequest? {
        watchedSessions = watchedSessions.filter { $0.value.expiresAt > now }
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        var best: WatchEntry?
        var bestDirty = 0
        for entry in watchedSessions.values {
            guard entry.sampleRequest != nil else { continue }
            let isLocal = (entry.convID == lastActiveConvID)
            let isDirty = chatStoreDirtyConvs.contains(entry.convID) ? 1 : 0
            // Zero-AX incomplete-turn gating: if a non-active conversation is actively streaming
            // bytes into ChatInfo2.store WAL and completion hasn't fired, avoid switching the window.
            if !isLocal && !accelerated,
               let growthAt = chatStoreLastBytesGrowthAt[entry.convID],
               uptimeNow - growthAt < 2.0 {
                let sbStatus = latestSidebar.entries[entry.convID]?.status
                if sbStatus == nil || sbStatus == .running || sbStatus == .unlabelled {
                    continue
                }
            }
            let baseInterval = watchPollInterval(priority: entry.priority)
            let interval: TimeInterval
            if isDirty == 1 {
                interval = min(baseInterval, 0.5)
            } else if accelerated && entry.priority >= 1 {
                interval = min(baseInterval, 1.5)
            } else {
                interval = baseInterval
            }
            guard now - entry.lastPolledAt >= interval else { continue }
            if let existing = best {
                let entryLocal = isLocal ? 1 : 0
                let existingLocal = (existing.convID == lastActiveConvID) ? 1 : 0
                if (entryLocal, isDirty, entry.priority, -entry.lastPolledAt) >
                    (existingLocal, bestDirty, existing.priority, -existing.lastPolledAt) {
                    best = entry
                    bestDirty = isDirty
                }
            } else {
                best = entry
                bestDirty = isDirty
            }
        }
        guard var chosen = best, var req = chosen.sampleRequest else { return nil }
        chosen.lastPolledAt = now
        watchedSessions[chosen.convID] = chosen
        chatStoreDirtyConvs.remove(chosen.convID)
        req.action = "query"
        req.deadline = now + (usesNativeLauncher ? 25.0 : 12.0)
        return ClientRequest(fd: -1, request: req)
    }

    private let support: URL
    private let socketURL: URL
    private let readOnlyFolder: URL
    private let allow: AutomaticConfirmation
    private let condition = NSCondition()
    static func highPriorityRank(_ action: String) -> Int {
        switch action {
        case "stop": return 0
        case "answer-input": return 1
        case "submit": return 2
        default: return 3
        }
    }

    /// Pure fairness helpers for multi-session queueing so every queued session gets
    /// a turn for Allow confirmation or input/submit without starvation.
    static func shouldYieldHighPriorityForAllow(
        topRank: Int,
        lastJobWasHigh: Bool,
        sinceAllow: TimeInterval,
        allowNeedsWindow: Bool,
        diagAllow: Bool,
        distinctHighSessions: Int,
        hasPins: Bool,
        backoffRemaining: TimeInterval
    ) -> Bool {
        guard topRank > 0, backoffRemaining <= 0, lastJobWasHigh else { return false }
        if (allowNeedsWindow || diagAllow) && sinceAllow >= 1.0 { return true }
        if (distinctHighSessions > 1 || hasPins) && sinceAllow >= 2.0 { return true }
        return false
    }

    static func canConfirmSubmitViaChatStore(
        baselineUserTurns: Int,
        baselineAssistantTurns: Int,
        currentUserTurns: Int,
        currentAssistantTurns: Int,
        sidebarStatus: SidebarTaskStatus?
    ) -> Bool {
        guard currentUserTurns > baselineUserTurns,
              currentAssistantTurns >= baselineAssistantTurns else {
            return false
        }
        if let sb = sidebarStatus, sb == .attention || sb == .failed {
            return false
        }
        return true
    }

    private func confirmBoundSubmitViaChatStore(
        result: [String: Any],
        rawConvID: String,
        deadline: TimeInterval,
        isCancelled: () -> Bool
    ) -> [String: Any] {
        let convID = canonicalKey(rawConvID)
        guard !convID.isEmpty else { return result }
        let walWaitCap: TimeInterval = usesNativeLauncher ? 3.5 : 1.5
        let maxWait = min(walWaitCap, max(0.0, deadline - Date().timeIntervalSince1970 - 1.0))
        guard maxWait > 0.05 else { return result }
        let waitEnd = Date().timeIntervalSince1970 + maxWait
        var confirmedLog: String?
        var upgradedResult: [String: Any]?
        condition.lock()
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        if lastChatStoreAliveAt > 0, (uptimeNow - lastChatStoreAliveAt) < 120.0,
           let initialBaseline = submitBaselineTurns[convID],
           (uptimeNow - initialBaseline.recordedAt) < 120.0 {
            let baselineRecordedAt = initialBaseline.recordedAt
            while true {
                if draining || isCancelled() { break }
                guard let baseline = submitBaselineTurns[convID],
                      baseline.recordedAt == baselineRecordedAt else {
                    break
                }
                if let summary = chatStoreSummaries[convID],
                   Self.canConfirmSubmitViaChatStore(
                    baselineUserTurns: baseline.userTurns,
                    baselineAssistantTurns: baseline.assistantTurns,
                    currentUserTurns: summary.userTurns,
                    currentAssistantTurns: summary.assistantTurns,
                    sidebarStatus: latestSidebar.entries[convID]?.status
                   ) {
                    submitBaselineTurns.removeValue(forKey: convID)
                    if summary.assistantTurns > baseline.assistantTurns {
                        chatStoreDirtyConvs.insert(convID)
                        recentQueryResults.removeValue(forKey: convID)
                        liveProgressSeq &+= 1
                        condition.broadcast()
                    }
                    var upgraded = result
                    upgraded["status"] = "running"
                    upgraded["phase"] = "wal_delivery_confirmed"
                    upgraded["turn_observed"] = true
                    upgradedResult = upgraded
                    confirmedLog = "BridgeDaemon wal_delivery_confirmed conv=\(convID) user_turns=\(baseline.userTurns)->\(summary.userTurns) assistant_turns=\(baseline.assistantTurns)->\(summary.assistantTurns)"
                    break
                }
                let remaining = waitEnd - Date().timeIntervalSince1970
                if remaining <= 0 { break }
                let slice = Date(timeIntervalSinceNow: min(0.10, remaining))
                condition.wait(until: slice)
            }
        }
        condition.unlock()
        if let confirmedLog {
            allow.log(confirmedLog)
        }
        return upgradedResult ?? result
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
        let baseElapsedMs = usesNativeLauncher ? 26_000 : 6_000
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
        entryStatus: SidebarTaskStatus?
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
        return entryStatus == .running
    }

    /// Activity quiet window required before cold-parking an idle/completed conversation.
    /// Under maclator, switching away and back costs ~13-14s of AX selection and often stalls
    /// AXWindows for several seconds, so keep idle multi-turn sessions leased for 5 minutes.
    static func idleParkSuppressWindowSeconds(
        usesNativeLauncher: Bool,
        configuredCooldown: TimeInterval
    ) -> TimeInterval {
        let floor: TimeInterval = usesNativeLauncher ? 300.0 : 180.0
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
                let settleGrace: TimeInterval = usesNativeLauncher ? 25.0 : 8.0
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
    private var highPriorityQueue: [ClientRequest] = []
    private var normalQueue: [ClientRequest] = []
    private var pendingSubmits = 0
    private var pendingStops = 0
    private var inFlightHighPriority = false
    private var inFlightStop = false
    private var draining = false
    private var inFlightUI = false
    private var inFlightQuery: (convID: String, identity: QueryIdentity, job: ClientRequest)?
    private var lastActiveConvID: String?
    private var consecutiveLocalityHits = 0
    private var consecutiveLocalityElapsedMs = 0
    private var activeHandlers = 0
    private var axEventPending = false
    private var lastAXWakeAt: TimeInterval = 0
    private var diagnosticAllowPending = false
    private var lastLightweightDiagAllowAt: TimeInterval = 0
    private var diagnosticCompletionPending = false

    enum DiagnosticAllowSignalKind: Equatable {
        case none
        case immediate
        case lightweight
    }

    static func classifyDiagnosticAllowSignal(_ rawLine: String) -> DiagnosticAllowSignalKind {
        if rawLine.contains("DesktopToolServiceImpl") || rawLine.contains("handleSessionRequest") {
            return .immediate
        }
        if rawLine.contains("[RemoteControl] Received tool call") || rawLine.contains("RemyGoalActivity") {
            return .lightweight
        }
        return .none
    }
    private var lastDiagnosticLogAliveAt: TimeInterval = 0
    private var chatStoreDirtyConvs: Set<String> = []
    private var chatStoreSummaries: [String: ChatStoreSummary] = [:]
    private var chatStoreLastBytesGrowthAt: [String: TimeInterval] = [:]
    private var submitBaselineTurns: [String: (userTurns: Int, assistantTurns: Int, recordedAt: TimeInterval)] = [:]
    private var lastChatStoreAliveAt: TimeInterval = 0
    private var lastChatStoreWriteAt: TimeInterval = 0
    private var activeChatStorePath: String?
    private var liveToolState = LiveToolState()
    private var liveAppFlowStage: String = ""
    private var liveAppFlowAt: TimeInterval = 0
    private var liveProgressSeq: UInt64 = 0
    private var recentMcpDetail: (tool: String, summary: String, phase: String, ms: Int, ok: Bool, at: TimeInterval)?
    private var latestSidebar: SidebarSnapshot = .empty
    private var sidebarVersion: UInt64 = 0
    private var recentQueryResults: [String: QueryCooldownEntry] = [:]
    private var watchedSessions: [String: WatchEntry] = [:]
    private var watchSnapshotSeq: UInt64 = 0
    private var completedReadCooldown: [String: TimeInterval] = [:]
    private var lastUnboundMiss: (marker: String, selection: String?, delay: TimeInterval, until: TimeInterval)?
    private var allowActionVersion: UInt64 = 0
    private var lastScrollRevealAt: [String: TimeInterval] = [:]
    private var lastActivityTime: TimeInterval = 0
    private var lastSubmitAt: TimeInterval = 0
    private var lastParkedAt: TimeInterval = 0
    private var lastParkReason: String = ""
    private var lastAction: String = ""
    private var lastActionStatus: String = ""
    private var lastActionMs: Int = 0
    private var lastActionAt: TimeInterval = 0
    private let executablePath: String
    private let initialBinaryIdentity: BinaryIdentity?
    private var listenFD: Int32 = -1
    private var sigtermSource: DispatchSourceSignal?
    private var sigintSource: DispatchSourceSignal?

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
        self.allow = AutomaticConfirmation(support: support, logURL: logURL) {
            daemonRef?.hasPendingAllowPreempt() ?? false
        }
        daemonRef = self
    }

    private func isBinaryStale() -> Bool {
        guard let initial = initialBinaryIdentity else { return false }
        return Self.binaryIdentityChanged(initial: initial, current: Self.readBinaryIdentity(path: executablePath))
    }

    private func notifyAXEvent() {
        let now = ProcessInfo.processInfo.systemUptime
        condition.lock()
        if now - lastAXWakeAt >= 0.05 {
            lastAXWakeAt = now
            axEventPending = true
            condition.broadcast()
        }
        condition.unlock()
    }

    private func discoverChatStorePath() -> String? {
        let base = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Caches/com.google.GeminiMacOS/Gemini")
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: base, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]
        ) else { return nil }
        var bestPath: String?
        var bestMtime: Double = -1
        for dir in entries where dir.lastPathComponent.hasPrefix("user") {
            let store = dir.appendingPathComponent("ChatInfo2.store")
            var st = stat()
            if stat(store.path, &st) == 0 {
                var walSt = stat()
                let mtime = (stat(store.path + "-wal", &walSt) == 0)
                    ? Double(walSt.st_mtimespec.tv_sec) + Double(walSt.st_mtimespec.tv_nsec) / 1e9
                    : Double(st.st_mtimespec.tv_sec) + Double(st.st_mtimespec.tv_nsec) / 1e9
                if mtime > bestMtime {
                    bestMtime = mtime
                    bestPath = store.path
                }
            }
        }
        return bestPath
    }

    private static func isWatchPushableStatus(_ status: String) -> Bool {
        ["running", "attention_required", "completed", "ready"].contains(status)
    }

    private static func sameWatchTarget(_ lhs: Request?, _ rhs: Request) -> Bool {
        guard let lhs else { return false }
        return lhs.marker == rhs.marker && lhs.recoveryMarker == rhs.recoveryMarker
    }

    private func watchPayloadLocked(for convID: String, entry: WatchEntry?) -> [String: Any]? {
        let rawPayload: [String: Any]?
        if let last = entry?.lastPayload {
            rawPayload = last
        } else if let recent = recentQueryResults[convID],
                  entry?.sampleRequest == nil || (
                      recent.identity.marker == entry?.sampleRequest?.marker
                      && recent.identity.recoveryMarker == entry?.sampleRequest?.recoveryMarker
                  ) {
            rawPayload = recent.payload
        } else {
            rawPayload = nil
        }
        return rawPayload.flatMap { Self.isWatchPushableStatus($0["status"] as? String ?? "") ? $0 : nil }
    }

    private func readChatStoreSummaries(at storePath: String) -> [String: ChatStoreSummary]? {
        var db: OpaquePointer?
        let uri = "file:\(storePath)?mode=ro"
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_URI | SQLITE_OPEN_NOMUTEX
        guard sqlite3_open_v2(uri, &db, flags, nil) == SQLITE_OK, let handle = db else {
            if let db { sqlite3_close(db) }
            return nil
        }
        defer { sqlite3_close(handle) }
        sqlite3_busy_timeout(handle, 100)
        let sql = """
            WITH recent_chats AS (
                SELECT c.Z_PK, c.ZCHATUUID,
                       COALESCE(NULLIF(c.ZCHATUUID, ''), c.ZROBINCONVERSATIONID) AS cid,
                       c.ZLASTUPDATEDTIME
                FROM ZCHATINFOSTOREDMODEL c
                WHERE (c.ZCHATUUID IS NOT NULL AND c.ZCHATUUID != '')
                   OR (c.ZROBINCONVERSATIONID IS NOT NULL AND c.ZROBINCONVERSATIONID != '')
                ORDER BY c.ZLASTUPDATEDTIME DESC
                LIMIT 24
            )
            SELECT rc.cid, rc.ZLASTUPDATEDTIME,
                   COUNT(m.Z_PK),
                   COALESCE(SUM(CASE WHEN m.ZISUSERTURN = 1 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN m.ZISUSERTURN = 0 THEN 1 ELSE 0 END), 0),
                   COALESCE(MAX(m.ZMESSAGEINDEX), -1),
                   COALESCE(SUM(m.ZBYTESIZE), 0),
                   COALESCE((SELECT m2.ZISUSERTURN FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = rc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0),
                   COALESCE((SELECT m2.ZMESSAGEUUID FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = rc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), ''),
                   COALESCE((SELECT m2.ZBYTESIZE FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = rc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0),
                   COALESCE((SELECT m2.Z_OPT FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = rc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0)
            FROM recent_chats rc
            LEFT JOIN ZCHATMESSAGESTOREDMODEL m ON m.ZCHATUUID = rc.ZCHATUUID
            GROUP BY rc.Z_PK
            ORDER BY rc.ZLASTUPDATEDTIME DESC;
            """
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(handle, sql, -1, &stmt, nil) == SQLITE_OK, let prepared = stmt else {
            return nil
        }
        defer { sqlite3_finalize(prepared) }
        var result: [String: ChatStoreSummary] = [:]
        while sqlite3_step(prepared) == SQLITE_ROW {
            guard let cStr = sqlite3_column_text(prepared, 0) else { continue }
            let rawID = String(cString: cStr)
            let canon = canonicalKey(rawID)
            if !canon.isEmpty {
                let latestUUID = sqlite3_column_text(prepared, 8).map { String(cString: $0) } ?? ""
                result[canon] = ChatStoreSummary(
                    updatedAt: sqlite3_column_double(prepared, 1),
                    totalMessages: Int(sqlite3_column_int64(prepared, 2)),
                    userTurns: Int(sqlite3_column_int64(prepared, 3)),
                    assistantTurns: Int(sqlite3_column_int64(prepared, 4)),
                    maxIndex: Int(sqlite3_column_int64(prepared, 5)),
                    totalBytes: sqlite3_column_int64(prepared, 6),
                    latestMsgIsUser: sqlite3_column_int64(prepared, 7) != 0,
                    latestMsgUUID: latestUUID,
                    latestMsgBytes: sqlite3_column_int64(prepared, 9),
                    latestMsgOpt: Int(sqlite3_column_int64(prepared, 10))
                )
            }
        }
        return result
    }

    private func readSingleChatStoreSummary(at storePath: String, rawConvID: String) -> ChatStoreSummary? {
        let canon = canonicalKey(rawConvID)
        let stripped = canon.hasPrefix("sidebar.conversation.")
            ? String(canon.dropFirst("sidebar.conversation.".count))
            : canon
        var candidates: [String] = []
        for cand in [rawConvID, canon, stripped] where !cand.isEmpty && !candidates.contains(cand) {
            candidates.append(cand)
        }
        guard !candidates.isEmpty else { return nil }
        var db: OpaquePointer?
        let uri = "file:\(storePath)?mode=ro"
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_URI | SQLITE_OPEN_NOMUTEX
        guard sqlite3_open_v2(uri, &db, flags, nil) == SQLITE_OK, let handle = db else {
            if let db { sqlite3_close(db) }
            return nil
        }
        defer { sqlite3_close(handle) }
        sqlite3_busy_timeout(handle, 100)
        let placeholders = Array(repeating: "?", count: candidates.count).joined(separator: ",")
        let sql = """
            WITH target_chat AS (
                SELECT c.Z_PK, c.ZCHATUUID, c.ZLASTUPDATEDTIME
                FROM ZCHATINFOSTOREDMODEL c
                WHERE c.ZCHATUUID IN (\(placeholders)) OR c.ZROBINCONVERSATIONID IN (\(placeholders))
                ORDER BY c.ZLASTUPDATEDTIME DESC
                LIMIT 1
            )
            SELECT tc.ZLASTUPDATEDTIME,
                   COUNT(m.Z_PK),
                   COALESCE(SUM(CASE WHEN m.ZISUSERTURN = 1 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN m.ZISUSERTURN = 0 THEN 1 ELSE 0 END), 0),
                   COALESCE(MAX(m.ZMESSAGEINDEX), -1),
                   COALESCE(SUM(m.ZBYTESIZE), 0),
                   COALESCE((SELECT m2.ZISUSERTURN FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = tc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0),
                   COALESCE((SELECT m2.ZMESSAGEUUID FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = tc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), ''),
                   COALESCE((SELECT m2.ZBYTESIZE FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = tc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0),
                   COALESCE((SELECT m2.Z_OPT FROM ZCHATMESSAGESTOREDMODEL m2
                             WHERE m2.ZCHATUUID = tc.ZCHATUUID
                             ORDER BY m2.ZMESSAGEINDEX DESC, m2.Z_PK DESC LIMIT 1), 0)
            FROM target_chat tc
            LEFT JOIN ZCHATMESSAGESTOREDMODEL m ON m.ZCHATUUID = tc.ZCHATUUID
            GROUP BY tc.Z_PK;
            """
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(handle, sql, -1, &stmt, nil) == SQLITE_OK, let prepared = stmt else {
            return nil
        }
        defer { sqlite3_finalize(prepared) }
        let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        var bindIdx: Int32 = 1
        for _ in 0..<2 {
            for cand in candidates {
                sqlite3_bind_text(prepared, bindIdx, cand, -1, transient)
                bindIdx += 1
            }
        }
        guard sqlite3_step(prepared) == SQLITE_ROW else { return nil }
        let latestUUID = sqlite3_column_text(prepared, 7).map { String(cString: $0) } ?? ""
        return ChatStoreSummary(
            updatedAt: sqlite3_column_double(prepared, 0),
            totalMessages: Int(sqlite3_column_int64(prepared, 1)),
            userTurns: Int(sqlite3_column_int64(prepared, 2)),
            assistantTurns: Int(sqlite3_column_int64(prepared, 3)),
            maxIndex: Int(sqlite3_column_int64(prepared, 4)),
            totalBytes: sqlite3_column_int64(prepared, 5),
            latestMsgIsUser: sqlite3_column_int64(prepared, 6) != 0,
            latestMsgUUID: latestUUID,
            latestMsgBytes: sqlite3_column_int64(prepared, 8),
            latestMsgOpt: Int(sqlite3_column_int64(prepared, 9))
        )
    }

    private static func mcpToolMatches(diagnosticTool: String, mcpTool: String) -> Bool {
        guard !diagnosticTool.isEmpty, !mcpTool.isEmpty else { return false }
        if diagnosticTool == mcpTool { return true }
        return diagnosticTool.hasSuffix(":\(mcpTool)")
    }

    private func diagnosticLogLoop() {
        let logsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Caches/com.google.GeminiMacOS/Logs")
        let mcpEventsPath = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/share/gemini-mcp/terminal-bridge/tool-events.jsonl").path
        var currentPath = ""
        var currentOffset: off_t = 0
        var diagLineRemainder: [UInt8] = []
        var mcpEventsOffset: off_t = -1
        var mcpLineRemainder: [UInt8] = []
        var lastDirScanAt: TimeInterval = 0
        var chatStorePath: String?
        var lastChatStoreStamp: (Int64, Int64) = (0, 0)
        var lastChatStoreAliveRefreshAt: TimeInterval = 0
        var lastChatStoreMap: [String: ChatStoreSummary] = [:]
        var chatStoreSeeded = false
        var chunk = [UInt8](repeating: 0, count: 16384)
        while true {
            condition.lock()
            let stop = draining
            condition.unlock()
            if stop { break }
            let now = ProcessInfo.processInfo.systemUptime
            if currentPath.isEmpty || now - lastDirScanAt >= 5.0 {
                lastDirScanAt = now
                if chatStorePath == nil {
                    chatStorePath = discoverChatStorePath()
                    if let foundPath = chatStorePath {
                        condition.lock()
                        activeChatStorePath = foundPath
                        condition.unlock()
                    }
                }
                if let entries = try? FileManager.default.contentsOfDirectory(
                    at: logsDir,
                    includingPropertiesForKeys: [.contentModificationDateKey],
                    options: [.skipsHiddenFiles]
                ) {
                    let diagFiles = entries.filter {
                        $0.lastPathComponent.hasPrefix("diagnostic") && $0.pathExtension == "log"
                    }
                    if let newest = diagFiles.max(by: { a, b in
                        let da = (try? a.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                        let db = (try? b.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                        return da < db
                    }) {
                        let newestMod = (try? newest.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                        if Date().timeIntervalSince(newestMod) < 60.0 {
                            condition.lock()
                            lastDiagnosticLogAliveAt = now
                            condition.unlock()
                        }
                        if newest.path != currentPath {
                            currentPath = newest.path
                            var st = stat()
                            currentOffset = (stat(currentPath, &st) == 0) ? st.st_size : 0
                            diagLineRemainder.removeAll(keepingCapacity: true)
                        }
                    }
                }
            }
            // Tail optional terminal MCP tool-events.jsonl (sanitized command/file/host summaries).
            var mcpSt = stat()
            if stat(mcpEventsPath, &mcpSt) == 0 {
                if mcpEventsOffset < 0 {
                    mcpEventsOffset = mcpSt.st_size
                    mcpLineRemainder.removeAll(keepingCapacity: true)
                } else {
                    if mcpSt.st_size < mcpEventsOffset {
                        mcpEventsOffset = 0
                        mcpLineRemainder.removeAll(keepingCapacity: true)
                    }
                    if mcpSt.st_size > mcpEventsOffset {
                        let mfd = open(mcpEventsPath, O_RDONLY | O_NOFOLLOW)
                        if mfd >= 0 {
                            defer { close(mfd) }
                            var parsedMcpEvents: [(phase: String, tool: String, summary: String, ms: Int, ok: Bool)] = []
                            if lseek(mfd, mcpEventsOffset, SEEK_SET) == mcpEventsOffset {
                                var totalRead = 0
                                while totalRead < 65536 {
                                    let n = Darwin.read(mfd, &chunk, chunk.count)
                                    if n <= 0 { break }
                                    mcpEventsOffset += off_t(n)
                                    totalRead += n
                                    let lines = Self.consumeCompleteUTF8Lines(
                                        remainder: &mcpLineRemainder,
                                        chunk: chunk[..<n]
                                    )
                                    for rawLine in lines where !rawLine.isEmpty {
                                        if let data = String(rawLine).data(using: .utf8),
                                           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                                           let phase = obj["phase"] as? String,
                                           let tool = obj["tool"] as? String {
                                            let summary = obj["summary"] as? String ?? ""
                                            let ms = obj["ms"] as? Int ?? 0
                                            let ok = obj["ok"] as? Bool ?? true
                                            parsedMcpEvents.append((phase, tool, summary, ms, ok))
                                        }
                                    }
                                }
                            }
                            if !parsedMcpEvents.isEmpty {
                                let uptimeNow = ProcessInfo.processInfo.systemUptime
                                condition.lock()
                                var wakeMcp = false
                                for ev in parsedMcpEvents {
                                    recentMcpDetail = (ev.tool, ev.summary, ev.phase, ev.ms, ev.ok, uptimeNow)
                                    if Self.mcpToolMatches(diagnosticTool: liveToolState.tool, mcpTool: ev.tool),
                                       uptimeNow - liveToolState.updatedAt < 30.0 {
                                        if !ev.summary.isEmpty && ev.summary != liveToolState.detail {
                                            liveToolState.detail = ev.summary
                                            liveToolState.updatedAt = uptimeNow
                                            liveProgressSeq &+= 1
                                            wakeMcp = true
                                        }
                                        if ev.phase == "end" && liveToolState.phase == "running" {
                                            liveToolState.ok = ev.ok
                                            if ev.ms > 0 { liveToolState.durationMs = ev.ms }
                                        }
                                    }
                                }
                                if wakeMcp { condition.broadcast() }
                                condition.unlock()
                            }
                        }
                    }
                }
            }
            if !currentPath.isEmpty {
                var st = stat()
                if stat(currentPath, &st) == 0 {
                    if st.st_size < currentOffset {
                        currentOffset = 0
                        diagLineRemainder.removeAll(keepingCapacity: true)
                    }
                    if st.st_size > currentOffset {
                        let fd = open(currentPath, O_RDONLY | O_NOFOLLOW)
                        if fd >= 0 {
                            defer { close(fd) }
                            var immediateAllowSignal = false
                            var lightweightAllowSignal = false
                            var completionSignal = false
                            var progressSignals: [DiagnosticProgressSignal] = []
                            if lseek(fd, currentOffset, SEEK_SET) == currentOffset {
                                var totalRead = 0
                                while totalRead < 262144 {
                                    let n = Darwin.read(fd, &chunk, chunk.count)
                                    if n <= 0 { break }
                                    currentOffset += off_t(n)
                                    totalRead += n
                                    let lines = Self.consumeCompleteUTF8Lines(
                                        remainder: &diagLineRemainder,
                                        chunk: chunk[..<n]
                                    )
                                    for rawLine in lines where !rawLine.isEmpty {
                                        switch Self.classifyDiagnosticAllowSignal(rawLine) {
                                        case .immediate:
                                            immediateAllowSignal = true
                                        case .lightweight:
                                            lightweightAllowSignal = true
                                        case .none:
                                            break
                                        }
                                        if rawLine.contains("isMessageTreeCompleted=true") ||
                                            rawLine.contains("removePollingConversation") ||
                                            rawLine.contains("syncGoalStatusFromProcessingStates") {
                                            completionSignal = true
                                        }
                                        if let sig = Self.parseDiagnosticProgressLine(rawLine) {
                                            progressSignals.append(sig)
                                        }
                                    }
                                }
                            }
                            let uptimeNow = ProcessInfo.processInfo.systemUptime
                            condition.lock()
                            lastDiagnosticLogAliveAt = uptimeNow
                            var wake = false
                            let lightweightCooldown: TimeInterval = usesNativeLauncher ? 1.0 : 0.5
                            let allowSignal = immediateAllowSignal || (lightweightAllowSignal && (uptimeNow - lastLightweightDiagAllowAt) >= lightweightCooldown)
                            if allowSignal {
                                if !immediateAllowSignal {
                                    lastLightweightDiagAllowAt = uptimeNow
                                }
                                if !diagnosticAllowPending {
                                    diagnosticAllowPending = true
                                    recentQueryResults.removeAll()
                                    wake = true
                                }
                            }
                            if completionSignal && !diagnosticCompletionPending {
                                diagnosticCompletionPending = true
                                chatStoreLastBytesGrowthAt.removeAll()
                                wake = true
                            }
                            for sig in progressSignals {
                                switch sig {
                                case .toolStart(let toolName):
                                    liveToolState.seq &+= 1
                                    liveToolState.tool = toolName
                                    liveToolState.phase = "running"
                                    liveToolState.startedAt = uptimeNow
                                    liveToolState.durationMs = 0
                                    liveToolState.ok = true
                                    liveToolState.detail = ""
                                    if let mcp = recentMcpDetail,
                                       uptimeNow - mcp.at < 2.5,
                                       Self.mcpToolMatches(diagnosticTool: toolName, mcpTool: mcp.tool) {
                                        liveToolState.detail = mcp.summary
                                    }
                                    liveToolState.updatedAt = uptimeNow
                                    liveProgressSeq &+= 1
                                    wake = true
                                case .toolDone(let ok):
                                    if liveToolState.phase == "running" {
                                        liveToolState.phase = ok ? "completed" : "timeout"
                                        liveToolState.ok = ok
                                        if let mcp = recentMcpDetail,
                                           uptimeNow - mcp.at < 5.0,
                                           Self.mcpToolMatches(diagnosticTool: liveToolState.tool, mcpTool: mcp.tool) {
                                            if !mcp.summary.isEmpty { liveToolState.detail = mcp.summary }
                                            if !mcp.ok { liveToolState.ok = false }
                                            if mcp.ms > 0 { liveToolState.durationMs = mcp.ms }
                                        }
                                        if liveToolState.durationMs == 0 && liveToolState.startedAt > 0 {
                                            liveToolState.durationMs = max(1, Int((uptimeNow - liveToolState.startedAt) * 1000))
                                        }
                                        liveToolState.updatedAt = uptimeNow
                                        liveProgressSeq &+= 1
                                        wake = true
                                    }
                                case .appFlow(let stage):
                                    liveAppFlowStage = stage
                                    liveAppFlowAt = uptimeNow
                                    liveProgressSeq &+= 1
                                    wake = true
                                }
                            }
                            if wake {
                                condition.broadcast()
                            }
                            condition.unlock()
                        }
                    }
                } else {
                    currentPath = ""
                    currentOffset = 0
                    diagLineRemainder.removeAll(keepingCapacity: true)
                }
            }
            if let storePath = chatStorePath {
                var walSt = stat()
                var mainSt = stat()
                let stamp: (Int64, Int64)?
                if stat(storePath + "-wal", &walSt) == 0 {
                    stamp = (Int64(walSt.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(walSt.st_mtimespec.tv_nsec), Int64(walSt.st_size))
                } else if stat(storePath, &mainSt) == 0 {
                    stamp = (Int64(mainSt.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(mainSt.st_mtimespec.tv_nsec), Int64(mainSt.st_size))
                } else {
                    stamp = nil
                }
                if stamp == nil {
                    chatStorePath = nil
                    condition.lock()
                    activeChatStorePath = nil
                    condition.unlock()
                } else if let stamp, stamp != lastChatStoreStamp {
                    lastChatStoreStamp = stamp
                    if let currentSummaries = readChatStoreSummaries(at: storePath) {
                        var changed: [String] = []
                        var bytesGrew: [String] = []
                        if chatStoreSeeded {
                            for (convID, summary) in currentSummaries {
                                if let prev = lastChatStoreMap[convID] {
                                    if summary.updatedAt > prev.updatedAt + 0.001 ||
                                        summary.totalMessages != prev.totalMessages ||
                                        summary.totalBytes != prev.totalBytes ||
                                        summary.latestMsgUUID != prev.latestMsgUUID ||
                                        summary.latestMsgOpt != prev.latestMsgOpt {
                                        changed.append(convID)
                                    }
                                    if summary.totalBytes > prev.totalBytes && summary.assistantTurns >= prev.assistantTurns {
                                        bytesGrew.append(convID)
                                    }
                                } else {
                                    changed.append(convID)
                                }
                            }
                        } else {
                            chatStoreSeeded = true
                        }
                        lastChatStoreMap = currentSummaries
                        let uptimeNow = ProcessInfo.processInfo.systemUptime
                        lastChatStoreAliveRefreshAt = uptimeNow
                        condition.lock()
                        lastChatStoreAliveAt = uptimeNow
                        lastChatStoreWriteAt = uptimeNow
                        chatStoreSummaries = currentSummaries
                        for convID in bytesGrew {
                            chatStoreLastBytesGrowthAt[convID] = uptimeNow
                        }
                        if chatStoreLastBytesGrowthAt.count > 64 {
                            chatStoreLastBytesGrowthAt = chatStoreLastBytesGrowthAt.filter { uptimeNow - $0.value < 30.0 }
                        }
                        if !changed.isEmpty {
                            for convID in changed {
                                chatStoreDirtyConvs.insert(convID)
                                recentQueryResults.removeValue(forKey: convID)
                            }
                            if chatStoreDirtyConvs.count > 64 {
                                chatStoreDirtyConvs = Set(changed)
                            }
                            liveProgressSeq &+= 1
                            condition.broadcast()
                        }
                        condition.unlock()
                    }
                } else if chatStoreSeeded {
                    let uptimeNow = ProcessInfo.processInfo.systemUptime
                    if uptimeNow - lastChatStoreAliveRefreshAt >= 15.0 {
                        lastChatStoreAliveRefreshAt = uptimeNow
                        condition.lock()
                        lastChatStoreAliveAt = uptimeNow
                        condition.unlock()
                    }
                }
            }
            Thread.sleep(forTimeInterval: 0.25)
        }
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

    private func isCompletedResultQueryLocked(_ request: Request) -> Bool {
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

    func hasPendingAllowPreempt() -> Bool {
        condition.lock()
        defer { condition.unlock() }
        return draining || pendingSubmits > 0 || pendingStops > 0 ||
            !highPriorityQueue.isEmpty || inFlightHighPriority || inFlightStop ||
            (!allow.hasPendingSwitch && normalQueue.contains(where: { isCompletedResultQueryLocked($0.request) }))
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
        Thread.detachNewThread { [weak self] in
            self?.diagnosticLogLoop()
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
        guard request.bypassSidebarCache != true else { return nil }
        guard request.action == "query", let convID = request.conversationID, request.marker?.isEmpty == false else { return nil }
        let age = Date().timeIntervalSince1970 - latestSidebar.updatedAt
        let maxAge: TimeInterval = usesNativeLauncher ? 6.0 : 3.5
        guard latestSidebar.windowFound, age < maxAge, let entry = sidebarEntry(for: convID) else {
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

    private func cachedSidebarSnapshotResponse(_ request: Request) -> [String: Any]? {
        guard request.bypassSidebarCache != true else { return nil }
        let now = Date().timeIntervalSince1970
        let age = now - latestSidebar.updatedAt
        let entry = request.conversationID.flatMap { sidebarEntry(for: $0) }
        if let rawConvID = request.conversationID,
           let canon = canonicalConversationID(rawConvID),
           lastChatStoreAliveAt > 0,
           let summary = chatStoreSummaries[canon],
           summary.updatedAt > 0 {
            let chatUpdatedUnix = Date(timeIntervalSinceReferenceDate: summary.updatedAt).timeIntervalSince1970
            if (now - chatUpdatedUnix) >= 900.0 {
                return nil
            }
        }
        guard Self.shouldUseCachedSidebarSnapshot(
            action: request.action,
            followSidebar: request.followSidebar,
            conversationID: request.conversationID,
            limit: request.limit,
            windowFound: latestSidebar.windowFound,
            ageSeconds: age,
            usesNativeLauncher: usesNativeLauncher,
            entryStatus: entry?.status
        ), let rawConvID = request.conversationID, let entry else {
            return nil
        }
        let title: String
        if let requestedTitle = request.conversationTitle, !requestedTitle.isEmpty {
            title = requestedTitle
        } else {
            title = entry.title
        }
        return [
            "status": "running",
            "conversation_id": rawConvID,
            "truncated": true,
            "title": title,
            "messages": [[String: String]](),
            "unreadable_rows": 0,
            "sidebar_cached": true,
        ]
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

    private func buildProgressPayloadLocked(
        for convID: String,
        now: TimeInterval,
        uptimeNow: TimeInterval,
        subscribeStartedUptime: TimeInterval,
        sidebarStatus: String
    ) -> (payload: [String: Any], sig: String, bytes: Int64)? {
        var progress: [String: Any] = [:]
        var stage = ""
        var bytes: Int64 = 0
        var flushes = 0

        if let summary = chatStoreSummaries[convID] {
            let baseline = submitBaselineTurns[convID]
            let isStaleBeforeSubmit: Bool
            if let base = baseline, (uptimeNow - base.recordedAt) < 600.0 {
                isStaleBeforeSubmit = summary.userTurns <= base.userTurns && summary.assistantTurns <= base.assistantTurns
            } else {
                isStaleBeforeSubmit = false
            }
            if !isStaleBeforeSubmit {
                let rawStage = Self.inferChatStage(
                    latestIsUser: summary.latestMsgIsUser,
                    latestMsgUUID: summary.latestMsgUUID,
                    latestMsgBytes: summary.latestMsgBytes
                )
                let walRecent = (chatStoreLastBytesGrowthAt[convID].map { uptimeNow - $0 < 30.0 } ?? false)
                let isActiveTurn = sidebarStatus == "running" || walRecent || rawStage == "thinking" || rawStage == "submitted" || baseline != nil
                if isActiveTurn && !rawStage.isEmpty {
                    stage = rawStage
                    bytes = summary.latestMsgBytes
                    flushes = summary.latestMsgOpt
                    progress["stage"] = stage
                    progress["bytes"] = bytes
                    progress["flushes"] = flushes
                    progress["assistant_turns"] = summary.assistantTurns
                }
            }
        }

        let activeWatched = Set(watchedSessions.values.filter { $0.expiresAt > now }.map(\.convID))
        let sidebarRunning = Set(latestSidebar.entries.values.filter { $0.status == .running }.map(\.id))
        let singleSession = Self.isSingleSessionAttributionSafe(
            convID: convID,
            watchedConvIDs: activeWatched,
            sidebarRunningConvIDs: sidebarRunning
        )
        progress["single_session"] = singleSession

        var toolName = ""
        var toolPhase = ""
        var toolDetail = ""
        var toolSeq: UInt64 = 0
        var appFlow = ""

        if singleSession {
            let chatSilentSeconds: TimeInterval?
            if lastChatStoreAliveAt > 0,
               let summary = chatStoreSummaries[convID],
               summary.updatedAt > 0 {
                let chatUpdatedUnix = Date(timeIntervalSinceReferenceDate: summary.updatedAt).timeIntervalSince1970
                chatSilentSeconds = max(0.0, now - chatUpdatedUnix)
            } else {
                chatSilentSeconds = nil
            }
            let chatRecentlyActive = (chatSilentSeconds ?? 0.0) < 60.0
            let toolAttributionAllowed =
                chatRecentlyActive
                || (uptimeNow - subscribeStartedUptime) < 60.0
                || (liveToolState.phase == "running" && (chatSilentSeconds ?? 0.0) < 300.0)
            if toolAttributionAllowed,
               liveToolState.seq > 0,
               (liveToolState.phase == "running" || liveToolState.updatedAt >= subscribeStartedUptime - 5.0),
               uptimeNow - liveToolState.updatedAt < 180.0 {
                toolName = liveToolState.tool
                toolPhase = liveToolState.phase
                toolDetail = liveToolState.detail
                toolSeq = liveToolState.seq
                progress["tool"] = toolName
                progress["tool_phase"] = toolPhase
                progress["tool_seq"] = toolSeq
                progress["tool_ok"] = liveToolState.ok
                if !toolDetail.isEmpty {
                    progress["tool_detail"] = toolDetail
                }
                if liveToolState.durationMs > 0 {
                    progress["tool_ms"] = liveToolState.durationMs
                }
            }
            if !liveAppFlowStage.isEmpty,
               (chatRecentlyActive || (uptimeNow - subscribeStartedUptime) < 60.0),
               liveAppFlowAt >= subscribeStartedUptime - 2.0,
               uptimeNow - liveAppFlowAt < 30.0 {
                appFlow = liveAppFlowStage
                progress["app_flow"] = appFlow
            }
        }

        guard !stage.isEmpty || !toolName.isEmpty || !appFlow.isEmpty else {
            return nil
        }
        let sig = "\(stage)|\(toolName)|\(toolPhase)|\(toolDetail)|\(toolSeq)|\(appFlow)|\(singleSession)"
        return (progress, sig, bytes)
    }

    private func chatActivityFieldsLocked(for convID: String, now: TimeInterval) -> [String: Any] {
        guard lastChatStoreAliveAt > 0,
              let summary = chatStoreSummaries[convID],
              summary.updatedAt > 0 else {
            return [:]
        }
        let chatUpdatedUnix = Date(timeIntervalSinceReferenceDate: summary.updatedAt).timeIntervalSince1970
        return [
            "chat_updated_at": chatUpdatedUnix,
            "chat_silent_seconds": max(0.0, now - chatUpdatedUnix),
            "chat_total_bytes": summary.totalBytes,
            "chat_assistant_turns": summary.assistantTurns,
        ]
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
            let longPollSecs = TimeInterval(min(max(request.longPollMs ?? 0, 0), 5000)) / 1000.0
            let pollUntil = min(request.deadline - 0.5, Date().timeIntervalSince1970 + longPollSecs)
            condition.lock()
            while true {
                let now = Date().timeIntervalSince1970
                let entry = watchedSessions[convID]
                let ver = entry?.snapshotVersion ?? 0
                let payload = watchPayloadLocked(for: convID, entry: entry)
                let sbEntry = sidebarEntry(for: convID)
                if draining {
                    condition.unlock()
                    return sendJSON(["status": "daemon_restarting", "version": ver], to: fd)
                }
                let hasFreshVersion = payload != nil && (sinceVer == 0 || ver > sinceVer)
                if hasFreshVersion || now >= pollUntil {
                    var resp: [String: Any] = [
                        "status": hasFreshVersion ? "ready" : "unchanged",
                        "conv_id": convID,
                        "version": ver,
                        "cached": true,
                        "sidebar_version": sidebarVersion,
                    ]
                    for (k, v) in chatActivityFieldsLocked(for: convID, now: now) {
                        resp[k] = v
                    }
                    if let sbEntry {
                        resp["sidebar_status"] = "\(sbEntry.status)"
                        resp["sidebar_selected"] = sbEntry.selected
                    }
                    if hasFreshVersion, let payload {
                        resp["payload"] = payload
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
        if request.action == "health" || request.action == "ping" {
            let state = !cachedAXIsProcessTrusted() ? "accessibility_required" : (allow.paused ? "paused" : "running")
            pending = frame.remainder
            var result: [String: Any] = request.action == "health"
                ? nativeHealth(deadline: request.deadline) : ["status": "ready"]
            result["keyboard_events"] = cachedCGPreflightPostEventAccess()
            result["allow"] = state
            result["daemon"] = true
            result["pid"] = getpid()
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
            result["ax_backoff_s"] = (allow.axBackoffRemaining * 10).rounded() / 10
            result["ax_consecutive_timeouts"] = allow.axConsecutiveTimeouts
            for (k, v) in allow.observabilityMetrics() {
                result[k] = v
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

    private func uiWorkerLoop(priorityLock: Int32) {
        var previousState = ""
        var ticks = 0
        var lastAllowScanAt: TimeInterval = 0
        var lastBinaryCheckAt: TimeInterval = 0
        var confirmations = ConfirmationSchedule()
        var hasPins = false
        var lastJobWasCompletedRead = false
        var lastJobWasHigh = false
        while true {
            condition.lock()
            if draining && highPriorityQueue.isEmpty && normalQueue.isEmpty {
                condition.unlock()
                break
            }
            var nextJob: ClientRequest?
            var isHigh = false
            var isSubmit = false
            var isCompletedRead = false
            let allowNeedsWindow = allow.hasPendingSwitch || confirmations.reservesWindow
            let urgentConfirmationPending = allowNeedsWindow || diagnosticAllowPending
            let backoffRemaining = allow.axBackoffRemaining(urgent: urgentConfirmationPending)
            let axTriggered = axEventPending && backoffRemaining <= 0
            let diagAllow = diagnosticAllowPending && backoffRemaining <= 0
            let diagComplete = diagnosticCompletionPending && backoffRemaining <= 0
            let diagHealthy = lastDiagnosticLogAliveAt > 0 && (ProcessInfo.processInfo.systemUptime - lastDiagnosticLogAliveAt) < 60.0
            let urgentAllow = (allowNeedsWindow || diagAllow) && backoffRemaining <= 0
            let sinceAllow = ProcessInfo.processInfo.systemUptime - lastAllowScanAt
            let normalInterval: TimeInterval = usesNativeLauncher
                ? (hasPins ? (diagHealthy ? 1.0 : 0.40) : 2.5)
                : (hasPins ? (diagHealthy ? 0.5 : 0.25) : 1.5)
            let allowInterval: TimeInterval = (axTriggered || diagAllow) ? 0.05 : (urgentAllow ? (allow.hasPendingSwitch && usesNativeLauncher ? 0.20 : 0.08) : normalInterval)
            let allowPreemptsNormal = !draining && backoffRemaining <= 0 && sinceAllow >= allowInterval
            let holdNormalForAllow = allowNeedsWindow || diagAllow || backoffRemaining > 0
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
            let yieldCompletedForFairAllow = lastJobWasCompletedRead && allowPreemptsNormal && sinceAllow >= 2.0
            let lastActionIncomplete = ["ui_deadline", "helper_busy", "conversation_not_found"].contains(lastActionStatus)
            let leaseActive = Self.isWindowLeaseActive(
                hasLastActive: lastActiveConvID != nil,
                usesNativeLauncher: usesNativeLauncher,
                consecutiveHits: consecutiveLocalityHits,
                consecutiveElapsedMs: consecutiveLocalityElapsedMs,
                lastActionIncomplete: lastActionIncomplete
            )
            let topHighRank = highPriorityQueue.first.map { Self.highPriorityRank($0.request.action) } ?? 3
            let distinctHighSessions = Set(highPriorityQueue.compactMap { $0.request.conversationID.map(canonicalKey) }).count
            let yieldHighForFairAllow = !draining && !highPriorityQueue.isEmpty && Self.shouldYieldHighPriorityForAllow(
                topRank: topHighRank,
                lastJobWasHigh: lastJobWasHigh,
                sinceAllow: sinceAllow,
                allowNeedsWindow: allowNeedsWindow,
                diagAllow: diagAllow,
                distinctHighSessions: distinctHighSessions,
                hasPins: hasPins,
                backoffRemaining: backoffRemaining
            )
            if !highPriorityQueue.isEmpty && !yieldHighForFairAllow {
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
            } else if let idx = completedQueryIndex, !allow.hasPendingSwitch, backoffRemaining <= 0, !yieldCompletedForFairAllow {
                nextJob = normalQueue.remove(at: idx)
                isCompletedRead = true
                if nextJob?.request.conversationID.map(canonicalKey) == lastActiveConvID {
                    consecutiveLocalityHits += 1
                } else {
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
            } else if !normalQueue.isEmpty && !draining && !holdNormalForAllow && !allowPreemptsNormal {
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
            } else if !draining && !holdNormalForAllow && !allowPreemptsNormal,
                      let watchJob = nextDueWatchJobLocked(now: Date().timeIntervalSince1970, accelerated: diagComplete) {
                diagnosticCompletionPending = false
                nextJob = watchJob
                if watchJob.request.conversationID.map(canonicalKey) == lastActiveConvID {
                    consecutiveLocalityHits += 1
                } else {
                    consecutiveLocalityHits = 0
                    consecutiveLocalityElapsedMs = 0
                }
            } else if !allowPreemptsNormal && !draining {
                let waitSecs = max(allowInterval - sinceAllow, backoffRemaining)
                condition.wait(until: Date(timeIntervalSinceNow: max(0.03, waitSecs)))
                condition.unlock()
                continue
            }
            var submitPointQueryTarget: (storePath: String, rawConvID: String, convID: String)?
            if let job = nextJob {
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
            } else {
                axEventPending = false
                diagnosticAllowPending = false
            }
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

            if let job = nextJob {
                lastJobWasCompletedRead = isCompletedRead
                lastJobWasHigh = isHigh
                let unbound = unboundMarker(job.request)
                let allowDeadline: TimeInterval?
                if job.request.action == "query" {
                    let allowBudget = Self.queryAllowDeadlineSeconds(
                        usesNativeLauncher: usesNativeLauncher,
                        isCompletedRead: isCompletedRead,
                        verifyDelivery: job.request.verifyDelivery == true,
                        allowNeedsWindow: allowNeedsWindow,
                        hasPins: hasPins,
                        isUnbound: unbound != nil
                    )
                    allowDeadline = ProcessInfo.processInfo.systemUptime + allowBudget
                } else {
                    allowDeadline = nil
                }
                let jobStarted = ProcessInfo.processInfo.systemUptime
                let result = runQueuedJob(job, allowDeadline: allowDeadline)
                let jobElapsedMs = Int((ProcessInfo.processInfo.systemUptime - jobStarted) * 1000)
                var piggybackedConfirm = false
                if job.request.action == "query", let rawConvID = job.request.conversationID {
                    let st = result["status"] as? String ?? ""
                    let phase = result["phase"] as? String ?? ""
                    let shouldPiggyback = ["attention_required", "running", "submission_unknown", "failed", "idle_without_reply", "conversation_not_found"].contains(st)
                        || phase == "read_yielded"
                    if shouldPiggyback && !isDraining() && allow.axBackoffRemaining <= 0 {
                        piggybackedConfirm = allow.piggybackCheckActiveWindow(expectedConvID: rawConvID)
                        if piggybackedConfirm {
                            lastAllowScanAt = ProcessInfo.processInfo.systemUptime
                        }
                    }
                }
                condition.lock()
                inFlightQuery = nil
                lastAction = job.request.action
                lastActionStatus = result["status"] as? String ?? ""
                lastActionMs = jobElapsedMs
                lastActionAt = Date().timeIntervalSince1970
                if job.request.action == "submit" {
                    lastSubmitAt = lastActionAt
                }
                if piggybackedConfirm {
                    allowActionVersion = allow.actionCount
                }
                if let rawConvID = job.request.conversationID {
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
                        let isTerminal = ["completed", "ready"].contains(status)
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
                        if !piggybackedConfirm, let identity = QueryIdentity(job.request), isCacheable {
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
                            if !["running", "completed", "submission_unknown"].contains(st) {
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
                continue
            }

            let trusted = cachedAXIsProcessTrusted()
            lastJobWasCompletedRead = false
            lastJobWasHigh = false
            let kbAccess = cachedCGPreflightPostEventAccess()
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
                let wallNow = Date().timeIntervalSince1970
                let uptimeNow = ProcessInfo.processInfo.systemUptime
                condition.lock()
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
                let snap = autoreleasepool { allow.scanCycle(priority: priorityLock, parkDirective: parkDirective) }
                lastAllowScanAt = ProcessInfo.processInfo.systemUptime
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
                    confirmations.scanned(actionable: allow.hasActionableAttention(in: snap.isTransientSkip ? mergedEntries : snap.entries),
                                          madeProgress: madeProgress)
                }
            } else {
                allow.resetState(priority: priorityLock)
                confirmations.scanned(actionable: false, madeProgress: false)
                lastAllowScanAt = ProcessInfo.processInfo.systemUptime
            }

            let now = Date().timeIntervalSince1970
            hasPins = allow.hasActivePins()
            let pendingSwitch = allow.hasPendingSwitch
            condition.lock()
            let urgentConfirmationPost = pendingSwitch || confirmations.reservesWindow || diagnosticAllowPending
            let postBackoff = allow.axBackoffRemaining(urgent: urgentConfirmationPost)
            let recentActivity = (now - lastActivityTime < 10)
            let activeRecent = recentActivity || hasPins
            let diagHealthyPost = lastDiagnosticLogAliveAt > 0 && (ProcessInfo.processInfo.systemUptime - lastDiagnosticLogAliveAt) < 60.0
            var sleepSecs: TimeInterval
            if state != "running" {
                sleepSecs = 2.0
            } else if pendingSwitch {
                sleepSecs = usesNativeLauncher ? 0.20 : 0.08
            } else if confirmations.reservesWindow {
                sleepSecs = 0.08
            } else if activeRecent {
                sleepSecs = usesNativeLauncher ? (diagHealthyPost ? 1.0 : 0.40) : (diagHealthyPost ? 0.5 : 0.25)
            } else {
                sleepSecs = usesNativeLauncher ? 2.5 : 1.5
            }
            let uptimePost = ProcessInfo.processInfo.systemUptime
            let postParkSettle = lastParkedAt > 0
                ? max(0.0, (usesNativeLauncher ? 4.0 : 1.5) - (uptimePost - lastParkedAt))
                : 0.0
            if postParkSettle > 0 {
                sleepSecs = max(sleepSecs, postParkSettle)
            }
            if postBackoff > 0 {
                sleepSecs = max(sleepSecs, postBackoff)
            }
            let shouldCheckBinary = !draining && !inFlightUI && highPriorityQueue.isEmpty && normalQueue.isEmpty && (uptimePost - lastBinaryCheckAt >= 15.0)
            if shouldCheckBinary {
                lastBinaryCheckAt = uptimePost
                if isBinaryStale() {
                    condition.unlock()
                    allow.log("BridgeDaemon binary_updated_on_disk; initiating graceful restart")
                    beginShutdown()
                    continue
                }
            }
            if !draining && ((!axEventPending && !diagnosticAllowPending && !diagnosticCompletionPending) || postBackoff > 0) && highPriorityQueue.isEmpty && normalQueue.isEmpty {
                condition.wait(until: Date(timeIntervalSinceNow: sleepSecs))
            }
            condition.unlock()
        }
    }

    private func runQueuedJob(_ job: ClientRequest, allowDeadline: TimeInterval?) -> [String: Any] {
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
        let jobConvKey = effectiveRequest.conversationID.map(canonicalKey)
        condition.lock()
        let otherSessionWaiting = highPriorityQueue.contains(where: { $0.request.conversationID.map(canonicalKey) != jobConvKey })
            || normalQueue.contains(where: { $0.request.conversationID.map(canonicalKey) != jobConvKey })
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
            if (effectiveRequest.files ?? []).isEmpty {
                if usesNativeLauncher {
                    maxSliceSeconds = otherSessionWaiting ? 18.0 : 25.0
                } else {
                    maxSliceSeconds = otherSessionWaiting ? 12.0 : 18.0
                }
            } else {
                maxSliceSeconds = 45.0
            }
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
