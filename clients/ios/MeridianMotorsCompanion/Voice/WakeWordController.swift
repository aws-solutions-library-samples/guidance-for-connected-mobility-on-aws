import AudioToolbox
import AVFoundation
import CallKit
import Foundation
import Observation

/// The microphone record permission, behind a protocol so tests never show a prompt.
@MainActor
protocol WakeWordMicPermission: AnyObject {
    var isGranted: Bool { get }
    /// Shows the system prompt if the owner hasn't answered yet; returns the answer.
    func request() async -> Bool
}

/// Where the "Hey Meridian" setting lives. Off unless the owner turns it on.
@MainActor
protocol WakeWordSettingsStoring: AnyObject {
    var enabled: Bool { get set }
}

/// Shows or hides the "Listening for “Hey Meridian”" indicator. The controller calls it
/// whenever `isListening` changes, so the indicator can't disagree with the microphone.
@MainActor
protocol WakeWordIndicatorPresenting: AnyObject {
    func setVisible(_ visible: Bool)
}

// MARK: - LiveWakeWordMicPermission

/// Production microphone permission backed by `AVAudioApplication` (iOS 17+, deployment 18).
final class LiveWakeWordMicPermission: WakeWordMicPermission {
    var isGranted: Bool {
        AVAudioApplication.shared.recordPermission == .granted
    }

    func request() async -> Bool {
        await AVAudioApplication.requestRecordPermission()
    }
}

// MARK: - UserDefaultsWakeWordSettings

/// Persists the "Hey Meridian" on/off preference.
/// Key: `wakeWord.enabled`. Defaults to `false` (off) when missing.
final class UserDefaultsWakeWordSettings: WakeWordSettingsStoring {
    static let key = "wakeWord.enabled"
    private let store: UserDefaults

    init(store: UserDefaults = .standard) {
        self.store = store
    }

    var enabled: Bool {
        get { store.bool(forKey: Self.key) }
        set { store.set(newValue, forKey: Self.key) }
    }
}

// MARK: - WakeWordController

/// Drives wake-word listening for the app.
///
/// Keeps one `WakeWordInputs` value up to date, asks `WakeWordGate` whether to listen, and
/// starts/stops the listener accordingly. Asks for the microphone permission only when the
/// owner turns the setting on (`setEnabled(true)`). On `.detected`:
///   1. stops the listener (it already stopped itself; this makes the order explicit),
///   2. holds listening off (`handoffPending`) until the Assistant appears or 5 s pass,
///   3. plays the chime,
///   4. posts a listen request (`WakeWordRouter`).
///
/// When listening fails (the microphone stopped delivering audio, the engine wouldn't
/// start) and the gate still says listen, it retries with backoff, at most `maxRetries` times
/// for the same inputs. A missing or unusable model makes the status `.unavailable`.
@MainActor
@Observable
final class WakeWordController {
    /// The app's controller, created on first use (MainTabView, AccountTabView).
    static let shared = makeShared()

    /// What `shared` is built from (tested: it must carry the on-screen indicator, M3).
    static func makeShared() -> WakeWordController {
        WakeWordController(
            listener: WakeWordListener(),
            permission: LiveWakeWordMicPermission(),
            settings: UserDefaultsWakeWordSettings(),
            indicator: WakeWordIndicatorWindow()
        )
    }

    /// Shown in Account when listening gave up after repeated microphone failures.
    static let stoppedMessage =
        "\u{201C}Hey Meridian\u{201D} stopped: the microphone kept failing. It tries again when you come back to the app."

    /// A run that delivered audio this long counts as healthy: its failure starts a fresh retry
    /// budget (the idle voice session's reconnect deactivates the audio session every few
    /// minutes; that must never use the budget up).
    static let healthyRunSeconds: TimeInterval = 10

    /// Shown under the toggle when the setting is on but the microphone isn't allowed.
    static let permissionMessage =
        "Microphone access is off for Meridian. Turn it on in Settings › Privacy & Security › Microphone."

