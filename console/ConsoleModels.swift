import AppKit
import SwiftUI

enum NavSection: String, CaseIterable, Identifiable {
    case workbench = "工作台"
    case modelService = "模型服务"
    case cluster = "集群"
    case local = "本机"
    case system = "系统"

    var id: String { rawValue }

    var pages: [Page] {
        switch self {
        case .workbench: return [.overview, .tasks, .superagent]
        case .modelService: return [.apiService, .models, .requests, .usage]
        case .cluster: return [.nodes, .scheduling, .accounts]
        case .local: return [.desktop, .terminal, .files, .permissions]
        case .system: return [.diagnostics, .settings]
        }
    }
}

enum Page: String, CaseIterable, Identifiable {
    case overview = "总览"
    case tasks = "任务中心"
    case superagent = "SuperAgent"
    case apiService = "API 服务"
    case models = "模型管理"
    case requests = "请求记录"
    case usage = "用量统计"
    case nodes = "节点管理"
    case scheduling = "调度策略"
    case accounts = "账号与配额"
    case desktop = "Desktop 助手"
    case terminal = "Terminal MCP"
    case files = "文件与产物"
    case permissions = "权限中心"
    case diagnostics = "诊断与日志"
    case settings = "设置"

    var id: String { rawValue }

    var icon: String {
        switch self {
        case .overview: return "square.grid.2x2"
        case .tasks: return "checklist"
        case .superagent: return "point.3.connected.trianglepath.dotted"
        case .apiService: return "bolt.horizontal.circle"
        case .models: return "cpu"
        case .requests: return "list.bullet.rectangle"
        case .usage: return "chart.bar"
        case .nodes: return "network"
        case .scheduling: return "slider.horizontal.3"
        case .accounts: return "person.2.badge.key"
        case .desktop: return "macwindow"
        case .terminal: return "terminal"
        case .files: return "folder"
        case .permissions: return "lock.shield"
        case .diagnostics: return "waveform.path.ecg"
        case .settings: return "gearshape"
        }
    }

    var subtitle: String {
        switch self {
        case .overview: return "运行状态与最近活动"
        case .tasks: return "查看、筛选和接管任务"
        case .superagent: return "多步骤任务与子任务"
        case .apiService: return "本机 API 与客户端接入"
        case .models: return "模型目录与能力"
        case .requests: return "请求元数据与结果"
        case .usage: return "调用量、延迟与配额"
        case .nodes: return "节点健康度与管理"
        case .scheduling: return "路由、租约与接单策略"
        case .accounts: return "账号组与额度"
        case .desktop: return "Gemini 窗口与桌面助手"
        case .terminal: return "Terminal MCP 连接与日志"
        case .files: return "共享目录与产物"
        case .permissions: return "辅助功能与文件访问"
        case .diagnostics: return "体检报告与故障线索"
        case .settings: return "桌面助手与控制台偏好"
        }
    }
}

// MARK: - Console Data Bundle (from bridge/console_data.py)

struct ConsoleDataBundle: Decodable {
    let schemaVersion: Int
    let generatedAt: Int
    let supportDir: String
    let tasks: [TaskSummaryItem]
    let requests: [RequestRecord]
    let usage: UsageReport
    let superagentRuns: [SuperAgentRun]
    let apiService: APIServiceInfo
    let models: [ModelCatalogItem]
    let scheduling: SchedulingInfo
    let accounts: AccountsInfo
    let files: FilesInfo
    let permissions: [PermissionItem]
    let retention: [RetentionRule]
    let releases: ReleaseInfo
    let onboarding: [OnboardingStep]

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case generatedAt = "generated_at"
        case supportDir = "support_dir"
        case tasks, requests, usage
        case superagentRuns = "superagent_runs"
        case apiService = "api_service"
        case models, scheduling, accounts, files, permissions, retention, releases, onboarding
    }
}

