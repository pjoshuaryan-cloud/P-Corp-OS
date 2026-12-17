import PCorpKit
import SwiftUI

/// Light Meter (2026-12-17): standalone app for on set. Same engine and look as the Light Meter tab in
/// P Corp OS -- both use PCorpKit's LightMeterView -- but opens straight to the meter, needs no sign-in
/// and no network. Its readings and calibration live in this app's own storage, separate from the tab's.
@main
struct LightMeterApp: App {
    var body: some Scene {
        WindowGroup {
            LightMeterRoot()
        }
    }
}

private struct LightMeterRoot: View {
    @Environment(\.colorScheme) private var colorScheme
    @State private var showOpening = true

    var body: some View {
        let theme: AppTheme = colorScheme == .dark ? .dark : .light
        ZStack {
            // The meter is there from the start, so the camera warms up behind the opening.
            LightMeterView()
                .environment(\.appTheme, theme)
                .background(theme.background.ignoresSafeArea(.container))
            if showOpening {
                OpeningView { withAnimation(.easeOut(duration: 0.45)) { showOpening = false } }
                    .transition(.opacity)
                    .zIndex(1)
            }
        }
        .statusBarHidden(showOpening)
    }
}
