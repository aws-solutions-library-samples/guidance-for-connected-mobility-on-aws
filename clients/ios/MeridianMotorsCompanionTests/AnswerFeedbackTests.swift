//
//  AnswerFeedbackTests.swift
//  MeridianMotorsCompanionTests
//
//  AVX spec 2026-11-10-oem-owner-assistant Task 5.4: up/down on each assistant answer
//  posts once to `/assistant/feedback`; the state is shown. Body pinned in the spec
//  folder's decisions-g5.md (01:54Z). Off until the route is deployed.
//

import XCTest
@testable import MeridianMotorsCompanion

@MainActor
final class AnswerFeedbackTests: XCTestCase {

    // UUID tail in hex letters: 12 digits in a row would match the publish scanner's account-ID pattern.
    private let sid = "vsa-ios-11111111-2222-3333-4444-AAAAAAAAAAAA"

    func testOnNowTheRouteIsDeployed() {
        // Flipped 2026-11-11: POST /assistant/feedback is live on staging (AVX decisions.md, prompt 413).
        XCTAssertTrue(OwnerAssistantFeatures.answerFeedbackEnabled)
    }

    func testOnePostWithTheContractBody() async throws {
        let transport = RecordingOwnerTransport(status: 204, body: "")
        let store = AnswerFeedbackStore(transport: transport)
        let answer = UUID()
        await store.rate(answer, .up, sessionId: sid, idToken: "id.tok.en")

        XCTAssertEqual(transport.calls.count, 1)
        let call = try XCTUnwrap(transport.calls.first)
        XCTAssertEqual(call.path, ["assistant", "feedback"])
        XCTAssertEqual(call.idToken, "id.tok.en")
        XCTAssertEqual(call.json as NSDictionary, [
            "sessionId": sid, "turnId": answer.uuidString, "rating": "up",
        ] as NSDictionary, "No owner field: the server takes the owner from the token.")
        XCTAssertEqual(store.status[answer], .saved(.up))
        XCTAssertFalse(store.canRate(answer))
    }

    func testSecondTapAfterSaveDoesNotPostAgain() async {
        let transport = RecordingOwnerTransport(status: 200, body: "{}")
        let store = AnswerFeedbackStore(transport: transport)
        let answer = UUID()
        await store.rate(answer, .down, sessionId: sid, idToken: "t")
        await store.rate(answer, .up, sessionId: sid, idToken: "t")
        await store.rate(answer, .down, sessionId: sid, idToken: "t")
        XCTAssertEqual(transport.calls.count, 1)
        XCTAssertEqual(store.status[answer], .saved(.down), "The first choice stands.")
    }

    func testEachAnswerHasItsOwnRating() async {
        let transport = RecordingOwnerTransport(status: 200, body: "{}")
        let store = AnswerFeedbackStore(transport: transport)
        let a = UUID(), b = UUID()
        await store.rate(a, .up, sessionId: sid, idToken: "t")
        await store.rate(b, .down, sessionId: sid, idToken: "t")
        XCTAssertEqual(transport.calls.map { $0.json["turnId"] as? String },
                       [a.uuidString, b.uuidString])
        XCTAssertEqual(transport.calls.map { $0.json["rating"] as? String }, ["up", "down"],
                       "Each post carries the rating that was tapped.")
        XCTAssertEqual(store.status[a], .saved(.up))
        XCTAssertEqual(store.status[b], .saved(.down))
    }

    func testFailureShowsAndCanRetry() async {
        let transport = RecordingOwnerTransport(status: 500, body: "{}")
        let store = AnswerFeedbackStore(transport: transport)
        let answer = UUID()
        await store.rate(answer, .up, sessionId: sid, idToken: "t")
        XCTAssertEqual(store.status[answer], .failed(.up))
        XCTAssertTrue(store.canRate(answer))

        transport.status = 200
        await store.rate(answer, .up, sessionId: sid, idToken: "t")
        XCTAssertEqual(store.status[answer], .saved(.up))
        XCTAssertEqual(transport.calls.count, 2)
    }

    func testThrownErrorIsAFailure() async {
        let transport = RecordingOwnerTransport()
        transport.error = URLError(.notConnectedToInternet)
        let store = AnswerFeedbackStore(transport: transport)
        let answer = UUID()
        await store.rate(answer, .down, sessionId: sid, idToken: "t")
        XCTAssertEqual(store.status[answer], .failed(.down))
    }

    func testNoSessionOrTokenNeverPosts() async {
        let transport = RecordingOwnerTransport()
        let store = AnswerFeedbackStore(transport: transport)
        let a = UUID(), b = UUID()
        await store.rate(a, .up, sessionId: nil, idToken: "t")
        await store.rate(b, .up, sessionId: sid, idToken: nil)
        XCTAssertTrue(transport.calls.isEmpty)
        XCTAssertEqual(store.status[a], .failed(.up))
        XCTAssertEqual(store.status[b], .failed(.up))
    }

