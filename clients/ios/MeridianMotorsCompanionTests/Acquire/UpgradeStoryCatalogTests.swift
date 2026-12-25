import XCTest
@testable import MeridianMotorsCompanion

/// Fixed rules behind the upgrade story's find / match / configure / review blocks
/// (`UpgradeStoryCatalog`, `UpgradeStoryState`). The screens say these are rules, so
/// the rules are pinned here.
final class UpgradeStoryCatalogTests: XCTestCase {

    private func offer(model: String = "2027 Meridian Trailwind", price: String? = "$66,400",
                       loyalty: String? = "$3,000") -> AcquireConfig.UpgradeOffer {
        AcquireConfig.UpgradeOffer(
            offerId: "o1", modelName: model, rationale: nil, price: price, imageUrl: nil,
            testRideAvailable: nil, finance: nil, specComparison: nil, tradeInCredit: "$44,200",
            loyaltyDiscount: loyalty, loyaltyBasis: nil, priceAfterLoyalty: nil, monthly: nil,
            validUntil: nil, disclosure: nil, ivePackage: nil)
    }

    // MARK: Match rule

    func testMatchScoresWeightMustHavesDouble() {
        let s = Dictionary(uniqueKeysWithValues: UpgradeStoryCatalog.trims.map { ($0.id, UpgradeStoryCatalog.matchScore($0)) })
        XCTAssertEqual(s["trailwind-sport"], 89)    // 8 of 9
        XCTAssertEqual(s["trailwind-sport-s"], 78)  // 7 of 9
        XCTAssertEqual(s["trailwind-sport-t"], 67)  // 6 of 9
        XCTAssertEqual(s["trailwind-rwd"], 33)   // 3 of 9
    }

    func testRankedIsByScoreThenPrice() {
        XCTAssertEqual(UpgradeStoryCatalog.ranked().map(\.id),
                       ["trailwind-sport", "trailwind-sport-s", "trailwind-sport-t", "trailwind-rwd"])
    }

    func testRankTieBreaksOnLowerPrice() {
        // Same features → same score; the cheaper trim ranks first whatever the input order.
        let a = UpgradeStoryCatalog.Trim(id: "b", name: "B", priceAdder: 100, features: [.allWheelDrive],
                                         availability: .inStock, rangeMiles: 1)
        let b = UpgradeStoryCatalog.Trim(id: "a", name: "A", priceAdder: 900, features: [.allWheelDrive],
                                         availability: .inStock, rangeMiles: 1)
        XCTAssertEqual(UpgradeStoryCatalog.matchScore(a), UpgradeStoryCatalog.matchScore(b))
        XCTAssertEqual(UpgradeStoryCatalog.ranked([b, a]).map(\.id), ["b", "a"])
    }

    func testBreakdownSplitsPrioritiesInOrder() {
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        let (has, missing) = UpgradeStoryCatalog.breakdown(gr)
        XCTAssertEqual(has, [.allWheelDrive, .fastCharging, .roofRack, .heatedSeats, .premiumAudio])
        XCTAssertEqual(missing, [.panoramicRoof])
        XCTAssertEqual(has.count + missing.count, UpgradeStoryCatalog.priorities.count)
    }

    // MARK: Delivery rule

    func testDeliveryWeeksPerChoice() {
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!       // final assembly 4...6
        let grs = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!    // in stock 2...3
        let classic = UpgradeStoryCatalog.interiors[0], sport = UpgradeStoryCatalog.interiors[1]
        XCTAssertEqual(UpgradeStoryCatalog.deliveryWeeks(trim: gr, interior: classic, method: .dealer), 4...6)
        XCTAssertEqual(UpgradeStoryCatalog.deliveryWeeks(trim: gr, interior: sport, method: .dealer), 10...16)
        XCTAssertEqual(UpgradeStoryCatalog.deliveryWeeks(trim: gr, interior: classic, method: .home), 5...7)
        XCTAssertEqual(UpgradeStoryCatalog.deliveryWeeks(trim: grs, interior: classic, method: .dealer), 2...3)
    }

