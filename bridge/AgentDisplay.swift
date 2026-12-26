import Foundation
import CoreGraphics

struct AgentDisplayConfig: Decodable, Equatable {
    var enabled = true
    var width = 1920
    var height = 1080
    var returnToMain = false

    init() {}
    private enum CodingKeys: String, CodingKey { case enabled, width, height, returnToMain = "return" }
    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        enabled = try fields.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        width = try fields.decodeIfPresent(Int.self, forKey: .width) ?? 1920
        height = try fields.decodeIfPresent(Int.self, forKey: .height) ?? 1080
        returnToMain = try fields.decodeIfPresent(Bool.self, forKey: .returnToMain) ?? false
        guard (800...7680).contains(width), (600...4320).contains(height) else {
            throw DecodingError.dataCorruptedError(forKey: .width, in: fields, debugDescription: "虚拟屏尺寸无效")
        }
    }
}

// Only a successful create response grants ownership. Never adopt an entry from list.
struct AgentDisplayLease: Codable, Equatable {
    let session: String
    let id: UInt32
    let width: Int
    let height: Int
    var name: String { "Gemini Bridge " + session.suffix(8) }
}

struct AgentDisplayTarget: Equatable {
    let lease: AgentDisplayLease
    let config: AgentDisplayConfig
    let frame: CGRect
    var retiring: Bool {
        !config.enabled || (!config.returnToMain && (lease.width != config.width || lease.height != config.height))
    }
    var returning: Bool { config.returnToMain || retiring }
}

// Frontmost is sticky when a Mac is controlled from a phone. Recent HID
// activity protects the user. Idleness alone never authorizes global events.
enum DisplayInputPolicy {
    static func occupied(frontmost: Bool, idle: TimeInterval, buttonsDown: Bool) -> Bool {
        buttonsDown || (frontmost && (!idle.isFinite || idle < 30))
    }

    static func permitsActiveAX(idle: TimeInterval, buttonsDown: Bool,
                                window: CGRect, target: AgentDisplayTarget?) -> Bool {
        guard let target, !target.returning, !window.isEmpty,
              target.frame.contains(window) else { return false }
        return !occupied(frontmost: true, idle: idle, buttonsDown: buttonsDown)
    }
}

struct AgentDisplayPlacement {
    var lastTarget: AgentDisplayTarget?
    var wasOnDisplay = false
    var yieldUntil: TimeInterval = 0

    mutating func shouldMove(to target: AgentDisplayTarget, onVirtual: Bool, onMain: Bool,
                             active: Bool, now: TimeInterval, yieldSeconds: TimeInterval) -> Bool {
        if target != lastTarget {
            wasOnDisplay = false
            if lastTarget?.returning == true && !target.returning { yieldUntil = 0 }
        }
        lastTarget = target
        // Only a manual move out of our display gets the extra grace period.
        // Merely polling the active application must not extend the lease forever.
        if !target.returning && !onVirtual && wasOnDisplay { yieldUntil = now + yieldSeconds }
        wasOnDisplay = onVirtual
        guard !active else { return false }
        if target.returning { return onVirtual }
        return !onVirtual && onMain && now >= yieldUntil
    }
}

struct AgentDisplayStatus: Codable, Equatable {
    let state: String
    let displayID: UInt32
    let onDisplay: Bool
}

final class AgentDisplay {
    typealias Call = ([String: Any]) -> Data?
    private struct Screen: Decodable { let display_id: UInt32; let name: String? }
    private struct List: Decodable { let displays: [Screen] }
    private let support: URL
    private var leaseURL: URL { support.appendingPathComponent("virtual-display-lease.json") }
    private let call: Call
    private let bounds: (UInt32) -> CGRect?
    private let queue = DispatchQueue(label: "gemini.bridge.agent-display", qos: .utility)
    private var timer: DispatchSourceTimer?
    private var lease: AgentDisplayLease?
    private var nextCheck: TimeInterval = 0
    private var previousConfig: AgentDisplayConfig?
    private var status: AgentDisplayStatus?
    private let lock = NSLock()
    private var published: AgentDisplayTarget?
    var target: AgentDisplayTarget? {
        lock.lock()
        defer { lock.unlock() }
        return published
    }

    init(support: URL, call: @escaping Call = AgentDisplay.invoke,
         bounds: @escaping (UInt32) -> CGRect? = AgentDisplay.liveBounds) {
        self.support = support
        self.call = call
        self.bounds = bounds
        if let data = try? Data(contentsOf: leaseURL),
           let saved = try? JSONDecoder().decode(AgentDisplayLease.self, from: data),
           saved.id != 0, saved.session.hasPrefix("gdb-"), UUID(uuidString: String(saved.session.dropFirst(4))) != nil {
            lease = saved
        }
    }

    func start() {
        guard timer == nil else { return }
        let source = DispatchSource.makeTimerSource(queue: queue)
        source.schedule(deadline: .now(), repeating: .seconds(2), leeway: .milliseconds(300))
        source.setEventHandler { [weak self] in
            autoreleasepool { self?.refresh(now: ProcessInfo.processInfo.systemUptime) }
        }
        timer = source
        source.resume()
    }

    deinit { timer?.cancel() }

    static func liveBounds(_ id: UInt32) -> CGRect? {
        guard id != 0, id != CGMainDisplayID(), CGDisplayIsActive(id) != 0,
              CGDisplayIsInMirrorSet(id) == 0 else { return nil }
        let frame = CGDisplayBounds(id)
        guard !frame.isEmpty, !frame.intersects(CGDisplayBounds(CGMainDisplayID())) else { return nil }
        return frame
    }

