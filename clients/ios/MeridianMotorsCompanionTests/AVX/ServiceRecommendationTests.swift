// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, Group 8).
// Tests for ServiceRecommendation.from/_newest and VSAClient.bookRecommendation.
@testable import MeridianMotorsCompanion
import XCTest

// MARK: - Fixture helpers

private struct FindingWrapper: Decodable {
    let finding: AvxFinding
}

private var ownerServiceDir: URL {
    URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()          // AVX/
        .deletingLastPathComponent()          // MeridianMotorsCompanionTests/
        .appendingPathComponent("Fixtures/avx/owner_service")
}

private func loadRawFindingDict() throws -> [String: Any] {
    let url = ownerServiceDir.appendingPathComponent("service_recommendation_finding.json")
    let data = try Data(contentsOf: url)
    let top = try JSONSerialization.jsonObject(with: data) as! [String: Any]
    return top["finding"] as! [String: Any]
}

private func decodeFinding(fromRaw raw: [String: Any]) throws -> AvxFinding {
    let data = try JSONSerialization.data(withJSONObject: ["finding": raw])
    return try JSONDecoder().decode(FindingWrapper.self, from: data).finding
}

/// Loads the canonical fixture finding.
private func loadFixtureFinding() throws -> AvxFinding {
    try decodeFinding(fromRaw: loadRawFindingDict())
}

/// Convenience: parse an ISO 8601 date (always UTC, always valid in tests).
private func isoDate(_ s: String) -> Date {
    ISO8601DateFormatter().date(from: s)!
}

// MARK: - VSAClient stub helpers (mirror the StubURLProtocol pattern from VSAClientTests.swift)

private func makeStubSession_SR() -> URLSession {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [StubURLProtocol.self]
    return URLSession(configuration: config)
}

private func makeClient_SR(token: String? = "test-jwt") -> VSAClient {
    VSAClient(idTokenProvider: { token }, session: makeStubSession_SR())
}

// MARK: - ServiceRecommendationTests

/// Single XCTestCase class so -only-testing:…/ServiceRecommendationTests
/// picks up every test method.
final class ServiceRecommendationTests: XCTestCase {

