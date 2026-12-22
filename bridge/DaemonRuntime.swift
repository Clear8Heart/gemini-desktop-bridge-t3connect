import AppKit
import Darwin
import Foundation

/// Centralized lifecycle and memory-hygiene runtime for long-lived daemon threads.
///
/// On macOS, detached `Thread`s and non-AppKit `while true` loops do not have a main
/// `NSRunLoop` draining Objective-C / CoreFoundation autorelease pools. Any Foundation,
/// AppKit, or LaunchServices call (`FileManager`, `NSURL`, `NSRunningApplication`,
/// `JSONSerialization`, `Date`, `NSRegularExpression`, etc.) executed inside an
/// unpooled daemon loop leaks into the thread's root pool indefinitely.
enum DaemonRuntime {
    /// Spawns a named background thread wrapped in an outer `autoreleasepool`.
    static func spawnThread(name: String, _ body: @escaping () -> Void) {
        Thread.detachNewThread {
            Thread.current.name = name
            autoreleasepool {
                body()
            }
        }
    }

    /// Runs a daemon loop where every single iteration executes inside its own
    /// `autoreleasepool`, returning `false` from `step` to exit cleanly.
    static func runLoop(_ step: () -> Bool) {
        while true {
            let keepRunning = autoreleasepool {
                step()
            }
            if !keepRunning { break }
        }
    }

    /// Hints libmalloc to return freed empty magazines back to the OS so long-lived
    /// daemon processes keep a flat physical memory footprint.
    static func reclaimUnusedMemory() {
        _ = malloc_zone_pressure_relief(nil, 0)
    }
}

/// Low-overhead PID cache for `Gemini.app` that avoids polling LaunchServices /
/// `NSRunningApplication` every tick while the cached PID is still alive.
struct GeminiProcessCache {
    private(set) var cachedPID: pid_t = 0
    private var lastLookupAt: TimeInterval = 0
    let refreshInterval: TimeInterval

    init(refreshInterval: TimeInterval = 5.0) {
        self.refreshInterval = refreshInterval
    }

    mutating func currentPID(bundleID: String, now: TimeInterval = ProcessInfo.processInfo.systemUptime) -> pid_t {
        if cachedPID > 0, kill(cachedPID, 0) == 0, (now - lastLookupAt) < refreshInterval {
            return cachedPID
        }
        lastLookupAt = now
        let resolved: pid_t = autoreleasepool {
            NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first?.processIdentifier ?? 0
        }
        cachedPID = resolved
        return resolved
    }

    mutating func invalidate() {
        cachedPID = 0
        lastLookupAt = 0
    }
}
