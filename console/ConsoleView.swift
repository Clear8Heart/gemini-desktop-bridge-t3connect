import AppKit
import SwiftUI

enum Page: String, CaseIterable, Identifiable {
    case overview="总览", nodes="节点", tasks="任务", desktop="桌面助手", terminal="终端 MCP", diagnostics="诊断", settings="设置"
    var id: String {rawValue}
    var icon: String {
        switch self {
        case .overview: return "square.grid.2x2"
        case .nodes: return "network"
        case .tasks: return "checklist"
        case .desktop: return "macwindow"
        case .terminal: return "terminal"
        case .diagnostics: return "waveform.path.ecg"
        case .settings: return "gearshape"
        }
    }
}

struct ConsoleView: View {
    @ObservedObject var store: Store
    @AppStorage("bridge_console_appearance") var appearance = "system"
    @State private var restart = ""
    @State private var showing = false
    @State private var filter = "全部"
    @State private var showLog = false
    private var local: Node? {store.local}
    private var tasks: [BridgeTask] { store.nodes.flatMap { $0.tasks } }
    private var three: [String] { store.peers ? ["deemac","lamac","win-mac"] : [local?.host ?? "本机"] }
    private var ready: String {store.healthy ? "运行正常" : "需要检查"}
    private func indicator(_ ok: Bool) -> some View {
        Image(systemName:ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
            .foregroundColor(ok ? .green : .orange).accessibilityLabel(ok ? "正常" : "需要检查")
    }
    private func group<Content:View>(_ title:String,@ViewBuilder _ content:()->Content) -> some View {
        VStack(alignment:.leading,spacing:9) {
            Text(title).font(.headline)
            VStack(alignment:.leading,spacing:12) {content()}
                .frame(maxWidth:.infinity,alignment:.leading).padding(15)
                .background(RoundedRectangle(cornerRadius:12).fill(Color.primary.opacity(0.035)))
                .overlay(RoundedRectangle(cornerRadius:12).stroke(Color.primary.opacity(0.09)))
        }
    }
    private func pair(_ title:String,_ value:String) -> some View {
        HStack(alignment:.firstTextBaseline,spacing:18) {
            Text(title).foregroundColor(.secondary).fixedSize(); Spacer(minLength:0)
            Text(verbatim:value).monospacedDigit().multilineTextAlignment(.trailing).textSelection(.enabled)
        }
    }
    private func jump(_ title:String, _ info:String, _ target:Page, _ ok:Bool) -> some View {
        Button { store.page=target } label: {
            HStack(spacing:10) {
                indicator(ok); Text(title).fontWeight(.medium); Spacer()
                Text(verbatim:info).monospacedDigit().foregroundColor(.secondary)
                Image(systemName:"chevron.right").font(.caption).foregroundColor(.secondary)
            }.contentShape(Rectangle())
        }.buttonStyle(.plain)
    }
    private func tabButton(_ tab:Page) -> some View {
        let selected = tab == store.page
        return Button {store.page=tab} label:{
            HStack(spacing:10) {
                Image(systemName:tab.icon).frame(width:18)
                Text(tab.rawValue).fontWeight(selected ? .semibold : .regular)
                Spacer()
                if tab == .tasks && !tasks.isEmpty {Text(String(tasks.count)).monospacedDigit().foregroundColor(.secondary)}
            }.padding(.horizontal,10).frame(height:34).contentShape(Rectangle())
                .background(RoundedRectangle(cornerRadius:8).fill(Color.primary.opacity(selected ? 0.09 : 0)))
        }.buttonStyle(.plain).accessibilityAddTraits(selected ? .isSelected : [])
    }
    private var sidebar: some View {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "dev"
        let detail = "v\(version) · \(local?.arch ?? "…")"
        let host = local?.host ?? "本机"
        return VStack(alignment:.leading,spacing:6) {
                HStack(spacing: 7) {
                    Image(nsImage: NSImage(named: "Otter") ?? NSApp.applicationIconImage)
                        .resizable().scaledToFit().frame(width: 29, height: 29)
                        .accessibilityHidden(true)
                    Text("Gemini Bridge").font(.system(size: 15, weight: .semibold))
                }.padding(.leading, 4).padding(.bottom, 14).help("小水獭 · Gemini Bridge")
                ForEach(Page.allCases) { tab in
                    if tab == .desktop || tab == .diagnostics {Divider().padding(.vertical,6)}
                    tabButton(tab)
                }
                Spacer()
                Text(verbatim:host).fontWeight(.medium)
                Text(verbatim:detail).font(.caption).foregroundColor(.secondary)
            }.padding(14).frame(width:190).background(Color.primary.opacity(0.035))
    }
    @ViewBuilder private var selectedPage: some View {
        if let n = local {
            switch store.page {
            case .overview: overview(n)
            case .nodes: nodeList(n)
            case .tasks: taskList(n)
            case .desktop: desktop(n)
            case .terminal: terminal(n)
            case .diagnostics: diagnostics(n)
            case .settings: settings(n)
            }
        } else if store.busy { Text("正在检查桌面助手与终端连接…").foregroundColor(.secondary) }
        else { Text("无法读取本机运行状态，请检查安装或重试。") }
    }
    var body: some View {
        HStack(spacing:0) {
            sidebar
            Divider()
            VStack(spacing:0) {
                HStack {
                    Text(store.page.rawValue).font(.title2).bold(); Spacer()
                    if store.busy { ProgressView().controlSize(.small) }
                    Button("本机体检") {store.page = .diagnostics; store.refresh("doctor")}.disabled(store.busy)
                    Button { store.refresh(); if showLog {store.loadLog()} } label:{Label("刷新",systemImage:"arrow.clockwise")}.keyboardShortcut("r").disabled(store.busy)
                }.padding(20)
                Divider()
                ScrollView {
                    VStack(alignment:.leading,spacing:19) {
                        if !store.error.isEmpty { Label(store.error,systemImage:"exclamationmark.triangle").foregroundColor(.orange).textSelection(.enabled) }
                        selectedPage
                    }.padding(22).frame(maxWidth:.infinity,alignment:.leading)
                }.id(store.page)
                Divider()
                HStack { Text(store.message); Spacer(); Text(local.map {"最近采样  \($0.time)"} ?? "等待采样").monospacedDigit() }
                    .font(.caption).foregroundColor(.secondary).padding(.horizontal,18).frame(height:32)
            }
        }.frame(minWidth:800,idealWidth:880,minHeight:560,idealHeight:630)
        .background(Color(nsColor:.windowBackgroundColor))
        .preferredColorScheme(appearance == "dark" ? .dark : appearance == "light" ? .light : nil)
        .alert("重启" + (restart == "desktop" ? "桌面助手" : "终端 MCP") + "？",isPresented:$showing) {
            Button("取消",role:.cancel) {}
            Button("重启",role:.destructive) {store.refresh(restart)}
        } message: {Text("仅操作本机。检测到正在处理的请求时将取消重启。")}
    }
    @ViewBuilder private func overview(_ n: Node) -> some View {
        HStack(spacing:14) {
            indicator(store.healthy).font(.system(size:27))
            VStack(alignment:.leading,spacing:4) {
                Text(ready).font(.system(size:20,weight:.semibold))
                Text("\(store.nodes.count) / \(three.count) 台已连接  ·  \(tasks.count) 项任务").foregroundColor(.secondary)
            }; Spacer()
            Button("查看节点") {store.page = .nodes}
        }
        ForEach(three,id:\.self) { host in
            if let issue = store.failures[host] { jump(host,issue,.nodes,false) }
            if let node=store.nodes.first(where:{$0.host==host}) {
                if node.release != n.release { jump(host,"版本不一致",.nodes,false) }
                ForEach(node.issues,id:\.self) { issue in jump(host,issue,issue.contains("任务") ? .tasks : .nodes,false) }
            }
        }
        group("本机服务 · " + n.host) {
            jump("桌面助手",n.desktop ? "PID \(n.pid)" : "未响应",.desktop,n.desktop); Divider()
            jump("终端 MCP",n.terminal ? ":\(n.port)  ·  \(n.latency) ms" : "未就绪",.terminal,n.terminal); Divider()
            jump("守护任务",n.issues.contains("守护任务未加载") ? "未加载" : "已加载",.diagnostics,!n.issues.contains("守护任务未加载"))
        }
        group("最近活动") {
            if n.events.isEmpty {Text("暂无任务事件").foregroundColor(.secondary)}
            ForEach(Array(n.events.prefix(3).enumerated()),id:\.offset) { _, e in pair(e.label, String(e.id.suffix(10)) + "  ·  " + age(e.age)) }
        }
    }
    private func age(_ value:Int) -> String { value>=86400 ? "\(value/86400) 天前" : value>=3600 ? "\(value/3600) 小时前" : value>=60 ? "\(value/60) 分钟前" : "\(value) 秒前" }
    @ViewBuilder private func nodeList(_ n:Node) -> some View {
        ForEach(three,id:\.self) { host in
            group(host + (host == n.host ? " · 本机" : "")) {
                if let a = store.nodes.first(where:{$0.host==host}) {
                    HStack {indicator(a.healthy && a.release==n.release);Text(a.arch + " · v" + a.version); Spacer();Text(a.release).font(.system(.caption,design:.monospaced)).textSelection(.enabled)}
                    pair("桌面助手 / 终端",(a.desktop ? "就绪" : "无响应") + " / " + (a.terminal ? "\(a.latency) ms" : "未连接"))
                    if let route = store.nodes.flatMap({ $0.routing ?? [] }).first(where:{$0.host == host}) {
                        pair("调度",(route.standby ? "备用节点" : "常规节点") + " · 权重 \(route.weight)")
                    }
                    pair("可用模型",a.models.joined(separator:"　")); pair("任务 / 采样时间","\(a.tasks.count) · \(a.time)")
                    if a.release != n.release {Text("与本机版本不同").foregroundColor(.orange)}
                    ForEach(a.issues,id:\.self) { Text($0).foregroundColor(.orange) }
                } else {Text(store.failures[host] ?? "等待采样").foregroundColor(.secondary)}
            }
        }
    }
    @ViewBuilder private func taskList(_ n:Node) -> some View {
        Picker("筛选",selection:$filter) {ForEach(["全部","运行中","等待输入","失联","待同步"],id:\.self){ Text($0) }}.pickerStyle(.segmented).labelsHidden()
        if !tasks.contains(where:{filter=="全部" || $0.label==filter}) { Text("当前没有符合条件的任务").foregroundColor(.secondary) }
        ForEach(store.nodes) { node in
            ForEach(node.tasks.filter{filter=="全部" || $0.label==filter}) { task in
                group(node.host + " · " + task.label) {
                    pair("任务",task.id); pair("阶段",task.phase + " · " + age(task.age))
                    Button("复制同步命令"){store.copy("/sync " + task.id)}
                }
            }
        }
    }
    private func restartButton(_ service:String) -> some View {
        Button("重启本机服务…") {restart=service;showing=true}.disabled(store.busy || local?.busy==true || (local?.calls ?? 0)>0)
    }
    @ViewBuilder private func desktop(_ n:Node) -> some View {
        group("Gemini Desktop") {
            pair("进程",n.desktop ? "PID \(n.pid)" : "无响应");pair("辅助功能",n.ax);pair("守护进程",n.daemon)
            pair("Gemini 窗口",n.window ?? "未检查")
            pair("Gemini 内存",n.threshold>0 ? "\(n.rss) / \(n.threshold) MB" : "\(n.rss) MB")
            if n.threshold>0 { ProgressView(value:min(1,Double(n.rss)/Double(n.threshold))) }
        }
        group("模型目录") {ForEach(n.models,id:\.self){ Text($0) }}
        HStack {Button("打开运行目录"){NSWorkspace.shared.open(Probe.support)};Spacer();restartButton("desktop")}
    }
    @ViewBuilder private func terminal(_ n:Node) -> some View {
        group("Desktop Commander") {
            pair("连接",n.terminal ? "已连接 · \(n.latency) ms" : "未连接"); pair("MCP 地址",n.endpoint);pair("凭据文件",n.token)
            pair("请求中 / 重连次数","\(n.calls) / \(n.reconnects)"); pair("进程","PID \(n.worker)")
            HStack { Button("复制地址"){store.copy(n.endpoint)};Button("打开配置"){store.editConfig()};Spacer(); restartButton("terminal") }
        }
        group("终端日志") {
            HStack { Button(showLog ? "收起" : "查看最近 60 行"){showLog.toggle(); if showLog{store.loadLog()}};Button("在访达中显示"){NSWorkspace.shared.activateFileViewerSelecting([store.logURL])} }
            if showLog {Text(verbatim:store.log).font(.system(.caption,design:.monospaced)).textSelection(.enabled)}
        }
    }
    @ViewBuilder private func diagnostics(_ n:Node) -> some View {
        group("本机诊断") {
            Text(verbatim:n.report).textSelection(.enabled).font(.system(.body,design:.monospaced))
            Button("复制报告"){store.copy(n.report)}
        }
        if !store.reports.isEmpty {group("最近检查") { ForEach(Array(store.reports.enumerated()),id:\.offset) { _, report in Text(verbatim:report).textSelection(.enabled);Divider() } }}
        group("守护进程与事件") {
            Button("显示守护日志"){NSWorkspace.shared.activateFileViewerSelecting([FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/gemini-desktop-bridge.watchdog.log")])}
            ForEach(Array(n.events.enumerated()),id:\.offset){ _, e in pair(e.label,String(e.id.suffix(10)) + " · " + e.phase + " · " + age(e.age)) }
        }
    }
    @ViewBuilder private func settings(_ n:Node) -> some View {
        group("偏好设置") {
            Picker("外观",selection:$appearance) { Text("跟随系统").tag("system"); Text("浅色").tag("light"); Text("深色").tag("dark") }.pickerStyle(.segmented)
            Picker("刷新间隔",selection:$store.interval) {ForEach([10,20,60,120],id:\.self) { seconds in Text("\(seconds) 秒").tag(seconds) }}.frame(maxWidth:230)
            Toggle("登录时启动菜单栏",isOn:Binding(get:{store.login},set:{_ in store.toggleLogin()}))
            Toggle("通过已有 SSH 配置读取另外两台 Mac 的状态",isOn:$store.peers).disabled(store.busy)
            Text("退出菜单栏不会停止后台服务。节点检查只传输状态和任务标识。 ").font(.callout).foregroundColor(.secondary)
        }
        group("版本与配置") {
            pair("发布标识",n.release);pair("本机",n.host + " · " + n.arch)
            Button("查看主机配置"){NSWorkspace.shared.open(Probe.support.appendingPathComponent("profiles/\(n.host).json"))}
        }
    }
}
