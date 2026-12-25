import Darwin
import Foundation
import MachO

enum TerminalHostExitCode {
    static let usage: Int32 = 64
    static let osError: Int32 = 71
    static let config: Int32 = 78
}

enum TerminalHostError: Error, CustomStringConvertible {
    case usage(String)
    case configuration(String)
    case launchFailed(String)

    var exitCode: Int32 {
        switch self {
        case .usage:
            return TerminalHostExitCode.usage
        case .configuration:
            return TerminalHostExitCode.config
        case .launchFailed:
            return TerminalHostExitCode.osError
        }
    }

    var description: String {
        switch self {
        case .usage(let detail), .configuration(let detail), .launchFailed(let detail):
            return detail
        }
    }
}

enum TerminalHostAction {
    case help
    case version
    case describe(verifyLayout: Bool)
    case run
}

struct TerminalHostOptions {
    var action: TerminalHostAction = .run
    var terminalRootOverride: String?
    var entryOverride: String?
    var workingDirectoryOverride: String?
    var pidFileOverride: String?
    var shutdownGraceMs: Int?
    var passthroughArguments: [String] = []

    static func parse(arguments: [String]) throws -> TerminalHostOptions {
        var options = TerminalHostOptions()
        var index = 1
        while index < arguments.count {
            let arg = arguments[index]
            if arg == "--" {
                if index + 1 < arguments.count {
                    options.passthroughArguments = Array(arguments[(index + 1)...])
                }
                break
            }
            if arg.hasPrefix("-psn_") {
                index += 1
                continue
            }
            switch arg {
            case "-h", "--help":
                options.action = .help
            case "--version":
                options.action = .version
            case "--describe":
                options.action = .describe(verifyLayout: false)
            case "--verify-layout":
                options.action = .describe(verifyLayout: true)
            case "--terminal-root":
                index += 1
                guard index < arguments.count, !arguments[index].isEmpty else {
                    throw TerminalHostError.usage("Missing value for --terminal-root.")
                }
                options.terminalRootOverride = arguments[index]
            case "--entry":
                index += 1
                guard index < arguments.count, !arguments[index].isEmpty else {
                    throw TerminalHostError.usage("Missing value for --entry.")
                }
                options.entryOverride = arguments[index]
            case "--workdir":
                index += 1
                guard index < arguments.count, !arguments[index].isEmpty else {
                    throw TerminalHostError.usage("Missing value for --workdir.")
                }
                options.workingDirectoryOverride = arguments[index]
            case "--pid-file":
                index += 1
                guard index < arguments.count, !arguments[index].isEmpty else {
                    throw TerminalHostError.usage("Missing value for --pid-file.")
                }
                options.pidFileOverride = arguments[index]
            case "--shutdown-grace-ms":
                index += 1
                guard index < arguments.count, let parsed = Int(arguments[index]), parsed > 0 else {
                    throw TerminalHostError.usage("Invalid positive integer for --shutdown-grace-ms.")
                }
                options.shutdownGraceMs = parsed
            case "--node":
                throw TerminalHostError.configuration(
                    "External --node override is prohibited; Terminal Host executes only its bundled Contents/Helpers/node runtime."
                )
            default:
                if arg.hasPrefix("--node=") {
                    throw TerminalHostError.configuration(
                        "External --node override is prohibited; Terminal Host executes only its bundled Contents/Helpers/node runtime."
                    )
                }
                throw TerminalHostError.usage("Unrecognized option: \(arg)")
            }
            index += 1
        }
        return options
    }

    static var usageText: String {
        return """
        GeminiTerminalHost (io.desktopacp.terminal-host)
        Headless dedicated host for bundled Node execution of src/host.mjs.

        Usage:
          GeminiTerminalHost [options] [-- <host.mjs args...>]

        Options:
          --terminal-root <dir>      Directory containing src/host.mjs (default: GTB_TERMINAL_ROOT or Contents/Resources/terminal)
          --entry <path>             Entry script path relative to terminal-root or absolute (default: src/host.mjs)
          --workdir <dir>            Working directory for child process (default: terminal-root)
          --pid-file <path>          Write supervisor PID file while running (default: GTB_HOST_PID_FILE if set)
          --shutdown-grace-ms <ms>   Grace period before SIGKILL escalation on shutdown (default: 5000)
          --describe                 Print JSON identity and layout diagnostics, then exit 0
          --verify-layout            Validate bundle identity, bundled node, and src/host.mjs, then exit
          --version                  Print bundle version and exit 0
          -h, --help                 Show this help message and exit 0
        """
    }
}