    func testTwoQuickTapsPostOnce() async {
        let transport = SlowOwnerTransport()
        let store = AnswerFeedbackStore(transport: transport)
        let answer = UUID()
        // The first tap's post must be in flight before the second tap: two `async let`s may start in
        // either order, which made this test fail under load (prompt 413, 11-11) with no product bug.
        let first = Task { await store.rate(answer, .up, sessionId: sid, idToken: "t") }
        for _ in 0..<500 where transport.count == 0 { try? await Task.sleep(nanoseconds: 2_000_000) }
        XCTAssertEqual(transport.count, 1, "The first tap's post is in flight.")
        XCTAssertEqual(store.status[answer], .sending(.up))
        await store.rate(answer, .down, sessionId: sid, idToken: "t")
        await first.value
        XCTAssertEqual(transport.count, 1, "A tap while the first post is in flight must not post.")
        XCTAssertEqual(store.status[answer], .saved(.up))
    }

    func testViewShowsThumbsOnlyOnFinalAssistantAnswersInAnOwnerSession() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/AssistantTabView.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains(
            "OwnerAssistantFeatures.answerFeedbackEnabled && isOwnerSession && isSignedIn"))
        XCTAssertTrue(view.contains("if answerFeedbackAvailable, entry.role == \"assistant\","))
        XCTAssertTrue(view.contains("entry.isFinal, !entry.text.isEmpty,"))
        XCTAssertTrue(view.contains("vm.feedbackSessionId(for: entry.id) != nil {"),
            "Thumbs only on rows that have a session to file the rating under.")
        XCTAssertTrue(view.contains("let sessionId = viewModel?.feedbackSessionId(for: answerId)"),
            "A rating is filed under the row's own session, not whatever session is live now.")
    }
}

/// Answers 200 after 100 ms, counting posts.
final class SlowOwnerTransport: OwnerAssistantTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var _count = 0
    var count: Int { lock.withLock { _count } }

    func post(path: [String], json: Data, idToken: String) async throws -> (Data, Int) {
        lock.withLock { _count += 1 }
        try await Task.sleep(nanoseconds: 100_000_000)
        return (Data("{}".utf8), 200)
    }
}

/// Which session a voice answer's rating is filed under (review cycle 2 W1).
@MainActor
final class AnswerFeedbackSessionTests: XCTestCase {

    /// Appends one assistant answer the way the socket does. A user turn goes first: the
    /// VM hides assistant lines before the first user turn (priming suppression).
    private func assistantRow(_ vm: VoiceSessionViewModel, _ text: String) async -> UUID {
        if !vm.transcript.contains(where: { $0.role == "user" }) {
            await vm.handle(event: .transcript(role: "user", text: "Hi", isFinal: true))
        }
        let before = vm.transcript.count
        await vm.handle(event: .transcript(role: "assistant", text: text, isFinal: true))
        XCTAssertEqual(vm.transcript.count, before + 1, "the answer row must be appended")
        return vm.transcript.last?.id ?? UUID()
    }

    func testVoiceAnswerGetsTheLiveSession() async {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        vm.attachBidiSession("vsa-ios-AAAA")
        let row = await assistantRow(vm, "Your charge is 77 percent.")
        XCTAssertEqual(vm.feedbackSessionId(for: row), "vsa-ios-AAAA")
    }

    func testRowsBeforeAttachAreStampedOnAttach() async {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        let row = await assistantRow(vm, "Hello.")
        XCTAssertNil(vm.feedbackSessionId(for: row))
        vm.attachBidiSession("vsa-ios-BBBB")
        XCTAssertEqual(vm.feedbackSessionId(for: row), "vsa-ios-BBBB")
    }

    func testAfterDetachNewRowsHaveNoSessionAndOldRowsKeepTheirs() async {
        let vm = VoiceSessionViewModel(jwtProvider: { nil })
        vm.attachBidiSession("vsa-ios-CCCC")
        let before = await assistantRow(vm, "Before.")
        vm.attachBidiSession(nil)
        let after = await assistantRow(vm, "After.")
        XCTAssertEqual(vm.feedbackSessionId(for: before), "vsa-ios-CCCC")
        XCTAssertNil(vm.feedbackSessionId(for: after), "A row after teardown has no live session.")
        vm.attachBidiSession("vsa-ios-DDDD")
        XCTAssertEqual(vm.feedbackSessionId(for: before), "vsa-ios-CCCC",
                       "A later session never re-files an earlier row.")
    }

    func testTeardownAndConnectDetach() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let vm = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift"), encoding: .utf8)
        XCTAssertTrue(vm.contains("        player = nil\n        // Rows that appear after this belong to no session until the next connect.\n        attachBidiSession(nil)\n        requestedPersonaId = nil"),
            "tearDownActors must detach the live session and forget the asked persona.")
        XCTAssertTrue(vm.contains("if self.client === client {\n                attachBidiSession(connectedSessionId)"),
            "connect() attaches the handshake's id only if this client is still current.")
        XCTAssertTrue(vm.contains("    private(set) var transcript: [TranscriptEntry] = [] {\n        didSet { stampRowSessions() }"),
            "Rows are stamped as they appear.")
    }
}
