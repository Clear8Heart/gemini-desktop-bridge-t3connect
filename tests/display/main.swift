// swiftc -warnings-as-errors bridge/AgentDisplay.swift tests/display/main.swift -o /tmp/gdb-display-test
import Foundation

let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: dir) }
let config = dir.appendingPathComponent("virtual-display.json")
let status = dir.appendingPathComponent("virtual-display-status.json")
var calls: [String] = []
var screens: [[String: Any]] = [["display_id": 42, "name": "Other session"]]
var session = ""
var id = 50
var broken = false
let mock: AgentDisplay.Call = { args in
    let action = args["action"] as! String
    calls.append(action)
    if action == "create" {
        precondition(args["width"] as? Int == 1920 && args["height"] as? Int == 1080)
        session = args["session"] as! String
        id += 1
        let screen: [String: Any] = ["display_id": id, "name": args["name"]!]
        screens.append(screen)
        return try! JSONSerialization.data(withJSONObject: screen)
    }
    precondition(args["session"] as? String == session)
    if action == "list" {
        return broken ? nil : try! JSONSerialization.data(withJSONObject: ["displays": screens])
    }
    precondition(action == "remove" && args["display_id"] as? UInt32 == UInt32(id))
    screens.removeLast()
    return Data()
}
func manager() -> AgentDisplay {
    AgentDisplay(support: dir, call: mock, bounds: { _ in CGRect(x: -1920, y: 0, width: 1920, height: 1080) })
}
var display = manager()
display.refresh(now: 0)
display.refresh(now: 2)
let target = display.target!
precondition(target.lease.id == 51 && calls == ["create", "list"])
var placement = AgentDisplayPlacement()
func move(_ snapshot: AgentDisplayTarget, _ time: Double, on: Bool, main: Bool, active: Bool = false) -> Bool {
    placement.shouldMove(to: snapshot, onVirtual: on, onMain: main, active: active, now: time, yieldSeconds: 180)
}
precondition(!move(target, 1, on: false, main: false))
precondition(move(target, 2, on: false, main: true))
precondition(!move(target, 3, on: true, main: false))
precondition(!move(target, 4, on: false, main: true))
precondition(move(target, 184, on: false, main: true))
display.refresh(now: 48)
precondition(calls.last == "list" && calls.count == 3)
display = manager()
display.refresh(now: 50)
precondition(display.target == target)
broken = true
display.refresh(now: 100)
precondition(display.target == nil && calls.last == "list")
broken = false
screens[1]["name"] = "Different owner"
display.refresh(now: 111)
precondition(display.target == nil && calls.last == "list")
screens.removeLast()
display.refresh(now: 123)
display.refresh(now: 125)
precondition(display.target?.lease.id == 52 && display.target?.lease.session != target.lease.session)
try Data(#"{"return":true}"#.utf8).write(to: config)
display.refresh(now: 127)
let returning = display.target!
precondition(move(returning, 200, on: true, main: false))
precondition(!move(returning, 201, on: true, main: false, active: true))
precondition(!move(returning, 202, on: false, main: true))
try Data(#"{"enabled":false}"#.utf8).write(to: config)
display.refresh(now: 129)
let retiring = display.target!
display.applyReport(retiring, "等待", onDisplay: true, safeToRemove: false)
precondition(!calls.contains("remove"))
display.applyReport(retiring, "移回", onDisplay: false, safeToRemove: true)
display.refresh(now: 131)
let final = try JSONDecoder().decode(AgentDisplayStatus.self, from: Data(contentsOf: status))
precondition(final.displayID == 0 && !final.onDisplay && screens.count == 1)
precondition(calls.filter { $0 == "remove" }.count == 1)
try Data("{".utf8).write(to: config)
display.refresh(now: 133)
precondition(display.target == nil && calls.last == "list")
print("Agent display lifecycle and placement passed")