    func testColoursKeepTheDateAccessoriesAddThreeWeeksOnce() {
        let s = UpgradeStoryState(offer: offer(), acquire: nil)
        let before = s.deliveryWeeks                                   // Sport, Classic, dealer: 4...6
        s.colour = UpgradeStoryCatalog.colours[2]
        XCTAssertEqual(s.deliveryWeeks, before, "colours don't move the date")
        s.accessoryIds = ["tow-package"]
        XCTAssertEqual(s.deliveryWeeks, 7...9, "one accessory adds 3 weeks")
        s.accessoryIds = Set(UpgradeStoryCatalog.accessories.map(\.id))
        XCTAssertEqual(s.deliveryWeeks, 7...9, "the dealer fits them together: 3 weeks once")
        s.accessoryIds = []
        XCTAssertEqual(s.deliveryWeeks, before)
        s.interior = UpgradeStoryCatalog.interiors[1]
        XCTAssertNotEqual(s.deliveryWeeks, before)
    }

    func testOwnerCarColourOnlyForTrailwindInKioskColours() {
        typealias C = UpgradeStoryCatalog
        XCTAssertEqual(C.ownerCarColour(model: "Trailwind", colour: "Attitude Black"), .black)
        XCTAssertEqual(C.ownerCarColour(model: "Meridian Trailwind", colour: "black"), .black)
        XCTAssertEqual(C.ownerCarColour(model: "Trailwind", colour: "Alpine White"), .white)
        XCTAssertEqual(C.ownerCarColour(model: "Trailwind", colour: "Silver Metallic"), .silver)
        XCTAssertEqual(C.ownerCarColour(model: "Trailwind", colour: "Grey Pearl"), .gray)
        XCTAssertEqual(C.ownerCarColour(model: "Trailwind", colour: "Gray Metallic"), .gray)
        XCTAssertNil(C.ownerCarColour(model: "Azimuth", colour: "Black"), "no kiosk art for other models")
        XCTAssertNil(C.ownerCarColour(model: "Trailwind", colour: "Slate Blue Metallic"))
        XCTAssertNil(C.ownerCarColour(model: "Trailwind", colour: "Blackberry Red"), "whole words only")
        XCTAssertNil(C.ownerCarColour(model: "Trailwind", colour: nil))
        XCTAssertNil(C.ownerCarColour(model: nil, colour: "Black"))
    }

    func testDefaultPathIsTheBlackTopMatch() {
        let s = UpgradeStoryState.defaultPath(offer: offer(), acquire: nil,
                                              tradeInRange: (low: 40_000, high: 45_500))
        XCTAssertEqual(s.trim.id, UpgradeStoryCatalog.ranked().first?.id)
        XCTAssertEqual(s.colour.id, .black, "kiosk: the top find card is black")
        XCTAssertEqual(s.colour.id, UpgradeStoryCatalog.findCardColour(index: 0))
        XCTAssertEqual(s.interior.id, UpgradeStoryCatalog.interiors[0].id)
        XCTAssertTrue(s.accessoryIds.isEmpty)
        XCTAssertEqual(s.deliveryMethod, .dealer)
        XCTAssertEqual(s.tradeInEstimate, 40_000)
    }

    // MARK: Totals

    func testTotalsFromTenantPriceAndChoices() {
        let s = UpgradeStoryState(offer: offer(), acquire: nil)
        XCTAssertEqual(s.trim.id, "trailwind-sport", "starts on the top match")
        XCTAssertEqual(s.basePrice, 66_400)
        XCTAssertEqual(s.loyaltyCredit, 3_000)
        XCTAssertEqual(s.yourPrice, 63_400)
        s.colour = UpgradeStoryCatalog.colours[1]                 // +500
        s.interior = UpgradeStoryCatalog.interiors[1]             // +1,200
        s.accessoryIds = ["tow-package"]                          // +1,799
        XCTAssertEqual(s.optionsTotal, 3_499)
        XCTAssertEqual(s.yourPrice, 66_899)
        s.tradeInRange = (low: 40_000, high: 43_000)
        XCTAssertEqual(s.tradeInEstimate, 40_000)
        XCTAssertEqual(s.afterTradeIn, 26_899)
        s.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-t")!  // +5,400
        XCTAssertEqual(s.yourPrice, 72_299)
    }

