import XCTest
@testable import MeridianMotorsCompanion

// MARK: - HazardReportedBadgeTests
//
// "Hazard reported" badge state (spec 2026-12-12-hazard-window-widen, Decision 5).
// A `_platform_safety_directive` assistant line sets
// `VoiceSessionViewModel.hazardReportStands` when the current grade is P2, P3 or
// none; the next `classification` frame or a session reset clears it. The drawer
// shows "Hazard reported" instead of a P2/P3 (or empty) badge while it stands.
//
// Mutation evidence:
//   M1 set on any directive (drop the P2/P3 guard) →
//      test_directive_after_P0_does_not_set / _after_P1_ FAIL.
//   M2 never clear on classification →
//      test_classification_frame_clears / test_P0_frame_after_report_clears FAIL.
//   M3 drawer ignores the flag →
//      test_display_decision_* FAIL.
//   M4 set only after the priming return → survives: the directive line itself
//      ends priming suppression (sets hasSeenFirstUserTurn) before that return,
//      so the return never fires for a directive. Guarded by
//      test_directive_before_first_user_turn_sets.

final class HazardReportedBadgeTests: XCTestCase {

    private let directive = "Pull over when it's safe, turn off the engine and get out."

    // MARK: - Set

    @MainActor
    func test_directive_after_P2_sets() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P2", source: "classifier", category: nil))
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
        XCTAssertEqual(vm.latestClassification, "P2", "grade itself is unchanged (display only)")
    }

    @MainActor
    func test_directive_after_P3_sets() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P3", source: "classifier", category: nil))
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
    }

    @MainActor
    func test_directive_with_no_grade_sets() async {
        let vm = await startedVM()
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
        XCTAssertNil(vm.latestClassification)
    }

    @MainActor
    func test_directive_before_first_user_turn_sets() async {
        let vm = makeVM()
        XCTAssertFalse(vm.hazardReportStands, "false by default")
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands, "a directive before the first user turn still counts")
    }

    @MainActor
    func test_directive_after_P0_does_not_set() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P0", source: "classifier", category: nil))
        await sendDirective(vm)
        XCTAssertFalse(vm.hazardReportStands)
    }

    @MainActor
    func test_directive_after_P1_does_not_set() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P1", source: "driver-confirmed", category: "fire"))
        await sendDirective(vm)
        XCTAssertFalse(vm.hazardReportStands)
    }

    @MainActor
    func test_non_directive_assistant_line_does_not_change() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P2", source: "classifier", category: nil))
        await vm.handle(event: .transcript(role: "assistant", text: "Your tire pressure is low.", isFinal: true))
        XCTAssertFalse(vm.hazardReportStands, "an ordinary assistant line does not set it")

        await sendDirective(vm)
        await vm.handle(event: .transcript(role: "assistant", text: "I'm here if you need me.", isFinal: true))
        XCTAssertTrue(vm.hazardReportStands, "an ordinary assistant line does not clear it")
    }

    // MARK: - Clear

    @MainActor
    func test_classification_frame_clears() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P2", source: "classifier", category: nil))
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
        await vm.handle(event: .classification("P2", source: "classifier", category: nil))
        XCTAssertFalse(vm.hazardReportStands, "re-sent grade on withdrawal clears the hazard state")
    }

    @MainActor
    func test_P0_frame_after_report_clears() async {
        let vm = await startedVM()
        await vm.handle(event: .classification("P2", source: "classifier", category: nil))
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
        await vm.handle(event: .classification("P0", source: "driver-confirmed", category: "fire"))
        XCTAssertFalse(vm.hazardReportStands, "a P0 frame replaces the hazard state")
        XCTAssertEqual(vm.latestClassification, "P0")
    }

    @MainActor
    func test_session_reset_clears() async {
        let vm = await startedVM()
        await sendDirective(vm)
        XCTAssertTrue(vm.hazardReportStands)
        vm.resetDemoState()
        XCTAssertFalse(vm.hazardReportStands)
    }

    // MARK: - Display decision

    func test_display_decision_shows_hazard_for_none_P2_P3_when_standing() {
        for grade in [nil, "P2", "P3"] as [String?] {
            XCTAssertTrue(
                VoiceReasoningDrawer.showsHazardReported(hazardReportStands: true, classification: grade),
                "grade \(grade ?? "nil") with a standing report shows Hazard reported"
            )
        }
    }

    func test_display_decision_keeps_P0_P1_badge() {
        for grade in ["P0", "P1"] {
            XCTAssertFalse(
                VoiceReasoningDrawer.showsHazardReported(hazardReportStands: true, classification: grade),
                "\(grade) keeps its own badge"
            )
        }
    }

    func test_display_decision_hidden_when_no_report() {
        for grade in [nil, "P0", "P1", "P2", "P3"] as [String?] {
            XCTAssertFalse(
                VoiceReasoningDrawer.showsHazardReported(hazardReportStands: false, classification: grade),
                "no standing report → normal header for \(grade ?? "nil")"
            )
        }
    }

    // MARK: - Helpers

    @MainActor
    private func makeVM() -> VoiceSessionViewModel {
        VoiceSessionViewModel(tenantId: "test-tenant", vin: "1FMCU0F70TEST0001", jwtProvider: { nil })
    }

    /// A VM past priming suppression (the driver has spoken once).
    @MainActor
    private func startedVM() async -> VoiceSessionViewModel {
        let vm = makeVM()
        await vm.handle(event: .transcript(role: "user", text: "Something smells like smoke.", isFinal: true))
        return vm
    }

    @MainActor
    private func sendDirective(_ vm: VoiceSessionViewModel) async {
        await vm.handle(event: .transcript(role: "assistant", text: directive, isFinal: true,
                                           isSynthetic: false, isSafetyDirective: true))
    }
}
