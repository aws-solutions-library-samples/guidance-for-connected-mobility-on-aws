import AVFoundation
import CoreML
import XCTest
@testable import MeridianMotorsCompanion

/// The shipped listening pipeline end to end, minus the microphone: WAV buffers →
/// `AnalysisSession` (converter, rolling window, the bundled `HeyMeridian` Core ML model,
/// `WakeWordDecision`) → event (spec `2026-11-12-hey-meridian`, task 2.1).
///
/// Fixtures are Amazon Polly speech from the held-out test voices (never trained on), cut
/// from the corpus by `scripts/wakeword` and padded with silence. Accuracy is measured by
/// `WakeWordAccuracyTests` / `scripts/wakeword/kws.py test`, not here: these check that
/// the pipeline works and keeps its contract.
@MainActor
final class WakeWordListenerTests: XCTestCase {
    private static let fixtures = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("Fixtures/wakeword")

    /// Delivers a WAV's buffers from a background queue, as an audio tap would.
    final class FileSource: WakeWordAudioSource {
        let url: URL
        var resampleTo: Double?
        var startError: Error?
        private(set) var startCount = 0
        private(set) var stopCount = 0
        private(set) var stoppedAt: Date?
        private let queue = DispatchQueue(label: "test.wakeword.filesource")
        private var cancelled = false

        init(_ url: URL, resampleTo: Double? = nil) {
            self.url = url
            self.resampleTo = resampleTo
        }

        func start(_ handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
            startCount += 1
            if let startError { throw startError }
            cancelled = false
            let buffers = try Self.buffers(url: url, resampleTo: resampleTo)
            queue.async { [weak self] in
                for b in buffers {
                    if self?.cancelled ?? true { return }
                    handler(b)
                }
            }
        }

        func stop() {
            stopCount += 1
            stoppedAt = stoppedAt ?? Date()
            cancelled = true
        }

