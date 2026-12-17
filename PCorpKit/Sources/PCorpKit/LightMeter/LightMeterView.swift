#if os(iOS)
import SwiftUI

/// The Light Meter tab (2026-12-15, phases 1-2). Aim the box at a grey card, tap Read, get A7 IV
/// white balance (Kelvin + G-M) and how far the camera is from Josh's S-Log3 exposure target.
/// Calibration teaches it how this phone reads against his A7 IV; until then Kelvin is the phone's
/// own number and G-M isn't given at all. Maths: LightMeterMath.swift. Camera: LightMeterCamera.swift.
public struct LightMeterView: View {
    public init() {}

    @Environment(\.appTheme) private var theme
    @StateObject private var camera = LightMeterCamera()
    @StateObject private var store = LightMeterStore()
    @State private var lastRaw: RawMeterReading?
    @State private var current: MeterResult?
    @State private var errorText: String?
    @State private var setupName = ""
    @State private var savedID: UUID?
    @State private var showCalibrate = false
    @State private var pendingDelete: CalibrationPoint?
    @AppStorage("lightMeter.reference") private var referenceRaw = MeterReference.paper.rawValue
    private var reference: MeterReference { MeterReference(rawValue: referenceRaw) ?? .paper }

    public var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            Divider().overlay(theme.divider)
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    Picker("Read against", selection: $referenceRaw) {
                        ForEach(MeterReference.allCases) { Text($0.label).tag($0.rawValue) }
                    }
                    .pickerStyle(.segmented)
                    Text(referenceHint)
                        .font(PCorpFont.body(12))
                        .foregroundStyle(reference == .scene ? theme.statusHot : theme.textSecondary)
                    viewfinder
                    readButton
                    if let errorText {
                        Text(errorText)
                            .font(PCorpFont.body(13))
                            .foregroundStyle(theme.statusRisk)
                    }
                    if let current { resultCard(current) }
                    section("YOUR A7 IV SETTINGS") { settingsCard }
                    section("CALIBRATION") { calibrationCard }
                    if !store.readings.isEmpty {
                        section("SAVED READINGS") { savedList }
                    }
                }
                .padding(20)
            }
            .scrollDismissesKeyboard(.interactively)
        }
        .task { await camera.start() }
        .onDisappear { camera.stop() }
        .sheet(isPresented: $showCalibrate) {
            if let lastRaw {
                CalibrationSheet(raw: lastRaw, defaults: store.settings) { point in
                    store.addCalibration(point)
                    current = store.result(from: lastRaw, setup: setupName)
                }
            }
        }
        .confirmationDialog("Remove this calibration point?", isPresented: Binding(get: { pendingDelete != nil }, set: { if !$0 { pendingDelete = nil } }), titleVisibility: .visible) {
            Button("Remove", role: .destructive) {
                if let p = pendingDelete { store.deleteCalibration(p.id) }
                if let lastRaw { current = store.result(from: lastRaw, setup: setupName) }
                pendingDelete = nil
            }
        }
    }

    // MARK: - header

    private var header: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Light Meter")
                .font(PCorpFont.display(24))
                .foregroundStyle(theme.textPrimary)
            Text("White balance and exposure for the Sony A7 IV")
                .font(PCorpFont.body(13))
                .foregroundStyle(theme.textSecondary)
        }
        .padding(24)
    }

    // MARK: - camera

    private var viewfinder: some View {
        ZStack {
            if camera.isRunning {
                LightMeterPreview(session: camera.session)
            } else {
                Rectangle().fill(theme.surfaceElevated)
                Text(camera.setupError ?? "Starting camera…")
                    .font(PCorpFont.body(13))
                    .foregroundStyle(theme.textSecondary)
                    .multilineTextAlignment(.center)
                    .padding(24)
            }
            if camera.isRunning && !reference.usesBox {
                Text("Point at the scene")
                    .font(PCorpFont.body(11, weight: .semibold))
                    .foregroundStyle(.white)
                    .shadow(color: .black.opacity(0.8), radius: 2)
                    .frame(maxHeight: .infinity, alignment: .bottom)
                    .padding(.bottom, 14)
            }
            if camera.isRunning && reference.usesBox { GeometryReader { geo in
                let side = geo.size.width / 4
                RoundedRectangle(cornerRadius: 3)
                    .stroke(Color.white, lineWidth: 2)
                    .shadow(color: .black.opacity(0.6), radius: 2)
                    .frame(width: side, height: side)
                    .position(x: geo.size.width / 2, y: geo.size.height / 2)
                Text(reference == .paper ? "Fill the box with white paper" : "Fill the box with your grey card")
                    .font(PCorpFont.body(11, weight: .semibold))
                    .foregroundStyle(.white)
                    .shadow(color: .black.opacity(0.8), radius: 2)
                    .position(x: geo.size.width / 2, y: geo.size.height / 2 + side / 2 + 16)
            } }
        }
        .aspectRatio(3.0 / 4.0, contentMode: .fit)
        .frame(maxWidth: 280)
        .clipShape(RoundedRectangle(cornerRadius: Radius.lg))
        .frame(maxWidth: .infinity)
    }

    private var readButton: some View {
        Button {
            Task { await read() }
        } label: {
            HStack(spacing: 8) {
                if camera.isMeasuring { ProgressView().tint(theme.accentText) }
                Text(camera.isMeasuring ? "Reading…" : "Read")
            }
            .frame(maxWidth: .infinity)
        }
        .buttonStyle(.actionFilled)
        .disabled(!camera.isRunning || camera.isMeasuring)
    }

    private func read() async {
        errorText = nil
        do {
            let raw = try await camera.measure(reference)
            lastRaw = raw
            current = store.result(from: raw, setup: setupName)
            savedID = nil
        } catch {
            errorText = error.localizedDescription
        }
    }

    // MARK: - result

    private func resultCard(_ r: MeterResult) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .firstTextBaseline, spacing: 18) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(verbatim: "\(r.sonyKelvin)K")
                        .font(PCorpFont.display(40, weight: .bold))
                        .foregroundStyle(theme.textPrimary)
                    Text("C.Temp")
                        .font(PCorpFont.label(10)).trackedLabel(1.2)
                        .foregroundStyle(theme.textSecondary)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(r.sonyGM.map { A7IV.gmText($0) } ?? "—")
                        .font(PCorpFont.display(40, weight: .bold))
                        .foregroundStyle(theme.textPrimary)
                    Text("G-M")
                        .font(PCorpFont.label(10)).trackedLabel(1.2)
                        .foregroundStyle(theme.textSecondary)
                }
            }
            Text(calibrationLine(r))
                .font(PCorpFont.body(12))
                .foregroundStyle(r.calibrated ? theme.textSecondary : theme.statusHot)

            if r.reference == .scene {
                Text("Scene reading: the phone's own guess, like auto white balance. Coloured walls, floors or a strong colour in frame pull it off. For a setting to trust, read White paper where your subject is.")
                    .font(PCorpFont.body(12))
                    .foregroundStyle(theme.statusHot)
            }

            Divider().overlay(theme.divider)
            exposureLine(r)

            if let partner = store.mixedLightPartner(for: r) {
                Text("Mixed light: \"\(partner.setup)\" also read \(partner.sonyKelvin)K\(partner.sonyGM.map { " " + A7IV.gmText($0) } ?? "") on the card. Two different lights are hitting it, so no single white balance is right for both sides.")
                    .font(PCorpFont.body(12))
                    .foregroundStyle(theme.statusHot)
            }

            Divider().overlay(theme.divider)
            HStack(spacing: 10) {
                TextField("Setup name, e.g. Kitchen key side", text: $setupName)
                    .font(PCorpFont.body(14))
                    .textFieldStyle(.roundedBorder)
                Button(savedID == r.id ? "Saved" : "Save") {
                    var toSave = r
                    toSave.setup = setupName.trimmingCharacters(in: .whitespaces)
                    store.save(toSave)
                    savedID = r.id
                    current = toSave
                }
                .buttonStyle(.actionTinted)
                .disabled(savedID == r.id)
            }
            Text("Read the paper on each side of the subject under the same setup name and it will warn you if the light is mixed.")
                .font(PCorpFont.body(11))
                .foregroundStyle(theme.textTertiary)
        }
        .padding(18)
        .background(card)
    }

    private func calibrationLine(_ r: MeterResult) -> String {
        let phone = "Phone read \(Int(r.phoneKelvin.rounded()))K, tint \(signed(r.phoneTint, 1))."
        if !r.calibrated {
            return "\(phone) Not calibrated yet: the Kelvin is the phone's own guess, and G-M needs calibration first."
        }
        let cal = store.calibration
        let gmNote = cal.gmSlopeLearned ? "" : " G-M is an average until there are 3+ points in different light."
        return "\(phone) Calibrated from \(cal.colourPoints) point\(cal.colourPoints == 1 ? "" : "s").\(gmNote)"
    }

    @ViewBuilder
    private func exposureLine(_ r: MeterResult) -> some View {
        let over = store.stopsOverTarget(phoneEV100: r.phoneEV100)
        let s = store.settings
        VStack(alignment: .leading, spacing: 4) {
            if abs(over) < 0.17 {
                Text("Exposure: on target")
                    .font(PCorpFont.body(15, weight: .semibold))
                    .foregroundStyle(theme.statusGood)
            } else {
                Text(verbatim: "Exposure: \(String(format: "%.1f", abs(over))) stops \(over > 0 ? "over" : "under") target")
                    .font(PCorpFont.body(15, weight: .semibold))
                    .foregroundStyle(theme.textPrimary)
                let suggested = Exposure.suggestedAperture(current: s.aperture, stopsOver: over)
                let ndNote = over > 0 ? "or add \(String(format: "%.1f", over)) stops of ND" : "or take off ND / raise ISO"
                Text(suggested != s.aperture
                     ? "Try \(Exposure.apertureText(suggested)) at \(Exposure.shutterText(s.shutter)), ISO \(Int(s.iso)), \(ndNote)."
                     : "Aperture can't fix this on its own: \(ndNote).")
                    .font(PCorpFont.body(12))
                    .foregroundStyle(theme.textSecondary)
            }
            Text(store.calibration.exposurePoints > 0
                 ? "For your settings below, target \(signed(s.targetStops, 1)) vs the A7 IV meter."
                 : "Exposure isn't calibrated yet, so this can be off by up to a stop.")
                .font(PCorpFont.body(11))
                .foregroundStyle(store.calibration.exposurePoints > 0 ? theme.textTertiary : theme.statusHot)
        }
    }

    // MARK: - settings

    private var settingsCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            pickerRow("ISO", selection: $store.settings.iso, values: Exposure.slog3ISOs) { "\(Int($0))" }
            pickerRow("Shutter", selection: $store.settings.shutter, values: Exposure.shutters, text: Exposure.shutterText)
            pickerRow("Aperture", selection: $store.settings.aperture, values: Exposure.apertures, text: Exposure.apertureText)
            stepperRow("ND", value: $store.settings.ndStops, range: 0...10) { $0 == 0 ? "None" : String(format: "%.1f stops", $0) }
            stepperRow("Mid-grey target", value: $store.settings.targetStops, range: -1...3) { $0 == 0 ? "0 (meter zero)" : signed($0, 1) }
            Text("Your NEW MAIN GRADE Sony LUTs put S-Log3 mid grey at 0 right where they expect it; at +1 it comes out noticeably brighter. Raise the target only if you like to expose brighter and pull down in the grade.")
                .font(PCorpFont.body(11))
                .foregroundStyle(theme.textTertiary)
        }
        .padding(16)
        .background(card)
    }

    private func pickerRow(_ label: String, selection: Binding<Double>, values: [Double], text: @escaping (Double) -> String) -> some View {
        HStack {
            Text(label).font(PCorpFont.body(14)).foregroundStyle(theme.textPrimary)
            Spacer()
            Picker(label, selection: selection) {
                ForEach(values, id: \.self) { Text(text($0)).tag($0) }
            }
            .pickerStyle(.menu)
        }
    }

    private func stepperRow(_ label: String, value: Binding<Double>, range: ClosedRange<Double>, text: (Double) -> String) -> some View {
        Stepper(value: value, in: range, step: 1.0 / 3.0) {
            HStack {
                Text(label).font(PCorpFont.body(14)).foregroundStyle(theme.textPrimary)
                Spacer()
                Text(text(value.wrappedValue)).font(PCorpFont.mono(13)).foregroundStyle(theme.textSecondary)
            }
        }
    }

    // MARK: - calibration

    private var calibrationCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(calibrationSummary)
                .font(PCorpFont.body(13))
                .foregroundStyle(theme.textPrimary)
            if let loo = MeterCalibration.leaveOneOutError(store.calibrationPoints) {
                Text(verbatim: "Honest accuracy, tested on each point with that point left out: ±\(Int(loo.kelvin.rounded()))K, ±\(String(format: "%.1f", loo.gm)) G-M\(loo.stops.map { ", ±" + String(format: "%.1f", $0) + " stops" } ?? "").")
                    .font(PCorpFont.body(12, weight: .semibold))
                    .foregroundStyle(theme.textSecondary)
            }
            Text("How: in one light, read a sheet of white paper here (White paper mode), then on the A7 IV do a custom white balance off the same sheet (MENU > Exposure/Color > White Balance > Custom > set). The camera shows the Kelvin and G-M it found. Tap Add point and type them in. Do this in 4–6 different lights: daylight, shade, tungsten, your LED panels. Always use the same kind of paper.")
                .font(PCorpFont.body(12))
                .foregroundStyle(theme.textSecondary)
            Button("Add point from the last reading") { showCalibrate = true }
                .buttonStyle(.actionTinted)
                .disabled(lastRaw == nil || lastRaw?.reference == .scene)
            if lastRaw == nil || lastRaw?.reference == .scene {
                Text(lastRaw == nil ? "Take a White paper reading first." : "Calibrate from a White paper reading, not Scene.")
                    .font(PCorpFont.body(11))
                    .foregroundStyle(theme.textTertiary)
            }
            ForEach(store.calibrationPoints) { p in
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(p.label.isEmpty ? "Point" : p.label)
                            .font(PCorpFont.body(13, weight: .semibold))
                            .foregroundStyle(theme.textPrimary)
                        Text(verbatim: "Phone \(Int(p.phoneKelvin.rounded()))K tint \(signed(p.phoneTint, 1))  →  A7 IV \(Int(p.sonyKelvin))K \(A7IV.gmText(p.sonyGM))\(p.cameraEV100 != nil ? "  · exposure" : "")")
                            .font(PCorpFont.mono(11))
                            .foregroundStyle(theme.textSecondary)
                    }
                    Spacer()
                    Button { pendingDelete = p } label: {
                        Image(systemName: "trash").foregroundStyle(theme.textTertiary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Remove \(p.label)")
                }
            }
        }
        .padding(16)
        .background(card)
    }

    private var referenceHint: String {
        switch reference {
        case .paper: return "Hold plain white printer paper where your subject is, facing the camera position, and fill the box with it."
        case .card: return "Hold an 18% grey card where your subject is and fill the box with it."
        case .scene: return "Quick and rough: reads the room the way auto white balance does. No paper needed, but coloured surfaces fool it."
        }
    }

    private var calibrationSummary: String {
        let cal = store.calibration
        switch cal.colourPoints {
        case 0: return "Not calibrated. Readings are the phone's own and G-M isn't shown yet."
        case 1, 2: return "\(cal.colourPoints) point\(cal.colourPoints == 1 ? "" : "s"). Add more in different light. From 3 points it can show you its real accuracy."
        default: return "\(cal.colourPoints) points\(cal.exposurePoints > 0 ? ", \(cal.exposurePoints) with exposure" : ", none with exposure yet")."
        }
    }

    // MARK: - saved

    private var savedList: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(store.readings) { r in
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(r.setup.isEmpty ? "Unnamed" : r.setup)
                            .font(PCorpFont.body(13, weight: .semibold))
                            .foregroundStyle(theme.textPrimary)
                        Text(r.date.formatted(date: .abbreviated, time: .shortened))
                            .font(PCorpFont.body(11))
                            .foregroundStyle(theme.textTertiary)
                    }
                    Spacer()
                    Text(verbatim: "\(r.sonyKelvin)K \(r.sonyGM.map { A7IV.gmText($0) } ?? "")")
                        .font(PCorpFont.mono(13))
                        .foregroundStyle(theme.textSecondary)
                    Button { store.deleteReading(r.id) } label: {
                        Image(systemName: "xmark.circle").foregroundStyle(theme.textTertiary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Delete reading")
                }
            }
        }
        .padding(16)
        .background(card)
    }

    // MARK: - bits

    private var card: some View {
        RoundedRectangle(cornerRadius: Radius.lg)
            .fill(theme.surfaceElevated)
            .overlay(RoundedRectangle(cornerRadius: Radius.lg).stroke(theme.surfaceBorder, lineWidth: 1))
    }

    @ViewBuilder
    private func section<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title)
                .font(PCorpFont.label(10))
                .trackedLabel(1.2)
                .foregroundStyle(theme.textSecondary)
            content()
        }
    }
}

