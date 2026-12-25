import AppKit
import SwiftUI

struct OverviewPageView: View {
    @ObservedObject var store: Store
    @State private var showOnboarding = false

    private var threeHosts: [String] {
        store.peers ? ["deemac", "lamac", "win-mac"] : [store.local?.host ?? "本机"]
    }

    private func indicator(_ ok: Bool) -> some View {
        Image(systemName: ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
            .foregroundColor(ok ? .green : .orange)
            .accessibilityLabel(ok ? "正常" : "需要检查")
    }

    private func jumpRow(_ title: String, _ info: String, _ target: Page, _ ok: Bool) -> some View {
        Button { store.page = target } label: {
            HStack(spacing: 10) {
                indicator(ok)
                Text(title).fontWeight(.medium)
                Spacer()
                Text(verbatim: info).monospacedDigit().foregroundColor(.secondary)
                Image(systemName: "chevron.right").font(.caption).foregroundColor(.secondary)
            }.contentShape(Rectangle())
        }.buttonStyle(.plain)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let local = store.local {
                HStack(spacing: 14) {
                    indicator(store.healthy).font(.system(size: 28))
                    VStack(alignment: .leading, spacing: 4) {
                        Text(store.healthy ? "运行正常" : "需要检查").font(.system(size: 20, weight: .semibold))
                        Text("\(store.nodes.count) / \(threeHosts.count) 台已连接 · 运行中 \(store.runningCount) · 排队 \(store.queuedCount) · 待回答 \(store.waitingCount)")
                            .foregroundColor(.secondary)
                    }
                    Spacer()
                    Button("任务中心") { store.page = .tasks }
                    Button("查看节点") { store.page = .nodes }.buttonStyle(.borderedProminent)
                }

                ForEach(threeHosts, id: \.self) { host in
                    if let issue = store.failures[host] {
                        jumpRow(host, issue, .nodes, false)
                    }
                    if let node = store.nodes.first(where: { $0.host == host }) {
                        if node.release != local.release {
                            jumpRow(host, "版本不一致", .nodes, false)
                        }
                        ForEach(node.issues, id: \.self) { issue in
                            jumpRow(host, issue, issue.contains("任务") ? .tasks : .nodes, false)
                        }
                    }
                }

                ConsoleCard("本机服务 · \(local.host)") {
                    jumpRow("Desktop 助手", local.desktop ? "PID \(local.pid) · \(local.window ?? "已连接")" : "未响应", .desktop, local.desktop)
                    Divider()
                    jumpRow("Terminal MCP", local.terminal ? ":\(local.port) · \(local.latency) ms" : "未就绪", .terminal, local.terminal)
                    Divider()
                    jumpRow("API 服务", (store.consoleData?.apiService.listening == true) ? store.apiLocalAddress : "未启动 / 未配置", .apiService, store.consoleData?.apiService.listening == true)
                    Divider()
                    jumpRow("守护任务", local.issues.contains("守护任务未加载") ? "未加载" : "已加载", .diagnostics, !local.issues.contains("守护任务未加载"))
                }

                if let onboarding = store.consoleData?.onboarding, !onboarding.isEmpty {
                    DisclosureGroup("首次引导与环境自检（Q41）", isExpanded: $showOnboarding) {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(onboarding) { step in
                                KeyValueRow(step.title, step.status)
                            }
                        }
                        .padding(.top, 8)
                    }
                    .padding(14)
                    .background(RoundedRectangle(cornerRadius: 11).fill(Color.primary.opacity(0.035)))
                    .overlay(RoundedRectangle(cornerRadius: 11).stroke(Color.primary.opacity(0.09)))
                }

                ConsoleCard("最近活动") {
                    if local.events.isEmpty {
                        Text("暂无任务事件").foregroundColor(.secondary)
                    } else {
                        ForEach(Array(local.events.prefix(5).enumerated()), id: \.offset) { _, e in
                            KeyValueRow(e.label, "\(String(e.id.suffix(12))) · \(ConsoleFormat.age(e.age))")
                        }
                    }
                }
            } else if store.busy {
                EmptyOtterView(title: "正在检查运行状态…", subtitle: "正在读取桌面助手、终端 MCP 与本地只读数据库。")
            } else {
                EmptyOtterView(title: "无法读取本机运行状态", subtitle: "请确认本机 Bridge 服务已安装或点击右上角刷新重试。")
            }
        }
    }
}

