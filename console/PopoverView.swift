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

    private func nodeList(_ statuses: [NodeStatus]) -> some View {
        LazyVStack(alignment: .leading, spacing: 6) {
            Text("节点生成槽位").font(.caption).foregroundColor(.secondary)
            if statuses.isEmpty {
                Text(store.error.isEmpty ? "正在读取节点快照…" : store.error)
                    .font(.caption).foregroundColor(.secondary)
            }
            ForEach(statuses) { status in
                let node = status.sample
                let warning = status.failure != nil || node?.healthy == false
                HStack(spacing: 8) {
                    Circle().fill(warning ? Color.orange : (node == nil ? Color.secondary : Color.green))
                        .frame(width: 7, height: 7)
                    Text(status.id).font(.callout).fontWeight(.medium)
                        .lineLimit(1).truncationMode(.middle).help(status.id)
                    Text(node == nil ? (status.failure ?? status.management ?? status.pending) : (status.role ?? ""))
                        .font(.caption2).foregroundColor(warning ? .orange : .secondary)
                    Spacer(minLength: 0)
                    let used = node.map { $0.tasks.filter { $0.state == "running" || $0.state == "submission_unknown" }.count }
                    Text("\(used.map(String.init) ?? "—") / \(status.capacity.map(String.init) ?? "—") 槽位")
                        .font(.caption).monospacedDigit().foregroundColor(.secondary).fixedSize()
                }
            }
            if let groups = store.consoleData?.accounts.groups, !groups.isEmpty {
                Divider()
                Text("账号组配额（已去重）").font(.caption).foregroundColor(.secondary)
                ForEach(groups) { group in
                    HStack {
                        Text(group.groupId).font(.caption).fontWeight(.medium).lineLimit(1).help(group.groupId)
                        let members = group.nodes.joined(separator: ", ")
                        Text("(\(members))").font(.caption2).foregroundColor(.secondary).lineLimit(1).help(members)
                        Spacer()
                        Text(group.hasOfficialData ? "\(group.quota5h) / \(group.quotaWeekly)" : "无官方数据源")
                            .font(.caption2).foregroundColor(.secondary).fixedSize()
                    }
                }
            }
        }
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

            let statuses = store.nodeStatuses
            let rows = statuses.count + (store.consoleData?.accounts.groups.count ?? 0)
            ScrollView {
                nodeList(statuses).padding(.trailing, 8)
            }
            .frame(height: min(220, CGFloat(rows) * 24 + 56))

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
                IntakeControl(store: store)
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
