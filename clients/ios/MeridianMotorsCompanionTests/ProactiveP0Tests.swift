import XCTest
import AVFoundation
@testable import MeridianMotorsCompanion

// MARK: - ProactiveP0SpeakTests
//
// Tests for the `platform.speak` handling in VoiceSessionViewModel.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — platform.speak)
//
// Test strategy: inject `FakeSpeechSynthesizer` so the real `handle(.platformSpeak)`
// code path runs — utterance is built, `synthesizerIsSpeaking` is set — without
// starting audio hardware. The fake records the `AVSpeechUtterance`. Tests assert:
//   1. `utterance.speechString == text` (exact wire string, not a different literal).
//   2. `synthesizerIsSpeaking == true` immediately after `handle`, before finish.
//   3. `synthesizerIsSpeaking == false` after `proactiveSpeakDidFinish`.
//   4. Dedup: same text spoken at most once per session.
//
// Mutation evidence (each mutant MUST be run and caught before marking W5 closed):
//   M1. Remove `spokenTextsThisSession.contains(text)` guard →
//       test_platformSpeak_spoken_once_per_text_per_session FAILS (count=2).
//   M2. Build utterance with `"WRONG DIRECTIVE"` instead of `text` →
//       test_platformSpeak_utterance_string_equals_event_text FAILS (string mismatch).
//   M_mute. Remove `synthesizerIsSpeaking = true` before `speak()` →
//       test_mic_is_muted_while_speaking FAILS (synthesizerIsSpeaking==false).
//   M_unmute. Remove `synthesizerIsSpeaking = false` in `proactiveSpeakDidFinish` →
//       test_mic_is_unmuted_after_synthesis_finishes FAILS.

final class ProactiveP0SpeakTests: XCTestCase {

    // MARK: - Dedup: same text spoken at most once per session (M1 guard)

    @MainActor
    func test_platformSpeak_spoken_once_per_text_per_session() async {
        let (vm, fake) = makeVMWithFakeSynth()

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))
        await vm.handle(event: .platformSpeak(text: "Stop driving now."))

        XCTAssertEqual(
            fake.capturedUtterances.count, 1,
            "platform.speak MUST be spoken at most once per text per session. " +
            "Mutation M1: removing the dedup guard would yield count=2 and fail here."
        )
    }

    // MARK: - Utterance string equals event text exactly (M2 guard)

    @MainActor
    func test_platformSpeak_utterance_string_equals_event_text() async {
        let (vm, fake) = makeVMWithFakeSynth()

        let directive = "Stop driving immediately and safely pull over."
        await vm.handle(event: .platformSpeak(text: directive))

        XCTAssertEqual(
            fake.capturedUtterances.first?.speechString, directive,
            "AVSpeechUtterance MUST be built with the exact `text` field from the event — " +
            "not a hardcoded or different string. " +
            "Mutation M2: building utterance with a different literal fails here."
        )
    }

    // MARK: - Mic is muted while speaking (M_mute guard)

    @MainActor
    func test_mic_is_muted_while_speaking() async {
        let (vm, fake) = makeVMWithFakeSynth()
        _ = fake   // suppress unused-variable warning; fake suppresses audio

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))

        // After `speak()` is called but before the delegate fires (FakeSpeechSynthesizer
        // never calls the delegate), `synthesizerIsSpeaking` MUST be true so the uplink
        // mic stays muted for the full utterance duration.
        XCTAssertTrue(
            vm.synthesizerIsSpeaking,
            "synthesizerIsSpeaking MUST be true immediately after speak() so the uplink " +
            "mic stays muted. Mutation M_mute: omitting `synthesizerIsSpeaking = true` " +
            "would leave it false and fail here."
        )
    }

    // MARK: - Mic is unmuted after synthesis finishes (M_unmute guard)

    @MainActor
    func test_mic_is_unmuted_after_synthesis_finishes() async {
        let (vm, fake) = makeVMWithFakeSynth()
        _ = fake

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))
        XCTAssertTrue(vm.synthesizerIsSpeaking,
            "Precondition: mic must be muted before finish.")

        // Simulate synthesis completion (the _SpeechDelegateShim calls this when
        // AVSpeechSynthesizer fires didFinish; FakeSpeechSynthesizer never fires
        // the delegate, so tests call proactiveSpeakDidFinish directly).
        await vm.proactiveSpeakDidFinish(cancelled: false)

        XCTAssertFalse(
            vm.synthesizerIsSpeaking,
            "synthesizerIsSpeaking MUST be false after proactiveSpeakDidFinish so the " +
            "uplink mic reopens. Mutation M_unmute: omitting the reset fails here."
        )
    }

    // MARK: - Different texts in same session each spoken once

    @MainActor
    func test_platformSpeak_different_texts_each_spoken_once() async {
        let (vm, fake) = makeVMWithFakeSynth()

        await vm.handle(event: .platformSpeak(text: "First directive."))
        await vm.handle(event: .platformSpeak(text: "Second directive."))

        XCTAssertEqual(
            fake.capturedUtterances.count, 2,
            "Two different texts MUST each be spoken once — the dedup is per-text."
        )
        XCTAssertEqual(fake.capturedUtterances.map(\.speechString),
                       ["First directive.", "Second directive."])
    }

    // MARK: - Dedup resets on new VM (new session)

    @MainActor
    func test_platformSpeak_dedup_resets_on_new_session() async {
        let (vm1, fake1) = makeVMWithFakeSynth()
        await vm1.handle(event: .platformSpeak(text: "Directive A."))
        XCTAssertEqual(fake1.capturedUtterances.count, 1)

        // A fresh VM represents a new session; the dedup set is empty again.
        let (vm2, fake2) = makeVMWithFakeSynth()
        await vm2.handle(event: .platformSpeak(text: "Directive A."))
        XCTAssertEqual(
            fake2.capturedUtterances.count, 1,
            "On a new VM (new session), the same text MUST be speakable again."
        )
    }

    // MARK: - Unknown event type tolerance unchanged

    @MainActor
    func test_unknown_server_event_does_not_crash_or_change_state() async {
        let vm = makeVM()
        let stateBefore = vm.state

        // .debug is what VSABidiClient produces for any server event type it
        // does not recognise. This path must not crash and must not alter state.
        await vm.handle(event: .debug(type: "some.future.unknown.event"))

        XCTAssertEqual(
            vm.state, stateBefore,
            "An unknown event type (.debug) must leave state unchanged. " +
            "Unknown-event tolerance is a hard constraint of spec § I."
        )
    }
}

// MARK: - ProactiveP0PushTapTests
//
// Tests for P0 push notification tap routing through AVXDeepLinkRouter.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — P0 push tap)
//
// All tests call `AVXDeepLinkRouter.route(notification:)` — the function
// AppDelegate calls. No routing logic is copied into these tests; a mutation
// in the router's branching is caught here, not masked.
//
// Mutation evidence:
//   M3a. Route P0 to open(findingId:) instead of openAssistant →
//        test_p0_severity_tap_routes_to_assistant_not_alerts FAILS
//        (openAssistantReason==nil).
//   M3b. Route all taps to openAssistant →
//        test_non_p0_tap_routes_to_alerts_tab_unchanged FAILS
//        (openFindingId==nil, openAssistantReason==p0_push).
//   M3c. Drop the `open == "assistant"` branch →
//        test_open_assistant_tap_routes_to_assistant FAILS.

final class ProactiveP0PushTapTests: XCTestCase {

    // MARK: - severity=="p0" tap → openAssistant (not Alerts tab)

    @MainActor
    func test_p0_severity_tap_routes_to_assistant_not_alerts() {
        let router = AVXDeepLinkRouter()

        router.route(notification: [
            "finding_id": "FIND-p0-001",
            "severity": "p0",
        ])

        XCTAssertEqual(
            router.openAssistantReason, "p0_push",
            "severity=p0 notification tap MUST route to the assistant with " +
            "openReason='p0_push'. Mutation M3a: routing to open(findingId:) " +
            "instead would leave openAssistantReason nil and fail here."
        )
        XCTAssertNil(
            router.openFindingId,
            "A P0 tap MUST NOT also set openFindingId — that is the Alerts-tab path."
        )
    }

    // MARK: - open=="assistant" tap → openAssistant

    @MainActor
    func test_open_assistant_tap_routes_to_assistant() {
        let router = AVXDeepLinkRouter()

        router.route(notification: [
            "finding_id": "FIND-p0-002",
            "open": "assistant",
        ])

        XCTAssertEqual(
            router.openAssistantReason, "p0_push",
            "open='assistant' notification tap MUST route to the assistant. " +
            "Mutation M3c: dropping the open=='assistant' branch leaves this nil."
        )
        XCTAssertNil(router.openFindingId)
    }

