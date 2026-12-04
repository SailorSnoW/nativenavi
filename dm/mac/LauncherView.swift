// The settings window's content: the game and Play, then a tab per section of launcher.json, each group of a section a card
// (docs/settings.md#the-mac-settings-window)
import AppKit
import SwiftUI

struct LauncherView: View {
    let m: LauncherModel
    let done: (Bool) -> Void
    @AppStorage("window.tab") private var tab = ""

    // Speedrun holds the practice save and General the window's own options, so both are there whatever the list has
    private var tabs: [String] {
        var t = m.sections
        for extra in ["Speedrun", "General"] where !t.contains(extra) {
            t.insert(extra, at: t.firstIndex(of: "Performance") ?? t.endIndex)
        }
        return t
    }
    private var selected: String { tabs.contains(tab) ? tab : tabs[0] }
    private func select(_ t: String) { withAnimation(.smooth(duration: 0.3)) { tab = t } }

    var body: some View {
        VStack(spacing: 0) {
            GameHeader { done(true) }
            Picker("Settings", selection: Binding(get: { selected }, set: select)) {
                ForEach(tabs, id: \.self) { Text($0).tag($0) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .controlSize(.large)
            .padding(.horizontal, 28)
            .padding(.bottom, 4)
            ZStack {
                SettingsPage(section: selected, m: m)
                    .id(selected)
                    .transition(.blurReplace)
            }
        }
        .background(alignment: .top) { HeaderWash() }
        .background { tabShortcuts }
    }

    private var tabShortcuts: some View {   // ⌘1 to ⌘9
        ForEach(Array(tabs.prefix(9).enumerated()), id: \.offset) { i, t in
            Button(t) { select(t) }.keyboardShortcut(KeyEquivalent(Character(String(i + 1))), modifiers: .command).focusable(false)
        }
        .opacity(0)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

private struct GameHeader: View {
    let play: () -> Void

    var body: some View {
        HStack(spacing: 16) {
            GameIcon()
            VStack(alignment: .leading, spacing: 4) {
                Text(info("CFBundleDisplayName") ?? info("CFBundleName") ?? "Game")
                    .font(.title2.weight(.semibold))
                    .lineLimit(2)
                Text("Version \(info("CFBundleShortVersionString") ?? "1.0")")
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 16)
            Button(action: play) {
                Label("Play", systemImage: "play.fill")
                    .font(.title3.weight(.semibold))
                    .padding(.horizontal, 10)
                    .padding(.vertical, 3)
            }
            .buttonStyle(.glassProminent)
            .controlSize(.extraLarge)
            .keyboardShortcut(.defaultAction)
        }
        .padding(.horizontal, 28)
        .padding(.top, 32)
        .padding(.bottom, 20)
        .contentShape(Rectangle())
        .gesture(WindowDragGesture())   // the window has no title bar of its own
    }
}

// An app packed without the game's icon (a NUP without control data) has the system's blank one: a symbol instead, and no wash
private let hasIcon = !(info("CFBundleIconFile") ?? "").isEmpty

private struct GameIcon: View {
    var body: some View {
        if hasIcon {
            Image(nsImage: NSApp.applicationIconImage)
                .resizable()
                .interpolation(.high)
                .frame(width: 72, height: 72)
                .shadow(color: .black.opacity(0.3), radius: 10, y: 4)
                .accessibilityHidden(true)
        } else {
            Image(systemName: "gamecontroller.fill")
                .font(.system(size: 30))
                .foregroundStyle(.secondary)
                .frame(width: 64, height: 64)
                .glassEffect(in: .rect(cornerRadius: 16))
                .padding(4)
                .accessibilityHidden(true)
        }
    }
}

// The game's icon, blurred into a wash of its colours behind the header
private struct HeaderWash: View {
    var body: some View {
        if hasIcon { wash }
    }

    private var wash: some View {
        Image(nsImage: NSApp.applicationIconImage)
            .resizable()
            .scaledToFill()
            .frame(maxWidth: .infinity)
            .frame(height: 260)
            .clipped()
            .blur(radius: 70)
            .saturation(1.4)
            .opacity(0.5)
            .mask(LinearGradient(colors: [.black, .clear], startPoint: .top, endPoint: .bottom))
            .ignoresSafeArea()
            .accessibilityHidden(true)
    }
}

private struct SettingsPage: View {
    let section: String
    let m: LauncherModel
    @AppStorage("window.show") private var show = true

    var body: some View {
        Form {
            ForEach(m.groups(in: section)) { g in
                if let title = g.title { Section(title) { rows(g.rows) } } else { Section { rows(g.rows) } }
            }
            if section == "Speedrun" && !m.settings.contains(where: { $0.env == "DM_PRACTICE" }) {
                Section("Practice") { PracticeSavePicker() }
            }
            if section == "General" { windowOptions }
        }
        .formStyle(.grouped)
        .scrollContentBackground(.hidden)
    }

    @ViewBuilder private func rows(_ rows: [Setting]) -> some View {
        ForEach(rows) { s in
            SettingRow(s: s, m: m)
            if s.test == "sticks" { StickTest(setting: s, m: m) }
            if s.env == "DM_MIC" && m.value(s) == s.onValue { MicrophoneDevicePicker() }
            if s.env == "DM_PRACTICE" { PracticeSavePicker() }   // the save pack choice goes with the practice tools
        }
    }

    private var windowOptions: some View {
        Section("This window") {
            Toggle(isOn: $show) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Show this window at launch")
                    Text("Off, the game starts at once with these settings. Hold Option while the app opens to see this window again.")
                        .font(.callout).foregroundStyle(.secondary)
                }
            }
            LabeledContent {
                Button("Reset") { withAnimation(.snappy) { m.reset() } }.disabled(!m.changed)
            } label: {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Reset to tested defaults")
                    Text("Brings back every setting this game was tested with.").font(.callout).foregroundStyle(.secondary)
                }
            }
        }
    }
}
