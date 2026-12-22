import Foundation

/// Turns the keyword model's per-window "Hey Meridian" scores into wake events.
///
/// The model (`HeyMeridian.mlmodel`) scores overlapping 0.975 s windows, one window every
/// 0.1 s. A single high window is not enough to wake the assistant: a wake
/// fires only once `consecutive` windows in a row score at least `threshold`, and then not
/// again for `refractory` seconds of audio. Requiring two windows also lets a following
/// word veto the phrase: in "Hey, Meridian of Portland called", the window that ends inside
/// "of" scores low, so the run breaks before it reaches two.
///
/// Pure value type with no audio or framework dependency. `WakeWordAccuracyTests` measures the
/// shipped rule; `scripts/wakeword/kws.py` carries a Python port (`decide`) for tuning only.
struct WakeWordDecision: Equatable {
    struct Config: Equatable {
        /// Minimum "hey_meridian" confidence for a window to count.
        var threshold: Double
        /// Windows in a row at or above `threshold` needed to fire.
        var consecutive: Int
        /// Seconds of audio after a wake during which no new wake fires.
        var refractory: TimeInterval

        /// The values measured by the accuracy check (spec `2026-11-12-hey-meridian`, decisions.md).
        static let standard = Config(threshold: 0.9, consecutive: 2, refractory: 2.0)
    }

    let config: Config
    /// Windows in a row at or above the threshold so far.
    private(set) var run = 0
    /// End time (seconds of audio) of the window that last fired.
    private(set) var lastFireAt: TimeInterval?

    init(config: Config = .standard) {
        self.config = config
    }

    /// Feed one window's score. `windowEnd` is the window's end, in seconds since the audio
    /// stream started. Returns `true` when this window fires a wake.
    ///
    /// A non-finite score (NaN) counts as below the threshold.
    mutating func observe(score: Double, windowEnd: TimeInterval) -> Bool {
        if let last = lastFireAt, windowEnd - last < config.refractory {
            run = 0
            return false
        }
        if score.isFinite, score >= config.threshold {
            run += 1
        } else {
            run = 0
        }
        guard run >= max(1, config.consecutive) else { return false }
        run = 0
        lastFireAt = windowEnd
        return true
    }

    /// Forget the run and the refractory period (a new audio stream starts at time 0).
    mutating func reset() {
        run = 0
        lastFireAt = nil
    }
}
