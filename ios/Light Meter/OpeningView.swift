import PCorpKit
import SwiftUI
import UIKit

/// The Light Meter app's opening (2026-12-17). Same dark as the launch screen (LaunchBackground), so
/// there's no flash: the warm-to-cool colour-temperature ring from the icon draws in, the spot-meter
/// box and dot land with a soft haptic, then the name and "Powered by P Corp" fade up. ~2 s, then
/// LightMeterRoot fades it out into the meter (the camera has been starting underneath). Tap skips.
/// Reduce Motion: no drawing or springs, just the finished mark and a fade.
struct OpeningView: View {
    var onFinished: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var ringTrim: CGFloat = 0
    @State private var boxShown = false
    @State private var dotShown = false
    @State private var textShown = false
    @State private var finished = false

    static let background = Color(red: 0.063, green: 0.067, blue: 0.078)
    private let warm = Color(red: 1.0, green: 0.62, blue: 0.30)
    private let cool = Color(red: 0.55, green: 0.72, blue: 1.0)

    var body: some View {
        ZStack {
            Self.background.ignoresSafeArea()
            VStack(spacing: 40) {
                ZStack {
                    Circle()
                        .trim(from: 0, to: ringTrim)
                        .stroke(
                            AngularGradient(colors: [warm, cool, warm], center: .center),
                            style: StrokeStyle(lineWidth: 9, lineCap: .round)
                        )
                        .rotationEffect(.degrees(-90))
                        .frame(width: 156, height: 156)
                    RoundedRectangle(cornerRadius: 2)
                        .stroke(Color.white.opacity(0.92), lineWidth: 4)
                        .frame(width: 54, height: 54)
                        .scaleEffect(boxShown ? 1 : 0.55)
                        .opacity(boxShown ? 1 : 0)
                    Circle()
                        .fill(Color.white)
                        .frame(width: 15, height: 15)
                        .scaleEffect(dotShown ? 1 : 0.01)
                }
                VStack(spacing: 12) {
                    Text("Light Meter")
                        .font(PCorpFont.display(34, weight: .semibold))
                        .foregroundStyle(.white)
                    HStack(spacing: 7) {
                        Image("p_logo")
                            .renderingMode(.template)
                            .resizable()
                            .scaledToFit()
                            .frame(height: 12)
                        Text("POWERED BY P CORP")
                            .font(PCorpFont.label(10))
                            .trackedLabel(2)
                    }
                    .foregroundStyle(Color.white.opacity(0.55))
                }
                .opacity(textShown ? 1 : 0)
                .offset(y: textShown ? 0 : 10)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { finish() }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Light Meter, powered by P Corp")
        .task { await play() }
    }

    private func play() async {
        if reduceMotion {
            ringTrim = 1; boxShown = true; dotShown = true
            withAnimation(.easeOut(duration: 0.3)) { textShown = true }
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            finish()
            return
        }
        withAnimation(.easeInOut(duration: 0.85)) { ringTrim = 1 }
        try? await Task.sleep(nanoseconds: 450_000_000)
        withAnimation(.spring(response: 0.42, dampingFraction: 0.72)) { boxShown = true }
        try? await Task.sleep(nanoseconds: 300_000_000)
        withAnimation(.spring(response: 0.32, dampingFraction: 0.55)) { dotShown = true }
        UIImpactFeedbackGenerator(style: .soft).impactOccurred()
        try? await Task.sleep(nanoseconds: 150_000_000)
        withAnimation(.easeOut(duration: 0.5)) { textShown = true }
        try? await Task.sleep(nanoseconds: 1_050_000_000)
        #if DEBUG
        // Simulator check only: keep the finished opening on screen for a screenshot.
        if ProcessInfo.processInfo.environment["LIGHTMETER_HOLD_OPENING"] != nil { return }
        #endif
        finish()
    }

    private func finish() {
        guard !finished else { return }
        finished = true
        onFinished()
    }
}
