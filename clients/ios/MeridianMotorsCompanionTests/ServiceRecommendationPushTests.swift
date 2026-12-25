// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, § F).
// Tests for iOS push actions and routing.
//
// MUTANT EVIDENCE (each applied, observed to fail the named assertion, then reverted):
//
//   M1. ASK routes to "p0_push" instead of "service_rec":
//       test_ask_action_routes_to_service_rec FAILS
//       (openAssistantReason=="p0_push", not "service_rec").
//
//   M2. Service push goes to open(findingId:) instead of openServiceBooking:
//       test_book_action_routes_to_service_booking FAILS
//       (openServiceBookingFindingId==nil, openFindingId=="FIND-svc-002").
//
//   M3. severity=="p0" with BOOK action goes to booking instead of assistant:
//       test_p0_beats_service_book_action FAILS
//       (openAssistantReason==nil, openServiceBookingFindingId=="FIND-p0-svc-001").
//
//   M4. BOOK action registered without .foreground:
//       test_book_action_has_foreground_option FAILS
//       (options does not contain .foreground).
//
//   M5. service_rec disconnects and restarts a .talking session:
//       test_service_rec_drops_reason_for_talking_session FAILS
//       (disconnectCalls==1, pendingOpenReason=="service_rec").

import XCTest
import UserNotifications
@testable import MeridianMotorsCompanion

// MARK: - Fakes

/// Captures the full Set<UNNotificationCategory> for action-options inspection.
private final class CapturingNotificationCenter: NotificationCenterProtocol {
    private(set) var capturedCategories: Set<UNNotificationCategory> = []

    func requestAuthorization(options: UNAuthorizationOptions) async throws -> Bool { true }

    func setNotificationCategories(_ categories: Set<UNNotificationCategory>) {
        capturedCategories = categories
    }
}

/// Minimal ConnectPreparable fake for prepareConnect tests.
/// Models FakeConnectTarget from ProactiveP0Tests (same interface, independent copy).
@MainActor
private final class FakeConnectTarget: ConnectPreparable {
    var state: VoiceSessionViewModel.State
    var isConnectInFlight: Bool = false
    var pendingAvxFindingId: String?
    var pendingOpenReason: String?
    var isTalking = false
    var handoffIsActive = false
    var isCallbackRinging = false
    /// Conversation content guard (C1 fix): a session with a non-empty transcript is live.
    var transcript: [VoiceSessionViewModel.TranscriptEntry] = []
    /// Synthesizer guard (C1 fix): a P0 `platform.speak` directive is in progress.
    var synthesizerIsSpeaking: Bool = false
    /// Open-reason guard (C1 fix): a P0 session (`"p0_push"`) is not cut.
    var sessionOpenReason: String?
    /// In-session P0 classification guard (review cycle 2 Suggestion 1).
    var latestClassification: String?
    private(set) var disconnectCalls = 0

    init(state: VoiceSessionViewModel.State) {
        self.state = state
    }

    func disconnect() async {
        disconnectCalls += 1
        state = .disconnected
    }
}

// MARK: - ServiceRecommendationPushTests

@MainActor
final class ServiceRecommendationPushTests: XCTestCase {

    // MARK: - Helpers

    private func servicePayload(findingId: String = "FIND-svc-001",
                                severity: String = "soon") -> [AnyHashable: Any] {
        [
            "finding_id": findingId,
            "finding_kind": "concierge.service",
            "severity": severity,
            "open": "service_recommendation",
        ]
    }

    // MARK: - M1: ASK → openAssistant("service_rec"), NOT "p0_push"

    /// Mutant M1: route ASK to openAssistant(openReason: "p0_push") instead of "service_rec".
    /// That mutant leaves openAssistantReason == "p0_push" and fails the equality check.
    func test_ask_action_routes_to_service_rec() {
        let router = AVXDeepLinkRouter()

        router.route(notification: servicePayload(), actionIdentifier: "ASK")

        XCTAssertEqual(
            router.openAssistantReason, "service_rec",
            "ASK on AVX_SERVICE MUST open the assistant with openReason='service_rec'. "
            + "Mutant M1: routing to 'p0_push' leaves openAssistantReason='p0_push' → FAILS here."
        )
        XCTAssertNil(router.openServiceBookingFindingId,
            "ASK must not open the booking sheet.")
        XCTAssertNil(router.openFindingId,
            "ASK must not set openFindingId.")
    }

