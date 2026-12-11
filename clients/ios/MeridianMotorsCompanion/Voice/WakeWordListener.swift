import AVFoundation
import CoreML
import Foundation

/// What the wake-word listener reports. Its only output: no audio ever leaves it.
enum WakeWordEvent: Equatable {
    /// "Hey Meridian" heard. `windowEnd` is the firing window's end, in seconds since the
    /// listener started; `score` is that window's "hey_meridian" score.
    case detected(windowEnd: TimeInterval, score: Double)
    /// Listening stopped on an error (the microphone stopped delivering audio, the model
    /// failed). The controller may start again.
    case failed(String)
}

/// Why `WakeWordListening.start` can throw.
enum WakeWordListenerError: Error, Equatable {
    /// The bundled keyword model is missing, can't load, or doesn't have the expected labels.
    /// Retrying won't help: the controller reports the feature as unavailable.
    case modelUnavailable
    /// No usable microphone input right now (no route, 0 Hz format, engine refused to start).
    case inputUnavailable
}

/// Starts and stops wake-word listening. Main-actor confined.
@MainActor
protocol WakeWordListening: AnyObject {
    /// True from a successful `start` until `stop`, a detection or a failure.
    var isRunning: Bool { get }
    /// Start listening. Events arrive on the main actor. Before delivering `.detected` or
    /// `.failed` the listener has already stopped itself and released the microphone, so
    /// the voice session can open its own capture straight away.
    func start(onEvent: @escaping @MainActor (WakeWordEvent) -> Void) throws
    /// Stop listening and release the microphone. Idempotent.
    func stop()
}

/// Where the listener's audio comes from: the microphone in the app, WAV buffers in tests.
protocol WakeWordAudioSource: AnyObject {
    /// Start delivering buffers, in any PCM format (the listener converts). The handler may
    /// be called on any thread.
    func start(_ handler: @escaping (AVAudioPCMBuffer) -> Void) throws
    func stop()
}

// MARK: - Microphone source

/// The microphone, through its own `AVAudioEngine` input tap.
///
/// Never asks for permission: `WakeWordController` does that, only when the owner turns the
/// setting on. Uses the same audio-session setup as the voice session's `AudioCapture`, so
/// handing the microphone over on detection doesn't change the route.
///
/// If another part of the app deactivates the shared audio session (the voice session's
/// teardown does) or the route changes, the engine stops delivering buffers without an
/// error. The listener's stall watchdog catches that and reports `.failed`, and the
/// controller starts listening again.
final class MicrophoneWakeWordSource: WakeWordAudioSource {
    private let engine = AVAudioEngine()
    private let environment: AudioCapture.Environment
    private var running = false

    init(environment: AudioCapture.Environment = .live) {
        self.environment = environment
    }

    func start(_ handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        guard !running else { return }
        try environment.activateSession()
        // Same guards as AudioCapture: a missing input or a 0 Hz format would make
        // AVAudioEngine raise an uncatchable exception.
        guard environment.isInputAvailable() else { throw WakeWordListenerError.inputUnavailable }
        let format = environment.readInputFormat(engine)
        guard AudioFormatValidity.isUsable(format) else { throw WakeWordListenerError.inputUnavailable }
        let frames = AVAudioFrameCount(format.sampleRate * 0.1)
        engine.inputNode.installTap(onBus: 0, bufferSize: frames, format: format) { buffer, _ in
            handler(buffer)
        }
        do {
            try engine.start()
        } catch {
            engine.inputNode.removeTap(onBus: 0)
            throw WakeWordListenerError.inputUnavailable
        }
        running = true
    }

    func stop() {
        guard running else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        running = false
    }
}

// MARK: - Listener

/// Microphone → 16 kHz mono → `HeyMeridian` Core ML model every 0.1 s → `WakeWordDecision`.
///
/// Everything runs on the phone. Buffers are converted and scored on a private serial queue
/// (never the audio thread); events hop to the main actor. On a detection the listener
/// stops itself (removing the tap and stopping its engine) before reporting, so the voice
/// session can open the microphone at once.
@MainActor
final class WakeWordListener: WakeWordListening {
    /// Bundled model name (Xcode compiles `HeyMeridian.mlmodel` to `HeyMeridian.mlmodelc`).
    nonisolated static let modelResource = "HeyMeridian"
    /// No buffers for this long while running means the microphone stopped (see the source).
    nonisolated static let defaultStallTimeout: TimeInterval = 2.0

    private(set) var isRunning = false

    private let source: WakeWordAudioSource
    private let modelLoader: () throws -> WakeWordModel
    private let config: WakeWordDecision.Config
    private let stallTimeout: TimeInterval?
    private var model: WakeWordModel?
    private var session: AnalysisSession?
    private var watchdog: Task<Void, Never>?
    private var generation = 0

