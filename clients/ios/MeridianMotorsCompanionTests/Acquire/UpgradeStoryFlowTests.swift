import XCTest
@testable import MeridianMotorsCompanion

/// Block order of the upgrade story: the kiosk's order after Home and the offer sheet.
final class UpgradeStoryFlowTests: XCTestCase {

    func testBlocksAreTheKioskOrder() {
        XCTAssertEqual(UpgradeStoryFlow.Block.allCases.map(\.name),
                       ["upgrade", "trade-in", "find-vehicle", "vehicle-match", "configure",
                        "delivery", "planning", "review", "order-placed", "tracking"])
    }

    func testNextWalksEveryBlockOnce() {
        var seen: [UpgradeStoryFlow.Block] = []
        var b: UpgradeStoryFlow.Block? = .upgrade
        while let cur = b { seen.append(cur); b = cur.next }
        XCTAssertEqual(seen, UpgradeStoryFlow.Block.allCases)
    }

    func testNoBackFromFirstBlockOrAfterTheReservation() {
        XCTAssertNil(UpgradeStoryFlow.Block.upgrade.previous)
        XCTAssertNil(UpgradeStoryFlow.Block.orderPlaced.previous)
        XCTAssertNil(UpgradeStoryFlow.Block.tracking.previous)
        XCTAssertEqual(UpgradeStoryFlow.Block.review.previous, .planning)
        XCTAssertEqual(UpgradeStoryFlow.Block.tradeIn.previous, .upgrade)
    }
}
