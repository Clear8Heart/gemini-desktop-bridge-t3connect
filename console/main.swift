import AppKit
import SwiftUI

@MainActor final class Delegate: NSObject, NSApplicationDelegate {
    private lazy var store = Store()
    private var item: NSStatusItem?
    private var popover: NSPopover?
    private var timer: Timer?
    private var window: NSWindow?
    nonisolated override init() { super.init() }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item = statusItem
        if let btn = statusItem.button {
            btn.target = self
            btn.action = #selector(handleStatusBarClick(_:))
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }

        let pop = NSPopover()
        pop.behavior = .transient
        pop.animates = true
        pop.contentViewController = NSHostingController(
            rootView: PopoverView(
                store: store,
                onOpenPage: { [weak self] target in
                    self?.store.page = target
                    self?.openWindow()
                },
                onClosePopover: { [weak self] in
                    self?.popover?.performClose(nil)
                },
                onQuitMenuBar: { [weak self] in
                    self?.quit()
                }
            )
        )
        popover = pop

        store.onChange = { [weak self] in self?.updateStatusButton() }
        updateStatusButton()
        store.refresh()

        timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let store = self?.store else { return }
                if self?.window?.isVisible == true || self?.popover?.isShown == true {
                    store.checkAPI()
                }
                if Int(Date().timeIntervalSince1970) - (store.local?.sampled ?? 0) >= store.interval {
                    store.refresh()
                }
            }
        }
        if ProcessInfo.processInfo.arguments.contains("--show") { openWindow() }
    }

    func applicationWillTerminate(_ notification: Notification) {
        store.clearCopiedSecret()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openWindow()
        return true
    }

    func updateStatusButton() {
        guard let button = item?.button else { return }
        let alert = store.hasCriticalAlert
        let glyph = NSImage(named: alert ? "BridgeAlertTemplate" : "BridgeTemplate")
        glyph?.isTemplate = true
        glyph?.size = NSSize(width: 20, height: 18)
        button.image = glyph ?? NSImage(systemSymbolName: "water.waves", accessibilityDescription: "Gemini Bridge")
        button.imagePosition = .imageLeading
        if store.showMenuBarCount && !store.liveTasks.isEmpty {
            button.title = " \(store.liveTasks.count)"
        } else {
            button.title = ""
        }
        let summary = alert ? (store.waitingCount > 0 ? "有待回答任务" : "需检查") : (store.nodes.isEmpty ? "检查中" : "就绪")
        button.toolTip = "Gemini Bridge · \(summary)"
        button.setAccessibilityLabel("Gemini Bridge · \(summary)")
    }

    @objc func handleStatusBarClick(_ sender: AnyObject?) {
        guard let event = NSApp.currentEvent else {
            togglePopover()
            return
        }
        if event.type == .rightMouseUp {
            showContextMenu()
        } else {
            togglePopover()
        }
    }

    private func togglePopover() {
        guard let pop = popover, let button = item?.button else { return }
        if pop.isShown {
            pop.performClose(nil)
        } else {
            store.checkAPI()
            pop.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    private func showContextMenu() {
        popover?.performClose(nil)
        let m = NSMenu()
        func add(_ title: String, _ selector: Selector? = nil, _ key: String = "") {
            let entry = NSMenuItem(title: title, action: selector, keyEquivalent: key)
            entry.target = self
            m.addItem(entry)
        }
        add("打开 Gemini Bridge…", #selector(openWindow), ",")
        add("任务中心", #selector(tasks))
        add("本机体检", #selector(diagnose))
        add("API 服务", #selector(apiService))
        add("设置…", #selector(settings))
        m.addItem(.separator())
        add("退出菜单栏（保留后台服务）", #selector(quit), "q")
        item?.menu = m
        item?.button?.performClick(nil)
        item?.menu = nil
    }

    @objc func diagnose() { store.page = .diagnostics; openWindow(); store.refresh("doctor") }
    @objc func tasks() { store.page = .tasks; openWindow() }
    @objc func apiService() { store.page = .apiService; openWindow() }
    @objc func settings() { store.page = .settings; openWindow() }
    @objc func quit() { NSApp.terminate(nil) }

    private static func onBridgeDisplay(_ current: NSScreen?) -> Bool {
        let status = Probe.support.appendingPathComponent("virtual-display-status.json")
        guard let data = try? Data(contentsOf: status),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = object["displayID"] as? NSNumber, id.uint32Value != 0,
              let current else { return false }
        return current.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber == id
    }

    @objc func openWindow() {
        if window == nil {
            let w = NSWindow(contentViewController: NSHostingController(rootView: ConsoleView(store: store)))
            w.title = "Gemini Bridge"
            w.isReleasedWhenClosed = false
            w.setContentSize(NSSize(width: 1100, height: 700))
            w.minSize = NSSize(width: 920, height: 600)
            w.identifier = NSUserInterfaceItemIdentifier("GeminiBridgeMain")
            w.setFrameAutosaveName("GeminiBridgeMain")
            w.center()
            window = w
        }
        // An active Gemini on the automation display can make AppKit center
        // the console there, out of sight of the person opening the menu.
        if let window, let wanted = NSScreen.screens.first, window.screen != wanted, Self.onBridgeDisplay(window.screen) {
            let area = wanted.visibleFrame
            let size = window.frame.size
            window.setFrameOrigin(NSPoint(x: max(area.minX, area.midX - size.width / 2),
                                          y: min(area.maxY - size.height, area.midY - size.height / 2)))
        }
        store.checkAPI()
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}

#if compiler(>=5.9)
MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = Delegate()
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
}
#else
let app = NSApplication.shared
let delegate = Delegate()
app.delegate = delegate
withExtendedLifetime(delegate) { app.run() }
#endif
