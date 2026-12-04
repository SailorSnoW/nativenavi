// The live stick test under a row with meta test=sticks (the DM_PAD_DEADZONE row): both sticks of the first connected controller,
// the dead zone the row sets, and whether the game receives input. The host applies the same round dead zone (dm_input.h dm_stick_apply).
import GameController
import SwiftUI

struct StickTest: View {
    let setting: Setting
    let m: LauncherModel

    private var deadzone: Double { Double(m.value(setting)) ?? 0 }   // a share of the full deflection, as the host reads it

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 60)) { _ in
            let pad = GCController.controllers().first { $0.extendedGamepad != nil }
            let g = pad?.extendedGamepad
            VStack(spacing: 10) {
                HStack(spacing: 40) {
                    StickPad(title: "Left", raw: g.map { CGPoint(x: Double($0.leftThumbstick.xAxis.value), y: Double($0.leftThumbstick.yAxis.value)) } ?? .zero, deadzone: deadzone)
                    StickPad(title: "Right", raw: g.map { CGPoint(x: Double($0.rightThumbstick.xAxis.value), y: Double($0.rightThumbstick.yAxis.value)) } ?? .zero, deadzone: deadzone)
                }
                Text(pad.map { "\($0.vendorName ?? "Controller"): the ring is the dead zone, green is what the game receives." } ?? "Connect a controller to test its sticks.")
                    .font(.callout).foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 6)
        }
    }
}

private struct StickPad: View {
    let title: String
    let raw: CGPoint    // -1...1, x right, y up (GameController's axes)
    let deadzone: Double

    private var r: Double { hypot(raw.x, raw.y) }
    private var reading: String { r <= deadzone ? "centred" : "\(Int((r - deadzone) / (1 - deadzone) * 100))%" }

    var body: some View {
        VStack(spacing: 6) {
            Canvas { ctx, size in
                let c = CGPoint(x: size.width / 2, y: size.height / 2), half = min(size.width, size.height) / 2 - 1
                func disc(_ radius: Double, at p: CGPoint) -> Path { Path(ellipseIn: CGRect(x: p.x - radius, y: p.y - radius, width: 2 * radius, height: 2 * radius)) }
                ctx.fill(disc(half, at: c), with: .color(.primary.opacity(0.05)))
                ctx.stroke(disc(half, at: c), with: .color(.secondary.opacity(0.45)), lineWidth: 1)
                ctx.stroke(Path { p in
                    p.move(to: CGPoint(x: c.x - half, y: c.y)); p.addLine(to: CGPoint(x: c.x + half, y: c.y))
                    p.move(to: CGPoint(x: c.x, y: c.y - half)); p.addLine(to: CGPoint(x: c.x, y: c.y + half))
                }, with: .color(.secondary.opacity(0.25)), lineWidth: 1)
                let dz = max(0, min(deadzone, 1)) * half
                ctx.fill(disc(dz, at: c), with: .color(.accentColor.opacity(0.15)))
                ctx.stroke(disc(dz, at: c), with: .color(.accentColor), lineWidth: 1.5)
                let shown = r > 1 ? 1 / r : 1   // a square gate's corner, drawn on the rim
                let pos = CGPoint(x: c.x + raw.x * shown * half, y: c.y - raw.y * shown * half)   // y up on the stick, down on screen
                if r > deadzone && deadzone < 1 {   // past the zone: the rescaled deflection the game receives
                    let k = (min(r, 1) - deadzone) / (1 - deadzone) / r
                    let out = CGPoint(x: c.x + raw.x * k * half, y: c.y - raw.y * k * half)
                    ctx.stroke(Path { p in p.move(to: pos); p.addLine(to: out) }, with: .color(.green.opacity(0.8)), lineWidth: 1.5)
                    ctx.fill(disc(5, at: out), with: .color(.green))
                }
                ctx.fill(disc(4, at: pos), with: .color(.primary))
            }
            .frame(width: 96, height: 96)
            .accessibilityHidden(true)
            Text("\(title) · \(reading)").font(.caption).monospacedDigit().foregroundStyle(.secondary)
        }
    }
}