    /// - Parameter stallTimeout: `nil` turns the stall watchdog off (tests that feed a
    ///   finite file and expect silence afterwards).
    init(source: WakeWordAudioSource = MicrophoneWakeWordSource(),
         modelLoader: @escaping () throws -> WakeWordModel = { try WakeWordModel.bundled() },
         config: WakeWordDecision.Config = .standard,
         stallTimeout: TimeInterval? = WakeWordListener.defaultStallTimeout) {
        self.source = source
        self.modelLoader = modelLoader
        self.config = config
        self.stallTimeout = stallTimeout
    }

    func start(onEvent: @escaping @MainActor (WakeWordEvent) -> Void) throws {
        guard !isRunning else { return }
        let model: WakeWordModel
        if let cached = self.model {
            model = cached
        } else {
            do { model = try modelLoader() } catch { throw WakeWordListenerError.modelUnavailable }
            self.model = model
        }
        generation += 1
        let myGeneration = generation
        let deliver: @MainActor (WakeWordEvent) -> Void = { [weak self] event in
            guard let self, self.generation == myGeneration, self.isRunning else { return }
            // Release the microphone before anyone hears about the event.
            self.stop()
            NSLog("👂 WAKE: %@", "\(event)")
            onEvent(event)
        }
        let analysis = AnalysisSession(model: model, config: config) { event in
            Task { @MainActor in deliver(event) }
        }
        session = analysis
        do {
            try source.start { buffer in analysis.append(buffer) }
        } catch {
            session = nil
            throw error
        }
        isRunning = true
        if let stallTimeout {
            watchdog = Task { @MainActor [weak analysis] in
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 500_000_000)
                    guard let analysis, !Task.isCancelled else { return }
                    if analysis.secondsSinceLastBuffer() > stallTimeout {
                        NSLog("👂 WAKE: no audio for %.1f s — microphone stopped", stallTimeout)
                        deliver(.failed("microphone stopped delivering audio"))
                        return
                    }
                }
            }
        }
        NSLog("👂 WAKE: listening (threshold=%.2f consecutive=%d)", config.threshold, config.consecutive)
    }

    func stop() {
        guard isRunning || session != nil else { return }
        watchdog?.cancel()
        watchdog = nil
        source.stop()
        session?.finish()
        session = nil
        isRunning = false
        generation += 1
        NSLog("👂 WAKE: stopped listening")
    }
}

/// The bundled keyword model and the index of its "hey_meridian" score.
///
/// The model (`scripts/wakeword/kws.py export`) takes `audio` [1, 15600] (0.975 s of 16 kHz
/// samples) and returns `scores` [1, labels]; its label order is in the model's metadata.
final class WakeWordModel: @unchecked Sendable {
    static let windowSamples = 15_600
    static let sampleRate = 16_000.0
    static let wakeLabel = "hey_meridian"

    let model: MLModel
    let labels: [String]
    let wakeIndex: Int

    init(model: MLModel) throws {
        let meta = model.modelDescription.metadata[.creatorDefinedKey] as? [String: String] ?? [:]
        let labels = (meta["labels"] ?? "").split(separator: ",").map(String.init)
        guard let wake = labels.firstIndex(of: Self.wakeLabel),
              meta["window_samples"] == String(Self.windowSamples),
              model.modelDescription.inputDescriptionsByName["audio"] != nil,
              model.modelDescription.outputDescriptionsByName["scores"] != nil else {
            throw WakeWordListenerError.modelUnavailable
        }
        self.model = model
        self.labels = labels
        self.wakeIndex = wake
        // The declared output shape is unspecified in this model format, so check the real
        // one: a window of silence must come back with one score per label.
        let silence = [Float](repeating: 0, count: Self.windowSamples)
        guard let count = try? silence.withUnsafeBufferPointer({ try self.scores($0).count }),
              count == labels.count else {
            throw WakeWordListenerError.modelUnavailable
        }
    }

    static func bundled(bundle: Bundle = .main) throws -> WakeWordModel {
        guard let url = bundle.url(forResource: WakeWordListener.modelResource, withExtension: "mlmodelc") else {
            throw WakeWordListenerError.modelUnavailable
        }
        let configuration = MLModelConfiguration()
        // Small model: the CPU is fast enough, and it gives the same numbers as the Mac
        // evaluation (no float16 on the GPU or Neural Engine).
        configuration.computeUnits = .cpuOnly
        return try WakeWordModel(model: MLModel(contentsOf: url, configuration: configuration))
    }

    /// "hey_meridian" score for one window of exactly `windowSamples` samples.
    func wakeScore(_ window: UnsafeBufferPointer<Float>) throws -> Double {
        let all = try scores(window)
        guard wakeIndex < all.count else { throw WakeWordListenerError.modelUnavailable }
        return all[wakeIndex]
    }

    /// Every label's score for one window.
    func scores(_ window: UnsafeBufferPointer<Float>) throws -> [Double] {
        precondition(window.count == Self.windowSamples)
        let input = try MLMultiArray(shape: [1, NSNumber(value: Self.windowSamples)], dataType: .float32)
        let dst = input.dataPointer.bindMemory(to: Float.self, capacity: Self.windowSamples)
        dst.update(from: window.baseAddress!, count: Self.windowSamples)
        let out = try model.prediction(from: MLDictionaryFeatureProvider(dictionary: ["audio": MLFeatureValue(multiArray: input)]))
        guard let scores = out.featureValue(for: "scores")?.multiArrayValue else {
            throw WakeWordListenerError.modelUnavailable
        }
        return (0..<scores.count).map { scores[$0].doubleValue }
    }
}

