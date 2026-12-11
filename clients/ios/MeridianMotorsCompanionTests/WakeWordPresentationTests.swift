import XCTest
@testable import MeridianMotorsCompanion

/// How MainTabView and AssistantTabView act on a listen request (spec `2026-11-12-hey-meridian`,
/// task 3.1; review cycle 1 C1, C4 B, W4). `WakeWordPresentation.handle` is the function
/// MainTabView calls, with a real `WakeWordRouter`.
@MainActor
final class WakeWordPresentationTests: XCTestCase {
    private var clock = Date(timeIntervalSince1970: 1_800_000_000)
    private func router() -> WakeWordRouter { WakeWordRouter(now: { [unowned self] in self.clock }) }

    private func handle(_ r: WakeWordRouter, presented: Bool, signedIn: Bool = true) -> WakeWordPresentation.Action {
        WakeWordPresentation.handle(router: r, signedIn: signedIn, assistantPresented: presented)
    }

    func testNothingPendingDoesNothing() {
        XCTAssertEqual(handle(router(), presented: false), .none)
    }

    /// Security review cycle 1 S1: signed out, a request opens nothing and isn't consumed.
    func testSignedOutDoesNothingAndLeavesTheRequest() {
        let r = router()
        r.requestListen(source: .siri)
        XCTAssertEqual(handle(r, presented: false, signedIn: false), .none)
        XCTAssertEqual(handle(r, presented: true, signedIn: false), .none)
        XCTAssertNotNil(r.pending)
    }

    func testWakeOpensTheAssistantWhenItIsClosedAndConsumesTheRequest() {
        let r = router()
        r.requestListen(source: .wakeWord)
        XCTAssertEqual(handle(r, presented: false), .present)
        XCTAssertNil(r.pending)
        XCTAssertEqual(handle(r, presented: false), .none, "single-shot")
    }

    /// PRD M4: a wake never replaces an Assistant that is already up.
    func testWakeIsDroppedWhenTheAssistantIsUp() {
        let r = router()
        r.requestListen(source: .wakeWord)
        XCTAssertEqual(handle(r, presented: true), .drop)
        XCTAssertNil(r.pending)
    }

    /// W4 / PRD M5: Siri over an open Assistant asks that Assistant to listen in place
    /// (nothing is rebuilt; AssistantTabView checks its own session, see shouldListenNow).
    func testSiriOverAnOpenAssistantListensInPlace() {
        let r = router()
        r.requestListen(source: .siri)
        XCTAssertEqual(handle(r, presented: true), .listenInOpenAssistant)
        r.requestListen(source: .siri)
        XCTAssertEqual(handle(r, presented: false), .present)
    }

    func testStaleRequestIsDroppedSilently() {
        let r = router()
        r.requestListen(source: .siri)
        clock = clock.addingTimeInterval(WakeWordRouter.maxAge(for: .siri) + 1)
        XCTAssertEqual(handle(r, presented: false), .none)
    }

    // MARK: AssistantTabView.shouldListenNow (Siri in an open Assistant)

    func testListensNowOnlyOnAnIdleNonP0Session() {
        func listen(_ reason: String? = nil, _ state: VoiceSessionViewModel.State = .ready, talking: Bool = false,
                    handoff: Bool = false, ringing: Bool = false) -> Bool {
            AssistantTabView.shouldListenNow(openReason: reason, state: state, isTalking: talking,
                                             handoffActive: handoff, callbackRinging: ringing)
        }
        XCTAssertTrue(listen())
        XCTAssertFalse(listen("p0_push"))
        for state: VoiceSessionViewModel.State in [.talking, .thinking, .speaking, .connecting, .disconnected, .error("x")] {
            XCTAssertFalse(listen(nil, state), "\(state)")
        }
        XCTAssertFalse(listen(talking: true))
        XCTAssertFalse(listen(handoff: true))
        XCTAssertFalse(listen(ringing: true), "cycle 3 W3: a ringing P0 callback is busy")
    }

    // MARK: AssistantTabView.shouldStartListening

    func testStartsListeningOnceWhenAsked() {
        XCTAssertTrue(AssistantTabView.shouldStartListening(startListening: true, openReason: nil, alreadyStarted: false))
        XCTAssertFalse(AssistantTabView.shouldStartListening(startListening: true, openReason: nil, alreadyStarted: true))
        XCTAssertFalse(AssistantTabView.shouldStartListening(startListening: false, openReason: nil, alreadyStarted: false))
    }

    /// C1: a P0 presentation never opens the microphone by itself, even if `startListening`
    /// leaked into it from a wake-opened Assistant.
    func testNeverStartsListeningOnAP0Presentation() {
        XCTAssertFalse(AssistantTabView.shouldStartListening(startListening: true, openReason: "p0_push", alreadyStarted: false))
    }
}