    func testNoPriceWhenTenantHasNone() {
        let s = UpgradeStoryState(offer: offer(price: nil), acquire: nil)
        XCTAssertNil(s.yourPrice)
        XCTAssertNil(s.afterTradeIn)
    }

    func testDollarsParsing() {
        XCTAssertEqual(UpgradeStoryCatalog.dollars("$66,400"), 66_400)
        XCTAssertEqual(UpgradeStoryCatalog.dollars("−$3,100"), 3_100)
        XCTAssertEqual(UpgradeStoryCatalog.dollars("$903.50/mo"), 903)
        XCTAssertNil(UpgradeStoryCatalog.dollars("Call us"))
        XCTAssertNil(UpgradeStoryCatalog.dollars(nil))
        XCTAssertEqual(UpgradeStoryCatalog.formatDollars(63_400), "$63,400")
        XCTAssertEqual(UpgradeStoryCatalog.formatDollars(-3_000), "−$3,000")
    }

    // MARK: Which offers

    func testSupportsOnlyTrailwind() {
        XCTAssertTrue(UpgradeStoryCatalog.supports(offer(model: "2027 Meridian Trailwind")))
        XCTAssertTrue(UpgradeStoryCatalog.supports(offer(model: "Meridian TRAILWIND 2026")))
        XCTAssertFalse(UpgradeStoryCatalog.supports(offer(model: "Meridian Azimuth Executive")))
        XCTAssertFalse(UpgradeStoryCatalog.supports(offer(model: "Meridian Crestwind Signature")))
    }

    // MARK: Order and tracking

    func testReservationNumberShapeAndLocalOnly() {
        let s = UpgradeStoryState(offer: offer(), acquire: nil)
        XCTAssertNil(s.orderNumber)
        XCTAssertEqual(s.trackingStages(), [])
        let now = ISO8601DateFormatter().date(from: "2026-12-10T15:00:00Z")!
        XCTAssertEqual(s.placeReservation(now: now, suffix: 42), "ORD-2026-12-0042")
        XCTAssertEqual(s.orderNumber, "ORD-2026-12-0042")
        XCTAssertEqual(s.placedAt, now)
    }

    func testTrackingStagesUseCadenceMidpointsCumulatively() throws {
        let json = """
        {"deliveryCadence": {"orderPlacedToPayment": {"minHours": 24, "maxHours": 48},
                             "paymentToAssignedToPlant": {"minHours": 48, "maxHours": 96}}}
        """.data(using: .utf8)!
        let acquire = try JSONDecoder().decode(AcquireConfig.self, from: json)
        let s = UpgradeStoryState(offer: offer(), acquire: acquire)
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        s.placeReservation(now: now, suffix: 1)
        let stages = s.trackingStages()
        // trailwind-sport is finalAssembly: placed + payment + final-assembly + quality +
        // shipped + at-dealer + ready = 7 stages.
        XCTAssertEqual(stages.count, 7)
        XCTAssertEqual(stages.filter(\.done).map(\.id), ["placed"])
        // payment uses cadence midpoint: (24+48)/2 = 36 h
        // final-assembly uses fallback (paintToFinalAssembly not in JSON): 72 h
        // quality uses fallback: 24 h
        // Cumulative: payment=36, final-assembly=108, quality=132
        let t = stages.map { $0.estimate.timeIntervalSince(now) }
        XCTAssertEqual(t[2] / t[1], 108.0 / 36.0, accuracy: 1e-9)
        XCTAssertEqual(t[3] / t[1], 132.0 / 36.0, accuracy: 1e-9)
        let w = s.deliveryWeeks                                        // Sport, Classic, dealer: 4...6
        XCTAssertEqual(t.last!, Double(w.lowerBound + w.upperBound) / 2 * 7 * 24 * 3600, accuracy: 1)
        XCTAssertEqual(t, t.sorted())
        // A longer delivery window (Sport interior) moves the last stage out with it.
        s.interior = UpgradeStoryCatalog.interiors[1]
        XCTAssertGreaterThan(s.trackingStages().last!.estimate, stages.last!.estimate)
    }
}
