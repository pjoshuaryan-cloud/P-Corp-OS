import Foundation

/// Light Meter (2026-12-15, phases 1-2; moved to PCorpKit 2026-12-17 so the P Corp OS tab and the
/// standalone Light Meter app share it): the pure maths behind the Light Meter tab -- no camera, no UI,
/// so it can be checked on its own. The camera side (LightMeterCamera.swift) neutralises a grey card in
/// the target box and hands over the phone's own white-balance reading (Kelvin + tint) and exposure
/// (EV100). This file turns that into settings a Sony A7 IV can actually be set to, and learns, from
/// calibration points, how far this phone reads from Josh's A7 IV.
///
/// A7 IV limits (Sony's spec page): colour temperature 2500-9900 K in 100 K steps; colour filter G7 to
/// M7 in 57 steps, i.e. quarter steps. Here G-M is a Double, positive = G, negative = M.
enum A7IV {
    static let kelvinRange = 2500...9900
    static let gmLimit = 7.0

    static func roundKelvin(_ k: Double) -> Int {
        let stepped = Int((k / 100).rounded()) * 100
        return min(max(stepped, kelvinRange.lowerBound), kelvinRange.upperBound)
    }

    static func roundGM(_ gm: Double) -> Double {
        min(max((gm * 4).rounded() / 4, -gmLimit), gmLimit)
    }

    /// "G1.25", "M0.5", "0" -- how the camera's own screen writes it.
    static func gmText(_ gm: Double) -> String {
        let r = roundGM(gm)
        if r == 0 { return "0" }
        let n = abs(r)
        let num: String
        if n == n.rounded() { num = String(Int(n)) }
        else if n * 2 == (n * 2).rounded() { num = String(format: "%.1f", n) }
        else { num = String(format: "%.2f", n) }
        return (r > 0 ? "G" : "M") + num
    }

    /// Parses what Josh types from the camera: "M1", "g0.5", "-1.25", "0". Returns nil if unreadable.
    static func parseGM(_ text: String) -> Double? {
        var s = text.trimmingCharacters(in: .whitespaces).uppercased()
        if s.isEmpty { return nil }
        var sign = 1.0
        if s.hasPrefix("G") { s.removeFirst() } else if s.hasPrefix("M") { sign = -1; s.removeFirst() }
        guard let v = Double(s.trimmingCharacters(in: .whitespaces)) else { return nil }
        let gm = sign * v
        return abs(gm) <= gmLimit ? gm : nil
    }
}

/// What the meter reads against (2026-12-15: Josh has no grey card, so White paper and Scene were added).
/// - card: an 18 % grey card in the box.
/// - paper: plain white printer paper in the box. Same method as the card for colour. For exposure,
///   white paper reflects ~85-90 % vs the card's 18 %, about 2.3 stops brighter, so that is taken off.
///   Its slight tint (paper brighteners) cancels out in calibration because the A7 IV's custom white
///   balance reads the same paper.
/// - scene: no reference. The phone's own auto white balance on the whole frame -- rough, and pulled
///   off by coloured walls/floors -- plus average-scene exposure.
enum MeterReference: String, Codable, CaseIterable, Identifiable {
    case scene, paper, card
    var id: String { rawValue }

    var label: String {
        switch self {
        case .scene: return "Scene"
        case .paper: return "White paper"
        case .card: return "Grey card"
        }
    }

    var usesBox: Bool { self != .scene }

    /// How much brighter than an 18 % grey card the reference is, in stops.
    var stopsAboveGrey: Double {
        switch self {
        case .paper: return log2(0.88 / 0.18)
        case .card, .scene: return 0
        }
    }

    /// What the A7 IV's spot meter should read on this reference when grey is correctly exposed.
    var cameraMeterText: String {
        self == .paper ? "+2.3" : "0.0"
    }
}

/// Mired = 1,000,000 / Kelvin. Colour differences are even in mired, not Kelvin (100 K matters far
/// more at 3200 K than at 7000 K), so all fitting and "are these two lights different" checks use it.
enum Mired {
    static func from(kelvin k: Double) -> Double { 1_000_000 / k }
    static func toKelvin(_ m: Double) -> Double { 1_000_000 / m }
}

enum Exposure {
    /// EV at ISO 100 for a camera setting: log2(N^2 / t) - log2(ISO / 100). ND makes the camera need
    /// MORE light, i.e. the setting matches a brighter scene, so ND stops are added.
    static func cameraEV100(aperture n: Double, shutter t: Double, iso: Double, ndStops: Double) -> Double {
        log2(n * n / t) - log2(iso / 100) + ndStops
    }

