import AppKit
import SwiftUI
import ServiceManagement

struct BridgeTask: Decodable, Identifiable {
    let id, state, phase: String
    let age: Int
    var label: String {
        ["waiting":"等待输入", "running":"运行中", "detached":"失联", "pending_sync":"待同步", "completed":"已完成", "task_failed":"失败", "attention_required":"需要处理", "timed_out":"超时"][state] ?? state
    }
}
struct Route: Decodable { let host: String; let weight: Int; let standby: Bool }
struct Node: Decodable, Identifiable {
    let routing: [Route]?
    let window: String?
    let host, arch, version, release, daemon, ax, token: String
    let sampled, duration, pid, worker, rss, threshold, calls, reconnects, port, latency: Int
    let busy, desktop, terminal: Bool
    let tasks, events: [BridgeTask]
    let models, issues: [String]
    var id: String { host }
    var healthy: Bool { issues.isEmpty && desktop && terminal }
    var time: String { DateFormatter.localizedString(from:Date(timeIntervalSince1970:Double(sampled)), dateStyle:.none,timeStyle:.medium) }
    var endpoint: String { "http://127.0.0.1:\(port)/mcp/terminal" }
    var report: String {
        ["\(host) · \(arch) · v\(version) · \(release)", "\(time) · \(duration) ms", "Desktop PID \(pid) · AX \(ax) · \(rss) MB", "Terminal PID \(worker) · \(terminal ? "connected" : "unavailable") · \(calls) in flight", "\(tasks.count) tasks", issues.isEmpty ? "检查通过" : issues.joined(separator:"\n")].joined(separator:"\n")
    }
}
struct Snapshot: Decodable { let nodes: [Node]; let errors: [String:String] }

enum Probe {
    static let support = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Gemini Desktop Bridge")
    static func run(_ action: String) throws -> Snapshot {
        let p = Process(), pipe = Pipe()
        p.executableURL = URL(fileURLWithPath:"/usr/bin/python3")
        p.arguments = ["-B",support.appendingPathComponent("bridge_status.py").path,action]
        p.standardOutput = pipe; p.standardError = pipe
        try p.run()
        let killer = DispatchWorkItem { if p.isRunning { p.terminate() } }
        DispatchQueue.global().asyncAfter(deadline:.now()+35,execute:killer)
        defer { killer.cancel() }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else {
            throw NSError(domain:"Bridge",code:Int(p.terminationStatus),userInfo:[NSLocalizedDescriptionKey:String(decoding:data.prefix(200),as:UTF8.self)])
        }
        return try JSONDecoder().decode(Snapshot.self,from:data)
    }
    static func tail(_ url: URL) -> String {
        guard let handle = try? FileHandle(forReadingFrom:url) else { return "暂无日志" }
        defer { try? handle.close() }
        do {
            let size = try handle.seekToEnd()
            try handle.seek(toOffset:size > 32768 ? size - 32768 : 0)
            let data = try handle.read(upToCount:32768) ?? Data()
            return String(decoding:data,as:UTF8.self).split(separator:"\n").suffix(60).joined(separator:"\n")
        } catch { return error.localizedDescription }
    }
}

@MainActor final class Store: ObservableObject {
    @Published var nodes = [Node]()
    @Published var failures = [String:String]()
    @Published var interval = max(10, UserDefaults.standard.integer(forKey:"refreshInterval") == 0 ? 20 : UserDefaults.standard.integer(forKey:"refreshInterval")) {
        didSet {UserDefaults.standard.set(interval,forKey:"refreshInterval")}
    }
    @Published var busy = false
    @Published var error = ""
    @Published var message = ""
    @Published var page = Page.overview
    @Published var log = ""
    @Published var reports = [String]()
    @Published var login = SMAppService.mainApp.status == .enabled
    @Published var peers = UserDefaults.standard.object(forKey:"peers") as? Bool ?? true {
        didSet { UserDefaults.standard.set(peers,forKey:"peers"); if !peers {nodes=Array(nodes.prefix(1));failures=[:]}; refresh() }
    }
    var local: Node? { nodes.first }
    var onChange: (() -> Void)?
    var healthy: Bool { error.isEmpty && failures.isEmpty && !nodes.isEmpty && nodes.allSatisfy { $0.healthy && $0.release == local?.release } }
    var logURL: URL { FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/GeminiTerminalBridge.log") }
    func refresh(_ request: String = "mesh") {
        guard !busy else { return }
        busy = true
        let action = !peers && request == "mesh" ? "doctor" : request
        let start = Date()
        if request != "mesh" { message = "正在检查…" }
        else { message = "" }
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try Probe.run(action) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self else {return}
                self.busy = false
                switch result {
                case .success(let snapshot):
                    self.error = ""
                    if action == "mesh" || !self.peers {
                        self.nodes = snapshot.nodes; self.failures = snapshot.errors
                    } else {
                        self.nodes = snapshot.nodes + self.nodes.dropFirst()
                    }
                    if request != "mesh", let first = self.local {
                        let ms = Int(Date().timeIntervalSince(start)*1000)
                        let outcome = action == "doctor" ? (first.healthy ? "本机检查通过" : "本机有 \(first.issues.count) 项需核对") : "已验证新进程"
                        self.message = "\(outcome) · \(ms) ms"
                        self.reports = Array(([first.report] + self.reports).prefix(12))
                    }
                case .failure(let err):
                    self.error = err.localizedDescription; self.message = ""
                    if request == "mesh" { self.nodes = []; self.failures = [:] }
                }
                self.onChange?()
            }
        }
    }
    func copy(_ text:String) {
        let board=NSPasteboard.general; board.clearContents()
        message = board.setString(text,forType:.string) ? "已复制" : "复制失败"
    }
    func loadLog() {
        let url = logURL
        DispatchQueue.global().async { let s = Probe.tail(url); DispatchQueue.main.async { [weak self] in self?.log = s } }
    }
    func editConfig() {
        let url=FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".claude-server-commander/config.json")
        guard FileManager.default.fileExists(atPath:url.path) else {
            error = "Desktop Commander 尚未生成配置文件"
            return
        }
        if !NSWorkspace.shared.open(url) { error = "无法打开配置文件" }
    }
    func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {try SMAppService.mainApp.unregister()} else {try SMAppService.mainApp.register()}
            login = SMAppService.mainApp.status == .enabled
            message = SMAppService.mainApp.status == .requiresApproval ? "请在系统设置中批准登录项" : "登录项已更新"
        } catch { self.error = error.localizedDescription }
        onChange?()
    }
}
