import AppKit
import SwiftUI
import ServiceManagement

struct BridgeTask: Decodable, Identifiable {
    let id, state, phase: String
    let age: Int
    var label: String {
        ["waiting":"等待输入", "running":"运行中", "detached":"失联", "pending_sync":"待同步", "completed":"已完成", "task_failed":"失败", "attention_required":"需要处理", "timed_out":"超时", "submission_unknown":"提交结果未知"][state] ?? state
    }
}
struct Route: Decodable {
    let host: String
    let weight: Int
    let standby: Bool
    let capacity, max_capacity: Int?
    let ssh: Bool?
}

struct NodeStatus: Identifiable {
    let id: String
    let sample: Node?
    let role: String?
    let weight, capacity, maxCapacity: Int?
    let failure: String?
    let management: String?
    let pending: String
    var slots: String { capacity.map { "\($0) 路" } ?? "未配置" }
}
struct Node: Decodable, Identifiable {
    let routing: [Route]?
    let window: String?
    let host, arch, version, release, daemon, ax, token: String
    let sampled, duration, pid, worker, rss, threshold, calls, reconnects, port, latency: Int
    let busy, desktop, terminal: Bool
    let tasks, events: [BridgeTask]
    let models, issues: [String]
    let verifiedImageModels: [String]?
    var id: String { host }
    var healthy: Bool { issues.isEmpty && desktop && terminal }
    var accessibilityStatus: String {
        // The helper's ping reports AX trust independently of whether automation is paused.
        guard desktop else { return "待验证" }
        switch ax {
        case "running", "paused", "ready", "granted", "ok": return "已验证"
        case "accessibility_required": return "未授权"
        default: return "待验证"
        }
    }
    var time: String { DateFormatter.localizedString(from:Date(timeIntervalSince1970:Double(sampled)), dateStyle:.none,timeStyle:.medium) }
    var endpoint: String {
        var comps = URLComponents()
        comps.scheme = "http"
        comps.host = "127.0.0.1"
        comps.port = port
        comps.path = "/mcp/terminal"
        return comps.string ?? "127.0.0.1:\(port)/mcp/terminal"
    }
    var report: String {
        ["\(host) · \(arch) · v\(version) · \(release)", "\(time) · \(duration) ms", "Desktop PID \(pid) · AX \(ax) · \(rss) MB", "Terminal PID \(worker) · \(terminal ? "connected" : "unavailable") · \(calls) in flight", "\(tasks.count) tasks", issues.isEmpty ? "检查通过" : issues.joined(separator:"\n")].joined(separator:"\n")
    }
}
struct Snapshot: Decodable { let nodes: [Node]; let errors: [String:String] }

enum Probe {
    static let support = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Gemini Desktop Bridge")

    private static func resolveScript(_ name: String) -> String {
        if name == "console_data.py", let bundled = Bundle.main.resourceURL?.appendingPathComponent("bridge/console_data.py") {
            // Keep the private IPC contract paired with this version of the app.
            return bundled.path
        }
        let installed = support.appendingPathComponent(name)
        if FileManager.default.isReadableFile(atPath: installed.path) {
            return installed.path
        }
        if let bundled = Bundle.main.resourceURL?.appendingPathComponent("bridge/\(name)"),
           FileManager.default.isReadableFile(atPath: bundled.path) {
            return bundled.path
        }
        return installed.path
    }

