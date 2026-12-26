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
// A phone request may arrive hours after Gemini acquired focus. No keyboard
// or mouse input occurred. Repeated polls must let the window progress.
let idleWindow = CGRect(x: -1800, y: 80, width: 1120, height: 760)
func allowed(_ seconds: Double, held: Bool = false, bounds: CGRect = idleWindow,
             screen: AgentDisplayTarget? = target) -> Bool {
    DisplayInputPolicy.permitsActiveAX(idle: seconds, buttonsDown: held, window: bounds, target: screen)
}
precondition(!allowed(29.99) && allowed(30) && allowed(5795))
precondition(!allowed(.nan) && !allowed(.infinity) && !allowed(300, held: true))
precondition(!allowed(300, screen: nil) && !allowed(300, bounds: .zero))
precondition(!allowed(300, bounds: CGRect(x: 220, y: 37, width: 1249, height: 834)))
precondition(!allowed(300, bounds: CGRect(x: -1000, y: 0, width: 1100, height: 800)))
precondition(!DisplayInputPolicy.occupied(frontmost: false, idle: 0, buttonsDown: false))
precondition(DisplayInputPolicy.occupied(frontmost: false, idle: 90, buttonsDown: true))
var idlePlacement = AgentDisplayPlacement()
for i in 0...30 {
    let busy = DisplayInputPolicy.occupied(frontmost: true, idle: Double(i), buttonsDown: false)
    let moved = idlePlacement.shouldMove(to: target, onVirtual: false, onMain: true, active: busy,
                                         now: Double(i), yieldSeconds: 180)
    precondition(moved == (i == 30))
}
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
precondition(!allowed(300, screen: returning))
precondition(move(returning, 200, on: true, main: false))
precondition(!move(returning, 201, on: true, main: false, active: true))
precondition(!move(returning, 202, on: false, main: true))
try Data(#"{"enabled":false}"#.utf8).write(to: config)
display.refresh(now: 129)
let retiring = display.target!
precondition(!allowed(300, screen: retiring))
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
