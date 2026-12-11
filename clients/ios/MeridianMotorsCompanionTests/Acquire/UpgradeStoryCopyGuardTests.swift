import XCTest

/// Screen text in the upgrade story must be true of this app and AVX (spec
/// `2026-12-07-ios-upgrade-flow-kiosk-parity`, Constraints). Scans the string literals
/// of the story's source files for phrases that claim a system, agent or market the
/// code doesn't have.
final class UpgradeStoryCopyGuardTests: XCTestCase {

    static let forbidden = [
        "Amazon Connect Decisions", "Connect Decisions", "Ex-showroom", "overnight",
        "Payment received", "payment received", "Payment Received", "Alcantara",
        "hear from your dealer", "Assigned to Plant",
        "₹", " km", "kilomet", "AI agent",
        "agent placed", "dealer will", "Maya", "Atlanta", "DEMO MODE", "VSA_",
    ]

    static var sourceFiles: [URL] {
        let tests = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let app = tests.deletingLastPathComponent().appendingPathComponent("MeridianMotorsCompanion")
        let story = app.appendingPathComponent("Views/Acquire/UpgradeStory")
        let names = (try? FileManager.default.contentsOfDirectory(atPath: story.path)) ?? []
        return names.filter { $0.hasSuffix(".swift") }.map { story.appendingPathComponent($0) } + [
            app.appendingPathComponent("Models/Acquire/UpgradeStoryCatalog.swift"),
            app.appendingPathComponent("Models/Acquire/UpgradeStoryState.swift"),
            app.appendingPathComponent("Theming/UpgradeStoryStyle.swift"),
            app.appendingPathComponent("Views/UpgradeOfferBanner.swift"),
            app.appendingPathComponent("Views/HomeStoryHero.swift"),
        ]
    }

    /// String literals outside comment lines.
    static func literals(in source: String) -> [String] {
        let rx = try! NSRegularExpression(pattern: #""((?:[^"\\]|\\.)*)""#)
        var out: [String] = []
        for line in source.components(separatedBy: "\n") {
            let t = line.trimmingCharacters(in: .whitespaces)
            if t.hasPrefix("//") { continue }
            let ns = line as NSString
            for m in rx.matches(in: line, range: NSRange(location: 0, length: ns.length)) {
                out.append(ns.substring(with: m.range(at: 1)))
            }
        }
        return out
    }

    func testStorySourcesAreFound() {
        XCTAssertGreaterThanOrEqual(Self.sourceFiles.count, 14)
        for url in Self.sourceFiles {
            XCTAssertTrue(FileManager.default.fileExists(atPath: url.path), url.lastPathComponent)
        }
    }

    func testNoForbiddenPhrasesInStoryText() throws {
        var hits: [String] = []
        for url in Self.sourceFiles {
            let text = try String(contentsOf: url, encoding: .utf8)
            for lit in Self.literals(in: text) {
                for phrase in Self.forbidden where lit.contains(phrase) {
                    hits.append("\(url.lastPathComponent): \"\(lit)\" contains \"\(phrase)\"")
                }
            }
        }
        XCTAssertEqual(hits, [])
    }

    func testGuardCatchesAPlantedPhrase() {
        // Positive control: the scanner sees a literal and skips comments.
        let sample = """
        let a = "Contacting Amazon Connect Decisions"
        // let b = "Ex-showroom"
        """
        let lits = Self.literals(in: sample)
        XCTAssertEqual(lits, ["Contacting Amazon Connect Decisions"])
    }

    func testGuardScansUpgradeOfferBannerAndHomeStoryHero() {
        // M4 mutant: guard skips HomeStoryHero.swift (or UpgradeOfferBanner.swift).
        let filenames = Self.sourceFiles.map(\.lastPathComponent)
        XCTAssertTrue(filenames.contains("UpgradeOfferBanner.swift"),
                      "copy guard must scan UpgradeOfferBanner.swift")
        XCTAssertTrue(filenames.contains("HomeStoryHero.swift"),
                      "copy guard must scan HomeStoryHero.swift")
    }

    func testGuardCatchesDemoModePhrase() {
        // DEMO MODE planted in a string literal must trip the forbidden check.
        let sample = #"let mode = "DEMO MODE""#
        let lits = Self.literals(in: sample)
        XCTAssertFalse(lits.isEmpty, "scanner should extract the DEMO MODE literal")
        let tripped = lits.contains(where: { lit in
            Self.forbidden.contains(where: { lit.contains($0) })
        })
        XCTAssertTrue(tripped, "'DEMO MODE' in a string literal must be caught by the guard")
    }
}
