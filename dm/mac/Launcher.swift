// The settings window before the game starts (Resources/dm/launcher.json); Play's settings go into the environment the host inherits.
// launcher.c calls these entry points on its main thread, before it starts the host.
import AppKit
import QuartzCore
import SwiftUI

func info(_ key: String) -> String? { Bundle.main.object(forInfoDictionaryKey: key) as? String }

@MainActor private final class Launcher: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let model: LauncherModel
    var window: NSWindow?
    var play = false

    init(_ model: LauncherModel) { self.model = model }

    func applicationDidFinishLaunching(_ n: Notification) {
        let name = info("CFBundleName") ?? "Game"
        let menu = NSMenu(), item = NSMenuItem(), app = NSMenu()
        app.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        app.addItem(withTitle: "Quit \(name)", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.submenu = app
        menu.addItem(item)
        NSApp.mainMenu = menu
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 640, height: 720),
                         styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView], backing: .buffered, defer: false)
        w.title = name
        w.titleVisibility = .hidden
        w.titlebarAppearsTransparent = true
        w.isReleasedWhenClosed = false
        w.delegate = self
        w.contentMinSize = NSSize(width: 580, height: 540)
        let host = NSHostingView(rootView: LauncherView(m: model) { [weak self] in self?.finish($0) })
        host.sizingOptions = []   // the window's size is the player's; the tabs scroll
        w.contentView = host
        if !w.setFrameUsingName("Launcher") { w.center() }
        w.setFrameAutosaveName("Launcher")
        window = w
        // open -g must leave the window behind
        if NSApp.isActive { w.makeKeyAndOrderFront(nil) } else { w.orderBack(nil) }
    }
    func applicationDidBecomeActive(_ n: Notification) { window?.makeKeyAndOrderFront(nil) }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        launcherLog("launcher: quit without starting the game")
        return .terminateNow   // terminateCancel would stop a logout or restart
    }
    func windowWillClose(_ n: Notification) { finish(false) }

    func finish(_ play: Bool) {
        guard let w = window else { return }
        window = nil
        self.play = play
        // docs/reference/packing.md#the-mac-settings-window-stays-on-screen-after-play
        w.animationBehavior = .none
        w.delegate = nil
        w.orderOut(nil)
        NSApp.stop(nil)
        NSApp.postEvent(NSEvent.otherEvent(with: .applicationDefined, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: 0, context: nil, subtype: 0, data1: 0, data2: 0)!, atStart: true)
    }
}

@MainActor private var loadedSettings: [Setting]??

@MainActor private func launcherSettings() -> [Setting]? {
    if let loaded = loadedSettings { return loaded }
    var settings: [Setting]?
    if let url = Bundle.main.resourceURL?.appendingPathComponent("dm/launcher.json"), let data = try? Data(contentsOf: url) {
        settings = (try? JSONDecoder().decode(SettingsFile.self, from: data))?.settings
        if settings == nil { launcherLog("[RED] launcher: dm/launcher.json cannot be read; starting the game") }
    }
    loadedSettings = .some(settings)
    return settings
}

// before launcher.c reads the env files: the settings the launch environment set, which stay as they are
@_cdecl("dm_mac_record_launch_keys")
public func dmMacRecordLaunchKeys() {
    MainActor.assumeIsolated {
        let keys = (launcherSettings() ?? []).map(\.env).filter { getenv($0) != nil }
        setenv("DM_ENV_LAUNCH_KEYS", keys.joined(separator: " "), 1)
    }
}

// 1: start the game, the settings in the environment; 0: quit. Without the window (showWindow 0: DM_LAUNCHER=0 or --no-launcher; or "Show this window at launch" off)
// the same saved choices and launcher.json defaults go into the environment, nothing saved, and AppKit is not started
@_cdecl("dm_mac_launcher")
public func dmMacLauncher(_ showWindow: Int32) -> Int32 {
    MainActor.assumeIsolated { runLauncher(showWindow: showWindow != 0) }
}

@MainActor private func runLauncher(showWindow: Bool) -> Int32 {
    guard let settings = launcherSettings(), !settings.isEmpty else { PracticeSaves.apply(); return 1 }
    if !showWindow {
        LauncherModel(settings).apply(persist: false)
        PracticeSaves.apply()
        return 1
    }
    if (UserDefaults.standard.object(forKey: "window.show") as? Bool) == false && !NSEvent.modifierFlags.contains(.option) {
        launcherLog("launcher: settings window off (hold Option at launch to show it)")
        LauncherModel(settings).apply(persist: false)
        PracticeSaves.apply()
        return 1
    }
    let model = LauncherModel(settings)
    let app = NSApplication.shared, launcher = Launcher(model)
    app.setActivationPolicy(.regular)
    app.delegate = launcher
    launcherLog("launcher: \(settings.count) settings shown")
    app.run()
    CATransaction.flush()
    app.setActivationPolicy(.prohibited)
    guard launcher.play else { launcherLog("launcher: quit without starting the game"); return 0 }
    model.apply(persist: true)
    PracticeSaves.apply()
    return 1
}
