import AppKit
import SwiftUI

private struct Membership: Decodable, Sendable {
    let name, address, fingerprint, roster: String
    let members: [String]
    let expected_count: Int
    let enabled: Bool
}

private enum MembershipCommand {
    static func run(_ arguments: [String]) throws -> Membership? {
        guard let resources = Bundle.main.resourceURL else { throw CocoaError(.fileNoSuchFile) }
        let command = Process(), output = Pipe()
        command.executableURL = resources.appendingPathComponent("python/bin/python3")
        command.arguments = ["-E", "-s", "-B", resources.appendingPathComponent("bridge/api_setup.py").path, "--json"] + arguments
        command.standardInput = FileHandle.nullDevice
        command.standardError = output
        command.standardOutput = output
        try command.run()
        let bytes = output.fileHandleForReading.readDataToEndOfFile()
        command.waitUntilExit()
        guard command.terminationStatus == 0 else {
            let text = String(decoding: bytes, as: UTF8.self)
            let failures = [("Stop the API", "请先停止本机 API，再修改成员名单。"),
                            ("Reconcile outstanding", "请先核对未结束任务和待确认的提交。"),
                            ("fingerprint mismatch", "公钥证书指纹不匹配，请重新核对。"),
                            ("IPv4", "请输入 Tailscale IPv4 地址，单机可用 127.0.0.1。"),
                            ("Invalid node name", "节点名须以字母或数字开头，只能使用英文、数字、点、短横线或下划线。")]
            let reason = failures.first { text.contains($0.0) }?.1 ?? "未能保存节点配置，请核对节点名、配对地址和证书。"
            throw NSError(domain: "Bridge", code: 1, userInfo: [NSLocalizedDescriptionKey: reason])
        }
        return try JSONDecoder().decode(Membership?.self, from: bytes)
    }
}

@MainActor struct MembershipEditor: View {
    @ObservedObject var store: Store
    @State private var saved: Membership?
    @State private var loaded = false
    @State private var busy = false
    @State private var count = "1"
    @State private var address = "127.0.0.1"
    @State private var peer = ""
    @State private var peerAddress = ""
    @State private var fingerprint = ""
    @State private var certificate: URL?
    @State private var allowManagement = false
    @State private var error = ""
    @State private var pendingRemoval: String?
    @State private var confirmResize = false

    private var number: Int? { Int(count.trimmingCharacters(in: .whitespaces)) }
    private var changed: Bool { number != saved?.expected_count || address != saved?.address }
    private var locked: Bool { busy || !loaded || store.api?.listening == true }

    private func run(_ args: [String]) {
        guard !busy else { return }
        busy = true
        error = ""
        Task { @MainActor in
            let result = await Task.detached(priority: .utility) {
                Result { try MembershipCommand.run(args) }
            }.value
            busy = false
            switch result {
            case .success(let info):
                saved = info
                loaded = true
                count = String(info?.expected_count ?? 1)
                address = info?.address ?? "127.0.0.1"
                if args.first == "pair" {
                    peer = ""; peerAddress = ""; fingerprint = ""; certificate = nil; allowManagement = false
                }
                if args.first != "show" { store.refreshConsoleDataOnly() }
            case .failure(let failure): error = failure.localizedDescription
            }
        }
    }

    private func applyCount() {
        guard let n = number, n > 0 else { return }
        if saved != nil {
            run(["resize", "--count", String(n), "--address", address])
        } else if let host = store.localName {
            run(["init", host, address, "--count", String(n)])
        }
    }