func signed(_ v: Double, _ decimals: Int) -> String {
    String(format: "%+.\(decimals)f", v)
}

/// Enter what the A7 IV's custom white balance found for the same card, and optionally the camera's
/// exposure when its meter read 0 on the card.
private struct CalibrationSheet: View {
    let raw: RawMeterReading
    let onSave: (CalibrationPoint) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var label = ""
    @State private var kelvinText = ""
    @State private var gmText = ""
    @State private var withExposure = true
    @State private var cam: CameraSettings

    init(raw: RawMeterReading, defaults: CameraSettings, onSave: @escaping (CalibrationPoint) -> Void) {
        self.raw = raw
        self.onSave = onSave
        _cam = State(initialValue: defaults)
    }

    private var kelvin: Double? {
        guard let k = Double(kelvinText.trimmingCharacters(in: .whitespaces)), A7IV.kelvinRange.contains(Int(k)) else { return nil }
        return k
    }

    private var gm: Double? { A7IV.parseGM(gmText) }

    var body: some View {
        NavigationStack {
            Form {
                Section("This phone read (\(raw.reference.label))") {
                    Text(verbatim: "\(Int(raw.kelvin.rounded()))K, tint \(signed(raw.tint, 1))")
                }
                Section {
                    TextField("Light, e.g. Daylight window", text: $label)
                    TextField("Kelvin, e.g. 5300", text: $kelvinText)
                        .keyboardType(.numberPad)
                    TextField("G-M, e.g. M1 or G0.5 or 0", text: $gmText)
                        .textInputAutocapitalization(.characters)
                        .autocorrectionDisabled()
                } header: {
                    Text("The A7 IV's custom white balance found")
                } footer: {
                    Text("Same \(raw.reference == .paper ? "paper" : "card"), same light, without moving it. The A7 IV shows these right after \"Captured the custom WB data\".")
                }
                Section {
                    Toggle("Also calibrate exposure", isOn: $withExposure)
                    if withExposure {
                        Picker("ISO", selection: $cam.iso) { ForEach(Exposure.slog3ISOs, id: \.self) { Text(verbatim: "\(Int($0))").tag($0) } }
                        Picker("Shutter", selection: $cam.shutter) { ForEach(Exposure.shutters, id: \.self) { Text(Exposure.shutterText($0)).tag($0) } }
                        Picker("Aperture", selection: $cam.aperture) { ForEach(Exposure.apertures, id: \.self) { Text(Exposure.apertureText($0)).tag($0) } }
                        Stepper(value: $cam.ndStops, in: 0...10, step: 1.0 / 3.0) {
                            Text(cam.ndStops == 0 ? "ND: none" : String(format: "ND: %.1f stops", cam.ndStops))
                        }
                    }
                } footer: {
                    if withExposure {
                        Text("On the A7 IV, spot-meter the \(raw.reference == .paper ? "paper" : "card") and set the camera so the meter reads \(raw.reference.cameraMeterText), then enter those settings.\(raw.reference == .paper ? " (+2.3 because white paper is about 2.3 stops brighter than mid grey.)" : "")")
                    }
                }
            }
            .navigationTitle("Calibration point")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Add") {
                        guard let kelvin, let gm else { return }
                        onSave(CalibrationPoint(
                            label: label.trimmingCharacters(in: .whitespaces),
                            phoneKelvin: raw.kelvin,
                            phoneTint: raw.tint,
                            sonyKelvin: kelvin,
                            sonyGM: gm,
                            phoneEV100: withExposure ? raw.ev100 : nil,
                            cameraEV100: withExposure ? cam.ev100 : nil,
                            reference: raw.reference
                        ))
                        dismiss()
                    }
                    .disabled(kelvin == nil || gm == nil)
                }
            }
        }
    }
}
#endif
