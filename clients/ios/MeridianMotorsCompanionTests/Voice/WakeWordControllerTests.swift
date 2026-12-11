import AVFoundation
import XCTest
@testable import MeridianMotorsCompanion

/// Tests for `WakeWordController` and its concrete helpers
/// (spec `2026-11-12-hey-meridian`, task 2.2).
///
/// All fakes are inline; no real microphone, settings store, or timer is used.
@MainActor
final class WakeWordControllerTests: XCTestCase {

    // MARK: - Fakes

    private final class FakePermission: WakeWordMicPermission {
        var isGranted: Bool = false
        var requestCount = 0
        var requestResult = false

        func request() async -> Bool {
            requestCount += 1
            isGranted = requestResult
            return requestResult
        }
    }

    private final class FakeSettings: WakeWordSettingsStoring {
        var enabled: Bool = false
    }

    /// Synchronous fake: `start` records the callback and sets `isRunning`.
    /// `simulateDetected` mirrors the real listener — self-stops BEFORE firing the event.
    private final class FakeListener: WakeWordListening {
        var isRunning = false
        var shouldThrowOnStart = false
        private(set) var startCount = 0
        private(set) var stopCount = 0
        /// When set, `stop()` records "stop" so tests can check its order against the chime and request.
        var log: EventLog?
        private var onEvent: (@MainActor (WakeWordEvent) -> Void)?

        var startError: Error = WakeWordListenerError.inputUnavailable

        func start(onEvent: @escaping @MainActor (WakeWordEvent) -> Void) throws {
            startCount += 1  // count the attempt even if it throws
            if shouldThrowOnStart { throw startError }
            isRunning = true
            self.onEvent = onEvent
        }

        func stop() {
            isRunning = false
            stopCount += 1
            log?.entries.append("stop")
            onEvent = nil
        }

        // Listener self-stops before delivering .detected (mirrors WakeWordListening contract).
        func simulateDetected() {
            isRunning = false
            onEvent?(.detected(windowEnd: 1.0, score: 0.99))
        }

        /// A listener that breaks the contract and is still running when it reports.
        func simulateDetectedWithoutSelfStop() {
            onEvent?(.detected(windowEnd: 1.0, score: 0.99))
        }

        func simulateFailed() {
            isRunning = false
            onEvent?(.failed("test failure"))
        }
    }

    /// Shared mutable log used to assert cross-closure ordering.
    private final class EventLog {
        var entries: [String] = []
    }

    /// Records every indicator change.
    private final class FakeIndicator: WakeWordIndicatorPresenting {
        private(set) var changes: [Bool] = []
        var visible: Bool { changes.last ?? false }
        func setVisible(_ visible: Bool) { changes.append(visible) }
    }

    /// Captures scheduled retries instead of sleeping.
    private final class RetryClock {
        var pending: [(TimeInterval, @MainActor () -> Void)] = []
        func schedule(_ delay: TimeInterval, _ cb: @escaping @MainActor () -> Void) { pending.append((delay, cb)) }
        @MainActor func fireAll() { let p = pending; pending = []; p.forEach { $0.1() } }
    }

    // MARK: - Builder

    // Default FakeX values must be nil (not `FakeX()`) because @MainActor-inferred
    // class inits cannot be called from the nonisolated context of default arg evaluation.
    private func makeController(
        listener: FakeListener? = nil,
        permission: FakePermission? = nil,
        settings: FakeSettings? = nil,
        log: EventLog = EventLog(),
        timeoutHandler: @escaping (@escaping @MainActor () -> Void) -> Void = { _ in },
        indicator: FakeIndicator? = nil,
        retry: RetryClock? = nil,
        now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        center: NotificationCenter = NotificationCenter()
    ) -> WakeWordController {
        let l = listener ?? FakeListener()
        let p = permission ?? FakePermission()
        let s = settings ?? FakeSettings()
        return WakeWordController(
            listener: l,
            permission: p,
            settings: s,
            requestListen: { source in log.entries.append("requestListen:\(source.rawValue)") },
            chime: { log.entries.append("chime") },
            scheduleHandoffTimeout: timeoutHandler,
            indicator: indicator,
            scheduleRetry: { delay, cb in retry?.schedule(delay, cb) },
            now: now,
            notificationCenter: center
        )
    }