    // MARK: Outputs

    /// Current gate inputs. Consumers (e.g. the toggle) may read individual fields.
    private(set) var inputs = WakeWordInputs()

    /// Derived from `inputs`; `@Observable` tracks the dependency automatically.
    var status: WakeWordStatus { WakeWordGate.status(for: inputs) }

    /// True only while the listener is actually running.
    private(set) var isListening = false

    /// Non-nil when the owner wants "Hey Meridian" but the microphone isn't allowed: the last
    /// opt-in was denied, or access was turned off in Settings while the setting was on.
    var permissionDeniedMessage: String? {
        guard !inputs.micAuthorized, lastRequestDenied || inputs.enabled else { return nil }
        return Self.permissionMessage
    }

    /// True after `maxRetries` failed restarts with nothing changing; cleared by any input change.
    private(set) var gaveUp = false

    /// Shown under the toggle after a give-up, so the owner sees why there is no indicator.
    var stoppedMessageIfGaveUp: String? { gaveUp && inputs.enabled ? Self.stoppedMessage : nil }

    /// The indicator this controller drives (tests check `shared` has one).
    var indicatorPresenter: (any WakeWordIndicatorPresenting)? { indicator }

    // MARK: Dependencies

    private let listener: any WakeWordListening
    private let permission: any WakeWordMicPermission
    private let settings: any WakeWordSettingsStoring
    private let requestListen: @MainActor (ListenRequestSource) -> Void
    private let chime: () -> Void
    private let scheduleHandoffTimeout: (@escaping @MainActor () -> Void) -> Void
    private let scheduleRetry: (TimeInterval, @escaping @MainActor () -> Void) -> Void
    private let indicator: (any WakeWordIndicatorPresenting)?
    private let maxRetries: Int
    private let now: () -> TimeInterval
    private var callMonitor: WakeWordCallMonitor?
    private var runStartedAt: TimeInterval?

    private var lastRequestDenied = false
    private var lastLoggedStatus: WakeWordStatus?
    private var failures = 0
    private var retryGeneration = 0
    private var handoffGeneration = 0

    // MARK: Init

