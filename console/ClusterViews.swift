import AppKit
import SwiftUI

struct NodesPageView: View {
    @ObservedObject var store: Store

    private var hosts: [String] {
        store.peers ? ["deemac", "lamac", "win-mac"] : [store.local?.host ?? "本机"]
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            UnavailableNotice(
                title: "远端管理与设备配对状态",
                detail: "当前通过只读探针展示三台 Mac 的负载、窗口状态、模型与版本。暂停接单、调整并发与权重、远端重启服务、协调升级及可信设备配对等待 0.3 受认证对等管理接口接入；远端不会代替用户授予 macOS 隐私权限。"
            )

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
                    KeyValueRow("接单状态", s.intakeControlAvailable ? (s.intakePaused ? "已暂停接单" : "正常接单") : "未配置接单控制接口")
                }

                ConsoleCard("节点权重与并发槽位目标") {
                    ForEach(s.nodes) { n in
                        KeyValueRow(
                            "\(n.id) · \(n.role)",
                            "权重 \(n.weight) · 目标 \(n.targetSlots) 路 · 账号组 \(n.accountGroup) · 默认 \(n.defaultModel)"
                        )
                    }
                }

                UnavailableNotice(
                    title: "策略在线修改尚未接入",
                    detail: "并发上限、节点权重与暂停接单的在线修改等待 0.3 受认证调度管理接口接入，当前仅只读展示本地配置。"
                )
            } else {
                EmptyOtterView(title: "暂无调度策略数据", subtitle: "点击右上角刷新以读取本机 pool.json 与 pool-state.sqlite3。")
            }
        }
    }
}

struct AccountsPageView: View {
    @ObservedObject var store: Store

    private var accounts: AccountsInfo? { store.consoleData?.accounts }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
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