    private static func ensureDriver() {
        let status = Process()
        status.executableURL = URL(fileURLWithPath: "/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
        status.arguments = ["status"]
        status.standardInput = FileHandle.nullDevice
        status.standardOutput = FileHandle.nullDevice
        status.standardError = FileHandle.nullDevice
        do { try status.run(); status.waitUntilExit() } catch { return }
        guard status.terminationStatus != 0 else { return }
        let daemon = Process()
        daemon.executableURL = URL(fileURLWithPath: "/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
        daemon.arguments = ["serve", "--no-overlay", "--no-automation-prompts"]
        daemon.standardInput = FileHandle.nullDevice
        daemon.standardOutput = FileHandle.nullDevice
        daemon.standardError = FileHandle.nullDevice
        try? daemon.run()
        Thread.sleep(forTimeInterval: 0.4)
    }

    private static func invoke(_ args: [String: Any]) -> Data? {
        ensureDriver()
        guard let json = try? JSONSerialization.data(withJSONObject: args),
              let payload = String(data: json, encoding: .utf8) else { return nil }
        let process = Process(), pipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
        process.arguments = ["call", "agent_display", payload]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        do { try process.run() } catch { return nil }
        let timeout = DispatchWorkItem { if process.isRunning { process.terminate() } }
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 8, execute: timeout)
        defer { timeout.cancel() }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return process.terminationStatus == 0 ? data : nil
    }

    private func configuration() -> AgentDisplayConfig? {
        do {
            let data = try Data(contentsOf: support.appendingPathComponent("virtual-display.json"))
            return try JSONDecoder().decode(AgentDisplayConfig.self, from: data)
        } catch CocoaError.fileReadNoSuchFile { return AgentDisplayConfig() }
        catch { return nil }
    }

    func valid(_ snapshot: AgentDisplayTarget) -> Bool {
        target == snapshot && configuration() == snapshot.config && bounds(snapshot.lease.id) == snapshot.frame
    }

    private func publish(_ value: AgentDisplayTarget?, _ state: String, onDisplay: Bool = false) {
        lock.lock()
        published = value
        lock.unlock()
        let updated = AgentDisplayStatus(state: state, displayID: value?.lease.id ?? 0, onDisplay: onDisplay)
        guard updated != status else { return }
        let url = support.appendingPathComponent("virtual-display-status.json")
        do {
            try JSONEncoder().encode(updated).write(to: url, options: .atomic)
            status = updated
        } catch { status = nil }
    }

    // Timer and reports are serialized here. Never wait for a subprocess inside a window lease.
    func refresh(now: TimeInterval) {
        guard let config = configuration() else {
            previousConfig = nil
            return publish(nil, "虚拟屏配置无效，已暂停")
        }
        let changed = previousConfig != config
        previousConfig = config
        if !changed, now < nextCheck {
            if let current = target, bounds(current.lease.id) != current.frame {
                publish(nil, "虚拟屏已变化，正在检查")
            } else { return }
        }
        nextCheck = now + 10
        if let owned = lease {
            guard let data = call(["action": "list", "session": owned.session]),
                  let listed = try? JSONDecoder().decode(List.self, from: data) else {
                return publish(nil, "无法确认虚拟屏，等待重试")
            }
            if let match = listed.displays.first(where: { $0.display_id == owned.id }) {
                guard match.name == nil || match.name == owned.name else {
                    return publish(nil, "虚拟屏归属不符，已暂停")
                }
                guard let frame = bounds(owned.id) else { return publish(nil, "等待虚拟屏就绪") }
                let current = AgentDisplayTarget(lease: owned, config: config, frame: frame)
                if current != target { publish(current, "虚拟屏就绪，等待 Gemini 窗口") }
                nextCheck = now + 45
                return
            }
            forgetLease()
        }
        guard config.enabled, !config.returnToMain else {
            return publish(nil, config.enabled ? "已停止自动移入虚拟屏" : "虚拟屏已停用")
        }
        publish(nil, "正在创建虚拟屏")
        let session = "gdb-" + UUID().uuidString
        let name = "Gemini Bridge " + session.suffix(8)
        guard let data = call(["action": "create", "session": session, "name": name,
                               "width": config.width, "height": config.height]),
              let created = try? JSONDecoder().decode(Screen.self, from: data), created.display_id != 0 else {
            return publish(nil, "创建虚拟屏失败，等待重试")
        }
        let owned = AgentDisplayLease(session: session, id: created.display_id, width: config.width, height: config.height)
        lease = owned
        try? JSONEncoder().encode(owned).write(to: leaseURL, options: .atomic)
        nextCheck = 0
    }

    private func forgetLease() {
        lease = nil
        try? FileManager.default.removeItem(at: leaseURL)
        nextCheck = 0
    }

    func report(_ snapshot: AgentDisplayTarget, _ message: String, onDisplay: Bool, safeToRemove: Bool = false) {
        queue.async { [weak self] in
            self?.applyReport(snapshot, message, onDisplay: onDisplay, safeToRemove: safeToRemove)
        }
    }

    func applyReport(_ snapshot: AgentDisplayTarget, _ message: String, onDisplay: Bool, safeToRemove: Bool) {
        guard valid(snapshot) else { return }
        publish(snapshot, message, onDisplay: onDisplay)
        guard snapshot.retiring, safeToRemove, !onDisplay else { return }
        publish(nil, "正在回收虚拟屏")
        let owned = snapshot.lease
        _ = call(["action": "remove", "session": owned.session, "display_id": owned.id])
        // Even on timeout, reconcile with list before forgetting or recreating.
        nextCheck = 0
    }
}
