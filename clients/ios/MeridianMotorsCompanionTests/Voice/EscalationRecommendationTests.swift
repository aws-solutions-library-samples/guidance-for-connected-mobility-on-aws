import XCTest
@testable import MeridianMotorsCompanion

/// The critical card stays on screen in the Assistant (issue
/// `2026-12-10-critical-card-scrolls-away`). On staging each new
/// transcript message scrolled the P0 card, and its Request roadside, off screen.
///
/// Mutants (each must fail a test here): the predicate pins a P1; it doesn't pin a P0; it
/// ignores compact height; it ignores accessibility text sizes; the pinned block is removed
/// from `body`; the in-scroll card loses its `if !pinsRecommendationCard` guard (the card
/// would render twice). Record: `issues/2026-12-10-critical-card-scrolls-away/mutants.py`.
@MainActor
final class AssistantCriticalCardPinTests: XCTestCase {

    private func snapshot(_ level: String) -> EscalationRecommendation.Snapshot? {
        guard case .recommend(let s) = EscalationRecommendation.evaluate(
            level: level, source: "classifier", category: nil, at: Date(timeIntervalSince1970: 1_000_000)
        ) else { return nil }
        return s
    }

    private func pins(_ s: EscalationRecommendation.Snapshot?, compact: Bool = false, ax: Bool = false) -> Bool {
        AssistantTabView.pinsRecommendationCard(s, compactHeight: compact, accessibilityTextSize: ax)
    }

    func test_criticalCard_isPinned_inRegularHeightAndTextSize() {
        let p0 = snapshot("P0")
        XCTAssertNotNil(p0)
        XCTAssertTrue(pins(p0))
    }

    func test_p1Card_andNoCard_scrollWithTheSession() {
        let p1 = snapshot("P1")
        XCTAssertNotNil(p1)
        XCTAssertFalse(pins(p1))
        XCTAssertFalse(pins(nil))
    }

    /// Review cycle 1 W1: a pinned card can't scroll, so where it could crowd out the
    /// conversation (landscape, accessibility text sizes) it scrolls with the session.
    func test_criticalCard_isNotPinned_inCompactHeightOrAtAccessibilitySizes() {
        let p0 = snapshot("P0")
        XCTAssertFalse(pins(p0, compact: true))
        XCTAssertFalse(pins(p0, ax: true))
        XCTAssertFalse(pins(p0, compact: true, ax: true))
    }

    /// The card renders in exactly one of two places: above the `ScrollView` when pinned,
    /// inside it otherwise. Read from the source because the view has no test seam (runs on
    /// the build host's simulator, where the source tree is on disk).
    func test_body_rendersTheCardAboveTheScrollViewWhenPinned_andOnlyOnce() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()   // Voice
            .deletingLastPathComponent()   // MeridianMotorsCompanionTests
            .deletingLastPathComponent()   // clients/ios
            .appendingPathComponent("MeridianMotorsCompanion/Views/AssistantTabView.swift")
        let src = try String(contentsOf: url, encoding: .utf8)
        let bodyStart = try XCTUnwrap(src.range(of: "var body: some View {"))
        let bodyEnd = try XCTUnwrap(src.range(of: ".safeAreaInset(edge: .bottom)", range: bodyStart.upperBound..<src.endIndex))
        let stack = src[bodyStart.upperBound..<bodyEnd.lowerBound]
        let pinned = try XCTUnwrap(stack.range(of: "if pinsRecommendationCard {"))
        let scroll = try XCTUnwrap(stack.range(of: "ScrollView {"))
        XCTAssertLessThan(pinned.lowerBound, scroll.lowerBound, "the pinned card must sit outside the ScrollView")
        XCTAssertTrue(stack[pinned.upperBound..<scroll.lowerBound].contains("escalationRecommendationCard"))
        let scrolled = stack[scroll.upperBound...]
        let guardRange = try XCTUnwrap(scrolled.range(of: "if !pinsRecommendationCard {"))
        XCTAssertTrue(
            scrolled[guardRange.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines)
                .hasPrefix("escalationRecommendationCard"),
            "inside the ScrollView the card renders only when not pinned"
        )
        // Two renders in the stack, and nowhere else in the file but its own definition, so a
        // third render added later (an overlay, a top inset) fails here.
        XCTAssertEqual(stack.components(separatedBy: "escalationRecommendationCard").count - 1, 2)
        XCTAssertEqual(src.components(separatedBy: "escalationRecommendationCard").count - 1, 3)
    }
}

/// Escalation-recommendation affordance — CVX spec
/// `2026-09-23-cvx-escalation-recommend-not-act`, Tasks 3.1 and 3.2.
///
/// WHAT IS PINNED
/// --------------
/// 3.1 — the render gate fails closed. The card shows iff the level is P0/P1 AND
///       `source` is present and recognised. Absent `source` is an UNKNOWN
///       protocol shape, not "classifier" (iOS used to document the reverse, and
///       the server now always sends it). The known set mirrors the server's
///       `CLASSIFICATION_SOURCES`, pinned here as a cross-repo contract.
/// 3.2 — the tap message carries only an intent: no severity, no dispatch flag.
///       Roadside is offered on P0 only. The roadside confirmation does not
///       claim a truck is coming. A P0 classification alone never opens a chat
///       (the server does that only when a tenant opts in; this client never does).
///
/// Each load-bearing assertion names the mutation it was verified against; the
/// record is in the spec's decisions.md.
@MainActor
final class EscalationRecommendationTests: XCTestCase {

    private let t0 = Date(timeIntervalSince1970: 1_000_000)

    // MARK: - Cross-repo contract

    /// Mirrors `CLASSIFICATION_SOURCES` in CVX `agents/supervisor/bidi_app.py`.
    /// If the server adds a source, this client fails closed on it until this
    /// set is deliberately extended — which is the intended degradation.
    func test_knownSources_mirrorServerEnum() {
        XCTAssertEqual(
            EscalationRecommendation.knownClassificationSources,
            ["classifier", "driver-confirmed", "driver-unclear-default"]
        )
    }

    func test_recommendedLevels_areP0AndP1Only() {
        XCTAssertEqual(EscalationRecommendation.recommendedLevels, ["P0", "P1"])
    }

    // MARK: - 3.1 Render gate — positive cases

    func test_rendersForEveryKnownSource_atP0AndP1() {
        for level in ["P0", "P1"] {
            for source in EscalationRecommendation.knownClassificationSources {
                XCTAssertTrue(
                    EscalationRecommendation.shouldRender(level: level, source: source),
                    "\(level)/\(source) must render"
                )
            }
        }
    }

    /// `category` is absent on the ordinary classifier path — the most common
    /// verdict of all. Its absence must not suppress the card.
    func test_absentCategory_doesNotSuppress() {
        let e = EscalationRecommendation.evaluate(level: "P0", source: "classifier", category: nil, at: t0)
        guard case .recommend(let s) = e else { return XCTFail("expected .recommend, got \(e)") }
        XCTAssertNil(s.categoryLabel)
        XCTAssertTrue(s.isCritical)
    }

    // MARK: - 3.1 Render gate — negative cases (fail closed)

