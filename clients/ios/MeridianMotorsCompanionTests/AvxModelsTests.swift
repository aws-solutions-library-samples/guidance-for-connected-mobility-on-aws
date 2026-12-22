import SwiftUI
import XCTest
@testable import MeridianMotorsCompanion

/// Conformance tests for the AVX Swift models against the byte-identical vendored
/// fixtures (Task 1.4).
///
/// `FixtureHashesTests` proves the *schema* has not drifted. This file proves the
/// *Swift types* still match that schema — the two are independent failures: a schema
/// can stay byte-identical while a Swift property is renamed, and a Swift type can be
/// correct against a schema that has silently moved.
final class AvxModelsTests: XCTestCase {

    // MARK: - Fixture plumbing

    /// Read from the source tree via `#filePath`, matching the convention used by
    /// `FixtureHashesTests` and `Snapshots/__Snapshots__` (fixtures are deliberately
    /// not bundle resources).
    private static var samplesDirectory: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .appendingPathComponent("Fixtures/avx/samples")
    }

    private func loadFixture(_ name: String) throws -> Data {
        try Data(contentsOf: Self.samplesDirectory.appendingPathComponent(name))
    }

    private func fixtureNames(prefix: String) throws -> [String] {
        try FileManager.default
            .contentsOfDirectory(atPath: Self.samplesDirectory.path)
            .filter { $0.hasPrefix(prefix) && $0.hasSuffix(".json") }
            .sorted()
    }

    /// Decode → encode → compare as parsed JSON objects.
    ///
    /// Comparing parsed objects rather than raw strings is what makes this a
    /// *semantic* round-trip: `NSDictionary.isEqual` ignores key ordering and
    /// whitespace, both of which `JSONEncoder` is free to change, while still
    /// catching a dropped field, a renamed key, or an integer that became a double.
    private func assertRoundTrips<T: Codable>(
        _ type: T.Type, fixture name: String, file: StaticString = #filePath, line: UInt = #line
    ) throws {
        let original = try loadFixture(name)
        let decoded = try JSONDecoder().decode(type, from: original)
        let reEncoded = try JSONEncoder().encode(decoded)

        let lhs = try JSONSerialization.jsonObject(with: original) as? NSDictionary
        let rhs = try JSONSerialization.jsonObject(with: reEncoded) as? NSDictionary

        XCTAssertNotNil(lhs, "\(name): original is not a JSON object", file: file, line: line)
        XCTAssertNotNil(rhs, "\(name): re-encoded is not a JSON object", file: file, line: line)

        if lhs != rhs {
            // Name the differing keys rather than dumping two blobs — a round-trip
            // failure is almost always one field, and the diff is the whole message.
            let lk = Set((lhs?.allKeys as? [String]) ?? [])
            let rk = Set((rhs?.allKeys as? [String]) ?? [])
            var detail = ""
            if lk != rk {
                detail += " Keys lost: \(lk.subtracting(rk).sorted())."
                detail += " Keys added: \(rk.subtracting(lk).sorted())."
            } else {
                let changed = lk.filter { k in
                    !((lhs?[k] as? NSObject)?.isEqual(rhs?[k] as? NSObject) ?? false)
                }
                detail += " Same key set; differing values at: \(changed.sorted())."
            }
            XCTFail(
                "\(name) did not round-trip losslessly.\(detail)", file: file, line: line
            )
        }
    }

    // MARK: - Enum shape (Task 1.4 Accept #3)

    func test_action_status_enum_has_all_8_values() {
        // `.unknown` is client-side only (issue 2026-10-02-ios-crash-on-unknown-record-values);
        // the contract's values are the rest.
        let contract = AvxActionStatus.allCases.filter { $0 != .unknown }
        XCTAssertEqual(
            contract.count, 8,
            """
            AvxActionStatus must carry all 8 contract values (addenda D4 + D5).
            Found: \(contract.map(\.rawValue).sorted())
            """
        )

        // Pin the raw values too. A count-only assertion passes if a case is renamed
        // or its raw value edited, which is a wire-level break the count cannot see.
        XCTAssertEqual(
            Set(contract.map(\.rawValue)),
            [
                "pending_execution", "executed", "in_progress", "completed",
                "cancelled", "declined", "dismissed", "failed",
            ]
        )
    }

    func test_dismissed_and_cancelled_are_distinct_cases() {
        // Addendum D4. Guards the model layer; the UI-layer equivalent is Task 2.4.
        XCTAssertNotEqual(AvxActionStatus.dismissed, AvxActionStatus.cancelled)
        XCTAssertNotEqual(
            AvxActionStatus.dismissed.rawValue, AvxActionStatus.cancelled.rawValue
        )
    }

    func test_failed_and_declined_are_distinct_cases() {
        // Addendum D5.
        XCTAssertNotEqual(AvxActionStatus.failed, AvxActionStatus.declined)
        XCTAssertNotEqual(
            AvxActionStatus.failed.rawValue, AvxActionStatus.declined.rawValue
        )
    }

    func test_target_system_enum_has_all_6_values() {
        let contract = AvxTargetSystem.allCases.filter { $0 != .unknown }
        XCTAssertEqual(
            contract.count, 6,
            "target_system has 6 contract values including ios-owner. "
            + "Found: \(contract.map(\.rawValue).sorted())"
        )
        XCTAssertEqual(AvxTargetSystem.iosOwner.rawValue, "ios-owner")
        XCTAssertEqual(AvxTargetSystem.vehicleCommand.rawValue, "vehicle-command")
    }

    func test_severity_enum_includes_p0_and_flags_it_verbatim() {
        XCTAssertEqual(AvxSeverity.allCases.filter { $0 != .unknown }.count, 5)
        XCTAssertEqual(AvxSeverity.p0.rawValue, "p0")
        // The safety predicate Task 2.5's rendering guard keys off.
        XCTAssertTrue(AvxSeverity.p0.requiresVerbatimRendering)
        // `.unknown` also renders verbatim; pinned in the unknown-values section below.
        for s in AvxSeverity.allCases where s != .p0 && s != .unknown {
            XCTAssertFalse(
                s.requiresVerbatimRendering,
                "\(s.rawValue) must not claim verbatim-rendering status"
            )
        }
    }

    // MARK: - Round-trip (Task 1.4 Accept #2)

    func test_all_finding_fixtures_round_trip() throws {
        let names = try fixtureNames(prefix: "finding_")
        XCTAssertEqual(names.count, 4, "Expected 4 vendored finding fixtures, got \(names)")
        for name in names {
            try assertRoundTrips(AvxFinding.self, fixture: name)
        }
    }

    func test_all_action_fixtures_round_trip() throws {
        let names = try fixtureNames(prefix: "action_")
        XCTAssertEqual(names.count, 6, "Expected 6 vendored action fixtures, got \(names)")
        for name in names {
            try assertRoundTrips(AvxAction.self, fixture: name)
        }
    }

    // MARK: - Specific contract properties worth naming

    /// `evidence[].value` is schema-untyped and one vendored fixture carries an
    /// explicit `null` inside it (`/evidence[1]/value/covered` in
    /// `finding_health_brakes_mocked_provenance.json`).
    ///
    /// That null is load-bearing: it means "warranty coverage unknown — the DMS seam
    /// is not live yet", which is NOT the same claim as `covered: false` and NOT the
    /// same as the key being absent. A model that mapped JSON null onto a Swift
    /// optional would drop it on re-encode and silently convert *unknown* into
    /// *not applicable* — the provenance dishonesty parent PRD § M14 exists to prevent.
    func test_explicit_null_inside_untyped_evidence_value_is_preserved() throws {
        let name = "finding_health_brakes_mocked_provenance.json"
        let finding = try JSONDecoder().decode(AvxFinding.self, from: loadFixture(name))

        let carriesExplicitNull = finding.evidence.contains { entry in
            guard case .object(let fields) = entry.value else { return false }
            return fields.values.contains(.null)
        }
        XCTAssertTrue(
            carriesExplicitNull,
            "Expected an explicit null inside an evidence value; the fixture's "
            + "'covered: null' must survive decoding as .null, not collapse to absent."
        )

        // And it must survive the return trip.
        try assertRoundTrips(AvxFinding.self, fixture: name)
    }

    /// Integers must not degrade to doubles. `tokens_used: 1124` re-encoding as
    /// `1124.0` would still decode fine and would still "look right" in a debugger,
    /// but it is a wire-shape change.
    func test_integer_fields_do_not_degrade_to_double() throws {
        let finding = try JSONDecoder().decode(
            AvxFinding.self, from: loadFixture("finding_health_tires_valid.json")
        )
        XCTAssertEqual(finding.tokensUsed, 847)
        XCTAssertEqual(finding.costUsd, 0.00423, accuracy: 1e-12)

        let re = try JSONEncoder().encode(finding)
        let obj = try JSONSerialization.jsonObject(with: re) as? [String: Any]
        XCTAssertTrue(
            obj?["tokens_used"] is Int || (obj?["tokens_used"] as? NSNumber)?.stringValue == "847",
            "tokens_used must re-encode as an integer, got \(String(describing: obj?["tokens_used"]))"
        )
    }

    /// The three addenda fixtures are the only instances exercising the statuses the
    /// UI must not collapse, so assert they decode to exactly those statuses.
    func test_addenda_fixtures_decode_to_their_distinct_statuses() throws {
        let expected: [String: AvxActionStatus] = [
            "action_dismissed_addendum_d4_valid.json": .dismissed,
            "action_declined_4xx_addendum_d5_valid.json": .declined,
            "action_failed_5xx_exhausted_addendum_d5_valid.json": .failed,
        ]
        for (name, status) in expected {
            let action = try JSONDecoder().decode(AvxAction.self, from: loadFixture(name))
            XCTAssertEqual(
                action.status, status,
                "\(name) must decode to .\(status.rawValue)"
            )
        }
    }

    // MARK: - Unknown values (issue 2026-10-02-ios-crash-on-unknown-record-values)
    //
    // One test per decoder. Each changes ONE field of a valid vendored fixture to a
    // value the client does not know and asserts the record still decodes, to
    // `.unknown`. Against the code before this issue every one of them threw.
    //
    // Mutation check: replace an enum's `?? .unknown` with a throw and its test here
    // must fail (recorded in the issue's summary.md).

    /// Loads a vendored fixture, applies `mutate` to its top-level object, re-serialises.
    private func mutatedFixture(
        _ name: String, _ mutate: (inout [String: Any]) -> Void
    ) throws -> Data {
        let original = try loadFixture(name)
        guard var obj = try JSONSerialization.jsonObject(with: original) as? [String: Any] else {
            XCTFail("\(name) is not a JSON object")
            return original
        }
        mutate(&obj)
        return try JSONSerialization.data(withJSONObject: obj)
    }

    private let tiresFinding = "finding_health_tires_valid.json"
    private let bookVisitAction = "action_dms_book_visit_valid.json"

    func test_unknown_agent_id_decodes_to_unknown() throws {
        let data = try mutatedFixture(tiresFinding) { $0["agent_id"] = "agent-fi-cost" }
        let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
        XCTAssertEqual(finding.agentId, .unknown)
        XCTAssertTrue(finding.carriesUnknownIdentity)
    }

    func test_unknown_severity_decodes_to_unknown_and_renders_verbatim() throws {
        let data = try mutatedFixture(tiresFinding) { $0["severity"] = "p0_plus" }
        let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
        XCTAssertEqual(finding.severity, .unknown)
        // The phone can't tell whether a new band is safety-critical, so it keeps the
        // P0 guarantee: headline and detail render in full.
        XCTAssertTrue(finding.severity.requiresVerbatimRendering)
    }

    func test_unknown_confidence_decodes_to_unknown() throws {
        let data = try mutatedFixture(tiresFinding) { $0["confidence"] = "very_high" }
        let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
        XCTAssertEqual(finding.confidence, .unknown)
    }

    func test_unknown_evidence_provenance_decodes_to_unknown_and_never_reads_as_live() throws {
        let data = try mutatedFixture(tiresFinding) { obj in
            var evidence = obj["evidence"] as? [[String: Any]] ?? []
            evidence[0]["provenance"] = "inferred"
            obj["evidence"] = evidence
        }
        let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
        XCTAssertEqual(finding.evidence[0].provenance, .unknown)

        let live = AVXEvidenceChips.provenanceLabel(.live)
        for p in AvxProvenance.allCases where p != .live {
            XCTAssertNotEqual(AVXEvidenceChips.provenanceLabel(p), live, "\(p) must not read as live")
            XCTAssertNotEqual(AVXEvidenceChips.provenanceIcon(p), AVXEvidenceChips.provenanceIcon(.live),
                              "\(p) must not use the live checkmark")
            XCTAssertNotEqual(AVXEvidenceChips.provenanceColor(p), AVXEvidenceChips.provenanceColor(.live),
                              "\(p) must not be green")
        }
    }

    func test_unknown_action_kind_decodes_to_unknown() throws {
        let data = try mutatedFixture(bookVisitAction) { $0["action_kind"] = "fleet_reassign_vehicle" }
        let action = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertEqual(action.actionKind, .unknown)
        XCTAssertTrue(action.carriesUnknownIdentity)
    }

    func test_unknown_target_system_decodes_to_unknown() throws {
        let data = try mutatedFixture(bookVisitAction) { $0["target_system"] = "fleet-console" }
        let action = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertEqual(action.targetSystem, .unknown)
        XCTAssertTrue(action.carriesUnknownIdentity)
    }

    /// Replaces the old strict-decoding test. An unknown status decodes to its own
    /// `.unknown` case, never to one of the eight contract statuses, so the
    /// mislabelling the strict decoder guarded against still can't happen.
    func test_unknown_action_status_decodes_to_unknown_not_a_known_status() throws {
        let data = try mutatedFixture(bookVisitAction) { $0["status"] = "quantum_superposition" }
        let action = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertEqual(action.status, .unknown)
        XCTAssertTrue(action.carriesUnknownIdentity)
    }

    func test_unknown_audit_trail_status_decodes_to_unknown() throws {
        let data = try mutatedFixture("action_failed_5xx_exhausted_addendum_d5_valid.json") { obj in
            var trail = obj["audit_trail"] as? [[String: Any]] ?? []
            trail[1]["to_status"] = "escalated"
            obj["audit_trail"] = trail
        }
        let action = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertEqual(action.auditTrail[1].toStatus, .unknown)
        XCTAssertEqual(action.status, .failed, "the record's own status is untouched")
    }

    func test_unknown_failure_kind_decodes_to_unknown() throws {
        let data = try mutatedFixture("action_failed_5xx_exhausted_addendum_d5_valid.json") { obj in
            var trail = obj["audit_trail"] as? [[String: Any]] ?? []
            trail[1]["failure_kind"] = "executor_quota_exceeded"
            obj["audit_trail"] = trail
        }
        let action = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertEqual(action.auditTrail[1].failureKind, .unknown)
    }

    /// Known values keep decoding to themselves: the fallback only catches what the
    /// enum lacks. Covers every enum the fallback was added to.
    func test_every_known_raw_value_still_decodes_to_itself() throws {
        func roundTrip<E: RawRepresentable & Decodable & CaseIterable & Equatable>(
            _ type: E.Type
        ) throws where E.RawValue == String {
            for value in E.allCases {
                let json = try JSONSerialization.data(withJSONObject: [value.rawValue])
                let decoded = try JSONDecoder().decode([E].self, from: json)
                XCTAssertEqual(decoded, [value], "\(E.self).\(value.rawValue)")
            }
        }
        try roundTrip(AvxActionStatus.self)
        try roundTrip(AvxTargetSystem.self)
        try roundTrip(AvxActionKind.self)
        try roundTrip(AvxSeverity.self)
        try roundTrip(AvxConfidence.self)
        try roundTrip(AvxAgentId.self)
        try roundTrip(AvxProvenance.self)
        try roundTrip(AvxFailureKind.self)
    }

    // MARK: Lists: one bad record never hides the others

    private func findingObject(_ mutate: (inout [String: Any]) -> Void = { _ in }) throws -> [String: Any] {
        let data = try mutatedFixture(tiresFinding, mutate)
        return try JSONSerialization.jsonObject(with: data) as? [String: Any] ?? [:]
    }

    /// A Finding carrying an FI agent id (AVX contract v2.5, D13) sits beside a normal
    /// one. Both decode; the FI one is `.unknown`, labelled, and nothing is skipped.
    func test_findings_me_with_an_fi_finding_keeps_every_finding() throws {
        let normal = try findingObject()
        let fi = try findingObject {
            $0["finding_id"] = "FIND-fi-0001"
            $0["agent_id"] = "agent-fi-cost"
            $0["finding_kind"] = "fleet.cost_per_mile"
        }
        let body = try JSONSerialization.data(withJSONObject: [
            "findings": [normal, fi], "standings": ["fleet_driver"],
        ] as [String: Any])
        let decoded = try JSONDecoder().decode(VSAClient.MyFindingsResponse.self, from: body)
        XCTAssertEqual(decoded.findings.count, 2)
        XCTAssertEqual(decoded.skippedFindings, 0)
        XCTAssertEqual(decoded.findings[1].agentId, .unknown)
        XCTAssertEqual(decoded.findings[1].findingKind, .unknown)
    }

    /// A Finding malformed some other way (a required field missing) drops itself and
    /// is counted; the records on either side survive. A null element counts too.
    func test_one_malformed_finding_is_skipped_and_counted_not_fatal() throws {
        let first = try findingObject { $0["finding_id"] = "FIND-first" }
        let broken = try findingObject { $0.removeValue(forKey: "headline") }
        let last = try findingObject { $0["finding_id"] = "FIND-last" }
        let body = try JSONSerialization.data(withJSONObject: [
            "findings": [first, broken, NSNull(), last], "standings": ["owner"],
        ] as [String: Any])
        let decoded = try JSONDecoder().decode(VSAClient.MyFindingsResponse.self, from: body)
        XCTAssertEqual(decoded.findings.map(\.findingId), ["FIND-first", "FIND-last"])
        XCTAssertEqual(decoded.skippedFindings, 2)
    }

    /// The envelope stays strict: lenient records must not turn a missing `standings`
    /// into "no standing" (see `MyFindingsResponse.standings`).
    func test_findings_me_without_standings_still_fails() throws {
        let body = try JSONSerialization.data(withJSONObject: ["findings": [try findingObject()]])
        XCTAssertThrowsError(try JSONDecoder().decode(VSAClient.MyFindingsResponse.self, from: body))
    }

    func test_one_malformed_action_is_skipped_and_counted_not_fatal() throws {
        func actionObject(_ mutate: (inout [String: Any]) -> Void) throws -> [String: Any] {
            let data = try mutatedFixture(bookVisitAction, mutate)
            return try JSONSerialization.jsonObject(with: data) as? [String: Any] ?? [:]
        }
        let good = try actionObject { $0["action_id"] = "ACT-good" }
        let fiKind = try actionObject {
            $0["action_id"] = "ACT-fi"
            $0["action_kind"] = "fleet_reassign_vehicle"
        }
        let broken = try actionObject { $0.removeValue(forKey: "status") }
        let body = try JSONSerialization.data(withJSONObject: ["actions": [good, broken, fiKind]])
        let decoded = try JSONDecoder().decode(VSAClient.ActionsOwnerResponse.self, from: body)
        XCTAssertEqual(decoded.actions.map(\.actionId), ["ACT-good", "ACT-fi"])
        XCTAssertEqual(decoded.actions[1].actionKind, .unknown)
        XCTAssertEqual(decoded.skippedActions, 1)
    }

    // MARK: `.unknown` never reaches AVX

    func test_approve_request_refuses_to_encode_an_unknown_target_or_kind() throws {
        let unknownTarget = VSAClient.ApproveFindingRequest(
            targetSystem: .unknown, actionKind: .acknowledgeOnly, parameters: .object([:]))
        XCTAssertThrowsError(try JSONEncoder().encode(unknownTarget))

        let unknownKind = VSAClient.ApproveFindingRequest(
            targetSystem: .none, actionKind: .unknown, parameters: .object([:]))
        XCTAssertThrowsError(try JSONEncoder().encode(unknownKind))

        // Positive control: a known pair still encodes.
        let ok = VSAClient.ApproveFindingRequest(
            targetSystem: .none, actionKind: .acknowledgeOnly, parameters: .object([:]))
        XCTAssertNoThrow(try JSONEncoder().encode(ok))
    }

    // MARK: Screens: an unknown record is labelled and read-only

    /// The approve picker offers exactly the five owner-selectable targets: never the
    /// inbound `ios-owner`, never `.unknown` (security review cycle 1, S2).
    func test_approve_picker_targets_are_exactly_the_five_owner_selectable_values() {
        XCTAssertEqual(AvxTargetSystem.ownerSelectableTargets,
                       [.dms, .vehicleCommand, .retail, .chat, .none])
    }

    func test_finding_card_with_unknown_identity_is_read_only() throws {
        // Attention severity would normally offer Approve and Dismiss.
        let known = try JSONDecoder().decode(AvxFinding.self, from: mutatedFixture(tiresFinding) {
            $0["severity"] = "attention"
        })
        XCTAssertTrue(AVXFindingCard(finding: known, theme: TenantTheme.fallback).offersActions,
                      "positive control: a known attention finding offers actions")

        let mutations: [(String, (inout [String: Any]) -> Void)] = [
            ("agent_id", { $0["agent_id"] = "agent-fi-cost" }),
            ("finding_kind", { $0["finding_kind"] = "fleet.cost_per_mile" }),
            ("severity", { $0["severity"] = "p0_plus" }),
        ]
        for (field, mutate) in mutations {
            let data = try mutatedFixture(tiresFinding) { obj in
                obj["severity"] = "attention"
                mutate(&obj)
            }
            let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
            let card = AVXFindingCard(finding: finding, theme: TenantTheme.fallback)
            XCTAssertFalse(card.offersActions, "unknown \(field) must not offer Approve/Dismiss")
            XCTAssertFalse(finding.headline.isEmpty, "unknown \(field): the record keeps its headline")
        }
    }

    /// An unknown severity keeps the P0 rendering guarantee on the card itself: the
    /// detail line shows even when it repeats the headline (a non-verbatim card hides
    /// it), and it carries no line limit.
    func test_unknown_severity_card_renders_detail_verbatim() throws {
        let data = try mutatedFixture(tiresFinding) {
            $0["severity"] = "p0_plus"
            $0["detail"] = $0["headline"]
        }
        let finding = try JSONDecoder().decode(AvxFinding.self, from: data)
        let card = AVXFindingCard(finding: finding, theme: TenantTheme.fallback)
        XCTAssertTrue(card.showsDetail, "unknown severity must not hide a duplicate detail")
        XCTAssertNil(card.detailLineLimit)

        // Positive control: a known non-P0 severity hides the duplicate.
        let routine = try JSONDecoder().decode(AvxFinding.self, from: mutatedFixture(tiresFinding) {
            $0["severity"] = "routine"
            $0["detail"] = $0["headline"]
        })
        XCTAssertFalse(AVXFindingCard(finding: routine, theme: TenantTheme.fallback).showsDetail)
    }

    func test_owner_proposal_card_with_unknown_kind_offers_no_decision() throws {
        let known = try JSONDecoder().decode(
            AvxAction.self, from: loadFixture("action_ios_owner_acknowledge_valid.json"))
        // Make it pending so the decision row would normally show.
        let pending = known.withStatus(.pendingExecution)
        XCTAssertTrue(AVXIosOwnerActionCard(action: pending, theme: TenantTheme.fallback).offersDecision,
                      "positive control: a known pending proposal offers Approve/Decline")

        let data = try mutatedFixture("action_ios_owner_acknowledge_valid.json") {
            $0["status"] = "pending_execution"
            $0["action_kind"] = "fleet_reassign_vehicle"
        }
        let unknownKind = try JSONDecoder().decode(AvxAction.self, from: data)
        XCTAssertFalse(AVXIosOwnerActionCard(action: unknownKind, theme: TenantTheme.fallback).offersDecision)
    }
}