    // MARK: - Non-P0 tap → Alerts tab (existing path unchanged)

    @MainActor
    func test_non_p0_tap_routes_to_alerts_tab_unchanged() {
        let router = AVXDeepLinkRouter()

        router.route(notification: [
            "finding_id": "FIND-attention-001",
            "severity": "attention",
        ])

        XCTAssertNil(
            router.openAssistantReason,
            "A non-P0 tap MUST NOT route to the assistant. " +
            "Mutation M3b: routing all taps to assistant would set " +
            "openAssistantReason here and fail."
        )
        XCTAssertEqual(
            router.openFindingId, "FIND-attention-001",
            "A non-P0 tap MUST still route to the Alerts tab via openFindingId."
        )
    }

    // MARK: - No-op when payload has no actionable key

    @MainActor
    func test_empty_payload_is_noop() {
        let router = AVXDeepLinkRouter()
        router.route(notification: [:])
        XCTAssertNil(router.openAssistantReason)
        XCTAssertNil(router.openFindingId)
    }

    // MARK: - AVXDeepLinkRouter openAssistant / consumeOpenAssistantReason lifecycle

    @MainActor
    func test_openAssistant_sets_and_consumeOpenAssistantReason_clears() {
        let router = AVXDeepLinkRouter()
        XCTAssertNil(router.openAssistantReason,
            "Fresh router must have no openAssistantReason.")

        router.openAssistant(openReason: "p0_push")
        XCTAssertEqual(router.openAssistantReason, "p0_push",
            "openAssistant must set openAssistantReason.")

        router.consumeOpenAssistantReason()
        XCTAssertNil(router.openAssistantReason,
            "consumeOpenAssistantReason must clear the field (single-shot).")
    }

    // MARK: - openAssistant and openFindingId are independent

    @MainActor
    func test_openAssistant_does_not_affect_openFindingId() {
        let router = AVXDeepLinkRouter()
        router.open(findingId: "FIND-existing-001")

        router.openAssistant(openReason: "p0_push")

        XCTAssertEqual(router.openFindingId, "FIND-existing-001",
            "openAssistant must not disturb a pending openFindingId.")
        XCTAssertEqual(router.openAssistantReason, "p0_push")
    }
}

// MARK: - ProactiveP0CallbackBannerTests
//
// Tests for the P0 callback banner driven by `platform.callback.ringing`.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — callback banner)
//
// Key invariant: "never shown without a placed call" means `isCallbackRinging`
// MUST be false unless `platformCallbackRinging` was received.

final class ProactiveP0CallbackBannerTests: XCTestCase {

    // MARK: - Banner hidden by default (no event received)

    @MainActor
    func test_banner_hidden_without_ringing_event() {
        let vm = makeVM()
        // No events received — banner must be hidden.
        XCTAssertFalse(
            vm.isCallbackRinging,
            "Callback banner MUST be hidden when no platform.callback.ringing event " +
            "was received. This is the 'never shown without a placed call' invariant. " +
            "Mutation M4: setting isCallbackRinging=true unconditionally would fail here."
        )
        XCTAssertNil(vm.callbackCallerName)
    }

    // MARK: - Banner shown on platform.callback.ringing

    @MainActor
    func test_callbackRinging_event_shows_banner_with_caller_name() async {
        let vm = makeVM()

        await vm.handle(event: .platformCallbackRinging(callerName: "Meridian fleet support", maskedNumber: "•••-•••-0199"))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        XCTAssertTrue(
            vm.isCallbackRinging,
            "platform.callback.ringing MUST set isCallbackRinging = true. " +
            "Mutation M4: not setting it would fail here."
        )
        XCTAssertEqual(
            vm.callbackCallerName, "Meridian fleet support",
            "callerName MUST match the event's callerName field."
        )
    }

    // MARK: - Banner cleared on platform.callback.ended

    @MainActor
    func test_callbackEnded_event_clears_banner() async {
        let vm = makeVM()

        await vm.handle(event: .platformCallbackRinging(callerName: "Meridian fleet support", maskedNumber: "•••-•••-0199"))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }
        XCTAssertTrue(vm.isCallbackRinging)

        await vm.handle(event: .platformCallbackEnded)

        XCTAssertFalse(
            vm.isCallbackRinging,
            "platform.callback.ended MUST clear the callback banner."
        )
        XCTAssertNil(vm.callbackCallerName)
    }

    // MARK: - Rapid ringing→ringing does not leave two timeouts

    @MainActor
    func test_second_ringing_event_replaces_first_timeout() async {
        let vm = makeVM()

        await vm.handle(event: .platformCallbackRinging(callerName: "Support A", maskedNumber: "•••-•••-0001"))
        let firstTask = vm.callbackRingingTimeoutTask

        await vm.handle(event: .platformCallbackRinging(callerName: "Support B", maskedNumber: "•••-•••-0002"))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        // The second event must cancel the first timeout task.
        XCTAssertTrue(
            firstTask?.isCancelled ?? true,
            "A second ringing event must cancel the first timeout task to avoid " +
            "two competing tasks clearing the banner prematurely."
        )
        XCTAssertEqual(vm.callbackCallerName, "Support B",
            "callerName must be updated to the latest event.")
    }

    // MARK: - maskedNumber decoded and stored (T1.6b)

    /// M5 mutation target: if maskedNumber were not stored (or replaced with callerName),
    /// this test would fail.
    @MainActor
    func test_callbackRinging_stores_maskedNumber() async {
        let vm = makeVM()
        await vm.handle(event: .platformCallbackRinging(
            callerName: "Meridian fleet support",
            maskedNumber: "•••-•••-0199"
        ))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        XCTAssertEqual(
            vm.callbackMaskedNumber, "•••-•••-0199",
            "callbackMaskedNumber MUST equal the maskedNumber field from the event — " +
            "not the callerName or any other substitution. " +
            "Mutation M5: replacing maskedNumber storage with callerName would " +
            "yield 'Meridian fleet support' here and fail."
        )
    }

    /// Confirms an unmasked number format is NOT substituted by the client.
    /// The client stores exactly what the server sends; masking is server-side.
    @MainActor
    func test_callbackRinging_stores_unmasked_number_verbatim_when_sent() async {
        let vm = makeVM()
        // If the server ever sends an unmasked number, the client stores it verbatim.
        // This test asserts no client-side substitution occurs for any number shape.
        await vm.handle(event: .platformCallbackRinging(
            callerName: "Meridian fleet support",
            maskedNumber: "555-867-5309"
        ))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        XCTAssertEqual(
            vm.callbackMaskedNumber, "555-867-5309",
            "callbackMaskedNumber MUST store the exact maskedNumber from the server event — " +
            "not a re-masked or substituted value. " +
            "Mutation M5b: replacing the stored value with a hardcoded mask pattern " +
            "would yield a different string here and fail."
        )
    }

    /// maskedNumber clears when the banner is dismissed.
    @MainActor
    func test_callbackMaskedNumber_clears_on_ended() async {
        let vm = makeVM()
        await vm.handle(event: .platformCallbackRinging(
            callerName: "Meridian fleet support",
            maskedNumber: "•••-•••-0199"
        ))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }
        XCTAssertNotNil(vm.callbackMaskedNumber)

        await vm.handle(event: .platformCallbackEnded)

        XCTAssertNil(
            vm.callbackMaskedNumber,
            "callbackMaskedNumber MUST be cleared when platform.callback.ended arrives."
        )
    }

    // MARK: - View text pin (T1.6b, updated for owner sessions by AVX spec
    // 2026-11-10-oem-owner-assistant Group 5)
    //
    // The callback banner MUST show exactly "Meridian fleet support is calling you now"
    // in a fleet session. The banner now renders
    // `OwnerAssistantPolicy.callbackNotice(callerName: callbackCallerName(...))`, so an
    // owner session can name customer care; the literal no longer appears in the view
    // source. This test pins the fleet line through those two functions, and the
    // source check pins that the banner calls them.
    //
    // Mutation M6: changing the notice wording in OwnerAssistantPolicy fails here.

    func test_callbackRingingBanner_notice_text_is_pinned_verbatim() throws {
        let pinnedText = "Meridian fleet support is calling you now"
        let rendered = OwnerAssistantPolicy.callbackNotice(
            callerName: OwnerAssistantPolicy.callbackCallerName(
                serverName: "Meridian fleet support", isOwnerSession: false))
        XCTAssertEqual(rendered, pinnedText,
            "A fleet session's banner MUST read exactly \"\(pinnedText)\". " +
            "Mutation M6: changing the wording would fail here.")

        let source = try String(contentsOf: assistantTabViewURL, encoding: .utf8)
        XCTAssertTrue(
            source.contains("OwnerAssistantPolicy.callbackNotice("),
            "AssistantTabView's callback banner MUST render OwnerAssistantPolicy.callbackNotice."
        )
    }

    // MARK: - Banner gate: isCallbackRinging drives show/hide (behaviour, not source text)
    //
    // These replace the prior `source.contains("vm.isCallbackRinging")` and
    // `source.contains("callbackMaskedNumber")` checks. VM-state assertions
    // pin the same contract without coupling to identifier spelling in source.

    @MainActor
    func test_banner_requires_ringing_event_to_become_visible() async {
        let vm = makeVM()
        // No event yet — the banner-driving state must be false.
        XCTAssertFalse(
            vm.isCallbackRinging,
            "isCallbackRinging MUST be false until platform.callback.ringing arrives. " +
            "The banner is gated on this value; showing it without the event would " +
            "be a 'show banner unconditionally' mutation and must fail here."
        )

        await vm.handle(event: .platformCallbackRinging(
            callerName: "Meridian fleet support",
            maskedNumber: "•••-•••-0199"
        ))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        XCTAssertTrue(
            vm.isCallbackRinging,
            "isCallbackRinging MUST be true after platform.callback.ringing arrives."
        )
    }

    @MainActor
    func test_banner_masked_number_binding_stores_event_value() async {
        // The banner displays `callbackMaskedNumber`, not `callbackCallerName`.
        // If the view bound callerName instead, `callbackMaskedNumber` would have
        // the right value here but the banner would show the wrong string.
        // This test pins the storage half of the contract.
        let vm = makeVM()
        await vm.handle(event: .platformCallbackRinging(
            callerName: "Meridian fleet support",
            maskedNumber: "•••-•••-0199"
        ))
        addTeardownBlock { vm.callbackRingingTimeoutTask?.cancel() }

        XCTAssertEqual(
            vm.callbackMaskedNumber, "•••-•••-0199",
            "callbackMaskedNumber MUST store the masked number from the event, " +
            "not callerName or any substitution. Mutation M5: swapping the field " +
            "assignments leaves 'Meridian fleet support' here and fails."
        )
        // Caller name is also stored but separately.
        XCTAssertNotEqual(vm.callbackMaskedNumber, vm.callbackCallerName,
            "callbackMaskedNumber and callbackCallerName must store distinct values.")
    }

    private var assistantTabViewURL: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()          // MeridianMotorsCompanionTests/
            .deletingLastPathComponent()          // clients/ios/
            .appendingPathComponent("MeridianMotorsCompanion/Views/AssistantTabView.swift")
    }
}