    /// THE LOAD-BEARING NEGATIVE CASE. Absent source = unknown server shape.
    ///
    /// Mutation: treat a nil source as "classifier" (the old iOS convention) →
    /// this test FAILS.
    func test_absentSource_doesNotRender() {
        XCTAssertFalse(EscalationRecommendation.shouldRender(level: "P0", source: nil))
        XCTAssertEqual(
            EscalationRecommendation.evaluate(level: "P0", source: nil, category: nil, at: t0),
            .unsubstantiated
        )
    }

    /// Unrecognised sources — including an LLM-ish value the design once used as
    /// an example ("nova"), which no server has ever emitted.
    ///
    /// Mutation: remove the `knownClassificationSources.contains` check → FAILS.
    func test_unrecognisedSource_doesNotRender() {
        for source in ["nova", "llm", "", "Classifier", "classifier ", "model"] {
            XCTAssertFalse(
                EscalationRecommendation.shouldRender(level: "P0", source: source),
                "source \(source.debugDescription) must fail closed"
            )
        }
    }

    /// Mutation: widen `recommendedLevels` → FAILS.
    func test_lowerLevels_doNotRender() {
        for level in ["P2", "P3", "", "p0", "P4"] {
            XCTAssertFalse(
                EscalationRecommendation.shouldRender(level: level, source: "classifier"),
                "level \(level.debugDescription) must not render"
            )
        }
        XCTAssertFalse(EscalationRecommendation.shouldRender(level: nil, source: "classifier"))
    }

    func test_recognisedLowerLevel_clears_butUnknownShapeDoesNot() {
        XCTAssertEqual(
            EscalationRecommendation.evaluate(level: "P3", source: "classifier", category: nil, at: t0),
            .clear
        )
        XCTAssertEqual(
            EscalationRecommendation.evaluate(level: "P3", source: "nova", category: nil, at: t0),
            .unsubstantiated
        )
    }

    // MARK: - 3.1 Vehicle-tab snapshot reducer

    func test_reducer() {
        let rec = EscalationRecommendation.Snapshot(level: "P0", source: "classifier", category: nil, observedAt: t0)
        XCTAssertEqual(EscalationRecommendation.reduce(nil, with: .recommend(rec)), rec)
        XCTAssertNil(EscalationRecommendation.reduce(rec, with: .clear))
        // An unrecognised shape neither stores nor clears.
        XCTAssertEqual(EscalationRecommendation.reduce(rec, with: .unsubstantiated), rec)
        XCTAssertNil(EscalationRecommendation.reduce(nil, with: .unsubstantiated))
    }

    // MARK: - 3.1 Through the real view model

    private func makeVM() -> VoiceSessionViewModel {
        VoiceSessionViewModel(
            tenantId: "test-tenant",
            vin: "MRDN0000000000046",
            jwtProvider: { nil }
        )
    }

    /// The assistant card's ONLY gate is `vm.escalationRecommendation`. Drive it
    /// with real wire events so a view model that bypasses the pure rule is
    /// caught, not just the rule itself.
    func test_viewModel_rendersOnlyForRecognisedVerdict() async {
        let vm = makeVM()
        XCTAssertNil(vm.escalationRecommendation, "no verdict yet")

        await vm.handle(event: .classification("P0", source: nil, category: nil))
        XCTAssertNil(vm.escalationRecommendation, "absent source must fail closed")

        await vm.handle(event: .classification("P0", source: "nova", category: nil))
        XCTAssertNil(vm.escalationRecommendation, "unrecognised source must fail closed")

        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        XCTAssertEqual(vm.escalationRecommendation?.level, "P0")

        await vm.handle(event: .classification("P3", source: "classifier", category: nil))
        XCTAssertNil(vm.escalationRecommendation, "a lower verdict clears the card")
    }

