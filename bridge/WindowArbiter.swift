import Foundation

/// Explicit priority levels for accessing the single Gemini.app AX window on a host.
/// Lower raw values represent higher priority.
enum WindowLeasePriority: Int, Comparable {
    case urgentControl = 0      // stop, answer-input
    case urgentConfirm = 1      // local confirmation with explicit card/diagnostic/pendingSwitch signal
    case submit = 2             // submit
    case completedRead = 3      // completed result query fast-path
    case backgroundConfirm = 4  // routine local confirmation / sidebar scan
    case normalUI = 5           // query, snapshot, select, models, quota, discover, watchJob

    static func < (lhs: WindowLeasePriority, rhs: WindowLeasePriority) -> Bool {
        lhs.rawValue < rhs.rawValue
    }

    var label: String {
        switch self {
        case .urgentControl: return "urgent_control"
        case .urgentConfirm: return "urgent_confirm"
        case .submit: return "submit"
        case .completedRead: return "completed_read"
        case .backgroundConfirm: return "background_confirm"
        case .normalUI: return "normal_ui"
        }
    }
}

struct WindowLease: Equatable {
    let token: UInt64
    let kind: String
    let priority: WindowLeasePriority
    let acquiredAt: TimeInterval
}

/// Thin, thread-safe priority arbiter guarding the single physical critical section
/// (Gemini.app window focus + AX operations) shared between the async control-plane
/// scheduler thread and the autonomous local confirmation thread.
final class WindowArbiter {
    private final class Waiter {
        let id: UInt64
        let kind: String
        let priority: WindowLeasePriority
        let enqueuedAt: TimeInterval
        var grantedLease: WindowLease?
        var cancelled = false

        init(id: UInt64, kind: String, priority: WindowLeasePriority, enqueuedAt: TimeInterval) {
            self.id = id
            self.kind = kind
            self.priority = priority
            self.enqueuedAt = enqueuedAt
        }
    }

    private let condition = NSCondition()
    private var nextToken: UInt64 = 1
    private var currentLease: WindowLease?
    private var waiters: [Waiter] = []
    private var isShutdown = false

    // Anti-starvation fairness state: prevent back-to-back non-stop leases of the exact same
    // kind from starving another high/confirm/submit waiter indefinitely.
    private var lastGrantedKind: String = ""
    private var consecutiveSameKindGrants: Int = 0

    // Observability counters
    private var totalGrants: UInt64 = 0
    private var preemptHits: UInt64 = 0
    private var currentLeasePreemptCounted = false
    private var lastLeaseMs: Int = 0
    private var grantsByKind: [String: UInt64] = [:]

    func acquire(
        kind: String,
        priority: WindowLeasePriority,
        timeout: TimeInterval,
        cancelCheck: (() -> Bool)? = nil
    ) -> WindowLease? {
        let now = ProcessInfo.processInfo.systemUptime
        let deadline = now + max(0.0, timeout)

        condition.lock()
        defer { condition.unlock() }

        if isShutdown || cancelCheck?() == true {
            return nil
        }

        // Fast path: uncontended acquisition
        if currentLease == nil && waiters.isEmpty {
            return grantLocked(kind: kind, priority: priority, now: now)
        }

        let waiterID = nextToken
        nextToken &+= 1
        let waiter = Waiter(id: waiterID, kind: kind, priority: priority, enqueuedAt: now)
        waiters.append(waiter)
        // Wake anyone observing waiters (not strictly needed for acquire, safe no-op)
        while waiter.grantedLease == nil {
            if isShutdown || cancelCheck?() == true {
                waiter.cancelled = true
                waiters.removeAll { $0.id == waiterID }
                return nil
            }
            let currentNow = ProcessInfo.processInfo.systemUptime
            if currentNow >= deadline {
                waiter.cancelled = true
                waiters.removeAll { $0.id == waiterID }
                return nil
            }
            // If the lease became free while we are the selected next waiter, claim it.
            if currentLease == nil, let chosen = pickNextWaiterLocked(), chosen.id == waiterID {
                waiters.removeAll { $0.id == waiterID }
                let lease = grantLocked(kind: kind, priority: priority, now: currentNow)
                waiter.grantedLease = lease
                return lease
            }
            let remaining = deadline - currentNow
            let slice = cancelCheck != nil ? min(0.03, remaining) : min(0.20, remaining)
            condition.wait(until: Date(timeIntervalSinceNow: max(0.005, slice)))
        }

        if let granted = waiter.grantedLease {
            if isShutdown || cancelCheck?() == true {
                releaseLocked(granted, now: ProcessInfo.processInfo.systemUptime)
                return nil
            }
            return granted
        }
        return nil
    }

    func release(_ lease: WindowLease) {
        let now = ProcessInfo.processInfo.systemUptime
        condition.lock()
        defer { condition.unlock() }
        releaseLocked(lease, now: now)
    }

    private func releaseLocked(_ lease: WindowLease, now: TimeInterval) {
        guard let active = currentLease, active.token == lease.token else {
            return
        }
        lastLeaseMs = max(0, Int((now - active.acquiredAt) * 1000))
        currentLease = nil
        currentLeasePreemptCounted = false

        if !isShutdown, let next = pickNextWaiterLocked() {
            waiters.removeAll { $0.id == next.id }
            next.grantedLease = grantLocked(kind: next.kind, priority: next.priority, now: now)
        }
        condition.broadcast()
    }

