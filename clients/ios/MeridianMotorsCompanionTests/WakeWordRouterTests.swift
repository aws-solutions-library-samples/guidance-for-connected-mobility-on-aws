import AppIntents
import XCTest
@testable import MeridianMotorsCompanion

/// The "open the Assistant listening" hand-off (spec `2026-11-12-hey-meridian`, PRD M1/M4/M5).
@MainActor
final class WakeWordRouterTests: XCTestCase {
    private var clock = Date(timeIntervalSince1970: 1_800_000_000)

    private func makeRouter() -> WakeWordRouter {
        WakeWordRouter(now: { [unowned self] in self.clock })
    }

    func testRequestIsConsumedOnce() {
        let r = makeRouter()
        r.requestListen(source: .wakeWord)
        XCTAssertEqual(r.consume()?.source, .wakeWord)
        XCTAssertNil(r.consume(), "single-shot")
        XCTAssertNil(r.pending)
    }

    func testNothingPendingConsumesNil() {
        XCTAssertNil(makeRouter().consume())
    }

    func testRequestAtMaxAgeIsStillFresh() {
        let r = makeRouter()
        r.requestListen(source: .siri)
        clock = clock.addingTimeInterval(WakeWordRouter.maxAge(for: .siri))
        XCTAssertEqual(r.consume()?.source, .siri)
    }

    func testStaleRequestIsDroppedAndCleared() {
        let r = makeRouter()
        r.requestListen(source: .siri)
        clock = clock.addingTimeInterval(WakeWordRouter.maxAge(for: .siri) + 1)
        XCTAssertNil(r.consume())
        XCTAssertNil(r.pending)
    }

    /// Security review cycle 1 S6: a Siri request waits for a sign-in, so it lives 60 s; a
    /// wake (consumed at once) keeps 120 s.
    func testSiriRequestsLiveSixtySeconds() {
        XCTAssertEqual(WakeWordRouter.maxAge(for: .siri), 60)
        XCTAssertEqual(WakeWordRouter.maxAge(for: .wakeWord), 120)
        let r = makeRouter()
        r.requestListen(source: .siri)
        clock = clock.addingTimeInterval(61)
        XCTAssertNil(r.consume(), "a 61 s old Siri request is stale")
    }

    func testClearDropsThePendingRequest() {
        let r = makeRouter()
        r.requestListen(source: .siri)
        r.clear()
        XCTAssertNil(r.pending)
        XCTAssertNil(r.consume())
    }

    /// Security review cycle 1 W1: signing out drops the shared router's pending request, so
    /// the next user's sign-in can't consume it and open the microphone.
    func testSignOutClearsTheSharedRouter() async {
        let session = AppSession()
        session.authState = .signedIn(idToken: "test-token", email: "a@example.com")
        WakeWordRouter.shared.requestListen(source: .siri)
        await session.signOut()
        XCTAssertNil(WakeWordRouter.shared.pending, "a request survived sign-out")
        XCTAssertNil(WakeWordRouter.shared.consume())
    }

    func testNewerRequestReplacesUnconsumedOne() {
        let r = makeRouter()
        r.requestListen(source: .siri)
        let first = r.pending?.id
        r.requestListen(source: .wakeWord)
        XCTAssertNotEqual(r.pending?.id, first)
        XCTAssertEqual(r.consume()?.source, .wakeWord)
    }

    /// PRD M4: a request never replaces a presentation already on screen (a P0 alert's, or a
    /// session the owner started).
    func testRequestDoesNotPresentOverAnOpenAssistant() {
        let req = ListenRequest(id: UUID(), source: .wakeWord, createdAt: clock)
        XCTAssertTrue(WakeWordRouter.shouldPresent(for: req, assistantPresented: false))
        XCTAssertFalse(WakeWordRouter.shouldPresent(for: req, assistantPresented: true))
        XCTAssertFalse(WakeWordRouter.shouldPresent(for: nil, assistantPresented: false))
    }

    // MARK: AskMeridianIntent (PRD M5)

    func testIntentOpensTheApp() {
        XCTAssertTrue(AskMeridianIntent.openAppWhenRun)
    }

    func testIntentPostsASiriListenRequest() async throws {
        _ = WakeWordRouter.shared.consume()
        _ = try await AskMeridianIntent().perform()
        XCTAssertEqual(WakeWordRouter.shared.consume()?.source, .siri)
    }
}
