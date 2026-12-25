import AVFoundation
import XCTest
@testable import MeridianMotorsCompanion

// MARK: - SafetyDirectiveDisplayTests
//
// Tests for the safety-directive duplicate-suppression feature introduced in
// spec 2026-11-11-ios-p0-safety-directive-duplicate.
//
// Two groups within the class:
//   A) Unit tests on the pure static function `stripSafetyDirectivePrefix`.
//   B) Integration tests exercising `vm.handle(event: .transcript(...))`.
//
// Safety-critical invariant (enforced by test_safety_bubble_rendered_once_text_verbatim):
//   The safety bubble's text MUST reach the transcript array verbatim.  Any code
//   path that modifies the safety-bubble entry is a regression.

// MARK: - Helper

/// Minimal VM factory for safety-directive display tests.  Uses the same
/// `FakeSpeechSynthesizer` defined in ProactiveP0Tests.swift (internal to the
/// test module, so accessible here without redeclaration).
@MainActor
private func makeVM() -> VoiceSessionViewModel {
    VoiceSessionViewModel(
        tenantId: "cms",
        vin: "VIN-TEST",
        vehicleId: "VEH-TEST",
        driverId: "DRV-TEST",
        jwtProvider: { nil },
        synthesizer: FakeSpeechSynthesizer()
    )
}

// MARK: - SafetyDirectiveDisplayTests

final class SafetyDirectiveDisplayTests: XCTestCase {

    // Reusable directive text (matches the actual P0 directive in the issue report).
    private let directive =
        "Marcus, this is an emergency — stop the vehicle, turn it off, " +
        "get out, move away from it, and call 9-1-1."

    // MARK: A — Unit tests on stripSafetyDirectivePrefix

    // MARK: A.1 — Exact match → empty remainder

