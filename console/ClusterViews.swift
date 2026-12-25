import AppKit
import SwiftUI

struct NodesPageView: View {
    @ObservedObject var store: Store

    private var hosts: [String] {
        store.peers ? ["deemac", "lamac", "win-mac"] : [store.local?.host ?? "本机"]
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            PairedControls(store: store)

            ForEach(hosts, id: \.self) { host in
                let isLocal = (host == store.local?.host)
                ConsoleCard("目标主机 · \(host)\(isLocal ? "（本机）" : "（远端）")") {
                    if let node = store.nodes.first(where: { $0.host == host }) {
                        HStack {
                            Image(systemName: (node.healthy && node.release == store.local?.release) ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .foregroundColor((node.healthy && node.release == store.local?.release) ? .green : .orange)
                            Text("\(node.arch) · v\(node.version)").fontWeight(.medium)
                            Spacer()
                            Text(node.release).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                        }
                        KeyValueRow("Desktop 助手 / 窗口", "\(node.desktop ? "就绪 (PID \(node.pid))" : "无响应") · \(node.window ?? "未检查")")
                        KeyValueRow("Terminal MCP", node.terminal ? "已连接 · \(node.latency) ms · \(node.calls) 进行中" : "未连接")
                        if let route = store.nodes.flatMap({ $0.routing ?? [] }).first(where: { $0.host == host }) {
                            KeyValueRow("角色与权重", "\(route.standby ? "备用节点（目标 3 路）" : "常规节点（目标 5 路）") · 权重 \(route.weight)")
                        }
                        KeyValueRow("可用模型", node.models.isEmpty ? "未采样" : node.models.joined(separator: "  "))
                        KeyValueRow("活跃任务 / 采样时间", "\(node.tasks.count) 项 · \(node.time)")
                        if let localRelease = store.local?.release, node.release != localRelease {
                            Text("与本机版本不一致（本机 \(localRelease)）").font(.caption).foregroundColor(.orange)
                        }
                        ForEach(node.issues, id: \.self) { issue in
                            Text("• \(issue)").font(.caption).foregroundColor(.orange)
                        }
                    } else {
                        Text(store.failures[host] ?? "等待采样或未连接").foregroundColor(.secondary)
                    }
                }
            }
        }
    }
}

struct SchedulingPageView: View {
    @ObservedObject var store: Store

    private var sched: SchedulingInfo? { store.consoleData?.scheduling }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let s = sched {
                ConsoleCard("全局调度策略（只读，来源 pool.json / pool-state.sqlite3）") {
                    KeyValueRow("池配置状态", s.configured ? "已加载 pool.json" : "未配置 pool.json（按单机默认展示）")
                    KeyValueRow("默认执行节点", s.defaultNode)
                    KeyValueRow("优先本机 / 允许故障切换", "\(s.preferLocal ? "是" : "否") / \(s.allowFailover ? "是" : "否")")
                    KeyValueRow("完成后自动同步", s.syncOnComplete ? "是" : "否")
                    KeyValueRow("租约 TTL / 探针超时", "\(ConsoleFormat.seconds(s.leaseTtl)) / \(ConsoleFormat.seconds(s.probeTimeout))")
                    KeyValueRow("活跃绑定租约 / 粘性路由", "\(s.activeLeasesCount) 条 / \(s.stickyRoutesCount) 条")
                    IntakeControl(store: store)
                }

                ConsoleCard("节点权重与并发槽位目标") {
                    ForEach(s.nodes) { n in
                        KeyValueRow(
                            "\(n.id) · \(n.role)",
                            "权重 \(n.weight) · 目标 \(n.targetSlots) 路 · 账号组 \(n.accountGroup) · 默认 \(n.defaultModel)"
                        )
                    }
                }

                PairedControls(store: store)
            } else {
                EmptyOtterView(title: "暂无调度策略数据", subtitle: "点击右上角刷新以读取本机 pool.json 与 pool-state.sqlite3。")
            }
        }
    }
}

private struct PairedControls: View {
    @ObservedObject var store: Store
    @State private var quotaTarget: String?

    private func set(_ name: String, _ settings: ManagementRequest.Settings) {
        store.manage(ManagementRequest(node: name, settings: settings, action: "intake"), success: "已更新 \(name) 的接单设置")
    }

    private func percent(_ value: Double?) -> String {
        value.map { String(format: "%.0f%%", $0) } ?? "未知"
    }

    var body: some View {
        ConsoleCard("API 节点管理", subtitle: "仅列出已授权本机管理的节点。调整容量不会停止进行中的任务。") {
            HStack {
                Button("读取已配对节点") { store.manage(ManagementRequest(action: "cluster"), success: "已刷新管理状态") }
                if !store.canManage { Text(store.managing ? "正在核对…" : "本机管理服务未连接").foregroundColor(.secondary) }
            }
            ForEach(store.managedNodes) { node in
                Divider()
                HStack {
                    Text(node.node).fontWeight(.medium)
                    Spacer()
                    Menu("权重 \(node.weight)") {
                        ForEach(1...20, id: \.self) { i in Button(String(i)) { set(node.node, .init(weight: i)) } }
                    }.fixedSize()
                    Menu("并发 \(node.capacity)") {
                        ForEach(1...(node.node == "win-mac" ? 2 : 3), id: \.self) { i in Button(String(i)) { set(node.node, .init(capacity: i)) } }
                    }.fixedSize()
                    Button(node.draining ? "恢复接单" : "暂停接单") { set(node.node, .init(draining: !node.draining)) }
                }
                HStack {
                    if let q = node.quota {
                        Text("5 小时 \(percent(q.five_hour_remaining_pct)) · 每周 \(percent(q.weekly_remaining_pct)) · \(ConsoleFormat.timestamp(Int(q.observed_at)))")
                    } else { Text("配额尚未采样") }
                    Spacer()
                    Button("读取配额…") { quotaTarget = node.node }
                }.font(.caption).foregroundColor(.secondary)
            }
        }
        .disabled(!store.canManage)
        .alert("读取原生配额？", isPresented: Binding(get: { quotaTarget != nil }, set: { if !$0 { quotaTarget = nil } }), presenting: quotaTarget) { name in
            Button("读取") { store.manage(ManagementRequest(node: name, action: "quota"), success: "已读取 \(name) 的配额") }
            Button("取消", role: .cancel) {}
        } message: { name in Text("会在 \(name) 上打开 Gemini 设置窗口。请确认桌面空闲。") }
    }
}

struct AccountsPageView: View {
    @ObservedObject var store: Store

    private var accounts: AccountsInfo? { store.consoleData?.accounts }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            PairedControls(store: store)
            if let acc = accounts, !acc.groups.isEmpty {
                ForEach(acc.groups) { group in
                    ConsoleCard("账号组 · \(group.groupId)", subtitle: "已按账号组去重") {
                        KeyValueRow("关联节点", group.nodes.joined(separator: ", "))
                        KeyValueRow("五小时配额", group.quota5h)
                        KeyValueRow("五小时恢复时间", group.reset5h)
                        KeyValueRow("每周配额", group.quotaWeekly)
                        KeyValueRow("每周恢复时间", group.resetWeekly)
                        KeyValueRow("采样时间", group.sampledAt > 0 ? ConsoleFormat.timestamp(group.sampledAt) : "未采样")
                    }
                }
                UnavailableNotice(title: "配额数据说明", detail: acc.note)
            } else {
                EmptyOtterView(title: "暂无账号组信息", subtitle: "本地尚未配置 pool.json 账号组映射；在无官方配额数据源时不虚构额度。")
            }
        }
    }
}