    // MARK: - M2: BOOK → openServiceBooking, NOT open(findingId:)

    /// Mutant M2: route BOOK to open(findingId:) instead of openServiceBooking.
    /// That mutant sets openFindingId and leaves openServiceBookingFindingId nil → FAILS.
    func test_book_action_routes_to_service_booking() {
        let router = AVXDeepLinkRouter()

        router.route(notification: servicePayload(findingId: "FIND-svc-002"),
                     actionIdentifier: "BOOK")

        XCTAssertEqual(
            router.openServiceBookingFindingId, "FIND-svc-002",
            "BOOK on AVX_SERVICE MUST call openServiceBooking, not open(findingId:). "
            + "Mutant M2: routing to open(findingId:) leaves openServiceBookingFindingId==nil → FAILS here."
        )
        XCTAssertNil(router.openFindingId,
            "BOOK must not set openFindingId (Alerts-tab path).")
        XCTAssertNil(router.openAssistantReason,
            "BOOK must not open the assistant.")
    }

    // MARK: - Default tap → openServiceBooking

    func test_default_tap_on_service_recommendation_opens_booking() {
        let router = AVXDeepLinkRouter()

        // No actionIdentifier → uses UNNotificationDefaultActionIdentifier (body tap).
        router.route(notification: servicePayload(findingId: "FIND-svc-tap"))

        XCTAssertEqual(router.openServiceBookingFindingId, "FIND-svc-tap",
            "Body-tap on a service recommendation MUST open the booking sheet.")
        XCTAssertNil(router.openAssistantReason)
        XCTAssertNil(router.openFindingId)
    }

    // MARK: - M3: severity=="p0" beats BOOK action (P0 must win)

    /// Mutant M3: check service_recommendation before P0, so BOOK routes to booking.
    /// That mutant sets openServiceBookingFindingId and fails the openAssistantReason assertion.
    func test_p0_beats_service_book_action() {
        let router = AVXDeepLinkRouter()

        router.route(notification: [
            "finding_id": "FIND-p0-svc-001",
            "finding_kind": "concierge.service",
            "severity": "p0",
            "open": "service_recommendation",
        ], actionIdentifier: "BOOK")

        XCTAssertEqual(
            router.openAssistantReason, "p0_push",
            "severity=p0 MUST route to the assistant even when action is BOOK. "
            + "Mutant M3: service_recommendation before P0 → openServiceBookingFindingId set → FAILS here."
        )
        XCTAssertNil(router.openServiceBookingFindingId,
            "P0 wins: booking must NOT be opened.")
        XCTAssertNil(router.openFindingId)
    }

    // MARK: - M4: BOOK action has .foreground option

    /// Mutant M4: register BOOK without .foreground (options: []).
    /// That mutant leaves options empty → contains(.foreground) == false → FAILS here.
    nonisolated func test_book_action_has_foreground_option() {
        let center = CapturingNotificationCenter()
        let defaults = UserDefaults(
            suiteName: "test.ServiceRecommendationPushTests.book_fg.\(UUID().uuidString)")!
        let svc = NotificationConsentService(center: center, defaults: defaults)

        svc.registerCategories()

        let serviceCategory = center.capturedCategories
            .first(where: { $0.identifier == "AVX_SERVICE" })
        XCTAssertNotNil(serviceCategory, "AVX_SERVICE category must be registered.")

        let bookAction = serviceCategory?.actions.first(where: { $0.identifier == "BOOK" })
        XCTAssertNotNil(bookAction,
            "BOOK action must exist in AVX_SERVICE (spec § F).")
        XCTAssertTrue(
            bookAction?.options.contains(.foreground) == true,
            "BOOK action MUST have .foreground so the app opens from the lock screen. "
            + "Mutant M4: removing .foreground → options empty → FAILS here."
        )
    }