    func test_exact_match_returns_empty_remainder() {
        let dir = "Marcus, this is an emergency — stop the vehicle."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: dir,
            directive: dir
        )
        // Mutation: if the hasPrefix branch is replaced with an equality check that
        // returns .unchanged, this assertion fails (result is .unchanged, not .strippedRemainder).
        guard case .strippedRemainder(let rest) = result else {
            return XCTFail("Expected .strippedRemainder for exact match, got \(result)")
        }
        XCTAssertTrue(
            rest.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
            "Exact-match remainder should be empty after trimming. Got: \"\(rest)\""
        )
    }

    // MARK: A.2 — Directive + extra text → extra is returned as remainder

    func test_directive_plus_extra_text_returns_extra_as_remainder() {
        let dir  = "Marcus, stop the vehicle."
        let text = "Marcus, stop the vehicle. You should also call 9-1-1."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: text,
            directive: dir
        )
        guard case .strippedRemainder(let rest) = result else {
            return XCTFail("Expected .strippedRemainder, got \(result)")
        }
        // Mutation: if the stripped remainder is replaced with the original `text`,
        // the XCTAssertFalse below fails (rest would start with the directive).
        XCTAssertFalse(
            rest.hasPrefix("Marcus, stop"),
            "Remainder must not start with the directive. Got: \"\(rest)\""
        )
        XCTAssertTrue(
            rest.contains("call"),
            "Remainder should contain the text that follows the directive. Got: \"\(rest)\""
        )
    }

    // MARK: A.3 — Punctuation differences (em dash vs colon; hyphenated vs plain) still strip

    func test_punctuation_difference_still_strips() {
        // The safety bubble uses an em dash; the model's narration uses a colon.
        // "nine-one-one" in both: hyphens → spaces in normalisation → still match.
        let dir  = "Marcus, this is an emergency — stop the vehicle and call nine-one-one."
        let text = "Marcus, this is an emergency: stop the vehicle and call nine-one-one. Stay calm."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: text,
            directive: dir
        )
        // Mutation: if normalisation is removed (raw string comparison), this test
        // fails because "—" ≠ ":" and the prefix check returns .unchanged.
        guard case .strippedRemainder(let rest) = result else {
            return XCTFail(
                "Punctuation-tolerant normalisation should strip despite em-dash vs colon. "
                + "Got: \(result)"
            )
        }
        XCTAssertTrue(
            rest.contains("Stay calm"),
            "Remainder must contain the text after the directive. Got: \"\(rest)\""
        )
    }

    // MARK: A.4 — Case difference still strips

    func test_case_difference_still_strips() {
        let dir  = "MARCUS, STOP THE VEHICLE."
        let text = "Marcus, stop the vehicle. You are safe."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: text,
            directive: dir
        )
        // Mutation: if the lowercasing step is removed, this test fails (MARCUS ≠ Marcus).
        guard case .strippedRemainder(_) = result else {
            return XCTFail("Case-insensitive normalisation should strip. Got: \(result)")
        }
    }

    // MARK: A.5 — Extra whitespace still strips

    func test_extra_whitespace_still_strips() {
        let dir  = "Marcus,  stop  the  vehicle."  // double spaces
        let text = "Marcus, stop the vehicle. Stay calm."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: text,
            directive: dir
        )
        // Mutation: if the whitespace-collapse step is removed, the double spaces in
        // `directive` produce a different normalised form and the check returns .unchanged.
        guard case .strippedRemainder(let rest) = result else {
            return XCTFail(
                "Whitespace-collapsing normalisation should strip despite extra spaces. "
                + "Got: \(result)"
            )
        }
        XCTAssertTrue(rest.contains("Stay calm"))
    }

    // MARK: A.6 — Proper prefix is suppressed

    func test_proper_prefix_partial_is_suppressed() {
        let dir     = "Marcus, this is an emergency — stop the vehicle, turn it off."
        let partial = "Marcus, this is an emergency — stop"
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: partial,
            directive: dir
        )
        // Mutation: if .suppressAsPartial is replaced with .unchanged, this test fails
        // (the partial would be rendered instead of held).
        XCTAssertEqual(
            result,
            .suppressAsPartial,
            "A proper prefix of the directive should be suppressed (held). Got: \(result)"
        )
    }

    // MARK: A.7 — Divergent partial returns unchanged

    func test_divergent_partial_returns_unchanged() {
        let dir       = "Marcus, this is an emergency — stop the vehicle."
        let divergent = "Marcus, it is a beautiful day."
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: divergent,
            directive: dir
        )
        // Mutation: if the divergence check is dropped and all assistant text is
        // suppressed, this test fails (result would not be .unchanged).
        XCTAssertEqual(
            result,
            .unchanged,
            "A divergent text must pass through unchanged. Got: \(result)"
        )
    }

    // MARK: A.8 — Empty text

    func test_empty_text_returns_unchanged() {
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: "",
            directive: "Marcus, stop the vehicle."
        )
        // Mutation: if the empty-guard is removed, an empty normText may accidentally
        // match as a proper prefix and return .suppressAsPartial.
        XCTAssertEqual(result, .unchanged, "Empty text must return .unchanged. Got: \(result)")
    }

    // MARK: A.9 — Empty directive

    func test_empty_directive_returns_unchanged() {
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: "Marcus, stop the vehicle.",
            directive: ""
        )
        // Mutation: if the directive-empty guard is removed, an empty normDirective
        // would cause every text to match (hasPrefix("") is always true).
        XCTAssertEqual(result, .unchanged, "Empty directive must return .unchanged. Got: \(result)")
    }

    // MARK: A.10 — Whitespace-only remainder is detected

    func test_empty_remainder_detected_for_whitespace_only_tail() {
        let dir  = "Marcus, stop the vehicle!"
        let text = "Marcus, stop the vehicle!   "   // trailing spaces only
        let result = VoiceSessionViewModel.stripSafetyDirectivePrefix(
            fromText: text,
            directive: dir
        )
        guard case .strippedRemainder(let rest) = result else {
            return XCTFail("Expected .strippedRemainder. Got: \(result)")
        }
        // Mutation: if the caller's `trimmingCharacters` check is removed, the
        // whitespace-only rest would be passed to appendTranscript instead of dropped.
        XCTAssertTrue(
            rest.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
            "Whitespace-only tail should be an empty remainder after trimming. Got: \"\(rest)\""
        )
    }

    // MARK: B — Integration tests via vm.handle(event:)

    // MARK: B.1 — Safety bubble rendered once, text verbatim (safety-critical invariant)

    @MainActor
    func test_safety_bubble_rendered_once_text_verbatim() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(
            assistantEntries.count, 1,
            "Exactly one assistant entry must exist after the safety bubble."
        )
        // Mutation: if the fix code path writes to the safety-bubble entry (e.g. trims
        // its text), this verbatim check fails — proving the bubble is never modified.
        XCTAssertEqual(
            assistantEntries.first?.text,
            directive,
            "Safety bubble text must be byte-for-byte verbatim. Any modification is a safety regression."
        )
    }

    // MARK: B.2 — Duplicate assistant transcript in the same turn is dropped whole

    @MainActor
    func test_duplicate_assistant_transcript_in_same_turn_is_dropped_whole() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        // Mutation: if the suppression code is removed, appendTranscript runs for the
        // duplicate; either a second bubble appears or the dedup path mutates the first.
        // Either way the safety-bubble verbatim assertion catches it.
        XCTAssertEqual(
            assistantEntries.count, 1,
            "Directive repeated verbatim must not add a second transcript entry. Got \(assistantEntries.count)."
        )
        XCTAssertEqual(
            assistantEntries.first?.text,
            directive,
            "Safety bubble text must remain verbatim after the duplicate is suppressed."
        )
    }

    // MARK: B.3 — Transcript with remainder renders only the remainder

    @MainActor
    func test_assistant_transcript_with_remainder_renders_only_the_remainder() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        let textWithExtra = directive + " You should also call for help."
        await vm.handle(event: .transcript(
            role: "assistant", text: textWithExtra, isFinal: true, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(
            assistantEntries.count, 2,
            "Safety bubble + stripped remainder must yield two entries. Got \(assistantEntries.count)."
        )
        guard assistantEntries.count == 2 else { return }
        XCTAssertEqual(
            assistantEntries[0].text,
            directive,
            "First entry must be the verbatim safety bubble."
        )
        // Mutation: if the directive is NOT stripped from the remainder, the second
        // entry contains the full repeated directive instead of just the extra text.
        XCTAssertFalse(
            assistantEntries[1].text.hasPrefix("Marcus, this is an emergency"),
            "Second entry must NOT start with the directive. Got: \"\(assistantEntries[1].text)\""
        )
        XCTAssertTrue(
            assistantEntries[1].text.contains("You should also call for help"),
            "Second entry must contain the extra text. Got: \"\(assistantEntries[1].text)\""
        )
    }

    // MARK: B.4 — Streaming partials: holds proper-prefix, strips full match, renders remainder

    @MainActor
    func test_streaming_partials_build_the_directive_then_extra() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))

        // Partial 1: a strict prefix of the directive — must be suppressed (held).
        let partial1 = "Marcus, this is an emergency — stop the vehicle, turn it off,"
        await vm.handle(event: .transcript(
            role: "assistant", text: partial1, isFinal: false, isSafetyDirective: false
        ))
        XCTAssertEqual(
            vm.transcript.filter { $0.role == "assistant" }.count, 1,
            "Partial prefix of directive must be suppressed. Still 1 entry."
        )

        // Partial 2: equals the full directive (no extra text) — stripped, empty remainder, dropped.
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: false, isSafetyDirective: false
        ))
        XCTAssertEqual(
            vm.transcript.filter { $0.role == "assistant" }.count, 1,
            "Full directive with no remainder must be dropped. Still 1 entry."
        )

        // Partial 3: directive + extra content (isFinal=false) — remainder is rendered.
        let partial3 = directive + " You should also stay calm."
        await vm.handle(event: .transcript(
            role: "assistant", text: partial3, isFinal: false, isSafetyDirective: false
        ))
        let countAfterPartial3 = vm.transcript.filter { $0.role == "assistant" }.count
        XCTAssertEqual(
            countAfterPartial3, 2,
            "Directive + remainder must add a second entry. Got \(countAfterPartial3)."
        )

        // Final partial: directive + longer content (isFinal=true) — remainder updated.
        let partial4 = directive + " You should also stay calm and call for help."
        await vm.handle(event: .transcript(
            role: "assistant", text: partial4, isFinal: true, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(assistantEntries.count, 2,
            "After the final partial we still expect 2 entries.")
        guard assistantEntries.count == 2 else { return }
        XCTAssertEqual(
            assistantEntries[0].text,
            directive,
            "Safety bubble must remain verbatim throughout the streaming sequence."
        )
        // Mutation: if partials are not suppressed before the full directive arrives,
        // the second entry would start with the directive text, not just the remainder.
        XCTAssertFalse(
            assistantEntries[1].text.hasPrefix("Marcus"),
            "Second entry must contain only the stripped remainder, not the directive."
        )
        XCTAssertTrue(
            assistantEntries[1].isFinal,
            "Second entry must be marked final after the isFinal=true event."
        )
    }

    // MARK: B.5 — User turn clears the scope; subsequent assistant transcripts pass through

    @MainActor
    func test_user_turn_clears_the_scope() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        await vm.handle(event: .transcript(
            role: "user", text: "OK, I understand.", isFinal: true
        ))
        // A subsequent assistant transcript that starts with the directive text —
        // it must NOT be stripped because we're in a new turn.
        let nextTurnText = directive + " Reminder: please get out of the vehicle."
        await vm.handle(event: .transcript(
            role: "assistant", text: nextTurnText, isFinal: true, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        // Mutation: if the user-final clear is removed, the second turn's directive-
        // prefixed assistant text would be stripped, leaving only the suffix.
        let lastText = assistantEntries.last?.text ?? ""
        XCTAssertTrue(
            lastText.hasPrefix("Marcus"),
            "After user clears the scope, next assistant transcript must pass through unchanged. "
            + "Got: \"\(lastText)\""
        )
    }

    // MARK: B.6 — No safety bubble before: assistant transcripts are untouched

    @MainActor
    func test_assistant_transcript_with_no_safety_bubble_before_is_untouched() async {
        let vm = makeVM()
        // Seed a user turn first so the priming guard doesn't fire.
        await vm.handle(event: .transcript(
            role: "user", text: "Hello.", isFinal: true
        ))
        let normalText = directive + " Extra text."
        await vm.handle(event: .transcript(
            role: "assistant", text: normalText, isFinal: true, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        // Mutation: if currentTurnSafetyDirective is somehow set without a safety bubble,
        // this transcript would be incorrectly stripped.
        XCTAssertEqual(
            assistantEntries.last?.text,
            normalText,
            "Without a preceding safety bubble, the assistant transcript must pass through unchanged."
        )
    }

    // MARK: B.7 — Divergent partial is not held

    @MainActor
    func test_partial_that_diverges_is_not_held() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        let divergent = "Marcus, it is a beautiful day outside."
        await vm.handle(event: .transcript(
            role: "assistant", text: divergent, isFinal: false, isSafetyDirective: false
        ))
        let assistantEntries = vm.transcript.filter { $0.role == "assistant" }
        // Mutation: if divergent text is treated as a suppressible partial (all assistant
        // text suppressed after a safety bubble), this test fails because the transcript
        // would still have 1 entry instead of 2.
        XCTAssertEqual(
            assistantEntries.count, 2,
            "A divergent partial must not be held/suppressed; it should be rendered. "
            + "Got \(assistantEntries.count) assistant entries."
        )
        XCTAssertEqual(
            assistantEntries.last?.text,
            divergent,
            "Divergent text must appear verbatim in the transcript."
        )
    }

    // MARK: C — The directive is its own bubble (AVX issue 2026-12-15-p0-directive-appended-to-earlier-bubble)

    /// Nova left its previous reply without a final transcript ("turn-watchdog … no is_final from Nova" in the
    /// runtime log on 2026-12-15), so that bubble was still open when the P0 directive arrived, and the directive
    /// was concatenated onto it.
    @MainActor
    func test_directive_after_an_unfinished_reply_gets_its_own_bubble() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(role: "user", text: "Is anything wrong?", isFinal: true))
        await vm.handle(event: .transcript(role: "assistant", text: "Your car has one fault code.", isFinal: false))
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        let assistant = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(assistant.map(\.text), ["Your car has one fault code.", directive])
        XCTAssertEqual(assistant.map(\.isFinal), [true, true], "the unfinished reply is closed as it stood")
    }

    @MainActor
    func test_directive_after_a_finished_reply_still_gets_its_own_bubble() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(role: "user", text: "Hi.", isFinal: true))
        await vm.handle(event: .transcript(role: "assistant", text: "Hello.", isFinal: true))
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        XCTAssertEqual(vm.transcript.filter { $0.role == "assistant" }.map(\.text), ["Hello.", directive])
    }

    @MainActor
    func test_model_reply_after_the_directive_does_not_join_the_directive_bubble() async {
        let vm = makeVM()
        await vm.handle(event: .transcript(role: "user", text: "Hi.", isFinal: true))
        await vm.handle(event: .transcript(role: "assistant", text: "Partial", isFinal: false))
        await vm.handle(event: .transcript(
            role: "assistant", text: directive, isFinal: true, isSafetyDirective: true
        ))
        await vm.handle(event: .transcript(role: "assistant", text: "Help is on the way.", isFinal: false))
        let assistant = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(assistant.map(\.text), ["Partial", directive, "Help is on the way."])
    }
}
