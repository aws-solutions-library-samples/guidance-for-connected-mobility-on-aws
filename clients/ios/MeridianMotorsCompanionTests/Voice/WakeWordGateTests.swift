import XCTest
@testable import MeridianMotorsCompanion

/// Whether the app may listen for "Hey Meridian" (spec `2026-11-12-hey-meridian`, PRD M2/M3).
final class WakeWordGateTests: XCTestCase {
    /// Every condition met: listening.
    private func ready() -> WakeWordInputs {
        var i = WakeWordInputs()
        i.enabled = true
        i.micAuthorized = true
        i.modelAvailable = true
        i.signedIn = true
        i.appActive = true
        return i
    }

    func testDefaultInputsAreOff() {
        XCTAssertEqual(WakeWordGate.status(for: WakeWordInputs()), .off)
        XCTAssertFalse(WakeWordInputs().enabled, "off by default (PRD M2)")
    }

    func testAllConditionsMetListens() {
        XCTAssertEqual(WakeWordGate.status(for: ready()), .listening)
        XCTAssertTrue(WakeWordGate.status(for: ready()).shouldListen)
    }

    func testSettingOffWinsOverEverything() {
        var i = ready(); i.enabled = false
        XCTAssertEqual(WakeWordGate.status(for: i), .off)
    }

    func testNoPermissionNeedsPermission() {
        var i = ready(); i.micAuthorized = false
        XCTAssertEqual(WakeWordGate.status(for: i), .needsPermission)
    }

    func testModelMissingIsUnavailable() {
        var i = ready(); i.modelAvailable = false
        XCTAssertEqual(WakeWordGate.status(for: i), .unavailable)
    }

    func testEachPauseConditionPausesWithItsReason() {
        let cases: [(WritableKeyPath<WakeWordInputs, Bool>, Bool, WakeWordPauseReason)] = [
            (\.signedIn, false, .notSignedIn),
            (\.appActive, false, .background),
            (\.inCall, true, .call),
            (\.audioInterrupted, true, .interruption),
            (\.assistantPresented, true, .assistantOpen),
            (\.sessionBusy, true, .sessionBusy),
            (\.handoffPending, true, .handingOff),
        ]
        for (path, value, reason) in cases {
            var i = ready()
            i[keyPath: path] = value
            XCTAssertEqual(WakeWordGate.status(for: i), .paused(reason), "\(reason)")
            XCTAssertFalse(WakeWordGate.status(for: i).shouldListen, "\(reason)")
        }
    }

    func testOnlyListeningShouldListen() {
        let others: [WakeWordStatus] = [.off, .needsPermission, .unavailable, .paused(.call)]
        XCTAssertTrue(others.allSatisfy { !$0.shouldListen })
    }

    // MARK: isSessionBusy

    func testIdleReadySessionIsNotBusy() {
        for state: VoiceSessionViewModel.State in [.ready, .disconnected, .connecting, .error("x")] {
            XCTAssertFalse(WakeWordGate.isSessionBusy(state: state, isTalking: false,
                                                      handoffActive: false, callbackRinging: false), "\(state)")
        }
    }

    func testTalkingThinkingSpeakingAreBusy() {
        for state: VoiceSessionViewModel.State in [.talking, .thinking, .speaking] {
            XCTAssertTrue(WakeWordGate.isSessionBusy(state: state, isTalking: false,
                                                     handoffActive: false, callbackRinging: false), "\(state)")
        }
    }

    func testTalkingFlagHandoffAndCallbackAreBusyEvenWhenReady() {
        XCTAssertTrue(WakeWordGate.isSessionBusy(state: .ready, isTalking: true, handoffActive: false, callbackRinging: false))
        XCTAssertTrue(WakeWordGate.isSessionBusy(state: .ready, isTalking: false, handoffActive: true, callbackRinging: false))
        XCTAssertTrue(WakeWordGate.isSessionBusy(state: .ready, isTalking: false, handoffActive: false, callbackRinging: true))
    }
}
