// One setting of the settings window as a row; a setting fixed by an env file or the launch environment is shown disabled
import SwiftUI

struct SettingRow: View {
    let s: Setting
    let m: LauncherModel

    private var locked: Bool { m.fixed.contains(s.env) }
    private var note: String {
        guard locked else { return s.note }
        return (s.note.isEmpty ? "" : s.note + " · ") + (m.fromLaunch.contains(s.env) ? "Set at launch" : "Set by an env file")
    }
    // animated, so the sub-settings a choice shows or hides slide in and out
    private var value: Binding<String> {
        Binding(get: { m.value(s) }, set: { m.values[s.env] = $0 }).animation(.snappy)
    }
    private var number: Binding<Double> {
        Binding(get: { Double(m.value(s)) ?? s.max ?? 1 },
                set: { v in   // snapped here rather than by the slider's step, which would draw a tick per step
                    let lo = s.min ?? 0, hi = s.max ?? 1, step = s.step ?? 0.05
                    m.values[s.env] = String(format: "%.2f", Swift.min(hi, Swift.max(lo, lo + ((v - lo) / step).rounded() * step)))
                })
    }
    private var percentage: String { "\(Int((number.wrappedValue * 100).rounded()))%" }
    private var options: [[String]] { s.options ?? [] }
    private var segmented: Bool { (2...3).contains(options.count) && options.allSatisfy { $0[1].count <= 12 } }

    private var label: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Text(s.label)
                if locked { Image(systemName: "lock.fill").font(.caption2).foregroundStyle(.secondary).accessibilityLabel("Fixed") }
            }
            if !note.isEmpty { Text(note).font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
        }
        .padding(.leading, s.needs == nil ? 0 : 16)   // a sub-setting, under the row it depends on
    }

    private var picker: some View {
        Picker(selection: value) {
            ForEach(options, id: \.[0]) { Text($0[1]).tag($0[0]) }
        } label: { label }
    }

    var body: some View {
        Group {
            switch s.kind {
            case "choice":
                if segmented {
                    LabeledContent { picker.pickerStyle(.segmented).labelsHidden().fixedSize() } label: { label }
                } else {
                    picker.pickerStyle(.menu)
                }
            case "range":
                LabeledContent {
                    HStack(spacing: 10) {
                        Slider(value: number, in: (s.min ?? 0)...(s.max ?? 1))
                            .frame(width: 150)
                            .accessibilityLabel(s.label)
                            .accessibilityValue(percentage)
                        Text(percentage).monospacedDigit().foregroundStyle(.secondary).frame(minWidth: 40, alignment: .trailing)
                    }
                } label: { label }
            default:
                Toggle(isOn: Binding(get: { m.value(s) == s.onValue }, set: { m.values[s.env] = $0 ? s.onValue : s.offValue }).animation(.snappy)) { label }
            }
        }
        .disabled(locked)
    }
}