struct TaskSummaryItem: Decodable, Identifiable, Equatable {
    let id: String
    let status: String
    let phase: String
    let model: String
    let node: String
    let accountGroup: String
    let client: String
    let title: String
    let conversationId: String
    let bindingId: String
    let submittedAt: Int
    let updatedAt: Int
    let age: Int
    let durationSec: Double
    let hasReply: Bool
    let hasError: Bool
    let code: String
    let acpSession: String

    enum CodingKeys: String, CodingKey {
        case id, status, phase, model, node, client, title, age, code
        case accountGroup = "account_group"
        case conversationId = "conversation_id"
        case bindingId = "binding_id"
        case submittedAt = "submitted_at"
        case updatedAt = "updated_at"
        case durationSec = "duration_sec"
        case hasReply = "has_reply"
        case hasError = "has_error"
        case acpSession = "acp_session"
    }

    var statusLabel: String { ConsoleFormat.taskStatusLabel(status) }
}

struct TaskDetail: Decodable, Identifiable {
    let found: Bool
    let id: String
    let status: String
    let phase: String
    let model: String
    let node: String
    let accountGroup: String
    let client: String
    let title: String
    let conversationId: String
    let bindingId: String
    let submittedAt: Int
    let updatedAt: Int
    let durationSec: Double
    let promptPreview: String
    let replyPreview: String
    let errorCode: String
    let errorDetail: String
    let events: [TaskEventItem]
    let toolActivities: [String]
    let fileChanges: [String]
    let artifacts: [String]
    let subtasks: [String]
    let actionsAvailable: TaskActionsAvailability

    enum CodingKeys: String, CodingKey {
        case found, id, status, phase, model, node, client, title, events, artifacts, subtasks
        case accountGroup = "account_group"
        case conversationId = "conversation_id"
        case bindingId = "binding_id"
        case submittedAt = "submitted_at"
        case updatedAt = "updated_at"
        case durationSec = "duration_sec"
        case promptPreview = "prompt_preview"
        case replyPreview = "reply_preview"
        case errorCode = "error_code"
        case errorDetail = "error_detail"
        case toolActivities = "tool_activities"
        case fileChanges = "file_changes"
        case actionsAvailable = "actions_available"
    }
}

struct TaskEventItem: Decodable, Identifiable {
    var id: String { "\(ts)-\(toStatus)-\(phase)-\(actor)" }
    let ts: Int
    let actor: String
    let fromStatus: String
    let toStatus: String
    let phase: String
    let code: String
    let detail: String

    enum CodingKeys: String, CodingKey {
        case ts, actor, phase, code, detail
        case fromStatus = "from_status"
        case toStatus = "to_status"
    }
}

struct TaskActionsAvailability: Decodable {
    let canCopySync: Bool
    let canAnswer: Bool
    let canSteer: Bool
    let canStop: Bool
    let canResume: Bool
    let note: String

    enum CodingKeys: String, CodingKey {
        case canCopySync = "can_copy_sync"
        case canAnswer = "can_answer"
        case canSteer = "can_steer"
        case canStop = "can_stop"
        case canResume = "can_resume"
        case note
    }
}

struct RequestRecord: Decodable, Identifiable {
    let id: String
    let ts: Int
    let client: String
    let protocolName: String
    let model: String
    let node: String
    let accountGroup: String
    let status: String
    let queueSec: Double
    let ttftSec: Double
    let durationSec: Double
    let inputTokens: Int
    let outputTokens: Int
    let tokensEstimated: Bool
    let code: String

    enum CodingKeys: String, CodingKey {
        case id, ts, client, model, node, status, code
        case protocolName = "protocol"
        case accountGroup = "account_group"
        case queueSec = "queue_sec"
        case ttftSec = "ttft_sec"
        case durationSec = "duration_sec"
        case inputTokens = "input_tokens"
        case outputTokens = "output_tokens"
        case tokensEstimated = "tokens_estimated"
    }
}

struct UsageReport: Decodable {
    let rangeKey: String
    let rangeLabel: String
    let startTs: Int
    let endTs: Int
    let totals: UsageTotals
    let byModel: [UsageBucket]
    let byNode: [UsageBucket]
    let byClient: [UsageBucket]
    let superagentSummary: SuperAgentUsageSummary