// MARK: - ProactiveP0OpenReasonTests
//
// Tests for `pendingOpenReason` on VoiceSessionViewModel and the `OpenReason`
// custom header in VSABidiClient.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — openReason in start + header)
//
// Mutation evidence:
//   M4. pendingOpenReason not set before connect — test_pendingOpenReason_handoff FAILS.
//   M_headerOmit. openReason not added to headers dict → test_openReasonHeader_constant_value FAILS.
//   M_headerName. openReasonHeaderName renamed → test_openReasonHeader_constant_value FAILS.

final class ProactiveP0OpenReasonTests: XCTestCase {

    // MARK: - Handoff test: applyPreConnectState sets pendingOpenReason

    /// Calls `AssistantTabView.applyPreConnectState` — the exact function
    /// `.task` calls before `vm.connect()` — and asserts pendingOpenReason
    /// is set.
    ///
    /// Mutation M4: removing `vm.pendingOpenReason = openReason` from
    /// `applyPreConnectState` leaves it nil, and the reason never reaches
    /// the server.
    @MainActor
    func test_applyPreConnectState_sets_pendingOpenReason() {
        let vm = makeVM()
        AssistantTabView.applyPreConnectState(vm: vm, openReason: "p0_push", findingId: nil)
        XCTAssertEqual(
            vm.pendingOpenReason, "p0_push",
            "pendingOpenReason MUST be set by applyPreConnectState before connect(). " +
            "Mutation M4: removing the assignment leaves nil — the reason is never sent."
        )
    }

    /// Nil openReason must not set pendingOpenReason (no pollution of plain sessions).
    @MainActor
    func test_applyPreConnectState_nil_openReason_does_not_set_pending() {
        let vm = makeVM()
        AssistantTabView.applyPreConnectState(vm: vm, openReason: nil, findingId: nil)
        XCTAssertNil(
            vm.pendingOpenReason,
            "nil openReason MUST NOT set pendingOpenReason (plain FAB sessions are unaffected)."
        )
    }

    // MARK: - pendingOpenReason is a readable/writable Optional (structural)
    //
    // S2 note: this test verifies that `pendingOpenReason` is an Optional String
    // that starts nil on a fresh VM, is writable, and is clearable — it is a
    // structural presence / type-correctness check, NOT a test of M4.
    // M4 (AssistantTabView not calling the assignment before connect()) is caught
    // by `test_applyPreConnectState_sets_pendingOpenReason`, which goes through
    // the real `applyPreConnectState` path.

    @MainActor
    func test_pendingOpenReason_is_settable_and_clearable_after_construction() {
        let vm = makeVM()
        XCTAssertNil(vm.pendingOpenReason,
            "Fresh VM must carry no openReason (same zero-value pattern as pendingAvxFindingId).")

        vm.pendingOpenReason = "p0_push"
        XCTAssertEqual(vm.pendingOpenReason, "p0_push",
            "pendingOpenReason must be writable (structural: confirm the property exists " +
            "and accepts an Optional<String>).")

        vm.pendingOpenReason = nil
        XCTAssertNil(vm.pendingOpenReason,
            "pendingOpenReason must be clearable — single-shot semantics require nil-ability.")
    }

    // MARK: - S1: nil openReason CLEARS a stale pendingOpenReason
    //
    // Regression guard for the S1 bug: `applyPreConnectState` previously only
    // assigned pendingOpenReason when non-nil, so a prior p0_push tap's reason
    // would survive into the next auto-reconnect or plain FAB open.

    @MainActor
    func test_applyPreConnectState_nil_openReason_clears_stale_pending() {
        let vm = makeVM()
        vm.pendingOpenReason = "p0_push"   // pre-condition: previous tap set this
        AssistantTabView.applyPreConnectState(vm: vm, openReason: nil, findingId: nil)
        XCTAssertNil(
            vm.pendingOpenReason,
            "applyPreConnectState with nil openReason MUST clear pendingOpenReason. " +
            "Without this, an auto-reconnect after a p0_push tap silently carries the " +
            "stale reason to the server. " +
            "S1 fix: the else-branch in applyPreConnectState assigns nil unconditionally."
        )
    }

    // MARK: - OpenReason included in pinned headers (mutation M_headerOmit guard)

    /// Calls `VSABidiClient.applyPinnedHeaders` — the exact function `connect()`
    /// delegates to — and asserts the openReason key is present.
    ///
    /// Mutation M_headerOmit: removing the `if let openReason` block from
    /// `applyPinnedHeaders` would leave headers["OpenReason"] absent, failing here.
    func test_openReason_included_in_pinned_headers() {
        var headers = ["User-Token": "jwt", "Tenant-Id": "meridian", "Vin": "1VIN"]
        VSABidiClient.applyPinnedHeaders(to: &headers, avxFindingId: nil, openReason: "p0_push")
        XCTAssertEqual(
            headers[VSABidiClient.openReasonHeaderName], "p0_push",
            "openReason MUST be included in the custom headers. " +
            "Mutation M_headerOmit: removing the openReason block from " +
            "applyPinnedHeaders leaves this key absent and fails here."
        )
    }

    /// Empty openReason must NOT appear in the headers dict.
    func test_empty_openReason_not_included_in_headers() {
        var headers = ["User-Token": "jwt"]
        VSABidiClient.applyPinnedHeaders(to: &headers, avxFindingId: nil, openReason: "")
        XCTAssertNil(
            headers[VSABidiClient.openReasonHeaderName],
            "Empty openReason MUST NOT be added to headers (avoids polluting ordinary sessions)."
        )
    }

    // MARK: - OpenReason header constant value (wire contract)

