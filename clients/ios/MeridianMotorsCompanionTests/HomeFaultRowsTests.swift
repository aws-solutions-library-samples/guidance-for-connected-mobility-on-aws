// HomeFaultRowsTests.swift
// MeridianMotorsCompanionTests
//
// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, Group 8).
// Tests for HomeFaultRows.rows(from:).
//
// Four mutants applied and caught before marking this task closed:
//   M1 — changed `guard dtc.status.uppercased() == "ACTIVE"` to allow any status
//         → test_cleared_dtc_excluded FAILS (empty → 1 row)
//   M2 — changed `AppSession.severityRank(dtc.severity) <= 2` to `<= 3` (include LOW)
//         → test_low_severity_excluded FAILS (empty → 1 row)
//   M3 — removed `!dtc.code.uppercased().hasPrefix("RECALL")` guard
//         → test_recall_prefixed_code_excluded FAILS (empty → 1 row)
//   M4 — removed the `isDecoderText` check so decoder description is passed through
//         → test_decoder_text_replaced_with_fallback FAILS (fallback ≠ decoder string)

import XCTest
@testable import MeridianMotorsCompanion

final class HomeFaultRowsTests: XCTestCase {

    // MARK: - Helper

    private func dtc(
        code: String,
        status: String = "ACTIVE",
        severity: String? = "MEDIUM",
        description: String? = nil,
        timestamp: Int64 = 0
    ) -> ActiveDtc {
        ActiveDtc(
            dtcId: nil,
            code: code,
            status: status,
            severity: severity,
            system: nil,
            description: description,
            timestamp: timestamp,
            firstSeenAt: nil,
            source: nil,
            serviceRequired: nil
        )
    }

    // MARK: - Core path (PRD M1 signal fault)

    /// C0035 MEDIUM with a plain description → one row, exact words, correct severity.
    func test_medium_fault_c0035_produces_row_with_exact_words() {
        let d = dtc(code: "C0035", severity: "MEDIUM",
                    description: "Left front wheel speed sensor circuit")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].code, "C0035")
        XCTAssertEqual(rows[0].words, "Left front wheel speed sensor circuit")
        XCTAssertEqual(rows[0].severity, "MEDIUM")
    }

    // MARK: - M1: ACTIVE-only guard

    /// CLEARED faults must not appear.
    /// Mutant M1: drop the status guard → rows.count becomes 1, test fails here.
    func test_cleared_dtc_excluded() {
        let d = dtc(code: "P0100", status: "CLEARED", severity: "HIGH",
                    description: "Mass air flow sensor circuit")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertTrue(rows.isEmpty,
            "CLEARED faults must not appear. M1: remove status guard → count=1, fails here.")
    }

    // MARK: - M2: severity-rank ≤ 2 guard

    /// LOW faults (rank 3) must not appear.
    /// Mutant M2: change `<= 2` to `<= 3` → LOW fault appears, rows.count becomes 1, fails here.
    func test_low_severity_excluded() {
        let d = dtc(code: "B0001", status: "ACTIVE", severity: "LOW",
                    description: "Some informational signal")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertTrue(rows.isEmpty,
            "LOW faults must not appear. M2: allow rank<=3 → count=1, fails here.")
    }

    // MARK: - M3: RECALL-prefix exclusion

    /// RECALL-prefixed codes must not appear (they have their own recall row).
    /// Mutant M3: drop the RECALL guard → recall code appears, rows.count becomes 1, fails here.
    func test_recall_prefixed_code_excluded() {
        let d = dtc(code: "RECALL-2024-001", status: "ACTIVE", severity: "HIGH",
                    description: "Airbag inflator recall")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertTrue(rows.isEmpty,
            "RECALL-prefixed codes must not appear. M3: drop RECALL guard → count=1, fails here.")
    }

    // MARK: - M4: decoder-text detection

    /// UDS decoder-form description must be replaced with the plain-words fallback.
    /// Mutant M4: skip isDecoderText → words equal the raw decoder string, XCTAssertEqual fails.
    func test_decoder_text_replaced_with_fallback() {
        let decoderDesc = "DTC C0035 reported via UDS 0x19 on CAN-C"
        let d = dtc(code: "C0035", description: decoderDesc)
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "A fault was reported (C0035)",
            "Decoder-form description must be replaced with fallback. " +
            "M4: skip isDecoderText → words=decoderDesc, fails here.")
    }

    // MARK: - Duplicate code → one row

    func test_duplicate_code_keeps_first_occurrence() {
        // Input already sorted (severity then newest): HIGH first, MEDIUM second.
        let first  = dtc(code: "P0300", severity: "HIGH",   description: "Random misfire", timestamp: 200)
        let second = dtc(code: "P0300", severity: "MEDIUM", description: "Later entry",    timestamp: 100)
        let rows = HomeFaultRows.rows(from: [first, second])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "Random misfire")
        XCTAssertEqual(rows[0].severity, "HIGH")
    }

    // MARK: - Additional coverage

    func test_nil_description_uses_fallback() {
        let d = dtc(code: "B1234", description: nil)
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "A fault was reported (B1234)")
    }

    func test_empty_description_uses_fallback() {
        let d = dtc(code: "P0999", description: "")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].words, "A fault was reported (P0999)")
    }

    func test_critical_and_high_included() {
        let critical = dtc(code: "P0001", severity: "CRITICAL", description: "Critical fault")
        let high     = dtc(code: "P0002", severity: "HIGH",     description: "High fault")
        let rows = HomeFaultRows.rows(from: [critical, high])
        XCTAssertEqual(rows.count, 2)
    }

    func test_case_insensitive_status() {
        let d = dtc(code: "C1111", status: "active", severity: "MEDIUM",
                    description: "Lowercase active status")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertEqual(rows.count, 1,
            "Status comparison must be case-insensitive; 'active' must match 'ACTIVE'.")
    }

    func test_recall_prefix_case_insensitive() {
        let d = dtc(code: "recall-2025-002", status: "ACTIVE", severity: "HIGH",
                    description: "Recall in lowercase")
        let rows = HomeFaultRows.rows(from: [d])
        XCTAssertTrue(rows.isEmpty,
            "RECALL-prefix check must be case-insensitive; lowercase 'recall-' must also be excluded.")
    }
}