struct TerminalHostLayout {
    static let expectedBundleIdentifier = "io.desktopacp.terminal-host"
    static let defaultVersion = "0.3.0"
    static let defaultEntryRelativePath = "src/host.mjs"
    static let defaultShutdownGraceMs = 5000
    static let forbiddenBundleIdentifiers: Set<String> = [
        "io.desktopacp.bridge-console",
        "local.gemini.desktop.bridge",
        "com.google.gemini",
        "local.gemini.native"
    ]

    let executableURL: URL
    let contentsURL: URL
    let bundleURL: URL
    let infoPlistURL: URL
    let bundleIdentifier: String
    let bundleName: String
    let bundleVersion: String
    let isUIElement: Bool
    let bundledNodeURL: URL
    let terminalRootURL: URL
    let entryScriptURL: URL
    let workingDirectoryURL: URL
    let pidFileURL: URL?
    let shutdownGraceMs: Int
    let passthroughArguments: [String]

    static func currentExecutableURL() throws -> URL {
        var size: UInt32 = 0
        _ = _NSGetExecutablePath(nil, &size)
        guard size > 0 else {
            throw TerminalHostError.configuration("Unable to determine Terminal Host executable path size.")
        }
        var buffer = [CChar](repeating: 0, count: Int(size) + 1)
        guard _NSGetExecutablePath(&buffer, &size) == 0 else {
            throw TerminalHostError.configuration("Unable to read Terminal Host executable path.")
        }
        let rawPath = String(cString: buffer)
        return URL(fileURLWithPath: rawPath).resolvingSymlinksInPath()
    }

    static func isSharedNodePath(_ path: String, homeDirectory: String) -> Bool {
        let systemPrefixes = [
            "/usr/bin/",
            "/usr/local/",
            "/opt/homebrew/",
            "/opt/local/",
            "/nix/",
            "/Library/Frameworks/Node"
        ]
        for prefix in systemPrefixes where path.hasPrefix(prefix) {
            return true
        }
        if !homeDirectory.isEmpty {
            var candidateHomes: [String] = []
            let rawHome = homeDirectory.hasSuffix("/") ? String(homeDirectory.dropLast()) : homeDirectory
            if !rawHome.isEmpty {
                candidateHomes.append(rawHome)
            }
            let resolvedHome = URL(fileURLWithPath: homeDirectory).resolvingSymlinksInPath().path
            let trimmedResolved = resolvedHome.hasSuffix("/") ? String(resolvedHome.dropLast()) : resolvedHome
            if !trimmedResolved.isEmpty && !candidateHomes.contains(trimmedResolved) {
                candidateHomes.append(trimmedResolved)
            }
            let relSubpaths = [
                "/.local/bin/",
                "/.nvm/",
                "/.volta/",
                "/.fnm/",
                "/.asdf/",
                "/.nodenv/",
                "/Library/pnpm/"
            ]
            for homeBase in candidateHomes {
                for rel in relSubpaths where path.hasPrefix(homeBase + rel) {
                    return true
                }
            }
        }
        return false
    }