    /// ASK action also has .foreground.
    nonisolated func test_ask_action_has_foreground_option() {
        let center = CapturingNotificationCenter()
        let defaults = UserDefaults(
            suiteName: "test.ServiceRecommendationPushTests.ask_fg.\(UUID().uuidString)")!
        let svc = NotificationConsentService(center: center, defaults: defaults)

        svc.registerCategories()

        let serviceCategory = center.capturedCategories
            .first(where: { $0.identifier == "AVX_SERVICE" })
        let askAction = serviceCategory?.actions.first(where: { $0.identifier == "ASK" })
        XCTAssertNotNil(askAction, "ASK action must exist in AVX_SERVICE.")
        XCTAssertTrue(
            askAction?.options.contains(.foreground) == true,
            "ASK action MUST have .foreground."
        )
    }

    // MARK: - M5: service_rec does NOT restart a .talking session

    /// Mutant M5: service_rec disconnects and applies reason for .talking state.
    /// That mutant sets disconnectCalls==1 and pendingOpenReason=="service_rec" → FAILS here.
    func test_service_rec_drops_reason_for_talking_session() async {
        let vm = FakeConnectTarget(state: .talking)

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: "FIND-svc-003")

        XCTAssertNil(
            vm.pendingOpenReason,
            "service_rec MUST NOT cut a live .talking session; reason must be dropped. "
            + "Mutant M5: disconnect+apply for .talking → pendingOpenReason=='service_rec' → FAILS here."
        )
        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec must NOT disconnect a .talking session.")
        XCTAssertEqual(outcome, .notNeeded)
    }

    // MARK: - Additional coverage: prepareConnect state machine

    func test_service_rec_applies_for_disconnected() async {
        let vm = FakeConnectTarget(state: .disconnected)

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.pendingOpenReason, "service_rec",
            "service_rec in .disconnected: apply the reason directly.")
        XCTAssertEqual(vm.disconnectCalls, 0,
            "No disconnect needed when already disconnected.")
        XCTAssertEqual(outcome, .notNeeded)
    }

    func test_service_rec_applies_for_error_state() async {
        let vm = FakeConnectTarget(state: .error("simulated"))

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.pendingOpenReason, "service_rec",
            "service_rec in .error: apply the reason directly.")
        XCTAssertEqual(vm.disconnectCalls, 0)
    }

    /// A `.ready` session that is busy by the wake word's rule (a live chat, a ringing
    /// callback, the mic held) is never cut: the reason is dropped, no disconnect.
    func test_service_rec_drops_reason_for_busy_ready_session() async {
        for flag in ["handoff", "callback", "talking"] {
            let vm = FakeConnectTarget(state: .ready)
            switch flag {
            case "handoff": vm.handoffIsActive = true
            case "callback": vm.isCallbackRinging = true
            default: vm.isTalking = true
            }
            await AssistantTabView.prepareConnect(vm: vm, openReason: "service_rec", findingId: nil)
            XCTAssertEqual(vm.disconnectCalls, 0, "service_rec must not cut a busy .ready session (\(flag))")
            XCTAssertNil(vm.pendingOpenReason, "service_rec reason must be dropped on a busy .ready session (\(flag))")
        }
    }

    func test_service_rec_disconnects_ready_session() async {
        let vm = FakeConnectTarget(state: .ready)

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 1,
            "service_rec must disconnect the pre-warmed .ready session.")
        XCTAssertEqual(vm.pendingOpenReason, "service_rec",
            "Reason applied after disconnect.")
    }

    func test_service_rec_drops_reason_for_thinking_session() async {
        let vm = FakeConnectTarget(state: .thinking)

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertNil(vm.pendingOpenReason,
            "service_rec must not cut a .thinking session.")
        XCTAssertEqual(vm.disconnectCalls, 0)
    }

    // MARK: - C1 fix: .ready guards — transcript, p0_push, synthesizer (review cycle 1 C1)

    /// A `.ready` session with a non-empty transcript is a live conversation between
    /// turns and must not be cut by service_rec.
    /// Mutant M2 (drop transcript check): removes `vm.transcript.isEmpty` → `.ready` is
    /// restarted even when the owner is mid-conversation → test_service_rec_disconnects_ready_session
    /// would restart it; this test specifically exercises the transcript guard.
    func test_service_rec_drops_reason_for_ready_session_with_transcript() async {
        let vm = FakeConnectTarget(state: .ready)
        vm.transcript = [VoiceSessionViewModel.TranscriptEntry(id: UUID(), role: "user", text: "Hello", isFinal: true)]

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .ready session that has a non-empty transcript. "
            + "Mutant M2: dropping the transcript check restarts it and fails here.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped when the transcript is non-empty.")
    }

    /// A `.ready` session opened with `"p0_push"` is a live P0 alert session and must
    /// not be cut by service_rec.
    /// Mutant M3 (drop p0_push check): removes `vm.sessionOpenReason != "p0_push"` →
    /// the P0 session is restarted without p0_push, losing the alert context.
    func test_service_rec_drops_reason_for_p0_push_session() async {
        let vm = FakeConnectTarget(state: .ready)
        vm.sessionOpenReason = "p0_push"

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .ready session opened with p0_push. "
            + "Mutant M3: dropping the p0_push check restarts it and fails here.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped when the session was opened with p0_push.")
    }

    /// A `.ready` session while the speech synthesizer is actively speaking a P0 directive
    /// must not be cut by service_rec.
    /// Mutant M4 (drop synthesizer check): removes `!vm.synthesizerIsSpeaking` →
    /// the session is restarted while the P0 directive is still being spoken.
    func test_service_rec_drops_reason_when_synthesizer_speaking() async {
        let vm = FakeConnectTarget(state: .ready)
        vm.synthesizerIsSpeaking = true

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .ready session while the synthesizer is speaking. "
            + "Mutant M4: dropping the synthesizer check restarts it and fails here.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped when the synthesizer is speaking.")
    }

    /// A `.ready` session that has surfaced a P0 via the in-session AVX watcher
    /// (empty transcript, nil sessionOpenReason, but latestClassification=="P0") must
    /// not be cut by service_rec.
    ///
    /// review cycle 2 Suggestion 1: the AVX P0 watcher fires in every bidi session.
    /// If a P0 is raised while the cover is closed, `platform.speak` fires and the
    /// cover closes — leaving transcript empty and sessionOpenReason nil but
    /// `latestClassification == "P0"`.  Without this guard, service_rec restarts that
    /// session, losing the P0 alert context.
    ///
    /// Mutant M3 (drop classification conjunct): removes `vm.latestClassification != "P0"`
    /// from `isPrewarmedIdle` → the session is restarted → `disconnectCalls == 1` → FAILS.
    func test_service_rec_drops_reason_for_p0_classification_session() async {
        let vm = FakeConnectTarget(state: .ready)
        // transcript empty, no open reason, synthesizer silent — looks idle — but a P0
        // was surfaced by the in-session watcher.
        vm.latestClassification = "P0"

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .ready session that has surfaced a P0 classification. "
            + "Mutant M3: dropping the latestClassification != 'P0' conjunct restarts the session "
            + "and sets disconnectCalls==1 → FAILS here.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped when the session has surfaced a P0.")
    }

    // MARK: - W5: .connecting and .speaking rows (review cycle 1 W5)

    /// A `.connecting` session is in-flight and must not be cut by service_rec.
    /// Mutant M6 (apply service_rec during .connecting): the in-flight connect has
    /// already consumed `pendingOpenReason`, so the mutant leaves service_rec pending
    /// for the next unrelated connect — the same leak cycle 4 S5 closed for p0_push.
    func test_service_rec_drops_reason_for_connecting_session() async {
        let vm = FakeConnectTarget(state: .connecting)

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .connecting session. "
            + "Mutant M6: applying service_rec during .connecting leaves a stale reason "
            + "for the next connect → fails here.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped during .connecting.")
    }

    /// A `.speaking` session (voice assistant mid-utterance) must not be cut by service_rec.
    func test_service_rec_drops_reason_for_speaking_session() async {
        let vm = FakeConnectTarget(state: .speaking)

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: nil)

        XCTAssertEqual(vm.disconnectCalls, 0,
            "service_rec MUST NOT cut a .speaking session.")
        XCTAssertNil(vm.pendingOpenReason,
            "service_rec reason must be dropped during .speaking.")
    }

    /// Confirm the existing empty-idle `.ready` case still restarts (regression guard).
    func test_service_rec_still_disconnects_idle_empty_ready_session() async {
        let vm = FakeConnectTarget(state: .ready)
        // transcript is empty, sessionOpenReason is nil, synthesizerIsSpeaking is false
        // — the pre-warmed idle session, which must be restarted.

        await AssistantTabView.prepareConnect(
            vm: vm, openReason: "service_rec", findingId: "FIND-idle-001")

        XCTAssertEqual(vm.disconnectCalls, 1,
            "service_rec must still disconnect the pre-warmed idle .ready session.")
        XCTAssertEqual(vm.pendingOpenReason, "service_rec",
            "Reason applied after disconnecting the idle session.")
    }

    // MARK: - openServiceBooking lifecycle

    func test_openServiceBooking_sets_findingId() {
        let router = AVXDeepLinkRouter()

        router.openServiceBooking(findingId: "FIND-svc-lifecycle-001")

        XCTAssertEqual(router.openServiceBookingFindingId, "FIND-svc-lifecycle-001")
    }

    func test_consumeOpenServiceBookingFindingId_clears_state() {
        let router = AVXDeepLinkRouter()
        router.openServiceBooking(findingId: "FIND-svc-lifecycle-002")
        XCTAssertNotNil(router.openServiceBookingFindingId)

        router.consumeOpenServiceBookingFindingId()

        XCTAssertNil(router.openServiceBookingFindingId,
            "consumeOpenServiceBookingFindingId must clear the field (single-shot lifecycle).")
    }

    func test_service_booking_does_not_affect_openFindingId() {
        let router = AVXDeepLinkRouter()
        router.open(findingId: "FIND-existing")
        router.openServiceBooking(findingId: "FIND-svc-new")

        XCTAssertEqual(router.openFindingId, "FIND-existing",
            "openServiceBooking must not disturb openFindingId.")
        XCTAssertEqual(router.openServiceBookingFindingId, "FIND-svc-new")
    }

    // MARK: - Existing non-service routes unchanged

    func test_non_service_recommendation_finding_tap_uses_existing_path() {
        let router = AVXDeepLinkRouter()

        router.route(notification: [
            "finding_id": "FIND-attention-001",
            "finding_kind": "health.brakes",
            "severity": "attention",
        ])

        XCTAssertEqual(router.openFindingId, "FIND-attention-001",
            "Non-service-recommendation finding taps must use the existing open(findingId:) path.")
        XCTAssertNil(router.openServiceBookingFindingId)
        XCTAssertNil(router.openAssistantReason)
    }

    // MARK: - AVX_SERVICE category has both BOOK and ASK actions

    nonisolated func test_service_category_has_book_and_ask_actions() {
        let center = CapturingNotificationCenter()
        let defaults = UserDefaults(
            suiteName: "test.ServiceRecommendationPushTests.actions.\(UUID().uuidString)")!
        let svc = NotificationConsentService(center: center, defaults: defaults)

        svc.registerCategories()

        let serviceCategory = center.capturedCategories
            .first(where: { $0.identifier == "AVX_SERVICE" })
        XCTAssertNotNil(serviceCategory)

        let identifiers = serviceCategory?.actions.map(\.identifier) ?? []
        XCTAssertTrue(identifiers.contains("BOOK"), "BOOK action must be registered.")
        XCTAssertTrue(identifiers.contains("ASK"), "ASK action must be registered.")
        XCTAssertEqual(identifiers.count, 2, "AVX_SERVICE must have exactly 2 actions.")
    }

    // MARK: - SAFETY and COVERAGE categories unchanged (no actions)

    nonisolated func test_safety_and_coverage_categories_have_no_actions() {
        let center = CapturingNotificationCenter()
        let defaults = UserDefaults(
            suiteName: "test.ServiceRecommendationPushTests.other_cats.\(UUID().uuidString)")!
        let svc = NotificationConsentService(center: center, defaults: defaults)

        svc.registerCategories()

        let safety = center.capturedCategories.first(where: { $0.identifier == "AVX_SAFETY" })
        let coverage = center.capturedCategories.first(where: { $0.identifier == "AVX_COVERAGE" })

        XCTAssertEqual(safety?.actions.count, 0,
            "AVX_SAFETY must still have no actions (unchanged).")
        XCTAssertEqual(coverage?.actions.count, 0,
            "AVX_COVERAGE must still have no actions (unchanged).")
    }
}
