// Cut labeled training windows for the "Hey Meridian" keyword model.
//
// Reads `utterances-train.jsonl` (written by synth.py) and writes fixed-length
// 16 kHz mono WAV windows into `<out>/<label>/`, the layout Create ML's
// `MLSoundClassifier.DataSource.labeledDirectories` expects. Labels:
//   hey_meridian  - windows ending just after the phrase "Hey Meridian"
//   other_speech  - any other speech, including near misses ("Meridian of Portland",
//                   "Hey Miriam") and the question that follows the wake phrase
//   background    - synthetic road noise, hum and silence; no speech
//
// Only `split == "train"` rows are read: the test voices never reach training.
//
// Build and run (macOS):
//   swiftc -O windows.swift -o ../../build/wakeword-bin/windows
//   ../../build/wakeword-bin/windows <corpus dir> <out dir> [seed] [held-out voices: Voice/engine,...]
//
// Voices in the fourth argument are left out of training too: they are the validation
// voices `evaluate` tunes the decision threshold on, so the test voices are never used to
// choose anything.
import AVFoundation
import Foundation

let sampleRate = 16_000.0
let windowSeconds = 0.975          // Create ML's default feature-extraction window
let windowFrames = Int(sampleRate * windowSeconds)

struct Word: Decodable { let word: String; let t: Double }
struct Utterance: Decodable {
    let id: String, split: String, category: String, text: String, voice: String, engine: String
    let wav: String, seconds: Double, words: [Word]?
}

// Deterministic generator so a re-run cuts the same windows.
struct SplitMix64: RandomNumberGenerator {
    var state: UInt64
    mutating func next() -> UInt64 {
        state &+= 0x9E3779B97F4A7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58476D1CE4E5B9
        z = (z ^ (z >> 27)) &* 0x94D049BB133111EB
        return z ^ (z >> 31)
    }
}

func readPCM(_ url: URL) -> [Float]? {
    guard let f = try? AVAudioFile(forReading: url),
          let buf = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: AVAudioFrameCount(f.length)),
          (try? f.read(into: buf)) != nil, let ch = buf.floatChannelData else { return nil }
    return Array(UnsafeBufferPointer(start: ch[0], count: Int(buf.frameLength)))
}

func writeWAV(_ samples: [Float], to url: URL) throws {
    var settings: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: sampleRate,
                                   AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16,
                                   AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false]
    settings[AVLinearPCMIsNonInterleaved] = false
    let file = try AVAudioFile(forWriting: url, settings: settings, commonFormat: .pcmFormatFloat32, interleaved: false)
    let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 1, interleaved: false)!
    let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(samples.count))!
    buf.frameLength = AVAudioFrameCount(samples.count)
    for i in 0..<samples.count { buf.floatChannelData![0][i] = max(-1, min(1, samples[i])) }
    try file.write(from: buf)
}

/// 10 ms frame RMS.
func frameRMS(_ x: [Float]) -> [Float] {
    let hop = 160
    return stride(from: 0, to: x.count, by: hop).map { s in
        let e = min(x.count, s + hop)
        var acc: Float = 0
        for i in s..<e { acc += x[i] * x[i] }
        return (acc / Float(max(1, e - s))).squareRoot()
    }
}

/// Window of `windowFrames` samples ending at `end` seconds; zero padding outside the clip.
func window(_ x: [Float], endingAt end: Double) -> [Float] {
    let endIdx = Int(end * sampleRate)
    let startIdx = endIdx - windowFrames
    return (startIdx..<endIdx).map { $0 >= 0 && $0 < x.count ? x[$0] : 0 }
}

/// End of the voiced region that starts near `from`: the first 60 ms of quiet after `from + minGap`,
/// capped at `cap`.
func voicedEnd(_ rms: [Float], from: Double, minGap: Double, cap: Double, threshold: Float) -> Double {
    var i = Int((from + minGap) * 100)
    let capI = min(rms.count, Int(cap * 100))
    while i < capI {
        if rms[i] < threshold {
            var j = i
            while j < capI, rms[j] < threshold { j += 1 }
            if j - i >= 6 { return Double(i) / 100 }
            i = j
        } else { i += 1 }
    }
    return cap
}

func lastVoiced(_ rms: [Float], threshold: Float) -> Double {
    var i = rms.count - 1
    while i > 0, rms[i] < threshold { i -= 1 }
    return Double(i + 1) / 100
}

func firstVoiced(_ rms: [Float], threshold: Float) -> Double {
    var i = 0
    while i < rms.count, rms[i] < threshold { i += 1 }
    return Double(i) / 100
}

func isMeridian(_ w: String) -> Bool { w.lowercased().hasPrefix("meridian") }

// MARK: noise

