import Foundation

extension BridgeDaemon {
    struct WatchEntry {
        let convID: String
        let rawConvID: String
        var priority: Int
        var expiresAt: TimeInterval
        var lastPolledAt: TimeInterval
        var snapshotVersion: UInt64
        var lastPayload: [String: Any]?
        var sampleRequest: Request?
    }

    func watchPollInterval(priority: Int) -> TimeInterval {
        if priority >= 2 {
            return usesNativeLauncher ? 5.0 : 2.5
        }
        if priority == 1 {
            return usesNativeLauncher ? 10.0 : 5.0
        }
        return usesNativeLauncher ? 18.0 : 8.0
    }

    private func shouldGateStreamingWatchEntryLocked(
        _ entry: WatchEntry,
        isLocal: Bool,
        accelerated: Bool,
        uptimeNow: TimeInterval
    ) -> Bool {
        // Zero-AX incomplete-turn gating: if a non-active conversation is actively streaming
        // bytes into ChatInfo2.store WAL and completion hasn't fired, avoid switching the window.
        guard !isLocal && !accelerated,
              let growthAt = chatStoreLastBytesGrowthAt[entry.convID],
              uptimeNow - growthAt < 2.0 else {
            return false
        }
        let sbStatus = latestSidebar.entries[entry.convID]?.status
        return sbStatus == nil || sbStatus == .running || sbStatus == .unlabelled
    }

    func hasOtherDueWatchJobLocked(now: TimeInterval, excluding selectedConvID: String?, lookahead: TimeInterval = 3.0) -> Bool {
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        for entry in watchedSessions.values {
            guard entry.expiresAt > now, entry.sampleRequest != nil else { continue }
            if let sel = selectedConvID, entry.convID == sel { continue }
            let isLocal = (entry.convID == lastActiveConvID)
            let isDirty = chatStoreDirtyConvs.contains(entry.convID)
            if shouldGateStreamingWatchEntryLocked(entry, isLocal: isLocal, accelerated: false, uptimeNow: uptimeNow) {
                continue
            }
            let baseInterval = watchPollInterval(priority: entry.priority)
            let interval = isDirty ? min(baseInterval, 0.5) : baseInterval
            if (now - entry.lastPolledAt) + lookahead >= interval {
                return true
            }
        }
        return false
    }

    func nextDueWatchJobLocked(now: TimeInterval, accelerated: Bool = false) -> ClientRequest? {
        watchedSessions = watchedSessions.filter { $0.value.expiresAt > now }
        let uptimeNow = ProcessInfo.processInfo.systemUptime
        var best: WatchEntry?
        var bestDirty = 0
        for entry in watchedSessions.values {
            guard entry.sampleRequest != nil else { continue }
            let isLocal = (entry.convID == lastActiveConvID)
            let isDirty = chatStoreDirtyConvs.contains(entry.convID) ? 1 : 0
            if shouldGateStreamingWatchEntryLocked(entry, isLocal: isLocal, accelerated: accelerated, uptimeNow: uptimeNow) {
                continue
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
        req.deadline = now + hostProfile.swiftBudgets.daemonRequestDeadlineS
        return ClientRequest(fd: -1, request: req)
    }

    static func isWatchPushableStatus(_ status: String) -> Bool {
        ["running", "attention_required", "completed", "ready", "task_failed"].contains(status)
    }

    static func sameWatchTarget(_ lhs: Request?, _ rhs: Request) -> Bool {
        guard let lhs else { return false }
        return lhs.marker == rhs.marker && lhs.recoveryMarker == rhs.recoveryMarker
    }

    func watchPayloadLocked(for convID: String, entry: WatchEntry?) -> [String: Any]? {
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

    func canonicalKey(_ convID: String) -> String {
        canonicalConversationID(convID) ?? convID
    }

    func sidebarEntry(for convID: String) -> SidebarEntry? {
        if let direct = latestSidebar.entries[convID] { return direct }
        if let canonical = canonicalConversationID(convID), let entry = latestSidebar.entries[canonical] {
            return entry
        }
        return nil
    }

    func sidebarFingerprint(for convID: String) -> String {
        guard let entry = sidebarEntry(for: convID) else { return "missing" }
        return "\(entry.selected)|\(entry.status)|\(entry.description)"
    }

    func cachedSidebarQueryResponse(_ request: Request) -> [String: Any]? {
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

    func cachedSidebarSnapshotResponse(_ request: Request) -> [String: Any]? {
        guard request.bypassSidebarCache != true else { return nil }
        let now = Date().timeIntervalSince1970
        let age = now - latestSidebar.updatedAt
        let entry = request.conversationID.flatMap { sidebarEntry(for: $0) }
        var chatSilentSeconds: TimeInterval?
        var walGrowthAgeSeconds: TimeInterval?
        if let rawConvID = request.conversationID,
           let canon = canonicalConversationID(rawConvID),
           lastChatStoreAliveAt > 0,
           let summary = chatStoreSummaries[canon],
           summary.updatedAt > 0 {
            let chatUpdatedUnix = Date(timeIntervalSinceReferenceDate: summary.updatedAt).timeIntervalSince1970
            chatSilentSeconds = max(0.0, now - chatUpdatedUnix)
            if let growthAt = chatStoreLastBytesGrowthAt[canon] {
                walGrowthAgeSeconds = max(0.0, ProcessInfo.processInfo.systemUptime - growthAt)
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
            entryStatus: entry?.status,
            chatSilentSeconds: chatSilentSeconds,
            walGrowthAgeSeconds: walGrowthAgeSeconds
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

    func unboundMarker(_ request: Request) -> String? {
        guard request.action == "query", request.nativeConversationID == nil, request.captureConversation == true,
              request.windowTitle?.isEmpty != false, let marker = request.marker, !marker.isEmpty else { return nil }
        return marker
    }

    func shouldDeferUnboundLookup(_ request: Request, now: TimeInterval) -> Bool {
        guard let miss = lastUnboundMiss, now < miss.until, miss.marker == unboundMarker(request) else { return false }
        if let selected = latestSidebar.selectedID, selected != miss.selection { return false }
        return true
    }

    func recordUnboundMiss(marker: String, now: TimeInterval) {
        let selection = latestSidebar.selectedID
        var delay: TimeInterval = 5
        if let last = lastUnboundMiss, last.marker == marker, last.selection == selection, now - last.until < 60 {
            delay = min(25, last.delay * 2)
        }
        lastUnboundMiss = (marker, selection, delay, now + delay)
    }

}