    /// THE load-bearing test for C2 fix.
    ///
    /// The wire name is duplicated here ON PURPOSE. Deriving it from the production
    /// constant would make the assertion circular — a rename would still pass.
    /// The server's header allowlist entry must stay in sync with this value.
    func test_openReasonHeader_constant_value() {
        // Hard-coded expected wire name:
        let expectedHeaderName = "OpenReason"
        XCTAssertEqual(
            VSABidiClient.openReasonHeaderName,
            expectedHeaderName,
            """
            The OpenReason header name changed. The server reads this via the
            requestHeaderAllowlist in .bedrock_agentcore.yaml. A rename here
            degrades SILENTLY to 'no open reason' — nothing errors. Update the
            allowlist in the CVX repo alongside any rename here.
            Mutation M_headerName: changing the constant to any other value
            fails this assertion.
            """
        )
    }

    // MARK: - OpenReason header goes through the signer correctly

    /// Guards the composition: the constant, run through the real AgentCoreSigner,
    /// must produce the expected query param the server reads.
    func test_openReasonHeader_through_signer_yields_expected_param() throws {
        var headers = ["User-Token": "jwt.abc", "Tenant-Id": "meridian-fleet", "Vin": "1FMCU0F70MUA12345"]
        VSABidiClient.applyPinnedHeaders(to: &headers, avxFindingId: nil, openReason: "p0_push")

        let url = try AgentCoreSigner.sign(.init(
            credentials: .init(
                accessKeyId: "TESTONLY0123456789AB",
                secretKey: "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                sessionToken: "FAKE-SESSION-TOKEN-FOR-TEST",
                expiration: Date().addingTimeInterval(900)
            ),
            region: "us-west-2",
            runtimeArn: "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/vsa_supervisor_bidi_staging-TESTONLY",
            sessionId: "vsa-ios-\(UUID().uuidString)",
            customHeaders: headers,
            expiresInSeconds: 300
        ))
        // AgentCore prefixes custom headers as
        // X-Amzn-Bedrock-AgentCore-Runtime-Custom-<Name>
        let expectedParam = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-OpenReason"
        XCTAssertTrue(
            (url.query ?? "").contains(expectedParam),
            "openReasonHeaderName '\(VSABidiClient.openReasonHeaderName)' must sign " +
            "to '\(expectedParam)'. " +
            "Mutations M_headerOmit / M_headerName fail here."
        )
    }

    // MARK: - connect() parameter accepts openReason (compile-time)

    /// Compile-time structural test: VSABidiClient.connect() exposes openReason
    /// as a parameter. If the parameter were removed, this file would not compile.
    @MainActor
    func test_vsaBidiClient_connect_has_openReason_parameter() async throws {
        // This closure never executes; it compiles only if the parameter exists.
        let _: () -> Void = {
            let client = VSABidiClient(backend: .local(url: URL(string: "ws://127.0.0.1:9999")!))
            _ = Task {
                _ = try? await client.connect(
                    tenantId: "t",
                    vin: "V",
                    jwt: "j",
                    openReason: "p0_push"
                )
            }
        }
        // If we reach here, the parameter exists at compile time.
        XCTAssertEqual(
            VSABidiClient.openReasonHeaderName, "OpenReason",
            "openReason parameter exists (compilation proof above) and its wire " +
            "name must be 'OpenReason'. This doubles as a mutation guard."
        )
    }

    private var vsaBidiClientURL: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("MeridianMotorsCompanion/Voice/VSABidiClient.swift")
    }

    // MARK: - sessionOpenReason (C1 fix — MUST 2)
    //
    // Mutation evidence:
    //   M_clear: remove `sessionOpenReason = nil` in disconnect() →
    //            test_sessionOpenReason_cleared_by_disconnect FAILS.

    /// `sessionOpenReason` is nil on a freshly constructed VM.
    @MainActor
    func test_sessionOpenReason_nil_at_start() {
        let vm = makeVM()
        XCTAssertNil(vm.sessionOpenReason,
            "sessionOpenReason must be nil before any session connects.")
    }

    /// Directly seed `sessionOpenReason` (as `connect()` would) then call
    /// `disconnect()` and confirm it is cleared (M_clear guard).
    @MainActor
    func test_sessionOpenReason_cleared_by_disconnect() async {
        let vm = makeVM()
        vm.sessionOpenReason = "p0_push"
        XCTAssertEqual(vm.sessionOpenReason, "p0_push",
            "Pre-condition: sessionOpenReason must be seedable directly.")

        await vm.disconnect()

        XCTAssertNil(
            vm.sessionOpenReason,
            "sessionOpenReason MUST be nil after disconnect(). "
            + "Mutation M_clear: omitting `sessionOpenReason = nil` in disconnect() fails here."
        )
    }

    /// A nil sessionOpenReason must remain nil after disconnect (no spurious state).
    @MainActor
    func test_nil_sessionOpenReason_stays_nil_after_disconnect() async {
        let vm = makeVM()
        await vm.disconnect()
        XCTAssertNil(vm.sessionOpenReason,
            "A nil sessionOpenReason must remain nil after disconnect().")
    }
}

// MARK: - ProactiveP0DecoderTests
//
// Tests for `VSABidiClient.decodeServerEvent` — the static wire-decode function.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — server event decode)
//
// Mutation evidence:
//   M_D1. Rename `text` key on one side → `platform.speak` decode returns nil.
//   M_D2. Rename `callerName` key on one side → decoded value is the default "Meridian fleet support".
//   M_D3. Rename `maskedNumber` key on one side → decoded value is "".
//   M_D4. Rename `"platform.speak"` type string on one side → returns .debug, not .platformSpeak.

final class ProactiveP0DecoderTests: XCTestCase {

    // MARK: - platform.speak → .platformSpeak(text:)

    func test_decode_platformSpeak_extracts_text() {
        let json = #"{"type":"platform.speak","text":"Stop driving now."}"#
        let event = VSABidiClient.decodeServerEvent(json)
        guard case .platformSpeak(let text) = event else {
            return XCTFail("Expected .platformSpeak, got \(String(describing: event))")
        }
        XCTAssertEqual(
            text, "Stop driving now.",
            "Decoded `text` MUST equal the value in the JSON. " +
            "Mutation M_D1: renaming the key on either side leaves text empty/nil and fails."
        )
    }

    func test_decode_platformSpeak_empty_text_returns_nil() {
        // Server guards against empty text (would produce a silent utterance).
        let json = #"{"type":"platform.speak","text":""}"#
        let event = VSABidiClient.decodeServerEvent(json)
        XCTAssertNil(event,
            "Empty `text` in platform.speak MUST return nil to prevent a silent utterance.")
    }

    // MARK: - platform.callback.ringing → .platformCallbackRinging

    func test_decode_callbackRinging_extracts_callerName_and_maskedNumber() {
        let json = #"{"type":"platform.callback.ringing","callerName":"ACME roadside assistance","maskedNumber":"•••-•••-0199"}"#
        let event = VSABidiClient.decodeServerEvent(json)
        guard case .platformCallbackRinging(let callerName, let maskedNumber) = event else {
            return XCTFail("Expected .platformCallbackRinging, got \(String(describing: event))")
        }
        XCTAssertEqual(
            callerName, "ACME roadside assistance",
            "Decoded `callerName` MUST equal the JSON value, not the default. " +
            "Mutation M_D2: renaming the callerName key on either side yields the " +
            "default 'Meridian fleet support' here and fails."
        )
        XCTAssertEqual(
            maskedNumber, "•••-•••-0199",
            "Decoded `maskedNumber` MUST equal the JSON value. " +
            "Mutation M_D3: renaming maskedNumber key yields \"\" and fails."
        )
    }

    func test_decode_callbackRinging_applies_defaults_for_missing_fields() {
        // Server may omit optional fields; defaults must apply gracefully.
        let json = #"{"type":"platform.callback.ringing"}"#
        let event = VSABidiClient.decodeServerEvent(json)
        guard case .platformCallbackRinging(let callerName, let maskedNumber) = event else {
            return XCTFail("Expected .platformCallbackRinging even with missing fields")
        }
        XCTAssertEqual(callerName, "Meridian fleet support",
            "Missing callerName MUST default to 'Meridian fleet support'.")
        XCTAssertEqual(maskedNumber, "",
            "Missing maskedNumber MUST default to empty string.")
    }

    // MARK: - platform.callback.ended → .platformCallbackEnded

    func test_decode_callbackEnded_returns_platformCallbackEnded() {
        let json = #"{"type":"platform.callback.ended"}"#
        let event = VSABidiClient.decodeServerEvent(json)
        XCTAssertEqual(event, .platformCallbackEnded,
            "platform.callback.ended MUST decode to .platformCallbackEnded.")
    }

    // MARK: - Unknown type is tolerated (returns .debug)

