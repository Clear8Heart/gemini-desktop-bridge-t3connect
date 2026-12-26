import AppKit
import SwiftUI

struct APIServicePageView: View {
    @ObservedObject var store: Store
    @State private var selectedSnippet = "curl"
    @State private var confirmStop = false

    private var api: APIServiceInfo? { store.api }
    private var baseURL: String { store.apiLocalAddress }

    private var snippetText: String {
        switch selectedSnippet {
        case "Python":
            return """
            import os
            from openai import OpenAI

            client = OpenAI(
                base_url="\(baseURL)/v1",
                api_key=os.environ["GEMINI_BRIDGE_KEY"],
            )
            resp = client.chat.completions.create(
                model="gemini-neon",
                messages=[{"role": "user", "content": "检查当前项目测试状态"}],
            )
            print(resp.choices[0].message.content)
            """
        case "JavaScript":
            return """
            const res = await fetch("\(baseURL)/v1/chat/completions", {
              method: "POST",
              headers: {
                "Authorization": `Bearer ${process.env.GEMINI_BRIDGE_KEY}`,
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                model: "gemini-neon",
                messages: [{ role: "user", content: "检查当前项目测试状态" }],
              }),
            });
            console.log(await res.json());
            """
        default:
            return """
            curl -sS "\(baseURL)/v1/chat/completions" \\
              --config - -H "Content-Type: application/json" \\
              -d '{"model":"gemini-neon","messages":[{"role":"user","content":"检查当前项目测试状态"}]}' <<EOF
            header = "Authorization: Bearer ${GEMINI_BRIDGE_KEY}"
            EOF
            """
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            ConsoleCard("服务端点与模式约束") {
                KeyValueRow("本机回环地址", baseURL)
                KeyValueRow("本机监听状态", api?.note ?? (store.apiChecking ? "正在检查…" : "状态不可用"))
                IntakeControl(store: store)
                KeyValueRow("Tailscale 私网地址", (api?.tailscaleEnabled == true && !(api?.tailscaleAddress.isEmpty ?? true)) ? (api?.tailscaleAddress ?? "") : "未启用")
                KeyValueRow("执行模式", "仅支持 Task 模式 · 工具经 Gemini Desktop 原生 MCP 执行")
                HStack {
                    Button("测试连接") { store.checkAPI(test: true) }
                        .disabled(store.apiChecking || store.managing || store.apiProvisioning)
                    if api?.managementApiAvailable == true {
                        Button("停止本机 API…") { confirmStop = true }
                            .disabled(!store.canManage || store.apiChecking || store.nativeTurns.contains(where: \.active))
                            .confirmationDialog("停止本机 API？", isPresented: $confirmStop) {
                                Button("停止并关闭登录启动", role: .destructive) { store.setLocalAPI(enabled: false) }
                            } message: {
                                Text("本机 API 将停止接单。密钥和历史记录会保留，ACP 继续运行。")
                            }
                    } else if api?.listening != true {
                        Button(store.apiProvisioning ? "正在启用…" : "启用本机 API") { store.setLocalAPI(enabled: true) }
                            .buttonStyle(.borderedProminent)
                            .disabled(store.apiChecking || store.managing || store.apiProvisioning)
                    }
                    Button("复制本机地址") { store.copy(baseURL) }
                    Spacer()
                    Text("仅检查 /health 和本机管理连接，不调用模型").font(.caption).foregroundColor(.secondary)
                }
                if !store.apiFeedback.isEmpty { Text(store.apiFeedback).font(.callout) }
                if !store.apiError.isEmpty { Text(store.apiError).foregroundColor(.orange) }
            }

            ClientKeysView(store: store)

            ConsoleCard("协议适配验证状态") {
                ForEach(api?.protocols ?? []) { proto in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(proto.name).fontWeight(.medium)
                            Text("\(proto.endpoint) · \(proto.note)").font(.caption).foregroundColor(.secondary)
                        }
                        Spacer()
                        StatusPill(text: proto.status, tone: proto.status.contains("监听") ? .ok : .neutral)
                    }
                    Divider()
                }
            }

