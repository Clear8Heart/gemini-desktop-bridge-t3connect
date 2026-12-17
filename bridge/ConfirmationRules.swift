import AppKit
import ApplicationServices

struct ConfirmationRules {
    static let failedTurnID = "chat.failedTurnErrorView"
    private static let allowShortcut = "，键盘快捷键为 Command Return"
    private static let allowShortcuts = [
        allowShortcut,
        "，键盘快捷键为 Shift Command Return",
        "，键盘快捷键为 Option Command Return",
        ", keyboard shortcut Command Return",
        ", keyboard shortcut is Command Return",
        ", keyboard shortcut Shift Command Return",
        ", keyboard shortcut is Shift Command Return",
        ", keyboard shortcut Option Command Return",
        ", keyboard shortcut is Option Command Return",
    ]
    private static let defaultAllow = "允许" + allowShortcut
    private static let allowLabels = ["允许", "允許", "Allow"]
    private static let proceedLabels = ["继续", "繼續", "Continue", "Resume"]
    private static let alwaysAllowLabels = [
        "Always allow", "Always Allow", "Allow always", "Allow Always",
        "Always allow this tool", "Allow always for this tool",
        "始终允许", "一律允許", "始终允许此工具", "一律允許此工具",
    ]
    private static let allowForChatLabels = ["Allow for this chat", "Allow in this chat", "允许在此对话中使用", "允許在此對話中使用"]
    private static let allowOnceLabels = ["Allow once", "Allow Once", "允许一次", "允許一次"]
    private static let splitDropdownLabels = ["更多授权选项", "更多授權選項", "More authorization options"]
    private static let denyCardLabels = [
        "不允许", "不允許", "Don't Allow", "Don’t Allow", "Deny",
        "拒绝", "拒絕", "Decline",
        "取消", "Cancel",
        "不用了", "No thanks",
        "以后再说", "以後再說", "Not now",
    ]
    private static let fullAccessSheetMarkers = [
        "要允许 Gemini 使用此 Mac 上的所有文件和文件夹吗？",
        "Let Gemini use all files and folders on this Mac?",
        "允许 Gemini 在此对话中访问网络吗？",
        "Allow Gemini to use network access for this chat?",
        "选择“始终允许”，即可让 Gemini 对此应用执行操作，而无需再次询问。",
        "Select “Always allow” to let Gemini take action on this app without asking again.",
    ]
    private static let sensitiveCardExclusionTerms = [
        "Google 钱包", "Google Wallet", "选购商品", "帮你选购",
        "confirm purchase", "确认最终购买", "自动购买",
        "年龄验证", "Age verification",
    ]

    var allow = Self.defaultAllow
    var proceed = "继续，键盘快捷键为 Command Return"
    var attention = "需要注意"
    var retrySeconds: TimeInterval = 1.5
    var switchSeconds: TimeInterval = 2.5
    var postSwitchConfirmSeconds: TimeInterval = 1.2
    var heartbeatTicks = 300
    var virtualDisplayName = ""
    var virtualDisplayWidth: CGFloat = 1440
    var virtualDisplayHeight: CGFloat = 900
    var virtualDisplayYieldSeconds: TimeInterval = 180
    var idleParkEnabled = false
    var idleParkCooldownSeconds: TimeInterval = 30
    var idleParkConversationID = ""