    var body: some View {
        ConsoleCard("节点数量与配对", subtitle: "总数包含本机。调整成员前请先让所有节点完成任务并停止 API 服务。") {
            HStack {
                Text("节点总数")
                TextField("台数", text: $count).frame(width: 64).disabled(locked)
                if let n = number, n > 0 {
                    Text("需 \(n / 2 + 1) 票 · 最多允许 \((n - 1) / 2) 台离线").foregroundColor(.secondary)
                } else { Text("请输入正整数").foregroundColor(.red) }
                Spacer()
                Button("重新读取") { run(["show"]) }.disabled(busy)
            }
            HStack {
                Text(saved?.name ?? store.localName ?? "等待本机身份")
                TextField("本机 Tailscale IPv4", text: $address).disabled(locked)
                Button(saved == nil ? "创建本机身份" : "设置节点数量") { confirmResize = true }
                    .disabled(locked || !changed || (number ?? 0) <= 0 || (saved == nil && store.localName == nil))
            }
            if store.api?.listening == true { Text("API 正在运行，成员设置只读。暂停接单后仍需等待已有任务结束并停止 API。").font(.caption) }
            if let info = saved { details(info) }
            if !error.isEmpty { Text(error).foregroundColor(.red) }
            if busy { ProgressView().controlSize(.small) }
        }
        .onAppear { if !loaded { run(["show"]) } }
        .alert("确认设置 \(number ?? 0) 台节点？", isPresented: $confirmResize) {
            Button("保存") { applyCount() }
            Button("取消",role: .cancel) {}
        } message: { Text("只修改本机的配对配置，不会删除节点或启动后台服务。完成配对后请核对各机的名单指纹。") }
        .alert("移除节点？", isPresented: Binding(get: { pendingRemoval != nil }, set: { if !$0 { pendingRemoval = nil } }), presenting: pendingRemoval) { name in
            Button("移除",role: .destructive) { run(["remove",name]) }
            Button("取消",role: .cancel) {}
        } message: { name in Text("从本机名单中移除 \(name) 及其管理授权，保留历史记录和公钥证书。") }
    }

    @ViewBuilder private func details(_ info: Membership) -> some View {
        let delta = info.expected_count - info.members.count
        Divider()
        HStack {
            Text("已登记 \(info.members.count) / \(info.expected_count) 台").fontWeight(.medium)
            if delta > 0 { Text("还需配对 \(delta) 台") }
            if delta < 0 { Text("请选择移除 \(-delta) 台设备") }
            Spacer()
            if info.enabled { Text("已生成启动配置").foregroundColor(.secondary) }
            else { Button("生成启动配置") { run(["prepare"]) }.disabled(locked || changed || delta != 0) }
        }
        ForEach(info.members, id: \.self) { name in
            HStack {
                Text(name)
                Spacer()
                if name == info.name { Text("本机").foregroundColor(.secondary) }
                else if !info.enabled { Button("移除…") { pendingRemoval = name }.disabled(locked) }
            }
        }
        DisclosureGroup("公钥证书与名单指纹") {
            Text("本机 SHA-256    \(info.fingerprint)\n名单 SHA-256    \(info.roster)")
                .font(.system(.caption, design: .monospaced)).textSelection(.enabled)
            Button("在访达中显示本机公钥证书") {
                NSWorkspace.shared.activateFileViewerSelecting([Probe.support.appendingPathComponent("api-v3/\(info.name).pem")])
            }
        }
        if !info.enabled && delta > 0 {
            HStack { TextField("对方节点名",text: $peer); TextField("对方 Tailscale IPv4",text: $peerAddress) }
            TextField("通过独立渠道核对的公钥 SHA-256",text: $fingerprint)
            Toggle("允许该节点管理本机接单设置",isOn:$allowManagement)
            HStack {
                Button(certificate?.lastPathComponent ?? "选择对方公钥证书…") {
                    let panel = NSOpenPanel()
                    panel.allowsMultipleSelection = false
                    if panel.runModal() == .OK { certificate = panel.url }
                }
                Spacer()
                Button("配对") {
                    guard let url = certificate else { return }
                    run(["pair",peer,peerAddress,url.path,"--fingerprint",fingerprint] + (allowManagement ? ["--allow-management"] : []))
                }.disabled(locked || changed || peer.isEmpty || peerAddress.isEmpty || certificate == nil || fingerprint.count != 64)
            }
        }
    }
}