            ConsoleCard("客户端接入兼容性") {
                ForEach(api?.clients ?? []) { client in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(client.name).fontWeight(.medium)
                            Text(client.note).font(.caption).foregroundColor(.secondary)
                        }
                        Spacer()
                        StatusPill(text: client.status, tone: client.verified ? .ok : .neutral)
                    }
                }
            }

            ConsoleCard("调用示例", subtitle: "从环境变量 GEMINI_BRIDGE_KEY 读取 Task 密钥") {
                HStack {
                    Picker("语言", selection: $selectedSnippet) {
                        ForEach(["curl", "Python", "JavaScript"], id: \.self) { Text($0) }
                    }.pickerStyle(.segmented).frame(maxWidth: 260)
                    Spacer()
                    Button("复制示例") { store.copy(snippetText) }
                }
                Text(verbatim: snippetText)
                    .font(.system(.caption, design: .monospaced))
                    .textSelection(.enabled)
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.04)))
            }
        }
    }
}

struct IntakeControl: View {
    @ObservedObject var store: Store

    var body: some View {
        let paused = store.api?.draining == true
        let available = store.api?.managementApiAvailable == true
        HStack {
            Text("本机 API").foregroundColor(.secondary)
            Text(available ? (paused ? "已暂停接单" : "接单中") : "管理不可用")
            Spacer()
            Button(paused ? "恢复接单" : "暂停接单") {
                store.manage(ManagementRequest(action: "drain", enabled: !paused), success: "已提交本机接单设置")
            }
            .controlSize(.small).disabled(!store.canManage)
            .help("仅影响本机 0.3 API 新请求，已接收的任务继续运行")
        }.font(.callout)
    }
}

private struct ClientKeysView: View {
    @ObservedObject var store: Store
    @State private var name = ""
    @State private var pending: APIKeyMeta?
    @State private var rotating = false
    @State private var secret: String?
    @State private var issuance = UUID()
    @State private var copied = false

    private var enabled: Bool { store.canManage && store.api?.registryAvailable == true && secret == nil }

    var body: some View {
        ConsoleCard("客户端密钥", subtitle: "所有客户端共用 Task 能力策略") {
            if let token = secret {
                Text("密钥仅显示这一次。请保存后关闭，离开此页也会清除显示。")
                    .fontWeight(.medium)
                Text(verbatim: token).font(.system(.body, design: .monospaced)).privacySensitive()
                HStack {
                    Button(copied ? "再次复制" : "复制密钥") { copied = store.copySecret(token) }
                        .buttonStyle(.borderedProminent)
                    Button("关闭") { clearSecret() }
                    Text("复制后保留 60 秒，退出时提前清除。")
                        .font(.caption).foregroundColor(.secondary)
                }
            } else {
                HStack {
                    TextField("客户端名称，例如 Pi", text: $name).textFieldStyle(.roundedBorder)
                    Button("创建密钥") { issue(ManagementRequest(action: "create", name: name)) }
                        .buttonStyle(.borderedProminent)
                        .disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || name.unicodeScalars.count > 80)
                }.disabled(!enabled || pending != nil)
            }
            if let keys = store.api?.keys, !keys.isEmpty {
                ForEach(keys) { key in
                    Divider()
                    keyRow(key)
                }
            } else {
                Text(store.api?.registryAvailable == true ? "还没有客户端密钥。" : "连接本机 0.3 管理服务后可管理密钥。")
                    .foregroundColor(.secondary)
            }
        }
        .onDisappear { clearSecret() }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.willCloseNotification)) { note in
            if (note.object as? NSWindow)?.identifier?.rawValue == "GeminiBridgeMain" { clearSecret() }
        }
        .onChange(of: store.api?.keys.map { $0.id + $0.masked + $0.status }) { _ in pending = nil }
    }

    @ViewBuilder private func keyRow(_ key: APIKeyMeta) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 4) {
                Text(verbatim: key.label).fontWeight(.medium)
                Text("\(key.masked) · \(key.scope) · \(ConsoleFormat.timestamp(key.createdAt))")
                    .font(.caption).foregroundColor(.secondary)
            }
            Spacer()
            StatusPill(text: key.status, tone: key.revoked == false ? .ok : .neutral)
            if key.revoked == false {
                Button("轮换") { rotating = true; pending = key }.disabled(!enabled || pending != nil)
                Button("撤销", role: .destructive) { rotating = false; pending = key }.disabled(!enabled || pending != nil)
            }
        }
        if pending?.id == key.id {
            HStack {
                Text(rotating ? "轮换后旧密钥立即失效。" : "撤销后该客户端将无法使用此密钥，操作不可撤回。")
                    .foregroundColor(.orange)
                Spacer()
                Button("取消") { pending = nil }
                Button(rotating ? "确认轮换" : "确认撤销", role: .destructive) {
                    pending = nil
                    if rotating {
                        issue(ManagementRequest(action: "rotate", client: key.id))
                    } else {
                        store.manage(ManagementRequest(action: "revoke", client: key.id), success: "已撤销客户端密钥")
                    }
                }.disabled(!enabled)
            }
        }
    }

    private func issue(_ request: ManagementRequest) {
        let id = UUID()
        issuance = id
        store.manage(request, success: "新密钥已签发") { token in
            guard issuance == id else {
                store.message = "新密钥已签发，显示已关闭。如未保存请轮换。"
                return
            }
            secret = token
            name = ""
        }
    }

    private func clearSecret() {
        issuance = UUID()
        secret = nil
        copied = false
        pending = nil
    }
}