    init(configuration: String = "") {
        for line in configuration.split(whereSeparator: \.isNewline) {
            let parts = line.split(separator: "=", maxSplits: 1).map { $0.trimmingCharacters(in: .whitespaces) }
            guard parts.count == 2, !parts[1].isEmpty else { continue }
            switch parts[0] {
            case "ALLOW_NEEDLE": allow = parts[1]
            case "CONTINUE_NEEDLE": proceed = parts[1]
            case "FLAG_NEEDLE": attention = parts[1]
            case "SESSION_RETRY_SEC":
                if let value = Int(parts[1]), value > 0 { retrySeconds = TimeInterval(value) }
            case "SWITCH_WAIT_MS":
                if let value = Int(parts[1]), value >= 0 { switchSeconds = TimeInterval(value) / 1000 }
            case "HEARTBEAT_TICKS":
                if let value = Int(parts[1]), value > 0 { heartbeatTicks = value }
            case "VIRTUAL_DISPLAY_NAME":
                virtualDisplayName = parts[1]
            case "VIRTUAL_DISPLAY_WIDTH":
                if let value = Int(parts[1]), value >= 800 { virtualDisplayWidth = CGFloat(value) }
            case "VIRTUAL_DISPLAY_HEIGHT":
                if let value = Int(parts[1]), value >= 600 { virtualDisplayHeight = CGFloat(value) }
            case "VIRTUAL_DISPLAY_YIELD_SEC":
                if let value = Int(parts[1]), value >= 0 { virtualDisplayYieldSeconds = TimeInterval(value) }
            case "IDLE_PARK_ENABLED":
                idleParkEnabled = ["1", "true", "yes", "on"].contains(parts[1].lowercased())
            case "IDLE_PARK_COOLDOWN_SEC":
                if let value = Int(parts[1]), value >= 5 { idleParkCooldownSeconds = TimeInterval(value) }
            case "IDLE_PARK_CONVERSATION_ID":
                idleParkConversationID = parts[1]
            default: break
            }
        }
    }

    private static func matchesLabeledButton(name: String, identifier: String, labels: [String],
                                             requireShortcut: Bool = false,
                                             allowPrefix: Bool = false) -> Bool {
        let lowerID = identifier.lowercased()
        let lowerName = name.lowercased()
        let idAllowed = lowerID.isEmpty ||
            lowerID.contains("allow") ||
            lowerID.contains("always") ||
            lowerID.contains("confirm") ||
            lowerID.contains("permission") ||
            lowerID.contains("continue") ||
            lowerID.contains("proceed") ||
            lowerID.contains("consent") ||
            lowerID.contains("approve") ||
            lowerID.contains("guardian") ||
            lowerID.contains("resume") ||
            lowerID.hasPrefix("tab_stop_") && (
                labels.contains { lowerID == "tab_stop_" + $0.lowercased() || lowerID.hasPrefix("tab_stop_" + $0.lowercased()) }
            )
        guard idAllowed else { return false }
        for label in labels {
            let lowerLabel = label.lowercased()
            if !requireShortcut {
                if lowerName == lowerLabel { return true }
                if allowPrefix && lowerName.hasPrefix(lowerLabel) { return true }
            }
            if allowShortcuts.contains(where: { lowerName == lowerLabel + $0.lowercased() }) {
                return true
            }
        }
        return false
    }

    static func actionPriority(_ action: String) -> Int {
        switch action {
        case "始终允许": return 4
        case "允许在此对话中使用": return 3
        case "允许", "继续", "重试": return 2
        default: return 0
        }
    }