// MARK: - HomeTabView.visibleServiceRec tests

extension HomeFaultRowsTests {

    // Fixture: expiresAt = "2026-11-12T22:00:00Z" (matches ServiceRecommendationTests fixture)
    private func makeServiceRec(
        findingId: String = "FIND-test-vis-aaa",
        expiresAt: String = "2026-11-12T22:00:00Z"
    ) -> ServiceRecommendation {
        ServiceRecommendation(
            findingId: findingId,
            headline: "Headline",
            detail: "Detail",
            dealerSentence: "Dealer sentence",
            narration: "Narration",
            coverageSentence: nil,
            dealerName: "Meridian of Test",
            slotLabel: "Monday at 9:00 AM",
            repairWords: "Test repair",
            computedAt: "2026-11-12T21:50:00Z",
            expiresAt: expiresAt,
            estimateSentence: nil,
            estimateDisclosure: nil,
            estimateItemised: nil
        )
    }

    private func date(_ s: String) -> Date { ISO8601DateFormatter().date(from: s)! }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: M1 guard — expiry check
    // ──────────────────────────────────────────────────────────────────────────

    /// Live rec not in hidden set → returned unchanged.
    func test_visibleServiceRec_liveAndNotHidden_returnsRec() {
        let rec = makeServiceRec()
        let result = HomeTabView.visibleServiceRec(rec, hidden: [], now: date("2026-11-12T21:55:00Z"))
        XCTAssertNotNil(result, "live rec not in hidden set must be returned")
        XCTAssertEqual(result?.findingId, rec.findingId)
    }

    /// Expired by one second → nil.
    /// M1 mutant: skip expiry check → returns non-nil → THIS TEST FAILS.
    func test_visibleServiceRec_expiredByOneSecond_returnsNil() {
        let rec = makeServiceRec()   // expiresAt = "2026-11-12T22:00:00Z"
        XCTAssertNil(
            HomeTabView.visibleServiceRec(rec, hidden: [], now: date("2026-11-12T22:00:01Z")),
            "expired by one second must return nil — M1 mutant: skip expiry → non-nil → fails"
        )
    }