    func test_decode_unknown_type_returns_debug_not_nil() {
        let json = #"{"type":"some.future.unknown.event"}"#
        let event = VSABidiClient.decodeServerEvent(json)
        guard case .debug(let type) = event else {
            return XCTFail("Expected .debug for unknown type, got \(String(describing: event))")
        }
        XCTAssertEqual(type, "some.future.unknown.event",
            "Unknown event type MUST be surfaced as .debug with the original type string, " +
            "not dropped (nil). Unknown-event tolerance is a hard spec constraint.")
    }

    // MARK: - Type string rename detected (Mutation M_D4)

    func test_decode_platformSpeak_type_name_is_exact() {
        // Pins the exact wire name "platform.speak".
        // Mutation M_D4: changing the switch case to "platform_speak" (underscore)
        // makes the correct JSON fall through to .debug, breaking the XCTAssertEqual.
        let json = #"{"type":"platform.speak","text":"Directive."}"#
        let event = VSABidiClient.decodeServerEvent(json)
        if let event = event, case .platformSpeak(let text) = event {
            XCTAssertEqual(text, "Directive.",
                "Decoded text MUST equal the JSON value.")
        } else {
            XCTFail(
                "JSON with type='platform.speak' MUST decode to .platformSpeak. " +
                "Got: \(String(describing: event)). " +
                "Mutation M_D4: renaming the case string to 'platform_speak' in " +
                "the decoder causes this failure."
            )
        }
    }
}

// MARK: - ProactiveP0MuteTests
//
// Tests for `isUplinkSuppressed` — the `@testable` alias for `suppressMic`.
// (Spec 2026-11-05-avx-proactive-p0-alert § I — uplink mute during platform.speak)
//
// `suppressMic` is `micSuppression.isSuppressed() || synthesizerIsSpeaking`.
// `MicSuppression.window` is 1.2 s. Without `synthesizerIsSpeaking`, the capture
// loop would forward the app's own TTS speech back to Nova 1.2 s into a multi-second
// utterance.
//
// Mutation evidence:
//   M_W1. Revert `suppressMic` to `micSuppression.isSuppressed()` alone (remove
//         `|| synthesizerIsSpeaking`) →
//         test_isUplinkSuppressed_true_after_micSuppressionWindow_expires FAILS
//         (isUplinkSuppressed == false after 1.3 s, synthesizerIsSpeaking still true).

final class ProactiveP0MuteTests: XCTestCase {

    // MARK: - Uplink suppressed immediately after platform.speak

    @MainActor
    func test_isUplinkSuppressed_true_while_speaking() async {
        let (vm, _) = makeVMWithFakeSynth()

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))

        XCTAssertTrue(
            vm.isUplinkSuppressed,
            "isUplinkSuppressed MUST be true immediately after handle(.platformSpeak) — " +
            "the synthesizer is still speaking and the capture loop must not forward " +
            "the app's own TTS back to Nova."
        )
    }

    // MARK: - Uplink suppressed MORE THAN MicSuppression.window after platform.speak
    //
    // Load-bearing test for review W1. `MicSuppression.window` is 1.2 s.
    // After 1.3 s `micSuppression.isSuppressed()` returns false, but
    // `synthesizerIsSpeaking` is still true (FakeSpeechSynthesizer never fires
    // the delegate). `suppressMic` must therefore still be true.
    //
    // Mutation M_W1: removing `|| synthesizerIsSpeaking` from `suppressMic` causes
    // this test to FAIL (isUplinkSuppressed == false after 1.3 s).

    @MainActor
    func test_isUplinkSuppressed_true_after_micSuppressionWindow_expires() async throws {
        let (vm, _) = makeVMWithFakeSynth()

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))

        // Sleep past MicSuppression.window so micSuppression.isSuppressed() → false.
        // Only `synthesizerIsSpeaking` can keep isUplinkSuppressed true after this point.
        let sleepNs = UInt64((MicSuppression.window + 0.1) * 1_000_000_000)
        try await Task.sleep(nanoseconds: sleepNs)

        XCTAssertTrue(
            vm.isUplinkSuppressed,
            "isUplinkSuppressed MUST remain true more than \(MicSuppression.window) s after " +
            "handle(.platformSpeak). `synthesizerIsSpeaking` keeps the gate closed for the " +
            "full utterance — `micSuppression.isSuppressed()` alone cannot. " +
            "Mutation M_W1: removing `|| synthesizerIsSpeaking` from suppressMic fails here."
        )
    }

    // MARK: - Uplink reopens after proactiveSpeakDidFinish

    @MainActor
    func test_isUplinkSuppressed_false_after_proactiveSpeakDidFinish() async {
        let (vm, _) = makeVMWithFakeSynth()

        await vm.handle(event: .platformSpeak(text: "Stop driving now."))
        XCTAssertTrue(vm.isUplinkSuppressed, "Precondition: suppressed while speaking.")

        await vm.proactiveSpeakDidFinish(cancelled: false)

        XCTAssertFalse(
            vm.isUplinkSuppressed,
            "isUplinkSuppressed MUST be false after proactiveSpeakDidFinish — the " +
            "capture loop must reopen the mic immediately when synthesis completes. " +
            "Mutation M_unmute: leaving synthesizerIsSpeaking=true would fail here."
        )
    }
}

// MARK: - ProactiveP0RestartTests
//
// Tests for the p0_push restart decision: AssistantTabView.p0PushAction(for:).
// (Spec 2026-11-05-avx-proactive-p0-alert, review cycle 3 W5)
//
// The decision function takes a settled state (after any .connecting wait)
// and returns .restart or .connect. All three tests are "state in → action out"
// and run without SwiftUI.
//
// Mutation evidence:
//   M_restart:  changing .restart → .connect for .ready causes
//               test_connectingThenReady_decision_is_restart to FAIL.
//   M_connect:  changing .connect → .restart for .error causes
//               test_connectingThenError_decision_is_connect to FAIL.
//   M_inflight: changing .connect → .restart for .connecting causes
//               test_connecting_in_flight_decision_is_connect to FAIL.

final class ProactiveP0RestartTests: XCTestCase {

    // MARK: - connecting→ready restarts once
    //
    // After the bounded wait the VM settled to .ready — the in-flight session
    // is live. Decision must be .restart so the caller disconnects first and
    // connects again with the p0_push reason. Without the restart the reason
    // is never sent to the server.
    //
    // Mutation M_restart: returning .connect for .ready (or any live state)
    // would silently drop the restart; this test catches it.

    @MainActor
    func test_connectingThenReady_decision_is_restart() {
        XCTAssertEqual(
            AssistantTabView.p0PushAction(for: .ready), .restart,
            "Settled .ready MUST yield .restart — existing live session must be " +
            "torn down before reconnecting with the p0_push reason. " +
            "Mutation M_restart: .connect here drops the disconnect and the reason."
        )
        XCTAssertEqual(AssistantTabView.p0PushAction(for: .talking),   .restart,
            ".talking (live session) must also yield .restart.")
        XCTAssertEqual(AssistantTabView.p0PushAction(for: .thinking),  .restart,
            ".thinking (live session) must also yield .restart.")
        XCTAssertEqual(AssistantTabView.p0PushAction(for: .speaking),  .restart,
            ".speaking (live session) must also yield .restart.")
    }

    // MARK: - connecting→error connects once with the reason
    //
    // After the bounded wait the VM settled to .error — the in-flight connect
    // failed. Decision must be .connect (no preceding disconnect) so connect()
    // is called exactly once with the reason already in pendingOpenReason.
    //
    // Mutation M_connect: returning .restart for .error would call disconnect()
    // on a VM that already failed — correct to call it .connect only.

    @MainActor
    func test_connectingThenError_decision_is_connect() {
        XCTAssertEqual(
            AssistantTabView.p0PushAction(for: .error("Connect: network error")), .connect,
            "Settled .error MUST yield .connect — the failed session is already idle; " +
            "no disconnect needed. connect() is called once with the reason. " +
            "Mutation M_connect: .restart here adds an unnecessary disconnect()."
        )
        XCTAssertEqual(AssistantTabView.p0PushAction(for: .disconnected), .connect,
            ".disconnected (already idle) must also yield .connect.")
    }

    // MARK: - never two connects while one is in flight
    //
    // `prepareConnect` waits for an in-flight connect() to return before it asks
    // for an action, and skips the action when the wait expires (cycle 4 S5), so
    // `.connecting` only reaches this mapping from a direct caller. It must still
    // be .connect — NOT .restart: .restart would call disconnect() on connect #1,
    // which may be mid-handshake, potentially leaving two live server sessions.
    //
    // Mutation M_inflight: returning .restart for .connecting would call
    // disconnect() on an in-flight connect — the race reviewed in cycle 3 W5.

