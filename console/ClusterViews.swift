import AppKit
import SwiftUI

struct NodesPageView: View {
    @ObservedObject var store: Store

    var body: some View {
        let configured = Set(store.configuredHosts)
        let count = configured.count
        let statuses = store.nodeStatuses
        let capacities = statuses.filter { configured.contains($0.id) }.compactMap(\.capacity)
        LazyVStack(alignment: .leading, spacing: 16) {
            ConsoleCard("节点配置", subtitle: store.consoleData?.scheduling.sourceLabel) {
                if count > 0 {
                    let prefix = store.consoleData?.scheduling.configured == true ? "已配置" : "默认显示"
                    Text("\(prefix) \(count) 台 · 多数门槛 \(count / 2 + 1) 台")
                        .font(.title3.weight(.semibold)).monospacedDigit()
                    if capacities.count == count {
                        KeyValueRow("节点并发容量合计", "\(capacities.reduce(0, +)) 路（含备用节点）")
                    } else {
                        KeyValueRow("容量信息", "\(count - capacities.count) 台未提供容量")
                    }
                } else {
                    Text("暂未读取到节点配置").foregroundColor(.secondary)
                }
                Text("多数门槛按完整成员名单计算，节点离线不会降低所需票数。")
                    .font(.caption).foregroundColor(.secondary)
            }
            MembershipEditor(store: store)
            PairedControls(store: store)

            ForEach(statuses) { status in
                let host = status.id
                let isLocal = host == store.localName
                ConsoleCard("目标主机 · \(host)\(isLocal ? "（本机）" : "（远端）")") {
                    if let role = status.role, let weight = status.weight {
                        let limit = status.maxCapacity.map { " · 上限 \($0) 路" } ?? ""
                        KeyValueRow("角色与容量", "\(role) · 权重 \(weight) · 并发 \(status.slots)\(limit)")
                    }
                    if let management = status.management {
                        KeyValueRow("上次管理查询", management)
                    }
                    if let node = status.sample {
                        HStack {
                            Image(systemName: (node.healthy && node.release == store.local?.release) ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .foregroundColor((node.healthy && node.release == store.local?.release) ? .green : .orange)
                            Text("\(node.arch) · v\(node.version)").fontWeight(.medium)
                            Spacer()
                            Text(node.release).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                        }
                        KeyValueRow("Desktop 助手 / 窗口", "\(node.desktop ? "就绪 (PID \(node.pid))" : "无响应") · \(node.window ?? "未检查")")
                        KeyValueRow("Terminal MCP", node.terminal ? "已连接 · \(node.latency) ms · \(node.calls) 进行中" : "未连接")
                        KeyValueRow("可用模型", node.models.isEmpty ? "未采样" : node.models.joined(separator: "  "))
                        KeyValueRow("活跃任务 / 采样时间", "\(node.tasks.count) 项 · \(node.time)")
                        if let localRelease = store.local?.release, node.release != localRelease {
                            Text("与本机版本不一致（本机 \(localRelease)）").font(.caption).foregroundColor(.orange)
                        }
                        ForEach(node.issues, id: \.self) { issue in
                            Text("• \(issue)").font(.caption).foregroundColor(.orange)
                        }
                    } else {
                        Text(status.failure ?? status.pending).foregroundColor(status.failure == nil ? .secondary : .orange)
                    }
                }
            }
        }
    }
}

private extension SchedulingInfo {
    var sourceLabel: String {
        switch source {
        case "legacy": return "旧版节点列表"
        case "local": return "仅本机"
        default: return source ?? (configured ? "pool.json" : "仅本机")
        }
    }
}

struct SchedulingPageView: View {
    @ObservedObject var store: Store

    private var sched: SchedulingInfo? { store.consoleData?.scheduling }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let s = sched {
                ConsoleCard("调度策略", subtitle: "池策略与租约取自 pool.json 和 pool-state.sqlite3") {
                    KeyValueRow("节点配置来源", s.sourceLabel)
                    KeyValueRow("默认执行节点", s.defaultNode)
                    KeyValueRow("优先本机 / 允许故障切换", "\(s.preferLocal ? "是" : "否") / \(s.allowFailover ? "是" : "否")")
                    KeyValueRow("完成后自动同步", s.syncOnComplete ? "是" : "否")
                    KeyValueRow("租约 TTL / 探针超时", "\(ConsoleFormat.seconds(s.leaseTtl)) / \(ConsoleFormat.seconds(s.probeTimeout))")
                    KeyValueRow("活跃绑定租约 / 粘性路由", "\(s.activeLeasesCount) 条 / \(s.stickyRoutesCount) 条")
                    IntakeControl(store: store)
                }

                ConsoleCard("节点权重与并发槽位目标") {
                    ForEach(s.nodes) { n in
                        let slots = n.targetSlots > 0 ? "\(n.targetSlots) 路" : "未配置"
                        KeyValueRow(
                            "\(n.id) · \(n.role)",
                            "权重 \(n.weight) · 并发 \(slots) · 账号组 \(n.accountGroup) · 默认 \(n.defaultModel)"
                        )
                    }
                }

                PairedControls(store: store)
            } else {
                EmptyOtterView(title: "暂无调度策略数据", subtitle: "点击右上角刷新以读取节点配置和本机池状态。")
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
                    Text(node.node).fontWeight(.medium).lineLimit(1).truncationMode(.middle).help(node.node)
                    Spacer()
                    Menu("权重 \(node.weight)") {
                        ForEach(1...20, id: \.self) { i in Button(String(i)) { set(node.node, .init(weight: i)) } }
                    }.fixedSize()
                    let plan = store.consoleData?.scheduling.nodes.first { $0.id == node.id }
                    let ceiling = node.max_capacity ?? plan?.maxCapacity ?? max(node.capacity, plan?.targetSlots ?? 0)
                    Menu("并发 \(node.capacity)") {
                        ForEach(1...max(1, ceiling), id: \.self) { i in Button(String(i)) { set(node.node, .init(capacity: i)) } }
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
                EmptyOtterView(title: "暂无账号组信息", subtitle: "请在本机节点配置中核对账号组映射。")
            }
        }
    }
}