struct TaskCenterPageView: View {
    @ObservedObject var store: Store
    @State private var selectedTaskId: String?
    @State private var filterNode = "全部"
    @State private var filterAccount = "全部"
    @State private var filterModel = "全部"
    @State private var filterClient = "全部"
    @State private var filterStatus = "全部"
    @State private var filterTime = "全部"
    @State private var searchText = ""

    private var allTasks: [TaskSummaryItem] {
        var merged = store.consoleData?.tasks ?? []
        let knownIds = Set(merged.map { $0.id })
        for node in store.nodes {
            for t in node.tasks where !knownIds.contains(t.id) {
                merged.insert(
                    TaskSummaryItem(
                        id: t.id,
                        status: t.state,
                        phase: t.phase,
                        model: "未记录",
                        node: node.host,
                        accountGroup: "default",
                        client: "实时探针",
                        title: "",
                        conversationId: "",
                        bindingId: "",
                        submittedAt: max(0, node.sampled - t.age),
                        updatedAt: node.sampled,
                        age: t.age,
                        durationSec: 0,
                        hasReply: false,
                        hasError: t.state == "task_failed" || t.state == "timed_out" || t.state == "attention_required",
                        code: "",
                        acpSession: ""
                    ),
                    at: 0
                )
            }
        }
        return merged
    }

    private func options(for keyPath: KeyPath<TaskSummaryItem, String>) -> [String] {
        ["全部"] + Array(Set(allTasks.map { $0[keyPath: keyPath] }.filter { !$0.isEmpty })).sorted()
    }