    static func resolve(
        options: TerminalHostOptions,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        executableURL overrideExecutableURL: URL? = nil
    ) throws -> TerminalHostLayout {
        let execURL = try (overrideExecutableURL ?? currentExecutableURL()).resolvingSymlinksInPath()
        let macOSDir = execURL.deletingLastPathComponent()
        let contentsDir = macOSDir.deletingLastPathComponent()
        let bundleDir = contentsDir.deletingLastPathComponent()

        guard macOSDir.lastPathComponent == "MacOS",
              contentsDir.lastPathComponent == "Contents",
              bundleDir.pathExtension == "app" else {
            throw TerminalHostError.configuration(
                "Terminal Host must run from inside a dedicated .app bundle (Contents/MacOS/GeminiTerminalHost); got \(execURL.path)."
            )
        }

        let infoURL = contentsDir.appendingPathComponent("Info.plist", isDirectory: false)
        guard let plistData = try? Data(contentsOf: infoURL),
              let rawPlist = try? PropertyListSerialization.propertyList(from: plistData, options: [], format: nil),
              let info = rawPlist as? [String: Any] else {
            throw TerminalHostError.configuration("Missing or unreadable bundle Info.plist at \(infoURL.path).")
        }

        let bundleID = (info["CFBundleIdentifier"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if bundleID.isEmpty || forbiddenBundleIdentifiers.contains(bundleID) || bundleID != expectedBundleIdentifier {
            throw TerminalHostError.configuration(
                "Invalid CFBundleIdentifier '\(bundleID)'; expected dedicated identity '\(expectedBundleIdentifier)'."
            )
        }

        let uiElement = (info["LSUIElement"] as? Bool) ?? false
        let backgroundOnly = (info["LSBackgroundOnly"] as? Bool) ?? false
        guard uiElement || backgroundOnly else {
            throw TerminalHostError.configuration(
                "Bundle Info.plist must mark Terminal Host headless (LSUIElement=true) to avoid Dock and menu bar UI."
            )
        }

        let bundleName = (info["CFBundleName"] as? String) ?? "Gemini Terminal Host"
        let shortVersion = (info["CFBundleShortVersionString"] as? String) ?? defaultVersion
        let bundledNode = contentsDir.appendingPathComponent("Helpers/node", isDirectory: false)

        let rawTermRoot: String
        if let cliRoot = options.terminalRootOverride {
            rawTermRoot = (cliRoot as NSString).expandingTildeInPath
        } else if let envRoot = environment["GTB_TERMINAL_ROOT"], !envRoot.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            rawTermRoot = (envRoot as NSString).expandingTildeInPath
        } else {
            rawTermRoot = contentsDir.appendingPathComponent("Resources/terminal", isDirectory: true).path
        }
        let terminalRootURL = URL(fileURLWithPath: rawTermRoot, isDirectory: true).standardizedFileURL

        let entryRaw = options.entryOverride ?? defaultEntryRelativePath
        let expandedEntry = (entryRaw as NSString).expandingTildeInPath
        let entryURL: URL
        if expandedEntry.hasPrefix("/") {
            entryURL = URL(fileURLWithPath: expandedEntry, isDirectory: false).standardizedFileURL
        } else {
            entryURL = terminalRootURL.appendingPathComponent(expandedEntry, isDirectory: false).standardizedFileURL
        }

        let workdirURL: URL
        if let rawWorkdir = options.workingDirectoryOverride {
            let expanded = (rawWorkdir as NSString).expandingTildeInPath
            workdirURL = URL(fileURLWithPath: expanded, isDirectory: true).standardizedFileURL
        } else {
            workdirURL = terminalRootURL
        }

        let pidFileRaw = options.pidFileOverride ?? environment["GTB_HOST_PID_FILE"]
        let pidFileURL: URL?
        if let pidFileRaw = pidFileRaw?.trimmingCharacters(in: .whitespacesAndNewlines), !pidFileRaw.isEmpty {
            let expanded = (pidFileRaw as NSString).expandingTildeInPath
            pidFileURL = URL(fileURLWithPath: expanded, isDirectory: false).standardizedFileURL
        } else {
            pidFileURL = nil
        }

        let envGrace = environment["GTB_SHUTDOWN_GRACE_MS"].flatMap { Int($0) }
        let rawGrace = options.shutdownGraceMs ?? envGrace ?? defaultShutdownGraceMs
        let clampedGrace = min(max(rawGrace, 50), 60000)

        return TerminalHostLayout(
            executableURL: execURL,
            contentsURL: contentsDir,
            bundleURL: bundleDir,
            infoPlistURL: infoURL,
            bundleIdentifier: bundleID,
            bundleName: bundleName,
            bundleVersion: shortVersion,
            isUIElement: uiElement,
            bundledNodeURL: bundledNode,
            terminalRootURL: terminalRootURL,
            entryScriptURL: entryURL,
            workingDirectoryURL: workdirURL,
            pidFileURL: pidFileURL,
            shutdownGraceMs: clampedGrace,
            passthroughArguments: options.passthroughArguments
        )
    }

    func validateBundledNode(homeDirectory: String = FileManager.default.homeDirectoryForCurrentUser.path) throws {
        let fm = FileManager.default
        guard let attrs = try? fm.attributesOfItem(atPath: bundledNodeURL.path),
              let fileType = attrs[.type] as? FileAttributeType else {
            throw TerminalHostError.configuration(
                "Bundled Node runtime missing at \(bundledNodeURL.path)."
            )
        }
        if fileType == .typeSymbolicLink {
            throw TerminalHostError.configuration(
                "Bundled Node at \(bundledNodeURL.path) must be a standalone regular file, not a symbolic link."
            )
        }
        guard fileType == .typeRegular else {
            throw TerminalHostError.configuration(
                "Bundled Node at \(bundledNodeURL.path) is not a regular executable file."
            )
        }
        guard fm.isExecutableFile(atPath: bundledNodeURL.path) else {
            throw TerminalHostError.configuration(
                "Bundled Node at \(bundledNodeURL.path) is not executable."
            )
        }

        let resolvedNodePath = bundledNodeURL.resolvingSymlinksInPath().path
        let resolvedHelpersPrefix = contentsURL.resolvingSymlinksInPath().appendingPathComponent("Helpers", isDirectory: true).path + "/"
        guard resolvedNodePath.hasPrefix(resolvedHelpersPrefix) else {
            throw TerminalHostError.configuration(
                "Bundled Node path \(resolvedNodePath) escapes bundle Helpers directory \(resolvedHelpersPrefix)."
            )
        }
        if Self.isSharedNodePath(resolvedNodePath, homeDirectory: homeDirectory) {
            throw TerminalHostError.configuration(
                "Refusing shared Node path \(resolvedNodePath); Terminal Host requires an isolated bundled Node binary."
            )
        }
    }

    func validateRuntimeTargets() throws {
        try validateBundledNode()
        let fm = FileManager.default
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: terminalRootURL.path, isDirectory: &isDir), isDir.boolValue else {
            throw TerminalHostError.configuration(
                "Terminal runtime directory does not exist: \(terminalRootURL.path)"
            )
        }
        var workdirIsDir: ObjCBool = false
        guard fm.fileExists(atPath: workingDirectoryURL.path, isDirectory: &workdirIsDir), workdirIsDir.boolValue else {
            throw TerminalHostError.configuration(
                "Working directory does not exist: \(workingDirectoryURL.path)"
            )
        }
        var entryIsDir: ObjCBool = false
        guard fm.fileExists(atPath: entryScriptURL.path, isDirectory: &entryIsDir), !entryIsDir.boolValue else {
            throw TerminalHostError.configuration(
                "Entry script does not exist or is a directory: \(entryScriptURL.path)"
            )
        }
        guard fm.isReadableFile(atPath: entryScriptURL.path) else {
            throw TerminalHostError.configuration(
                "Entry script is not readable: \(entryScriptURL.path)"
            )
        }
    }

