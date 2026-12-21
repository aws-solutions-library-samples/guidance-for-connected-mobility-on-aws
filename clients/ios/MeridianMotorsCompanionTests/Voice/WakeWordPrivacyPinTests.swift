import XCTest

/// Static pins for the wake word's privacy properties (spec `2026-11-12-hey-meridian`,
/// task 3.2). They read the shipped source files, so a later edit that adds a network path
/// or a background audio mode fails here even if no behavioural test covers it.
final class WakeWordPrivacyPinTests: XCTestCase {
    private static let appDir = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("MeridianMotorsCompanion")

    private static let wakeWordFiles = [
        "Voice/WakeWordDecision.swift", "Voice/WakeWordGate.swift", "Voice/WakeWordListener.swift",
        "Voice/WakeWordController.swift", "Services/WakeWordRouter.swift", "Services/AskMeridianIntent.swift",
        "Views/WakeWordListeningIndicator.swift",
    ]

    private func source(_ path: String) throws -> String {
        try String(contentsOf: Self.appDir.appendingPathComponent(path), encoding: .utf8)
    }

    /// Code only: drops `//` comments so a doc comment naming a forbidden API doesn't count.
    private func code(_ path: String) throws -> String {
        try source(path).split(separator: "\n", omittingEmptySubsequences: false)
            .map { line -> Substring in
                guard let r = line.range(of: "//") else { return line }
                return line[..<r.lowerBound]
            }
            .joined(separator: "\n")
    }

    /// The function body starting at `signature`, up to the first line that closes it at
    /// the same indentation.
    private func body(of signature: String, in text: String) throws -> String {
        let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        let start = try XCTUnwrap(lines.firstIndex { $0.contains(signature) }, "no \(signature)")
        let indent = lines[start].prefix { $0 == " " }
        let end = try XCTUnwrap(lines[(start + 1)...].firstIndex { $0 == indent + "}" }, "no end of \(signature)")
        return lines[start...end].joined(separator: "\n")
    }

    /// No audio leaves before detection: nothing in the wake-word path can reach the network
    /// or the voice session's uplink, and no speech recognizer (which may use a server) is used.
    func testWakeWordFilesHaveNoNetworkOrUplinkPath() throws {
        let forbidden = ["URLSession", "URLRequest", "NWConnection", "WebSocket", "VSABidiClient",
                         "sendAudioChunk", "SFSpeechRecognizer", "SpeechAnalyzer", "AudioCapture("]
        for file in Self.wakeWordFiles {
            let text = try code(file)
            for word in forbidden {
                XCTAssertFalse(text.contains(word), "\(file) contains \(word)")
            }
        }
    }

    func testTheMicrophoneSourceNeverAsksForPermission() throws {
        let text = try code("Voice/WakeWordListener.swift")
        for word in ["requestRecordPermission", "requestPermission", "requestAuthorization"] {
            XCTAssertFalse(text.contains(word), word)
        }
    }

    /// App Review 2.5.4: no background audio mode, so the app can't keep the microphone open
    /// behind the lock screen.
    func testNoBackgroundAudioMode() throws {
        let plist = try XCTUnwrap(NSDictionary(contentsOf: Self.appDir.appendingPathComponent("Info.plist")))
        let modes = plist["UIBackgroundModes"] as? [String] ?? []
        XCTAssertFalse(modes.contains("audio"), "\(modes)")
        XCTAssertFalse(modes.contains("voip"), "\(modes)")
    }

    /// PRD M4: the wake path only opens the Assistant listening. It never carries a P0 open
    /// reason, a typed seed message or a finding anchor.
    func testWakePresentationSetsNoReasonSeedOrAnchor() throws {
        let handler = try body(of: "private func handleWakeWordPending()", in: try code("Views/MainTabView.swift"))
        for assigned in ["assistantOpenReason =", "assistantInitialMessage =", "assistantInitialFindingId =",
                         "assistantDiscoverSessionId =", "assistantDiscoverFocusedModelId ="] {
            XCTAssertFalse(handler.contains(assigned), "wake path assigns \(assigned)")
        }
        XCTAssertTrue(handler.contains("isAssistantPresented = true"))
    }

