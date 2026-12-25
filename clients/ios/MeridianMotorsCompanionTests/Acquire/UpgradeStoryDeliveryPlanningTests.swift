import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for the delivery (block 8) and planning (block 9) screens of the
/// upgrade story (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`, task T2.5).
final class UpgradeStoryDeliveryPlanningTests: XCTestCase {

    // MARK: - Helpers

    private func makeOffer() -> AcquireConfig.UpgradeOffer {
        AcquireConfig.UpgradeOffer(
            offerId: "test", modelName: "2027 Meridian Trailwind",
            rationale: nil, price: "$66,400", imageUrl: nil,
            testRideAvailable: nil, finance: nil, specComparison: nil,
            tradeInCredit: nil, loyaltyDiscount: "$2,000",
            loyaltyBasis: nil, priceAfterLoyalty: nil, monthly: nil,
            validUntil: nil, disclosure: nil, ivePackage: nil
        )
    }

    private func makeState() -> UpgradeStoryState {
        UpgradeStoryState(offer: makeOffer(), acquire: nil)
    }

    private func makePreferred(name: String = "Meridian Northwest",
                               address: String = "123 Main St") -> PreferredDealer.Stored {
        PreferredDealer.Stored(centerId: "c1", name: name, type: "dealer",
                               address: address, phone: nil)
    }

    private func makeRecord(provider: String?, date: String = "2024-01-01T00:00:00.000000Z") -> ServiceRecord {
        ServiceRecord(vehicleId: "v1", serviceDate: date, status: "COMPLETED",
                      category: nil, serviceType: nil, description: nil, notes: nil,
                      make: nil, model: nil, mileageAtService: nil, cost: nil,
                      provider: provider, providerType: nil, requestNumber: nil,
                      triagePriority: nil, reportedSymptom: nil, scheduledFor: nil,
                      source: nil, createdVia: nil, driverId: nil)
    }

    private func date(year: Int, month: Int, day: Int) -> Date {
        var cal = Calendar(identifier: .gregorian)
        cal.locale = Locale(identifier: "en_US")
        return DateComponents(calendar: cal, year: year, month: month, day: day).date!
    }

    // MARK: - MUST 1: dealer(preferred:completed:)