    private var filteredTasks: [TaskSummaryItem] {
        let now = Int(Date().timeIntervalSince1970)
        return allTasks.filter { t in
            if filterNode != "全部" && t.node != filterNode { return false }
            if filterAccount != "全部" && t.accountGroup != filterAccount { return false }
            if filterModel != "全部" && t.model != filterModel { return false }
            if filterClient != "全部" && t.client != filterClient { return false }
            if filterStatus != "全部" && t.statusLabel != filterStatus { return false }
            if filterTime == "24 小时" && (now - t.submittedAt) > 86400 { return false }
            if filterTime == "7 天" && (now - t.submittedAt) > 7 * 86400 { return false }
            if !searchText.isEmpty {
                let q = searchText.lowercased()
                let hay = "\(t.id) \(t.title) \(t.model) \(t.node) \(t.client)".lowercased()
                if !hay.contains(q) { return false }
            }
            return true
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    TextField("搜索任务 ID / 标题 / 模型…", text: $searchText)
                        .textFieldStyle(.roundedBorder)
                        .frame(maxWidth: 260)
                    Picker("状态", selection: $filterStatus) {
                        ForEach(["全部", "运行中", "等待输入", "排队中", "待同步", "失联", "已完成", "失败", "超时"], id: \.self) { Text($0) }
                    }.frame(width: 130)
                    Picker("时间", selection: $filterTime) {
                        ForEach(["全部", "24 小时", "7 天"], id: \.self) { Text($0) }
                    }.frame(width: 120)
                    Spacer()
                    Text("共 \(filteredTasks.count) 项").font(.caption).foregroundColor(.secondary).monospacedDigit()
                }
                HStack(spacing: 8) {
                    Picker("机器", selection: $filterNode) {
                        ForEach(options(for: \.node), id: \.self) { Text($0) }
                    }.frame(width: 140)
                    Picker("账号组", selection: $filterAccount) {
                        ForEach(options(for: \.accountGroup), id: \.self) { Text($0) }
                    }.frame(width: 150)
                    Picker("模型", selection: $filterModel) {
                        ForEach(options(for: \.model), id: \.self) { Text($0) }
                    }.frame(width: 150)
                    Picker("客户端", selection: $filterClient) {
                        ForEach(options(for: \.client), id: \.self) { Text($0) }
                    }.frame(width: 150)
                }
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color.primary.opacity(0.03)))

            if filteredTasks.isEmpty {
                EmptyOtterView(title: "没有符合条件的任务", subtitle: "调整筛选条件，或在有本地任务记录后点击右上角刷新。")
            } else {
                HStack(alignment: .top, spacing: 14) {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 8) {
                            ForEach(filteredTasks) { task in
                                taskRow(task)
                            }
                        }
                        .padding(2)
                    }
                    .frame(minWidth: 280, maxWidth: 340, minHeight: 420)

                    Divider()

                    ScrollView {
                        taskDetailPane
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxWidth: .infinity, minHeight: 420)
                }
            }
        }
        .onChange(of: selectedTaskId) { newId in
            if let tid = newId {
                store.loadTaskDetail(taskId: tid)
            } else {
                store.selectedTaskDetail = nil
            }
        }
    }

    private func taskRow(_ task: TaskSummaryItem) -> some View {
        let isSelected = selectedTaskId == task.id
        return Button {
            selectedTaskId = task.id
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text(task.title.isEmpty ? String(task.id.suffix(16)) : task.title)
                        .font(.callout)
                        .fontWeight(.medium)
                        .lineLimit(1)
                    Spacer()
                    StatusPill(
                        text: task.statusLabel,
                        tone: task.hasError ? .warn : (task.status == "running" ? .accent : (task.status == "completed" ? .ok : .neutral))
                    )
                }
                HStack(spacing: 6) {
                    Text(task.node).font(.caption2).foregroundColor(.secondary)
                    Text("·").foregroundColor(.secondary)
                    Text(task.model).font(.caption2).foregroundColor(.secondary)
                    Spacer()
                    Text(ConsoleFormat.age(task.age)).font(.caption2).foregroundColor(.secondary).monospacedDigit()
                }
            }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 8).fill(isSelected ? Color.accentColor.opacity(0.14) : Color.primary.opacity(0.03)))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(isSelected ? Color.accentColor.opacity(0.45) : Color.primary.opacity(0.07)))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private var taskDetailPane: some View {
        if store.taskDetailLoading {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("正在按需读取任务详情…").foregroundColor(.secondary)
            }.padding(20)
        } else if let detail = store.selectedTaskDetail, detail.id == selectedTaskId {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(detail.title.isEmpty ? detail.id : detail.title).font(.headline)
                        Text(detail.id).font(.caption).foregroundColor(.secondary).textSelection(.enabled)
                    }
                    Spacer()
                    StatusPill(text: ConsoleFormat.taskStatusLabel(detail.status), tone: detail.errorCode.isEmpty ? .accent : .warn)
                }

                ConsoleCard("任务元数据") {
                    KeyValueRow("执行节点", detail.node)
                    KeyValueRow("账号组", detail.accountGroup)
                    KeyValueRow("模型 / 客户端", "\(detail.model) · \(detail.client)")
                    KeyValueRow("阶段 / 耗时", "\(detail.phase.isEmpty ? "—" : detail.phase) · \(ConsoleFormat.seconds(detail.durationSec))")
                    KeyValueRow("提交时间", ConsoleFormat.timestamp(detail.submittedAt))
                    if !detail.conversationId.isEmpty {
                        KeyValueRow("会话 ID", detail.conversationId)
                    }
                    HStack {
                        Button("复制同步命令") { store.copy("/sync \(detail.id)") }
                        Spacer()
                    }
                }

                UnavailableNotice(
                    title: "交互操作状态（续接 / 回答 / 追加 / 停止 / 恢复）",
                    detail: detail.actionsAvailable.note
                )

                if !detail.errorCode.isEmpty || !detail.errorDetail.isEmpty {
                    ConsoleCard("错误信息") {
                        if !detail.errorCode.isEmpty { KeyValueRow("错误码", detail.errorCode) }
                        if !detail.errorDetail.isEmpty {
                            Text(verbatim: detail.errorDetail).font(.callout).foregroundColor(.orange).textSelection(.enabled)
                        }
                    }
                }

                if !detail.promptPreview.isEmpty || !detail.replyPreview.isEmpty {
                    ConsoleCard("会话预览（按需读取）") {
                        if !detail.promptPreview.isEmpty {
                            Text("用户输入").font(.caption).foregroundColor(.secondary)
                            Text(verbatim: detail.promptPreview).font(.callout).textSelection(.enabled)
                        }
                        if !detail.replyPreview.isEmpty {
                            if !detail.promptPreview.isEmpty { Divider() }
                            Text("模型回复").font(.caption).foregroundColor(.secondary)
                            Text(verbatim: detail.replyPreview).font(.callout).textSelection(.enabled)
                        }
                    }
                }

                if !detail.toolActivities.isEmpty || !detail.fileChanges.isEmpty || !detail.artifacts.isEmpty {
                    ConsoleCard("工具活动、文件变更与产物") {
                        if !detail.toolActivities.isEmpty {
                            Text("工具活动").font(.caption).foregroundColor(.secondary)
                            ForEach(detail.toolActivities, id: \.self) { Text("• \($0)").font(.caption).textSelection(.enabled) }
                        }
                        if !detail.fileChanges.isEmpty {
                            Text("文件变更").font(.caption).foregroundColor(.secondary)
                            ForEach(detail.fileChanges, id: \.self) { Text("• \($0)").font(.system(.caption, design: .monospaced)).textSelection(.enabled) }
                        }
                        if !detail.artifacts.isEmpty {
                            Text("产物").font(.caption).foregroundColor(.secondary)
                            ForEach(detail.artifacts, id: \.self) { Text("• \($0)").font(.system(.caption, design: .monospaced)).textSelection(.enabled) }
                        }
                    }
                }

                if !detail.events.isEmpty {
                    ConsoleCard("状态时间线") {
                        ForEach(detail.events) { ev in
                            HStack(alignment: .top) {
                                Text(ConsoleFormat.timestamp(ev.ts)).font(.caption2).foregroundColor(.secondary).monospacedDigit()
                                Text("\(ev.fromStatus.isEmpty ? "init" : ev.fromStatus) → \(ev.toStatus)").font(.caption).fontWeight(.medium)
                                if !ev.phase.isEmpty { Text("(\(ev.phase))").font(.caption2).foregroundColor(.secondary) }
                                Spacer()
                                if !ev.detail.isEmpty { Text(ev.detail).font(.caption2).foregroundColor(.secondary).lineLimit(1) }
                            }
                        }
                    }
                }
            }
        } else {
            EmptyOtterView(
                title: "选择左侧任务查看详情",
                subtitle: "列表仅加载摘要，选中后按需从本机只读数据库读取会话、时间线、文件变更与产物。"
            )
        }
    }
}