    /// C1: a P0 push re-presenting the Assistant clears the wake word's `startListening`, so
    /// the P0 session never opens the microphone by itself (the AssistantTabView guard is the
    /// second line, tested in WakeWordPresentationTests).
    func testP0PresentationClearsStartListening() throws {
        let opener = try body(of: "private func openAssistantIfReasonSet()", in: try code("Views/MainTabView.swift"))
        XCTAssertTrue(opener.contains("assistantStartListening = false"))
        XCTAssertTrue(opener.contains("isAssistantPresented = true"))
    }

    /// Every place that opens the Assistant, other than the wake/Siri handler, opens it not
    /// listening: each `isAssistantPresented = true` outside `handleWakeWordPending` is
    /// directly preceded by `assistantStartListening = false`.
    func testEveryOtherOpenSiteClearsStartListening() throws {
        let text = try code("Views/MainTabView.swift")
        let handler = try body(of: "private func handleWakeWordPending()", in: text)
        let rest = text.replacingOccurrences(of: handler, with: "")
        let lines = rest.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
        let sites = lines.indices.filter { lines[$0] == "isAssistantPresented = true" }
        XCTAssertGreaterThanOrEqual(sites.count, 8, "found \(sites.count) open sites")
        for i in sites {
            XCTAssertEqual(lines[i - 1], "assistantStartListening = false", "open site at stripped line \(i)")
        }
    }

    /// Review cycle 2 Critical 2: MainTabView must tell the decision the truth about the cover,
    /// and must not present over it even if the decision says so.
    func testWakeHandlerPassesTheRealCoverStateAndGuards() throws {
        let handler = try body(of: "private func handleWakeWordPending()", in: try code("Views/MainTabView.swift"))
        XCTAssertTrue(handler.contains("assistantPresented: isAssistantPresented)"))
        XCTAssertTrue(handler.contains("guard !isAssistantPresented else { return }"))
    }

    /// Review cycle 2 Warning 5 (cycle 1 C3): the wake word counts the Assistant as open until
    /// the closed Assistant's session has been torn down.
    func testClosingAssistantHoldsTheWakeWordOff() throws {
        let text = try code("Views/MainTabView.swift")
        let push = try body(of: "private func pushWakeWordInputs()", in: text)
        XCTAssertTrue(push.contains("$0.assistantPresented = isAssistantPresented || assistantClosing"))
        let onClose = try XCTUnwrap(text.range(of: ".onChange(of: isAssistantPresented) { _, presented in"))
        XCTAssertTrue(String(text[onClose.lowerBound...].prefix(400)).contains("assistantClosing = true"))
        let dismiss = try XCTUnwrap(text.range(of: "cover-dismiss re-warming fresh voice session"))
        XCTAssertTrue(String(text[dismiss.lowerBound...].prefix(700)).contains("assistantClosing = false"))
    }

    /// Review cycle 3 Critical 1, cycle 4 Critical 1: the Siri listen-in-place handler is a
    /// `guard` on `shouldListenNow`, with the view's real open reason and its own VM (callback
    /// included), before `talkStart()`. Pinned as the whole clause: Swift makes a guard's `else`
    /// exit, so `talkStart()` is reachable only when the call returns true, and a negated or
    /// `if`-rewritten check no longer matches.
    func testSiriListenHandlerChecksP0AndBusyOnItsOwnSession() throws {
        let text = try code("Views/AssistantTabView.swift")
        let start = try XCTUnwrap(text.range(of: ".onChange(of: listenToken) { _, token in"))
        let handler = String(text[start.lowerBound...].prefix(900))
        let flat = handler.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        let clause = "{ _, token in guard token != nil, let vm = viewModel, "
            + "AssistantTabView.shouldListenNow(openReason: openReason, state: vm.state, "
            + "isTalking: vm.isTalking, handoffActive: vm.handoffIsActive, "
            + "callbackRinging: vm.isCallbackRinging) else {"
        XCTAssertTrue(flat.contains(clause), "the Siri handler's guard clause changed:\n\(flat.prefix(400))")
        let guardAt = try XCTUnwrap(handler.range(of: "shouldListenNow"))
        let talkAt = try XCTUnwrap(handler.range(of: "await vm.talkStart()"))
        XCTAssertLessThan(guardAt.lowerBound, talkAt.lowerBound, "guard before talkStart")
        // Re-check Suggestion 1: the guard's `else` (the "ignored" branch) must not start listening.
        let end = try XCTUnwrap(text.range(of: ".onDisappear", range: start.upperBound..<text.endIndex))
        let wholeHandler = String(text[start.lowerBound..<end.lowerBound])
        XCTAssertEqual(wholeHandler.components(separatedBy: "talkStart(").count - 1, 1,
                       "the Siri handler must call talkStart exactly once, after the guard")
    }