func brownNoise(_ n: Int, _ rng: inout SplitMix64) -> [Float] {
    var out = [Float](repeating: 0, count: n); var v: Float = 0
    for i in 0..<n { v = 0.985 * v + Float.random(in: -1...1, using: &rng) * 0.05; out[i] = v }
    return normalize(out, peak: 0.5)
}

func hum(_ n: Int, _ rng: inout SplitMix64) -> [Float] {
    let f0 = Double.random(in: 28...95, using: &rng)
    let phase = Double.random(in: 0...6.28, using: &rng)
    var out = [Float](repeating: 0, count: n)
    for i in 0..<n {
        let t = Double(i) / sampleRate
        out[i] = Float(sin(2 * .pi * f0 * t + phase) * 0.5 + sin(4 * .pi * f0 * t) * 0.25 + sin(6 * .pi * f0 * t) * 0.12)
    }
    let b = brownNoise(n, &rng)
    return normalize(zip(out, b).map { $0 * 0.6 + $1 * 0.4 }, peak: 0.5)
}

func whiteNoise(_ n: Int, level: Float, _ rng: inout SplitMix64) -> [Float] {
    (0..<n).map { _ in Float.random(in: -level...level, using: &rng) }
}

func roadNoise(_ n: Int, _ rng: inout SplitMix64) -> [Float] {
    let b = brownNoise(n, &rng), h = hum(n, &rng), w = whiteNoise(n, level: 0.05, &rng)
    return normalize((0..<n).map { b[$0] * 0.6 + h[$0] * 0.3 + w[$0] * 0.1 }, peak: 0.5)
}

func normalize(_ x: [Float], peak: Float) -> [Float] {
    let m = x.map { abs($0) }.max() ?? 0
    return m > 0 ? x.map { $0 / m * peak } : x
}

func rms(_ x: [Float]) -> Float { (x.reduce(0) { $0 + $1 * $1 } / Float(max(1, x.count))).squareRoot() }

func gainDB(_ x: [Float], _ db: Float) -> [Float] { let g = powf(10, db / 20); return x.map { $0 * g } }

func mix(_ speech: [Float], noise: [Float], snrDB: Float) -> [Float] {
    let s = rms(speech), n = rms(noise)
    guard s > 0, n > 0 else { return speech }
    let g = s / (n * powf(10, snrDB / 20))
    return (0..<speech.count).map { speech[$0] + noise[$0] * g }
}

// MARK: main

let args = CommandLine.arguments
guard args.count >= 3 else {
    print("usage: windows <corpus dir> <out dir> [seed] [held-out Voice/engine,...]"); exit(2)
}
let heldOut = Set(args.count > 4 ? args[4].split(separator: ",").map(String.init) : [])
let corpusDir = URL(fileURLWithPath: args[1])
let outDir = URL(fileURLWithPath: args[2])
var rng = SplitMix64(state: UInt64(args.count > 3 ? Int(args[3]) ?? 468 : 468))
let manifestURL = corpusDir.appendingPathComponent("utterances-train.jsonl")
guard let manifest = try? String(contentsOf: manifestURL, encoding: .utf8) else {
    print("missing \(manifestURL.path)"); exit(2)
}
let decoder = JSONDecoder()
let rows = manifest.split(separator: "\n").compactMap { try? decoder.decode(Utterance.self, from: Data($0.utf8)) }
    .filter { $0.split == "train" && !heldOut.contains("\($0.voice)/\($0.engine)") }
print("train utterances: \(rows.count) (held out for validation: \(heldOut.sorted()))")

let fm = FileManager.default
for label in ["hey_meridian", "other_speech", "background"] {
    try? fm.createDirectory(at: outDir.appendingPathComponent(label), withIntermediateDirectories: true)
}
var counts: [String: Int] = [:]
var skipped: [String: Int] = [:]

func emit(_ samples: [Float], label: String, name: String) {
    var rng2 = rng
    let g = gainDB(samples, Float.random(in: -12...0, using: &rng2))
    try? writeWAV(g, to: outDir.appendingPathComponent(label).appendingPathComponent(name + ".wav"))
    counts[label, default: 0] += 1
    // Noisy copy for half of the speech windows.
    if label != "background", Bool.random(using: &rng) {
        let noisy = mix(g, noise: roadNoise(g.count, &rng), snrDB: Float.random(in: 3...20, using: &rng))
        try? writeWAV(noisy, to: outDir.appendingPathComponent(label).appendingPathComponent(name + "_n.wav"))
        counts[label, default: 0] += 1
    }
    _ = rng.next()
}

