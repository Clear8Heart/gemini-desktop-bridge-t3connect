import AppKit
import SwiftUI

struct DesktopHelperPageView: View {
    @ObservedObject var store: Store
    let onRequestRestart: (String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let n = store.local {
                ConsoleCard("Gemini Desktop 助手 · \(n.host)") {
                    KeyValueRow("进程状态", n.desktop ? "PID \(n.pid)" : "无响应")
                    KeyValueRow("辅助功能探针", n.ax)
                    KeyValueRow("LaunchAgent", n.daemon)
                    KeyValueRow("Gemini 窗口", n.window ?? "未检查")
                    KeyValueRow("Gemini 内存", n.threshold > 0 ? "\(n.rss) / \(n.threshold) MB" : "\(n.rss) MB")
                    if n.threshold > 0 {
                        ProgressView(value: min(1.0, Double(n.rss) / Double(n.threshold)))
                    }
                }

                ConsoleCard("实时可用模型目录") {
                    if n.models.isEmpty {
                        Text("暂未采样到可用模型").foregroundColor(.secondary)
                    } else {
                        ForEach(n.models, id: \.self) { Text($0) }
                    }
                }

                HStack {
                    Button("打开运行支持目录") { NSWorkspace.shared.open(Probe.support) }
                    Spacer()
                    Button("重启本机桌面助手…") { onRequestRestart("desktop") }
                        .disabled(store.busy || n.busy || n.calls > 0)
                }
            } else {
                EmptyOtterView(title: "等待本机桌面助手状态", subtitle: "点击右上角刷新以读取本机 Gemini Desktop 助手探针。")
            }
        }
    }
}

struct TerminalMCPPageView: View {
    @ObservedObject var store: Store
    @Binding var showLog: Bool
    let onRequestRestart: (String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let n = store.local {
                ConsoleCard("Terminal MCP / Desktop Commander · \(n.host)") {
                    KeyValueRow("连接状态", n.terminal ? "已连接 · \(n.latency) ms" : "未连接")
                    KeyValueRow("MCP 地址", n.endpoint)
                    KeyValueRow("凭据文件", n.token)
                    KeyValueRow("进行中请求 / 重连次数", "\(n.calls) / \(n.reconnects)")
                    KeyValueRow("工作进程", "PID \(n.worker)")
                    HStack {
                        Button("复制 MCP 地址") { store.copy(n.endpoint) }
                        Button("打开配置") { store.editConfig() }
                        Spacer()
                        Button("重启本机终端 MCP…") { onRequestRestart("terminal") }
                            .disabled(store.busy || n.busy || n.calls > 0)
                    }
                }

                ConsoleCard("终端日志") {
                    HStack {
                        Button(showLog ? "收起日志" : "查看最近 60 行") {
                            showLog.toggle()
                            if showLog { store.loadLog() }
                        }
                        Button("在访达中显示") {
                            NSWorkspace.shared.activateFileViewerSelecting([store.logURL])
                        }
                    }
                    if showLog {
                        Text(verbatim: store.log)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                    }
                }
            } else {
                EmptyOtterView(title: "等待本机 Terminal MCP 状态", subtitle: "点击右上角刷新以读取本地 Terminal MCP 连接与日志。")
            }
        }
    }
}

struct FilesPageView: View {
    @ObservedObject var store: Store

    private var files: FilesInfo? { store.consoleData?.files }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let f = files {
                ConsoleCard("已登记的共享目录（tasks.sqlite3）") {
                    if f.sharedFolders.isEmpty {
                        Text("尚未在本地登记共享目录。").foregroundColor(.secondary)
                    } else {
                        ForEach(f.sharedFolders) { folder in
                            HStack {
                                VStack(alignment: .leading, spacing: 2) {
                                    HStack(spacing: 6) {
                                        Text(folder.name).fontWeight(.medium)
                                        if folder.isDefault { StatusPill(text: "默认", tone: .accent) }
                                        StatusPill(text: "权限待验证", tone: .warn)
                                    }
                                    Text(folder.path).font(.system(.caption, design: .monospaced)).foregroundColor(.secondary)
                                }
                                Spacer()
                                Button("在访达中显示") {
                                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: folder.path)])
                                }.controlSize(.small)
                            }
                            Divider()
                        }
                    }
                }

                ConsoleCard("Bridge 自管数据与产物目录", subtitle: f.supportDir) {
                    if f.managedItems.isEmpty {
                        Text("支持目录尚无自管文件。").foregroundColor(.secondary)
                    } else {
                        ForEach(f.managedItems) { item in
                            HStack {
                                Text(item.name).font(.system(.callout, design: .monospaced))
                                StatusPill(text: item.category, tone: .neutral)
                                Spacer()
                                Text(item.sizeBytes > 0 ? ConsoleFormat.bytes(item.sizeBytes) : "—")
                                    .font(.caption)
                                    .foregroundColor(.secondary)
                                    .monospacedDigit()
                            }
                        }
                    }
                    HStack {
                        Button("打开支持目录") { NSWorkspace.shared.open(URL(fileURLWithPath: f.supportDir)) }
                        Spacer()
                    }
                    Text(f.cleanupNote).font(.caption).foregroundColor(.secondary)
                }
            } else {
                EmptyOtterView(title: "暂无文件与产物数据", subtitle: "点击右上角刷新以检查本地支持目录与共享目录登记。")
            }
        }
    }
}

