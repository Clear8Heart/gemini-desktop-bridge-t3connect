import Foundation

struct HostLauncherProfile: Codable {
    let usesNativeLauncher: Bool
    let nativeLauncherPath: String?
    let geminiLaunchdLabel: String?
    let daemonLaunchdLabel: String
    let deepLinkTransport: String

    enum CodingKeys: String, CodingKey {
        case usesNativeLauncher = "uses_native_launcher"
        case nativeLauncherPath = "native_launcher_path"
        case geminiLaunchdLabel = "gemini_launchd_label"
        case daemonLaunchdLabel = "daemon_launchd_label"
        case deepLinkTransport = "deep_link_transport"
    }
}

struct HostSwiftBudgets: Codable {
    let windowUnavailableWaitS: Double
    let rootAXTimeoutS: Double
    let frontmostWaitS: Double
    let daemonRequestDeadlineS: Double
    let walWaitCapS: Double
    let windowLeaseBaseMs: Int
    let windowLeaseUnfinishedMs: Int
    let allowPreemptBudgetS: Double
    let idleParkFloorS: Double
    let idleParkSettleGraceS: Double
    let confirmationTrackedOnly: Bool
    let confirmationRetryDelaysS: [Double]
    let composerCaptureWaitS: Double
    let composerSubmissionUnconfirmedS: Double
    let sidebarMaxStepTimeoutS: Double
    let replyWindowUnavailableWaitS: Double
    let replyRowLimit: Int

    enum CodingKeys: String, CodingKey {
        case windowUnavailableWaitS = "window_unavailable_wait_s"
        case rootAXTimeoutS = "root_ax_timeout_s"
        case frontmostWaitS = "frontmost_wait_s"
        case daemonRequestDeadlineS = "daemon_request_deadline_s"
        case walWaitCapS = "wal_wait_cap_s"
        case windowLeaseBaseMs = "window_lease_base_ms"
        case windowLeaseUnfinishedMs = "window_lease_unfinished_ms"
        case allowPreemptBudgetS = "allow_preempt_budget_s"
        case idleParkFloorS = "idle_park_floor_s"
        case idleParkSettleGraceS = "idle_park_settle_grace_s"
        case confirmationTrackedOnly = "confirmation_tracked_only"
        case confirmationRetryDelaysS = "confirmation_retry_delays_s"
        case composerCaptureWaitS = "composer_capture_wait_s"
        case composerSubmissionUnconfirmedS = "composer_submission_unconfirmed_s"
        case sidebarMaxStepTimeoutS = "sidebar_max_step_timeout_s"
        case replyWindowUnavailableWaitS = "reply_window_unavailable_wait_s"
        case replyRowLimit = "reply_row_limit"
    }
}

struct HostRuntimeProfile: Codable {
    let schemaVersion: Int
    let host: String
    let role: String
    let expectedArch: String
    let runtimeKind: String
    let launcher: HostLauncherProfile
    let swiftBudgets: HostSwiftBudgets

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case host
        case role
        case expectedArch = "expected_arch"
        case runtimeKind = "runtime_kind"
        case launcher
        case swiftBudgets = "swift_budgets"
    }

    var usesNativeLauncher: Bool { launcher.usesNativeLauncher }

    static func defaultForCurrentMachine() -> HostRuntimeProfile {
        let launcherURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("bin/launch-gemini-native")
        let isHackintosh = FileManager.default.isExecutableFile(atPath: launcherURL.path)
        if isHackintosh {
            return HostRuntimeProfile(
                schemaVersion: 1,
                host: "win-mac",
                role: "hackintosh_compat_source_of_truth",
                expectedArch: "x86_64",
                runtimeKind: "maclator",
                launcher: HostLauncherProfile(
                    usesNativeLauncher: true,
                    nativeLauncherPath: "~/bin/launch-gemini-native",
                    geminiLaunchdLabel: "local.gemini.native",
                    daemonLaunchdLabel: "local.gemini-desktop-bridge.native",
                    deepLinkTransport: "ax_sidebar_only"
                ),
                swiftBudgets: HostSwiftBudgets(
                    windowUnavailableWaitS: 60.0,
                    rootAXTimeoutS: 8.0,
                    frontmostWaitS: 8.0,
                    daemonRequestDeadlineS: 25.0,
                    walWaitCapS: 3.5,
                    windowLeaseBaseMs: 26000,
                    windowLeaseUnfinishedMs: 35000,
                    allowPreemptBudgetS: 22.0,
                    idleParkFloorS: 300.0,
                    idleParkSettleGraceS: 25.0,
                    confirmationTrackedOnly: true,
                    confirmationRetryDelaysS: [1.5, 2.5, 4.0, 6.0, 8.0],
                    composerCaptureWaitS: 20.0,
                    composerSubmissionUnconfirmedS: 15.0,
                    sidebarMaxStepTimeoutS: 2.5,
                    replyWindowUnavailableWaitS: 10.0,
                    replyRowLimit: 24
                )
            )
        }
        return HostRuntimeProfile(
            schemaVersion: 1,
            host: "native-arm64",
            role: "shared_source_of_truth",
            expectedArch: "arm64",
            runtimeKind: "native",
            launcher: HostLauncherProfile(
                usesNativeLauncher: false,
                nativeLauncherPath: nil,
                geminiLaunchdLabel: nil,
                daemonLaunchdLabel: "local.gemini-desktop-bridge.allow",
                deepLinkTransport: "application_url"
            ),
            swiftBudgets: HostSwiftBudgets(
                windowUnavailableWaitS: 25.0,
                rootAXTimeoutS: 1.3,
                frontmostWaitS: 4.0,
                daemonRequestDeadlineS: 12.0,
                walWaitCapS: 1.5,
                windowLeaseBaseMs: 6000,
                windowLeaseUnfinishedMs: 12000,
                allowPreemptBudgetS: 8.0,
                idleParkFloorS: 180.0,
                idleParkSettleGraceS: 8.0,
                confirmationTrackedOnly: false,
                confirmationRetryDelaysS: [0.5, 1.0, 2.0, 4.0, 6.0],
                composerCaptureWaitS: 4.0,
                composerSubmissionUnconfirmedS: 6.0,
                sidebarMaxStepTimeoutS: 0.7,
                replyWindowUnavailableWaitS: 2.5,
                replyRowLimit: 24
            )
        )
    }

    static func loadStrict(from path: String) -> HostRuntimeProfile {
        let url = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        guard let data = try? Data(contentsOf: url),
              let profile = try? JSONDecoder().decode(HostRuntimeProfile.self, from: data) else {
            fatalError("[HostProfile] Failed to load or decode profile at \(path)")
        }
        guard profile.schemaVersion == 1 else {
            fatalError("[HostProfile] Unsupported schema_version=\(profile.schemaVersion) at \(path)")
        }
        #if arch(x86_64)
        let currentArch = "x86_64"
        #elseif arch(arm64)
        let currentArch = "arm64"
        #else
        let currentArch = "unknown"
        #endif
        guard profile.expectedArch == currentArch else {
            fatalError("[HostProfile] Arch mismatch: profile expects \(profile.expectedArch), host is \(currentArch)")
        }
        return profile
    }

    static let current: HostRuntimeProfile = {
        if let explicitPath = ProcessInfo.processInfo.environment["GEMINI_BRIDGE_HOST_PROFILE"],
           !explicitPath.isEmpty {
            return loadStrict(from: explicitPath)
        }
        return defaultForCurrentMachine()
    }()
}