    init(
        listener: any WakeWordListening,
        permission: any WakeWordMicPermission,
        settings: any WakeWordSettingsStoring,
        requestListen: @escaping @MainActor (ListenRequestSource) -> Void = {
            WakeWordRouter.shared.requestListen(source: $0)
        },
        chime: @escaping () -> Void = { AudioServicesPlaySystemSound(1113) },
        scheduleHandoffTimeout: @escaping (@escaping @MainActor () -> Void) -> Void = { cb in
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 5_000_000_000)
                cb()
            }
        },
        indicator: (any WakeWordIndicatorPresenting)? = nil,
        scheduleRetry: @escaping (TimeInterval, @escaping @MainActor () -> Void) -> Void = { delay, cb in
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
                cb()
            }
        },
        maxRetries: Int = 5,
        now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        notificationCenter: NotificationCenter = .default
    ) {
        self.listener = listener
        self.permission = permission
        self.settings = settings
        self.requestListen = requestListen
        self.chime = chime
        self.scheduleHandoffTimeout = scheduleHandoffTimeout
        self.indicator = indicator
        self.scheduleRetry = scheduleRetry
        self.maxRetries = maxRetries
        self.now = now

        // Seed from persisted state without triggering reconcile or a permission prompt.
        inputs.enabled = settings.enabled
        inputs.micAuthorized = permission.isGranted

        let monitor = WakeWordCallMonitor(notificationCenter: notificationCenter) { [weak self] inCall, interrupted in
            Task { @MainActor [weak self] in
                self?.update {
                    $0.inCall = inCall
                    $0.audioInterrupted = interrupted
                }
            }
        }
        callMonitor = monitor
        // A call already in progress at launch produces no change callback.
        inputs.inCall = monitor.isInCallNow
    }

    // MARK: Public API

    /// Enable or disable listening.
    ///
    /// `true`: asks for the microphone permission exactly once (the system prompt) if it has
    /// not been granted. On denial the setting stays `false` and `permissionDeniedMessage`
    /// is set. `update(_:)` never asks for permission.
    /// `false`: saves the preference, stops the listener immediately, never prompts.
    func setEnabled(_ enabled: Bool) async {
        failures = 0
        gaveUp = false
        if enabled {
            if !permission.isGranted {
                let granted = await permission.request()
                inputs.micAuthorized = granted
                if !granted {
                    lastRequestDenied = true
                    settings.enabled = false
                    inputs.enabled = false
                    reconcile()
                    return
                }
            } else {
                inputs.micAuthorized = true
            }
            lastRequestDenied = false
            settings.enabled = true
            inputs.enabled = true
        } else {
            lastRequestDenied = false
            settings.enabled = false
            inputs.enabled = false
        }
        reconcile()
    }

    /// Update any `WakeWordInputs` field (scene phase, sign-in state, session state, …).
    ///
    /// When the Assistant cover first appears (`assistantPresented` transitions false→true)
    /// the handoff hold is cleared: the cover received the wake-word request successfully.
    func update(_ mutate: (inout WakeWordInputs) -> Void) {
        let before = inputs
        mutate(&inputs)
        if !before.assistantPresented && inputs.assistantPresented {
            inputs.handoffPending = false
        }
        // New conditions get a fresh retry budget; the same conditions don't.
        if inputs != before { failures = 0; gaveUp = false }
        reconcile()
    }

    /// The app's scene became active: re-read the permission (the owner may have changed it
    /// in Settings) and clear an interruption whose end iOS never announced (it doesn't
    /// guarantee one). If the audio session is still taken, starting fails and retries.
    func sceneBecameActive() {
        // One copy of the interruption flag: clear the monitor's too, or a later real
        // interruption would look like "no change" to it and be missed.
        callMonitor?.clearInterruption()
        update {
            $0.micAuthorized = permission.isGranted
            $0.audioInterrupted = false
        }
    }

    /// Refresh the microphone authorization status. Does not show a system prompt.
    func refreshPermission() {
        update { $0.micAuthorized = permission.isGranted }
    }

    // MARK: Private

    private func setListening(_ listening: Bool) {
        guard isListening != listening else { return }
        isListening = listening
        indicator?.setVisible(listening)
    }

    private func reconcile() {
        if status != lastLoggedStatus {
            lastLoggedStatus = status
            let i = inputs
            NSLog("👂 WAKE: status %@ (enabled=%d mic=%d model=%d signedIn=%d active=%d call=%d interrupted=%d assistant=%d busy=%d handoff=%d)",
                  "\(status)", i.enabled ? 1 : 0, i.micAuthorized ? 1 : 0, i.modelAvailable ? 1 : 0, i.signedIn ? 1 : 0,
                  i.appActive ? 1 : 0, i.inCall ? 1 : 0, i.audioInterrupted ? 1 : 0, i.assistantPresented ? 1 : 0,
                  i.sessionBusy ? 1 : 0, i.handoffPending ? 1 : 0)
        }
        let shouldListen = status.shouldListen
        if shouldListen && !listener.isRunning {
            do {
                try listener.start { [weak self] event in
                    self?.handleEvent(event)
                }
            } catch WakeWordListenerError.modelUnavailable {
                NSLog("👂 WAKE: keyword model unavailable")
                inputs.modelAvailable = false
                setListening(false)
                return
            } catch {
                NSLog("👂 WAKE: start failed: %@", LogSafe.describe(error))
                setListening(false)
                noteFailure()
                return
            }
        } else if !shouldListen && listener.isRunning {
            listener.stop()
        }
        if listener.isRunning, !isListening { runStartedAt = now() }
        setListening(listener.isRunning)
    }

    private func noteFailure() {
        // A run that worked for a while failed: the trouble is new, not the same one repeating.
        if let started = runStartedAt, now() - started >= Self.healthyRunSeconds { failures = 0 }
        runStartedAt = nil
        failures += 1
        guard failures <= maxRetries else {
            NSLog("👂 WAKE: giving up after %d failures until the inputs change", failures - 1)
            gaveUp = true
            return
        }
        let delay = min(16, pow(2, Double(failures - 1)))
        retryGeneration += 1
        let generation = retryGeneration
        scheduleRetry(delay) { [weak self] in
            guard let self, self.retryGeneration == generation else { return }
            self.reconcile()
        }
    }

    private func handleEvent(_ event: WakeWordEvent) {
        switch event {
        case .detected:
            // The listener stops itself before delivering .detected (WakeWordListening
            // contract); stopping again is idempotent and makes the order explicit: the
            // microphone is released before the session is asked to open its own capture.
            listener.stop()
            setListening(false)
            failures = 0
            runStartedAt = nil
            inputs.handoffPending = true
            handoffGeneration += 1
            let generation = handoffGeneration
            chime()
            requestListen(.wakeWord)
            scheduleHandoffTimeout { [weak self] in
                guard let self, self.handoffGeneration == generation, self.inputs.handoffPending else { return }
                self.inputs.handoffPending = false
                self.reconcile()
            }
        case .failed:
            setListening(listener.isRunning)
            noteFailure()
        }
    }
}