struct PermissionsPageView: View {
    @ObservedObject var store: Store

    private var permissions: [PermissionItem] { store.resolvedPermissions() }

    private func tone(for status: String) -> StatusPill.Tone {
        if status == "已验证" { return .ok }
        if status == "未授权" { return .warn }
        return .neutral
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("未取得明确证据的权限一律显示“待验证”，不会自动申请或代替用户授予 macOS 系统隐私权限。")
                    .font(.callout)
                    .foregroundColor(.secondary)
                Spacer()
                Button("重新检测") { store.refresh("doctor") }.disabled(store.busy)
            }

            if permissions.isEmpty {
                EmptyOtterView(title: "等待权限自检", subtitle: "点击右上角“重新检测”读取本机各项权限与负责进程状态。")
            } else {
                ConsoleCard("本机权限项（Q41）") {
                    ForEach(permissions) { perm in
                        HStack(alignment: .top, spacing: 12) {
                            VStack(alignment: .leading, spacing: 3) {
                                HStack(spacing: 8) {
                                    Text(perm.name).fontWeight(.medium)
                                    StatusPill(text: perm.status, tone: tone(for: perm.status))
                                    if perm.optional {
                                        Text("可选").font(.caption2).foregroundColor(.secondary)
                                    }
                                }
                                Text("负责进程：\(perm.process)").font(.caption).foregroundColor(.secondary)
                                if !perm.lastError.isEmpty {
                                    Text("说明 / 最近原因：\(perm.lastError)").font(.caption).foregroundColor(.secondary)
                                }
                            }
                            Spacer()
                            if let url = URL(string: perm.settingsUrl) {
                                Button("打开系统设置") {
                                    NSWorkspace.shared.open(url)
                                }.controlSize(.small)
                            }
                        }
                        Divider()
                    }
                }
            }
        }
    }
}

struct DiagnosticsPageView: View {
    @ObservedObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let n = store.local {
                ConsoleCard("本机诊断报告 · \(n.host)") {
                    Text(verbatim: n.report)
                        .textSelection(.enabled)
                        .font(.system(.body, design: .monospaced))
                    HStack {
                        Button("复制报告") { store.copy(n.report) }
                        Button("运行完整体检") { store.refresh("doctor") }.disabled(store.busy)
                    }
                }

                if !store.reports.isEmpty {
                    ConsoleCard("最近检查记录") {
                        ForEach(Array(store.reports.enumerated()), id: \.offset) { _, report in
                            Text(verbatim: report).font(.caption).textSelection(.enabled)
                            Divider()
                        }
                    }
                }

                ConsoleCard("日志与最近任务事件") {
                    HStack {
                        Button("在访达中显示守护日志") {
                            NSWorkspace.shared.activateFileViewerSelecting([
                                FileManager.default.homeDirectoryForCurrentUser
                                    .appendingPathComponent("Library/Logs/gemini-desktop-bridge.watchdog.log")
                            ])
                        }
                        Button("在访达中显示终端日志") {
                            NSWorkspace.shared.activateFileViewerSelecting([store.logURL])
                        }
                    }
                    Divider()
                    if n.events.isEmpty {
                        Text("暂无最近事件").foregroundColor(.secondary)
                    } else {
                        ForEach(Array(n.events.enumerated()), id: \.offset) { _, e in
                            KeyValueRow(e.label, "\(String(e.id.suffix(12))) · \(e.phase) · \(ConsoleFormat.age(e.age))")
                        }
                    }
                }
            } else {
                EmptyOtterView(title: "等待诊断数据", subtitle: "点击右上角“本机体检”或“刷新”收集本机诊断信息。")
            }
        }
    }
}

private struct ImageTransportSettings: View {
    let node: Node
    @State private var mode = "auto"
    @State private var model = ""
    @State private var checking = false
    @State private var confirm = false
    @State private var message = ""
    private let file = Probe.support.appendingPathComponent("image-mode")

    private var explanation: String {
        switch mode {
        case "native": return "每张图片都通过 Gemini 的附件窗口上传。"
        case "terminal": return "只按路径读取，适用于已验证的模型。无读取回执时报告失败，不自动重发。"
        default: return "单图直接上传。多图在本机模型通过视觉验证后优先用 Terminal，条件不满足时改用原生上传。"
        }
    }