/// One listening run: converter, rolling window, model and decision, all on one serial
/// queue. Not reused across runs.
final class AnalysisSession: @unchecked Sendable {
    /// Seconds between scored windows.
    static let hopSeconds = 0.1

    private let queue = DispatchQueue(label: "com.aws.meridianmotors.wakeword.analysis")
    private let model: WakeWordModel
    private let targetFormat: AVAudioFormat
    private var decision: WakeWordDecision
    private var converter: AVAudioConverter?
    private var converterInput: AVAudioFormat?
    /// The last `windowSamples` samples (and anything newer not yet scored).
    private var ring: [Float] = []
    private var samplesSeen = 0
    private var samplesAtLastScore = 0
    private var finished = false
    private var reported = false
    private let report: (WakeWordEvent) -> Void
    /// Tests only: every scored window's end (seconds) and score, on the analysis queue.
    private let onScore: ((TimeInterval, Double) -> Void)?
    private let hopSamples = Int(WakeWordModel.sampleRate * AnalysisSession.hopSeconds)

    private let lock = NSLock()
    private var lastBufferAt = ProcessInfo.processInfo.systemUptime

    init(model: WakeWordModel, config: WakeWordDecision.Config,
         onScore: ((TimeInterval, Double) -> Void)? = nil,
         report: @escaping (WakeWordEvent) -> Void) {
        self.model = model
        self.onScore = onScore
        targetFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: WakeWordModel.sampleRate,
                                     channels: 1, interleaved: false)!
        decision = WakeWordDecision(config: config)
        self.report = report
        ring.reserveCapacity(WakeWordModel.windowSamples * 2)
    }

    /// Called from the audio thread: note the time, then hop to the queue.
    func append(_ buffer: AVAudioPCMBuffer) {
        lock.lock(); lastBufferAt = ProcessInfo.processInfo.systemUptime; lock.unlock()
        queue.async { [weak self] in self?.process(buffer) }
    }

    func secondsSinceLastBuffer() -> TimeInterval {
        lock.lock(); defer { lock.unlock() }
        return ProcessInfo.processInfo.systemUptime - lastBufferAt
    }

    func finish() {
        queue.async { [weak self] in self?.finished = true }
    }

    /// Run `then` on the analysis queue after everything appended so far is scored. For the
    /// accuracy check, which feeds whole recordings and needs to know when they're done.
    func complete(then: @escaping () -> Void) {
        queue.async { then() }
    }

    private func process(_ buffer: AVAudioPCMBuffer) {
        guard !finished, !reported, let mono = convert(buffer), mono.frameLength > 0,
              let data = mono.floatChannelData else { return }
        let n = Int(mono.frameLength)
        ring.append(contentsOf: UnsafeBufferPointer(start: data[0], count: n))
        samplesSeen += n
        let w = WakeWordModel.windowSamples
        while ring.count >= w, samplesSeen - samplesAtLastScore >= hopSamples, !reported {
            // Score the window that ends `samplesSeen - samplesAtLastScore - hopSamples`
            // samples before the newest one, so every hop gets exactly one window.
            let pending = samplesSeen - samplesAtLastScore - hopSamples
            let end = ring.count - pending
            guard end >= w else { samplesAtLastScore += hopSamples; continue }
            samplesAtLastScore += hopSamples
            let windowEndSeconds = Double(samplesAtLastScore) / WakeWordModel.sampleRate
            let score: Double
            do {
                score = try ring.withUnsafeBufferPointer { all in
                    try model.wakeScore(UnsafeBufferPointer(rebasing: all[(end - w)..<end]))
                }
            } catch {
                reported = true
                report(.failed("keyword model failed: \(error.localizedDescription)"))
                return
            }
            onScore?(windowEndSeconds, score)
            if decision.observe(score: score, windowEnd: windowEndSeconds) {
                reported = true
                report(.detected(windowEnd: windowEndSeconds, score: score))
                return
            }
        }
        // Keep only what the next window needs: one window plus one hop.
        let keep = w + hopSamples
        if ring.count > keep * 2 { ring.removeFirst(ring.count - keep) }
    }

    private func convert(_ buffer: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        if buffer.format == targetFormat { return buffer }
        if converterInput != buffer.format {
            converter = AVAudioConverter(from: buffer.format, to: targetFormat)
            converterInput = buffer.format
        }
        guard let converter else { return nil }
        let ratio = targetFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 32
        guard let out = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else { return nil }
        var consumed = false
        var error: NSError?
        let status = converter.convert(to: out, error: &error) { _, inputStatus in
            if consumed {
                inputStatus.pointee = .noDataNow
                return nil
            }
            consumed = true
            inputStatus.pointee = .haveData
            return buffer
        }
        guard status != .error, error == nil else { return nil }
        return out
    }
}
