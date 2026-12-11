import XCTest
@testable import MeridianMotorsCompanion

/// The rule that turns per-window model scores into a wake (spec `2026-11-12-hey-meridian`).
final class WakeWordDecisionTests: XCTestCase {
    private let hop = 0.195

    private func feed(_ scores: [Double], into d: inout WakeWordDecision, start: Double = 1.0) -> [Int] {
        var fired: [Int] = []
        for (i, s) in scores.enumerated() where d.observe(score: s, windowEnd: start + Double(i) * hop) {
            fired.append(i)
        }
        return fired
    }

    func testOneHighWindowDoesNotFire() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.1, 0.99, 0.2, 0.1], into: &d), [])
    }

    func testTwoConsecutiveHighWindowsFireOnTheSecond() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.1, 0.95, 0.97, 0.1], into: &d), [2])
    }

    func testScoreEqualToThresholdCounts() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.9, 0.9], into: &d), [1])
    }

    func testScoreJustBelowThresholdBreaksTheRun() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.95, 0.8999, 0.95, 0.1], into: &d), [])
    }

    /// "Hey, Meridian of Portland": the window ending inside "of" scores low and vetoes.
    func testFollowingWordVetoesASingleHighWindow() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.2, 0.96, 0.3, 0.1, 0.05], into: &d), [])
    }

    func testRefractoryBlocksASecondWakeThenAllowsOneAfter() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        // Fires at index 1 (t = 1.195). High scores keep coming: nothing until t >= 3.195.
        let scores = Array(repeating: 0.99, count: 20)
        let fired = feed(scores, into: &d)
        XCTAssertEqual(fired.first, 1)
        XCTAssertEqual(fired.count, 2, "one wake, then exactly one more after the refractory period: \(fired)")
        let second = 1.0 + Double(fired[1]) * hop
        XCTAssertGreaterThanOrEqual(second - (1.0 + hop), 2.0)
        XCTAssertLessThan(second - (1.0 + hop), 2.0 + 3 * hop)
    }

    func testNaNScoreCountsAsBelowThreshold() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.95, .nan, 0.95], into: &d), [])
    }

    func testResetForgetsTheRunAndTheRefractoryPeriod() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 2, refractory: 2))
        XCTAssertEqual(feed([0.95, 0.95], into: &d), [1])
        d.reset()
        // A new stream restarts at time 0, earlier than the last fire: it must still fire.
        XCTAssertEqual(feed([0.95, 0.95], into: &d, start: 0), [1])
        XCTAssertNil(WakeWordDecision().lastFireAt)
    }

    func testConsecutiveBelowOneIsTreatedAsOne() {
        var d = WakeWordDecision(config: .init(threshold: 0.9, consecutive: 0, refractory: 2))
        XCTAssertEqual(feed([0.95], into: &d), [0])
    }

    /// Pins the shipped values to the ones the accuracy check measured (decisions.md).
    func testStandardConfigIsTheMeasuredOne() {
        XCTAssertEqual(WakeWordDecision.Config.standard,
                       .init(threshold: 0.9, consecutive: 2, refractory: 2.0))
    }
}