    /// Set all activation conditions except enabled/micAuthorized (for use with setEnabled).
    private func setActivation(_ ctrl: WakeWordController) {
        ctrl.update { $0.signedIn = true; $0.appActive = true }
    }

    /// Set ALL gate conditions to ready (bypasses permission flow; useful for reconcile tests).
    private func setAllReady(_ ctrl: WakeWordController) {
        ctrl.update { i in
            i.enabled = true; i.micAuthorized = true
            i.signedIn = true; i.appActive = true
        }
    }

    // MARK: - T1: Default off — zero permission requests, zero listener starts

    /// PRD M2 (off by default) + privacy property 1.
    /// Mutant guard: default `true` in `UserDefaultsWakeWordSettings` changes status to
    /// `.needsPermission` (not `.off`), breaking `XCTAssertEqual(ctrl.status, .off)`.
    func test_defaultOff_noPermissionNoListenerStart() async throws {
        let listener = FakeListener()
        let perm = FakePermission()
        let ctrl = makeController(listener: listener, permission: perm)

        // Let anything the init queued on the main actor run before asserting (review C4 D).
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertEqual(ctrl.status, .off, "default status must be .off")
        XCTAssertFalse(ctrl.inputs.enabled, "enabled defaults false")
        XCTAssertFalse(ctrl.isListening)
        XCTAssertEqual(perm.requestCount, 0, "no permission request on init")
        XCTAssertEqual(listener.startCount, 0, "no listener start on init")

        // Various updates with the setting off must not ask or start.
        ctrl.update { $0.signedIn = true }
        ctrl.update { $0.appActive = true }
        ctrl.update { $0.micAuthorized = true }

        XCTAssertEqual(perm.requestCount, 0, "update never requests permission when setting off")
        XCTAssertEqual(listener.startCount, 0, "update never starts listener when setting off")
    }

    // MARK: - T2: setEnabled permission paths

    /// Permission granted: setting saved, listener starts.
    func test_setEnabledTrue_permissionGranted_startListener() async {
        let listener = FakeListener()
        let perm = FakePermission()
        perm.requestResult = true
        let settings = FakeSettings()
        let ctrl = makeController(listener: listener, permission: perm, settings: settings)
        setActivation(ctrl)

        await ctrl.setEnabled(true)

        XCTAssertEqual(perm.requestCount, 1, "asked exactly once")
        XCTAssertTrue(settings.enabled)
        XCTAssertTrue(ctrl.inputs.micAuthorized)
        XCTAssertTrue(listener.isRunning)
        XCTAssertTrue(ctrl.isListening)
    }

    /// Permission denied: setting stays false, listener never starts, message set.
    /// Mutant guard: start without micAuthorized → listener.startCount > 0 fails
    /// `XCTAssertFalse(listener.isRunning)`.
    func test_setEnabledTrue_permissionDenied_staysOff_messageSet_noFurtherRequests() async {
        let listener = FakeListener()
        let perm = FakePermission()
        perm.requestResult = false
        let settings = FakeSettings()
        let ctrl = makeController(listener: listener, permission: perm, settings: settings)
        setActivation(ctrl)

        await ctrl.setEnabled(true)

        XCTAssertEqual(perm.requestCount, 1, "asked exactly once")
        XCTAssertFalse(settings.enabled, "setting stays false on denial")
        XCTAssertFalse(ctrl.inputs.enabled)
        XCTAssertFalse(listener.isRunning)
        XCTAssertFalse(ctrl.isListening)
        XCTAssertNotNil(ctrl.permissionDeniedMessage, "message set on denial")

        // Later updates must NOT re-ask for permission.
        ctrl.update { $0.appActive = false }
        ctrl.update { $0.appActive = true }
        XCTAssertEqual(perm.requestCount, 1, "update() never requests permission")
        XCTAssertFalse(listener.isRunning, "listener stays stopped after updates")
    }