struct ModelsPageView: View {
    @ObservedObject var store: Store

    private var models: [ModelCatalogItem] { store.consoleData?.models ?? [] }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            ConsoleCard("Task 模型目录与兼容 ID") {
                if models.isEmpty {
                    EmptyOtterView(title: "暂无模型目录数据", subtitle: "本地 tasks.sqlite3 尚未缓存实时 Task 模型目录。")
                } else {
                    ForEach(models) { m in
                        VStack(alignment: .leading, spacing: 5) {
                            HStack {
                                Text(m.id).font(.headline).fontDesign(.monospaced)
                                Text(m.label).foregroundColor(.secondary)
                                Spacer()
                                StatusPill(text: m.available ? "可用" : "未采样 / 不可用", tone: m.available ? .ok : .neutral)
                            }
                            KeyValueRow("兼容 ID", m.compatIds.joined(separator: ", "))
                            KeyValueRow("推理强度", m.efforts.isEmpty ? "按实时目录确认" : m.efforts.joined(separator: " / "))
                            KeyValueRow("数据来源", m.updatedAt > 0 ? "\(m.source) · 更新于 \(ConsoleFormat.timestamp(m.updatedAt))" : m.source)
                        }
                        Divider()
                    }
                }
            }

            if let local = store.local, !local.models.isEmpty {
                ConsoleCard("本机实时探针可用模型 · \(local.host)") {
                    ForEach(local.models, id: \.self) { name in
                        Text(name).font(.callout)
                    }
                }
            }
        }
    }
}

struct RequestsPageView: View {
    @ObservedObject var store: Store
    @State private var filterStatus = "全部"
    @State private var searchText = ""

    private var records: [RequestRecord] {
        (store.consoleData?.requests ?? []).filter { r in
            if filterStatus != "全部" && ConsoleFormat.taskStatusLabel(r.status) != filterStatus { return false }
            if !searchText.isEmpty {
                let q = searchText.lowercased()
                let hay = "\(r.id) \(r.model) \(r.node) \(r.client) \(r.code)".lowercased()
                if !hay.contains(q) { return false }
            }
            return true
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                TextField("筛选请求 ID / 模型 / 节点 / 客户端…", text: $searchText)
                    .textFieldStyle(.roundedBorder)
                    .frame(maxWidth: 280)
                Picker("状态", selection: $filterStatus) {
                    ForEach(["全部", "已完成", "运行中", "等待输入", "失败", "超时", "已取消"], id: \.self) { Text($0) }
                }.frame(width: 140)
                Spacer()
                Text("仅显示元数据，不含提示词、回复与明文密钥").font(.caption).foregroundColor(.secondary)
            }

            if records.isEmpty {
                EmptyOtterView(title: "暂无请求记录", subtitle: "本机 tasks.sqlite3 尚无符合条件的请求元数据。")
            } else {
                ConsoleCard("最近请求元数据（\(records.count) 条）") {
                    ForEach(records.prefix(60)) { r in
                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(r.id).font(.system(.caption, design: .monospaced)).lineLimit(1)
                                Text("\(ConsoleFormat.timestamp(r.ts)) · \(r.client) · \(r.protocolName)")
                                    .font(.caption2)
                                    .foregroundColor(.secondary)
                            }
                            Spacer()
                            Text("\(r.model) @ \(r.node)").font(.caption).foregroundColor(.secondary)
                            Text(ConsoleFormat.seconds(r.durationSec)).font(.caption).monospacedDigit().frame(width: 56, alignment: .trailing)
                            StatusPill(
                                text: ConsoleFormat.taskStatusLabel(r.status),
                                tone: r.status == "completed" ? .ok : (r.code.isEmpty ? .neutral : .warn)
                            )
                        }
                        Divider()
                    }
                }
            }
        }
    }
}

