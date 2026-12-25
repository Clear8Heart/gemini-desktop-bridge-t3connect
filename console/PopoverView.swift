import AppKit
import SwiftUI

struct PopoverView: View {
    @ObservedObject var store: Store
    let onOpenPage: (Page) -> Void
    let onClosePopover: () -> Void
    let onQuitMenuBar: () -> Void

    private var sampledText: String {
        if let local = store.local { return local.time }
        if let ts = store.consoleData?.generatedAt, ts > 0 { return ConsoleFormat.timestamp(ts) }
        return "等待采样"
    }

    private func slotLimit(for host: String) -> Int {
        if let sNode = store.consoleData?.scheduling.nodes.first(where: { $0.id == host }) {
            return sNode.targetSlots
        }
        let route = store.nodes.flatMap { $0.routing ?? [] }.first(where: { $0.host == host })
        return (route?.standby == true) ? 3 : 5
    }

    private func roleLabel(for host: String) -> String {
        if let sNode = store.consoleData?.scheduling.nodes.first(where: { $0.id == host }) {
            return sNode.role
        }
        let route = store.nodes.flatMap { $0.routing ?? [] }.first(where: { $0.host == host })
        return (route?.standby == true) ? "备用节点" : "常规节点"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Image(nsImage: NSImage(named: "Otter") ?? NSApp.applicationIconImage)
                    .resizable()
                    .scaledToFit()
                    .frame(width: 28, height: 28)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Gemini Bridge").font(.headline)
                    Text("采样 \(sampledText)").font(.caption2).foregroundColor(.secondary).monospacedDigit()
                }
                Spacer()
                StatusPill(
                    text: store.hasCriticalAlert ? (store.waitingCount > 0 ? "有待回答" : "需检查") : (store.nodes.isEmpty ? "检查中" : "运行正常"),
                    tone: store.hasCriticalAlert ? .warn : (store.nodes.isEmpty ? .neutral : .ok)
                )
                Button {
                    store.refresh()
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .disabled(store.busy)
                .help("刷新状态")
            }

            HStack(spacing: 8) {
                metricBox("运行中", store.runningCount, highlight: store.runningCount > 0 ? .accentColor : .primary)
                metricBox("排队中", store.queuedCount, highlight: .primary)
                metricBox("待回答", store.waitingCount, highlight: store.waitingCount > 0 ? .orange : .primary)
            }

            Divider()

            VStack(alignment: .leading, spacing: 6) {
                Text("节点生成槽位").font(.caption).foregroundColor(.secondary)
                if store.nodes.isEmpty && store.failures.isEmpty {
                    Text(store.error.isEmpty ? "正在读取节点快照…" : store.error)
                        .font(.caption)
                        .foregroundColor(.secondary)
                } else {
                    ForEach(store.nodes) { node in
                        let used = node.tasks.filter { $0.state == "running" || $0.state == "submission_unknown" }.count
                        let cap = slotLimit(for: node.host)
                        HStack(spacing: 8) {
                            Circle()
                                .fill(node.healthy ? Color.green : Color.orange)
                                .frame(width: 7, height: 7)
                            Text(node.host).font(.callout).fontWeight(.medium)
                            Text(roleLabel(for: node.host)).font(.caption2).foregroundColor(.secondary)
                            Spacer()
                            Text("\(used) / \(cap) 槽位")
                                .font(.caption)
                                .monospacedDigit()
                                .foregroundColor(.secondary)
                        }
                    }
                    ForEach(store.failures.keys.sorted(), id: \.self) { host in
                        HStack(spacing: 8) {
                            Circle().fill(Color.orange).frame(width: 7, height: 7)
                            Text(host).font(.callout)
                            Spacer()
                            Text(store.failures[host] ?? "未连接").font(.caption).foregroundColor(.orange)
                        }
                    }
                }
            }

            if let groups = store.consoleData?.accounts.groups, !groups.isEmpty {
                Divider()
                VStack(alignment: .leading, spacing: 5) {
                    Text("账号组配额（已去重）").font(.caption).foregroundColor(.secondary)
                    ForEach(groups) { g in
                        HStack {
                            Text(g.groupId).font(.caption).fontWeight(.medium)
                            Text("(\(g.nodes.joined(separator: ", ")))").font(.caption2).foregroundColor(.secondary)
                            Spacer()
                            Text(g.hasOfficialData ? "\(g.quota5h) / \(g.quotaWeekly)" : "无官方数据源")
                                .font(.caption2)
                                .foregroundColor(.secondary)
                        }
                    }
                }
            }

            Divider()

            HStack(spacing: 8) {
                Button("打开控制台") {
                    onClosePopover()
                    onOpenPage(.overview)
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)

                Button("复制 API 地址") {
                    store.copy(store.apiLocalAddress)
                }
                .controlSize(.small)

                Button("任务中心") {
                    onClosePopover()
                    onOpenPage(.tasks)
                }
                .controlSize(.small)
            }

            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text("暂停接单").font(.caption).foregroundColor(.secondary)
                    Spacer()
                    Text("未配置控制接口").font(.caption2).foregroundColor(.secondary)
                }
                HStack {
                    Text("停止后台服务").font(.caption).foregroundColor(.secondary)
                    Spacer()
                    Text("请通过 LaunchAgent / 诊断页核对").font(.caption2).foregroundColor(.secondary)
                }
            }
            .padding(8)
            .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.03)))

            HStack {
                Button("退出菜单栏（保留后台服务）") {
                    onQuitMenuBar()
                }
                .buttonStyle(.borderless)
                .font(.caption)
                .foregroundColor(.secondary)
                Spacer()
                if !store.message.isEmpty {
                    Text(store.message).font(.caption2).foregroundColor(.secondary).lineLimit(1)
                }
            }
        }
        .padding(14)
        .frame(width: 360)
    }

    private func metricBox(_ title: String, _ count: Int, highlight: Color) -> some View {
        VStack(spacing: 2) {
            Text(String(count))
                .font(.title3)
                .fontWeight(.semibold)
                .monospacedDigit()
                .foregroundColor(highlight)
            Text(title).font(.caption2).foregroundColor(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.04)))
    }
}