    func isAllowOnceAnchor(title: String, description: String, identifier: String, enabled: Bool?) -> Bool {
        guard allow == Self.defaultAllow, enabled == true else { return false }
        let name = (title.isEmpty ? description : title).trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = description.trimmingCharacters(in: .whitespacesAndNewlines)
        return Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.allowOnceLabels)
            || (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.allowOnceLabels))
    }

    func isSplitDropdownButton(title: String, description: String, identifier: String, enabled: Bool?) -> Bool {
        guard allow == Self.defaultAllow, enabled == true else { return false }
        let lowerID = identifier.lowercased()
        let idAllowed = lowerID.isEmpty ||
            lowerID.contains("allow") ||
            lowerID.contains("consent") ||
            lowerID.contains("confirm") ||
            lowerID.contains("permission") ||
            lowerID.contains("split") ||
            lowerID.contains("dropdown") ||
            lowerID.contains("more") ||
            lowerID.contains("option") ||
            lowerID.hasPrefix("tab_stop_")
        guard idAllowed else { return false }
        let candidates = [title, description].map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        return candidates.contains { text in
            !text.isEmpty && Self.splitDropdownLabels.contains { $0.lowercased() == text }
        }
    }

    func isPlainAllowCandidate(title: String, description: String, identifier: String, enabled: Bool?) -> Bool {
        guard allow == Self.defaultAllow, enabled == true else { return false }
        let name = (title.isEmpty ? description : title).trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = description.trimmingCharacters(in: .whitespacesAndNewlines)
        let denied = ["拒绝", "拒絕", "不允许", "不允許", "取消", "删除", "安装", "Don't Allow", "Don’t Allow",
                      "Deny", "Cancel", "Delete", "Install", "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"]
        let isDenied = denied.contains { name.localizedCaseInsensitiveContains($0) || detail.localizedCaseInsensitiveContains($0) }
        guard !isDenied else { return false }
        return Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.allowLabels, requireShortcut: false)
            || (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.allowLabels, requireShortcut: false))
    }

    func isPlainContinueCandidate(title: String, description: String, identifier: String, enabled: Bool?) -> Bool {
        guard proceed == "继续" + Self.allowShortcut, enabled == true else { return false }
        let name = (title.isEmpty ? description : title).trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = description.trimmingCharacters(in: .whitespacesAndNewlines)
        let denied = ["拒绝", "拒絕", "不允许", "不允許", "取消", "删除", "安装", "Don't Allow", "Don’t Allow",
                      "Deny", "Cancel", "Delete", "Install", "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"]
        let isDenied = denied.contains { name.localizedCaseInsensitiveContains($0) || detail.localizedCaseInsensitiveContains($0) }
        guard !isDenied else { return false }
        return Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.proceedLabels, requireShortcut: false)
            || (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.proceedLabels, requireShortcut: false))
    }

    func isWhitelistedFullAccessSheet(titleAndButtonTexts: [String], allTexts: [String]) -> Bool {
        let forbidden = ["退出", "Quit", "删除", "Delete", "重置", "Reset", "注销", "Log out", "切换账号", "Switch account", "密码", "Password"]
        for raw in titleAndButtonTexts {
            if forbidden.contains(where: { raw.localizedCaseInsensitiveContains($0) }) { return false }
        }
        return allTexts.contains { raw in
            Self.fullAccessSheetMarkers.contains { raw.localizedCaseInsensitiveContains($0) }
        }
    }

    func hasSensitiveCardExclusion(texts: [String]) -> Bool {
        texts.contains { raw in
            Self.sensitiveCardExclusionTerms.contains { raw.localizedCaseInsensitiveContains($0) }
        }
    }

    func isDenyCardButton(title: String, description: String, identifier: String) -> Bool {
        let lowerID = identifier.lowercased()
        let idAllowed = lowerID.isEmpty ||
            lowerID.contains("deny") ||
            lowerID.contains("cancel") ||
            lowerID.contains("decline") ||
            lowerID.contains("reject") ||
            lowerID.contains("not_now") ||
            lowerID.contains("dismiss") ||
            lowerID.contains("confirm") ||
            lowerID.contains("permission") ||
            lowerID.contains("consent") ||
            lowerID.hasPrefix("tab_stop_")
        guard idAllowed else { return false }
        let candidates = [title, description].map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        for text in candidates where !text.isEmpty {
            for label in Self.denyCardLabels {
                let lowerLabel = label.lowercased()
                if text == lowerLabel || text.hasPrefix(lowerLabel + "，") || text.hasPrefix(lowerLabel + ",") {
                    return true
                }
            }
        }
        return false
    }

    func action(title: String, description: String, identifier: String, enabled: Bool?) -> String? {
        guard enabled != false else { return nil }
        let name = (title.isEmpty ? description : title).trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = description.trimmingCharacters(in: .whitespacesAndNewlines)
        let denied = ["拒绝", "拒絕", "不允许", "不允許", "取消", "删除", "安装", "Don't Allow", "Don’t Allow",
                      "Deny", "Cancel", "Delete", "Install", "密码", "Password", "Keychain", "钥匙串", "设置", "Settings"]
        let isDenied = denied.contains { name.localizedCaseInsensitiveContains($0) || detail.localizedCaseInsensitiveContains($0) }
        if allow == Self.defaultAllow, enabled == true, !isDenied,
           Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.alwaysAllowLabels, allowPrefix: true) ||
           (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.alwaysAllowLabels, allowPrefix: true)) {
            return "始终允许"
        }
        if allow == Self.defaultAllow, enabled == true, !isDenied,
           Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.allowForChatLabels) ||
           (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.allowForChatLabels)) {
            return "允许在此对话中使用"
        }
        // Gemini 1.156+ removed the "，键盘快捷键为 Command Return" accessibility suffix on permission buttons.
        // Require the shortcut suffix only when AXIdentifier is empty; explicit confirmation IDs (e.g. tab_stop_允许)
        // can match plain "允许" / "Allow" directly.
        let requireAllowShortcut = identifier.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        let standardAllow = allow == Self.defaultAllow && enabled == true && (
            Self.matchesLabeledButton(name: name, identifier: identifier, labels: Self.allowLabels, requireShortcut: requireAllowShortcut) ||
            (!detail.isEmpty && Self.matchesLabeledButton(name: detail, identifier: identifier, labels: Self.allowLabels, requireShortcut: requireAllowShortcut))
        )
        if (name.contains(allow) || detail.contains(allow) || standardAllow), !isDenied {
            return "允许"
        }
        let proceedDenied = denied.contains { detail.localizedCaseInsensitiveContains($0) } || isDenied
        guard enabled == true, !proceedDenied else { return nil }
        if proceed == "继续" + Self.allowShortcut {
            if Self.matchesLabeledButton(name: detail.isEmpty ? name : detail, identifier: identifier,
                                         labels: Self.proceedLabels, requireShortcut: requireAllowShortcut) ||
               (!name.isEmpty && Self.matchesLabeledButton(name: name, identifier: identifier,
                                                           labels: Self.proceedLabels, requireShortcut: requireAllowShortcut)) {
                return "继续"
            }
            return nil
        }
        guard identifier == "tab_stop_继续", detail == proceed || name == proceed else { return nil }
        return "继续"
    }

    func needsAttention(_ description: String) -> Bool {
        if attention == "需要注意", SidebarTaskStatus(description: description) == .attention { return true }
        let text = description.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.hasPrefix("“") || text.hasPrefix("\""),
              let quote = text.lastIndex(where: { $0 == "”" || $0 == "\"" }), quote != text.startIndex else {
            return false
        }
        let suffix = text[text.index(after: quote)...].trimmingCharacters(in: .whitespaces)
        guard suffix.hasPrefix("，") || suffix.hasPrefix(",") else { return false }
        return suffix.dropFirst().trimmingCharacters(in: .whitespaces) == attention
    }

    func needsAttentionOrFailed(_ description: String) -> Bool {
        if needsAttention(description) { return true }
        return SidebarTaskStatus(description: description) == .failed
    }

    private static let retryLabels = ["重试", "重試", "Retry", "Try again"]
    private static let directRetryIDs = [
        "thinking_block_resilience_retry_button",
        "chat.interruptedTurnRetryButton",
        "RESQUE_TURN_ACTION_RETRY",
        "tab_stop_重试",
        "tab_stop_重試",
        "tab_stop_Retry",
        "tab_stop_Try again",
    ]

    func isNativeRetry(identifier: String, title: String, description: String,
                       inFailedTurn: Bool, enabled: Bool?) -> Bool {
        guard enabled != false else { return false }
        if Self.directRetryIDs.contains(identifier) { return true }
        let allowedInFailedTurn = inFailedTurn &&
            (identifier.isEmpty || identifier == Self.failedTurnID || identifier.hasPrefix("tab_stop_"))
        guard allowedInFailedTurn || identifier == Self.failedTurnID else { return false }
        return [title, description].contains { raw in
            let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if Self.retryLabels.contains(text) { return true }
            return Self.retryLabels.contains { label in
                Self.allowShortcuts.contains { text == label + $0 }
            }
        }
    }
}