    /// The scene EV100 at which a grey card in the box renders mid grey (18 %), from the phone's own
    /// exposure and how bright the card actually came out. `boxLinear` is the box's linear luminance
    /// (0-1). The phone's tone curve isn't exactly sRGB, so this has a constant error that calibration
    /// removes.
    static func phoneSceneEV100(aperture n: Double, shutter t: Double, iso: Double, boxLinear: Double) -> Double {
        log2(n * n / t) - log2(iso / 100) + log2(max(boxLinear, 1e-6) / 0.18)
    }

    /// sRGB-encoded 0-1 value to linear light.
    static func srgbToLinear(_ v: Double) -> Double {
        v <= 0.04045 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4)
    }

    /// Third-stop apertures from f/1.4 to f/22.
    static let apertures: [Double] = [1.4, 1.6, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0, 4.5, 5.0, 5.6, 6.3, 7.1, 8.0, 9.0, 10, 11, 13, 14, 16, 18, 20, 22]
    /// A7 IV S-Log3 can't go below ISO 800.
    static let slog3ISOs: [Double] = [800, 1000, 1250, 1600, 2000, 2500, 3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600]
    static let shutters: [Double] = [1.0 / 25, 1.0 / 30, 1.0 / 48, 1.0 / 50, 1.0 / 60, 1.0 / 100, 1.0 / 120, 1.0 / 125, 1.0 / 200, 1.0 / 250, 1.0 / 500, 1.0 / 1000]

    static func shutterText(_ t: Double) -> String { t >= 1 ? "\(Int(t))s" : "1/\(Int((1 / t).rounded()))" }
    static func apertureText(_ n: Double) -> String { n == n.rounded() && n >= 10 ? "f/\(Int(n))" : String(format: "f/%.1f", n) }

    /// The aperture (from the third-stop list) closest to the one that would put the camera on target
    /// with everything else unchanged. `stopsOver` > 0 means the camera is letting in too much light.
    static func suggestedAperture(current n: Double, stopsOver: Double) -> Double {
        let ideal = n * pow(2, stopsOver / 2)
        return apertures.min { abs(log2($0 / ideal)) < abs(log2($1 / ideal)) } ?? n
    }
}

/// One calibration point: the same grey card, same light, read by the phone and by the A7 IV.
struct CalibrationPoint: Codable, Identifiable, Equatable {
    var id = UUID()
    var date = Date()
    var label: String
    var phoneKelvin: Double
    var phoneTint: Double
    var sonyKelvin: Double
    var sonyGM: Double
    /// Exposure is optional per point: phone scene EV100 vs the camera's own setting when its meter
    /// read 0 on the card.
    var phoneEV100: Double?
    var cameraEV100: Double?
    /// What both cameras read (paper or card). Optional so older saved points still load.
    var reference: MeterReference?
}

/// What the calibration has learned. Colour temperature: sonyMired = a * phoneMired + b. G-M:
/// sonyGM = c * phoneTint + d. Exposure: cameraEV100 = phoneEV100 + e.
struct MeterCalibration: Equatable {
    var a = 1.0, b = 0.0
    var c = 0.0, d = 0.0
    var e = 0.0
    var colourPoints = 0
    /// G-M is only trusted once the slope is learned from real tint spread; before that it is offset-only.
    var gmSlopeLearned = false
    var exposurePoints = 0

    /// Before any calibration the G-M can't be given at all: the phone's tint scale and sign vs Sony's
    /// steps are unknown, and guessing would be worse than saying so.
    var canGiveGM: Bool { colourPoints > 0 }

    func sonyKelvin(phoneKelvin: Double) -> Double {
        Mired.toKelvin(a * Mired.from(kelvin: phoneKelvin) + b)
    }

    func sonyGM(phoneTint: Double) -> Double { c * phoneTint + d }

    func sceneEV100(phoneEV100: Double) -> Double { phoneEV100 + e }