    /// Already granted before opt-in: no prompt, listener starts.
    func test_setEnabledTrue_alreadyGranted_noPrompt() async {
        let listener = FakeListener()
        let perm = FakePermission()
        perm.isGranted = true
        let settings = FakeSettings()
        let ctrl = makeController(listener: listener, permission: perm, settings: settings)
        setActivation(ctrl)

        await ctrl.setEnabled(true)

        XCTAssertEqual(perm.requestCount, 0, "no prompt when already granted")
        XCTAssertTrue(listener.isRunning)
    }

    // MARK: - T3: setEnabled(false) stops listener, never asks

    func test_setEnabledFalse_stopsListenerNeverAsks() async {
        let listener = FakeListener()
        let perm = FakePermission()
        perm.isGranted = true
        let settings = FakeSettings()
        let ctrl = makeController(listener: listener, permission: perm, settings: settings)
        setAllReady(ctrl)
        XCTAssertTrue(listener.isRunning)

        await ctrl.setEnabled(false)

        XCTAssertFalse(listener.isRunning)
        XCTAssertFalse(ctrl.isListening)
        XCTAssertFalse(settings.enabled)
        XCTAssertEqual(perm.requestCount, 0, "setEnabled(false) never asks for permission")
    }

    // MARK: - T4: Pause conditions stop and resume the listener

    /// Each pause input stops a running listener; clearing it restarts it.
    func test_pauseConditions_eachStopsAndResumesListener() {
        let cases: [(WritableKeyPath<WakeWordInputs, Bool>, Bool, String)] = [
            (\.appActive, false, "appActive"),
            (\.inCall, true, "inCall"),
            (\.audioInterrupted, true, "audioInterrupted"),
            (\.assistantPresented, true, "assistantPresented"),
            (\.sessionBusy, true, "sessionBusy"),
            (\.signedIn, false, "signedIn"),
        ]
        for (path, pauseValue, name) in cases {
            let listener = FakeListener()
            let perm = FakePermission(); perm.isGranted = true
            let ctrl = makeController(listener: listener, permission: perm)
            setAllReady(ctrl)
            XCTAssertTrue(listener.isRunning, "running before pause (\(name))")

            ctrl.update { $0[keyPath: path] = pauseValue }
            XCTAssertFalse(listener.isRunning, "stopped on \(name)=\(pauseValue)")
            XCTAssertFalse(ctrl.isListening, "isListening false on \(name)")

            ctrl.update { $0[keyPath: path] = !pauseValue }
            XCTAssertTrue(listener.isRunning, "restarted after clearing \(name)")
            XCTAssertTrue(ctrl.isListening, "isListening true after clearing \(name)")
        }
    }

    // MARK: - T5: Detection — ordered log and handoff hold

    /// On `.detected`: listener already stopped, `isListening` false, chime THEN requestListen.
    /// `handoffPending` set: no restart until `assistantPresented` becomes true (clears hold).
    /// Mutant guard:
    ///   • requestListen before chime → log order fails.
    ///   • no handoffPending → listener restarts immediately after detection (no hold).
    func test_detection_orderAndHandoffClearedByAssistantPresented() {
        let log = EventLog()
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm, log: log)
        setAllReady(ctrl)
        XCTAssertTrue(listener.isRunning)
        listener.log = log

        // The listener self-stops then fires .detected.
        listener.simulateDetected()

        // 1. Listener self-stopped; isListening mirrors it.
        XCTAssertFalse(listener.isRunning, "listener self-stopped")
        XCTAssertFalse(ctrl.isListening, "isListening false immediately")
        // 2. Ordered log: chime before requestListen (the "one recorded log").
        XCTAssertEqual(log.entries, ["stop", "chime", "requestListen:wakeWord"],
                       "microphone released, then chime, then the listen request")
        // 3. handoffPending blocks restart.
        XCTAssertTrue(ctrl.inputs.handoffPending)
        XCTAssertFalse(listener.isRunning, "no restart while handoffPending")