let alone: Set<String> = ["Hey Meridian.", "Hey, Meridian.", "Hey Meridian?", "Hey Meridian!"]
for (n, u) in rows.enumerated() {
    if n % 500 == 0 { print("  \(n)/\(rows.count)") }
    guard let x = readPCM(corpusDir.appendingPathComponent("audio").appendingPathComponent(u.wav)) else {
        skipped["unreadable", default: 0] += 1; continue
    }
    let r = frameRMS(x)
    let thr = max((r.max() ?? 0) * 0.06, 0.004)
    let speechEnd = lastVoiced(r, threshold: thr)
    let words = u.words ?? []
    let mIdx = words.firstIndex { isMeridian($0.word) }

    func randomWindows(_ k: Int, from: Double, to: Double, label: String, tag: String) {
        guard to - from > 0.3 else { return }
        for j in 0..<k {
            let end = Double.random(in: (from + 0.4)...max(from + 0.41, to + 0.2), using: &rng)
            emit(window(x, endingAt: end), label: label, name: "\(u.id)_\(tag)\(j)")
        }
    }

    switch u.category {
    case "wake":
        let phraseEnd: Double
        if let mIdx {
            let next = mIdx + 1 < words.count ? words[mIdx + 1].t : speechEnd
            phraseEnd = voicedEnd(r, from: words[mIdx].t, minGap: 0.25, cap: next, threshold: thr)
        } else if alone.contains(u.text) {
            phraseEnd = speechEnd
        } else if u.text.hasPrefix("Hey Meridian, ") || u.text.hasPrefix("Hey, Meridian. ") {
            // No word marks (generative voice), but the comma or full stop gives a pause:
            // the phrase ends at the first quiet stretch at least 0.5 s into the speech.
            let onset = firstVoiced(r, threshold: thr)
            phraseEnd = voicedEnd(r, from: onset, minGap: 0.5, cap: min(speechEnd, onset + 1.6), threshold: thr)
        } else {
            skipped["wake-without-marks", default: 0] += 1
            continue  // generative voice with a continuation: phrase end unknown, skip
        }
        // Wide enough that two consecutive analysis windows (hop ~0.2 s) both land in it.
        let offsets: [Double] = alone.contains(u.text)
            ? [-0.15, -0.075, 0, 0.075, 0.15, 0.25, 0.35, 0.5]
            : [-0.15, -0.075, 0, 0.075, 0.15, 0.25]
        for (j, d) in offsets.enumerated() {
            emit(window(x, endingAt: phraseEnd + d), label: "hey_meridian", name: "\(u.id)_p\(j)")
        }
        // The question after the wake phrase is ordinary speech.
        if !alone.contains(u.text) {
            let qStart = phraseEnd + 0.15
            let k = max(1, Int((speechEnd - qStart) / 0.35))
            randomWindows(k, from: qStart - 0.4 + windowSeconds, to: speechEnd, label: "other_speech", tag: "q")
        }
    case "hey_meridian_of":
        guard let mIdx, mIdx + 1 < words.count else { skipped["of-without-marks", default: 0] += 1; continue }
        let ofT = words[mIdx + 1].t
        for (j, d) in [0.3, 0.45, 0.6, 0.8].enumerated() {
            emit(window(x, endingAt: ofT + d), label: "other_speech", name: "\(u.id)_o\(j)")
        }
        randomWindows(2, from: ofT + 0.5, to: speechEnd, label: "other_speech", tag: "r")
    case "meridian_other", "sound_alike":
        if u.category == "meridian_other", let mIdx {
            let end = mIdx + 1 < words.count ? words[mIdx + 1].t : speechEnd
            for (j, d) in [0.0, 0.15, 0.3].enumerated() {
                emit(window(x, endingAt: end + d), label: "other_speech", name: "\(u.id)_m\(j)")
            }
        }
        if u.category == "sound_alike", words.count >= 2 {
            let end = words.count >= 3 ? words[2].t : speechEnd
            for (j, d) in [-0.05, 0.05, 0.15, 0.3].enumerated() {
                emit(window(x, endingAt: end + d), label: "other_speech", name: "\(u.id)_s\(j)")
            }
        }
        randomWindows(max(1, Int(u.seconds / 0.4)), from: 0, to: speechEnd, label: "other_speech", tag: "r")
    case "conversation":
        let start = firstVoiced(r, threshold: thr)
        randomWindows(max(1, Int((speechEnd - start) / 0.3)), from: start, to: speechEnd, label: "other_speech", tag: "c")
    default:
        skipped["category-\(u.category)", default: 0] += 1
    }
}

// Background: noise and silence, no speech.
for j in 0..<900 {
    let kind = j % 5
    var x: [Float]
    switch kind {
    case 0: x = brownNoise(windowFrames, &rng)
    case 1: x = hum(windowFrames, &rng)
    case 2: x = roadNoise(windowFrames, &rng)
    case 3: x = whiteNoise(windowFrames, level: Float.random(in: 0.0005...0.02, using: &rng), &rng)
    default: x = [Float](repeating: 0, count: windowFrames)
    }
    emit(gainDB(x, Float.random(in: -30...0, using: &rng)), label: "background", name: "bg_\(j)")
}

print("windows by label: \(counts.sorted { $0.key < $1.key })")
print("skipped: \(skipped.sorted { $0.key < $1.key })")
