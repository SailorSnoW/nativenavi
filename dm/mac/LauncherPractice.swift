// Practice saves in the settings window: a folder of a save pack (a copy of a whole save) the game starts on instead of the player's save, which the host
// fills again at each start and reset (DM_PRACTICE_SAVE, dm/host/practice_save.c). Imported packs live in <parent of DM_SAVE>/practice/packs/<pack>/<folder>;
// the choice is kept as launcher.DM_PRACTICE_SAVE, "<pack>/<folder>"
import AppKit
import SwiftUI
import UniformTypeIdentifiers

enum PracticeSaves {
    static let key = "launcher.DM_PRACTICE_SAVE"

    struct Pack: Identifiable, Hashable {
        let name: String
        let folders: [String]
        var id: String { name }
    }

    static var library: URL? {
        guard let s = getenv("DM_SAVE") else { return nil }
        return URL(fileURLWithPath: String(cString: s)).deletingLastPathComponent().appendingPathComponent("practice/packs", isDirectory: true)
    }

    private static func entries(_ url: URL) -> [URL] {
        let keys: [URLResourceKey] = [.isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey]
        return (try? FileManager.default.contentsOfDirectory(at: url, includingPropertiesForKeys: keys, options: [.skipsHiddenFiles])) ?? []
    }
    private static func isDirectory(_ url: URL) -> Bool {
        guard let v = try? url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]) else { return false }
        return v.isDirectory == true && v.isSymbolicLink != true
    }
    private static func isFile(_ url: URL) -> Bool { (try? url.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile == true }
    private static func sorted(_ names: [String]) -> [String] { names.sorted { $0.localizedStandardCompare($1) == .orderedAscending } }

    // a save: files of the whole save beside the folders of its slots
    static func isSave(_ url: URL) -> Bool {
        let e = entries(url)
        return e.contains(where: isFile) && e.contains(where: isDirectory)
    }

    static func packs() -> [Pack] {
        guard let lib = library else { return [] }
        return sorted(entries(lib).filter(isDirectory).map(\.lastPathComponent)).compactMap { name in
            let folders = sorted(entries(lib.appendingPathComponent(name)).filter { isDirectory($0) && isSave($0) }.map(\.lastPathComponent))
            return folders.isEmpty ? nil : Pack(name: name, folders: folders)
        }
    }

    // A save manager names its backups "<name> - DD-MM-YYYY HH-MM"
    static func title(_ folder: String) -> String {
        folder.replacingOccurrences(of: #" - \d{2}-\d{2}-\d{4} \d{2}-\d{2}$"#, with: "", options: .regularExpression)
    }

    // "<pack>/<folder>" of the library, as a folder that is there; nil for anything else
    static func folder(_ choice: String) -> URL? {
        let parts = choice.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 2, parts.allSatisfy({ !$0.isEmpty && !$0.hasPrefix(".") }), let lib = library else { return nil }
        let url = lib.appendingPathComponent(parts[0], isDirectory: true).appendingPathComponent(parts[1], isDirectory: true)
        return isDirectory(url) && isSave(url) ? url : nil
    }

    // Into the environment the host inherits: a DM_PRACTICE_SAVE the launch environment or an env file set stays; DM_SAVED_CHOICES=0 starts on the player's save
    static func apply() {
        if let v = getenv("DM_PRACTICE_SAVE") {
            launcherLog("launcher: DM_PRACTICE_SAVE kept at \(String(cString: v))")
            return
        }
        guard ProcessInfo.processInfo.environment["DM_SAVED_CHOICES"] != "0",
              let choice = UserDefaults.standard.string(forKey: key), !choice.isEmpty else { return }
        guard let url = folder(choice) else {
            launcherLog("launcher: practice save \(choice) is not among the imported packs: the game starts on its own save")
            return
        }
        setenv("DM_PRACTICE_SAVE", url.path, 1)
        launcherLog("launcher: DM_PRACTICE_SAVE=\(url.path)")
    }

    // The pack's name as a zip or folder of it is named; Google Drive names a folder's zip "<folder>-<time>-<part>-<number>.zip"
    static func suggestedName(_ url: URL) -> String {
        url.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: #"-\d{8}T\d{6}Z(-\d+)*$"#, with: "", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
    }
    static func validName(_ s: String) -> Bool {
        !s.isEmpty && s.count <= 64 && !s.hasPrefix(".") && !s.contains("/") && !s.contains(":")
    }

    // the saves under url, up to three folders down, a save's own folders not searched
    static func saves(in url: URL, depth: Int = 3) -> [URL] {
        if isSave(url) { return [url] }
        guard depth > 0 else { return [] }
        return entries(url).filter(isDirectory).flatMap { saves(in: $0, depth: depth - 1) }
    }

    enum ImportError: LocalizedError {
        case unzip(String), noSaves(String)
        var errorDescription: String? {
            switch self {
            case .unzip(let name): return "\(name) could not be unzipped."
            case .noSaves(let name): return "\(name) has no save folder: a folder with a save's files and its slot folders, as a save manager backs one up."
            }
        }
    }

    // Copies each save under source (a folder or a zip) into the library as <name>/<its folder>: folders and regular files only. A pack of that name
    // already there goes to the Trash. Returns how many saves came in
    static func importPack(from source: URL, name: String) throws -> Int {
        guard let lib = library else { throw CocoaError(.fileNoSuchFile) }
        let fm = FileManager.default
        try fm.createDirectory(at: lib, withIntermediateDirectories: true)
        let work = lib.appendingPathComponent(".import-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: work, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: work) }
        var root = source
        if source.pathExtension.lowercased() == "zip" {
            root = work.appendingPathComponent("unzipped", isDirectory: true)
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/ditto")
            p.arguments = ["-x", "-k", source.path, root.path]
            try p.run()
            p.waitUntilExit()
            guard p.terminationStatus == 0 else { throw ImportError.unzip(source.lastPathComponent) }
        }
        let found = saves(in: root)
        guard !found.isEmpty else { throw ImportError.noSaves(source.lastPathComponent) }
        let pack = work.appendingPathComponent("pack", isDirectory: true)
        try fm.createDirectory(at: pack, withIntermediateDirectories: true)
        for save in found { try copyTree(save, to: pack.appendingPathComponent(save.lastPathComponent, isDirectory: true)) }
        let dest = lib.appendingPathComponent(name, isDirectory: true)
        if fm.fileExists(atPath: dest.path) { try fm.trashItem(at: dest, resultingItemURL: nil) }
        try fm.moveItem(at: pack, to: dest)
        launcherLog("launcher: practice save pack \(name): \(found.count) saves imported from \(source.path)")
        return found.count
    }

    private static func copyTree(_ src: URL, to dst: URL) throws {
        let fm = FileManager.default
        try fm.createDirectory(at: dst, withIntermediateDirectories: true)
        for e in entries(src) {
            let to = dst.appendingPathComponent(e.lastPathComponent)
            if isDirectory(e) { try copyTree(e, to: to) } else if isFile(e) { try fm.copyItem(at: e, to: to) }
        }
    }
}

struct PracticeSavePicker: View {
    @AppStorage(PracticeSaves.key) private var choice = ""
    @State private var packs = PracticeSaves.packs()

    private var note: String {
        "The game starts on a copy of this save instead of yours, made again at each start and at Reset Game (⌘R): load it from the title screen. Your own save is not changed."
    }

    var body: some View {
        if let v = getenv("DM_PRACTICE_SAVE") {
            LabeledContent("Practice save", value: String(cString: v))
        } else {
            Picker(selection: $choice) {
                Text("Off: your own save").tag("")
                if !choice.isEmpty && PracticeSaves.folder(choice) == nil { Text("Selected save unavailable").tag(choice) }
                ForEach(packs) { pack in
                    Section(pack.name) {
                        ForEach(pack.folders, id: \.self) { Text(PracticeSaves.title($0)).tag("\(pack.name)/\($0)") }
                    }
                }
            } label: {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Practice save")
                    Text(choice.isEmpty ? "A save from an imported save pack, to practise one part of a run." : note)
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            .pickerStyle(.menu)
            HStack {
                Spacer()
                Button("Show in Finder") { showInFinder() }.disabled(packs.isEmpty)
                Button("Import Save Pack…") { importPack() }
            }
        }
    }

    private func importPack() {
        let panel = NSOpenPanel()
        panel.message = "Choose a save pack: a folder of saves, or its zip."
        panel.prompt = "Import"
        panel.canChooseDirectories = true
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = [.folder, .zip]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let field = NSTextField(string: PracticeSaves.suggestedName(url))
        field.frame = NSRect(x: 0, y: 0, width: 260, height: 24)
        let ask = NSAlert()
        ask.messageText = "Name this save pack"
        ask.informativeText = "The Practice save menu lists its saves under this name, such as Any%."
        ask.accessoryView = field
        ask.addButton(withTitle: "Import")
        ask.addButton(withTitle: "Cancel")
        ask.window.initialFirstResponder = field
        var name = ""
        while true {
            guard ask.runModal() == .alertFirstButtonReturn else { return }
            name = field.stringValue.trimmingCharacters(in: .whitespaces)
            if PracticeSaves.validName(name) { break }
            ask.informativeText = "A name is up to 64 characters, without / or :, and does not start with a dot."
        }
        if packs.contains(where: { $0.name == name }) {
            let replace = NSAlert()
            replace.messageText = "Replace the save pack \(name)?"
            replace.informativeText = "The saves now in it go to the Trash."
            replace.addButton(withTitle: "Replace")
            replace.addButton(withTitle: "Cancel")
            guard replace.runModal() == .alertFirstButtonReturn else { return }
        }
        do {
            _ = try PracticeSaves.importPack(from: url, name: name)
        } catch {
            launcherLog("[RED] launcher: practice save pack \(url.path) not imported: \(error.localizedDescription)")
            let failed = NSAlert()
            failed.messageText = "The save pack was not imported"
            failed.informativeText = error.localizedDescription
            failed.runModal()
        }
        packs = PracticeSaves.packs()
    }

    private func showInFinder() {
        guard let lib = PracticeSaves.library else { return }
        NSWorkspace.shared.activateFileViewerSelecting([PracticeSaves.folder(choice) ?? lib])
    }
}
