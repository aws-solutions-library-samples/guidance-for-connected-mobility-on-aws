//
//  AssistantMarkdownTests.swift
//  MeridianMotorsCompanionTests
//
//  Prompt 430 (video o3's P9 take, 2026-11-11): the photo answer showed "**Your box:**"
//  and "- " list markers as text. Assistant bubbles render basic markdown for owners and
//  fleet users alike; text with no markdown is unchanged character for character.
//

import XCTest
@testable import MeridianMotorsCompanion

final class AssistantMarkdownTests: XCTestCase {

    private func chars(_ s: String) -> String {
        String(AssistantMarkdown.attributed(s).characters)
    }

    private func isBold(_ a: AttributedString, _ needle: String) -> Bool {
        guard let r = a.range(of: needle) else { return false }
        return a[r].runs.allSatisfy {
            $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true
        }
    }

    /// Shaped like the P9 answer (take notes, 18:22Z).
    private let photoAnswer = """
        Good news — your box should fit! ✅

        **Your box:** 30 x 20 x 16 in

        **Trunk opening:**
        - Width: 44 in
        - Height: 23.5 in
        - Load floor length: 48 in

        It fits without needing to fold the rear seats.
        """

    func testThePhotoAnswerShowsNoMarkers() {
        let a = AssistantMarkdown.attributed(photoAnswer)
        XCTAssertEqual(String(a.characters), """
            Good news — your box should fit! ✅

            Your box: 30 x 20 x 16 in

            Trunk opening:
            • Width: 44 in
            • Height: 23.5 in
            • Load floor length: 48 in

            It fits without needing to fold the rear seats.
            """)
        XCTAssertTrue(isBold(a, "Your box:"))
        XCTAssertTrue(isBold(a, "Trunk opening:"))
        XCTAssertFalse(isBold(a, "30 x 20 x 16 in"))
        XCTAssertFalse(isBold(a, "Good news"))
    }

    func testLineBreaksAreKept() {
        XCTAssertEqual(chars("One.\nTwo.\n\nThree."), "One.\nTwo.\n\nThree.")
    }

    func testPlainTextIsUnchanged() {
        // The P0A80 spoken directive, as narrated: must reach the bubble word for word.
        let directive = "Marcus, this is an emergency — stop the vehicle, turn it off, get out, "
            + "move at least fifty feet away, and call nine-one-one now."
        XCTAssertEqual(chars(directive), directive)
        XCTAssertEqual(AssistantMarkdown.attributed(directive).runs.count, 1, "no styling either")
        for s in ["-5 °C outside", "a - b - c", "#1 pick", "Code P0A80, 23.5 in", "1. Measure the box",
                  "30*20*16 in", "30~40 psi or 50~60 psi", "5 * 3 = 15", "Price* excludes tax",
                  "tire_pressure_psi", "_", "~44 in wide", ">40 psi is too high", "> 40 psi is too high",
                  ">-5 °C overnight", "> -5 °C is fine", "> $40 is the cap", "30cm*20cm*16cm",
                  ">=40 psi is too high", "30 in*20 in*16 in", "50% off, x^2, [1]"] {
            XCTAssertEqual(chars(s), s)
            let runs = AssistantMarkdown.attributed(s).runs
            XCTAssertEqual(runs.count, 1, s)
            XCTAssertNil(runs.first?.inlinePresentationIntent, s)
        }
        // An escape the model already wrote isn't doubled.
        XCTAssertEqual(chars("\\~44 in wide"), "~44 in wide")
    }

    func testCodeSpansAreNotEscaped() throws {
        let a = AssistantMarkdown.attributed("Box `30*20*16 in`, gap `~2 in`")
        XCTAssertEqual(String(a.characters), "Box 30*20*16 in, gap ~2 in")
        let code = try XCTUnwrap(a.range(of: "30*20*16 in"))
        XCTAssertTrue(a[code].runs.allSatisfy { $0.inlinePresentationIntent?.contains(.code) == true })
    }

    func testListMarkersBecomeBullets() {
        XCTAssertEqual(chars("- a\n* b\n+ c"), "• a\n• b\n• c")
        XCTAssertEqual(chars("  - nested"), "  • nested")
        XCTAssertEqual(chars("* **Bold** item"), "• Bold item")
    }

    func testHeadingsBecomeBoldLines() {
        let a = AssistantMarkdown.attributed("## Fit check ##\nIt fits.")
        XCTAssertEqual(String(a.characters), "Fit check\nIt fits.")
        XCTAssertTrue(isBold(a, "Fit check"))
        XCTAssertEqual(chars("## #1 pick"), "#1 pick")
        XCTAssertEqual(chars("# C#"), "C#")
    }

    func testRulesAndQuoteMarkersAreDropped() {
        XCTAssertEqual(chars("Above\n---\nBelow"), "Above\nBelow")
        XCTAssertEqual(chars("Above\n- - -\nBelow"), "Above\nBelow")
        XCTAssertEqual(chars("> Quoted line"), "Quoted line")
    }

    func testDoubleTildeIsStillStrikethrough() throws {
        let a = AssistantMarkdown.attributed("was ~~$40~~ now $30")
        XCTAssertEqual(String(a.characters), "was $40 now $30")
        let struck = try XCTUnwrap(a.range(of: "$40"))
        XCTAssertTrue(a[struck].runs.allSatisfy { $0.inlinePresentationIntent?.contains(.strikethrough) == true })
    }

    func testItalicsAndCode() throws {
        let a = AssistantMarkdown.attributed("An *estimate* from `the manual`")
        XCTAssertEqual(String(a.characters), "An estimate from the manual")
        let estimate = try XCTUnwrap(a.range(of: "estimate"))
        XCTAssertTrue(a[estimate].runs.allSatisfy { $0.inlinePresentationIntent?.contains(.emphasized) == true })
        let manual = try XCTUnwrap(a.range(of: "the manual"))
        XCTAssertTrue(a[manual].runs.allSatisfy { $0.inlinePresentationIntent?.contains(.code) == true })
    }

    func testTablesAreFlattened() {
        let text = chars("| Dimension | Value |\n|---|---|\n| Width | 44 in |")
        XCTAssertFalse(text.contains("|"), text)
        XCTAssertTrue(text.contains("Width") && text.contains("44 in"), text)
    }

    func testLinksKeepTheirWordsButAreNotTappable() {
        let a = AssistantMarkdown.attributed("See [the manual](https://example.com/manual).")
        XCTAssertEqual(String(a.characters), "See the manual.")
        XCTAssertTrue(a.runs.allSatisfy { $0.link == nil })
    }

    /// The view: assistant bubbles go through the renderer, the user's words don't.
    func testViewRendersOnlyAssistantBubbles() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/AssistantTabView.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains(
            "role == \"assistant\" ? Text(AssistantMarkdown.attributed(text)) : Text(verbatim: text)"))
        XCTAssertTrue(view.contains("bubbleText(role: role, text: displayText(text, isFinal: isFinal))"))
        XCTAssertFalse(view.contains("Text(displayText(text, isFinal: isFinal))"))
    }
}
