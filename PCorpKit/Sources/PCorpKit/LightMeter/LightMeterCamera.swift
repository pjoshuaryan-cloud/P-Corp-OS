#if os(iOS)
import AVFoundation
import Combine
import SwiftUI
import UIKit

/// Light Meter camera (2026-12-15). Three references (MeterReference): Scene, White paper, Grey card.
/// Paper and card use the box method below; Scene reads the phone's own auto white balance.
/// Box method: reads a grey card in the centre box and returns the phone's own
/// white-balance reading and exposure. Method: lock exposure on the card, then lock the white balance
/// and adjust its gains in a loop until the card in the box comes out neutral (R = G = B). Those gains
/// ARE the white balance of the light on the card; iOS turns them into Kelvin + tint. This uses only
/// the box, so a coloured wall elsewhere in the frame can't fool it the way auto white balance can.
///
/// The box is the centre square, a quarter of the frame's short side wide. The preset is 640x480
/// (4:3) and the preview is 3:4 portrait, so the box drawn on screen is exactly the pixels measured.
struct RawMeterReading: Equatable {
    var kelvin: Double
    var tint: Double
    var ev100: Double
    var boxLinear: Double
    var reference: MeterReference
}

/// Each error carries the measured number behind it, shown in the message, so a failed reading on
/// set says exactly why (2026-12-15: Josh's first real try failed with a red error and no way to tell
/// which check tripped).
enum MeterError: LocalizedError {
    case noCamera, notAllowed
    case tooBright(Double), tooDark(Double), notUniform(Double)
    case outOfRange(rg: Double, bg: Double, limit: Bool)
    case noFrames(Int)

    var errorDescription: String? {
        switch self {
        case .noCamera: return "No camera here (the Simulator has none). Use the real iPhone."
        case .notAllowed: return "Camera access is off for P Corp. Turn it on in Settings > P Corp OS."
        case .tooBright(let v): return "The card is too bright in the box (clipping). Step back or angle the card a little. [brightest channel \(String(format: "%.2f", v))]"
        case .tooDark(let v): return "The card is too dark in the box. Get more light on it or move closer. [brightness \(String(format: "%.3f", v))]"
        case .notUniform(let v): return "The box isn't all grey card. Fill the whole box with the card, flat and evenly lit, no glare. [unevenness \(Int((v * 100).rounded()))%]"
        case .outOfRange(let rg, let bg, let limit): return limit
            ? "This light is beyond what the phone can balance. It's very strongly coloured. [R/G \(String(format: "%.2f", rg)), B/G \(String(format: "%.2f", bg)), at limit]"
            : "Couldn't get the white to settle. Hold the phone and the white still, fill the whole box with it, and try again. [R/G \(String(format: "%.2f", rg)), B/G \(String(format: "%.2f", bg))]"
        case .noFrames(let n): return "The camera stopped sending pictures. Try again. [frames seen \(n)]"
        }
    }
}

/// Average of the box from one video frame, in linear light.
struct BoxStats {
    var r: Double, g: Double, b: Double
    /// Spread of brightness across the box (coefficient of variation) -- a flat grey card is low.
    var unevenness: Double
    /// Average brightness of the whole frame (linear), for Scene mode's exposure.
    var wholeLuma: Double
    /// Counts up with every frame -- how measure() knows a frame is newer than a settings change.
    var frame: Int
    var luma: Double { 0.2126 * r + 0.7152 * g + 0.0722 * b }
}

@MainActor
final class LightMeterCamera: NSObject, ObservableObject {
    @Published private(set) var isRunning = false
    @Published private(set) var isMeasuring = false
    @Published private(set) var setupError: String?

    let session = AVCaptureSession()
    private var device: AVCaptureDevice?
    private let output = AVCaptureVideoDataOutput()
    private let frameQueue = DispatchQueue(label: "lightmeter.frames")
    private let sessionQueue = DispatchQueue(label: "lightmeter.session")
    private let latest = LatestStats()
    private var configured = false