struct SuperAgentPageView: View {
    @ObservedObject var store: Store
    @State private var selectedRunId: String?

    private var runs: [SuperAgentRun] { store.consoleData?.superagentRuns ?? [] }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            UnavailableNotice(
                title: "子任务控制边界",
                detail: "当前仅以只读方式展示本地 SuperAgent 编排账本中的任务树、依赖、文件变更与产物；子任务停止、重试与追加指令等待 0.3 编排控制接口接入（遵守提交结果不明时先核对的规则）。"
            )

            if runs.isEmpty {
                EmptyOtterView(
                    title: "暂无 SuperAgent 编排记录",
                    subtitle: "尚未在本机支持目录发现 superagent.sqlite3 编排记录。运行 SuperAgent 编排后可在此查看父子任务树。"
                )
            } else {
                ForEach(runs) { run in
                    ConsoleCard("Run · \(run.runId)", subtitle: "波次 \(run.wavesExecuted) · \(run.tasks.count) 个子任务") {
                        KeyValueRow("状态", run.status)
                        KeyValueRow("仓库路径", run.repoPath.isEmpty ? "—" : run.repoPath)
                        if !run.finalHead.isEmpty { KeyValueRow("最终提交", run.finalHead) }
                        KeyValueRow("开始时间", ConsoleFormat.timestamp(run.startedAt))
                        Divider()
                        ForEach(run.tasks) { task in
                            let indent: CGFloat = task.dependsOn.isEmpty ? 0 : 20
                            VStack(alignment: .leading, spacing: 5) {
                                HStack(spacing: 8) {
                                    Image(systemName: task.dependsOn.isEmpty ? "circle.fill" : "arrow.turn.down.right")
                                        .font(.caption2)
                                        .foregroundColor(.secondary)
                                    Text(task.taskId).fontWeight(.semibold)
                                    StatusPill(text: task.role, tone: .neutral)
                                    StatusPill(
                                        text: task.status,
                                        tone: task.status == "completed" ? .ok : (task.status == "failed" || task.status == "rejected" ? .warn : .accent)
                                    )
                                    Spacer()
                                    Text("\(task.model) · \(task.node) · \(ConsoleFormat.seconds(task.durationSec))")
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                        .monospacedDigit()
                                }
                                if !task.dependsOn.isEmpty {
                                    Text("依赖：\(task.dependsOn.joined(separator: ", "))")
                                        .font(.caption2)
                                        .foregroundColor(.secondary)
                                }
                                if !task.filesChanged.isEmpty {
                                    Text("变更：\(task.filesChanged.joined(separator: ", "))")
                                        .font(.system(.caption2, design: .monospaced))
                                        .foregroundColor(.secondary)
                                }
                                if !task.artifacts.isEmpty {
                                    Text("产物：\(task.artifacts.joined(separator: ", "))")
                                        .font(.caption2)
                                        .foregroundColor(.secondary)
                                }
                                if !task.error.isEmpty {
                                    Text(task.error).font(.caption).foregroundColor(.orange)
                                }
                            }
                            .padding(.leading, indent)
                            .padding(.vertical, 4)
                        }
                    }
                }
            }
        }
    }
}
