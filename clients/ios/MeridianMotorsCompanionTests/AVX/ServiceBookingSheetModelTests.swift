// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, Group 8).
// Tests for ServiceBookingSheetModel states, idempotency, and AVXCardsTab routing.
//
// Mutants (all applied and reverted by the author — see mutant notes below):
//  M1: `confirm()` calls `book` twice → test_bookCalledOnceAcrossTwoConfirms fails
//  M2: booked text uses `rec.dealerName`/`rec.slotLabel` instead of response's
//       dealerName/slot → test_bookedTextUsesResponseDealerAndSlot fails
//  M3: refused state uses a fixed string instead of `refusal.message`
//       → test_refusedTextEqualsRefusalMessage fails
//  M4: `usesServiceCard` returns false for a concierge.service Finding
//       → test_usesServiceCardTrueForFixture fails
@testable import MeridianMotorsCompanion
import XCTest

// MARK: - Fixture helpers

private struct OwnerServiceFindingWrapper: Decodable {
    let finding: AvxFinding
}

private var ownerServiceFixtureDir: URL {
    URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()          // AVX/
        .deletingLastPathComponent()          // MeridianMotorsCompanionTests/
        .appendingPathComponent("Fixtures/avx/owner_service")
}

private func loadOwnerServiceFinding() throws -> AvxFinding {
    let url = ownerServiceFixtureDir.appendingPathComponent("service_recommendation_finding.json")
    let data = try Data(contentsOf: url)
    return try JSONDecoder().decode(OwnerServiceFindingWrapper.self, from: data).finding
}

/// Parse an ISO-8601 date string (always UTC, always valid in tests).
private func isoDate(_ s: String) -> Date {
    ISO8601DateFormatter().date(from: s)!
}

/// Fixed "now" used in every test: 5 minutes before the fixture's `expires_at`.
private let testNow = isoDate("2026-11-12T21:55:00Z")

private func loadRec() throws -> ServiceRecommendation {
    let f = try loadOwnerServiceFinding()
    return try XCTUnwrap(
        ServiceRecommendation.from(f, now: testNow),
        "ServiceRecommendation.from must return non-nil for the canonical fixture before expiry"
    )
}

// MARK: - ServiceBookingSheetModelTests

/// Tests for `ServiceBookingSheetModel` state machine, idempotency, and
/// `AVXCardsTab.usesServiceCard` routing helper.
///
/// Marked `@MainActor` because `ServiceBookingSheetModel` is `@MainActor`-isolated;
/// reading and mutating its properties requires main-actor context.
@MainActor
final class ServiceBookingSheetModelTests: XCTestCase {

    // MARK: - Helpers

    /// Spins (via `Task.yield()`) until the model leaves the `.booking` state,
    /// or until a maximum of 200 yields. Prevents infinite loops if the stub
    /// never completes.
    private func waitForBookingToSettle(model: ServiceBookingSheetModel) async {
        var guard_ = 0
        while case .booking = model.state, guard_ < 200 {
            await Task.yield()
            guard_ += 1
        }
    }

    // MARK: - Initial state