    func start() async {
        if isRunning { return }
        #if targetEnvironment(simulator)
        setupError = MeterError.noCamera.localizedDescription
        return
        #else
        let allowed: Bool
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized: allowed = true
        case .notDetermined: allowed = await AVCaptureDevice.requestAccess(for: .video)
        default: allowed = false
        }
        guard allowed else { setupError = MeterError.notAllowed.localizedDescription; return }
        if !configured {
            guard let dev = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
                  let input = try? AVCaptureDeviceInput(device: dev) else {
                setupError = MeterError.noCamera.localizedDescription
                return
            }
            session.beginConfiguration()
            session.sessionPreset = .vga640x480
            if session.canAddInput(input) { session.addInput(input) }
            output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            output.alwaysDiscardsLateVideoFrames = true
            output.setSampleBufferDelegate(latest, queue: frameQueue)
            if session.canAddOutput(output) { session.addOutput(output) }
            session.commitConfiguration()
            device = dev
            configured = true
        }
        let s = session
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            sessionQueue.async { s.startRunning(); c.resume() }
        }
        setupError = nil
        isRunning = true
        #endif
    }

    func stop() {
        guard isRunning else { return }
        let s = session
        sessionQueue.async { s.stopRunning() }
        isRunning = false
    }

    /// One full reading. Takes about 1-3 seconds. Always hands the camera back to auto afterwards.
    func measure(_ reference: MeterReference) async throws -> RawMeterReading {
        guard let dev = device, isRunning else { throw MeterError.noCamera }
        isMeasuring = true
        defer {
            isMeasuring = false
            restoreAuto(dev)
        }
        if reference == .scene { return try await measureScene(dev) }

        // 1. Auto exposure on the centre of the frame (the card), then hold it.
        try dev.lockForConfiguration()
        if dev.isExposurePointOfInterestSupported { dev.exposurePointOfInterest = CGPoint(x: 0.5, y: 0.5) }
        if dev.isExposureModeSupported(.continuousAutoExposure) { dev.exposureMode = .continuousAutoExposure }
        if dev.isWhiteBalanceModeSupported(.continuousAutoWhiteBalance) { dev.whiteBalanceMode = .continuousAutoWhiteBalance }
        dev.unlockForConfiguration()
        try await Task.sleep(nanoseconds: 900_000_000)
        try dev.lockForConfiguration()
        if dev.isExposureModeSupported(.locked) { dev.exposureMode = .locked }
        dev.unlockForConfiguration()

        // 2. Neutralise the box by adjusting locked white-balance gains.
        // v2 (2026-12-17, after Josh's first real read stuck at R/G 0.83, B/G 0.72): each step now waits
        // for the camera to confirm the new gains are live before measuring (v1 measured after a fixed
        // ~0.13 s and could read the OLD picture, then overshoot and never settle); steps are damped
        // (0.8 of the full correction) so they can't oscillate; and the attempt closest to neutral wins.
        var gains = dev.deviceWhiteBalanceGains
        var best: (gains: AVCaptureDevice.WhiteBalanceGains, stats: BoxStats, err: Double)?
        var clamped = false
        for _ in 0..<12 {
            try await setGains(gains, on: dev)
            let s = try await freshFrame()
            let err = max(abs(s.r / s.g - 1), abs(s.b / s.g - 1))
            if best == nil || err < best!.err { best = (gains, s, err) }
            if err < 0.008 { break }
            var next = gains
            next.redGain *= Float(pow(s.g / max(s.r, 1e-6), 0.8))
            next.blueGain *= Float(pow(s.g / max(s.b, 1e-6), 0.8))
            (next, clamped) = normalised(next, max: dev.maxWhiteBalanceGain)
            gains = next
        }
        guard let chosen = best else { throw MeterError.noFrames(0) }
        gains = chosen.gains
        let s = chosen.stats

        // 3. Sanity checks on the card itself.
        if max(s.r, s.g, s.b) > 0.85 { throw MeterError.tooBright(max(s.r, s.g, s.b)) }
        if s.luma < 0.01 { throw MeterError.tooDark(s.luma) }
        if s.unevenness > 0.2 { throw MeterError.notUniform(s.unevenness) }
        if abs(s.r / s.g - 1) > 0.04 || abs(s.b / s.g - 1) > 0.04 {
            // Didn't get the card neutral: either the gains hit their limit or it never settled.
            throw MeterError.outOfRange(rg: s.r / s.g, bg: s.b / s.g, limit: clamped)
        }
        _ = clamped

        // 4. Read it out.
        let tt = dev.temperatureAndTintValues(for: gains)
        let ev = Exposure.phoneSceneEV100(
            aperture: Double(dev.lensAperture),
            shutter: dev.exposureDuration.seconds,
            iso: Double(dev.iso),
            boxLinear: s.luma
        ) - reference.stopsAboveGrey
        return RawMeterReading(kelvin: Double(tt.temperature), tint: Double(tt.tint), ev100: ev, boxLinear: s.luma, reference: reference)
    }

    /// Scene mode: let the phone's own auto white balance and auto exposure settle on the whole frame,
    /// then read what they chose. No reference, so this is only as good as the phone's guess.
    private func measureScene(_ dev: AVCaptureDevice) async throws -> RawMeterReading {
        try dev.lockForConfiguration()
        if dev.isExposurePointOfInterestSupported { dev.exposurePointOfInterest = CGPoint(x: 0.5, y: 0.5) }
        if dev.isExposureModeSupported(.continuousAutoExposure) { dev.exposureMode = .continuousAutoExposure }
        if dev.isWhiteBalanceModeSupported(.continuousAutoWhiteBalance) { dev.whiteBalanceMode = .continuousAutoWhiteBalance }
        dev.unlockForConfiguration()
        try await Task.sleep(nanoseconds: 1_200_000_000)
        // Give auto white balance / exposure up to ~1.5 s more if they're still moving.
        for _ in 0..<15 where dev.isAdjustingWhiteBalance || dev.isAdjustingExposure {
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        let s = try await freshFrame()
        if s.wholeLuma < 0.003 { throw MeterError.tooDark(s.wholeLuma) }
        let tt = dev.temperatureAndTintValues(for: dev.deviceWhiteBalanceGains)
        // Average-scene metering, like any reflected meter: assume the frame averages to mid grey.
        let ev = Exposure.phoneSceneEV100(
            aperture: Double(dev.lensAperture),
            shutter: dev.exposureDuration.seconds,
            iso: Double(dev.iso),
            boxLinear: s.wholeLuma
        )
        return RawMeterReading(kelvin: Double(tt.temperature), tint: Double(tt.tint), ev100: ev, boxLinear: s.wholeLuma, reference: .scene)
    }

    // MARK: - helpers

    /// All gains must be between 1 and the device maximum. Scale so the smallest is 1, then clamp.
    private func normalised(_ g: AVCaptureDevice.WhiteBalanceGains, max maxGain: Float) -> (AVCaptureDevice.WhiteBalanceGains, Bool) {
        var out = g
        let lo = min(g.redGain, g.greenGain, g.blueGain)
        if lo > 0 { out.redGain /= lo; out.greenGain /= lo; out.blueGain /= lo }
        let before = out
        out.redGain = min(max(out.redGain, 1), maxGain)
        out.greenGain = min(max(out.greenGain, 1), maxGain)
        out.blueGain = min(max(out.blueGain, 1), maxGain)
        return (out, before.redGain != out.redGain || before.greenGain != out.greenGain || before.blueGain != out.blueGain)
    }

    /// Sets locked gains and returns once the camera says they're applied. The completion handler runs
    /// on a camera queue, so it is explicitly not main-actor (it only resumes the continuation).
    private func setGains(_ g: AVCaptureDevice.WhiteBalanceGains, on dev: AVCaptureDevice) async throws {
        let applied = AppliedFlag()
        try dev.lockForConfiguration()
        dev.setWhiteBalanceModeLocked(with: g, completionHandler: Self.handler(for: applied))
        dev.unlockForConfiguration()
        // Wait (up to 1.5 s) for the camera to say the gains are applied to the picture.
        for _ in 0..<75 where !applied.isSet {
            try await Task.sleep(nanoseconds: 20_000_000)
        }
    }

    /// Built outside the main actor on purpose: the camera calls it on its own queue.
    nonisolated private static func handler(for flag: AppliedFlag) -> (CMTime) -> Void {
        { _ in flag.set() }
    }

    /// A frame captured well after the last settings change. Uses the frame counter, not timestamps
    /// (v1 compared frame times with the white-balance sync time; that wait could never finish if iOS
    /// gave no usable sync time -- the likely cause of Josh's first failed reading). Waits for 3 new
    /// frames (~130 ms at 30 fps), enough for the new gains to reach the picture.
    private func freshFrame() async throws -> BoxStats {
        let start = latest.read()?.frame ?? 0
        for _ in 0..<75 {
            try await Task.sleep(nanoseconds: 40_000_000)
            if let s = latest.read(), s.frame >= start + 3 { return s }
        }
        throw MeterError.noFrames((latest.read()?.frame ?? 0) - start)
    }

    private func restoreAuto(_ dev: AVCaptureDevice) {
        guard (try? dev.lockForConfiguration()) != nil else { return }
        if dev.isExposureModeSupported(.continuousAutoExposure) { dev.exposureMode = .continuousAutoExposure }
        if dev.isWhiteBalanceModeSupported(.continuousAutoWhiteBalance) { dev.whiteBalanceMode = .continuousAutoWhiteBalance }
        dev.unlockForConfiguration()
    }
}