    /// Returns true if any non-cancelled waiter has priority strictly higher than `holderPriority`,
    /// or if the arbiter is shutting down.
    func shouldPreempt(holderPriority: WindowLeasePriority) -> Bool {
        condition.lock()
        defer { condition.unlock() }
        if isShutdown { return true }
        let hit = waiters.contains { !$0.cancelled && $0.priority < holderPriority }
        if hit && !currentLeasePreemptCounted {
            currentLeasePreemptCounted = true
            preemptHits &+= 1
        }
        return hit
    }

    /// Returns true if any non-cancelled waiter has priority at or above `priority`.
    func hasWaiter(atOrAbove priority: WindowLeasePriority) -> Bool {
        condition.lock()
        defer { condition.unlock() }
        if isShutdown { return true }
        return waiters.contains { !$0.cancelled && $0.priority <= priority }
    }

    func shutdown() {
        condition.lock()
        isShutdown = true
        for waiter in waiters {
            waiter.cancelled = true
        }
        waiters.removeAll()
        condition.broadcast()
        condition.unlock()
    }

    func observabilityMetrics() -> [String: Any] {
        condition.lock()
        defer { condition.unlock() }
        var metrics: [String: Any] = [
            "arbiter_owner": currentLease?.kind ?? "idle",
            "arbiter_owner_priority": currentLease?.priority.label ?? "none",
            "arbiter_waiters": waiters.filter { !$0.cancelled }.count,
            "arbiter_grants_total": totalGrants,
            "arbiter_preempt_hits": preemptHits,
            "arbiter_last_lease_ms": lastLeaseMs,
        ]
        if !grantsByKind.isEmpty {
            metrics["arbiter_grants_by_kind"] = grantsByKind
        }
        return metrics
    }

    private func grantLocked(kind: String, priority: WindowLeasePriority, now: TimeInterval) -> WindowLease {
        let token = nextToken
        nextToken &+= 1
        let lease = WindowLease(token: token, kind: kind, priority: priority, acquiredAt: now)
        currentLease = lease
        currentLeasePreemptCounted = false
        totalGrants &+= 1
        grantsByKind[kind, default: 0] &+= 1
        if kind == lastGrantedKind {
            consecutiveSameKindGrants += 1
        } else {
            lastGrantedKind = kind
            consecutiveSameKindGrants = 1
        }
        return lease
    }

    private func pickNextWaiterLocked() -> Waiter? {
        let active = waiters.filter { !$0.cancelled }
        guard !active.isEmpty else { return nil }
        let sorted = active.sorted { lhs, rhs in
            if lhs.priority != rhs.priority {
                return lhs.priority < rhs.priority
            }
            if lhs.enqueuedAt != rhs.enqueuedAt {
                return lhs.enqueuedAt < rhs.enqueuedAt
            }
            return lhs.id < rhs.id
        }
        let best = sorted[0]
        // Anti-starvation: never defer urgentControl; otherwise, if the same kind has won
        // 2+ consecutive leases and another peer waiter (<= completedRead) is waiting, give
        // the other waiter one fair turn. After 3+ consecutive same-kind grants, allow any
        // alternate waiter (including normalUI) so read/query traffic cannot starve indefinitely.
        if best.priority != .urgentControl,
           best.kind == lastGrantedKind,
           consecutiveSameKindGrants >= 2 {
            if let alternate = sorted.first(where: { $0.kind != lastGrantedKind && $0.priority <= .completedRead }) {
                return alternate
            }
            if consecutiveSameKindGrants >= 3,
               let anyAlternate = sorted.first(where: { $0.kind != lastGrantedKind }) {
                return anyAlternate
            }
        }
        return best
    }
}

/// Lightweight in-memory ring-buffer latency tracker recording ALL completed actions
/// (including <1500ms fast reads and confirmation clicks) for real-time observability.
final class ActionLatencyTracker {
    private let lock = NSLock()
    private let capacity: Int
    private var buckets: [String: [Int]] = [:]
    private var totals: [String: UInt64] = [:]

    init(capacity: Int = 128) {
        self.capacity = max(16, capacity)
    }

    func record(_ key: String, ms: Int) {
        let clamped = max(0, ms)
        lock.lock()
        var arr = buckets[key] ?? []
        if arr.count >= capacity {
            arr.removeFirst(arr.count - capacity + 1)
        }
        arr.append(clamped)
        buckets[key] = arr
        totals[key, default: 0] &+= 1
        lock.unlock()
    }

    func snapshot() -> [String: [String: Any]] {
        lock.lock()
        let copy = buckets
        let countCopy = totals
        lock.unlock()
        var out: [String: [String: Any]] = [:]
        for (key, vals) in copy where !vals.isEmpty {
            let sorted = vals.sorted()
            let n = sorted.count
            let p50 = sorted[min(n - 1, max(0, Int(round(0.50 * Double(n - 1)))))]
            let p90 = sorted[min(n - 1, max(0, Int(round(0.90 * Double(n - 1)))))]
            out[key] = [
                "n": countCopy[key] ?? UInt64(n),
                "window_n": n,
                "p50_ms": p50,
                "p90_ms": p90,
                "max_ms": sorted[n - 1],
            ]
        }
        return out
    }
}