    func test_initialStateIsIdle() throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in
            .booked(roId: "RO-1", requestNumber: "REQ-1",
                    dealerName: "Any", slot: "Any", replayed: false)
        })
        XCTAssertEqual(model.state, .idle, "model must start in .idle")
    }

    // MARK: - Booked text (spec § F / mutant M2)

    /// Verifies the booked text uses the RESPONSE's dealerName and slot,
    /// not the rec's cached dealerName / slotLabel.
    ///
    /// MUTANT M2: use `rec.dealerName` and `rec.slotLabel` instead →
    /// this assertion catches it because the stub returns different values.
    func test_bookedTextUsesResponseDealerAndSlot() async throws {
        let rec = try loadRec()
        // Response deliberately differs from rec.dealerName ("Meridian of Portland")
        // and rec.slotLabel ("Friday Nov 13 at 8:00 AM").
        let stubDealerName = "Meridian of Beaverton"
        let stubSlot = "Saturday Nov 14 at 9:00 AM"
        let model = ServiceBookingSheetModel(rec: rec, book: { _ in
            .booked(roId: "RO-999", requestNumber: "REQ-999",
                    dealerName: stubDealerName, slot: stubSlot, replayed: false)
        })

        model.confirm()
        await waitForBookingToSettle(model: model)

        let expected = "Booked at \(stubDealerName) for \(stubSlot)."
        guard case .booked(let text) = model.state else {
            XCTFail("Expected .booked, got \(model.state)"); return
        }
        XCTAssertEqual(text, expected,
            "Booked text must use response dealerName/slot — " +
            "MUTANT M2: use rec.dealerName → '\(rec.dealerName)' instead of " +
            "'\(stubDealerName)' → this assertion catches it")
    }

    // MARK: - Refused text (spec § F / mutant M3)

    /// Verifies the refused state text equals `refusal.message` verbatim.
    ///
    /// MUTANT M3: replace `refusal.message` with a fixed string →
    /// this assertion catches it.
    func test_refusedTextEqualsRefusalMessage() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in
            .refused(.expired)
        })

        model.confirm()
        await waitForBookingToSettle(model: model)

        guard case .refused(let text) = model.state else {
            XCTFail("Expected .refused, got \(model.state)"); return
        }
        XCTAssertEqual(text, BookRecommendationRefusal.expired.message,
            "refused text must equal refusal.message verbatim — " +
            "MUTANT M3: use a fixed string → this assertion catches it")
    }

    /// Exercises the `.other` refusal case so we have coverage across variants.
    func test_refusedOtherUsesOtherMessage() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in
            .refused(.other)
        })
        model.confirm()
        await waitForBookingToSettle(model: model)
        guard case .refused(let text) = model.state else {
            XCTFail("Expected .refused, got \(model.state)"); return
        }
        XCTAssertEqual(text, BookRecommendationRefusal.other.message)
    }

    // MARK: - Unavailable text

    func test_unavailableYieldsDealerSystemText() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        model.confirm()
        await waitForBookingToSettle(model: model)
        guard case .failed(let text) = model.state else {
            XCTFail("Expected .failed, got \(model.state)"); return
        }
        XCTAssertEqual(text,
            "The dealer's system isn't answering. Try again in a few minutes.",
            "unavailable must map to the dealer-system-not-answering text")
    }

    // MARK: - Error text

    func test_thrownErrorYieldsCouldNotBookText() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in
            throw NSError(domain: "test", code: 42, userInfo: nil)
        })
        model.confirm()
        await waitForBookingToSettle(model: model)
        guard case .failed(let text) = model.state else {
            XCTFail("Expected .failed, got \(model.state)"); return
        }
        XCTAssertEqual(text, "We couldn't book this visit. Try again later.",
            "a thrown error must map to the try-again-later text")
    }

    // MARK: - Idempotency: book called once (mutant M1)

    /// Verifies `book` is called with exactly the fixture's `findingId` and
    /// only once even when `confirm()` is called twice in quick succession.
    ///
    /// MUTANT M1: drop the idempotency guard so `confirm()` always calls
    /// `book` → `callCount == 2` → XCTAssertEqual(callCount, 1) fails.
    func test_bookCalledOnceAcrossTwoConfirms() async throws {
        let rec = try loadRec()
        var callCount = 0
        var capturedFindingIds: [String] = []

        let model = ServiceBookingSheetModel(rec: rec, book: { findingId in
            callCount += 1
            capturedFindingIds.append(findingId)
            return .booked(roId: "RO-1", requestNumber: "REQ-1",
                           dealerName: "D", slot: "S", replayed: false)
        })

        model.confirm()   // First call: sets state → .booking, spawns task
        model.confirm()   // Second call: guard fires (state == .booking), no-op
        await waitForBookingToSettle(model: model)

        XCTAssertEqual(callCount, 1,
            "book must be called exactly ONCE even when confirm() is called twice — " +
            "MUTANT M1: remove idempotency guard → callCount becomes 2 → this fails")
        XCTAssertEqual(capturedFindingIds,
                       ["FIND-360c5333-c2a6-4db4-aafa-e01b02d017a3"],
            "book must be called with the rec's findingId")
    }

    /// Verifies `book` is not called a second time after the booking succeeds.
    func test_bookNotCalledAfterBooked() async throws {
        let rec = try loadRec()
        var callCount = 0
        let model = ServiceBookingSheetModel(rec: rec, book: { _ in
            callCount += 1
            return .booked(roId: "RO-1", requestNumber: "REQ-1",
                           dealerName: "D", slot: "S", replayed: false)
        })

        model.confirm()
        await waitForBookingToSettle(model: model)
        // State is now .booked — a second confirm() must be a no-op.
        model.confirm()
        // A brief yield — if the guard is broken, the second call spawns a task.
        await Task.yield()
        await Task.yield()

        XCTAssertEqual(callCount, 1,
            "book must NOT be called after the model is already in .booked state")
        guard case .booked = model.state else {
            XCTFail("state must remain .booked after a redundant confirm()"); return
        }
    }

    // MARK: - AVXCardsTab.usesServiceCard (mutant M4)

    /// `usesServiceCard` returns `true` for the canonical concierge.service fixture.
    ///
    /// MUTANT M4: return `false` unconditionally → XCTAssertTrue fails.
    func test_usesServiceCardTrueForFixture() throws {
        let f = try loadOwnerServiceFinding()
        XCTAssertTrue(AVXCardsTab.usesServiceCard(f, now: testNow),
            "usesServiceCard must return true for a valid concierge.service finding — " +
            "MUTANT M4: return false → this assertion catches it")
    }

    /// `usesServiceCard` returns `false` when `finding_kind` is `health.brakes`.
    func test_usesServiceCardFalseForHealthBrakes() throws {
        // Mutate the raw JSON to change finding_kind.
        let url = ownerServiceFixtureDir.appendingPathComponent("service_recommendation_finding.json")
        let rawData = try Data(contentsOf: url)
        guard var root = try JSONSerialization.jsonObject(with: rawData) as? [String: Any],
              var finding = root["finding"] as? [String: Any] else {
            XCTFail("Could not parse fixture JSON"); return
        }
        finding["finding_kind"] = "health.brakes"
        root["finding"] = finding
        let mutatedData = try JSONSerialization.data(withJSONObject: root)
        let decoded = try JSONDecoder().decode(OwnerServiceFindingWrapper.self,
                                               from: mutatedData).finding

        XCTAssertFalse(AVXCardsTab.usesServiceCard(decoded, now: testNow),
            "usesServiceCard must return false when finding_kind is health.brakes")
    }

    // MARK: - AVXCardsTab.rendering

    /// `rendering` returns `.service` for the canonical owner-service fixture.
    ///
    /// M1 guard: `rendering` returns `.finding` for expired concierge.service
    /// → test_rendering_nothingForExpiredConciergeService fails.
    func test_rendering_serviceForFixture() throws {
        let f = try loadOwnerServiceFinding()
        let result = AVXCardsTab.rendering(for: f, now: testNow)
        guard case .service = result else {
            XCTFail("rendering must return .service for a valid, unexpired fixture — got \(result)")
            return
        }
    }

    /// `rendering` returns `.nothing` (never `.finding`) for an expired concierge.service Finding.
    ///
    /// M1 guard: if `rendering` returns `.finding` for an expired `concierge.service`,
    /// the `case .finding` branch catches it and fails.
    func test_rendering_nothingForExpiredConciergeService() throws {
        let url = ownerServiceFixtureDir.appendingPathComponent("service_recommendation_finding.json")
        let rawData = try Data(contentsOf: url)
        guard var root = try JSONSerialization.jsonObject(with: rawData) as? [String: Any],
              var finding = root["finding"] as? [String: Any] else {
            XCTFail("Could not parse fixture JSON"); return
        }
        // Set expires_at to before testNow (2026-11-12T21:55:00Z)
        finding["expires_at"] = "2026-11-12T21:00:00Z"
        root["finding"] = finding
        let data = try JSONSerialization.data(withJSONObject: root)
        let decoded = try JSONDecoder().decode(OwnerServiceFindingWrapper.self, from: data).finding

        let result = AVXCardsTab.rendering(for: decoded, now: testNow)
        switch result {
        case .nothing:
            break  // expected
        case .finding:
            XCTFail("expired concierge.service must NEVER render .finding (spec § F, M1 guard)")
        case .service:
            XCTFail("expired concierge.service must not render .service")
        }
    }

    /// `rendering` returns `.nothing` when `owner_service.recommendation` evidence is missing.
    ///
    /// M2 guard: `rendering` returns `.finding` for every refused Finding
    /// → the `case .finding` branch catches it and fails.
    func test_rendering_nothingForMissingEvidence() throws {
        let url = ownerServiceFixtureDir.appendingPathComponent("service_recommendation_finding.json")
        let rawData = try Data(contentsOf: url)
        guard var root = try JSONSerialization.jsonObject(with: rawData) as? [String: Any],
              var finding = root["finding"] as? [String: Any],
              var evidence = finding["evidence"] as? [[String: Any]] else {
            XCTFail("Could not parse fixture JSON"); return
        }
        evidence.removeAll { $0["kind"] as? String == "owner_service.recommendation" }
        finding["evidence"] = evidence
        root["finding"] = finding
        let data = try JSONSerialization.data(withJSONObject: root)
        let decoded = try JSONDecoder().decode(OwnerServiceFindingWrapper.self, from: data).finding

        let result = AVXCardsTab.rendering(for: decoded, now: testNow)
        switch result {
        case .nothing:
            break  // expected — incomplete concierge.service must not render AVXFindingCard
        case .finding:
            XCTFail("incomplete concierge.service must NEVER render .finding (spec § F, M2 guard)")
        case .service:
            XCTFail("incomplete concierge.service must not render .service")
        }
    }

    /// `rendering` returns `.finding` when `finding_kind` is `health.brakes`.
    func test_rendering_findingForHealthBrakes() throws {
        let url = ownerServiceFixtureDir.appendingPathComponent("service_recommendation_finding.json")
        let rawData = try Data(contentsOf: url)
        guard var root = try JSONSerialization.jsonObject(with: rawData) as? [String: Any],
              var finding = root["finding"] as? [String: Any] else {
            XCTFail("Could not parse fixture JSON"); return
        }
        finding["finding_kind"] = "health.brakes"
        root["finding"] = finding
        let data = try JSONSerialization.data(withJSONObject: root)
        let decoded = try JSONDecoder().decode(OwnerServiceFindingWrapper.self, from: data).finding

        let result = AVXCardsTab.rendering(for: decoded, now: testNow)
        guard case .finding = result else {
            XCTFail("non-concierge.service finding must render .finding — got \(result)")
            return
        }
    }

    // MARK: - stateText helper

    func test_stateTextNilForIdleAndBooking() throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        XCTAssertNil(model.stateText, "stateText must be nil in .idle")
        model.confirm()
        // State is .booking immediately after confirm() (before the task runs).
        if case .booking = model.state {
            XCTAssertNil(model.stateText, "stateText must be nil while .booking")
        }
    }

    func test_stateTextNonNilAfterCompletion() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        model.confirm()
        await waitForBookingToSettle(model: model)
        XCTAssertNotNil(model.stateText, "stateText must be non-nil after completion")
    }

    // MARK: - confirmDisabled helper

    func test_confirmDisabledFalseForIdle() throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        XCTAssertFalse(model.confirmDisabled, "button must be enabled in .idle")
    }

    func test_confirmDisabledTrueForBooking() throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        model.confirm()
        if case .booking = model.state {
            XCTAssertTrue(model.confirmDisabled,
                "button must be disabled while .booking")
        }
    }

    func test_confirmDisabledTrueForBooked() async throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in
            .booked(roId: "RO-1", requestNumber: "REQ-1",
                    dealerName: "D", slot: "S", replayed: false)
        })
        model.confirm()
        await waitForBookingToSettle(model: model)
        XCTAssertTrue(model.confirmDisabled,
            "button must be disabled after .booked (no re-booking)")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: Booking estimate (spec 2026-11-13-owner-repair-price, § E / Group 6)
    // ──────────────────────────────────────────────────────────────────────────

    /// Verifies `model.rec` carries the estimate fields when the fixture has them.
    /// The booking sheet reads `model.rec.estimateSentence` and
    /// `model.rec.estimateDisclosure` to render the estimate above "Confirm booking".
    func test_bookingEstimatePresentForFixture() throws {
        let model = ServiceBookingSheetModel(rec: try loadRec(), book: { _ in .unavailable })
        XCTAssertEqual(
            model.rec.estimateSentence,
            "Your estimated cost is $0, because your Meridian warranty is likely to cover this repair.",
            "booking sheet rec must carry estimateSentence from the fixture"
        )
        XCTAssertEqual(
            model.rec.estimateDisclosure,
            "This is an estimate. Your dealer confirms the price when you check in.",
            "booking sheet rec must carry estimateDisclosure from the fixture"
        )
    }
}
