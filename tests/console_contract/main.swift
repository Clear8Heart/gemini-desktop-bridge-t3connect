import Foundation

// Exercise the actual wire contract without starting NSApplication or any service.
let pages = NavSection.allCases.flatMap(\.pages)
precondition(NavSection.allCases.count == 5 && pages.count == 16 && Set(pages) == Set(Page.allCases))
let decoder = JSONDecoder()
func load<T: Decodable>(_ type: T.Type, _ index: Int) throws -> T {
    let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[index]))
    return try decoder.decode(type, from: data)
}

do {
    let empty = try load(ConsoleDataBundle.self, 1)
    let bundle = try load(ConsoleDataBundle.self, 2)
    let detail = try load(TaskDetail.self, 3)
    precondition(empty.tasks.isEmpty && bundle.tasks.count == 2)
    precondition(bundle.tasks.contains { $0.id == detail.id } && detail.found)
    precondition(bundle.permissions.first { $0.id == "folder_access" }?.status == "待验证")
    print("Console wire contract OK, 5 sections, 16 pages, empty and populated states")
} catch {
    print("Cannot decode console fixture", error)
    exit(1)
}
