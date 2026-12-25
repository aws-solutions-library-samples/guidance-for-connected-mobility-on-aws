import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for the upgrade story find / match blocks
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`, T2.3).
final class UpgradeStoryFindMatchTests: XCTestCase {

    // MARK: - Helpers

    private func offer(price: String? = "$66,400") -> AcquireConfig.UpgradeOffer {
        AcquireConfig.UpgradeOffer(
            offerId: "o1", modelName: "2027 Meridian Trailwind", rationale: nil,
            price: price, imageUrl: nil, testRideAvailable: nil, finance: nil,
            specComparison: nil, tradeInCredit: "$44,200", loyaltyDiscount: "$3,000",
            loyaltyBasis: nil, priceAfterLoyalty: nil, monthly: nil,
            validUntil: nil, disclosure: nil, ivePackage: nil)
    }

    private func trim(_ id: String) -> UpgradeStoryCatalog.Trim {
        UpgradeStoryCatalog.trim(id: id)!
    }

    // MARK: - MUST 1: find list order and highlight

    func testFindListOrderEqualsRanked() {
        let ordered = UpgradeStoryFindScreen.listOrder()
        XCTAssertEqual(
            ordered.map(\.id),
            ["trailwind-sport", "trailwind-sport-s", "trailwind-sport-t", "trailwind-rwd"]
        )
    }

    func testOnlyFirstCardIsHighlighted() {
        let ranked = UpgradeStoryFindScreen.listOrder()
        for (idx, t) in ranked.enumerated() {
            let want = idx == 0
            XCTAssertEqual(
                UpgradeStoryFindScreen.isHighlighted(trim: t, ranked: ranked),
                want,
                "Card '\(t.id)' at index \(idx): expected highlighted=\(want)"
            )
        }
    }

    // MARK: - MUST 2: selecting second card sets state.trim via the extracted helper

    func testSelectSecondCardSetsTrim() {
        let state = UpgradeStoryState(offer: offer(), acquire: nil)
        let ranked = UpgradeStoryCatalog.ranked()
        let second = ranked[1]
        UpgradeStoryFindScreen.select(second, in: state)
        XCTAssertEqual(state.trim.id, second.id)
    }

    // MARK: - MUST F1.7a-3: selecting second card also sets state.colour to that card's colour

    func testSelectSecondCardSetsColour() {
        let state = UpgradeStoryState(offer: offer(), acquire: nil)
        let ranked = UpgradeStoryCatalog.ranked()
        let second = ranked[1]  // index 1
        UpgradeStoryFindScreen.select(second, in: state)
        // cardColour(index: 1) → .gray; catalog colour with id .gray → "Gray Metallic"
        let expectedStoryColour = UpgradeStoryFindScreen.cardColour(index: 1)
        XCTAssertEqual(state.colour.id, expectedStoryColour,
                       "state.colour.id should match the find card's colour")
    }

    func testCardColourRotation() {
        // Kiosk order (user, 2026-12-08: consistency with the kiosk): the top match is
        // black, then white, gray, silver; wraps around. The offer sheet's terms are
        // worked out from the same default path, so they still agree with review.
        XCTAssertEqual(UpgradeStoryFindScreen.cardColour(index: 0), .black)
        XCTAssertEqual(UpgradeStoryFindScreen.cardColour(index: 1), .white)
        XCTAssertEqual(UpgradeStoryFindScreen.cardColour(index: 2), .gray)
        XCTAssertEqual(UpgradeStoryFindScreen.cardColour(index: 3), .silver)
        XCTAssertEqual(UpgradeStoryFindScreen.cardColour(index: 4), .black)  // wraps
    }

    func testSelectColourMapsToExistingCatalogColour() {
        // Every card colour in the rotation must resolve to a catalog Colour.
        let state = UpgradeStoryState(offer: offer(), acquire: nil)
        let ranked = UpgradeStoryCatalog.ranked()
        for (index, trim) in ranked.enumerated() {
            UpgradeStoryFindScreen.select(trim, in: state)
            let expectedId = UpgradeStoryFindScreen.cardColour(index: index)
            XCTAssertEqual(state.colour.id, expectedId,
                           "trim at index \(index) should set colour to \(expectedId.rawValue)")
        }
    }

    // MARK: - MUST 3: summary strings

    func testSummarySport() {
        XCTAssertEqual(
            UpgradeStoryMatchScreen.summary(for: trim("trailwind-sport")),
            "Has 5 of your 6 priorities"
        )
    }

    func testSummaryRWD() {
        XCTAssertEqual(
            UpgradeStoryMatchScreen.summary(for: trim("trailwind-rwd")),
            "Has 2 of your 6 priorities"
        )
    }

    // MARK: - MUST 4: rows for Sport — 6 priorities, panoramic false, first 3 must-have

    func testRowsForGRCount() {
        let rows = UpgradeStoryMatchScreen.rows(for: trim("trailwind-sport"))
        XCTAssertEqual(rows.count, 6)
    }

    func testRowsForGRPriorityOrder() {
        let rows = UpgradeStoryMatchScreen.rows(for: trim("trailwind-sport"))
        let expected = UpgradeStoryCatalog.priorities.map(\.displayName)
        XCTAssertEqual(rows.map(\.name), expected)
    }

    func testRowsForGRPanoramicRoofIsMissing() {
        let rows = UpgradeStoryMatchScreen.rows(for: trim("trailwind-sport"))
        let panoramic = rows.first {
            $0.name == UpgradeStoryCatalog.Feature.panoramicRoof.displayName
        }
        XCTAssertNotNil(panoramic)
        XCTAssertFalse(panoramic!.has)
    }

    func testRowsForGRExactlyFirstThreeMustHave() {
        let rows = UpgradeStoryMatchScreen.rows(for: trim("trailwind-sport"))
        XCTAssertEqual(rows.prefix(3).map(\.mustHave), [true, true, true])
        XCTAssertEqual(rows.suffix(3).map(\.mustHave), [false, false, false])
    }

    // MARK: - MUST 5: card prices

    func testCardPriceGRTWithBase() {
        // Sport T priceAdder = +5,400; base = 66,400 → 71,800
        XCTAssertEqual(
            UpgradeStoryFindScreen.cardPrice(for: trim("trailwind-sport-t"), base: 66_400),
            "$71,800"
        )
    }

    func testCardPriceNilBaseReturnsNil() {
        XCTAssertNil(UpgradeStoryFindScreen.cardPrice(for: trim("trailwind-sport-t"), base: nil))
    }

    // MARK: - K5 MUST 1: tabs split

    func testTabsLocalContainsInStockOnly() {
        let t = UpgradeStoryFindScreen.tabs()
        XCTAssertTrue(t.local.allSatisfy { $0.availability == .inStock },
                      "Local Inventory tab must contain only inStock trims")
        // ranked order: Sport S (77%), Sport T (66%), RWD (33%)
        XCTAssertEqual(t.local.map(\.id), ["trailwind-sport-s", "trailwind-sport-t", "trailwind-rwd"])
    }

    func testTabsProductionContainsFinalAssemblyOnly() {
        let t = UpgradeStoryFindScreen.tabs()
        XCTAssertTrue(t.production.allSatisfy { $0.availability == .finalAssembly },
                      "Production tab must contain only finalAssembly trims")
        // Only Sport is in final assembly
        XCTAssertEqual(t.production.map(\.id), ["trailwind-sport"])
    }

    // Top match (trailwind-sport) has .finalAssembly → initial tab is production.
    func testInitialTabIsProductionBecauseTopMatchIsFinalAssembly() {
        XCTAssertEqual(UpgradeStoryFindScreen.initialTab(), .production)
    }

    // M4 guard: a trim at the front of the Local tab uses full-rank index for colour,
    // not its within-tab index. Sport S is tab-local index 0 (→ black) but full-rank 1 (→ white).
    func testCardColourForLocalTrimUsesFullRankIndex() {
        let t = UpgradeStoryFindScreen.tabs()
        guard let grS = t.local.first else { return XCTFail("local tab is empty") }
        XCTAssertEqual(grS.id, "trailwind-sport-s", "pre-condition: first local trim is Sport S")
        // Full rank index 1 → white.  Tab index 0 would give black — that is M4.
        XCTAssertEqual(UpgradeStoryFindScreen.cardColourForTrim(grS), .white,
                       "Sport S at full rank 1 must use colour white, not black (tab-index 0)")
    }

    // MARK: - K5 MUST 3: featureRows pinned for Sport and RWD

    func testFeatureRowsSport() {
        let rows = UpgradeStoryMatchScreen.featureRows(trim("trailwind-sport"))
        XCTAssertEqual(rows.count, 4)
        XCTAssertEqual(rows[0].label, "Drive");      XCTAssertEqual(rows[0].value, "All-wheel drive")
        XCTAssertEqual(rows[1].label, "Range");      XCTAssertEqual(rows[1].value, "330 mi")
        XCTAssertEqual(rows[2].label, "Charging");   XCTAssertEqual(rows[2].value, "250 kW fast charging")
        XCTAssertEqual(rows[3].label, "Roof rails"); XCTAssertEqual(rows[3].value, "Yes")
    }

    func testFeatureRowsRWD() {
        let rows = UpgradeStoryMatchScreen.featureRows(trim("trailwind-rwd"))
        XCTAssertEqual(rows.count, 4)
        XCTAssertEqual(rows[0].label, "Drive");      XCTAssertEqual(rows[0].value, "Rear-wheel drive")
        XCTAssertEqual(rows[1].label, "Range");      XCTAssertEqual(rows[1].value, "345 mi")
        XCTAssertEqual(rows[2].label, "Charging");   XCTAssertEqual(rows[2].value, "250 kW fast charging")
        XCTAssertEqual(rows[3].label, "Roof rails"); XCTAssertEqual(rows[3].value, "No")
    }
}
