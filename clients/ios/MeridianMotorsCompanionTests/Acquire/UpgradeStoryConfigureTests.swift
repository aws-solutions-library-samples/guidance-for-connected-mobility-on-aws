import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for the configure block of the upgrade story
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`, task T2.4).
final class UpgradeStoryConfigureTests: XCTestCase {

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

    // MARK: - MUST 1: priceLabel

    func testPriceLabelIncluded() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.priceLabel(0), "Included")
    }

    func testPriceLabelFiveHundred() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.priceLabel(500), "+$500")
    }

    func testPriceLabelWithCommaGrouping() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.priceLabel(1799), "+$1,799")
    }

    // MARK: - MUST 2: dateEffect (derived from addedWeeks, never hard-coded)

    func testDateEffectClassicKeepsDate() {
        let classic = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        XCTAssertEqual(UpgradeStoryConfigureScreen.dateEffect(classic), "Keeps your date")
    }

    func testDateEffectSportAddsWeeksFromCatalog() {
        let sport = UpgradeStoryCatalog.interiors.first { $0.id == "sport" }!
        XCTAssertEqual(UpgradeStoryConfigureScreen.dateEffect(sport), "Adds 6–10 weeks")
    }

    func testDateEffectSingleWeekCustomInterior() {
        // Verifies the result is derived from addedWeeks, not hard-coded.
        let custom = UpgradeStoryCatalog.Interior(
            id: "x", name: "X", detail: "d", price: 0, addedWeeks: 2...2
        )
        XCTAssertEqual(UpgradeStoryConfigureScreen.dateEffect(custom), "Adds 2 weeks")
    }

    // MARK: - MUST 3: deliveryLabel

    func testDeliveryLabelRange() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.deliveryLabel(4...6), "4–6 weeks")
    }

    func testDeliveryLabelSingleWeek() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.deliveryLabel(3...3), "3 weeks")
    }

    // MARK: - MUST 4: toggle helper

    func testToggleAccessoryAddsId() {
        let state = makeState()
        let acc = UpgradeStoryCatalog.accessories[0]
        XCTAssertFalse(state.accessoryIds.contains(acc.id))
        UpgradeStoryConfigureScreen.toggleAccessory(acc, in: state)
        XCTAssertTrue(state.accessoryIds.contains(acc.id))
    }

    func testToggleAccessoryRemovesId() {
        let state = makeState()
        let acc = UpgradeStoryCatalog.accessories[0]
        UpgradeStoryConfigureScreen.toggleAccessory(acc, in: state)
        UpgradeStoryConfigureScreen.toggleAccessory(acc, in: state)
        XCTAssertFalse(state.accessoryIds.contains(acc.id))
    }

    func testToggleAccessoryChangesYourPriceByAccPrice() {
        let state = makeState()
        let acc = UpgradeStoryCatalog.accessories[0]
        guard let before = state.yourPrice else { return XCTFail("yourPrice nil before toggle") }
        UpgradeStoryConfigureScreen.toggleAccessory(acc, in: state)
        guard let after = state.yourPrice else { return XCTFail("yourPrice nil after toggle") }
        XCTAssertEqual(after - before, acc.price)
    }

    func testChoosingInteriorSportChangesDeliveryWeeks() {
        let state = makeState()
        let classic = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        let sport   = UpgradeStoryCatalog.interiors.first { $0.id == "sport" }!
        state.interior = classic
        let before = state.deliveryWeeks
        state.interior = sport
        XCTAssertNotEqual(state.deliveryWeeks, before)
    }

    func testChoosingColourDoesNotChangeDeliveryWeeks() {
        let state = makeState()
        state.colour = UpgradeStoryCatalog.colours[0]
        let before = state.deliveryWeeks
        state.colour = UpgradeStoryCatalog.colours[1]
        XCTAssertEqual(state.deliveryWeeks, before)
    }

    // MARK: - MUST F1.7a-1: accessories(for:) — cargo box only on trims with roof rails

    func testAccessoriesForGRIncludesCargoBox() {
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        XCTAssertTrue(gr.features.contains(.roofRack), "pre-condition: Sport has roofRack")
        let ids = UpgradeStoryCatalog.accessories(for: gr).map(\.id)
        XCTAssertTrue(ids.contains("cargo-box"), "Sport should include cargo-box")
    }

    func testAccessoriesForGRSExcludesCargoBox() {
        let grS = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!
        XCTAssertFalse(grS.features.contains(.roofRack), "pre-condition: Sport S has no roofRack")
        let ids = UpgradeStoryCatalog.accessories(for: grS).map(\.id)
        XCTAssertFalse(ids.contains("cargo-box"), "Sport S should NOT include cargo-box")
    }

    func testAccessoriesForRWDExcludesCargoBox() {
        let rwd = UpgradeStoryCatalog.trim(id: "trailwind-rwd")!
        XCTAssertFalse(rwd.features.contains(.roofRack), "pre-condition: RWD has no roofRack")
        let ids = UpgradeStoryCatalog.accessories(for: rwd).map(\.id)
        XCTAssertFalse(ids.contains("cargo-box"), "RWD should NOT include cargo-box")
    }

    func testAccessoriesIdsOtherwiseUnchangedAndInOrder() {
        // All trims must include tow-package and all-weather-mats in catalog order.
        let allIds = UpgradeStoryCatalog.accessories.map(\.id) // canonical order
        for trim in UpgradeStoryCatalog.trims {
            let offered = UpgradeStoryCatalog.accessories(for: trim).map(\.id)
            let withoutCargo = allIds.filter { $0 != "cargo-box" }
            // Every non-cargo-box accessory appears, in catalog order.
            XCTAssertEqual(
                offered.filter { $0 != "cargo-box" },
                withoutCargo,
                "Non-cargo accessories missing or reordered for trim \(trim.id)"
            )
        }
    }

    // MARK: - MUST F1.7a-2: drop rule removes cargo-box when trim changes to one without roof rails

    func testDropRuleRemovesCargoBoxOnRWD() {
        let state = makeState()
        // Start on a trim with roof rails, add cargo-box
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        state.trim = gr
        state.accessoryIds.insert("cargo-box")
        XCTAssertTrue(state.accessoryIds.contains("cargo-box"), "cargo-box should be selected")
        // Switch to RWD (no roof rails) and run the drop rule
        let rwd = UpgradeStoryCatalog.trim(id: "trailwind-rwd")!
        state.trim = rwd
        UpgradeStoryConfigureScreen.dropUnavailableAccessories(for: state.trim, in: state)
        XCTAssertFalse(state.accessoryIds.contains("cargo-box"), "drop rule should remove cargo-box for RWD")
    }

    func testDropRuleOptionsTotalNoLongerCountsCargoBox() {
        let state = makeState()
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        state.trim = gr
        state.accessoryIds.insert("cargo-box")
        let cargoPrice = UpgradeStoryCatalog.accessories.first { $0.id == "cargo-box" }!.price
        guard let before = state.yourPrice else { return XCTFail("yourPrice nil before drop") }
        // Switch to RWD and drop
        let rwd = UpgradeStoryCatalog.trim(id: "trailwind-rwd")!
        state.trim = rwd
        UpgradeStoryConfigureScreen.dropUnavailableAccessories(for: state.trim, in: state)
        guard let after = state.yourPrice else { return XCTFail("yourPrice nil after drop") }
        // The price difference is the trim adder change plus the cargo box removal
        let trimDiff = rwd.priceAdder - gr.priceAdder
        XCTAssertEqual(after - before, trimDiff - cargoPrice,
                       "optionsTotal must not count cargo-box after drop")
    }

    func testDropRuleKeepsOtherAccessories() {
        let state = makeState()
        let rwd = UpgradeStoryCatalog.trim(id: "trailwind-rwd")!
        state.trim = rwd
        state.accessoryIds.insert("cargo-box")
        state.accessoryIds.insert("tow-package")
        UpgradeStoryConfigureScreen.dropUnavailableAccessories(for: state.trim, in: state)
        XCTAssertFalse(state.accessoryIds.contains("cargo-box"), "cargo-box should be dropped")
        XCTAssertTrue(state.accessoryIds.contains("tow-package"), "tow-package should be kept")
    }

    // MARK: - MUST 1: US spelling in section heading and model title on two lines

    func testColourSectionTitleUsesUSSpelling() {
        XCTAssertTrue(UpgradeStoryConfigureScreen.colourSectionTitle.contains("color"),
                      "section title must use US spelling")
        XCTAssertFalse(UpgradeStoryConfigureScreen.colourSectionTitle.contains("colour"),
                       "section title must NOT use UK spelling 'colour'")
    }

    func testModelTitleLinesYearAndTrimName() {
        let gr = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        let lines = UpgradeStoryConfigureScreen.modelTitleLines(trim: gr)
        XCTAssertEqual(lines.line1, "2027 Meridian",
                       "line 1 must be year + brand")
        XCTAssertEqual(lines.line2, gr.name,
                       "line 2 must be the trim's display name")
    }

    // MARK: - MUST 2: colour price label shows kiosk "$0" / "$500", not "Included"

    func testColourPriceLabelZeroShowsDollarZero() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.colourPriceLabel(0), "$0")
    }

    func testColourPriceLabelFiveHundred() {
        XCTAssertEqual(UpgradeStoryConfigureScreen.colourPriceLabel(500), "$500")
    }

    // MARK: - MUST 5: delay dialog message derived from delivery weeks (never hard-coded)

    func testDelayMessageNilWhenNoChange() {
        XCTAssertNil(UpgradeStoryConfigureScreen.delayMessage(before: 4...6, after: 4...6),
                     "no dialog when the date doesn't move")
    }

    func testDelayMessageUniformShiftThreeWeeks() {
        // 4...6 → 7...9: loDiff = 3, hiDiff = 3 (uniform) → "3 weeks"
        // M1 guard: a hard-coded "3 weeks" would still pass this but fail testDelayMessageRangeShiftDifferentBounds.
        let msg = UpgradeStoryConfigureScreen.delayMessage(before: 4...6, after: 7...9)
        XCTAssertEqual(msg, "This will add 3 weeks to your delivery")
    }

    func testDelayMessageRangeShiftDifferentBounds() {
        // 4...6 → 10...16: loDiff = 6, hiDiff = 10 (non-uniform) → range form
        // M1 mutant catch: hard-coding "3 weeks" produces the wrong string here.
        let msg = UpgradeStoryConfigureScreen.delayMessage(before: 4...6, after: 10...16)
        XCTAssertEqual(msg, "This will add 6–10 weeks to your delivery")
    }

    func testDelayMessageNilForSecondAccessory() {
        // accessoryAddedWeeks (3...3) is applied at most once; a second accessory
        // doesn't move the date, so deliveryWeeksAfterAddingAccessory must equal
        // state.deliveryWeeks, and delayMessage must return nil.
        // M2 mutant catch: passing hasAccessories:false makes after < before (4...6 vs
        // 7...9), so the XCTAssertEqual below fails — proving the mutant is caught.
        let state = makeState()
        state.interior = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        // Add first accessory directly (simulates Accept already given once)
        state.accessoryIds.insert(UpgradeStoryCatalog.accessories[0].id)
        let current = state.deliveryWeeks
        // Adding the second accessory must NOT change the window
        let after = UpgradeStoryConfigureScreen.deliveryWeeksAfterAddingAccessory(
            UpgradeStoryCatalog.accessories[1], state: state
        )
        XCTAssertEqual(after, current,
                       "second accessory must not change delivery weeks (accessoryAddedWeeks applies once)")
        XCTAssertNil(UpgradeStoryConfigureScreen.delayMessage(before: current, after: after),
                     "second accessory must not trigger the delay dialog")
    }

    // MARK: - MUST 5: Cancel leaves state unchanged (static funcs compute on a copy)

    func testCancelLeavesInteriorUnchanged() {
        // deliveryWeeksAfterInterior computes without touching state.interior.
        // M3 mutant catch: if the function modifies state, state.interior would be Sport here.
        let state = makeState()
        let classic = UpgradeStoryCatalog.interiors.first { $0.id == "classic" }!
        let sport   = UpgradeStoryCatalog.interiors.first { $0.id == "sport" }!
        state.interior = classic
        _ = UpgradeStoryConfigureScreen.deliveryWeeksAfterInterior(sport, state: state)
        XCTAssertEqual(state.interior, classic,
                       "deliveryWeeksAfterInterior must not modify state.interior")
    }

    func testCancelLeavesAccessoryIdsUnchanged() {
        // deliveryWeeksAfterAddingAccessory computes without touching state.accessoryIds.
        // M3 mutant catch: if the function inserts the id, the set would be non-empty here.
        let state = makeState()
        let acc = UpgradeStoryCatalog.accessories[0]
        XCTAssertTrue(state.accessoryIds.isEmpty, "pre-condition: no accessories")
        _ = UpgradeStoryConfigureScreen.deliveryWeeksAfterAddingAccessory(acc, state: state)
        XCTAssertTrue(state.accessoryIds.isEmpty,
                      "deliveryWeeksAfterAddingAccessory must not modify state.accessoryIds")
    }

    // MARK: - MUST (W3): delay dialog triggers wired to real catalog values

    /// Mutant-B guard: deliveryWeeksAfterInterior uses `proposed` interior, not state.interior.
    /// If the mutant uses state.interior (Classic), addedWeeks is 0 and after == before —
    /// delayMessage returns nil and this assertion fails.
    func testDelayDialogTriggerForSportInterior() {
        // makeState() → Classic interior, no accessories; deliveryWeeks is the base window.
        let state = makeState()
        let sport = UpgradeStoryCatalog.interiors.first { $0.id == "sport" }!
        let after = UpgradeStoryConfigureScreen.deliveryWeeksAfterInterior(sport, state: state)
        let msg = UpgradeStoryConfigureScreen.delayMessage(before: state.deliveryWeeks, after: after)
        XCTAssertEqual(msg, "This will add 6\u{2013}10 weeks to your delivery",
                       "Sport interior from Classic must trigger a 6–10 week delay dialog")
    }

    /// Mutant-A guard: deliveryWeeksAfterAddingAccessory uses hasAccessories:true (not
    /// !state.accessoryIds.isEmpty). If the mutant passes hasAccessories:false for the first
    /// accessory, the window stays at the Classic default (no extra weeks) and no dialog
    /// fires — this test fails because `after` == `before`, making delayMessage return nil.
    func testDelayDialogTriggerForFirstAccessory() {
        // makeState() → Classic interior, no accessories; first accessory adds 3 weeks.
        let state = makeState()
        let first = UpgradeStoryCatalog.accessories[0]
        XCTAssertTrue(state.accessoryIds.isEmpty, "pre-condition: no accessories")
        let after = UpgradeStoryConfigureScreen.deliveryWeeksAfterAddingAccessory(first, state: state)
        let msg = UpgradeStoryConfigureScreen.delayMessage(before: state.deliveryWeeks, after: after)
        XCTAssertEqual(msg, "This will add 3 weeks to your delivery",
                       "First accessory from no-accessories state must trigger a 3-week delay dialog")
    }
}