    override func setUp() {
        super.setUp()
        // Reset stub state before every test.
        StubURLProtocol.lastRequest      = nil
        StubURLProtocol.lastRequestBody  = nil
        StubURLProtocol.stubbedStatusCode = 200
        StubURLProtocol.stubbedResponseData = nil
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: Fields match fixture exactly
    // ──────────────────────────────────────────────────────────────────────────

    func test_from_fieldsMatchFixtureExactly() throws {
        let f   = try loadFixtureFinding()
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "must be non-nil for a valid fixture before expiry")

        XCTAssertEqual(rec.id,       "FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3")
        XCTAssertEqual(rec.findingId,"FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3")
        XCTAssertEqual(rec.headline,  "ABS warning: left front wheel-speed sensor")
        XCTAssertEqual(rec.detail,
            "Your car reported a fault: the left front wheel-speed sensor likely needs replacing. " +
            "Meridian of Portland has the part in stock and can see you Friday Nov 13 at 8:00 AM. " +
            "The closer Meridian of Beaverton doesn't have it in stock.")
        XCTAssertEqual(rec.dealerSentence,
            "Meridian of Portland has the part in stock and can see you Friday Nov 13 at 8:00 AM. " +
            "The closer Meridian of Beaverton doesn't have it in stock.")
        XCTAssertEqual(rec.narration,
            "Your car rates this as not urgent. It's safe to keep driving, and it should be " +
            "looked at soon. Your regular brakes still work, but anti-lock braking may not, so leave " +
            "extra room to stop. This repair is likely covered by your Meridian warranty. Your dealer " +
            "will confirm it at the visit.")
        XCTAssertEqual(rec.dealerName,  "Meridian of Portland")
        XCTAssertEqual(rec.slotLabel,   "Friday Nov 13 at 8:00 AM")
        XCTAssertEqual(rec.repairWords, "left front wheel-speed sensor replacement")
        XCTAssertEqual(rec.computedAt,  "2026-11-12T21:50:00Z")
        XCTAssertEqual(rec.expiresAt,   "2026-11-12T22:00:00Z")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: coverageSentence — approved sentence present in narration
    // ──────────────────────────────────────────────────────────────────────────

    func test_from_coverageSentenceIsApproved() throws {
        let f   = try loadFixtureFinding()
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now))
        XCTAssertEqual(
            rec.coverageSentence,
            "This repair is likely covered by your Meridian warranty. Your dealer will confirm it at the visit.",
            "coverageSentence must be the § D approved sentence contained verbatim in narration"
        )
    }

    /// coverageSentence is nil when narration contains none of the four § D sentences.
    func test_from_coverageSentenceNilWhenAbsent() throws {
        var raw = try loadRawFindingDict()
        // Replace narration with text that has no coverage sentence.
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) else {
            XCTFail("sentences evidence not found in fixture"); return
        }
        var e   = evidence[idx]
        var val = e["value"] as! [String: Any]
        val["narration"] = "Your car rates this as not urgent. It's safe to keep driving."
        e["value"] = val
        evidence[idx] = e
        raw["evidence"] = evidence
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now))
        XCTAssertNil(rec.coverageSentence,
                     "coverageSentence must be nil when narration contains no § D sentence")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: nil unless finding_kind concierge.service AND agent agent-4-lite-concierge
    // ──────────────────────────────────────────────────────────────────────────

    func test_from_nilForWrongFindingKind() throws {
        var raw = try loadRawFindingDict()
        raw["finding_kind"] = "health.brakes"
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(f, now: now),
                     "must be nil when finding_kind is not concierge.service")
    }

    /// MUTANT 2 GUARD: drop the `agentId == .agent4LiteConcierge` check → this test fails.
    func test_from_nilForWrongAgent() throws {
        var raw = try loadRawFindingDict()
        raw["agent_id"] = "agent-2-vehicle-health"
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(f, now: now),
                     "must be nil when agent_id is not agent-4-lite-concierge — " +
                     "MUTANT 2: drop agent check → this assertion catches it")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: nil when expires_at ≤ now
    // ──────────────────────────────────────────────────────────────────────────

    /// MUTANT 1 GUARD: drop the expiry check → this test fails.
    func test_from_nilWhenExpiresAtExactlyNow() throws {
        let f   = try loadFixtureFinding()
        // Fixture expires_at == "2026-11-12T22:00:00Z"
        let now = isoDate("2026-11-12T22:00:00Z")
        XCTAssertNil(ServiceRecommendation.from(f, now: now),
                     "must be nil when now == expires_at (expires_at ≤ now) — " +
                     "MUTANT 1: drop expiry check → this assertion catches it")
    }

    func test_from_validFiveMinutesBeforeExpiry() throws {
        let f   = try loadFixtureFinding()
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNotNil(ServiceRecommendation.from(f, now: now),
                        "must be non-nil when now < expires_at")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: nil when evidence or required strings missing / empty
    // ──────────────────────────────────────────────────────────────────────────

    func test_from_nilWhenSentencesEvidenceMissing() throws {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        evidence.removeAll { $0["kind"] as? String == "owner_service.sentences" }
        raw["evidence"] = evidence
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(f, now: now),
                     "must be nil when owner_service.sentences evidence is missing")
    }

    func test_from_nilWhenRecommendationEvidenceMissing() throws {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        evidence.removeAll { $0["kind"] as? String == "owner_service.recommendation" }
        raw["evidence"] = evidence
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(f, now: now),
                     "must be nil when owner_service.recommendation evidence is missing")
    }

    private func findingWithEmptySentencesField(_ field: String) throws -> AvxFinding {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) else {
            XCTFail("sentences evidence not found"); return try loadFixtureFinding()
        }
        var e   = evidence[idx]
        var val = e["value"] as! [String: Any]
        val[field] = ""
        e["value"] = val
        evidence[idx] = e
        raw["evidence"] = evidence
        return try decodeFinding(fromRaw: raw)
    }

    private func findingWithEmptyRecommendationField(_ field: String) throws -> AvxFinding {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.recommendation" }) else {
            XCTFail("recommendation evidence not found"); return try loadFixtureFinding()
        }
        var e   = evidence[idx]
        var val = e["value"] as! [String: Any]
        val[field] = ""
        e["value"] = val
        evidence[idx] = e
        raw["evidence"] = evidence
        return try decodeFinding(fromRaw: raw)
    }

    func test_from_nilWhenHeadlineEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptySentencesField("headline"), now: now),
                     "must be nil when sentences.headline is empty")
    }

    func test_from_nilWhenNarrationEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptySentencesField("narration"), now: now),
                     "must be nil when sentences.narration is empty")
    }

    func test_from_nilWhenDealerSentenceEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptySentencesField("dealer_sentence"), now: now),
                     "must be nil when sentences.dealer_sentence is empty")
    }

    func test_from_nilWhenDetailEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptySentencesField("detail"), now: now),
                     "must be nil when sentences.detail is empty")
    }

    func test_from_nilWhenDealerNameEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptyRecommendationField("dealer_name"), now: now),
                     "must be nil when recommendation.dealer_name is empty")
    }

    func test_from_nilWhenSlotLabelEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptyRecommendationField("slot_label"), now: now),
                     "must be nil when recommendation.slot_label is empty")
    }

    func test_from_nilWhenRepairWordsEmpty() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.from(try findingWithEmptyRecommendationField("repair_words"), now: now),
                     "must be nil when recommendation.repair_words is empty")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: newest — returns finding with latest computed_at
    // ──────────────────────────────────────────────────────────────────────────

    func test_newest_emptyArrayReturnsNil() {
        let now = isoDate("2026-11-12T21:55:00Z")
        XCTAssertNil(ServiceRecommendation.newest(in: [], now: now))
    }

    func test_newest_returnsLatestComputedAt() throws {
        let now = isoDate("2026-11-12T21:55:00Z")

        // Fixture: computed_at = "2026-11-12T21:50:00Z", id = FIND-360c5333-...
        let f1 = try loadFixtureFinding()

        // Earlier finding: computed_at = "2026-11-12T21:49:00Z", different id
        var raw2 = try loadRawFindingDict()
        raw2["computed_at"] = "2026-11-12T21:49:00Z"
        raw2["finding_id"]  = "FIND-earlier-aaaa-bbbb-cccc-dddddddddddd"
        let f2 = try decodeFinding(fromRaw: raw2)

        let rec = try XCTUnwrap(ServiceRecommendation.newest(in: [f2, f1], now: now),
                                "must return non-nil when at least one valid finding exists")
        XCTAssertEqual(rec.computedAt, "2026-11-12T21:50:00Z",
                       "newest must return the finding with the LATEST computed_at")
        XCTAssertEqual(rec.findingId,  "FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: matching(findingId:in:now:)
    // ──────────────────────────────────────────────────────────────────────────

    /// Two live `concierge.service` Findings with different ids: returns the
    /// requested one in both array orderings.
    ///
    /// M3 guard: `matching` ignores the id and returns the first live element.
    /// With the second ordering [f2, f1], M3 returns f2 instead of f1 → fails.
    func test_matching_returnsRequestedFindingBothOrders() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        let f1 = try loadFixtureFinding()  // id = FIND-360c5333-...

        // Build a second live finding with a different id
        var raw2 = try loadRawFindingDict()
        raw2["finding_id"] = "FIND-aaaabbbb-cccc-dddd-eeee-ffffffffffff"
        let f2 = try decodeFinding(fromRaw: raw2)

        // Order [f1, f2]: f1 at index 0
        let rec_a = try XCTUnwrap(
            ServiceRecommendation.matching(findingId: f1.findingId, in: [f1, f2], now: now),
            "matching must return non-nil for a live requested id")
        XCTAssertEqual(rec_a.findingId, f1.findingId,
                       "matching must return the requested finding [f1, f2]")

        // Order [f2, f1]: f1 at index 1 — M3 guard
        let rec_b = try XCTUnwrap(
            ServiceRecommendation.matching(findingId: f1.findingId, in: [f2, f1], now: now),
            "matching must return non-nil when requested finding is not first")
        XCTAssertEqual(rec_b.findingId, f1.findingId,
                       "matching must return the requested finding when it is not first — " +
                       "M3 guard: ignoring id returns first element (f2.id) → this fails")
    }

    /// The requested id is expired; another live finding exists: must return nil.
    ///
    /// M4 guard: `matching` skips the expiry check → returns non-nil → fails.
    func test_matching_nilForExpiredRequestedId() throws {
        let now = isoDate("2026-11-12T21:55:00Z")

        // f1: expired (the id we request)
        var raw1 = try loadRawFindingDict()
        raw1["expires_at"] = "2026-11-12T21:00:00Z"  // before now
        let f1 = try decodeFinding(fromRaw: raw1)

        // f2: live, different id
        var raw2 = try loadRawFindingDict()
        raw2["finding_id"] = "FIND-live-aaaa-bbbb-cccc-dddddddddddd"
        let f2 = try decodeFinding(fromRaw: raw2)

        XCTAssertNil(
            ServiceRecommendation.matching(findingId: f1.findingId, in: [f1, f2], now: now),
            "expired requested id must return nil, even when another live finding exists — " +
            "M4 guard: skipping expiry returns non-nil → this fails")
    }

    /// An id that matches no finding in the array: must return nil.
    func test_matching_nilForUnknownId() throws {
        let now = isoDate("2026-11-12T21:55:00Z")
        let f = try loadFixtureFinding()
        XCTAssertNil(
            ServiceRecommendation.matching(findingId: "FIND-unknown-not-in-array", in: [f], now: now),
            "unknown findingId must return nil")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: notNow(actionStatus:surface:) — every status × surface
    // ──────────────────────────────────────────────────────────────────────────

    // Home surface — always hides

    func test_notNow_home_nil_hidesAndDoesNotDismiss() {
        let r = ServiceRecommendation.notNow(actionStatus: nil, surface: .home)
        XCTAssertTrue(r.hide,    "home nil: must hide the card")
        XCTAssertFalse(r.dismiss,"home nil: no action exists, must not dismiss")
    }

    /// M3 guard: home doesn't hide on pending_execution → THIS TEST FAILS.
    func test_notNow_home_pendingExecution_hidesAndDismisses() {
        let r = ServiceRecommendation.notNow(actionStatus: "pending_execution", surface: .home)
        XCTAssertTrue(r.hide,    "home pending_execution: must hide — M3: not hiding → fails")
        XCTAssertTrue(r.dismiss, "home pending_execution: must dismiss")
    }

    func test_notNow_home_dismissed_hidesAndDismisses() {
        let r = ServiceRecommendation.notNow(actionStatus: "dismissed", surface: .home)
        XCTAssertTrue(r.hide,    "home dismissed: must hide")
        XCTAssertTrue(r.dismiss, "home dismissed: re-dismiss is fine (idempotent)")
    }

    func test_notNow_home_executed_hidesAndDoesNotDismiss() {
        let r = ServiceRecommendation.notNow(actionStatus: "executed", surface: .home)
        XCTAssertTrue(r.hide,    "home executed: must hide")
        XCTAssertFalse(r.dismiss,"home executed: must not dismiss — history already written")
    }

    func test_notNow_home_inProgress_hidesAndDoesNotDismiss() {
        let r = ServiceRecommendation.notNow(actionStatus: "in_progress", surface: .home)
        XCTAssertTrue(r.hide,    "home in_progress: must hide")
        XCTAssertFalse(r.dismiss,"home in_progress: must not dismiss")
    }

    func test_notNow_home_completed_hidesAndDoesNotDismiss() {
        let r = ServiceRecommendation.notNow(actionStatus: "completed", surface: .home)
        XCTAssertTrue(r.hide,    "home completed: must hide")
        XCTAssertFalse(r.dismiss,"home completed: must not dismiss")
    }

    // Alerts surface — card stays unless action finished

    func test_notNow_alerts_nil_neitherHidesNorDismisses() {
        let r = ServiceRecommendation.notNow(actionStatus: nil, surface: .alerts)
        XCTAssertFalse(r.hide,    "alerts nil: no action, card stays")
        XCTAssertFalse(r.dismiss, "alerts nil: nothing to dismiss")
    }

    func test_notNow_alerts_pendingExecution_dismissesWithoutHiding() {
        let r = ServiceRecommendation.notNow(actionStatus: "pending_execution", surface: .alerts)
        XCTAssertFalse(r.hide,    "alerts pending_execution: card stays (booking available)")
        XCTAssertTrue(r.dismiss,  "alerts pending_execution: must dismiss the action")
    }

    func test_notNow_alerts_dismissed_dismissesWithoutHiding() {
        let r = ServiceRecommendation.notNow(actionStatus: "dismissed", surface: .alerts)
        XCTAssertFalse(r.hide,    "alerts dismissed: card stays")
        XCTAssertTrue(r.dismiss,  "alerts dismissed: re-dismiss")
    }

    /// M2 guard: alerts dismisses on executed → THIS TEST FAILS (expects dismiss=false).
    func test_notNow_alerts_executed_hidesWithoutDismissing() {
        let r = ServiceRecommendation.notNow(actionStatus: "executed", surface: .alerts)
        XCTAssertTrue(r.hide,     "alerts executed: hide the card locally")
        XCTAssertFalse(r.dismiss, "alerts executed: must not dismiss — M2: dismiss=true → fails")
    }

    func test_notNow_alerts_inProgress_hidesWithoutDismissing() {
        let r = ServiceRecommendation.notNow(actionStatus: "in_progress", surface: .alerts)
        XCTAssertTrue(r.hide,     "alerts in_progress: hide")
        XCTAssertFalse(r.dismiss, "alerts in_progress: must not dismiss")
    }

    func test_notNow_alerts_completed_hidesWithoutDismissing() {
        let r = ServiceRecommendation.notNow(actionStatus: "completed", surface: .alerts)
        XCTAssertTrue(r.hide,     "alerts completed: hide")
        XCTAssertFalse(r.dismiss, "alerts completed: must not dismiss")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: shouldDismissOnNotNow (now via notNow(.home).dismiss)
    // ──────────────────────────────────────────────────────────────────────────

    /// M3 guard: `shouldDismissOnNotNow` always returns true → this and the two
    /// tests below (in_progress, completed) all fail.
    /// M4 guard: returns true for `executed` → only this test fails.
    func test_shouldDismiss_executed_returnsFalse() {
        XCTAssertFalse(
            ServiceRecommendation.notNow(actionStatus: "executed", surface: .home).dismiss,
            "executed action must not trigger a dismiss call — " +
            "M3: always true → fails; M4: true for executed → fails"
        )
    }

    func test_shouldDismiss_inProgress_returnsFalse() {
        XCTAssertFalse(
            ServiceRecommendation.notNow(actionStatus: "in_progress", surface: .home).dismiss,
            "in_progress action must not trigger a dismiss call"
        )
    }

    func test_shouldDismiss_completed_returnsFalse() {
        XCTAssertFalse(
            ServiceRecommendation.notNow(actionStatus: "completed", surface: .home).dismiss,
            "completed action must not trigger a dismiss call"
        )
    }

    func test_shouldDismiss_pendingExecution_returnsTrue() {
        XCTAssertTrue(
            ServiceRecommendation.notNow(actionStatus: "pending_execution", surface: .home).dismiss,
            "pending_execution should trigger a dismiss call"
        )
    }

    func test_shouldDismiss_dismissed_returnsTrue() {
        XCTAssertTrue(
            ServiceRecommendation.notNow(actionStatus: "dismissed", surface: .home).dismiss,
            "dismissed status should re-dismiss (idempotent)"
        )
    }

    func test_shouldDismiss_nil_returnsFalse() {
        XCTAssertFalse(
            ServiceRecommendation.notNow(actionStatus: nil, surface: .home).dismiss,
            "nil (no action found) must not trigger a dismiss call"
        )
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: bookRecommendation — booking body has exactly one key
    // ──────────────────────────────────────────────────────────────────────────

    private let bookedJSON = """
    {"roId":"RO-001","requestNumber":"REQ-001","dealerName":"Meridian of Portland",\
    "slot":"Friday Nov 13 at 8:00 AM","status":"executed","replayed":false}
    """.data(using: .utf8)!

    /// MUTANT 3 GUARD: send dealer in body → body.count becomes 2 → this assertion fails.
    func test_bookRecommendation_bodyHasExactlyOneKey() async throws {
        StubURLProtocol.stubbedResponseData = bookedJSON
        let client = makeClient_SR()

        _ = try await client.bookRecommendation(findingId: "FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3")

        let bodyData = try XCTUnwrap(StubURLProtocol.lastRequestBody,
                                     "bookRecommendation must send a JSON body")
        let body = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: bodyData) as? [String: Any],
            "body must be a JSON object"
        )
        XCTAssertEqual(body.count, 1,
                       "body MUST have exactly one key (findingId); got keys: \(body.keys.sorted()) — " +
                       "MUTANT 3: adding a second key (e.g. dealer) → this assertion catches it")
        XCTAssertEqual(body["findingId"] as? String,
                       "FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3",
                       "body must carry findingId with the supplied value")
    }

    func test_bookRecommendation_postsToCorrectUrl() async throws {
        StubURLProtocol.stubbedResponseData = bookedJSON
        let client = makeClient_SR()

        _ = try await client.bookRecommendation(findingId: "FIND-123")

        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let url = try XCTUnwrap(req.url)
        XCTAssertTrue(url.path.hasSuffix("/book/recommendation"),
                      "URL path must end with /book/recommendation; got \(url.path)")
        XCTAssertEqual(req.httpMethod, "POST")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: bookRecommendation — 200 → .booked
    // ──────────────────────────────────────────────────────────────────────────

    func test_bookRecommendation_200MapsToBooked() async throws {
        StubURLProtocol.stubbedResponseData = bookedJSON
        let client = makeClient_SR()

        let result = try await client.bookRecommendation(findingId: "FIND-123")

        guard case .booked(let roId, let requestNumber, let dealerName, let slot, let replayed) = result else {
            XCTFail("Expected .booked, got \(result)"); return
        }
        XCTAssertEqual(roId,          "RO-001")
        XCTAssertEqual(requestNumber, "REQ-001")
        XCTAssertEqual(dealerName,    "Meridian of Portland")
        XCTAssertEqual(slot,          "Friday Nov 13 at 8:00 AM")
        XCTAssertFalse(replayed)
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: bookRecommendation — 409 reason codes map correctly
    // ──────────────────────────────────────────────────────────────────────────

    /// The route answers a 409 with `{"error": "<code>"}` only (no message).
    private func stub409(_ errorCode: String) {
        StubURLProtocol.stubbedStatusCode   = 409
        StubURLProtocol.stubbedResponseData = """
        {"error":"\(errorCode)"}
        """.data(using: .utf8)!
    }

    func test_bookRecommendation_409_expired_maps_to_expired() async throws {
        stub409("expired")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.expired), "409 expired must map to .expired")
        XCTAssertEqual(BookRecommendationRefusal.expired.message, "This recommendation has expired. Check Home for the latest one.")
    }

    func test_bookRecommendation_409_slot_past_maps_to_slotPast() async throws {
        stub409("slot_past")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.slotPast), "409 slot_past must map to .slotPast")
        XCTAssertEqual(BookRecommendationRefusal.slotPast.message, "That appointment time has passed. Ask the assistant for a new time.")
    }

    func test_bookRecommendation_409_slot_missing_maps_to_slotMissing() async throws {
        stub409("slot_missing")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.slotMissing), "409 slot_missing must map to .slotMissing")
        XCTAssertEqual(BookRecommendationRefusal.slotMissing.message, "This recommendation is missing booking details. Ask the assistant to book it.")
    }

    func test_bookRecommendation_409_repair_missing_maps_to_repairMissing() async throws {
        stub409("repair_missing")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.repairMissing), "409 repair_missing must map to .repairMissing")
        XCTAssertEqual(BookRecommendationRefusal.repairMissing.message, "This recommendation is missing booking details. Ask the assistant to book it.")
    }

    func test_bookRecommendation_409_card_closed_maps_to_cardClosed() async throws {
        stub409("card_closed")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.cardClosed), "409 card_closed must map to .cardClosed")
        XCTAssertEqual(BookRecommendationRefusal.cardClosed.message, "This recommendation is already closed.")
    }

    func test_bookRecommendation_409_some_future_code_maps_to_other() async throws {
        stub409("some_future_code")
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        XCTAssertEqual(result, .refused(.other), "409 some_future_code must map to .other")
        XCTAssertEqual(BookRecommendationRefusal.other.message, "We couldn't book this visit. Try again later.")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: bookRecommendation — 502 / 503 → .unavailable
    // ──────────────────────────────────────────────────────────────────────────

    func test_bookRecommendation_502MapsToUnavailable() async throws {
        StubURLProtocol.stubbedStatusCode   = 502
        StubURLProtocol.stubbedResponseData = Data()
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        guard case .unavailable = result else {
            XCTFail("Expected .unavailable on 502, got \(result)"); return
        }
    }

    func test_bookRecommendation_503MapsToUnavailable() async throws {
        StubURLProtocol.stubbedStatusCode   = 503
        StubURLProtocol.stubbedResponseData = Data()
        let result = try await makeClient_SR().bookRecommendation(findingId: "FIND-123")
        guard case .unavailable = result else {
            XCTFail("Expected .unavailable on 503, got \(result)"); return
        }
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: Estimate fields (spec 2026-11-13-owner-repair-price, § E / MUST #1)
    // ──────────────────────────────────────────────────────────────────────────

    /// Fixture carries all three estimate fields; verify they decode correctly.
    func test_estimateFieldsDecodedFromFixture() throws {
        let f   = try loadFixtureFinding()
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now))

        XCTAssertEqual(
            rec.estimateSentence,
            "Your estimated cost is $0, because your Meridian warranty is likely to cover this repair.",
            "estimateSentence must equal the fixture value verbatim"
        )
        XCTAssertEqual(
            rec.estimateDisclosure,
            "This is an estimate. Your dealer confirms the price when you check in.",
            "estimateDisclosure must equal the required disclosure exactly"
        )
        XCTAssertEqual(
            rec.estimateItemised,
            [
                "Labor: 0.9 hours at $189.00 an hour, $170.10.",
                "Left front wheel-speed sensor: 1 at $142.50, $142.50.",
                "Covered by your Meridian warranty, so you pay $0 for this.",
                "Total: $312.60. You pay $0.00.",
            ],
            "estimateItemised must equal the fixture array verbatim"
        )
    }

    // MARK: - estimate hidden when sentence absent or empty

    func test_estimateHiddenWhenSentenceAbsent() throws {
        // Fixture has estimate_sentence; remove it by rebuilding sentences evidence without it
        let f   = try findingWithSentencesValue({ val in
            var v = val; v.removeValue(forKey: "estimate_sentence"); return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "rec must not be nil when estimate_sentence is absent")
        XCTAssertNil(rec.estimateSentence,  "estimate absent → estimateSentence must be nil")
        XCTAssertNil(rec.estimateDisclosure, "estimate absent → estimateDisclosure must be nil")
        XCTAssertNil(rec.estimateItemised,   "estimate absent → estimateItemised must be nil")
    }

    func test_estimateHiddenWhenSentenceEmpty() throws {
        let f   = try findingWithSentencesValue({ val in
            var v = val; v["estimate_sentence"] = ""; return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "rec must not be nil when estimate_sentence is empty string")
        XCTAssertNil(rec.estimateSentence, "empty estimate_sentence → estimateSentence must be nil")
        XCTAssertNil(rec.estimateDisclosure)
        XCTAssertNil(rec.estimateItemised)
    }

    // MARK: - M1 guard: drop disclosure check

    /// M1 GUARD: If the disclosure check is dropped, an estimate_sentence without
    /// a valid disclosure would still yield a non-nil estimateSentence, and this
    /// test would fail.
    func test_estimateHiddenWhenDisclosureMissing_M1Guard() throws {
        let f   = try findingWithSentencesValue({ val in
            var v = val; v.removeValue(forKey: "estimate_disclosure"); return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "rec must not be nil when estimate_disclosure is absent")
        XCTAssertNil(rec.estimateSentence,
                     "M1 guard: estimate must be hidden when disclosure is absent — " +
                     "drop the disclosure check → estimateSentence is non-nil → this fails")
        XCTAssertNil(rec.estimateDisclosure)
        XCTAssertNil(rec.estimateItemised)
    }

    func test_estimateHiddenWhenDisclosureWrong_M1Guard() throws {
        let f   = try findingWithSentencesValue({ val in
            var v = val
            v["estimate_disclosure"] = "This is an estimate."  // wrong text
            return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "rec must not be nil when estimate_disclosure has wrong text")
        XCTAssertNil(rec.estimateSentence,
                     "M1 guard: estimate must be hidden when disclosure text is wrong — " +
                     "drop the check → estimateSentence is non-nil → this fails")
    }

    // MARK: - M2 guard: disclosure prefix match instead of exact match

    /// M2 GUARD: If disclosure is checked as a prefix instead of exact equality,
    /// a prefix of the required text would be accepted, and this test would fail.
    func test_estimateHiddenWhenDisclosureIsPrefix_M2Guard() throws {
        // A string that is a prefix of the required disclosure but not equal to it.
        let prefix = "This is an estimate. Your dealer confirms the price when you check in"  // missing final '.'
        let f   = try findingWithSentencesValue({ val in
            var v = val; v["estimate_disclosure"] = prefix; return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "rec must not be nil when disclosure is prefix only")
        XCTAssertNil(rec.estimateSentence,
                     "M2 guard: prefix disclosure must NOT show the estimate — " +
                     "prefix match (hasPrefix) → non-nil → this fails")
        XCTAssertNil(rec.estimateDisclosure)
    }

    // MARK: - M3 guard: itemised shown when estimate is hidden

    /// M3 GUARD: If itemised is extracted even when the estimate is hidden,
    /// a finding with itemised but no valid sentence would yield non-nil itemised,
    /// and this test would fail.
    func test_estimateItemisedNilWhenEstimateHidden_M3Guard() throws {
        // Remove estimate_sentence so the estimate is hidden, but keep estimate_itemised.
        let f   = try findingWithSentencesValue({ val in
            var v = val; v.removeValue(forKey: "estimate_sentence"); return v
        })
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now))
        XCTAssertNil(rec.estimateItemised,
                     "M3 guard: itemised must be nil when the estimate is hidden — " +
                     "show itemised regardless → non-nil → this fails")
    }

    // MARK: - M4 guard: wrong-typed estimate field must NOT make recommendation nil

    /// M4 GUARD: If a wrong-typed estimate_sentence (e.g. a number) causes the
    /// recommendation to be nil, this test fails because it expects a non-nil rec.
    func test_wrongTypedEstimateSentenceDoesNotMakeRecNil_M4Guard() throws {
        // Build a raw dict with an integer estimate_sentence and decode it
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) else {
            XCTFail("sentences evidence not found"); return
        }
        var e   = evidence[idx]
        var val = e["value"] as! [String: Any]
        val["estimate_sentence"] = 42  // wrong type: integer
        e["value"] = val
        evidence[idx] = e
        raw["evidence"] = evidence
        let wrongTyped = try decodeFinding(fromRaw: raw)

        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = XCTUnwrap_noThrow(ServiceRecommendation.from(wrongTyped, now: now),
                                    "M4 guard: wrong-typed estimate_sentence must NOT make rec nil")
        guard let rec else {
            XCTFail("M4 guard: wrong-typed estimate_sentence must NOT make rec nil — " +
                    "returning nil for wrong type → this fails")
            return
        }
        XCTAssertNil(rec.estimateSentence,
                     "wrong-typed estimate_sentence → estimateSentence must be nil, not crash")
    }

    // MARK: - non-string item drops the whole itemised list

    func test_estimateItemisedDroppedWhenNonStringItem() throws {
        // Replace one itemised item with an integer
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) else {
            XCTFail("sentences evidence not found"); return
        }
        var e   = evidence[idx]
        var val = e["value"] as! [String: Any]
        val["estimate_itemised"] = ["First valid line.", 99, "Third valid line."]  // 99 is non-string
        e["value"] = val
        evidence[idx] = e
        raw["evidence"] = evidence
        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now))
        XCTAssertNil(rec.estimateItemised,
                     "non-string item in estimate_itemised must drop the whole list (not just that item)")
        // But the estimate sentence should still show (the itemised list is optional)
        XCTAssertNotNil(rec.estimateSentence,
                        "estimate sentence must still show even when itemised list is dropped")
    }

    // MARK: - dms.estimate evidence decode

    /// Verifies that a Finding whose dms.estimate evidence has value: null and
    /// provenance: "absent" decodes without error. With no estimate in sentences
    /// either, all three estimate properties are nil.
    func test_dmsEstimateAbsentDecodes() throws {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]

        // An absent Finding carries ONE dms.estimate, before the sentences, with value null (recommend.py):
        // replace the fixture's live item in place.
        let estIdx = try XCTUnwrap(evidence.firstIndex(where: { $0["kind"] as? String == "dms.estimate" }))
        evidence[estIdx] = [
            "computed_at": "2026-11-12T21:50:00Z",
            "kind": "dms.estimate",
            "provenance": "absent",
            "source": "dms.internal",
            "source_ref": "dms-owner-repair-options",
            "value": NSNull()
        ]
        XCTAssertEqual(evidence.filter { $0["kind"] as? String == "dms.estimate" }.count, 1)

        // The sentences carry no estimate fields when DMS gave none (estimate_disclosure null)
        if let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) {
            var e = evidence[idx]
            var val = e["value"] as! [String: Any]
            val.removeValue(forKey: "estimate_sentence")
            val.removeValue(forKey: "estimate_disclosure")
            val.removeValue(forKey: "estimate_itemised")
            e["value"] = val
            evidence[idx] = e
        }
        raw["evidence"] = evidence

        let f   = try decodeFinding(fromRaw: raw)
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "absent dms.estimate must not make rec nil")
        XCTAssertNil(rec.estimateSentence,  "absent dms.estimate + no sentences → estimateSentence nil")
        XCTAssertNil(rec.estimateDisclosure, "absent dms.estimate + no sentences → estimateDisclosure nil")
        XCTAssertNil(rec.estimateItemised,   "absent dms.estimate + no sentences → estimateItemised nil")
    }

    /// Verifies that the shared fixture (which carries dms.estimate with an integer qty: 1)
    /// decodes without error — exercising the RESUME trap "iOS will see qty as a number: check".
    func test_dmsEstimateIntQtyDecodes() throws {
        // The fixture has dms.estimate with "qty": 1 (integer). AvxJSONValue decodes
        // integers as .integer(Int); this confirms no crash or decode error on that path.
        let f   = try loadFixtureFinding()
        let now = isoDate("2026-11-12T21:55:00Z")
        let rec = try XCTUnwrap(ServiceRecommendation.from(f, now: now),
                                "integer-qty dms.estimate fixture must decode without error")
        // The fixture carries a valid estimate_sentence and disclosure; they should show.
        XCTAssertNotNil(rec.estimateSentence,  "fixture with integer qty dms.estimate → estimateSentence present")
        XCTAssertNotNil(rec.estimateDisclosure, "fixture with integer qty dms.estimate → estimateDisclosure present")
    }

    // MARK: - Helpers for estimate tests

    /// Builds an AvxFinding where the `owner_service.sentences` evidence value dict
    /// is transformed by `transform`. All other evidence entries are unchanged.
    private func findingWithSentencesValue(_ transform: ([String: Any]) -> Any) throws -> AvxFinding {
        var raw = try loadRawFindingDict()
        var evidence = raw["evidence"] as! [[String: Any]]
        guard let idx = evidence.firstIndex(where: { $0["kind"] as? String == "owner_service.sentences" }) else {
            XCTFail("sentences evidence not found in fixture")
            return try loadFixtureFinding()
        }
        var e   = evidence[idx]
        let val = e["value"] as! [String: Any]
        e["value"] = transform(val)
        evidence[idx] = e
        raw["evidence"] = evidence
        return try decodeFinding(fromRaw: raw)
    }

    /// `XCTUnwrap` without the `throws` annotation, for use in a non-throwing test body.
    /// Returns the value or records a failure (and returns nil).
    @discardableResult
    private func XCTUnwrap_noThrow<T>(_ optional: T?, _ message: String) -> T? {
        guard let v = optional else {
            XCTFail(message)
            return nil
        }
        return v
    }
}