    /// Cycle 3 Suggestion 1, cycle 4 Suggestion 2: each close's teardown clears only its own
    /// hold. The clear and the push both sit inside the generation check, and it is the
    /// teardown's only clear (cycle 4 re-check Suggestion 2).
    func testCloseGenerationGuardsTheTeardownClear() throws {
        let text = try code("Views/MainTabView.swift")
        let dismiss = try XCTUnwrap(text.range(of: "cover-dismiss re-warming fresh voice session"))
        let flat = String(text[dismiss.lowerBound...].prefix(900))
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
        XCTAssertTrue(flat.contains(
            "if assistantCloseGeneration == closeGeneration { assistantClosing = false pushWakeWordInputs() }"),
            "the teardown's hold clear moved out of the generation check")
        let taskStart = try XCTUnwrap(text.range(of: "let closeGeneration = assistantCloseGeneration"))
        let taskEnd = try XCTUnwrap(text.range(of: "}) {", range: taskStart.upperBound..<text.endIndex))
        let teardown = String(text[taskStart.lowerBound..<taskEnd.lowerBound])
        XCTAssertEqual(teardown.components(separatedBy: "assistantClosing = false").count - 1, 1,
                       "the teardown must clear the hold only inside the generation check")
    }

    /// Cycle 4 Suggestion 1: Account shows the controller's denied and gave-up messages.
    func testAccountShowsTheDeniedAndGaveUpMessages() throws {
        let flat = try code("Views/AccountTabView.swift")
            .split(whereSeparator: \.isWhitespace).joined(separator: " ")
        XCTAssertTrue(flat.contains("if let denied = wakeWordController.permissionDeniedMessage {"))
        XCTAssertTrue(flat.contains("Text(denied)"))
        XCTAssertTrue(flat.contains(
            "} else if let stopped = wakeWordController.stoppedMessageIfGaveUp { Text(stopped)"))
    }

    /// The listening start in the Assistant calls the mic button's own `talkStart()` and
    /// sends nothing itself.
    func testStartListeningCallsTalkStartOnly() throws {
        let text = try code("Views/AssistantTabView.swift")
        let start = try XCTUnwrap(text.range(of: "AssistantTabView.shouldStartListening("))
        let block = String(text[start.lowerBound...].prefix(600))
        XCTAssertTrue(block.contains("await vm.talkStart()"))
        XCTAssertFalse(block.contains("sendText"))
        XCTAssertFalse(block.contains("sendAudioChunk"))
    }

    /// Security review cycle 1 S1: MainTabView passes the real sign-in state to the decision.
    func testWakeHandlerPassesTheRealSignInState() throws {
        let handler = try body(of: "private func handleWakeWordPending()", in: try code("Views/MainTabView.swift"))
        XCTAssertTrue(handler.contains("if case .signedIn = session.authState { signedIn = true } else { signedIn = false }"))
        XCTAssertTrue(handler.contains("signedIn: signedIn,"))
    }

    /// Security review cycle 1 W2 / S2: the system microphone prompt the owner sees at opt-in
    /// describes both uses, and agrees with the Account footer that the wake word sends
    /// nothing. Read from the built app, which is what iOS shows.
    func testMicrophonePromptDescribesTheWakeWordAndTheVoiceSession() throws {
        let text = try XCTUnwrap(Bundle.main.object(forInfoDictionaryKey: "NSMicrophoneUsageDescription") as? String)
        for needle in ["streamed", "Hey Meridian", "listens on this phone", "nothing is sent until you say it"] {
            XCTAssertTrue(text.contains(needle), "microphone prompt lacks \"\(needle)\": \(text)")
        }
        let footer = try source("Views/AccountTabView.swift")
        XCTAssertTrue(footer.contains("Nothing is sent until you say it."))
    }
}
