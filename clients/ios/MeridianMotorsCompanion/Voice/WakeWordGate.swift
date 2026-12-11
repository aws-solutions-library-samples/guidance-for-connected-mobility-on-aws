import Foundation

/// Everything that decides whether the app may listen for "Hey Meridian".
///
/// `WakeWordController` keeps one of these up to date (setting, permission, scene phase,
/// calls, the voice session) and asks `WakeWordGate` for the answer. Nothing else decides
/// whether to listen: the listening state is derived from these inputs, never kept as a
/// separate flag (see `MicSuppression` for why).
struct WakeWordInputs: Equatable {
    /// The owner turned "Hey Meridian" on in Account. Off by default.
    var enabled = false
    /// The microphone record permission is granted.
    var micAuthorized = false
    /// The bundled keyword model loaded.
    var modelAvailable = true
    var signedIn = false
    /// The app's scene is `.active` (foreground). Inactive and background both pause.
    var appActive = false
    /// A phone or FaceTime call is in progress (CallKit).
    var inCall = false
    /// Another app or the system took the audio session (Siri, an alarm, a call ringing).
    var audioInterrupted = false
    /// The Assistant cover is on screen: a voice session is running.
    var assistantPresented = false
    /// The voice session is talking, thinking or speaking, or a customer-care chat or
    /// callback is live. See `WakeWordGate.isSessionBusy`.
    var sessionBusy = false
    /// A wake just fired and the Assistant hasn't come up yet. Holds the microphone free for
    /// the session's own capture; `WakeWordController` clears it when the cover appears or
    /// after a few seconds.
    var handoffPending = false
}

enum WakeWordPauseReason: String, Equatable {
    case notSignedIn, background, call, interruption, assistantOpen, sessionBusy, handingOff
}

enum WakeWordStatus: Equatable {
    /// The setting is off. Nothing listens and nothing asks for permission.
    case off
    /// The setting is on but the microphone permission isn't granted.
    case needsPermission
    /// The keyword model couldn't load.
    case unavailable
    case paused(WakeWordPauseReason)
    case listening

    var shouldListen: Bool { self == .listening }
}

enum WakeWordGate {
    /// The one place that decides whether to listen. Checked in order: the setting, the
    /// permission, the model, then every pause condition.
    static func status(for i: WakeWordInputs) -> WakeWordStatus {
        guard i.enabled else { return .off }
        guard i.micAuthorized else { return .needsPermission }
        guard i.modelAvailable else { return .unavailable }
        guard i.signedIn else { return .paused(.notSignedIn) }
        guard i.appActive else { return .paused(.background) }
        if i.inCall { return .paused(.call) }
        if i.audioInterrupted { return .paused(.interruption) }
        if i.assistantPresented { return .paused(.assistantOpen) }
        if i.sessionBusy { return .paused(.sessionBusy) }
        if i.handoffPending { return .paused(.handingOff) }
        return .listening
    }

    /// Whether the voice session counts as running for the wake word. The pre-warmed idle
    /// session (`.ready`, created at sign-in) and a disconnected or failed one don't.
    static func isSessionBusy(state: VoiceSessionViewModel.State,
                              isTalking: Bool,
                              handoffActive: Bool,
                              callbackRinging: Bool) -> Bool {
        if isTalking || handoffActive || callbackRinging { return true }
        switch state {
        case .talking, .thinking, .speaking: return true
        case .disconnected, .connecting, .ready, .error: return false
        }
    }
}