    func describeJSON() -> [String: Any] {
        let fm = FileManager.default
        let nodeValid: Bool
        let nodeError: String?
        do {
            try validateBundledNode()
            nodeValid = true
            nodeError = nil
        } catch {
            nodeValid = false
            nodeError = String(describing: error)
        }
        var entryIsDir: ObjCBool = false
        let entryExists = fm.fileExists(atPath: entryScriptURL.path, isDirectory: &entryIsDir) && !entryIsDir.boolValue
        var payload: [String: Any] = [
            "bundleIdentifier": bundleIdentifier,
            "bundleName": bundleName,
            "bundleVersion": bundleVersion,
            "bundlePath": bundleURL.path,
            "hostExecutable": executableURL.path,
            "bundledNode": bundledNodeURL.path,
            "bundledNodeValid": nodeValid,
            "terminalRoot": terminalRootURL.path,
            "entryScript": entryScriptURL.path,
            "entryScriptExists": entryExists,
            "workingDirectory": workingDirectoryURL.path,
            "headlessUIElement": isUIElement,
            "shutdownGraceMs": shutdownGraceMs
        ]
        if let nodeError = nodeError {
            payload["bundledNodeError"] = nodeError
        }
        if let pidFileURL = pidFileURL {
            payload["pidFile"] = pidFileURL.path
        }
        return payload
    }
}
