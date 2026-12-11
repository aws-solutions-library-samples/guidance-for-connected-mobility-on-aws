import XCTest
@testable import MeridianMotorsCompanion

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
                        "EVT_TIRE_FAST_LEAK", "EVT_ENGINE_OVERHEAT_FAST", "EVT_TIRE_OVERHEAT"])
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("B0001_FIRE"))
        XCTAssertFalse(EscalationRecommendation.roadsideFirstCodes.contains("U3000_CRASH"))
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
}
