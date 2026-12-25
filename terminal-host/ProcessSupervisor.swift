import Darwin
import Foundation

private func terminalHostNoopSignalHandler(_ signo: Int32) {}

final class ProcessSupervisor {
    private static let forwardedSignals: [Int32] = [SIGTERM, SIGINT, SIGHUP, SIGQUIT]
    private static let terminatingSignals: Set<Int32> = [SIGTERM, SIGINT, SIGQUIT]

    private let layout: TerminalHostLayout
    private let queue = DispatchQueue(label: "io.desktopacp.terminal-host.supervisor")
    private var signalSources: [DispatchSourceSignal] = []
    private var graceTimer: DispatchSourceTimer?
    private var childProcess: Process?
    private var childPID: pid_t = 0
    private var childExited = false
    private var shutdownInitiated = false
    private var pendingSignalBeforeLaunch: Int32?
    private var wrotePIDFile = false

    init(layout: TerminalHostLayout) {
        self.layout = layout
    }

    func runAndExit() throws -> Never {
        try layout.validateRuntimeTargets()
        try writePIDFileIfNeeded()
        installSignalHandlers()

        queue.async {
            autoreleasepool {
                self.launchChildOnQueue()
            }
        }

        dispatchMain()
    }

    private func writePIDFileIfNeeded() throws {
        guard let pidFileURL = layout.pidFileURL else { return }
        let parentDir = pidFileURL.deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(at: parentDir, withIntermediateDirectories: true)
            let content = "\(getpid())\n"
            guard let data = content.data(using: .utf8) else {
                throw TerminalHostError.launchFailed("Failed to encode supervisor PID.")
            }
            try data.write(to: pidFileURL, options: .atomic)
            wrotePIDFile = true
        } catch let hostError as TerminalHostError {
            throw hostError
        } catch {
            throw TerminalHostError.launchFailed("Failed to write PID file at \(pidFileURL.path): \(error.localizedDescription)")
        }
    }

    private func cleanupPIDFile() {
        guard wrotePIDFile, let pidFileURL = layout.pidFileURL else { return }
        wrotePIDFile = false
        let expected = String(getpid())
        if let existing = try? String(contentsOf: pidFileURL, encoding: .utf8),
           existing.trimmingCharacters(in: .whitespacesAndNewlines) == expected {
            try? FileManager.default.removeItem(at: pidFileURL)
        }
    }

    private func installSignalHandlers() {
        for sig in Self.forwardedSignals {
            Darwin.signal(sig, terminalHostNoopSignalHandler)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: queue)
            source.setEventHandler { [weak self] in
                autoreleasepool {
                    self?.handleSignalOnQueue(sig)
                }
            }
            source.resume()
            signalSources.append(source)
        }
    }

    private func buildChildEnvironment() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        env["GTB_TERMINAL_HOST_BUNDLE_ID"] = layout.bundleIdentifier
        env["GTB_TERMINAL_HOST_BUNDLE_PATH"] = layout.bundleURL.path
        env["GTB_TERMINAL_HOST_EXECUTABLE"] = layout.executableURL.path
        env["GTB_TERMINAL_HOST_BUNDLED_NODE"] = layout.bundledNodeURL.path
        env["GTB_TERMINAL_HOST_PID"] = String(getpid())
        return env
    }

    private func launchChildOnQueue() {
        if let earlySignal = pendingSignalBeforeLaunch {
            finishAndExitOnQueue(code: 128 + earlySignal)
        }

        let process = Process()
        process.executableURL = layout.bundledNodeURL
        process.arguments = [layout.entryScriptURL.path] + layout.passthroughArguments
        process.currentDirectoryURL = layout.workingDirectoryURL
        process.environment = buildChildEnvironment()
        process.standardInput = FileHandle.standardInput
        process.standardOutput = FileHandle.standardOutput
        process.standardError = FileHandle.standardError

        process.terminationHandler = { [weak self] proc in
            self?.queue.async {
                autoreleasepool {
                    self?.handleChildTerminationOnQueue(proc)
                }
            }
        }

        do {
            try process.run()
            childProcess = process
            childPID = process.processIdentifier
        } catch {
            fputs("GeminiTerminalHost: failed to launch bundled node (\(layout.bundledNodeURL.path)): \(error.localizedDescription)\n", stderr)
            finishAndExitOnQueue(code: TerminalHostExitCode.osError)
        }
    }

    private func handleSignalOnQueue(_ sig: Int32) {
        if childProcess == nil {
            if Self.terminatingSignals.contains(sig) {
                pendingSignalBeforeLaunch = sig
            }
            return
        }

        guard !childExited, childPID > 0 else { return }

        _ = Darwin.kill(childPID, sig)

        guard Self.terminatingSignals.contains(sig) else {
            return
        }

        if !shutdownInitiated {
            shutdownInitiated = true
            armKillEscalationTimerOnQueue()
        }
    }

    private func armKillEscalationTimerOnQueue() {
        graceTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(layout.shutdownGraceMs))
        timer.setEventHandler { [weak self] in
            autoreleasepool {
                guard let self = self, !self.childExited, self.childPID > 0 else { return }
                _ = Darwin.kill(self.childPID, SIGKILL)
            }
        }
        timer.resume()
        graceTimer = timer
    }

    private func handleChildTerminationOnQueue(_ proc: Process) {
        guard !childExited else { return }
        childExited = true

        let code: Int32
        switch proc.terminationReason {
        case .exit:
            code = proc.terminationStatus
        case .uncaughtSignal:
            code = 128 + proc.terminationStatus
        @unknown default:
            code = proc.terminationStatus
        }

        finishAndExitOnQueue(code: code)
    }

    private func finishAndExitOnQueue(code: Int32) -> Never {
        graceTimer?.cancel()
        graceTimer = nil
        for source in signalSources {
            source.cancel()
        }
        signalSources.removeAll()
        cleanupPIDFile()
        fflush(nil)
        Darwin.exit(code)
    }
}
