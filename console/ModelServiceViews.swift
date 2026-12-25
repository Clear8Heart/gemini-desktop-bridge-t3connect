import AppKit
import SwiftUI

struct APIServicePageView: View {
    @ObservedObject var store: Store
    @State private var selectedSnippet = "curl"

    private var api: APIServiceInfo? { store.consoleData?.apiService }
    private var baseURL: String { store.apiLocalAddress }

    private var snippetText: String {
        switch selectedSnippet {
        case "Python":
            return """
            from openai import OpenAI

            client = OpenAI(
                base_url="\(baseURL)/v1",
                api_key="<YOUR_TASK_KEY>",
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
                "Authorization": "Bearer <YOUR_TASK_KEY>",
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
              -H "Authorization: Bearer <YOUR_TASK_KEY>" \\
              -H "Content-Type: application/json" \\
              -d '{"model":"gemini-neon","messages":[{"role":"user","content":"检查当前项目测试状态"}]}'
            """
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            ConsoleCard("服务端点与模式约束") {
                KeyValueRow("本机回环地址", baseURL)
                KeyValueRow("本机监听状态", (api?.listening == true) ? "运行中（/health 正常）" : "未启动 / 未监听")
                KeyValueRow("Tailscale 私网地址", (api?.tailscaleEnabled == true && !(api?.tailscaleAddress.isEmpty ?? true)) ? (api?.tailscaleAddress ?? "") : "未启用")
                KeyValueRow("执行模式", "仅支持 Task 模式 · 工具经 Gemini Desktop 原生 MCP 执行")
                HStack {
                    Button("复制本机地址") { store.copy(baseURL) }
                    Spacer()
                }
            }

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

            ConsoleCard("客户端密钥（脱敏只读）") {
                if let keys = api?.keys, !keys.isEmpty {
                    ForEach(keys) { key in
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(key.label).fontWeight(.medium)
                                Text("\(key.masked) · \(key.scope)").font(.system(.caption, design: .monospaced)).foregroundColor(.secondary)
                            }
                            Spacer()
                            StatusPill(text: key.status, tone: .neutral)
                        }
                    }
                } else {
                    Text("尚未在本机支持目录检测到 api-key.json。").foregroundColor(.secondary)
                }
                UnavailableNotice(
                    title: "密钥创建、撤销、轮换与连接测试",
                    detail: api?.note ?? "等待 0.3 受认证管理接口接入，当前仅以脱敏方式展示本地密钥文件状态。"
                )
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

            ConsoleCard("调用示例（替换 <YOUR_TASK_KEY> 后使用）") {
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