    @MainActor
    func test_connecting_in_flight_decision_is_connect() {
        XCTAssertEqual(
            AssistantTabView.p0PushAction(for: .connecting), .connect,
            "Deadline-expired .connecting MUST yield .connect — calling disconnect() " +
            "on an in-flight connect races it (two live sessions possible). " +
            "Mutation M_inflight: .restart here is the exact race W5 describes."
        )
    }
}

// MARK: - ProactiveP0PrepareConnectTests (review cycle 4 W3, S5, S6)
//
// `AssistantTabView.prepareConnect` is everything the Assistant `.task` does
// between "a VM exists" and `vm.connect()`. A fake target whose `state` and
// `isConnectInFlight` change on a scripted clock reproduces the cycle 4 W3
// sequence: a failing connect #1 sets `.error`, then keeps tearing down; the
// p0_push tap must not set its reason or restart until connect #1 returns.
//
// Mutation evidence (decisions.md, Fix Group 4, F4.3):
//   MW3:  the wait loops on `vm.state == .connecting` instead of
//         `vm.isConnectInFlight` → test_wait_ends_on_connect_completion_not_state
//         and test_live_session_restart_waits_for_connect_setup FAIL.
//   MS5:  `.expired` falls through to the restart and sets the reason →
//         test_expired_wait_drops_the_reason FAILS.
//   MS6:  the `Task.isCancelled` check removed → test_cancelled_wait_stops_at_once FAILS.
//   MVMc: `connectsInFlight += 1` removed from connect() →
//         test_vm_connect_is_in_flight_until_it_returns FAILS.
//   MVMd: `defer { connectsInFlight -= 1 }` removed → same test FAILS.

final class ProactiveP0PrepareConnectTests: XCTestCase {

    @MainActor
    func test_wait_ends_on_connect_completion_not_state() async {
        let vm = FakeConnectTarget(state: .connecting, inFlight: true)
        let clock = ScriptedClock()
        var reasonWhenConnectReturned: String? = "unset"
        clock.onTick = { tick in
            // Handshake fails: connect #1 sets .error, then awaits tearDownActors().
            if tick == 2 { vm.state = .error("Connect: The Internet connection appears to be offline.") }
            // Teardown done; connect #1 returns.
            if tick == 5 {
                reasonWhenConnectReturned = vm.pendingOpenReason
                vm.isConnectInFlight = false
            }
        }

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: "p0_push", findingId: nil,
            now: { clock.now() }, sleep: { await clock.sleep($0) })

        XCTAssertEqual(outcome, .settled)
        XCTAssertEqual(clock.ticks, 5,
            "The wait must last until connect #1 returns (tick 5), not until state " +
            "leaves .connecting (tick 2). Mutation MW3 returns at tick 2.")
        XCTAssertNil(reasonWhenConnectReturned,
            "pendingOpenReason must not be set while connect #1 is still tearing down.")
        XCTAssertEqual(vm.disconnectCalls, 0, "A failed connect is idle: no restart.")
        XCTAssertEqual(vm.pendingOpenReason, "p0_push",
            "After connect #1 returns, the reason is set for the connect() that follows.")
    }

    @MainActor
    func test_live_session_restart_waits_for_connect_setup() async {
        let vm = FakeConnectTarget(state: .connecting, inFlight: true)
        let clock = ScriptedClock()
        clock.onTick = { tick in
            // Handshake succeeds: .ready is set before the wake-up chunk and loops.
            if tick == 1 { vm.state = .ready }
            if tick == 3 { vm.isConnectInFlight = false }
        }

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: "p0_push", findingId: nil,
            now: { clock.now() }, sleep: { await clock.sleep($0) })

        XCTAssertEqual(outcome, .settled)
        XCTAssertEqual(clock.ticks, 3)
        XCTAssertEqual(vm.disconnectCalls, 1, "A live session is restarted once to carry the reason.")
        XCTAssertEqual(vm.inFlightAtDisconnect, [false],
            "disconnect() must run only after connect #1 has created its loops and returned.")
        XCTAssertEqual(vm.pendingOpenReason, "p0_push")
    }

    @MainActor
    func test_expired_wait_drops_the_reason() async {
        let vm = FakeConnectTarget(state: .connecting, inFlight: true)
        vm.pendingOpenReason = nil  // connect #1 already consumed it
        let clock = ScriptedClock()

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: "p0_push", findingId: "F-EXP-1",
            now: { clock.now() }, sleep: { await clock.sleep($0) })

        XCTAssertEqual(outcome, .expired)
        XCTAssertTrue((149...151).contains(clock.ticks),
            "15 s of 100 ms polls, got \(clock.ticks)")
        XCTAssertNil(vm.pendingOpenReason,
            "On expiry the in-flight connect has consumed the reason and the next " +
            "connect() returns early; setting it now would leave it pending for an " +
            "unrelated later connect. Mutation MS5 sets it.")
        XCTAssertEqual(vm.disconnectCalls, 0, "Never disconnect an in-flight connect.")
        XCTAssertEqual(vm.pendingAvxFindingId, "F-EXP-1", "Finding anchor handling unchanged.")
    }

    @MainActor
    func test_cancelled_wait_stops_at_once() async {
        let vm = FakeConnectTarget(state: .connecting, inFlight: true)
        let clock = ScriptedClock()  // its sleep returns at once, like `try? await Task.sleep` when cancelled

        let task = Task { @MainActor in
            await AssistantTabView.prepareConnect(
                vm: vm, openReason: "p0_push", findingId: nil,
                now: { clock.now() }, sleep: { await clock.sleep($0) })
        }
        task.cancel()
        let outcome = await task.value

        XCTAssertEqual(outcome, .cancelled)
        XCTAssertEqual(clock.ticks, 0,
            "A cancelled task must leave the loop on its first check, not spin to the " +
            "deadline. Mutation MS6 polls to the deadline.")
        XCTAssertNil(vm.pendingOpenReason)
        XCTAssertEqual(vm.disconnectCalls, 0)
    }

    @MainActor
    func test_other_open_reasons_never_wait() async {
        let vm = FakeConnectTarget(state: .connecting, inFlight: true)
        let clock = ScriptedClock()

        let outcome = await AssistantTabView.prepareConnect(
            vm: vm, openReason: nil, findingId: "F-PLAIN-1",
            now: { clock.now() }, sleep: { await clock.sleep($0) })

        XCTAssertEqual(outcome, .notNeeded)
        XCTAssertEqual(clock.ticks, 0, "Only a p0_push tap waits.")
        XCTAssertEqual(vm.disconnectCalls, 0)
        XCTAssertEqual(vm.pendingAvxFindingId, "F-PLAIN-1")
        XCTAssertNil(vm.pendingOpenReason)
    }

    @MainActor
    func test_p0_push_with_nothing_in_flight_does_not_wait() async {
        let idle = FakeConnectTarget(state: .disconnected, inFlight: false)
        let live = FakeConnectTarget(state: .ready, inFlight: false)
        let clock = ScriptedClock()

        let idleOutcome = await AssistantTabView.prepareConnect(
            vm: idle, openReason: "p0_push", findingId: nil,
            now: { clock.now() }, sleep: { await clock.sleep($0) })
        let liveOutcome = await AssistantTabView.prepareConnect(
            vm: live, openReason: "p0_push", findingId: nil,
            now: { clock.now() }, sleep: { await clock.sleep($0) })

        XCTAssertEqual(idleOutcome, .notNeeded)
        XCTAssertEqual(liveOutcome, .notNeeded)
        XCTAssertEqual(clock.ticks, 0)
        XCTAssertEqual(idle.disconnectCalls, 0)
        XCTAssertEqual(live.disconnectCalls, 1)
        XCTAssertEqual(idle.pendingOpenReason, "p0_push")
        XCTAssertEqual(live.pendingOpenReason, "p0_push")
    }

    @MainActor
    func test_vm_connect_is_in_flight_until_it_returns() async {
        let probe = InFlightProbe()
        let vm = VoiceSessionViewModel(
            tenantId: "test-tenant",
            vin: "1FMCU0F70TEST0001",
            jwtProvider: {
                // Called by connect() after its entry guard, on the main actor.
                MainActor.assumeIsolated { probe.observed = probe.vm?.isConnectInFlight }
                return nil
            }
        )
        probe.vm = vm
        XCTAssertFalse(vm.isConnectInFlight)

        await vm.connect()  // no JWT: sets .error("Not signed in") and returns

        XCTAssertEqual(probe.observed, true,
            "connect() must count as in flight while it runs. Mutation MVMc never marks it.")
        XCTAssertFalse(vm.isConnectInFlight,
            "connect() must clear the mark on return. Mutation MVMd leaves it set.")
        XCTAssertEqual(vm.state, .error("Not signed in"))
    }
}

