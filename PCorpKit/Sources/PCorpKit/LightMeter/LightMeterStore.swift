#if os(iOS)
import Combine
import Foundation

/// Light Meter (2026-12-15): everything the tab keeps on the phone -- the A7 IV settings Josh is
/// shooting at, calibration points, and saved readings. One JSON file in Application Support; nothing
/// goes to the backend yet (POST using the readings is phase 3).
struct CameraSettings: Codable, Equatable {
    var iso: Double = 800
    var shutter: Double = 1.0 / 50
    var aperture: Double = 2.8
    var ndStops: Double = 0
    /// Where Josh wants mid grey relative to the camera meter's 0. His "NEW MAIN GRADE" Sony LUTs
    /// put an S-Log3 grey card at Sony's standard exposure (0) right on mid grey (checked 2026-12-15:
    /// out ~0.40), and +1 at ~0.55, so 0 is the default.
    var targetStops: Double = 0

    var ev100: Double { Exposure.cameraEV100(aperture: aperture, shutter: shutter, iso: iso, ndStops: ndStops) }
}

private struct StoredMeter: Codable {
    var settings = CameraSettings()
    var calibration: [CalibrationPoint] = []
    var readings: [MeterResult] = []
}

@MainActor
final class LightMeterStore: ObservableObject {
    @Published var settings = CameraSettings() { didSet { save() } }
    @Published private(set) var calibrationPoints: [CalibrationPoint] = []
    @Published private(set) var readings: [MeterResult] = []
    @Published private(set) var calibration = MeterCalibration()

    private let url: URL

    init(fileName: String = "light_meter.json") {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        url = dir.appendingPathComponent(fileName)
        if let data = try? Data(contentsOf: url), let stored = try? JSONDecoder().decode(StoredMeter.self, from: data) {
            settings = stored.settings
            calibrationPoints = stored.calibration
            readings = stored.readings
        }
        calibration = MeterCalibration.fit(calibrationPoints)
    }

    /// Turns a raw phone reading into A7 IV settings using the current calibration.
    func result(from raw: RawMeterReading, setup: String) -> MeterResult {
        let cal = calibration
        return MeterResult(
            setup: setup,
            phoneKelvin: raw.kelvin,
            phoneTint: raw.tint,
            phoneEV100: raw.ev100,
            sonyKelvin: A7IV.roundKelvin(cal.sonyKelvin(phoneKelvin: raw.kelvin)),
            sonyGM: cal.canGiveGM ? A7IV.roundGM(cal.sonyGM(phoneTint: raw.tint)) : nil,
            calibrated: cal.colourPoints > 0,
            reference: raw.reference
        )
    }

    /// Stops the camera is over (+) or under (-) Josh's target, for a phone reading.
    func stopsOverTarget(phoneEV100: Double) -> Double {
        let scene = calibration.sceneEV100(phoneEV100: phoneEV100)
        return scene - settings.ev100 - settings.targetStops
    }

    func save(_ r: MeterResult) { readings.insert(r, at: 0); save() }

    func deleteReading(_ id: UUID) { readings.removeAll { $0.id == id }; save() }

    func addCalibration(_ p: CalibrationPoint) {
        calibrationPoints.append(p)
        calibration = MeterCalibration.fit(calibrationPoints)
        save()
    }

    func deleteCalibration(_ id: UUID) {
        calibrationPoints.removeAll { $0.id == id }
        calibration = MeterCalibration.fit(calibrationPoints)
        save()
    }

    /// The saved reading in the same setup that differs most from `r`, if any differ enough to mean
    /// two different lights are on the card.
    func mixedLightPartner(for r: MeterResult) -> MeterResult? {
        let setup = r.setup.trimmingCharacters(in: .whitespaces).lowercased()
        guard !setup.isEmpty else { return nil }
        return readings
            .filter { $0.id != r.id && $0.setup.trimmingCharacters(in: .whitespaces).lowercased() == setup && MixedLight.differ($0, r) }
            .max { abs(Mired.from(kelvin: $0.phoneKelvin) - Mired.from(kelvin: r.phoneKelvin)) < abs(Mired.from(kelvin: $1.phoneKelvin) - Mired.from(kelvin: r.phoneKelvin)) }
    }

    private func save() {
        let stored = StoredMeter(settings: settings, calibration: calibrationPoints, readings: readings)
        if let data = try? JSONEncoder().encode(stored) { try? data.write(to: url, options: .atomic) }
    }
}
#endif