        // Cover appears → clears hold.
        ctrl.update { $0.assistantPresented = true }
        XCTAssertFalse(ctrl.inputs.handoffPending, "handoffPending cleared when cover appears")
        XCTAssertFalse(listener.isRunning, "paused by assistantPresented, not restarted yet")

        // Cover closes → restart.
        ctrl.update { $0.assistantPresented = false }
        XCTAssertTrue(listener.isRunning, "restarted after cover closed")
    }

    /// Privacy ordering holds even if a listener reports while still running: the controller
    /// stops it before asking the session to open its capture.
    /// Mutant guard: drop the controller's own `listener.stop()` → "stop" missing, listener running.
    func test_detection_stopsAListenerThatDidNotStopItself() {
        let log = EventLog()
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm, log: log)
        setAllReady(ctrl)
        listener.log = log
        listener.simulateDetectedWithoutSelfStop()
        XCTAssertFalse(listener.isRunning)
        XCTAssertEqual(log.entries, ["stop", "chime", "requestListen:wakeWord"])
        XCTAssertFalse(ctrl.isListening)
    }

    /// `handoffPending` cleared by the scheduled timeout, not by cover.
    func test_detection_handoffClearedByTimeout() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        var capturedTimeout: (@MainActor () -> Void)?
        let ctrl = makeController(
            listener: listener,
            permission: perm,
            timeoutHandler: { cb in capturedTimeout = cb }
        )
        setAllReady(ctrl)

        listener.simulateDetected()

        XCTAssertTrue(ctrl.inputs.handoffPending)
        XCTAssertFalse(listener.isRunning, "paused by handoffPending")
        XCTAssertNotNil(capturedTimeout, "timeout closure must be scheduled")

        // Fire the timeout.
        capturedTimeout?()

        XCTAssertFalse(ctrl.inputs.handoffPending, "timeout clears handoffPending")
        XCTAssertTrue(listener.isRunning, "restarted after timeout")
    }

    // MARK: - T6: isListening tracks listener.isRunning

    /// `isListening` is true only while the fake listener reports running.
    /// Mutant guard: update not reconciling → isListening stays true after stop.
    func test_isListening_tracksListenerIsRunning() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm)
        setAllReady(ctrl)

        XCTAssertTrue(listener.isRunning)
        XCTAssertTrue(ctrl.isListening, "isListening true while running")

        ctrl.update { $0.appActive = false }
        XCTAssertFalse(listener.isRunning)
        XCTAssertFalse(ctrl.isListening, "isListening false when listener stopped")
    }

    /// A `start()` that throws leaves `isListening` false and does not retry
    /// automatically — only the next `update()` / `reconcile()` retries.
    func test_startThrows_isListeningFalse_noAutoRetry() {
        let listener = FakeListener()
        listener.shouldThrowOnStart = true
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm)

        ctrl.update { i in
            i.enabled = true; i.micAuthorized = true
            i.signedIn = true; i.appActive = true
        }

        XCTAssertFalse(ctrl.isListening, "throw → isListening false")
        XCTAssertFalse(listener.isRunning)
        XCTAssertEqual(listener.startCount, 1, "tried exactly once per reconcile")

        // No automatic retry; the next update() triggers another attempt.
        ctrl.update { _ in }
        XCTAssertEqual(listener.startCount, 2, "retried on next reconcile")
        XCTAssertFalse(ctrl.isListening, "still false (still throws)")
    }

    // MARK: - Review cycle 1 (C3, C4, W2, W3, W1, S4)

    /// C4 A: the shipped store, not a fake, is off when nothing was ever saved.
    func test_realSettingsStoreIsOffByDefaultAndPersists() throws {
        let suite = "wakeword-test-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = UserDefaultsWakeWordSettings(store: defaults)
        XCTAssertFalse(store.enabled)
        store.enabled = true
        XCTAssertTrue(UserDefaultsWakeWordSettings(store: defaults).enabled)
        XCTAssertTrue(defaults.bool(forKey: "wakeWord.enabled"))
    }

    /// C4 C: the indicator follows the listener through every transition, including a detection.
    func test_indicatorVisibleExactlyWhileListening() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let indicator = FakeIndicator()
        let ctrl = makeController(listener: listener, permission: perm, indicator: indicator)
        XCTAssertEqual(indicator.changes, [])
        setAllReady(ctrl)
        XCTAssertTrue(indicator.visible)
        ctrl.update { $0.appActive = false }
        XCTAssertFalse(indicator.visible)
        ctrl.update { $0.appActive = true }
        XCTAssertTrue(indicator.visible)
        listener.simulateDetected()
        XCTAssertFalse(indicator.visible, "hidden as soon as the microphone is released")
        XCTAssertEqual(indicator.changes, [true, false, true, false])
        XCTAssertEqual(indicator.visible, listener.isRunning)
    }

    /// W2: a missing model makes the feature unavailable, and the load isn't retried on every update.
    func test_modelUnavailableIsReportedOnceNotRetried() {
        let listener = FakeListener()
        listener.shouldThrowOnStart = true
        listener.startError = WakeWordListenerError.modelUnavailable
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        let ctrl = makeController(listener: listener, permission: perm, retry: retry)
        setAllReady(ctrl)
        XCTAssertEqual(ctrl.status, .unavailable)
        XCTAssertEqual(listener.startCount, 1)
        ctrl.update { $0.appActive = false }
        ctrl.update { $0.appActive = true }
        XCTAssertEqual(listener.startCount, 1, "no reload attempts")
        XCTAssertTrue(retry.pending.isEmpty)
    }

    /// C3: a start that fails (microphone busy) is retried with backoff, at most `maxRetries` times
    /// for the same inputs; a change of inputs gives a fresh budget.
    func test_startFailureRetriesWithBackoffThenGivesUp() {
        let listener = FakeListener()
        listener.shouldThrowOnStart = true
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        let ctrl = makeController(listener: listener, permission: perm, retry: retry)
        setAllReady(ctrl)
        var delays: [TimeInterval] = []
        for _ in 0..<8 {
            delays += retry.pending.map(\.0)
            retry.fireAll()
        }
        XCTAssertEqual(delays, [1, 2, 4, 8, 16])
        XCTAssertEqual(listener.startCount, 6, "first try + 5 retries")
        XCTAssertFalse(ctrl.isListening)
        listener.shouldThrowOnStart = false
        ctrl.update { $0.sessionBusy = true }
        ctrl.update { $0.sessionBusy = false }
        XCTAssertTrue(listener.isRunning, "new inputs, new attempt")
    }

    /// C3: the microphone dying under a running listener (.failed) restarts listening.
    func test_failedEventRestartsListening() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let indicator = FakeIndicator()
        let retry = RetryClock()
        let ctrl = makeController(listener: listener, permission: perm, indicator: indicator, retry: retry)
        setAllReady(ctrl)
        listener.simulateFailed()
        XCTAssertFalse(ctrl.isListening)
        XCTAssertFalse(indicator.visible, "no indicator over a dead microphone")
        XCTAssertEqual(retry.pending.map(\.0), [1])
        retry.fireAll()
        XCTAssertTrue(listener.isRunning)
        XCTAssertTrue(ctrl.isListening)
        XCTAssertTrue(indicator.visible)
    }

    /// W3: the message clears once access is granted, and appears if access is revoked while on.
    func test_permissionMessageFollowsThePermission() async {
        let listener = FakeListener()
        let perm = FakePermission(); perm.requestResult = false
        let ctrl = makeController(listener: listener, permission: perm)
        setActivation(ctrl)
        await ctrl.setEnabled(true)
        XCTAssertNotNil(ctrl.permissionDeniedMessage)
        perm.requestResult = true
        await ctrl.setEnabled(true)
        XCTAssertNil(ctrl.permissionDeniedMessage, "cleared on grant")
        XCTAssertTrue(listener.isRunning)
        perm.isGranted = false
        ctrl.refreshPermission()
        XCTAssertEqual(ctrl.status, .needsPermission)
        XCTAssertNotNil(ctrl.permissionDeniedMessage, "revoked in Settings while on")
        XCTAssertFalse(listener.isRunning)
    }

    /// W1: returning to the foreground clears an interruption whose end never came.
    func test_sceneBecameActiveClearsAStuckInterruption() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm)
        setAllReady(ctrl)
        ctrl.update { $0.audioInterrupted = true }
        XCTAssertFalse(listener.isRunning)
        ctrl.sceneBecameActive()
        XCTAssertFalse(ctrl.inputs.audioInterrupted)
        XCTAssertTrue(listener.isRunning)
    }

    /// W1: the monitor ignores the late "app was suspended" begin that has no end.
    func test_callMonitorIgnoresAppWasSuspendedInterruption() {
        let center = NotificationCenter()
        var calls: [(Bool, Bool)] = []
        let monitor = WakeWordCallMonitor(notificationCenter: center) { calls.append(($0, $1)) }
        func post(_ type: AVAudioSession.InterruptionType, reason: AVAudioSession.InterruptionReason? = nil) {
            var info: [AnyHashable: Any] = [AVAudioSessionInterruptionTypeKey: type.rawValue]
            if let reason { info[AVAudioSessionInterruptionReasonKey] = reason.rawValue }
            center.post(name: AVAudioSession.interruptionNotification, object: nil, userInfo: info)
        }
        post(.began, reason: .appWasSuspended)
        XCTAssertTrue(calls.isEmpty, "suspension isn't an interruption")
        post(.began, reason: .default)
        post(.ended)
        XCTAssertEqual(calls.map(\.1), [true, false])
        withExtendedLifetime(monitor) {}
    }

    /// S4: an earlier wake's timeout can't clear a later wake's hold.
    func test_staleHandoffTimeoutDoesNotClearANewerHold() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        var timeouts: [@MainActor () -> Void] = []
        let ctrl = makeController(listener: listener, permission: perm, timeoutHandler: { timeouts.append($0) })
        setAllReady(ctrl)
        listener.simulateDetected()
        ctrl.update { $0.assistantPresented = true }
        ctrl.update { $0.assistantPresented = false }
        XCTAssertTrue(listener.isRunning)
        listener.simulateDetected()                 // second wake
        XCTAssertTrue(ctrl.inputs.handoffPending)
        timeouts[0]()                               // the first wake's timer fires late
        XCTAssertTrue(ctrl.inputs.handoffPending, "still holding for the second wake")
        XCTAssertFalse(listener.isRunning)
        timeouts[1]()
        XCTAssertFalse(ctrl.inputs.handoffPending)
        XCTAssertTrue(listener.isRunning)
    }

    // MARK: - Review cycle 2 (Critical 1, Warnings 1-2)

    /// Critical 1: the app's controller must carry the on-screen indicator (M3).
    func test_sharedControllerDrivesTheIndicatorWindow() {
        XCTAssertTrue(WakeWordController.makeShared().indicatorPresenter is WakeWordIndicatorWindow)
    }

    /// Critical 1: the window really goes on screen, above the app, and away again.
    func test_indicatorWindowShowsAboveTheAppAndHides() throws {
        let window = WakeWordIndicatorWindow()
        XCTAssertFalse(window.isShowing)
        window.setVisible(true)
        XCTAssertTrue(window.isShowing, "needs a connected scene; the test host has one")
        XCTAssertGreaterThan(try XCTUnwrap(window.windowLevel), .normal)
        window.setVisible(true)
        XCTAssertTrue(window.isShowing)
        window.setVisible(false)
        XCTAssertFalse(window.isShowing)
    }

    /// Warning 1: stalls after healthy runs never use the budget up (the idle session's reconnect
    /// deactivates the audio session every few minutes).
    func test_failuresAfterHealthyRunsAlwaysRestart() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        var clock: TimeInterval = 1000
        let ctrl = makeController(listener: listener, permission: perm, retry: retry, now: { clock })
        setAllReady(ctrl)
        for round in 0..<7 {
            XCTAssertTrue(listener.isRunning, "round \(round)")
            clock += 60                                    // a minute of good listening
            listener.simulateFailed()
            XCTAssertEqual(retry.pending.map(\.0), [1], "round \(round): fresh budget, first delay")
            retry.fireAll()
        }
        XCTAssertTrue(listener.isRunning)
        XCTAssertFalse(ctrl.gaveUp)
    }

    /// Warning 1: back-to-back failures still give up, and say so.
    func test_repeatedQuickFailuresGiveUpVisibly() {
        let listener = FakeListener()
        listener.shouldThrowOnStart = true
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        let ctrl = makeController(listener: listener, permission: perm, retry: retry)
        setAllReady(ctrl)
        for _ in 0..<8 { retry.fireAll() }
        XCTAssertTrue(ctrl.gaveUp)
        ctrl.update { $0.appActive = false }
        XCTAssertFalse(ctrl.gaveUp, "new inputs clear it")
    }

    /// Warning 2: after activation clears a stuck interruption, a new real interruption still pauses.
    func test_interruptionAfterActivationClearStillPauses() async throws {
        let center = NotificationCenter()
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let ctrl = makeController(listener: listener, permission: perm, center: center)
        setAllReady(ctrl)
        func began() {
            center.post(name: AVAudioSession.interruptionNotification, object: nil,
                        userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue])
        }
        began()
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertTrue(ctrl.inputs.audioInterrupted)
        XCTAssertFalse(listener.isRunning)
        ctrl.sceneBecameActive()                           // the end never came
        XCTAssertTrue(listener.isRunning)
        began()                                            // Siri takes the session again
        try await Task.sleep(nanoseconds: 50_000_000)
        XCTAssertTrue(ctrl.inputs.audioInterrupted, "the monitor's stale copy would swallow this")
        XCTAssertFalse(listener.isRunning)
    }

    // MARK: - Review cycle 3 (Warnings 1-2)

    /// W2: a microphone that starts and stalls within the healthy period still uses the budget up.
    func test_quickStallsAfterStartStillGiveUp() {
        let listener = FakeListener()
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        var clock: TimeInterval = 1000
        let ctrl = makeController(listener: listener, permission: perm, retry: retry, now: { clock })
        setAllReady(ctrl)
        var delays: [TimeInterval] = []
        for _ in 0..<6 {
            XCTAssertTrue(listener.isRunning)
            clock += 3                                     // under healthyRunSeconds
            listener.simulateFailed()
            delays += retry.pending.map(\.0)
            retry.fireAll()
        }
        XCTAssertEqual(delays, [1, 2, 4, 8, 16])
        XCTAssertTrue(ctrl.gaveUp)
        XCTAssertFalse(listener.isRunning)
    }

    /// W1: a give-up shows a message in Account while the setting is on.
    func test_giveUpShowsAMessage() {
        let listener = FakeListener()
        listener.shouldThrowOnStart = true
        let perm = FakePermission(); perm.isGranted = true
        let retry = RetryClock()
        let ctrl = makeController(listener: listener, permission: perm, retry: retry)
        setAllReady(ctrl)
        XCTAssertNil(ctrl.stoppedMessageIfGaveUp)
        for _ in 0..<8 { retry.fireAll() }
        XCTAssertEqual(ctrl.stoppedMessageIfGaveUp, WakeWordController.stoppedMessage)
        ctrl.update { $0.appActive = false }
        XCTAssertNil(ctrl.stoppedMessageIfGaveUp)
    }
}