    enum CodingKeys: String, CodingKey {
        case totals
        case rangeKey = "range_key"
        case rangeLabel = "range_label"
        case startTs = "start_ts"
        case endTs = "end_ts"
        case byModel = "by_model"
        case byNode = "by_node"
        case byClient = "by_client"
        case superagentSummary = "superagent_summary"
    }
}

struct UsageTotals: Decodable {
    let requests: Int
    let succeeded: Int
    let failed: Int
    let canceled: Int
    let running: Int
    let waiting: Int
    let avgQueueSec: Double
    let avgTtftSec: Double
    let avgDurationSec: Double
    let inputTokens: Int
    let outputTokens: Int
    let totalTokens: Int
    let tokensEstimated: Bool

    enum CodingKeys: String, CodingKey {
        case requests, succeeded, failed, canceled, running, waiting
        case avgQueueSec = "avg_queue_sec"
        case avgTtftSec = "avg_ttft_sec"
        case avgDurationSec = "avg_duration_sec"
        case inputTokens = "input_tokens"
        case outputTokens = "output_tokens"
        case totalTokens = "total_tokens"
        case tokensEstimated = "tokens_estimated"
    }
}

struct UsageBucket: Decodable, Identifiable {
    var id: String { key }
    let key: String
    let requests: Int
    let succeeded: Int
    let failed: Int
    let canceled: Int
    let avgDurationSec: Double
    let totalTokens: Int

    enum CodingKeys: String, CodingKey {
        case key, requests, succeeded, failed, canceled
        case avgDurationSec = "avg_duration_sec"
        case totalTokens = "total_tokens"
    }
}

struct SuperAgentUsageSummary: Decodable {
    let runs: Int
    let subtasks: Int
    let succeeded: Int
    let failed: Int
    let successRate: Double
    let totalDurationSec: Double

    enum CodingKeys: String, CodingKey {
        case runs, subtasks, succeeded, failed
        case successRate = "success_rate"
        case totalDurationSec = "total_duration_sec"
    }
}

struct SuperAgentRun: Decodable, Identifiable {
    var id: String { runId }
    let runId: String
    let callerThreadId: String
    let repoPath: String
    let status: String
    let wavesExecuted: Int
    let finalHead: String
    let startedAt: Int
    let finishedAt: Int
    let tasks: [SuperAgentTaskItem]

    enum CodingKeys: String, CodingKey {
        case status, tasks
        case runId = "run_id"
        case callerThreadId = "caller_thread_id"
        case repoPath = "repo_path"
        case wavesExecuted = "waves_executed"
        case finalHead = "final_head"
        case startedAt = "started_at"
        case finishedAt = "finished_at"
    }
}

struct SuperAgentTaskItem: Decodable, Identifiable {
    var id: String { taskId }
    let taskId: String
    let role: String
    let status: String
    let attempts: Int
    let provider: String
    let model: String
    let mode: String
    let node: String
    let durationSec: Double
    let dependsOn: [String]
    let mergedCommit: String
    let error: String
    let filesChanged: [String]
    let artifacts: [String]
    let summary: String

    enum CodingKeys: String, CodingKey {
        case role, status, attempts, provider, model, mode, node, error, artifacts, summary
        case taskId = "task_id"
        case durationSec = "duration_sec"
        case dependsOn = "depends_on"
        case mergedCommit = "merged_commit"
        case filesChanged = "files_changed"
    }
}

struct NativeQuestion: Decodable, Identifiable {
    let id, text: String
    let options: [String]
    let multiple, custom, skip: Bool
}

struct NativeTurn: Decodable, Identifiable {
    let turnID, client, status: String
    let sessionID, model, node, text, code: String?
    let question: NativeQuestion?
    var id: String { turnID }
    var active: Bool { ["queued", "running", "needs_input", "verifying_delivery"].contains(status) }
    var displayState: String {
        switch status {
        case "needs_input": return "waiting"
        case "verifying_delivery": return "submission_unknown"
        default: return status
        }
    }
    enum CodingKeys: String, CodingKey {
        case client, status, model, node, text, code, question
        case turnID = "turn_id"
        case sessionID = "session_id"
    }
}