/// Fake `ConnectPreparable`: tests set `state` / `isConnectInFlight` from a
/// `ScriptedClock` tick. Records each `disconnect()` and the in-flight flag
/// at that moment.
@MainActor
private final class FakeConnectTarget: ConnectPreparable {
    var state: VoiceSessionViewModel.State
    var isConnectInFlight: Bool
    var pendingAvxFindingId: String?
    var pendingOpenReason: String?
    private(set) var disconnectCalls = 0
    private(set) var inFlightAtDisconnect: [Bool] = []

    init(state: VoiceSessionViewModel.State, inFlight: Bool) {
        self.state = state
        self.isConnectInFlight = inFlight
    }

    func disconnect() async {
        disconnectCalls += 1
        inFlightAtDisconnect.append(isConnectInFlight)
        state = .disconnected
    }
}

/// Deterministic clock for the wait: each `sleep` advances `now` by the poll
/// interval, then runs `onTick` with the tick number. Never really sleeps.
@MainActor
private final class ScriptedClock {
    private(set) var ticks = 0
    private var current = Date(timeIntervalSince1970: 1_800_000_000)
    var onTick: @MainActor (Int) -> Void = { _ in }

    func now() -> Date { current }

    func sleep(_ nanoseconds: UInt64) async {
        ticks += 1
        current = current.addingTimeInterval(TimeInterval(nanoseconds) / 1_000_000_000)
        onTick(ticks)
    }
}

/// Lets the VM's `@Sendable` jwtProvider read the VM it belongs to.
@MainActor
private final class InFlightProbe {
    weak var vm: VoiceSessionViewModel?
    var observed: Bool?
}

// MARK: - ProactiveP0AudibleAlertTests
//
// CMS issue 2026-11-09-proactive-p0-alert-silent-on-phone. On a proactive P0 the
// server starts the alert before the driver's first turn. The app treated
// everything before that turn as the reply to the hidden priming text, so it
// dropped the directive line and every audio chunk of the model speaking it: the
// phone neither said nor showed the stop-driving directive.
//
// The tests drive the wire events in the order the 2026-11-09 retake's app log
// recorded them (directive line, P0 classification, the triage mirror, the
// model's own triage and book calls, the model's streamed directive, its audio),
// decoded from the JSON the server sends (AVX bidi_app.py `_show_p0_directive`,
// `_show_proactive_p0_alert`), through `handle(event:)`, with a recorder installed
// as the assistant-audio player.
//
// Mutants (each run and caught; /tmp/p369/mut-ios.sh, results in the issue folder):
//   MA1 drop it: the safety-directive branch no longer ends the suppression
//   MA2 reword it: a softened sentence is shown in place of the directive
//   MA3 keep suppressing audio: the line is shown, the suppression stays on
//   MA4 the decoder ignores `_platform_safety_directive`
//   MA5 the priming suppression is removed (the hidden priming reply shows and plays)

/// Records every chunk the view model hands to the assistant-audio player.
actor RecordingAudioPlayer: AssistantAudioPlaying {
    private(set) var played: [String] = []
    func play(base64Chunk: String) async { played.append(base64Chunk) }
    func flush() {}
    func stop() {}
}

final class ProactiveP0AudibleAlertTests: XCTestCase {

    /// The catalog's brake_emergency directive for driver Marcus, as the
    /// 2026-11-09 retake's bidi log showed it (len 121).
    static let directive =
        "Marcus, this is critical — pump the brakes, downshift to slow the vehicle, " +
        "and pull to the shoulder with your hazards on."

    static let chunks = [
        Data([0x01, 0x02, 0x03, 0x04]).base64EncodedString(),
        Data([0x05, 0x06, 0x07, 0x08]).base64EncodedString(),
        Data([0x09, 0x0A, 0x0B, 0x0C]).base64EncodedString(),
    ]

    /// The server's JSON, in the order the retake's app log recorded it.
    static func proactiveAlertWire() throws -> [String] {
        func json(_ obj: [String: Any]) throws -> String {
            String(data: try JSONSerialization.data(withJSONObject: obj), encoding: .utf8)!
        }
        let triageOutput: [String: Any] = [
            "classification": "P0", "decidedAt": "2026-11-09T15:01:28Z",
            "latencyMs": 12, "sessionId": "vsa-ios-test", "triageDecisionId": "td-1",
        ]
        var modelTriageOutput = triageOutput
        modelTriageOutput["sayFirst"] = directive
        modelTriageOutput["nextStep"] = "Say the directive first."
        // The model's own streamed directive (the retake's has a double space).
        let modelEcho: String = "Marcus, this is critical —  pump the brakes, downshift to slow the vehicle, "
            + "and pull to the shoulder with your hazards on."
        var wire = [
            try json(["type": "transcript", "role": "assistant", "text": directive,
                      "isFinal": true, "_platform_safety_directive": true]),
            try json(["type": "classification", "value": "P0", "source": "classifier"]),
            try json(["type": "tool.call", "name": "triage", "input": ["vin": "1FMCU0F70TEST0001"]]),
            try json(["type": "tool.result", "name": "triage", "output": triageOutput]),
            try json(["type": "tool.call", "name": "triage", "input": ["vin": "1FMCU0F70TEST0001"]]),
            try json(["type": "tool.result", "name": "triage", "output": modelTriageOutput]),
            try json(["type": "tool.call", "name": "book",
                      "input": ["customerActionsTaken": "none", "narrative": "brake fault",
                                "reportedSymptom": "brake warning"]]),
            try json(["type": "tool.result", "name": "book",
                      "output": ["result": "Booking needs the driver's confirmation."]]),
            try json(["type": "transcript", "role": "assistant", "isFinal": false, "text": modelEcho]),
        ]
        for c in chunks {
            wire.append(try json(["type": "audio.chunk", "data": c, "sampleRate": 24000]))
        }
        return wire
    }

    @MainActor
    private func drive(_ vm: VoiceSessionViewModel, _ wire: [String]) async {
        for line in wire {
            guard let event = VSABidiClient.decodeServerEvent(line) else {
                return XCTFail("server JSON did not decode: \(line)")
            }
            await vm.handle(event: event)
        }
    }

    @MainActor
    private func makeVMWithRecorder() -> (VoiceSessionViewModel, RecordingAudioPlayer) {
        let vm = VoiceSessionViewModel(tenantId: "test-tenant", vin: "1FMCU0F70TEST0001",
                                       jwtProvider: { nil })
        let recorder = RecordingAudioPlayer()
        vm.installAssistantAudioPlayerForTesting(recorder)
        return (vm, recorder)
    }

    // MARK: - The proactive alert before the driver's first turn

    @MainActor
    func test_proactive_alert_before_first_turn_shows_directive_word_for_word() async throws {
        let (vm, _) = makeVMWithRecorder()

        await drive(vm, try Self.proactiveAlertWire())

        let assistant = vm.transcript.filter { $0.role == "assistant" }
        XCTAssertEqual(
            assistant.first?.text, Self.directive,
            "The first assistant line in the chat MUST be the server's directive, word for word. " +
            "MA1 (suppression not ended) leaves the chat empty; MA2 (softened sentence) shows other words."
        )
        XCTAssertEqual(assistant.first?.isFinal, true, "The directive line is final.")
    }

    @MainActor
    func test_proactive_alert_before_first_turn_plays_every_audio_chunk() async throws {
        let (vm, recorder) = makeVMWithRecorder()

        await drive(vm, try Self.proactiveAlertWire())

        let played = await recorder.played
        XCTAssertEqual(
            played, Self.chunks,
            "Every audio chunk after the directive (the model speaking it) MUST be played, in order. " +
            "MA1 and MA3 (suppression kept on) play none."
        )
    }

    // MARK: - The hidden priming reply stays hidden