    func test_viewModel_dismissIsRearmedByANewVerdict() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P1", source: "driver-unclear-default", category: "brake_failure"))
        XCTAssertNotNil(vm.escalationRecommendation)
        vm.dismissEscalationRecommendation()
        XCTAssertNil(vm.escalationRecommendation)
        await vm.handle(event: .classification("P0", source: "driver-confirmed", category: "brake_failure"))
        XCTAssertEqual(vm.escalationRecommendation?.level, "P0")
        XCTAssertEqual(vm.escalationRecommendation?.categoryLabel, "Brake failure")
    }

    // MARK: - 3.1 Vehicle-tab "as of" label

    private var utcCalendar: Calendar {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "UTC")!
        return c
    }

    /// Mutation: restore the time-only label → the older-day cases FAIL.
    func test_asOfText_alwaysStatesTheDay() {
        let cal = utcCalendar
        let en = Locale(identifier: "en_US")
        let now = cal.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 15, minute: 0))!
        let sameDay = cal.date(from: DateComponents(year: 2026, month: 9, day: 24, hour: 10, minute: 42))!
        let yesterday = cal.date(from: DateComponents(year: 2026, month: 9, day: 23, hour: 10, minute: 42))!
        let older = cal.date(from: DateComponents(year: 2026, month: 9, day: 21, hour: 10, minute: 42))!

        let today = EscalationRecommendation.asOfText(sameDay, now: now, calendar: cal, locale: en)
        XCTAssertTrue(today.hasPrefix("As of today, "), today)
        XCTAssertTrue(today.contains("10:42"), today)

        let yday = EscalationRecommendation.asOfText(yesterday, now: now, calendar: cal, locale: en)
        XCTAssertTrue(yday.hasPrefix("As of yesterday, "), yday)

        let old = EscalationRecommendation.asOfText(older, now: now, calendar: cal, locale: en)
        XCTAssertTrue(old.contains("Sep 21"), old)
        XCTAssertTrue(old.contains("10:42"), old)
        XCTAssertFalse(old.contains("today") || old.contains("yesterday"), old)
    }

    // MARK: - 3.2 The tap message

    /// Mutation: add `"severity": ...` (or `"dispatchRoadside": ...`) to
    /// `requestMessage` → FAILS.
    func test_requestMessage_carriesNoSeverity() {
        for intent in [EscalationRecommendation.RequestIntent.human, .roadside] {
            let msg = EscalationRecommendation.requestMessage(intent: intent)
            XCTAssertEqual(Set(msg.keys), ["type", "intent"], "only type + intent may be sent")
            XCTAssertNil(msg["severity"])
            XCTAssertNil(msg["dispatchRoadside"])
            XCTAssertEqual(msg["type"] as? String, "escalation.request")
            XCTAssertEqual(msg["intent"] as? String, intent.rawValue)
        }
    }

    /// The server matches on these literals (`ESCALATION_REQUEST_INTENTS`).
    func test_intentWireValues_matchServer() {
        XCTAssertEqual(EscalationRecommendation.RequestIntent.human.rawValue, "human")
        XCTAssertEqual(EscalationRecommendation.RequestIntent.roadside.rawValue, "roadside")
    }

    /// The encoded bytes, not just the dictionary.
    func test_requestMessage_serialisesWithoutSeverity() throws {
        let data = try JSONSerialization.data(
            withJSONObject: EscalationRecommendation.requestMessage(intent: .roadside)
        )
        let text = String(decoding: data, as: UTF8.self)
        XCTAssertFalse(text.contains("severity"))
        XCTAssertFalse(text.contains("dispatch"))
    }

    // MARK: - 3.2 Roadside is a separate, P0-only tap

    /// Mutation: make `offersRoadside` true for P1 → FAILS.
    func test_roadsideOfferedOnP0Only() {
        let p0 = EscalationRecommendation.Snapshot(level: "P0", source: "classifier", category: nil, observedAt: t0)
        let p1 = EscalationRecommendation.Snapshot(level: "P1", source: "classifier", category: nil, observedAt: t0)
        XCTAssertTrue(p0.offersRoadside)
        XCTAssertFalse(p1.offersRoadside)
    }

    /// CVX RSA spec Task 4.1: the user's chosen ack (2026-09-24). Pinned exactly,
    /// so any rewording goes through review.
    ///
    /// Mutations: restore Phase A's Option B; drop the "(Simulated dispatch …)"
    /// marker; restore "Roadside assistance has been dispatched to your
    /// location." → each FAILS.
    func test_roadsideNotice_isTheChosenSimulatedAck() {
        XCTAssertEqual(
            EscalationRecommendation.roadsideRequestedNotice,
            "Roadside assistance has been notified. A vehicle will be dispatched "
                + "shortly. (Simulated dispatch for this demo.)"
        )
    }

    /// The simulated marker must survive to the UI (spec R4, Task 4.1 Accept 3),
    /// and the ack must stay a promise of a dispatch to come, never a claim that
    /// a vehicle is already on its way. Phase A's "not yet available" sentence
    /// is gone because it became false.
    func test_roadsideNotice_isMarkedSimulatedAndClaimsNothingInProgress() {
        let notice = EscalationRecommendation.roadsideRequestedNotice.lowercased()
        XCTAssertTrue(notice.contains("simulated"), "the simulated marker must be visible")
        XCTAssertFalse(notice.contains("not yet available"), "Option B's sentence is false now and must be gone")
        for forbidden in ["has been dispatched", "on its way", "on the way", "en route", "is coming", "arriving", "eta", "minutes"] {
            XCTAssertFalse(notice.contains(forbidden), "notice must not claim \(forbidden.debugDescription)")
        }
    }

    // MARK: - 3.2 Taps through the view model

    /// No card, no request — the tap is gated on the same rule as the render.
    ///
    /// Mutation: remove the `escalationRecommendation` guard in
    /// `requestEscalation` → handoffState flips to .failed("Not connected") → FAILS.
    func test_viewModel_tapWithoutCardIsANoop() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P0", source: nil, category: nil))
        await vm.requestEscalation(.human)
        XCTAssertEqual(vm.handoffState, .none)
        XCTAssertNil(vm.escalationRequestInFlight)
    }

    /// Roadside on a P1 card is refused client-side too.
    func test_viewModel_roadsideOnP1IsANoop() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P1", source: "classifier", category: nil))
        await vm.requestEscalation(.roadside)
        XCTAssertEqual(vm.handoffState, .none)
        XCTAssertNil(vm.lastEscalationIntent)
    }

    /// With a card but no live session, the tap reports it rather than failing
    /// silently — and this is also the positive control proving the two no-op
    /// tests above can detect a tap that got through.
    func test_viewModel_tapWithCardButNoSession_reportsNotConnected() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        await vm.requestEscalation(.human)
        guard case .failed(let message) = vm.handoffState else {
            return XCTFail("expected .failed, got \(vm.handoffState)")
        }
        XCTAssertTrue(message.contains("Not connected"))
    }

    // MARK: - 3.2 Accept 4: no auto-open from a verdict alone

    /// A P0 verdict renders a card and does NOTHING else. The chat opens only on
    /// an `escalation` event, which the server sends on a tap or when a tenant
    /// has opted in (`escalation.autoOpenHumanChatOnP0`). The control half
    /// proves the assertion can see a handoff-state change.
    func test_p0Verdict_doesNotOpenChat() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        XCTAssertNotNil(vm.escalationRecommendation)
        XCTAssertEqual(vm.handoffState, .none, "a verdict must never open a chat on its own")

        // Control: the escalation event DOES move handoff state.
        await vm.handle(event: .escalation(.init(
            status: "failed", severity: "P0", contactId: nil, participantId: nil,
            participantToken: nil, connectionExpiry: nil, rsaDispatched: false,
            rsaActionId: nil, message: "refused", chatDiagnosis: nil
        )))
        XCTAssertEqual(vm.handoffState, .failed(message: "refused"))
    }

    // MARK: - Roadside-first wording (user decision 2026-09-25)

    private func dtc(_ code: String, _ severity: String?) -> ActiveDtc {
        ActiveDtc(dtcId: nil, code: code, status: "ACTIVE", severity: severity, system: nil,
                  description: nil, timestamp: nil, firstSeenAt: nil, source: nil,
                  serviceRequired: nil)
    }

    private func snap(_ level: String = "P0", source: String = "classifier",
                      category: String? = nil) -> EscalationRecommendation.Snapshot {
        .init(level: level, source: source, category: category, observedAt: t0)
    }

    /// MRDN0000000000015 as read 2026-09-25: P0217 CRITICAL, P0299 HIGH, and four
    /// MEDIUM/LOW faults.
    private var meridianFaults: [ActiveDtc] {
        [dtc("P0562", "LOW"), dtc("P0001", "MEDIUM"), dtc("P0299", "HIGH"),
         dtc("P0217", "CRITICAL"), dtc("B1234", "MEDIUM"), dtc("P0420", "MEDIUM")]
    }

    /// Mirrors every code CVX `dtc_response_catalog.py` maps to a pull-over
    /// template, including the three stage 1 critical-event codes (spec
    /// 2026-12-08-critical-events-engine D7; red until T4.4).
    /// Mutation: add B0001_FIRE or U3000_CRASH → FAILS.
    func test_roadsideFirstCodes_mirrorServerCatalog() {
        XCTAssertEqual(EscalationRecommendation.roadsideFirstCodes,
                       ["P0217", "P0A80", "P0299", "C1201", "C1234", "C2206",
                        "EVT_TIRE_FAST_LEAK", "EVT_ENGINE_OVERHEAT_FAST", "EVT_TIRE_OVERHEAT",
                        "EVT_OIL_PRESSURE_LOST", "EVT_CHARGING_FAILED", "EVT_DRIVE_OVERHEAT",
                        "EVT_TIRE_BLOWOUT", "EVT_ENGINE_STALLED", "EVT_WHEEL_VIBRATION"])
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("B0001_FIRE"))
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("U3000_CRASH"))
    }

    /// Stage 2 (spec 2026-12-10 D9): EV battery heating fast speaks `exit_vehicle`,
    /// so the card must not recommend roadside under a spoken "get out", and
    /// crash-stopped is 911-first. Mutation: add EVT_BATTERY_HEATING_FAST → FAILS.
    func test_exitVehicleAndCrashStageTwoCodes_notRoadsideFirst() {
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("EVT_BATTERY_HEATING_FAST"))
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("EVT_CRASH_STOPPED"))
        XCTAssertFalse(
            EscalationRecommendation.leadsWithRoadside(
                snap(), activeDtcs: [dtc("EVT_BATTERY_HEATING_FAST", "CRITICAL")]),
            "EVT_BATTERY_HEATING_FAST must keep the default wording")
    }

    func test_leadsWithRoadside_forClassifierP0WithPullOverFaults() {
        XCTAssertTrue(EscalationRecommendation.leadsWithRoadside(snap(), activeDtcs: meridianFaults))
    }

    /// The spoken response for fire and crash says to call 911, so the card
    /// must not lead with roadside. Mutation: `allSatisfy` → `contains(where:)`
    /// → FAILS.
    func test_fireOrCrash_keepsDefaultWording() {
        for code in ["B0001_FIRE", "U3000_CRASH"] {
            XCTAssertFalse(
                EscalationRecommendation.leadsWithRoadside(
                    snap(), activeDtcs: meridianFaults + [dtc(code, "CRITICAL")]),
                "\(code) must keep the default wording")
        }
    }

    /// A code this build does not know keeps the default, including a row with
    /// no severity. Mutation: count only CRITICAL/HIGH as urgent → FAILS.
    func test_unknownUrgentFault_keepsDefaultWording() {
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: meridianFaults + [dtc("U0100", "CRITICAL")]))
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: meridianFaults + [dtc("B0020", nil)]))
    }

    /// No positive evidence, no roadside lead. Mutation: drop `!urgent.isEmpty`
    /// → FAILS.
    func test_noUrgentFaults_keepsDefaultWording() {
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(snap(), activeDtcs: []))
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: [dtc("P0420", "MEDIUM"), dtc("P0562", "LOW")]))
    }

    /// Only an ordinary classifier P0. A driver-confirmed verdict carries a
    /// category (it may be a fire or a crash the vehicle has not reported).
    /// Mutations: drop the source check or the category check → FAILS.
    func test_onlyAnOrdinaryClassifierP0_leadsWithRoadside() {
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(snap("P1"), activeDtcs: meridianFaults))
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(
            snap(source: "driver-confirmed"), activeDtcs: meridianFaults))
        XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(
            snap(category: "fire_smoke"), activeDtcs: meridianFaults))
    }

    func test_roadsideFirstCopy_isPinned() {
        XCTAssertEqual(EscalationRecommendation.roadsideFirstTitle, "Critical issue detected")
        XCTAssertEqual(EscalationRecommendation.roadsideFirstSubtitle,
                       "We recommend roadside assistance. You can also talk to an agent.")
    }

    // MARK: - D7 EVT_ codes on the roadside-first card (spec 2026-12-08-critical-events-engine)

    /// D7: `roadsideFirstCodes` must include every stage-1 EVT_ code mapped to a
    /// pull-over template. T4.4 adds them; until then this fails (red).
    ///
    /// Mutation (once green): remove any one code → FAILS.
    func test_roadsideFirstCodes_includesEVTCodes() {
        XCTAssertTrue(EscalationRecommendation.roadsideFirstCodes.contains("EVT_TIRE_FAST_LEAK"),
                      "EVT_TIRE_FAST_LEAK must be in roadsideFirstCodes (D7)")
        XCTAssertTrue(EscalationRecommendation.roadsideFirstCodes.contains("EVT_ENGINE_OVERHEAT_FAST"),
                      "EVT_ENGINE_OVERHEAT_FAST must be in roadsideFirstCodes (D7)")
        XCTAssertTrue(EscalationRecommendation.roadsideFirstCodes.contains("EVT_TIRE_OVERHEAT"),
                      "EVT_TIRE_OVERHEAT must be in roadsideFirstCodes (D7)")
    }

    /// D7: a P0 with only EVT_TIRE_FAST_LEAK as the urgent fault leads with roadside.
    /// Fails until T4.4 adds the code to roadsideFirstCodes (red).
    ///
    /// Mutation (once green): remove EVT_TIRE_FAST_LEAK from roadsideFirstCodes → FAILS.
    func test_evtTireFastLeak_leadsWithRoadside() {
        XCTAssertTrue(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: [dtc("EVT_TIRE_FAST_LEAK", "CRITICAL")]))
    }

    /// D7: a P0 with only EVT_ENGINE_OVERHEAT_FAST as the urgent fault leads with
    /// roadside. Fails until T4.4 (red).
    func test_evtEngineOverheatFast_leadsWithRoadside() {
        XCTAssertTrue(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: [dtc("EVT_ENGINE_OVERHEAT_FAST", "CRITICAL")]))
    }

    /// D7: a P0 with only EVT_TIRE_OVERHEAT as the urgent fault leads with roadside.
    /// Fails until T4.4 (red).
    func test_evtTireOverheat_leadsWithRoadside() {
        XCTAssertTrue(EscalationRecommendation.leadsWithRoadside(
            snap(), activeDtcs: [dtc("EVT_TIRE_OVERHEAT", "CRITICAL")]))
    }

    /// D7: no EVT_ code is rendered as a fault code on the P0 card.
    ///
    /// `EscalationRecommendationCard` is not unit-testable without a UI host.
    /// We test the pure functions it uses: `snapshot.title`, `snapshot.subtitle`,
    /// `roadsideFirstTitle`, and `roadsideFirstSubtitle`. The card's title is
    /// either `roadsideFirstTitle` (when leadsWithRoadside is true) or
    /// `snapshot.title`; both must be free of the code string and "fault code".
    ///
    /// This pins only the card's own text, which takes no code. The views that
    /// render a code as a fault (HomeFaultRows.swift:60, AlertsTabView.swift:424
    /// and :502, VehicleTabView.swift:575) read the same `activeDtcs`; T4.4 owns
    /// testing them with an EVT_ code (review g1 cycle 1 W3, decisions.md).
    func test_evtCode_p0CardText_containsNeitherCodeNorPhraseFaultCode() {
        let evtCodes = ["EVT_TIRE_FAST_LEAK", "EVT_ENGINE_OVERHEAT_FAST", "EVT_TIRE_OVERHEAT"]
        let textCandidates: [String] = [
            EscalationRecommendation.roadsideFirstTitle,
            EscalationRecommendation.roadsideFirstSubtitle,
            snap("P0").title,
            snap("P0").subtitle,
            snap("P1").title,
            snap("P1").subtitle,
        ]
        for code in evtCodes {
            for text in textCandidates {
                XCTAssertFalse(text.contains(code),
                               "card text must not contain \(code): got \"\(text)\"")
                XCTAssertFalse(text.lowercased().contains("fault code"),
                               "card text must not say 'fault code': got \"\(text)\"")
            }
        }
    }

    // MARK: - D7 renderer pure-function tests (T4.4)

    // Helper: ActiveDtc with optional description
    private func dtcWithDesc(_ code: String, _ severity: String?, desc: String? = nil) -> ActiveDtc {
        ActiveDtc(dtcId: nil, code: code, status: "ACTIVE", severity: severity, system: nil,
                  description: desc, timestamp: nil, firstSeenAt: nil, source: nil,
                  serviceRequired: nil)
    }

    // MARK: HomeFaultRows.rows (renderer 1)

    /// EVT_ entry with no description → event-specific text, never "fault" language.
    /// Mutant: comment out the EVT_ branch in HomeFaultRows.description(for:) → returns
    ///         "A fault was reported (EVT_TIRE_FAST_LEAK)" → XCTAssertEqual FAILS.
    func test_homeFaultRows_evtEntry_showsEventText() {
        let rows = HomeFaultRows.rows(from: [dtcWithDesc("EVT_TIRE_FAST_LEAK", "CRITICAL")])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "Rapid tire pressure loss",
                       "HomeFaultRows must not show fault-fallback text for EVT_ entries (D7)")
        XCTAssertFalse(rows[0].words.contains("EVT_"),
                       "HomeFaultRows words must never contain the raw EVT_ code")
        XCTAssertFalse(rows[0].words.lowercased().contains("fault"),
                       "HomeFaultRows words must not say 'fault' for EVT_ entries")
    }

    /// EVT_ entry WITH a server description → still the event text (prompt 104: the EVT_
    /// check runs before the description, so server text can't put fault language on Home).
    /// Mutant: move the EVT_ check back under `desc.isEmpty` → this test FAILS.
    func test_homeFaultRows_evtEntryWithDescription_stillShowsEventText() {
        let rows = HomeFaultRows.rows(from: [dtcWithDesc("EVT_TIRE_OVERHEAT", "CRITICAL",
                                                         desc: "Fault code EVT_TIRE_OVERHEAT reported")])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "Tire running hot")
    }

    /// Regular DTC with no description → unchanged fallback "A fault was reported (P0217)".
    func test_homeFaultRows_regularDtc_keepsFaultFallback() {
        let rows = HomeFaultRows.rows(from: [dtcWithDesc("P0217", "CRITICAL")])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "A fault was reported (P0217)")
    }

    /// All three stage-1 event codes map to their pinned event text (literals, D7).
    func test_homeFaultRows_allThreeEVTCodes_pinnedEventText() {
        let cases: [(String, String)] = [
            ("EVT_TIRE_FAST_LEAK",       "Rapid tire pressure loss"),
            ("EVT_ENGINE_OVERHEAT_FAST", "Engine overheating fast"),
            ("EVT_TIRE_OVERHEAT",        "Tire running hot"),
        ]
        for (code, expected) in cases {
            let rows = HomeFaultRows.rows(from: [dtcWithDesc(code, "CRITICAL")])
            XCTAssertEqual(rows.count, 1)
            XCTAssertEqual(rows[0].words, expected,
                           "\(code) must render as \"\(expected)\" (D7)")
        }
    }

    // MARK: AlertsTabView.dtcRowLabel (renderer 2)

    /// EVT_ entry → event-specific label, no code string, no "fault".
    /// Mutant: comment out the EVT_ branch in AlertsTabView.dtcRowLabel → returns
    ///         "EVT_TIRE_FAST_LEAK" → XCTAssertEqual FAILS.
    func test_alertsTabView_dtcRowLabel_evtEntry_showsEventText() {
        let d = dtcWithDesc("EVT_TIRE_FAST_LEAK", "CRITICAL")
        let label = AlertsTabView.dtcRowLabel(for: d)
        XCTAssertEqual(label, "Rapid tire pressure loss",
                       "AlertsTabView row label must not show code for EVT_ entries (D7)")
        XCTAssertFalse(label.contains("EVT_"),
                       "AlertsTabView label must never contain the raw EVT_ code")
    }

    /// Regular DTC → code returned unchanged.
    func test_alertsTabView_dtcRowLabel_regularDtc_returnsCode() {
        let d = dtcWithDesc("P0217", "CRITICAL")
        XCTAssertEqual(AlertsTabView.dtcRowLabel(for: d), "P0217")
    }

    // MARK: AlertsTabView.dtcPromptText (renderer 3)

    /// EVT_ entry → "event" language, no "fault", no raw code.
    /// Mutant: comment out the EVT_ branch in AlertsTabView.dtcPromptText → returns
    ///         "What does the EVT_ENGINE_OVERHEAT_FAST fault mean…" → XCTAssertFalse("fault") FAILS.
    func test_alertsTabView_dtcPromptText_evtEntry_usesEventLanguage() {
        let d = dtcWithDesc("EVT_ENGINE_OVERHEAT_FAST", "CRITICAL")
        let prompt = AlertsTabView.dtcPromptText(for: d)
        XCTAssertFalse(prompt.lowercased().contains("fault"),
                       "AlertsTabView prompt must not say 'fault' for EVT_ entries (D7)")
        XCTAssertFalse(prompt.contains("EVT_"),
                       "AlertsTabView prompt must not contain the raw EVT_ code")
        XCTAssertTrue(prompt.contains("Engine overheating fast"),
                      "AlertsTabView prompt must contain the event name")
    }

    /// Regular DTC without description → existing wording preserved verbatim.
    func test_alertsTabView_dtcPromptText_regularDtcNoDesc_keepsFaultWording() {
        let d = dtcWithDesc("P0217", "CRITICAL")
        XCTAssertEqual(AlertsTabView.dtcPromptText(for: d),
                       "What does the P0217 fault mean for my vehicle?")
    }

    /// Regular DTC with description → existing wording preserved verbatim.
    func test_alertsTabView_dtcPromptText_regularDtcWithDesc_keepsFaultWording() {
        let d = dtcWithDesc("P0217", "CRITICAL", desc: "Engine coolant temperature too high")
        XCTAssertEqual(AlertsTabView.dtcPromptText(for: d),
                       "What does the P0217 fault \u{2014} \"Engine coolant temperature too high\" \u{2014} mean for my vehicle?")
    }

    // MARK: VehicleTabView.dtcRowLabel (renderer 4)

    /// EVT_ entry → event-specific label, no code string.
    /// Mutant: comment out the EVT_ branch in VehicleTabView.dtcRowLabel → returns
    ///         "EVT_TIRE_OVERHEAT" → XCTAssertEqual FAILS.
    func test_vehicleTabView_dtcRowLabel_evtEntry_showsEventText() {
        let d = dtcWithDesc("EVT_TIRE_OVERHEAT", "CRITICAL")
        let label = VehicleTabView.dtcRowLabel(for: d)
        XCTAssertEqual(label, "Tire running hot",
                       "VehicleTabView row label must not show code for EVT_ entries (D7)")
        XCTAssertFalse(label.contains("EVT_"),
                       "VehicleTabView label must never contain the raw EVT_ code")
    }

    /// Regular DTC → code returned unchanged.
    func test_vehicleTabView_dtcRowLabel_regularDtc_returnsCode() {
        let d = dtcWithDesc("C1234", "HIGH")
        XCTAssertEqual(VehicleTabView.dtcRowLabel(for: d), "C1234")
    }

    // MARK: - Emergency-first (911) card (stage 2 D9, decision 148)

    func test_crashCodeAlone_leadsWithEmergency() {
        for code in ["U3000_CRASH", "EVT_CRASH_STOPPED", "evt_crash_stopped"] {
            XCTAssertTrue(EscalationRecommendation.leadsWithEmergency(
                snap(), activeDtcs: [dtc(code, "CRITICAL")]), code)
        }
        // Any recognised source and category (a real AVX category, review S2).
        XCTAssertTrue(EscalationRecommendation.leadsWithEmergency(
            snap(source: "driver-confirmed", category: "brake_failure"),
            activeDtcs: [dtc("EVT_CRASH_STOPPED", nil)]))
    }

    /// Review 911 W1: a driver-confirmed crash (AVX `_CRASH`, `stay_call_911`)
    /// leads with emergency with no crash code, and offers no roadside.
    /// Mutant: drop the category rule → FAILS.
    func test_driverConfirmedCrashCategory_noDtcs_leadsWithEmergency() {
        let rec = snap(source: "driver-confirmed", category: "crash")
        let emergency = EscalationRecommendation.leadsWithEmergency(rec, activeDtcs: [])
        XCTAssertTrue(emergency)
        XCTAssertEqual(
            EscalationRecommendation.cardCopy(
                rec,
                leadsWithRoadside: EscalationRecommendation.leadsWithRoadside(rec, activeDtcs: []),
                leadsWithEmergency: emergency),
            .init(title: EscalationRecommendation.emergencyFirstTitle,
                  subtitle: EscalationRecommendation.emergencyFirstSubtitle))
        XCTAssertFalse(EscalationRecommendation.cardOffersRoadside(rec, leadsWithEmergency: emergency))
    }

    // MARK: - Review 911 cycle 2 W1: sticky emergency lead

    private func p0(at offset: TimeInterval, source: String = "classifier",
                    category: String? = nil, level: String = "P0") -> EscalationRecommendation.Evaluation {
        .recommend(.init(level: level, source: source, category: category,
                         observedAt: t0.addingTimeInterval(offset)))
    }

    /// Driver-confirmed crash, then a classifier P0 with no category over a
    /// roadside-first fault: the card still leads with emergency, offers no
    /// roadside, and keeps the new event's time. Mutant: drop the carry in
    /// `reduce` → FAILS.
    func test_crashCategory_staysStickyOverCategorylessClassifierP0() {
        let crash = EscalationRecommendation.reduce(nil, with: p0(at: 0, source: "driver-confirmed", category: "crash"))
        let next = EscalationRecommendation.reduce(crash, with: p0(at: 5))
        let faults = [dtc("P0217", "CRITICAL")]
        guard let next else { return XCTFail("P0 must store a snapshot") }
        XCTAssertEqual(next.category, "crash")
        XCTAssertEqual(next.source, "classifier")
        XCTAssertEqual(next.observedAt, t0.addingTimeInterval(5))
        let emergency = EscalationRecommendation.leadsWithEmergency(next, activeDtcs: faults)
        let roadside = EscalationRecommendation.leadsWithRoadside(next, activeDtcs: faults)
        XCTAssertTrue(emergency)
        XCTAssertFalse(roadside)
        XCTAssertEqual(
            EscalationRecommendation.cardCopy(next, leadsWithRoadside: roadside, leadsWithEmergency: emergency),
            .init(title: EscalationRecommendation.emergencyFirstTitle,
                  subtitle: EscalationRecommendation.emergencyFirstSubtitle))
        XCTAssertFalse(EscalationRecommendation.cardOffersRoadside(next, leadsWithEmergency: emergency))
        // Still sticky on a third category-less P0.
        XCTAssertEqual(EscalationRecommendation.reduce(next, with: p0(at: 9))?.category, "crash")
    }

    /// `.clear` drops it; a P1 does not inherit it; a P0 naming another
    /// category replaces it; a non-emergency category is never carried.
    func test_stickyEmergency_clearP1AndNewCategory() {
        let crash = EscalationRecommendation.reduce(nil, with: p0(at: 0, source: "driver-confirmed", category: "crash"))
        XCTAssertNil(EscalationRecommendation.reduce(crash, with: .clear))
        // Unsubstantiated changes nothing, so the crash survives it.
        XCTAssertEqual(EscalationRecommendation.reduce(crash, with: .unsubstantiated), crash)

        let p1 = EscalationRecommendation.reduce(crash, with: p0(at: 5, level: "P1"))
        XCTAssertNil(p1?.category)
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(p1!, activeDtcs: []))

        let brake = EscalationRecommendation.reduce(
            crash, with: p0(at: 5, source: "driver-confirmed", category: "brake_failure"))
        XCTAssertEqual(brake?.category, "brake_failure")
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(brake!, activeDtcs: []))

        let fire = EscalationRecommendation.reduce(nil, with: p0(at: 0, source: "driver-confirmed", category: "fire_or_smoke"))
        XCTAssertNil(EscalationRecommendation.reduce(fire, with: p0(at: 5))?.category)
    }

    /// Through the real view model (the Assistant card's gate and the value
    /// the Vehicle tab is fed): crash then classifier P0 keeps the crash;
    /// a clear drops it, so a later classifier P0 does not lead with it.
    func test_viewModel_crashCategoryStaysStickyUntilClear() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P0", source: "driver-confirmed", category: "crash"))
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        XCTAssertEqual(vm.escalationRecommendation?.category, "crash")
        guard case .recommend(let s) = vm.escalationEvaluation else { return XCTFail("expected recommend") }
        XCTAssertEqual(s.category, "crash")
        await vm.handle(event: .classification("P3", source: "classifier", category: nil))
        XCTAssertNil(vm.escalationRecommendation)
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        XCTAssertNil(vm.escalationRecommendation?.category)
    }

    /// Review 911 cycle 3 W1: only a stored P0 carries. A stored P1 crash (the
    /// driver-unclear default) followed by a category-less classifier P0 must
    /// not pick up the crash: AVX did not speak `stay_call_911` for that turn.
    /// Mutant: drop `current.isCritical` in `reduce` → FAILS.
    func test_storedP1Crash_isNotCarriedOntoCategorylessP0() {
        let p1Crash = EscalationRecommendation.reduce(
            nil, with: p0(at: 0, source: "driver-unclear-default", category: "crash", level: "P1"))
        XCTAssertEqual(p1Crash?.category, "crash", "precondition: the P1 crash frame is stored")
        let next = EscalationRecommendation.reduce(p1Crash, with: p0(at: 5))
        guard let next else { return XCTFail("P0 must store a snapshot") }
        XCTAssertNil(next.category)
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(next, activeDtcs: []))
    }

    /// Review 911 cycle 3 W1: a demo reset drops the carry, so the next
    /// session's first classifier P0 does not lead with the old crash.
    /// Mutant: drop `foldedEscalation = nil` in `resetDemoState()` → FAILS.
    /// The `connect()` reset is not driven here: past the JWT guard it opens a
    /// real AgentCore socket, so the harness cannot reach it without a network.
    func test_viewModel_resetDemoState_dropsCrashCarry() async {
        let vm = makeVM()
        await vm.handle(event: .classification("P0", source: "driver-confirmed", category: "crash"))
        XCTAssertEqual(vm.escalationRecommendation?.category, "crash", "precondition")
        vm.resetDemoState()
        XCTAssertNil(vm.foldedEscalation)
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        XCTAssertNil(vm.escalationRecommendation?.category)
        guard case .recommend(let s) = vm.escalationEvaluation else { return XCTFail("expected recommend") }
        XCTAssertNil(s.category)
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(s, activeDtcs: []))
    }

    /// Only `stay_call_911` categories. Fire (`exit_vehicle`) keeps its card,
    /// and a P1 crash (driver-unclear-default) is not P0.
    func test_otherCategoriesAndP1Crash_doNotLeadWithEmergency() {
        XCTAssertEqual(EscalationRecommendation.emergencyFirstCategories, ["crash"])
        for category in ["fire_or_smoke", "brake_failure", "steering_failure", "visibility_loss"] {
            XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(
                snap(source: "driver-confirmed", category: category), activeDtcs: []), category)
        }
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(
            snap("P1", source: "driver-unclear-default", category: "crash"), activeDtcs: []))
    }

    /// Review 911 W3: roadside is offered on P0 only. Mutant: drop
    /// `snapshot.offersRoadside` → FAILS.
    func test_cardOffersRoadside_p0Only() {
        XCTAssertFalse(EscalationRecommendation.cardOffersRoadside(snap("P1"), leadsWithEmergency: false))
        XCTAssertTrue(EscalationRecommendation.cardOffersRoadside(snap("P0"), leadsWithEmergency: false))
    }

    /// Review 911 W2: each new P0 event forces one vehicle-context reload; the
    /// same event, P1, clear and unsubstantiated do not. Mutant: always return
    /// nil (no reload) → FAILS.
    func test_contextReloadKey_oncePerP0Event() {
        let p0 = EscalationRecommendation.Evaluation.recommend(snap())
        XCTAssertEqual(EscalationRecommendation.contextReloadKey(for: p0, lastReloadedFor: nil), t0)
        XCTAssertNil(EscalationRecommendation.contextReloadKey(for: p0, lastReloadedFor: t0))
        let later = t0.addingTimeInterval(5)
        let nextP0 = EscalationRecommendation.Evaluation.recommend(
            .init(level: "P0", source: "classifier", category: nil, observedAt: later))
        XCTAssertEqual(EscalationRecommendation.contextReloadKey(for: nextP0, lastReloadedFor: t0), later)
        XCTAssertNil(EscalationRecommendation.contextReloadKey(for: .recommend(snap("P1")), lastReloadedFor: nil))
        XCTAssertNil(EscalationRecommendation.contextReloadKey(for: .clear, lastReloadedFor: nil))
        XCTAssertNil(EscalationRecommendation.contextReloadKey(for: .unsubstantiated, lastReloadedFor: nil))
    }

    /// Mutant (i): `contains` → `allSatisfy` → FAILS. Mutant (ii): cardCopy
    /// checks roadside before emergency → FAILS.
    func test_crashPlusRoadsideCodes_emergencyNotRoadside() {
        let faults = meridianFaults + [dtc("EVT_CRASH_STOPPED", "CRITICAL"), dtc("EVT_TIRE_BLOWOUT", "HIGH")]
        let emergency = EscalationRecommendation.leadsWithEmergency(snap(), activeDtcs: faults)
        XCTAssertTrue(emergency)
        let copy = EscalationRecommendation.cardCopy(
            snap(), leadsWithRoadside: true, leadsWithEmergency: emergency)
        XCTAssertEqual(copy, .init(title: "Collision detected",
                                   subtitle: "Are you okay? Stay in the vehicle if it's safe and call 911 right now."))
        XCTAssertFalse(EscalationRecommendation.cardOffersRoadside(snap(), leadsWithEmergency: emergency))
    }

    func test_p1_doesNotLeadWithEmergency() {
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(
            snap("P1"), activeDtcs: [dtc("EVT_CRASH_STOPPED", "CRITICAL")]))
    }

    func test_crashCodeAtMediumOrLow_doesNotLeadWithEmergency() {
        for sev in ["MEDIUM", "LOW", "medium"] {
            XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(
                snap(), activeDtcs: [dtc("U3000_CRASH", sev)]), sev)
        }
    }

    func test_unknownCode_doesNotLeadWithEmergency() {
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(
            snap(), activeDtcs: [dtc("U0100", "CRITICAL"), dtc("B0001_FIRE", "CRITICAL")]))
        XCTAssertFalse(EscalationRecommendation.leadsWithEmergency(snap(), activeDtcs: []))
    }

    func test_emergencyFirstCopy_isPinned() {
        XCTAssertEqual(EscalationRecommendation.emergencyFirstCodes, ["U3000_CRASH", "EVT_CRASH_STOPPED"])
        XCTAssertEqual(EscalationRecommendation.emergencyFirstTitle, "Collision detected")
        XCTAssertEqual(EscalationRecommendation.emergencyFirstSubtitle,
                       "Are you okay? Stay in the vehicle if it's safe and call 911 right now.")
    }

    /// AVX `p0_first_sentences.json` `stay_call_911`, verbatim. Exactly two
    /// transforms: capitalise the first letter, "nine-one-one" → "911".
    func test_emergencyFirstSubtitle_derivesFromSpokenSentence() {
        let spoken = "are you okay? Stay in the vehicle if it's safe and call nine-one-one right now."
        let written = (spoken.prefix(1).uppercased() + spoken.dropFirst())
            .replacingOccurrences(of: "nine-one-one", with: "911")
        XCTAssertEqual(EscalationRecommendation.emergencyFirstSubtitle, written)
    }

    func test_emergencyAndRoadsideCodes_disjoint() {
        XCTAssertTrue(EscalationRecommendation.emergencyFirstCodes
            .intersection(EscalationRecommendation.roadsideFirstCodes).isEmpty)
    }

    /// Without the emergency lead the card copy and roadside offer are unchanged.
    func test_cardCopy_defaultsUnchanged() {
        XCTAssertEqual(EscalationRecommendation.cardCopy(snap(), leadsWithRoadside: true, leadsWithEmergency: false),
                       .init(title: "Critical issue detected",
                             subtitle: "We recommend roadside assistance. You can also talk to an agent."))
        XCTAssertEqual(EscalationRecommendation.cardCopy(snap(), leadsWithRoadside: false, leadsWithEmergency: false),
                       .init(title: snap().title, subtitle: snap().subtitle))
        XCTAssertTrue(EscalationRecommendation.cardOffersRoadside(snap(), leadsWithEmergency: false))
    }
}

