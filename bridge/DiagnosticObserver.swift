import Foundation
import SQLite3

/// Unified discovery for Gemini Desktop diagnostic*.log files.
enum DiagnosticLogDiscovery {
    static func newestLogURL(in logsDir: URL) -> URL? {
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: logsDir,
            includingPropertiesForKeys: [.contentModificationDateKey],
            options: [.skipsHiddenFiles]
        ) else { return nil }
        var newestURL: URL?
        var newestDate = Date.distantPast
        for url in entries {
            let name = url.lastPathComponent
            guard name.hasPrefix("diagnostic"), name.hasSuffix(".log") else { continue }
            let mod = (try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            if mod > newestDate {
                newestDate = mod
                newestURL = url
            }
        }
        return newestURL
    }
}

extension BridgeDaemon {
    struct ChatStoreSummary {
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

    struct LiveToolState {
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

    func confirmBoundSubmitViaChatStore(
        result: [String: Any],
        rawConvID: String,
        deadline: TimeInterval,
        isCancelled: () -> Bool
    ) -> [String: Any] {
        let convID = canonicalKey(rawConvID)
        guard !convID.isEmpty else { return result }
        let walWaitCap: TimeInterval = hostProfile.swiftBudgets.walWaitCapS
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
    func discoverChatStorePath() -> String? {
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

    func readChatStoreSummaries(at storePath: String) -> [String: ChatStoreSummary]? {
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
            SELECT rc.cid,
                   MAX(COALESCE(rc.ZLASTUPDATEDTIME, 0), COALESCE(MAX(m.ZCREATEDTIME), 0)) AS effective_updated_at,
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
            ORDER BY effective_updated_at DESC;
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

    func readSingleChatStoreSummary(at storePath: String, rawConvID: String) -> ChatStoreSummary? {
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
            SELECT MAX(COALESCE(tc.ZLASTUPDATEDTIME, 0), COALESCE(MAX(m.ZCREATEDTIME), 0)),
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

    static func mcpToolMatches(diagnosticTool: String, mcpTool: String) -> Bool {
        guard !diagnosticTool.isEmpty, !mcpTool.isEmpty else { return false }
        if diagnosticTool == mcpTool { return true }
        return diagnosticTool.hasSuffix(":\(mcpTool)")
    }

    func diagnosticLogLoop() {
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
        DaemonRuntime.runLoop {
            condition.lock()
            let stop = draining
            condition.unlock()
            if stop { return false }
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
                if let newest = DiagnosticLogDiscovery.newestLogURL(in: logsDir) {
                    let newestMod = (try? newest.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                    if Date().timeIntervalSince(newestMod) < 60.0 {
                        condition.lock()
                        lastDiagnosticLogAliveAt = now
                        condition.unlock()
                    }
                    if newest.path != currentPath {
                        let isInitial = currentPath.isEmpty
                        currentPath = newest.path
                        var st = stat()
                        currentOffset = (isInitial && stat(currentPath, &st) == 0) ? st.st_size : 0
                        diagLineRemainder.removeAll(keepingCapacity: true)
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
                            var wakeConfirm = false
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
                                    wakeConfirm = true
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
                            if wakeConfirm {
                                wakeConfirmationWorker()
                            }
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
                                if watchedSessions[convID] != nil {
                                    chatStoreDirtyConvs.insert(convID)
                                }
                                recentQueryResults.removeValue(forKey: convID)
                            }
                            if chatStoreDirtyConvs.count > 64 {
                                let watchedDirty = chatStoreDirtyConvs.filter { watchedSessions[$0] != nil }
                                let changedWatched = changed.filter { watchedSessions[$0] != nil }
                                chatStoreDirtyConvs = watchedDirty.union(changedWatched)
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
            return true
        }
    }

    func buildProgressPayloadLocked(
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

        var thoughtSeq: UInt64 = 0
        if let thought = liveThoughtsByConv[convID],
           !thought.text.isEmpty,
           (uptimeNow - thought.updatedAt) < 600.0 {
            thoughtSeq = thought.seq
            progress["thought_text"] = thought.text
            progress["thought_seq"] = thought.seq
            progress["thought_source"] = "allow:\(thought.action)"
        }

        guard !stage.isEmpty || !toolName.isEmpty || !appFlow.isEmpty || thoughtSeq > 0 else {
            return nil
        }
        let sig = "\(stage)|\(toolName)|\(toolPhase)|\(toolDetail)|\(toolSeq)|\(appFlow)|\(thoughtSeq)|\(singleSession)"
        return (progress, sig, bytes)
    }

    func chatActivityFieldsLocked(for convID: String, now: TimeInterval) -> [String: Any] {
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

}