    private static func runPython(_ scriptName: String, arguments: [String], timeoutSeconds: Double = 35, input: Data? = nil) throws -> Data {
        let p = Process(), pipe = Pipe()
        guard let python = Bundle.main.resourceURL?.appendingPathComponent("python/bin/python3"),
              FileManager.default.isExecutableFile(atPath: python.path) else {
            throw NSError(domain: "Bridge", code: 1, userInfo: [NSLocalizedDescriptionKey: "缺少内置 Python 运行环境，请检查安装包。"])
        }
        p.executableURL = python
        p.arguments = ["-E", "-s", "-B", resolveScript(scriptName)] + arguments
        let stdinPipe = input == nil ? nil : Pipe()
        p.standardInput = stdinPipe
        p.standardOutput = pipe
        // Management output contains private data. Never fold it into diagnostics.
        if input == nil { p.standardError = pipe } else { p.standardError = FileHandle.nullDevice }
        try p.run()
        let killer = DispatchWorkItem { if p.isRunning { p.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeoutSeconds, execute: killer)
        defer { killer.cancel() }
        if let input = input, let writer = stdinPipe?.fileHandleForWriting {
            defer { try? writer.close() }
            try writer.write(contentsOf: input)
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else {
            throw NSError(
                domain: "Bridge",
                code: Int(p.terminationStatus),
                userInfo: [NSLocalizedDescriptionKey: input == nil ? String(decoding: data.prefix(240), as: UTF8.self) : "管理命令未完成"]
            )
        }
        return data
    }

    static func checkImages(model: String) -> String {
        struct Result: Decodable { let verified: Bool; let reads: Int; let status: String }
        do {
            let data = try runPython("image_transport.py", arguments: ["--check", model], timeoutSeconds: 365, input: Data())
            let result = try JSONDecoder().decode(Result.self, from: data)
            if result.verified { return "\(model) 已读对两张测试图，验证有效期为 7 天。" }
            return "未通过视觉验证，收到 \(result.reads)/2 张读取回执（\(result.status)）。自动模式保留原生上传。"
        } catch {
            return "未能验证。请确认本机 Gemini 窗口和 Terminal 已就绪，并在节点空闲时重试。"
        }
    }

    static func setLocalAPI(enabled: Bool) throws {
        _ = try runPython("api_setup.py", arguments: [enabled ? "bootstrap-local" : "stop-local"], timeoutSeconds: 95)
    }

    static func manage(_ request: ManagementRequest) throws -> ManagementReply {
        let input = try JSONEncoder().encode(request)
        guard input.count <= 65536 else {
            return ManagementReply(ok: false, error: "管理请求超过 64 KiB。", token: nil, api: nil)
        }
        let data = try runPython("console_data.py", arguments: ["manage"], timeoutSeconds: request.action == "quota" ? 55 : 24, input: input)
        return try JSONDecoder().decode(ManagementReply.self, from: data)
    }

    static func run(_ action: String) throws -> Snapshot {
        let data = try runPython("bridge_status.py", arguments: [action], timeoutSeconds: 35)
        if action == "local" {
            return Snapshot(nodes: [try JSONDecoder().decode(Node.self, from: data)], errors: [:])
        }
        return try JSONDecoder().decode(Snapshot.self, from: data)
    }

    static func loadConsoleData(range: String = "7d", start: Int? = nil, end: Int? = nil) throws -> ConsoleDataBundle {
        var args = ["bundle", "--range", range]
        if range == "custom", let s = start, let e = end {
            args += ["--start", String(s), "--end", String(e)]
        }
        let data = try runPython("console_data.py", arguments: args, timeoutSeconds: 15)
        return try JSONDecoder().decode(ConsoleDataBundle.self, from: data)
    }

    static func loadTaskDetail(taskId: String) throws -> TaskDetail {
        let data = try runPython("console_data.py", arguments: ["task-detail", "--task-id", taskId], timeoutSeconds: 10)
        return try JSONDecoder().decode(TaskDetail.self, from: data)
    }

    static func exportUsageCSV(range: String = "7d", start: Int? = nil, end: Int? = nil) throws -> Data {
        var args = ["usage-csv", "--range", range]
        if range == "custom", let s = start, let e = end {
            args += ["--start", String(s), "--end", String(e)]
        }
        return try runPython("console_data.py", arguments: args, timeoutSeconds: 15)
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
    @Published var consoleData: ConsoleDataBundle? {
        didSet {
            if oldValue?.scheduling.nodes.map(\.id) != consoleData?.scheduling.nodes.map(\.id) {
                clusterSnapshot = nil
            }
        }
    }
    @Published var consoleDataError = ""
    @Published var selectedTaskDetail: TaskDetail?
    @Published var taskDetailLoading = false
    @Published var usageRange = "7d"
    @Published var customUsageStart = Calendar.current.date(byAdding: .day, value: -7, to: Date()) ?? Date()
    @Published var customUsageEnd = Date()
    @Published var interval = max(10, UserDefaults.standard.integer(forKey:"refreshInterval") == 0 ? 20 : UserDefaults.standard.integer(forKey:"refreshInterval")) {
        didSet {UserDefaults.standard.set(interval,forKey:"refreshInterval")}
    }
    @Published var showMenuBarCount = UserDefaults.standard.bool(forKey: "showMenuBarCount") {
        didSet { UserDefaults.standard.set(showMenuBarCount, forKey: "showMenuBarCount"); onChange?() }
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
    var localName: String? { local?.host ?? consoleData?.releases.localHost }
    var configuredHosts: [String] {
        if let scheduling = consoleData?.scheduling, scheduling.configured {
            return scheduling.nodes.map(\.id)
        }
        if let routes = local?.routing, !routes.isEmpty { return routes.map(\.host) }
        return consoleData?.scheduling.nodes.map(\.id) ?? []
    }

    var nodeStatuses: [NodeStatus] {
        let hosts = Set(configuredHosts).union(nodes.map(\.host)).union(failures.keys)
        let samples = Dictionary(nodes.map { ($0.host, $0) }, uniquingKeysWith: { first, _ in first })
        let routes = Dictionary((local?.routing ?? []).map { ($0.host, $0) }, uniquingKeysWith: { first, _ in first })
        let plans = Dictionary((consoleData?.scheduling.nodes ?? []).map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        let managed = Dictionary(managedNodes.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        return hosts.sorted().map { host in
            let plan = plans[host], route = routes[host], live = managed[host]
            let role = plan?.role ?? route.map { $0.standby ? "备用节点" : "常规节点" }
            let slots = live?.capacity ?? plan?.targetSlots ?? route?.capacity ?? 0
            var pending = "等待采样"
            if host != localName {
                if !peers { pending = "远端采样已关闭" }
                else if route?.ssh == false { pending = "未配置 SSH 目标" }
            }
            let management = clusterSnapshot == nil ? nil : (live == nil ? "未连接或未授权管理" : "管理已连接")
            return NodeStatus(id: host, sample: samples[host], role: role,
                              weight: live?.weight ?? plan?.weight ?? route?.weight,
                              capacity: slots > 0 ? slots : nil,
                              maxCapacity: live?.max_capacity ?? plan?.maxCapacity ?? route?.max_capacity,
                              failure: failures[host], management: management, pending: pending)
        }
    }
    var onChange: (() -> Void)?
    var healthy: Bool { error.isEmpty && failures.isEmpty && !nodes.isEmpty && nodes.allSatisfy { $0.healthy && $0.release == local?.release } }
    @Published private(set) var api: APIServiceInfo?
    @Published private var clusterSnapshot: [PairedNode]?
    var managedNodes: [PairedNode] { clusterSnapshot ?? [] }
    @Published private(set) var apiChecking = false
    @Published private(set) var apiProvisioning = false
    @Published private(set) var managing = false
    @Published private(set) var apiFeedback = ""
    @Published private(set) var apiError = ""
    private var checkID = UUID()
    private var needsControlRefresh = false
    var canManage: Bool { api?.listening == true && api?.managementApiAvailable == true && !managing && !needsControlRefresh && !apiProvisioning }
    var nativeTurns: [NativeTurn] { api?.turns ?? [] }
    var liveTasks: [BridgeTask] {
        let ids = Set(nativeTurns.map(\.id))
        let native = nativeTurns.filter(\.active).map {
            BridgeTask(id: $0.id, state: $0.displayState, phase: $0.status, age: 0)
        }
        return native + nodes.flatMap { $0.tasks }.filter { !ids.contains($0.id) }
    }
    var runningCount: Int { liveTasks.filter { $0.state == "running" || $0.state == "submission_unknown" }.count }
    var queuedCount: Int { liveTasks.filter { $0.state == "queued" || $0.state == "pending_sync" }.count }
    var waitingCount: Int { liveTasks.filter { $0.state == "waiting" }.count }
    var hasCriticalAlert: Bool {
        waitingCount > 0 || (!healthy && (!nodes.isEmpty || !error.isEmpty))
    }
    var apiLocalAddress: String {
        if let addr = api?.localAddress ?? consoleData?.apiService.localAddress, !addr.isEmpty { return addr }
        var comps = URLComponents()
        comps.scheme = "http"
        comps.host = "127.0.0.1"
        comps.port = 8787
        return comps.string ?? "127.0.0.1:8787"
    }
    var logURL: URL { FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/GeminiTerminalBridge.log") }

    func setLocalAPI(enabled: Bool) {
        guard !apiProvisioning, !apiChecking, !managing else { return }
        apiProvisioning = true
        apiError = ""
        apiFeedback = enabled ? "正在启动并验证本机 API…" : "正在等待已接收的 API 任务结束…"
        DispatchQueue.global(qos: .userInitiated).async {
            let result = Result { try Probe.setLocalAPI(enabled: enabled) }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.apiProvisioning = false
                switch result {
                case .success:
                    self.message = enabled ? "已验证本机 API 和管理连接" : "本机 API 已停止"
                    self.apiFeedback = ""
                    self.refresh()
                case .failure(let error):
                    self.apiFeedback = ""
                    self.apiError = "本机 API 操作未完成，\(error.localizedDescription)"
                    self.checkAPI()
                }
                self.onChange?()
            }
        }
    }

    func checkAPI(test: Bool = false) {
        guard !apiChecking, !managing, !apiProvisioning else { return }
        apiChecking = true
        if test { apiFeedback = ""; apiError = "" }
        let id = UUID()
        checkID = id
        let start = Date()
        DispatchQueue.global(qos: .utility).async {
            let reply = try? Probe.manage(ManagementRequest(action: "status"))
            DispatchQueue.main.async { [weak self] in
                guard let self = self, self.checkID == id else { return }
                self.apiChecking = false
                self.needsControlRefresh = false
                let previousNote = self.api?.note
                self.api = reply?.ok == true ? reply?.api : nil
                if self.api?.managementApiAvailable != true { self.clusterSnapshot = nil }
                if previousNote != self.api?.note { self.apiFeedback = "" }
                if test {
                    let duration = Int(Date().timeIntervalSince(start) * 1000)
                    self.apiFeedback = "连接测试 · \(self.api?.note ?? "无法读取状态") · \(duration) ms"
                }
                self.onChange?()
            }
        }
    }

    func manage(_ request: ManagementRequest, success: String,
                completion: (@MainActor @Sendable (String?) -> Void)? = nil) {
        guard canManage else { return }
        checkID = UUID()
        apiChecking = false
        managing = true
        apiError = ""
        apiFeedback = ""
        DispatchQueue.global(qos: .userInitiated).async {
            let reply = try? Probe.manage(request)
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                let issued = request.action == "create" || request.action == "rotate"
                if let reply = reply, reply.ok, !issued || reply.token != nil {
                    if let peers = reply.peers { self.clusterSnapshot = peers.sorted { $0.node < $1.node } }
                    self.message = success
                    completion?(reply.token)
                } else {
                    if ["cluster", "intake", "quota"].contains(request.action) { self.clusterSnapshot = nil }
                    self.apiError = reply?.error ?? "无法确认操作结果，请刷新核对后再操作。"
                    self.message = self.apiError
                }
                // Keep controls disabled until a fresh snapshot arrives. Never replay a command.
                self.needsControlRefresh = true
                self.managing = false
                self.checkAPI()
            }
        }
    }

    func refresh(_ request: String = "mesh") {
        checkAPI()
        guard !busy else { return }
        busy = true
        let action = !peers && request == "mesh" ? "local" : request
        let start = Date()
        if request != "mesh" { message = "正在检查…" }
        else { message = "" }
        let range = usageRange
        let startTs = Int(customUsageStart.timeIntervalSince1970)
        let endTs = Int(customUsageEnd.timeIntervalSince1970)
        DispatchQueue.global(qos:.userInitiated).async {
            let result = Result { try Probe.run(action) }
            let bundleResult = Result { try Probe.loadConsoleData(range: range, start: startTs, end: endTs) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                self.busy = false
                switch result {
                case .success(let snapshot):
                    self.error = ""
                    if !self.peers {
                        self.nodes = Array(snapshot.nodes.prefix(1)); self.failures = [:]
                    } else if action == "mesh" {
                        self.nodes = snapshot.nodes; self.failures = snapshot.errors
                    } else {
                        self.nodes = snapshot.nodes + self.nodes.dropFirst()
                    }
                    if request != "mesh", let first = self.local {
                        let ms = Int(Date().timeIntervalSince(start)*1000)
                        let outcome: String
                        switch action {
                        case "local": outcome = "本机状态已刷新"
                        case "doctor": outcome = first.healthy ? "本机检查通过" : "本机有 \(first.issues.count) 项需核对"
                        default: outcome = "已验证新进程"
                        }
                        self.message = "\(outcome) · \(ms) ms"
                        self.reports = Array(([first.report] + self.reports).prefix(12))
                    }
                case .failure(let err):
                    self.error = err.localizedDescription; self.message = ""
                    if request == "mesh" { self.nodes = []; self.failures = [:] }
                }
                switch bundleResult {
                case .success(let bundle):
                    self.consoleData = bundle
                    self.consoleDataError = ""
                case .failure(let err):
                    self.consoleDataError = err.localizedDescription
                }
                self.onChange?()
            }
        }
    }

    func refreshConsoleDataOnly() {
        let range = usageRange
        let startTs = Int(customUsageStart.timeIntervalSince1970)
        let endTs = Int(customUsageEnd.timeIntervalSince1970)
        DispatchQueue.global(qos: .userInitiated).async {
            let result = Result { try Probe.loadConsoleData(range: range, start: startTs, end: endTs) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                switch result {
                case .success(let bundle):
                    self.consoleData = bundle
                    self.consoleDataError = ""
                case .failure(let err):
                    self.consoleDataError = err.localizedDescription
                }
                self.onChange?()
            }
        }
    }

    private var detailRequest = UUID()

    func loadTaskDetail(taskId: String) {
        let token = UUID()
        detailRequest = token
        selectedTaskDetail = nil
        taskDetailLoading = true
        DispatchQueue.global(qos: .userInitiated).async {
            let result = Result { try Probe.loadTaskDetail(taskId: taskId) }
            DispatchQueue.main.async { [weak self] in
                guard let self = self, self.detailRequest == token else { return }
                self.taskDetailLoading = false
                switch result {
                case .success(let detail):
                    self.selectedTaskDetail = detail
                case .failure(let err):
                    self.message = "详情读取失败：\(err.localizedDescription)"
                    self.selectedTaskDetail = nil
                }
            }
        }
    }

    func exportUsageCSV() {
        let range = usageRange
        let startTs = Int(customUsageStart.timeIntervalSince1970)
        let endTs = Int(customUsageEnd.timeIntervalSince1970)
        let panel = NSSavePanel()
        panel.title = "导出用量统计 CSV"
        panel.nameFieldStringValue = "gemini-bridge-usage-\(range).csv"
        panel.canCreateDirectories = true
        guard panel.runModal() == .OK, let dest = panel.url else { return }
        DispatchQueue.global(qos: .userInitiated).async {
            let result = Result { () -> Void in
                let data = try Probe.exportUsageCSV(range: range, start: startTs, end: endTs)
                try data.write(to: dest, options: .atomic)
            }
            DispatchQueue.main.async { [weak self] in
                switch result {
                case .success:
                    self?.message = "已导出 CSV：\(dest.lastPathComponent)"
                case .failure(let err):
                    self?.error = "CSV 导出失败：\(err.localizedDescription)"
                }
            }
        }
    }

    private var secretChangeCount: Int?

    func copySecret(_ token: String) -> Bool {
        let board = NSPasteboard.general
        let item = NSPasteboardItem()
        item.setString("", forType: .init("org.nspasteboard.ConcealedType"))
        item.setString("", forType: .init("org.nspasteboard.TransientType"))
        item.setString(token, forType: .string)
        board.clearContents()
        guard board.writeObjects([item]) else { message = "复制失败"; return false }
        let count = board.changeCount
        secretChangeCount = count
        DispatchQueue.main.asyncAfter(deadline: .now() + 60) { [weak self] in
            if self?.secretChangeCount == count { self?.clearCopiedSecret() }
        }
        return true
    }

    func clearCopiedSecret() {
        guard let count = secretChangeCount else { return }
        secretChangeCount = nil
        let board = NSPasteboard.general
        if board.changeCount == count { board.clearContents() }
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

    func otherPermissions() -> [PermissionItem] {
        let base = consoleData?.permissions ?? []
        return base.filter { $0.id != "accessibility" && $0.id != "folder_access" }.map { item in
            if item.id == "login_items" && login {
                return PermissionItem(id: item.id, name: item.name, status: "已验证", process: item.process, lastError: "", settingsUrl: item.settingsUrl, optional: item.optional)
            }
            return item
        }
    }
}