struct PairedNode: Decodable, Identifiable {
    struct Quota: Decodable {
        let five_hour_remaining_pct, weekly_remaining_pct: Double?
        let observed_at: Double
    }
    let node: String
    let capacity, weight: Int
    let max_capacity: Int?
    let draining: Bool
    let quota: Quota?
    var id: String { node }
}

struct ManagementRequest: Encodable {
    struct Settings: Encodable {
        var weight: Int?
        var capacity: Int?
        var draining: Bool?
    }
    var node: String?
    var settings: Settings?
    struct Body: Encodable {
        var questionID: String?
        var answers: [String]?
        var text: String?
        enum CodingKeys: String, CodingKey {
            case questionID = "question_id"
            case answers, text
        }
    }
    let action: String
    var name: String?
    var client: String?
    var enabled: Bool?
    var turnID: String?
    var body: Body?
    enum CodingKeys: String, CodingKey {
        case action, name, client, enabled, body, node, settings
        case turnID = "turn_id"
    }
}

struct ManagementReply: Decodable {
    let ok: Bool
    let error, token: String?
    let api: APIServiceInfo?
    var peers: [PairedNode]? = nil
}

struct APIServiceInfo: Decodable {
    let localAddress: String
    let listening: Bool
    let tailscaleEnabled: Bool
    let tailscaleAddress: String
    let keys: [APIKeyMeta]
    let protocols: [ProtocolStatus]
    let clients: [ClientCompatItem]
    let managementApiAvailable, registryAvailable, draining: Bool
    let turns: [NativeTurn]
    let note: String

    enum CodingKeys: String, CodingKey {
        case listening, keys, protocols, clients, note, draining, turns
        case registryAvailable = "registry_available"
        case localAddress = "local_address"
        case tailscaleEnabled = "tailscale_enabled"
        case tailscaleAddress = "tailscale_address"
        case managementApiAvailable = "management_api_available"
    }
}

struct APIKeyMeta: Decodable, Identifiable {
    let id: String
    let label: String
    let masked: String
    let scope: String
    let createdAt: Int
    let status: String

    let revoked: Bool?
    enum CodingKeys: String, CodingKey {
        case id, label, masked, scope, status, revoked
        case createdAt = "created_at"
    }
}

struct ProtocolStatus: Decodable, Identifiable {
    var id: String { endpoint }
    let name: String
    let endpoint: String
    let status: String
    let note: String
}

struct ClientCompatItem: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let verified: Bool
    let status: String
    let note: String
}

struct ModelCatalogItem: Decodable, Identifiable {
    let id: String
    let label: String
    let compatIds: [String]
    let available: Bool
    let selected: Bool
    let efforts: [String]
    let updatedAt: Int
    let appVersion: String
    let source: String

    enum CodingKeys: String, CodingKey {
        case id, label, available, selected, efforts, source
        case compatIds = "compat_ids"
        case updatedAt = "updated_at"
        case appVersion = "app_version"
    }
}

struct SchedulingInfo: Decodable {
    let configured: Bool
    let defaultNode: String
    let preferLocal: Bool
    let allowFailover: Bool
    let syncOnComplete: Bool
    let leaseTtl: Double
    let probeTimeout: Double
    let activeLeasesCount: Int
    let stickyRoutesCount: Int
    let intakePaused: Bool
    let intakeControlAvailable: Bool
    let nodes: [SchedulingNodeInfo]
    let source: String?

    enum CodingKeys: String, CodingKey {
        case configured, nodes, source
        case defaultNode = "default_node"
        case preferLocal = "prefer_local"
        case allowFailover = "allow_failover"
        case syncOnComplete = "sync_on_complete"
        case leaseTtl = "lease_ttl"
        case probeTimeout = "probe_timeout"
        case activeLeasesCount = "active_leases_count"
        case stickyRoutesCount = "sticky_routes_count"
        case intakePaused = "intake_paused"
        case intakeControlAvailable = "intake_control_available"
    }
}