    /// Fits from points. Fewer than 2 points, or points too close in colour to learn a slope from, fall
    /// back to an offset only (slope 1) -- a slope from points 10 mired apart would be mostly noise.
    static func fit(_ points: [CalibrationPoint]) -> MeterCalibration {
        var cal = MeterCalibration()
        cal.colourPoints = points.count
        if !points.isEmpty {
            let x = points.map { Mired.from(kelvin: $0.phoneKelvin) }
            let y = points.map { Mired.from(kelvin: $0.sonyKelvin) }
            if let (slope, icept) = linearFit(x, y, minSpread: 40) {
                cal.a = slope; cal.b = icept
            } else {
                cal.a = 1; cal.b = mean(zip(y, x).map { $0 - $1 })
            }
            let tx = points.map(\.phoneTint)
            let ty = points.map(\.sonyGM)
            if points.count >= 3, let (slope, icept) = linearFit(tx, ty, minSpread: 6) {
                cal.c = slope; cal.d = icept; cal.gmSlopeLearned = true
            } else {
                // Offset-only: assume no tint dependence, use the average Sony G-M seen so far.
                cal.c = 0; cal.d = mean(ty)
            }
        }
        let exp = points.compactMap { p -> Double? in
            guard let ph = p.phoneEV100, let cam = p.cameraEV100 else { return nil }
            return cam - ph
        }
        cal.exposurePoints = exp.count
        cal.e = exp.isEmpty ? 0 : mean(exp)
        return cal
    }

    /// Honest accuracy: for each point, fit on all the OTHER points and see how far off it predicts the
    /// one left out. Needs 3+ points. Returns typical (RMS) error in Kelvin at that point's own
    /// temperature, in G-M steps, and in stops.
    static func leaveOneOutError(_ points: [CalibrationPoint]) -> (kelvin: Double, gm: Double, stops: Double?)? {
        guard points.count >= 3 else { return nil }
        var kErr: [Double] = [], gErr: [Double] = [], eErr: [Double] = []
        for (i, p) in points.enumerated() {
            var others = points
            others.remove(at: i)
            let cal = fit(others)
            kErr.append(cal.sonyKelvin(phoneKelvin: p.phoneKelvin) - p.sonyKelvin)
            gErr.append(cal.sonyGM(phoneTint: p.phoneTint) - p.sonyGM)
            if let ph = p.phoneEV100, let cam = p.cameraEV100, cal.exposurePoints > 0 {
                eErr.append(cal.sceneEV100(phoneEV100: ph) - cam)
            }
        }
        return (rms(kErr), rms(gErr), eErr.isEmpty ? nil : rms(eErr))
    }
}

/// A finished reading, ready to show or save.
struct MeterResult: Codable, Identifiable, Equatable {
    var id = UUID()
    var date = Date()
    var setup: String
    var phoneKelvin: Double
    var phoneTint: Double
    var phoneEV100: Double
    var sonyKelvin: Int
    /// nil until calibrated -- see MeterCalibration.canGiveGM.
    var sonyGM: Double?
    var calibrated: Bool
    var reference: MeterReference?
}

enum MixedLight {
    /// Two readings of the same card in the same setup (e.g. key side and fill side) are different
    /// lights if they're more than ~12 mired apart (about 300 K at 5000 K) or a full G-M step apart.
    static let miredThreshold = 12.0
    static let gmThreshold = 1.0

    static func differ(_ x: MeterResult, _ y: MeterResult) -> Bool {
        let dm = abs(Mired.from(kelvin: x.phoneKelvin) - Mired.from(kelvin: y.phoneKelvin))
        if dm > miredThreshold { return true }
        if let gx = x.sonyGM, let gy = y.sonyGM, abs(gx - gy) >= gmThreshold { return true }
        return false
    }
}

// MARK: - small stats helpers

func mean(_ v: [Double]) -> Double { v.isEmpty ? 0 : v.reduce(0, +) / Double(v.count) }

func rms(_ v: [Double]) -> Double { v.isEmpty ? 0 : (v.map { $0 * $0 }.reduce(0, +) / Double(v.count)).squareRoot() }

/// Least-squares line, or nil if the x values span less than `minSpread` (too close to learn a slope).
func linearFit(_ x: [Double], _ y: [Double], minSpread: Double) -> (Double, Double)? {
    guard x.count >= 2, let lo = x.min(), let hi = x.max(), hi - lo >= minSpread else { return nil }
    let mx = mean(x), my = mean(y)
    let sxx = zip(x, x).map { ($0 - mx) * ($1 - mx) }.reduce(0, +)
    let sxy = zip(x, y).map { ($0 - mx) * ($1 - my) }.reduce(0, +)
    guard sxx > 0 else { return nil }
    let slope = sxy / sxx
    return (slope, my - slope * mx)
}
