// Token Tracker menu bar app.
// Shows "weekly limit % · today's spend" in the menu bar, opens the folder view in a
// panel on click, and keeps tracker.py running in the background.
import AppKit
import ServiceManagement
import WebKit

private let port = 8765
private let base = "http://127.0.0.1:\(port)"

/// Folder that holds tracker.py (baked in at build time, see build.sh).
private var trackerDir: String {
    (Bundle.main.object(forInfoDictionaryKey: "TrackerDir") as? String)
        ?? NSHomeDirectory() + "/TokenTracker"
}

struct Status: Decodable {
    let today: Double
    let weekly: Double?
    let liveAt: Double?
    let scanned: Bool
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate, WKNavigationDelegate, WKUIDelegate {
    var statusItem: NSStatusItem!
    let popover = NSPopover()
    var web: WKWebView!
    var server: Process?
    var timer: Timer?
    var lastStatus: Status?

    func applicationDidFinishLaunching(_ note: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let b = statusItem.button {
            b.image = NSImage(systemSymbolName: "gauge.with.dots.needle.33percent", accessibilityDescription: "Token Tracker")
            b.image?.isTemplate = true
            b.imagePosition = .imageLeading
            b.title = " …"
            b.target = self
            b.action = #selector(clicked(_:))
            b.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }

        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        web = WKWebView(frame: NSRect(x: 0, y: 0, width: 480, height: 700), configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        let vc = NSViewController()
        vc.view = web
        popover.contentViewController = vc
        popover.contentSize = NSSize(width: 480, height: 700)
        popover.behavior = .transient
        popover.delegate = self

        startServerIfNeeded()
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in self?.refresh() }
    }

    func applicationWillTerminate(_ note: Notification) {
        server?.terminate()
    }

    // MARK: tracker server

    func startServerIfNeeded() {
        ping { [weak self] up in
            guard let self, !up else { return }
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            p.arguments = ["python3", "tracker.py", "--port", String(port)]
            p.currentDirectoryURL = URL(fileURLWithPath: trackerDir)
            var env = ProcessInfo.processInfo.environment
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
            p.environment = env
            let log = URL(fileURLWithPath: trackerDir + "/data/app-server.log")
            try? FileManager.default.createDirectory(atPath: trackerDir + "/data", withIntermediateDirectories: true)
            FileManager.default.createFile(atPath: log.path, contents: nil)
            if let h = try? FileHandle(forWritingTo: log) { p.standardOutput = h; p.standardError = h }
            do { try p.run(); self.server = p } catch { self.setTitle(" tracker off", color: .systemRed) }
        }
    }

    func ping(_ done: @escaping (Bool) -> Void) {
        var req = URLRequest(url: URL(string: base + "/api/status")!)
        req.timeoutInterval = 2
        URLSession.shared.dataTask(with: req) { data, _, _ in
            DispatchQueue.main.async { done(data != nil) }
        }.resume()
    }

    // MARK: menu bar title

    func refresh() {
        var req = URLRequest(url: URL(string: base + "/api/status")!)
        req.timeoutInterval = 20
        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            DispatchQueue.main.async {
                guard let self else { return }
                guard let data, let s = try? JSONDecoder().decode(Status.self, from: data) else {
                    self.setTitle(" …", color: nil)
                    if self.server == nil || self.server?.isRunning == false { self.startServerIfNeeded() }
                    return
                }
                self.lastStatus = s
                guard let w = s.weekly else { self.setTitle(" …", color: nil); return }
                self.setTitle(" \(Int(w.rounded()))%", color: w >= 70 ? .systemOrange : nil)
            }
        }.resume()
    }

    func setTitle(_ t: String, color: NSColor?) {
        guard let b = statusItem.button else { return }
        let font = NSFont.monospacedDigitSystemFont(ofSize: NSFont.systemFontSize - 1, weight: .semibold)
        var attrs: [NSAttributedString.Key: Any] = [.font: font]
        if let color { attrs[.foregroundColor] = color }
        b.attributedTitle = NSAttributedString(string: t, attributes: attrs)
    }

    static func money(_ x: Double) -> String {
        if x >= 100 { return "$" + String(Int(x.rounded())) }
        return String(format: "$%.2f", x)
    }

    // MARK: clicks

    @objc func clicked(_ sender: NSStatusBarButton) {
        if NSApp.currentEvent?.type == .rightMouseUp || NSApp.currentEvent?.modifierFlags.contains(.control) == true {
            showMenu()
        } else {
            togglePopover()
        }
    }

    func togglePopover() {
        if popover.isShown { popover.performClose(nil); return }
        guard let b = statusItem.button else { return }
        web.load(URLRequest(url: URL(string: base + "/?mini=1")!))
        popover.show(relativeTo: b.bounds, of: b, preferredEdge: .minY)
        NSApp.activate(ignoringOtherApps: true)
        popover.contentViewController?.view.window?.makeKey()
    }

    func showMenu() {
        let m = NSMenu()
        let info: String
        if let s = lastStatus {
            info = s.weekly.map { "Weekly limit \(Int($0.rounded()))% used" } ?? "Waiting for claude.ai numbers…"
        } else { info = "Starting tracker…" }
        let i = NSMenuItem(title: info, action: nil, keyEquivalent: ""); i.isEnabled = false
        m.addItem(i)
        m.addItem(.separator())
        m.addItem(withTitle: "Open full dashboard", action: #selector(openDashboard), keyEquivalent: "d").target = self
        m.addItem(withTitle: "Open claude.ai usage page", action: #selector(openUsage), keyEquivalent: "").target = self
        m.addItem(.separator())
        let login = NSMenuItem(title: "Start at login", action: #selector(toggleLogin), keyEquivalent: "")
        login.target = self
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        m.addItem(login)
        m.addItem(.separator())
        m.addItem(withTitle: "Quit Token Tracker", action: #selector(quit), keyEquivalent: "q").target = self
        statusItem.menu = m
        statusItem.button?.performClick(nil)
        statusItem.menu = nil
    }

    @objc func openDashboard() { NSWorkspace.shared.open(URL(string: "http://localhost:\(port)")!) }
    @objc func openUsage() { NSWorkspace.shared.open(URL(string: "https://claude.ai/settings/usage")!) }
    @objc func quit() { NSApp.terminate(nil) }

    @objc func toggleLogin() {
        let svc = SMAppService.mainApp
        do {
            if svc.status == .enabled { try svc.unregister() } else { try svc.register() }
        } catch {
            let a = NSAlert()
            a.messageText = "Couldn’t change Start at login"
            a.informativeText = "Move Token Tracker into your Applications folder first, then try again.\n\n\(error.localizedDescription)"
            a.runModal()
        }
    }

    // Links inside the panel (claude.ai, etc.) open in your browser.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, url.host != "127.0.0.1", url.host != "localhost", action.navigationType == .linkActivated {
            NSWorkspace.shared.open(url); decisionHandler(.cancel); return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith c: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = false
        p.begin { completionHandler($0 == .OK ? p.urls : nil) }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