    var body: some View {
        ConsoleCard("图片传输 · \(node.host)") {
            Picker("本机任务", selection: Binding(get: { mode }, set: { value in
                do {
                    try value.write(to: file, atomically: true, encoding: .utf8)
                    mode = value
                    message = ""
                } catch { message = "无法保存本机图片策略，原设置仍然有效。" }
            })) {
                Text("自动").tag("auto")
                Text("原生上传").tag("native")
                Text("Terminal 读取").tag("terminal")
            }.pickerStyle(.segmented)
            Text(explanation).font(.caption).foregroundColor(.secondary)
            Divider()
            if !node.models.isEmpty {
                HStack {
                    Picker("验证模型", selection: $model) {
                        ForEach(node.models, id: \.self) { Text($0).tag($0) }
                    }.frame(maxWidth: 300).disabled(checking)
                    Button(checking ? "验证中…" : "验证视觉读取") { confirm = true }
                        .disabled(checking || !node.models.contains(model) || node.busy || node.calls > 0 || !node.terminal)
                }
            }
            let verified = node.verifiedImageModels ?? []
            Text(verified.isEmpty ? "本机暂无已验证模型" : "已验证：" + verified.joined(separator: "、"))
                .font(.caption).foregroundColor(.secondary)
            if !message.isEmpty { Text(message).font(.callout) }
        }
        .onAppear {
            if let raw = try? String(contentsOf: file, encoding: .utf8) {
                let value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                mode = ["auto", "native", "terminal"].contains(value) ? value : "native"
            }
            model = node.models.first ?? ""
        }
        .alert("在本机发起一次 Gemini 测试？", isPresented: $confirm) {
            Button("取消", role: .cancel) {}
            Button("验证") {
                let selected = model
                checking = true
                message = "正在检查两张随机色条图。"
                Task { @MainActor in
                    message = await Task.detached { Probe.checkImages(model: selected) }.value
                    checking = false
                }
            }
        } message: {
            Text("使用 \(model) 读取两张自动生成的图片，会占用 Gemini 窗口和一次任务额度。不会读取你的图片。")
        }
    }
}

struct SettingsPageView: View {
    @ObservedObject var store: Store
    @Binding var appearance: String

    private var releases: ReleaseInfo? { store.consoleData?.releases }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            ConsoleCard("外观与菜单栏") {
                Picker("外观", selection: $appearance) {
                    Text("跟随系统").tag("system")
                    Text("浅色").tag("light")
                    Text("深色").tag("dark")
                }.pickerStyle(.segmented)

                Picker("自动刷新间隔", selection: $store.interval) {
                    ForEach([10, 20, 60, 120], id: \.self) { seconds in
                        Text("\(seconds) 秒").tag(seconds)
                    }
                }.frame(maxWidth: 240)

                Toggle("登录时启动菜单栏", isOn: Binding(get: { store.login }, set: { _ in store.toggleLogin() }))
                Toggle("在菜单栏图标旁显示活跃任务数量", isOn: $store.showMenuBarCount)
                Toggle("通过已有 SSH 配置读取远端节点的只读状态", isOn: $store.peers).disabled(store.busy)
                Text("退出菜单栏不会停止后台服务；节点检查只传输状态和任务标识，不传输提示词或密钥。")
                    .font(.caption)
                    .foregroundColor(.secondary)
            }

            if let local = store.local { ImageTransportSettings(node: local) }

            ConsoleCard("数据保留策略（Q40 默认规则，只读展示）") {
                ForEach(store.consoleData?.retention ?? []) { rule in
                    KeyValueRow(rule.name, "\(rule.retentionLabel) · \(rule.scope)")
                }
                Text("API 明文密钥始终排除在日志和统计导出之外；请求日志默认不存完整提示词与回复。")
                    .font(.caption)
                    .foregroundColor(.secondary)
            }

            ConsoleCard("版本与升级（Q43）") {
                if let r = releases {
                    KeyValueRow("本机主机 / 架构", "\(r.localHost) · \(r.arch)")
                    KeyValueRow("当前版本 / 发布标识", "v\(r.currentVersion) · \(r.currentRelease)")
                    KeyValueRow("适用更新版本", r.availableVersion)
                    KeyValueRow("清单校验状态", r.verification)
                    KeyValueRow("升级策略", r.updatePolicy)
                    KeyValueRow("本机备份", r.backups.isEmpty ? "暂无备份目录记录" : r.backups.joined(separator: ", "))
                } else if let local = store.local {
                    KeyValueRow("本机 / 发布标识", "\(local.host) · \(local.arch) · \(local.release)")
                }

                if !store.nodes.isEmpty {
                    Divider()
                    ForEach(store.nodes) { node in
                        KeyValueRow("节点 · \(node.host)", "v\(node.version) · \(node.release) · \(node.healthy ? "已验证" : "需核对")")
                    }
                }

                UnavailableNotice(
                    title: "检查更新、串行更新全部与回滚",
                    detail: "0.3 滚动发布与远端回滚接口尚未接入，当前仅只读核对各节点版本与本地备份。"
                )

                if let local = store.local {
                    HStack {
                        Button("查看主机配置") {
                            NSWorkspace.shared.open(Probe.support.appendingPathComponent("profiles/\(local.host).json"))
                        }
                        Spacer()
                    }
                }
            }
        }
    }
}