struct SchedulingNodeInfo: Decodable, Identifiable {
    let id: String
    let label: String
    let role: String
    let standby: Bool
    let weight: Int
    let accountGroup: String
    let defaultModel: String
    let targetSlots: Int
    let maxCapacity: Int?

    enum CodingKeys: String, CodingKey {
        case maxCapacity = "max_capacity"
        case id, label, role, standby, weight
        case accountGroup = "account_group"
        case defaultModel = "default_model"
        case targetSlots = "target_slots"
    }
}

struct AccountsInfo: Decodable {
    let groups: [AccountGroupInfo]
    let note: String
}

struct AccountGroupInfo: Decodable, Identifiable {
    var id: String { groupId }
    let groupId: String
    let nodes: [String]
    let quota5h: String
    let quotaWeekly: String
    let reset5h: String
    let resetWeekly: String
    let sampledAt: Int
    let hasOfficialData: Bool

    enum CodingKeys: String, CodingKey {
        case nodes
        case groupId = "group_id"
        case quota5h = "quota_5h"
        case quotaWeekly = "quota_weekly"
        case reset5h = "reset_5h"
        case resetWeekly = "reset_weekly"
        case sampledAt = "sampled_at"
        case hasOfficialData = "has_official_data"
    }
}

struct FilesInfo: Decodable {
    let supportDir: String
    let sharedFolders: [SharedFolderItem]
    let managedItems: [ManagedFileItem]
    let cleanupNote: String

    enum CodingKeys: String, CodingKey {
        case supportDir = "support_dir"
        case sharedFolders = "shared_folders"
        case managedItems = "managed_items"
        case cleanupNote = "cleanup_note"
    }
}

struct SharedFolderItem: Decodable, Identifiable {
    var id: String { path }
    let path: String
    let name: String
    let isDefault: Bool

    enum CodingKeys: String, CodingKey {
        case path, name
        case isDefault = "is_default"
    }
}

struct ManagedFileItem: Decodable, Identifiable {
    var id: String { path }
    let category: String
    let name: String
    let path: String
    let sizeBytes: Int
    let modifiedAt: Int

    enum CodingKeys: String, CodingKey {
        case category, name, path
        case sizeBytes = "size_bytes"
        case modifiedAt = "modified_at"
    }
}

struct PermissionItem: Decodable, Identifiable {
    let id: String
    let name: String
    let status: String
    let process: String
    let lastError: String
    let settingsUrl: String
    let optional: Bool

    enum CodingKeys: String, CodingKey {
        case id, name, status, process, optional
        case lastError = "last_error"
        case settingsUrl = "settings_url"
    }
}

struct RetentionRule: Decodable, Identifiable {
    let id: String
    let name: String
    let defaultDays: Int
    let retentionLabel: String
    let scope: String

    enum CodingKeys: String, CodingKey {
        case id, name, scope
        case defaultDays = "default_days"
        case retentionLabel = "retention_label"
    }
}

struct ReleaseInfo: Decodable {
    let localHost: String
    let currentVersion: String
    let currentRelease: String
    let arch: String
    let availableVersion: String
    let verification: String
    let backups: [String]
    let upgradeApiAvailable: Bool
    let pairingApiAvailable: Bool
    let updatePolicy: String

    enum CodingKeys: String, CodingKey {
        case arch, verification, backups
        case localHost = "local_host"
        case currentVersion = "current_version"
        case currentRelease = "current_release"
        case availableVersion = "available_version"
        case upgradeApiAvailable = "upgrade_api_available"
        case pairingApiAvailable = "pairing_api_available"
        case updatePolicy = "update_policy"
    }
}

struct OnboardingStep: Decodable, Identifiable {
    let id: String
    let title: String
    let status: String
}

// MARK: - Formatting & Shared UI Helpers