        static func buffers(url: URL, resampleTo: Double?) throws -> [AVAudioPCMBuffer] {
            let file = try AVAudioFile(forReading: url)
            var format = file.processingFormat
            let whole = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(file.length))!
            try file.read(into: whole)
            var pcm = whole
            if let rate = resampleTo {
                // The microphone delivers 48 kHz stereo-capable float audio: convert like it.
                format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 2, interleaved: false)!
                let conv = AVAudioConverter(from: whole.format, to: format)!
                let out = AVAudioPCMBuffer(pcmFormat: format,
                                           frameCapacity: AVAudioFrameCount(Double(whole.frameLength) * rate / whole.format.sampleRate) + 64)!
                var done = false
                _ = conv.convert(to: out, error: nil) { _, status in
                    if done { status.pointee = .endOfStream; return nil }
                    done = true
                    status.pointee = .haveData
                    return whole
                }
                pcm = out
            }
            let chunk = AVAudioFrameCount(format.sampleRate * 0.1)
            var result: [AVAudioPCMBuffer] = []
            var offset: AVAudioFrameCount = 0
            while offset < pcm.frameLength {
                let n = min(chunk, pcm.frameLength - offset)
                let b = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: n)!
                b.frameLength = n
                for ch in 0..<Int(format.channelCount) {
                    b.floatChannelData![ch].update(from: pcm.floatChannelData![ch] + Int(offset), count: Int(n))
                }
                result.append(b)
                offset += n
            }
            return result
        }
    }

    private func fixture(_ name: String) throws -> URL {
        let url = Self.fixtures.appendingPathComponent(name)
        try XCTSkipUnless(FileManager.default.fileExists(atPath: url.path), "missing fixture \(name)")
        return url
    }

    private func run(_ source: FileSource, wait seconds: TimeInterval) async throws -> (WakeWordListener, [WakeWordEvent], Bool?) {
        // A file ends; the stall watchdog would report that as a failure, so it's off here
        // (`testSourceThatStopsDeliveringIsReportedAsFailed` covers it).
        let listener = WakeWordListener(source: source, stallTimeout: nil)
        var events: [WakeWordEvent] = []
        var runningAtEvent: Bool?
        try listener.start { event in
            events.append(event)
            runningAtEvent = listener.isRunning
        }
        XCTAssertTrue(listener.isRunning)
        let deadline = Date().addingTimeInterval(seconds)
        while events.isEmpty, Date() < deadline {
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        return (listener, events, runningAtEvent)
    }

    func testBundledModelLoadsWithTheWakeLabel() throws {
        let model = try WakeWordModel.bundled()
        XCTAssertEqual(Set(model.labels), ["hey_meridian", "other_speech", "background"])
        XCTAssertEqual(model.labels[model.wakeIndex], "hey_meridian")
        XCTAssertNotNil(model.model.modelDescription.inputDescriptionsByName["audio"])
    }

    /// The label order lives in the model's metadata and `WakeWordModel` reads the wake index
    /// from it, never from a guessed position.
    func testModelMetadataCarriesTheLabelOrder() throws {
        let url = try XCTUnwrap(Bundle.main.url(forResource: WakeWordListener.modelResource, withExtension: "mlmodelc"))
        let meta = try MLModel(contentsOf: url).modelDescription.metadata[.creatorDefinedKey] as? [String: String]
        XCTAssertEqual(meta?["labels"], "background,hey_meridian,other_speech")
        XCTAssertEqual(meta?["window_samples"], String(WakeWordModel.windowSamples))
    }

    func testSilenceScoresLowAndAWindowScoresInRange() throws {
        let model = try WakeWordModel.bundled()
        let silence = [Float](repeating: 0, count: WakeWordModel.windowSamples)
        let score = try silence.withUnsafeBufferPointer { try model.wakeScore($0) }
        XCTAssertGreaterThanOrEqual(score, 0)
        XCTAssertLessThan(score, 0.5)
    }

    func testPositiveFixturesFireAndTheListenerStopsItselfFirst() async throws {
        for name in ["positive-alone.wav", "positive-question.wav"] {
            let source = FileSource(try fixture(name))
            let (listener, events, runningAtEvent) = try await run(source, wait: 15)
            guard case .detected(_, let score)? = events.first else {
                return XCTFail("\(name): no detection, events \(events)")
            }
            XCTAssertGreaterThanOrEqual(score, WakeWordDecision.Config.standard.threshold, name)
            XCTAssertEqual(events.count, 1, name)
            XCTAssertEqual(runningAtEvent, false, "\(name): stopped before reporting")
            XCTAssertGreaterThanOrEqual(source.stopCount, 1, "\(name): microphone released")
            XCTAssertFalse(listener.isRunning)
        }
    }

    func testMicrophoneFormatAudioIsConvertedAndStillFires() async throws {
        let source = FileSource(try fixture("positive-alone.wav"), resampleTo: 48_000)
        let (_, events, _) = try await run(source, wait: 15)
        guard case .detected? = events.first else { return XCTFail("no detection at 48 kHz: \(events)") }
    }

    func testNegativeFixturesDoNotFire() async throws {
        for name in ["negative-conversation.wav", "negative-meridian-of-portland.wav", "negative-sound-alike.wav"] {
            let (listener, events, _) = try await run(FileSource(try fixture(name)), wait: 6)
            XCTAssertEqual(events, [], name)
            listener.stop()
        }
    }

    func testStopBeforeDetectionDeliversNothingLater() async throws {
        let source = FileSource(try fixture("positive-alone.wav"))
        let listener = WakeWordListener(source: source, stallTimeout: nil)
        var events: [WakeWordEvent] = []
        try listener.start { events.append($0) }
        listener.stop()
        listener.stop()  // idempotent
        try await Task.sleep(nanoseconds: 3_000_000_000)
        XCTAssertEqual(events, [])
        XCTAssertFalse(listener.isRunning)
        XCTAssertGreaterThanOrEqual(source.stopCount, 1)
    }

    func testMissingModelThrowsAndNeverStartsTheSource() throws {
        let source = FileSource(Self.fixtures.appendingPathComponent("positive-alone.wav"))
        let listener = WakeWordListener(source: source, modelLoader: { throw NSError(domain: "test", code: 1) })
        XCTAssertThrowsError(try listener.start { _ in }) { error in
            XCTAssertEqual(error as? WakeWordListenerError, .modelUnavailable)
        }
        XCTAssertFalse(listener.isRunning)
        XCTAssertEqual(source.startCount, 0)
    }

    func testSourceFailureLeavesTheListenerStopped() throws {
        let source = FileSource(Self.fixtures.appendingPathComponent("positive-alone.wav"))
        source.startError = WakeWordListenerError.inputUnavailable
        let listener = WakeWordListener(source: source)
        XCTAssertThrowsError(try listener.start { _ in }) { error in
            XCTAssertEqual(error as? WakeWordListenerError, .inputUnavailable)
        }
        XCTAssertFalse(listener.isRunning)
    }

    /// Review C3: when the shared audio session is deactivated the engine stops delivering
    /// buffers without an error. The watchdog must turn that into `.failed` (and stop), so the
    /// controller can start again instead of showing "Listening" over a dead microphone.
    func testSourceThatStopsDeliveringIsReportedAsFailed() async throws {
        let source = FileSource(try fixture("negative-conversation.wav"))
        let listener = WakeWordListener(source: source, stallTimeout: 1.0)
        var events: [WakeWordEvent] = []
        try listener.start { events.append($0) }
        let deadline = Date().addingTimeInterval(10)
        while events.isEmpty, Date() < deadline { try await Task.sleep(nanoseconds: 100_000_000) }
        guard case .failed? = events.first else { return XCTFail("expected .failed, got \(events)") }
        XCTAssertFalse(listener.isRunning)
        XCTAssertGreaterThanOrEqual(source.stopCount, 1)
    }

    /// The model is loaded once per listener, not on every start (review S1).
    func testModelLoadsOncePerListener() throws {
        var loads = 0
        let source = FileSource(Self.fixtures.appendingPathComponent("positive-alone.wav"))
        let listener = WakeWordListener(source: source, modelLoader: { loads += 1; return try WakeWordModel.bundled() },
                                        stallTimeout: nil)
        try listener.start { _ in }; listener.stop()
        try listener.start { _ in }; listener.stop()
        XCTAssertEqual(loads, 1)
    }

    /// Cycle 2 Suggestion 1: whatever size the microphone's buffers are (iOS treats the tap's
    /// buffer size as a request), exactly one window is scored per 0.1 s hop, each ending on a hop.
    func testOneScoredWindowPerHopForAnyBufferSize() throws {
        let model = try WakeWordModel.bundled()
        let url = try fixture("positive-question.wav")
        for chunkSeconds in [0.021, 0.1, 0.35] {
            var ends: [Double] = []
            let lock = NSLock()
            let session = AnalysisSession(model: model, config: .init(threshold: 2, consecutive: 2, refractory: 2),
                                          onScore: { end, _ in lock.lock(); ends.append(end); lock.unlock() },
                                          report: { _ in })
            let file = try AVAudioFile(forReading: url)
            let all = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))!
            try file.read(into: all)
            let chunk = Int(16_000 * chunkSeconds)
            var pos = 0
            while pos < Int(all.frameLength) {
                let n = min(chunk, Int(all.frameLength) - pos)
                let b = AVAudioPCMBuffer(pcmFormat: all.format, frameCapacity: AVAudioFrameCount(n))!
                b.frameLength = AVAudioFrameCount(n)
                b.floatChannelData![0].update(from: all.floatChannelData![0] + pos, count: n)
                session.append(b)
                pos += n
            }
            let done = expectation(description: "drained")
            session.complete { done.fulfill() }
            wait(for: [done], timeout: 30)
            lock.lock(); let got = ends; lock.unlock()
            // Windows end on every 1,600-sample hop from the first one that has a full window behind it.
            let hop = 1_600
            let expected = Int(all.frameLength) / hop - WakeWordModel.windowSamples / hop
            XCTAssertEqual(got.count, expected, "chunk \(chunkSeconds) s")
            for (a, b) in zip(got, got.dropFirst()) {
                XCTAssertEqual(b - a, AnalysisSession.hopSeconds, accuracy: 1e-9, "chunk \(chunkSeconds) s")
            }
            for e in got {
                XCTAssertEqual((e / AnalysisSession.hopSeconds).rounded(), e / AnalysisSession.hopSeconds, accuracy: 1e-6)
            }
        }
    }
}
