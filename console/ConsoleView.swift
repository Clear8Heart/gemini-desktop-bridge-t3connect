import AppKit
import SwiftUI

struct ConsoleView: View {
    @ObservedObject var store: Store
    @AppStorage("bridge_console_appearance") var appearance = "system"
    @State private var restartTarget = ""
    @State private var showingRestartAlert = false
    @State private var showTerminalLog = false
    @State private var expandedSections: Set<NavSection> = Set(NavSection.allCases)

    private var local: Node? { store.local }

    private func isExpandedBinding(_ section: NavSection) -> Binding<Bool> {
        Binding(
            get: { expandedSections.contains(section) },
            set: { open in
                if open { expandedSections.insert(section) }
                else { expandedSections.remove(section) }
            }
        )
    }

    private func badgeCount(for page: Page) -> Int {
        switch page {
        case .tasks: return store.liveTasks.count
        case .superagent: return store.consoleData?.superagentRuns.count ?? 0
        default: return 0
        }
    }

    private func tabButton(_ tab: Page) -> some View {
        let selected = tab == store.page
        let count = badgeCount(for: tab)
        return Button {
            store.page = tab
        } label: {
            HStack(spacing: 9) {
                Image(systemName: tab.icon)
                    .symbolVariant(selected ? .fill : .none)
                    .frame(width: 18)
                Text(tab.rawValue)
                    .font(.body)
                    .fontWeight(selected ? .semibold : .regular)
                Spacer(minLength: 4)
                if count > 0 {
                    Text(String(count))
                        .font(.caption)
                        .monospacedDigit()
                        .foregroundStyle(selected ? Color.accentColor : .secondary)
                }
            }
            .padding(.horizontal, 10)
            .frame(minHeight: 32)
            .contentShape(Rectangle())
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(selected ? Color.accentColor.opacity(0.14) : Color.clear)
            )
            .foregroundStyle(selected ? Color.accentColor : Color.primary)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var sidebar: some View {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0.3.0-dev"
        let host = local?.host ?? store.consoleData?.releases.localHost ?? "本机"
        let arch = local?.arch ?? store.consoleData?.releases.arch ?? "…"
        return VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Image(nsImage: NSImage(named: "Otter") ?? NSApp.applicationIconImage)
                    .resizable()
                    .scaledToFit()
                    .frame(width: 30, height: 30)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 1) {
                    Text("Gemini Bridge")
                        .font(.headline)
                    Text("运行控制台")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 6)
            .padding(.bottom, 8)
            .help("小水獭 · Gemini Bridge")

            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(NavSection.allCases) { section in
                        DisclosureGroup(isExpanded: isExpandedBinding(section)) {
                            VStack(alignment: .leading, spacing: 2) {
                                ForEach(section.pages) { tab in
                                    tabButton(tab)
                                }
                            }
                            .padding(.top, 4)
                        } label: {
                            Text(section.rawValue)
                                .font(.caption)
                                .fontWeight(.semibold)
                                .foregroundStyle(.secondary)
                                .textCase(.uppercase)
                        }
                    }
                }
                .padding(.trailing, 2)
            }

            Divider()

            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Circle()
                        .fill(store.healthy ? Color.green : Color.orange)
                        .frame(width: 7, height: 7)
                    Text(verbatim: host)
                        .font(.callout)
                        .fontWeight(.medium)
                }
                Text("v\(version) · \(arch)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .padding(.horizontal, 6)
        }
        .padding(12)
        .frame(width: 224)
        .background(Color(nsColor: .underPageBackgroundColor))
    }

    @ViewBuilder
    private var selectedPage: some View {
        switch store.page {
        case .overview:
            OverviewPageView(store: store)
        case .tasks:
            TaskCenterPageView(store: store)
        case .superagent:
            SuperAgentPageView(store: store)
        case .apiService:
            APIServicePageView(store: store)
        case .models:
            ModelsPageView(store: store)
        case .requests:
            RequestsPageView(store: store)
        case .usage:
            UsagePageView(store: store)
        case .nodes:
            NodesPageView(store: store)
        case .scheduling:
            SchedulingPageView(store: store)
        case .accounts:
            AccountsPageView(store: store)
        case .desktop:
            DesktopHelperPageView(store: store) { service in
                restartTarget = service
                showingRestartAlert = true
            }
        case .terminal:
            TerminalMCPPageView(store: store, showLog: $showTerminalLog) { service in
                restartTarget = service
                showingRestartAlert = true
            }
        case .files:
            FilesPageView(store: store)
        case .permissions:
            PermissionsPageView(store: store)
        case .diagnostics:
            DiagnosticsPageView(store: store)
        case .settings:
            SettingsPageView(store: store, appearance: $appearance)
        }
    }

    var body: some View {
        HStack(spacing: 0) {
            sidebar
            Divider()
            VStack(spacing: 0) {
                HStack(alignment: .center, spacing: 14) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(store.page.rawValue)
                            .font(.title2.weight(.semibold))
                        Text(store.page.subtitle)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    if let local {
                        HStack(spacing: 7) {
                            Circle()
                                .fill(store.healthy ? Color.green : Color.orange)
                                .frame(width: 8, height: 8)
                            Text(local.host)
                                .font(.callout)
                                .foregroundStyle(.secondary)
                        }
                    }
                    if store.busy { ProgressView().controlSize(.small) }
                    Button("本机体检") {
                        store.page = .diagnostics
                        store.refresh("doctor")
                    }
                    .disabled(store.busy)
                    Button {
                        store.refresh()
                        if showTerminalLog { store.loadLog() }
                    } label: {
                        Label("刷新", systemImage: "arrow.clockwise")
                    }
                    .keyboardShortcut("r")
                    .disabled(store.busy)
                }
                .padding(.horizontal, 24)
                .padding(.vertical, 14)
                .background(Color(nsColor: .windowBackgroundColor))

                Divider()

                ScrollView {
                    VStack(alignment: .leading, spacing: 22) {
                        if !store.error.isEmpty {
                            ConsoleInset {
                                Label(store.error, systemImage: "exclamationmark.triangle.fill")
                                    .foregroundStyle(.orange)
                                    .textSelection(.enabled)
                            }
                        }
                        if !store.consoleDataError.isEmpty {
                            ConsoleInset {
                                Label("只读数据采集提示：\(store.consoleDataError)", systemImage: "info.circle")
                                    .font(.callout)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        selectedPage
                    }
                    .padding(24)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .id(store.page)

                Divider()

                HStack(spacing: 8) {
                    Image(systemName: store.healthy ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                        .foregroundStyle(store.healthy ? Color.green : Color.orange)
                    Text(store.message.isEmpty ? "状态已同步" : store.message)
                        .lineLimit(1)
                    Spacer()
                    Text(local.map { "最近采样  \($0.time)" } ?? "等待采样")
                        .monospacedDigit()
                }
                .font(.caption)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 20)
                .frame(height: 34)
                .background(Color(nsColor: .windowBackgroundColor))
            }
        }
        .frame(minWidth: 920, idealWidth: 1100, minHeight: 600, idealHeight: 700)
        .background(Color(nsColor: .windowBackgroundColor))
        .preferredColorScheme(appearance == "dark" ? .dark : appearance == "light" ? .light : nil)
        .alert("重启" + (restartTarget == "desktop" ? "桌面助手" : "终端 MCP") + "？", isPresented: $showingRestartAlert) {
            Button("取消", role: .cancel) {}
            Button("重启", role: .destructive) { store.refresh(restartTarget) }
        } message: {
            Text("仅操作本机。检测到正在处理的请求时将取消重启。")
        }
    }
}