    /// Exactly at expiry (expiresAt == now) → nil (boundary: not strictly after).
    func test_visibleServiceRec_exactlyAtExpiry_returnsNil() {
        let rec = makeServiceRec()
        XCTAssertNil(
            HomeTabView.visibleServiceRec(rec, hidden: [], now: date("2026-11-12T22:00:00Z")),
            "rec at exact expiry must return nil"
        )
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: M2 guard — hidden-id check
    // ──────────────────────────────────────────────────────────────────────────

    /// ID in hidden set → nil.
    /// M2 mutant: ignore hidden set → returns non-nil → THIS TEST FAILS.
    func test_visibleServiceRec_hiddenId_returnsNil() {
        let rec = makeServiceRec(findingId: "FIND-hidden-bbb")
        XCTAssertNil(
            HomeTabView.visibleServiceRec(rec, hidden: ["FIND-hidden-bbb"],
                                          now: date("2026-11-12T21:55:00Z")),
            "hidden finding id must return nil — M2 mutant: ignore hidden → non-nil → fails"
        )
    }

    /// nil input → nil.
    func test_visibleServiceRec_nilInput_returnsNil() {
        XCTAssertNil(HomeTabView.visibleServiceRec(nil, hidden: [], now: date("2026-11-12T21:55:00Z")),
                     "nil input must return nil")
    }
}

// MARK: - HomeTabView.nextServiceRec tests

extension HomeFaultRowsTests {

    private struct AnyError: Error {}

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: read ok, non-nil rec → rec
    // ──────────────────────────────────────────────────────────────────────────

    func test_nextServiceRec_readOk_nonNil_returnsFetched() {
        let fresh   = makeServiceRec(findingId: "FIND-fresh-001")
        let cached  = makeServiceRec(findingId: "FIND-cached-002")
        let result  = HomeTabView.nextServiceRec(
            cached:     cached,
            readResult: .success(fresh),
            now:        date("2026-11-12T21:55:00Z")
        )
        XCTAssertEqual(result?.findingId, "FIND-fresh-001",
                       "successful read with a rec must return the fetched rec")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: read ok, nil → nil (M4 guard)
    // ──────────────────────────────────────────────────────────────────────────

    /// M4 guard: `nextServiceRec` returns cached on a successful-empty read → THIS TEST FAILS.
    func test_nextServiceRec_readOk_nil_returnsNil() {
        let cached = makeServiceRec(findingId: "FIND-cached-003")
        let result = HomeTabView.nextServiceRec(
            cached:     cached,
            readResult: .success(nil),
            now:        date("2026-11-12T21:55:00Z")
        )
        XCTAssertNil(result,
                     "successful read with no live rec must return nil — AVX says the Finding " +
                     "is gone (possibly escalated to P0); never keep the cached card. " +
                     "M4: returning cached on success-nil → non-nil → fails")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: read failed, cached live → cached (M5 guard)
    // ──────────────────────────────────────────────────────────────────────────

    /// M5 guard: `nextServiceRec` returns nil on a failed read even when cached is live → THIS TEST FAILS.
    func test_nextServiceRec_readFailed_cachedLive_returnsCached() {
        let cached = makeServiceRec(findingId: "FIND-cached-004")
        // expiresAt = "2026-11-12T22:00:00Z", now = 21:55 → still live
        let result = HomeTabView.nextServiceRec(
            cached:     cached,
            readResult: .failure(AnyError()),
            now:        date("2026-11-12T21:55:00Z")
        )
        XCTAssertEqual(result?.findingId, "FIND-cached-004",
                       "failed read with live cached rec must return cached — " +
                       "M5: failure always returns nil → nil → fails")
    }

    // ──────────────────────────────────────────────────────────────────────────
    // MARK: read failed, cached expired → nil
    // ──────────────────────────────────────────────────────────────────────────

    func test_nextServiceRec_readFailed_cachedExpired_returnsNil() {
        let cached = makeServiceRec(findingId: "FIND-cached-005")
        // expiresAt = "2026-11-12T22:00:00Z", now = 22:01 → expired
        let result = HomeTabView.nextServiceRec(
            cached:     cached,
            readResult: .failure(AnyError()),
            now:        date("2026-11-12T22:01:00Z")
        )
        XCTAssertNil(result,
                     "failed read with expired cached rec must return nil — stale card never shown")
    }
}