    func testDealerPreferredWinsOverServiceHistory() {
        let preferred = makePreferred(name: "Preferred Dealer")
        let record = makeRecord(provider: "History Dealer")
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: preferred, completed: [record])
        XCTAssertEqual(result?.name, "Preferred Dealer", "preferred should win over service history")
    }

    func testDealerServiceHistoryUsedWhenNoPreferred() {
        let record = makeRecord(provider: "History Dealer")
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: nil, completed: [record])
        XCTAssertEqual(result?.name, "History Dealer")
    }

    func testDealerServiceHistoryNewestWinsWhenMultiple() {
        let older = makeRecord(provider: "Old Dealer", date: "2023-06-01T00:00:00.000000Z")
        let newer = makeRecord(provider: "Recent Dealer", date: "2024-03-01T00:00:00.000000Z")
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: nil, completed: [older, newer])
        XCTAssertEqual(result?.name, "Recent Dealer")
    }

    func testDealerNilWhenNeitherSource() {
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: nil, completed: [])
        XCTAssertNil(result, "should return nil when no preferred and no service history with provider")
    }

    func testDealerNilWhenRecordsHaveNoProvider() {
        let record = makeRecord(provider: nil)
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: nil, completed: [record])
        XCTAssertNil(result)
    }

    func testDealerPreferredDetailIsAddress() {
        let preferred = makePreferred(name: "My Dealer", address: "456 Oak Ave")
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: preferred, completed: [])
        XCTAssertEqual(result?.detail, "456 Oak Ave")
    }

    func testDealerServiceHistoryDetailSaysWhereServiced() {
        let record = makeRecord(provider: "Service Dealer")
        let result = UpgradeStoryDeliveryScreen.dealer(preferred: nil, completed: [record])
        XCTAssertEqual(result?.detail, "Where your car is serviced")
    }

    // MARK: - MUST 2: steps(for:)

    private func stateForGRClassicDealerNoAccessories() -> UpgradeStoryState {
        let s = makeState()
        s.trim = UpgradeStoryCatalog.trims.first { $0.id == "trailwind-sport" }!
        s.interior = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        s.accessoryIds = []
        s.deliveryMethod = .dealer
        s.dealerName = "Meridian Northwest"
        return s
    }

    func testStepsGRClassicNoneAccessoriesDealerFourLines() {
        let s = stateForGRClassicDealerNoAccessories()
        let now = date(year: 2026, month: 12, day: 10)
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: now)
        XCTAssertEqual(steps.count, 4)
    }

    func testStepsGRClassicNoneAccessoriesDealerExactTexts() {
        let s = stateForGRClassicDealerNoAccessories()
        let now = date(year: 2026, month: 12, day: 10)
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: now)
        XCTAssertEqual(steps[0], "Found an unsold Trailwind Sport in final assembly")
        XCTAssertEqual(steps[1], "Classic interior: parts in stock")
        XCTAssertEqual(steps[2], "Transport booked to Meridian Northwest")
        XCTAssertEqual(steps[3], "Estimated delivery Jan 7 \u{2013} Jan 21")
    }

    func testStepsTwoAccessoriesAddsLine() {
        let s = stateForGRClassicDealerNoAccessories()
        // Pick any two accessories from the catalog
        let ids = Set(UpgradeStoryCatalog.accessories.prefix(2).map(\.id))
        s.accessoryIds = ids
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: date(year: 2026, month: 12, day: 10))
        XCTAssertEqual(steps.count, 5)
        XCTAssertTrue(steps.contains("2 accessories fitted at the dealer, adds 3 weeks"),
                      "expected accessories line, got: \(steps)")
    }

    func testStepsSportInteriorBuiltToOrder() {
        let s = stateForGRClassicDealerNoAccessories()
        s.interior = UpgradeStoryCatalog.interiors.first { $0.id == "sport" }!
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: date(year: 2026, month: 12, day: 10))
        XCTAssertEqual(steps[1], "Sport interior: built to order, adds 6\u{2013}10 weeks")
    }

    func testStepsInStockTrimText() {
        let s = makeState()
        s.trim = UpgradeStoryCatalog.trims.first { $0.availability == .inStock }!
        s.interior = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        s.accessoryIds = []
        s.deliveryMethod = .dealer
        s.dealerName = "Meridian Northwest"
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: date(year: 2026, month: 12, day: 10))
        XCTAssertTrue(steps[0].hasPrefix("Found a "), "in-stock trims use 'Found a', got: \(steps[0])")
        XCTAssertTrue(steps[0].hasSuffix("in dealer stock"))
    }

    func testStepsHomeDeliveryText() {
        let s = stateForGRClassicDealerNoAccessories()
        s.deliveryMethod = .home
        let steps = UpgradeStoryPlanningScreen.steps(for: s, now: date(year: 2026, month: 12, day: 10))
        XCTAssertTrue(steps.contains(where: { $0.hasPrefix("Home delivery from") }),
                      "home delivery step missing, steps: \(steps)")
    }

    // MARK: - MUST 3: dateRange(weeks:from:)

    func testDateRangeFourToSixWeeksFromDec10() {
        let now = date(year: 2026, month: 12, day: 10)
        let result = UpgradeStoryPlanningScreen.dateRange(weeks: 4...6, from: now)
        XCTAssertEqual(result, "Jan 7 \u{2013} Jan 21")
    }

    func testDateRangeInsideSameMonth() {
        // 2026-12-07 + 1...2 weeks = Dec 14 – Dec 21
        let now = date(year: 2026, month: 12, day: 7)
        let result = UpgradeStoryPlanningScreen.dateRange(weeks: 1...2, from: now)
        XCTAssertEqual(result, "Dec 14 \u{2013} Dec 21")
    }

    func testDateRangeAcrossYearsIncludesYears() {
        // 2026-12-07 + 3...5 weeks = Dec 28 – Jan 11
        let now = date(year: 2026, month: 12, day: 7)
        let result = UpgradeStoryPlanningScreen.dateRange(weeks: 3...5, from: now)
        XCTAssertEqual(result, "Dec 28, 2026 \u{2013} Jan 11, 2027")
    }

    func testDateRangeSameYearOmitsYear() {
        // Confirm same-year dates don't include year
        let now = date(year: 2026, month: 1, day: 1)
        let result = UpgradeStoryPlanningScreen.dateRange(weeks: 0...2, from: now)
        XCTAssertFalse(result.contains("2026"), "same-year range should not include the year")
    }

    // MARK: - MUST 4: home delivery adds one week at both ends

    func testHomeDeliveryAddsOneWeekAtBothEnds() {
        let s = makeState()
        s.trim = UpgradeStoryCatalog.trims.first { $0.id == "trailwind-sport" }!
        s.interior = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        s.deliveryMethod = .dealer
        let dealerWeeks = s.deliveryWeeks
        s.deliveryMethod = .home
        let homeWeeks = s.deliveryWeeks
        XCTAssertEqual(homeWeeks.lowerBound, dealerWeeks.lowerBound + 1)
        XCTAssertEqual(homeWeeks.upperBound, dealerWeeks.upperBound + 1)
    }

    // MARK: - F1.7b MUST 3: planning animation restart rule

    func testPlanningRestartResetsCount() {
        // The animation (re)start must always begin at 0 — never resume mid-way.
        // M3 mutant: change initialTickCount() to return a non-zero value.
        XCTAssertEqual(UpgradeStoryPlanningScreen.initialTickCount(), 0,
                       "Every (re)start of the planning animation must begin at count 0")
    }

    // MARK: - K7

    // K7 MUST 1 — card title and CTA are the kiosk's words
    func testDeliveryCardTitleMatchesKiosk() {
        XCTAssertEqual(UpgradeStoryDeliveryScreen.cardTitle, "Delivery method")
    }

    func testDeliveryCTAMatchesKiosk() {
        XCTAssertEqual(UpgradeStoryDeliveryScreen.ctaTitle, "Calculate delivery")
    }

    // K7 MUST 2 — dealerDetail: address when preferred, fallback when history-only
    func testDealerDetailShowsAddressWhenPreferred() {
        let p = makePreferred(name: "Meridian Northwest", address: "789 Test Blvd")
        let detail = UpgradeStoryDeliveryScreen.dealerDetail(preferred: p, completed: [])
        // M1 mutant: return placeholder text instead of p.address → this assertion catches it
        XCTAssertEqual(detail, "789 Test Blvd", "preferred dealer address must appear on the tile")
    }

    func testDealerDetailFallbackWhenNoPreferred() {
        let r = makeRecord(provider: "Any Dealer")
        let detail = UpgradeStoryDeliveryScreen.dealerDetail(preferred: nil, completed: [r])
        // M1 mutant: return an address string here → this catches it
        XCTAssertEqual(detail, "Where your car is serviced")
    }

    func testDealerDetailFallbackWhenNeitherSource() {
        let detail = UpgradeStoryDeliveryScreen.dealerDetail(preferred: nil, completed: [])
        XCTAssertEqual(detail, "Where your car is serviced")
    }

    // K7 MUST 3 — home tile uses kiosk casing and kiosk detail
    func testHomeTileTitleCapitalD() {
        // M2 mutant: "Home delivery" (lowercase d) → fails here
        XCTAssertEqual(UpgradeStoryDeliveryScreen.homeTileTitle, "Home Delivery")
    }

    func testHomeTileDetailMatchesKiosk() {
        XCTAssertEqual(
            UpgradeStoryDeliveryScreen.homeTileDetail,
            "Delivery to your address after arriving at the dealer"
        )
    }

    // K7 MUST 4 — delivery estimate is NOT shown on the delivery screen
    func testNoEstimateLineOnDeliveryScreen() {
        // M4 mutant: showsDeliveryEstimate = true → fails here
        XCTAssertFalse(
            UpgradeStoryDeliveryScreen.showsDeliveryEstimate,
            "The delivery estimate belongs on the planning/review screens, not here"
        )
    }
}