// MARK: - WakeWordCallMonitor

/// Bridges `CXCallObserver` and `AVAudioSession` interruption notifications into one
/// callback `(inCall: Bool, interrupted: Bool)`, called on the main thread.
final class WakeWordCallMonitor: NSObject, CXCallObserverDelegate {
    private let callback: (Bool, Bool) -> Void
    private let callObserver = CXCallObserver()
    private var interruptionObserver: NSObjectProtocol?
    private let notificationCenter: NotificationCenter
    private var inCall = false
    private var audioInterrupted = false

    init(notificationCenter: NotificationCenter = .default, callback: @escaping (Bool, Bool) -> Void) {
        self.callback = callback
        self.notificationCenter = notificationCenter
        super.init()
        callObserver.setDelegate(self, queue: .main)
        interruptionObserver = notificationCenter.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            self?.handleInterruption(note)
        }
    }

    /// Whether a call is in progress right now (CallKit).
    var isInCallNow: Bool { callObserver.calls.contains { !$0.hasEnded } }

    /// Forget an interruption whose end never came (the controller does so on activation),
    /// without calling back: the controller clears its own copy in the same step.
    func clearInterruption() { audioInterrupted = false }

    deinit {
        if let obs = interruptionObserver {
            notificationCenter.removeObserver(obs)
        }
    }

    // CXCallObserverDelegate — fired on OperationQueue.main.
    func callObserver(_ callObserver: CXCallObserver, callChanged call: CXCall) {
        let nowInCall = callObserver.calls.contains { !$0.hasEnded }
        guard nowInCall != inCall else { return }
        inCall = nowInCall
        fire()
    }

    /// `.began` pauses, `.ended` resumes. A `.began` that only reports the app was suspended
    /// (delivered late, after returning to the foreground, with no matching end) is ignored.
    private func handleInterruption(_ notification: Notification) {
        guard
            let typeValue = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
            let type = AVAudioSession.InterruptionType(rawValue: typeValue)
        else { return }
        if type == .began,
           let reasonValue = notification.userInfo?[AVAudioSessionInterruptionReasonKey] as? UInt,
           AVAudioSession.InterruptionReason(rawValue: reasonValue) == .appWasSuspended {
            return
        }
        let nowInterrupted = type == .began
        guard nowInterrupted != audioInterrupted else { return }
        audioInterrupted = nowInterrupted
        fire()
    }

    private func fire() {
        callback(inCall, audioInterrupted)
    }
}