struct UsagePageView: View {
    @ObservedObject var store: Store

    private var usage: UsageReport? { store.consoleData?.usage }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 10) {
                Picker("统计范围", selection: $store.usageRange) {
                    Text("今天").tag("today")
                    Text("近 7 天").tag("7d")
                    Text("近 30 天").tag("30d")
                    Text("自定义").tag("custom")
                }
                .pickerStyle(.segmented)
                .frame(maxWidth: 320)
                .onChange(of: store.usageRange) { _ in
                    store.refreshConsoleDataOnly()
                }
                Spacer()
                Button {
                    store.exportUsageCSV()
                } label: {
                    Label("导出 CSV", systemImage: "square.and.arrow.up")
                }
                .buttonStyle(.borderedProminent)
            }

            if store.usageRange == "custom" {
                HStack(spacing: 12) {
                    DatePicker("开始", selection: $store.customUsageStart, displayedComponents: [.date])
                    DatePicker("结束", selection: $store.customUsageEnd, displayedComponents: [.date])
                    Button("应用范围") { store.refreshConsoleDataOnly() }
                }
            }

            if let u = usage {
                ConsoleCard("总体概览 · \(u.rangeLabel)") {
                    KeyValueRow("请求总数", "\(u.totals.requests)（成功 \(u.totals.succeeded) · 失败 \(u.totals.failed) · 取消 \(u.totals.canceled)）")
                    KeyValueRow("当前活跃", "运行中 \(u.totals.running) · 待回答 \(u.totals.waiting)")
                    KeyValueRow("平均排队 / 首段 / 总耗时", "\(ConsoleFormat.seconds(u.totals.avgQueueSec)) / \(ConsoleFormat.seconds(u.totals.avgTtftSec)) / \(ConsoleFormat.seconds(u.totals.avgDurationSec))")
                    KeyValueRow(
                        u.totals.tokensEstimated ? "Token 统计（估算）" : "Token 统计",
                        "输入 \(u.totals.inputTokens) · 输出 \(u.totals.outputTokens) · 累计 \(u.totals.totalTokens)\(u.totals.tokensEstimated ? "（按文本长度估算）" : "")"
                    )
                }

                ConsoleCard("按模型分布") {
                    bucketList(u.byModel)
                }

                HStack(alignment: .top, spacing: 14) {
                    ConsoleCard("按节点分布") { bucketList(u.byNode) }
                    ConsoleCard("按客户端分布") { bucketList(u.byClient) }
                }

                ConsoleCard("SuperAgent 子任务统计") {
                    KeyValueRow("编排次数 / 子任务总数", "\(u.superagentSummary.runs) 次 / \(u.superagentSummary.subtasks) 项")
                    KeyValueRow("成功 / 失败 / 成功率", "\(u.superagentSummary.succeeded) / \(u.superagentSummary.failed) / \(String(format: "%.1f%%", u.superagentSummary.successRate))")
                    KeyValueRow("子任务累计耗时", ConsoleFormat.seconds(u.superagentSummary.totalDurationSec))
                }

                if let accounts = store.consoleData?.accounts {
                    ConsoleCard("账号组五小时及每周额度") {
                        ForEach(accounts.groups) { g in
                            KeyValueRow("\(g.groupId) (\(g.nodes.joined(separator: ", ")))", g.hasOfficialData ? "5h: \(g.quota5h) · 周: \(g.quotaWeekly)" : "暂无官方配额数据")
                        }
                        Text(accounts.note).font(.caption).foregroundColor(.secondary)
                    }
                }
            } else {
                EmptyOtterView(title: "暂无用量统计", subtitle: "点击右上角刷新以从本地只读数据库聚合用量数据。")
            }
        }
    }

    @ViewBuilder
    private func bucketList(_ buckets: [UsageBucket]) -> some View {
        if buckets.isEmpty {
            Text("当前时间范围内无记录").foregroundColor(.secondary)
        } else {
            ForEach(buckets) { b in
                KeyValueRow(
                    b.key,
                    "\(b.requests) 次（成 \(b.succeeded) / 败 \(b.failed)）· 均耗 \(ConsoleFormat.seconds(b.avgDurationSec))"
                )
            }
        }
    }
}
