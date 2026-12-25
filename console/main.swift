import AppKit
import SwiftUI

@MainActor final class Delegate: NSObject, NSApplicationDelegate {
    private lazy var store = Store()
    private var item: NSStatusItem?
    private var timer: Timer?
    private var window: NSWindow?
    nonisolated override init() {super.init()}
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        item = NSStatusBar.system.statusItem(withLength:NSStatusItem.variableLength)
        store.onChange = { [weak self] in self?.menu() }
        menu(); store.refresh()
        timer = Timer.scheduledTimer(withTimeInterval:5,repeats:true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let store = self?.store else { return }
                if Int(Date().timeIntervalSince1970) - (store.local?.sampled ?? 0) >= store.interval {store.refresh()}
            }
        }
        if CommandLine.arguments.contains("--show") { openWindow() }
    }
    func applicationShouldHandleReopen(_ sender:NSApplication,hasVisibleWindows flag:Bool) -> Bool {openWindow();return true}
    func menu() {
        let m=NSMenu()
        let alert = !store.healthy && (!store.nodes.isEmpty || !store.error.isEmpty)
        let glyph = NSImage(named: alert ? "BridgeAlertTemplate" : "BridgeTemplate")
        glyph?.isTemplate = true
        glyph?.size = NSSize(width: 20, height: 18)
        item?.button?.image = glyph ?? NSImage(systemSymbolName: "water.waves", accessibilityDescription: "Gemini Bridge")
        let summary = alert ? "需检查" : (store.nodes.isEmpty ? "检查中" : "就绪")
        item?.button?.toolTip = "Gemini Bridge · " + summary
        item?.button?.setAccessibilityLabel("Gemini Bridge · " + summary)
        func add(_ title:String,_ selector:Selector?=nil,_ key:String="") {
            let entry=NSMenuItem(title:title,action:selector,keyEquivalent:key);entry.target=self;m.addItem(entry)
        }
        if store.nodes.isEmpty {add(store.error.isEmpty ? "正在检查…" : "检查失败")}
        for n in store.nodes {add("\(n.host) · \(n.healthy ? "就绪" : "需检查") · \(n.tasks.count) 项任务")}
        for host in store.failures.keys.sorted() {add(host + " · 未连接")}
        m.addItem(.separator());add("打开 Gemini Bridge…",#selector(openWindow),",")
        add("本机体检",#selector(diagnose));add("任务中心",#selector(tasks));add("终端 MCP…",#selector(terminal));add("设置…",#selector(settings))
        m.addItem(.separator());add("退出菜单栏（保留后台服务）",#selector(quit),"q")
        item?.menu=m
    }
    @objc func diagnose() {store.page = .diagnostics;openWindow();store.refresh("doctor")}
    @objc func tasks() {store.page = .tasks;openWindow()}
    @objc func settings() {store.page = .settings;openWindow()}
    @objc func terminal() {store.page = .terminal;openWindow()}
    @objc func quit() {NSApp.terminate(nil)}
    @objc func openWindow() {
        if window == nil {
            let w = NSWindow(contentViewController:NSHostingController(rootView:ConsoleView(store:store)))
            w.title="Gemini Bridge"; w.isReleasedWhenClosed=false
            w.setContentSize(NSSize(width:880,height:630)); w.setFrameAutosaveName("GeminiBridgeMain")
            w.center();window=w
        }
        window?.makeKeyAndOrderFront(nil);NSApp.activate(ignoringOtherApps:true)
    }
}

#if compiler(>=5.9)
MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = Delegate()
    app.delegate = delegate
    withExtendedLifetime(delegate) {app.run()}
}
#else
let app = NSApplication.shared
let delegate = Delegate()
app.delegate = delegate
withExtendedLifetime(delegate) {app.run()}
#endif