/// Set from the camera's queue when locked white-balance gains have reached the picture.
private final class AppliedFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    var isSet: Bool { lock.lock(); defer { lock.unlock() }; return value }
    func set() { lock.lock(); value = true; lock.unlock() }
}

/// Receives frames on the frame queue and keeps only the newest box average.
private final class LatestStats: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var stats: BoxStats?
    private var count = 0

    func read() -> BoxStats? {
        lock.lock(); defer { lock.unlock() }
        return stats
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        CVPixelBufferLockBaseAddress(pb, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(pb) else { return }
        let w = CVPixelBufferGetWidth(pb), h = CVPixelBufferGetHeight(pb)
        let row = CVPixelBufferGetBytesPerRow(pb)
        let side = min(w, h) / 4
        let x0 = (w - side) / 2, y0 = (h - side) / 2
        let px = base.assumingMemoryBound(to: UInt8.self)
        // Unevenness is measured on a 4x4 grid of block averages, not single pixels, so ordinary sensor
        // noise doesn't count -- only real differences across the box (card edge, glare, a shadow).
        let grid = 4
        var blocks = [Double](repeating: 0, count: grid * grid)
        var blockN = [Double](repeating: 0, count: grid * grid)
        var sr = 0.0, sg = 0.0, sb = 0.0, n = 0.0
        var y = y0
        while y < y0 + side {
            var x = x0
            while x < x0 + side {
                let o = y * row + x * 4  // BGRA
                let b = Exposure.srgbToLinear(Double(px[o]) / 255)
                let g = Exposure.srgbToLinear(Double(px[o + 1]) / 255)
                let r = Exposure.srgbToLinear(Double(px[o + 2]) / 255)
                let l = 0.2126 * r + 0.7152 * g + 0.0722 * b
                sr += r; sg += g; sb += b; n += 1
                let bi = min((y - y0) * grid / side, grid - 1) * grid + min((x - x0) * grid / side, grid - 1)
                blocks[bi] += l; blockN[bi] += 1
                x += 2
            }
            y += 2
        }
        guard n > 0 else { return }
        var wl = 0.0, wn = 0.0
        var yy = 0
        while yy < h {
            var xx = 0
            while xx < w {
                let o = yy * row + xx * 4
                wl += 0.2126 * Exposure.srgbToLinear(Double(px[o + 2]) / 255) + 0.7152 * Exposure.srgbToLinear(Double(px[o + 1]) / 255) + 0.0722 * Exposure.srgbToLinear(Double(px[o]) / 255)
                wn += 1
                xx += 8
            }
            yy += 8
        }
        let means = zip(blocks, blockN).compactMap { $1 > 0 ? $0 / $1 : nil }
        let m = means.reduce(0, +) / Double(max(means.count, 1))
        let sd = (means.map { ($0 - m) * ($0 - m) }.reduce(0, +) / Double(max(means.count, 1))).squareRoot()
        lock.lock()
        count += 1
        stats = BoxStats(r: sr / n, g: sg / n, b: sb / n, unevenness: m > 0 ? sd / m : 1, wholeLuma: wn > 0 ? wl / wn : 0, frame: count)
        lock.unlock()
    }
}

/// Live camera picture for the meter, 3:4, filling its frame.
struct LightMeterPreview: UIViewRepresentable {
    let session: AVCaptureSession

    func makeUIView(context: Context) -> PreviewView {
        let v = PreviewView()
        v.previewLayer.session = session
        v.previewLayer.videoGravity = .resizeAspectFill
        return v
    }

    func updateUIView(_ uiView: PreviewView, context: Context) {}

    final class PreviewView: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    }
}
#endif
