import AVFoundation
import CoreML
import XCTest
@testable import MeridianMotorsCompanion

/// PRD M6 on the iOS runtime: the shipped pipeline (`AnalysisSession` with the bundled model
/// and `WakeWordDecision.Config.standard`) over the held-out test voices.
///
/// Skipped unless `WAKEWORD_EVAL_CORPUS` points at a corpus written by
/// `scripts/wakeword/synth.py` (pass it as `TEST_RUNNER_WAKEWORD_EVAL_CORPUS=<dir>` to
/// xcodebuild). Writes its summary to `WAKEWORD_EVAL_OUT` when set. The numbers go in the
/// spec's decisions.md; this test asserts only that the run covered the corpus.
final class WakeWordAccuracyTests: XCTestCase {
    private struct Word: Decodable { let word: String; let t: Double }
    private struct Utterance: Decodable {
        let category: String, text: String, voice: String, engine: String, wav: String, seconds: Double
        let words: [Word]?

        /// Upper bound for the end of "Hey Meridian": the next word's start from Polly's marks,
        /// or the whole utterance when there are none (generative voices; "Hey Meridian." alone).
        var phraseEndBound: Double {
            guard let w = words, let m = w.firstIndex(where: { $0.word.lowercased().hasPrefix("meridian") }),
                  m + 1 < w.count else { return seconds }
            return w[m + 1].t
        }
    }

    private static func pcm(_ url: URL, padSeconds: Double) throws -> AVAudioPCMBuffer {
        let file = try AVAudioFile(forReading: url)
        let fmt = file.processingFormat
        let pad = AVAudioFrameCount(fmt.sampleRate * padSeconds)
        let out = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(file.length) + 2 * pad)!
        let body = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(file.length))!
        try file.read(into: body)
        out.frameLength = out.frameCapacity
        let dst = out.floatChannelData![0]
        dst.update(repeating: 0, count: Int(out.frameLength))
        (dst + Int(pad)).update(from: body.floatChannelData![0], count: Int(body.frameLength))
        return out
    }

    /// Fires (window ends, seconds) over one padded recording, through the shipped session.
    private static func fires(_ buffer: AVAudioPCMBuffer, model: WakeWordModel) throws -> [Double] {
        var result: [Double] = []
        let lock = NSLock()
        let done = DispatchSemaphore(value: 0)
        // A session reports one detection, like the app: run a fresh session after each fire
        // so a recording with two wakes would count both.
        var offset: AVAudioFramePosition = 0
        let total = AVAudioFramePosition(buffer.frameLength)
        let rate = buffer.format.sampleRate
        while offset < total {
            var fired: Double?
            let session = AnalysisSession(model: model, config: .standard) { event in
                if case .detected(let end, _) = event { lock.lock(); fired = end; lock.unlock() }
            }
            let chunk = AVAudioFrameCount(rate * 0.1)
            var pos = offset
            while pos < total {
                let n = min(AVAudioFramePosition(chunk), total - pos)
                let b = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: AVAudioFrameCount(n))!
                b.frameLength = AVAudioFrameCount(n)
                b.floatChannelData![0].update(from: buffer.floatChannelData![0] + Int(pos), count: Int(n))
                session.append(b)
                pos += n
            }
            session.complete { done.signal() }
            done.wait()
            session.finish()
            lock.lock(); let f = fired; lock.unlock()
            guard let f else { break }
            let absolute = Double(offset) / rate + f
            result.append(absolute)
            // Resume after the refractory period, as the app's next listening run would.
            offset = AVAudioFramePosition((absolute + WakeWordDecision.Config.standard.refractory) * rate)
        }
        return result
    }

    func testHeldOutAccuracy() throws {
        guard let dir = ProcessInfo.processInfo.environment["WAKEWORD_EVAL_CORPUS"], !dir.isEmpty else {
            throw XCTSkip("set TEST_RUNNER_WAKEWORD_EVAL_CORPUS to run the accuracy check")
        }
        let corpus = URL(fileURLWithPath: dir)
        let lines = try String(contentsOf: corpus.appendingPathComponent("utterances-test.jsonl"), encoding: .utf8)
            .split(separator: "\n")
        let rows = lines.compactMap { try? JSONDecoder().decode(Utterance.self, from: Data($0.utf8)) }
        XCTAssertGreaterThan(rows.count, 1000, "corpus looks incomplete")
        let model = try WakeWordModel.bundled()

        let pad = 1.0
        var wake = 0, detected = 0
        var near: [String: (fired: Int, total: Int)] = [:]
        var convFires = 0, convSeconds = 0.0
        var missed: [String: Int] = [:]
        let started = Date()
        for u in rows {
            let buf = try Self.pcm(corpus.appendingPathComponent("audio").appendingPathComponent(u.wav), padSeconds: pad)
            let f = try Self.fires(buf, model: model)
            switch u.category {
            case "wake":
                wake += 1
                // Counted when it fires after the speech starts and within 1.2 s of the phrase.
                if f.contains(where: { $0 > pad + 0.3 && $0 <= pad + u.phraseEndBound + 1.2 }) { detected += 1 }
                else { missed["\(u.voice)/\(u.engine)", default: 0] += 1 }
            case "conversation":
                convFires += f.count
                convSeconds += u.seconds          // speech only: the zero padding can't fire
            default:
                let cur = near[u.category] ?? (0, 0)
                near[u.category] = (cur.fired + (f.isEmpty ? 0 : 1), cur.total + 1)
            }
        }
        let summary: [String: Any] = [
            "config": ["threshold": WakeWordDecision.Config.standard.threshold,
                       "consecutive": WakeWordDecision.Config.standard.consecutive,
                       "refractory": WakeWordDecision.Config.standard.refractory],
            "detected": detected, "wake_utterances": wake,
            "conversation_fires": convFires, "conversation_hours": convSeconds / 3600,
            "fa_per_hour": convSeconds > 0 ? Double(convFires) / (convSeconds / 3600) : -1,
            "near_miss": near.mapValues { ["fired": $0.fired, "utterances": $0.total] },
            "missed_by_voice": missed,
            "wall_seconds": Date().timeIntervalSince(started),
        ]
        let json = try JSONSerialization.data(withJSONObject: summary, options: [.prettyPrinted, .sortedKeys])
        print("WAKEWORD_ACCURACY \(String(data: json, encoding: .utf8) ?? "")")
        if let out = ProcessInfo.processInfo.environment["WAKEWORD_EVAL_OUT"], !out.isEmpty {
            try json.write(to: URL(fileURLWithPath: out))
        }
        XCTAssertGreaterThan(wake, 100)
        XCTAssertGreaterThan(convSeconds, 1800, "at least half an hour of conversation speech")
    }
}