    @MainActor
    func test_priming_reply_before_first_turn_stays_hidden_and_silent_even_when_a_directive_follows() async throws {
        let (vm, recorder) = makeVMWithRecorder()
        let greeting = "Hi Marcus, I'm your Meridian assistant. How can I help?"

        // The reply to the hidden priming text: an unflagged assistant line + audio.
        await vm.handle(event: .transcript(role: "assistant", text: greeting, isFinal: true))
        await vm.handle(event: .audioChunk(base64: "AAAA", sampleRate: 24000))

        XCTAssertTrue(vm.transcript.filter { $0.role == "assistant" }.isEmpty,
                      "An unflagged assistant line before the first turn is the priming reply: hidden. " +
                      "MA5 (suppression removed) shows it.")
        let playedBefore = await recorder.played
        XCTAssertEqual(playedBefore, [], "The priming reply's audio MUST NOT play. MA5 plays it.")

        // A later proactive alert shows the directive, never the earlier greeting.
        await drive(vm, try Self.proactiveAlertWire())

        XCTAssertEqual(vm.transcript.filter { $0.role == "assistant" }.first?.text, Self.directive)
        XCTAssertFalse(vm.transcript.contains { $0.text.contains("How can I help") },
                       "Ending the suppression MUST NOT bring back the hidden priming reply.")
        let played = await recorder.played
        XCTAssertEqual(played, Self.chunks, "Only the alert's chunks play, not the priming reply's.")
    }

    // MARK: - After the driver's first turn (unchanged path)

    @MainActor
    func test_directive_after_first_user_turn_still_shows_and_plays() async throws {
        let (vm, recorder) = makeVMWithRecorder()
        await vm.handle(event: .transcript(role: "user", text: "My brakes feel soft.", isFinal: true))

        await drive(vm, try Self.proactiveAlertWire())

        XCTAssertEqual(vm.transcript.filter { $0.role == "assistant" }.first?.text, Self.directive)
        let played = await recorder.played
        XCTAssertEqual(played, Self.chunks)
    }

    // MARK: - Decoder

    func test_decode_transcript_safety_directive_flag() {
        let flagged = #"{"type":"transcript","role":"assistant","text":"Stop.","isFinal":true,"_platform_safety_directive":true}"#
        guard case .transcript(_, let text, _, _, let isSafety) = VSABidiClient.decodeServerEvent(flagged) else {
            return XCTFail("Expected .transcript")
        }
        XCTAssertEqual(text, "Stop.")
        XCTAssertTrue(isSafety, "`_platform_safety_directive: true` MUST decode as a safety directive. MA4 drops it.")

        for json in [
            #"{"type":"transcript","role":"assistant","text":"Hi.","isFinal":true}"#,
            #"{"type":"transcript","role":"assistant","text":"Hi.","isFinal":true,"_platform_safety_directive":false}"#,
        ] {
            guard case .transcript(_, _, _, _, let isSafety) = VSABidiClient.decodeServerEvent(json) else {
                return XCTFail("Expected .transcript for \(json)")
            }
            XCTAssertFalse(isSafety, "Absent or false is an ordinary transcript: \(json)")
        }
    }
}

// MARK: - Helpers (shared across all ProactiveP0 test classes)
/// `VoiceSessionViewModel` does not call `connect()` in tests,
/// which is expected — tests drive the VM via handle(event:) directly.
@MainActor
private func makeVM() -> VoiceSessionViewModel {
    VoiceSessionViewModel(
        tenantId: "test-tenant",
        vin: "1FMCU0F70TEST0001",
        jwtProvider: { nil }
    )
}

/// Creates a VM + `FakeSpeechSynthesizer` pair for speech-path tests.
/// The fake records every `AVSpeechUtterance` passed to `speak()` and
/// never calls the delegate — tests call `vm.proactiveSpeakDidFinish`
/// directly to simulate synthesis completion.
@MainActor
private func makeVMWithFakeSynth() -> (VoiceSessionViewModel, FakeSpeechSynthesizer) {
    let fake = FakeSpeechSynthesizer()
    let vm = VoiceSessionViewModel(
        tenantId: "test-tenant",
        vin: "1FMCU0F70TEST0001",
        jwtProvider: { nil },
        synthesizer: fake
    )
    return (vm, fake)
}

/// Test double for `SpeechSynthesizing`. Records all utterances passed to `speak()`
/// and holds a `delegate` reference but never fires it automatically — tests control
/// synthesis-completion by calling `vm.proactiveSpeakDidFinish(cancelled:)` directly.
final class FakeSpeechSynthesizer: SpeechSynthesizing {
    var delegate: (any AVSpeechSynthesizerDelegate)?
    private(set) var capturedUtterances: [AVSpeechUtterance] = []

    func speak(_ utterance: AVSpeechUtterance) {
        capturedUtterances.append(utterance)
        // Intentionally does NOT call delegate.speechSynthesizer(_:didFinish:).
        // Tests that need synthesis-done behaviour call
        // `vm.proactiveSpeakDidFinish(cancelled: false)` directly.
    }
}


// MARK: - Never silent on a P0: per-alert de-duplication
//
// AVX issue 2026-12-10-p0-directive-addresses-signed-in-user. The server's directive
// gate and its 6 s fallback send `platform.speak` with the gate's `alertId`. A
// per-session text dedup made a SECOND P0 with the same directive silent (e.g. the
// proactive brake line spoken earlier, then the driver reports lost brakes).
//
// Mutations this suite catches:
//   M_A1. Dedup `.platformSpeakAlert` by text only → test_same_text_new_alert_is_spoken FAILS.
//   M_A2. No dedup for `.platformSpeakAlert` → test_same_alert_same_text_spoken_once FAILS.
//   M_A3. Decoder ignores `alertId` → test_decode_alert_id FAILS.

final class ProactiveP0AlertDedupTests: XCTestCase {

    func test_platform_speak_log_detail_names_nobody() {
        // AVX security review c2 S2: the directive can name a sole driver; the device
        // log gets its length only.
        let text = "Maya, this is an emergency — stop the vehicle, turn it off, get out."
        XCTAssertEqual(VoiceSessionViewModel.platformSpeakLogDetail(text), "len=\(text.count)")
        XCTAssertFalse(VoiceSessionViewModel.platformSpeakLogDetail(text).contains("Maya"))
    }

    func test_safety_directive_transcript_preview_names_nobody() {
        // AVX security review c3 S3: the on-screen directive line is the same text.
        let text = "Maya, this is an emergency — stop the vehicle, turn it off, get out."
        XCTAssertFalse(VoiceSessionViewModel.transcriptLogPreview(text, isSafetyDirective: true, limit: 60)
            .contains("Maya"))
        XCTAssertEqual(VoiceSessionViewModel.transcriptLogPreview("Okay.", isSafetyDirective: false, limit: 60), "Okay.")
    }

    @MainActor
    func test_same_alert_same_text_spoken_once() async {
        let (vm, fake) = makeVMWithFakeSynth()
        await vm.handle(event: .platformSpeakAlert(text: "Stop driving now.", alertId: "a1"))
        await vm.handle(event: .platformSpeakAlert(text: "Stop driving now.", alertId: "a1"))
        XCTAssertEqual(fake.capturedUtterances.count, 1,
                       "One alert's gate and fallback must never both speak.")
    }

    @MainActor
    func test_same_text_new_alert_is_spoken() async {
        let (vm, fake) = makeVMWithFakeSynth()
        await vm.handle(event: .platformSpeakAlert(text: "Stop driving now.", alertId: "a1"))
        await vm.handle(event: .platformSpeakAlert(text: "Stop driving now.", alertId: "a2"))
        XCTAssertEqual(fake.capturedUtterances.map(\.speechString),
                       ["Stop driving now.", "Stop driving now."],
                       "A later P0 with the same directive must not be silent.")
    }

    @MainActor
    func test_same_alert_more_protective_line_is_spoken() async {
        let (vm, fake) = makeVMWithFakeSynth()
        await vm.handle(event: .platformSpeakAlert(text: "Pump the brakes.", alertId: "a1"))
        await vm.handle(event: .platformSpeakAlert(text: "Get out now.", alertId: "a1"))
        XCTAssertEqual(fake.capturedUtterances.map(\.speechString), ["Pump the brakes.", "Get out now."])
    }

    func test_decode_alert_id() {
        let json = #"{"type":"platform.speak","text":"Stop driving now.","reason":"directive_gate_drop","alertId":"ab12cd34ef56"}"#
        guard case .platformSpeakAlert(let text, let alertId) = VSABidiClient.decodeServerEvent(json) else {
            return XCTFail("Expected .platformSpeakAlert")
        }
        XCTAssertEqual(text, "Stop driving now.")
        XCTAssertEqual(alertId, "ab12cd34ef56")
    }

    func test_decode_without_alert_id_is_the_plain_event() {
        let json = #"{"type":"platform.speak","text":"Stop driving now.","alertId":""}"#
        guard case .platformSpeak(let text) = VSABidiClient.decodeServerEvent(json) else {
            return XCTFail("Expected .platformSpeak for an empty alertId")
        }
        XCTAssertEqual(text, "Stop driving now.")
    }
}