/// Geofencing (spec `2026-12-12-geofencing` D8/D12, task T2.5): `EVT_VEHICLE_MOVED` (owner) and
/// `EVT_GEOFENCE_SPEEDING` (driver) use stage 2's notice card ("Attention" badge) with the
/// texts the user signed 2026-12-12, and neither joins `roadsideFirstCodes`. Texts are literals
/// here, `{fence_name}` / `{limit}` already filled by the server ("North depot", "30 mph").
///
/// Mutants: add either code to `roadsideFirstCodes` → the roadside tests FAIL; send the notice
/// as severity `p0` → the badge tests FAIL. This file's test target has no synchronized folder
/// group, so these tests live here rather than in a new file.
@MainActor
final class GeofenceNoticeCardTests: XCTestCase {

    private static let movedTitle = "Your car is moving"
    private static let movedBody =
        "Your car is moving while it's switched off. If you didn't expect this, check where it is in the app."
    private static let speedingTitle = "Slow down in North depot"
    private static let speedingBody = "You're above the 30 mph limit set for North depot."

    /// A notice Finding as AVX's consumer writes it (stage 2 D9 shape).
    private static func noticeFinding(headline: String, detail: String) throws -> AvxFinding {
        let base = AvxFinding(
            findingId: "FIND-00000000-0000-0000-0000-0000000000a1",
            findingKey: "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
            agentId: .agent2VehicleHealth,
            agentVersion: "1.0.0",
            scope: AvxScope(vin: "TESTVINGF0000001", ownerId: nil, fleetId: nil,
                            dealershipId: nil, districtId: nil),
            severity: .routine,
            computedAt: "2026-12-12T00:00:00Z",
            expiresAt: "2026-12-12T00:30:00Z",
            confidence: .medium,
            findingKind: .healthTires,
            headline: "placeholder",
            detail: "placeholder",
            evidence: [],
            inputsHash: "0000000000000000000000000000000000000000000000000000000000000000",
            tokensUsed: 0,
            costUsd: 0.0,
            disclosureTxt: nil,
            auditTrail: []
        )
        var obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(base)) as? [String: Any] ?? [:]
        obj["finding_kind"] = "critical_event_notice"
        obj["severity"] = "attention"
        obj["headline"] = headline
        obj["detail"] = detail
        return try JSONDecoder().decode(AvxFinding.self, from: JSONSerialization.data(withJSONObject: obj))
    }

    private func assertNoticeCard(_ finding: AvxFinding, title: String, body: String,
                                  file: StaticString = #filePath, line: UInt = #line) {
        guard case .finding = AVXCardsTab.rendering(for: finding, now: Date(timeIntervalSince1970: 0)) else {
            return XCTFail("must render as the notice card (AVXFindingCard)", file: file, line: line)
        }
        let card = AVXFindingCard(finding: finding, theme: TenantTheme.fallback)
        XCTAssertEqual(finding.findingKind, .criticalEventNotice, file: file, line: line)
        XCTAssertEqual(card.severityBadgeLabel, "Attention", file: file, line: line)
        XCTAssertFalse(finding.severity.requiresVerbatimRendering, "not P0-styled", file: file, line: line)
        XCTAssertEqual(finding.headline, title, file: file, line: line)
        XCTAssertEqual(String(card.linkSafeAttributedDetail.characters), body, file: file, line: line)
    }

    func test_vehicleMoved_isNoticeCard_withSignedTexts() throws {
        let f = try Self.noticeFinding(headline: Self.movedTitle, detail: Self.movedBody)
        assertNoticeCard(f, title: "Your car is moving",
                         body: "Your car is moving while it's switched off. If you didn't expect this, check where it is in the app.")
    }

    func test_geofenceSpeeding_isNoticeCard_withSignedTexts_fenceNameFilled() throws {
        let f = try Self.noticeFinding(headline: Self.speedingTitle, detail: Self.speedingBody)
        assertNoticeCard(f, title: "Slow down in North depot",
                         body: "You're above the 30 mph limit set for North depot.")
        XCTAssertFalse(f.headline.contains("{fence_name}"))
        XCTAssertFalse(f.detail.contains("{limit}"))
    }

    func test_neitherCode_isRoadsideFirst() {
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("EVT_VEHICLE_MOVED"))
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("EVT_GEOFENCE_SPEEDING"))
    }

    func test_neitherCode_leadsWithRoadside() {
        guard case .recommend(let s) = EscalationRecommendation.evaluate(
            level: "P0", source: "classifier", category: nil, at: Date(timeIntervalSince1970: 1_000_000)
        ) else { return XCTFail("classifier P0 must recommend") }
        for code in ["EVT_VEHICLE_MOVED", "EVT_GEOFENCE_SPEEDING"] {
            let dtc = ActiveDtc(dtcId: nil, code: code, status: "ACTIVE", severity: "HIGH", system: nil,
                                description: nil, timestamp: nil, firstSeenAt: nil, source: nil,
                                serviceRequired: nil)
            XCTAssertFalse(EscalationRecommendation.leadsWithRoadside(s, activeDtcs: [dtc]), code)
        }
    }
}