enum ConsoleFormat {
    static func taskStatusLabel(_ status: String) -> String {
        [
            "needs_input": "等待输入",
            "verifying_delivery": "核对提交结果",
            "failed": "失败",
            "waiting": "等待输入",
            "running": "运行中",
            "queued": "排队中",
            "detached": "失联",
            "pending_sync": "待同步",
            "completed": "已完成",
            "task_failed": "失败",
            "attention_required": "需要处理",
            "timed_out": "超时",
            "canceled": "已取消",
            "cancelled": "已取消",
            "submission_unknown": "提交结果未知",
        ][status] ?? status
    }

    static func age(_ seconds: Int) -> String {
        if seconds >= 86400 { return "\(seconds / 86400) 天前" }
        if seconds >= 3600 { return "\(seconds / 3600) 小时前" }
        if seconds >= 60 { return "\(seconds / 60) 分钟前" }
        return "\(max(0, seconds)) 秒前"
    }

    static func timestamp(_ ts: Int) -> String {
        guard ts > 0 else { return "—" }
        return DateFormatter.localizedString(
            from: Date(timeIntervalSince1970: Double(ts)),
            dateStyle: .short,
            timeStyle: .medium
        )
    }

    static func bytes(_ count: Int) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(max(0, count)), countStyle: .file)
    }

    static func seconds(_ value: Double) -> String {
        if value <= 0 { return "—" }
        return String(format: "%.1f s", value)
    }
}

struct ConsoleCard<Content: View>: View {
    let title: String
    let subtitle: String?
    @ViewBuilder let content: () -> Content

    init(_ title: String, subtitle: String? = nil, @ViewBuilder content: @escaping () -> Content) {
        self.title = title
        self.subtitle = subtitle
        self.content = content
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.headline)
                    .foregroundStyle(.primary)
                if let subtitle = subtitle, !subtitle.isEmpty {
                    Text(subtitle)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }
            }
            VStack(alignment: .leading, spacing: 12) {
                content()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(16)
            .background(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .fill(Color(nsColor: .controlBackgroundColor))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .stroke(Color(nsColor: .separatorColor).opacity(0.7), lineWidth: 0.5)
            )
        }
    }
}

struct ConsoleInset<Content: View>: View {
    @ViewBuilder let content: () -> Content

    init(@ViewBuilder content: @escaping () -> Content) {
        self.content = content
    }

    var body: some View {
        content()
            .padding(12)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color(nsColor: .underPageBackgroundColor))
            )
    }
}

struct KeyValueRow: View {
    let title: String
    let value: String

    init(_ title: String, _ value: String) {
        self.title = title
        self.value = value
    }

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 16) {
            Text(title).foregroundColor(.secondary).fixedSize()
            Spacer(minLength: 8)
            Text(verbatim: value)
                .monospacedDigit()
                .multilineTextAlignment(.trailing)
                .textSelection(.enabled)
        }
    }
}

struct StatusPill: View {
    enum Tone { case ok, warn, neutral, accent }
    let text: String
    let tone: Tone

    private var color: Color {
        switch tone {
        case .ok: return .green
        case .warn: return .orange
        case .neutral: return .secondary
        case .accent: return .accentColor
        }
    }

    var body: some View {
        Text(text)
            .font(.caption)
            .fontWeight(.medium)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .foregroundColor(color)
            .background(Capsule().fill(color.opacity(0.14)))
    }
}

struct EmptyOtterView: View {
    let title: String
    let subtitle: String

    var body: some View {
        VStack(spacing: 10) {
            Image(nsImage: NSImage(named: "Otter") ?? NSApp.applicationIconImage)
                .resizable()
                .scaledToFit()
                .frame(width: 44, height: 44)
                .opacity(0.88)
                .accessibilityHidden(true)
            Text(title).font(.headline)
            Text(subtitle)
                .font(.callout)
                .foregroundColor(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 420)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 28)
    }
}

struct UnavailableNotice: View {
    let title: String
    let detail: String

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: "info.circle")
                .foregroundColor(.secondary)
                .padding(.top, 2)
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.callout).fontWeight(.medium)
                Text(detail).font(.caption).foregroundColor(.secondary)
            }
            Spacer(minLength: 0)
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.03)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primary.opacity(0.08)))
    }
}
