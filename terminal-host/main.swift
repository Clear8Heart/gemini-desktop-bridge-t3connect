import Darwin
import Foundation

private func emitJSON(_ object: [String: Any]) throws {
    let data = try JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
}

autoreleasepool {
    do {
        let options = try TerminalHostOptions.parse(arguments: CommandLine.arguments)
        switch options.action {
        case .help:
            print(TerminalHostOptions.usageText)
            Darwin.exit(0)
        case .version:
            if let layout = try? TerminalHostLayout.resolve(options: options) {
                print(layout.bundleVersion)
            } else {
                print(TerminalHostLayout.defaultVersion)
            }
            Darwin.exit(0)
        case .describe(let verifyLayout):
            let layout = try TerminalHostLayout.resolve(options: options)
            if verifyLayout {
                try layout.validateRuntimeTargets()
            }
            try emitJSON(layout.describeJSON())
            Darwin.exit(0)
        case .run:
            let layout = try TerminalHostLayout.resolve(options: options)
            let supervisor = ProcessSupervisor(layout: layout)
            try supervisor.runAndExit()
        }
    } catch let hostError as TerminalHostError {
        fputs("GeminiTerminalHost: \(hostError.description)\n", stderr)
        Darwin.exit(hostError.exitCode)
    } catch {
        fputs("GeminiTerminalHost: \(error.localizedDescription)\n", stderr)
        Darwin.exit(TerminalHostExitCode.osError)
    }
}