/// Geofencing decisions.md call 41 (task T4.3): the notice card's kind badge says "Roadside"
/// only for roadside events; `vehicle_moved`, geofence speeding, and a notice with no episode
/// evidence say "Attention". The episode is read from the `cms.critical_events.episode`
/// evidence AVX writes (`source_ref` = episode key). Literals here.
///
/// Mutants: return "Roadside" for every notice → the vehicle_moved/speeding/no-evidence tests
/// FAIL; return "Attention" for every notice → the roadside test FAILS.
@MainActor
final class NoticeCardKindBadgeTests: XCTestCase {

    private static func notice(episodeKey: String?) throws -> AvxFinding {
        let base = AvxFinding(
            findingId: "FIND-00000000-0000-0000-0000-0000000000b1",
            findingKey: "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
            agentId: .agent2VehicleHealth, agentVersion: "1.0.0",
            scope: AvxScope(vin: "TESTVINGF0000001", ownerId: nil, fleetId: nil,
                            dealershipId: nil, districtId: nil),
            severity: .routine, computedAt: "2026-12-12T00:00:00Z", expiresAt: "2026-12-12T00:30:00Z",
            confidence: .medium, findingKind: .healthTires, headline: "h", detail: "d",
            evidence: [], inputsHash: String(repeating: "0", count: 64),
            tokensUsed: 0, costUsd: 0.0, disclosureTxt: nil, auditTrail: []
        )
        var obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(base)) as? [String: Any] ?? [:]
        obj["finding_kind"] = "critical_event_notice"
        obj["severity"] = "attention"
        if let key = episodeKey {
            obj["evidence"] = [[
                "kind": "cms.critical_events.episode", "source": "cms.critical_events.episode",
                "source_ref": key, "value": key, "computed_at": "2026-12-12T00:00:00Z",
                "provenance": "live",
            ]]
        }
        return try JSONDecoder().decode(AvxFinding.self, from: JSONSerialization.data(withJSONObject: obj))
    }

    private func label(_ f: AvxFinding) -> String {
        AVXFindingCard(finding: f, theme: TenantTheme.fallback).kindBadgeLabel
    }

    func test_vehicleMoved_saysAttention() throws {
        let f = try Self.notice(episodeKey: "EP#critical_event.vehicle_moved#1700000000000")
        XCTAssertEqual(label(f), "Attention")
    }

    func test_geofenceSpeeding_saysAttention() throws {
        let f = try Self.notice(episodeKey: "EP#critical_event.geofence_speed@gf-n01#1700000000000")
        XCTAssertEqual(label(f), "Attention")
    }

    func test_noticeWithoutEpisodeEvidence_saysAttention() throws {
        XCTAssertEqual(label(try Self.notice(episodeKey: nil)), "Attention")
    }

    func test_roadsideNotices_sayRoadside() throws {
        for id in ["critical_event.running_dry_fuel", "critical_event.running_dry_soc",
                   "critical_event.stranded", "critical_event.dead_12v_parked"] {
            let f = try Self.notice(episodeKey: "EP#\(id)#1700000000000")
            XCTAssertEqual(label(f), "Roadside", id)
        }
    }

    func test_nonNoticeKind_keepsItsKindLabel() throws {
        var f = try Self.notice(episodeKey: nil)
        var obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(f)) as? [String: Any] ?? [:]
        obj["finding_kind"] = "health.tires"
        f = try JSONDecoder().decode(AvxFinding.self, from: JSONSerialization.data(withJSONObject: obj))
        XCTAssertEqual(label(f), "Tires")
    }
}
