import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for blocks 10–12 of the upgrade story
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Tests the pure-logic static helpers — `priceLines`, `financed`, `estimatedMonthly`,
/// `monthlyBasis`, `aprPercent`, `estimateLabel`, `stages(for:)` — without constructing SwiftUI.
final class UpgradeStoryReviewPlacedTrackingTests: XCTestCase {

    // MARK: - Helpers

    /// Minimal offer used by most price-line tests.
    private func makeOffer(
        price: String? = nil,
        loyalty: String? = nil,
        monthly: String? = nil,
        finance: AcquireConfig.UpgradeOffer.OfferFinance? = nil,
        disclosure: String? = nil
    ) -> AcquireConfig.UpgradeOffer {
        AcquireConfig.UpgradeOffer(
            offerId: nil,
            modelName: "2027 Meridian Trailwind",
            rationale: nil,
            price: price,
            imageUrl: nil,
            testRideAvailable: nil,
            finance: finance,
            specComparison: nil,
            tradeInCredit: nil,
            loyaltyDiscount: loyalty,
            loyaltyBasis: nil,
            priceAfterLoyalty: nil,
            monthly: monthly,
            validUntil: nil,
            disclosure: disclosure,
            ivePackage: nil
        )
    }

    /// State with the Sport trim, specified colour index (0=White,1=Silver,2=Black,3=Gray),
    /// and optional trade-in range low end.
    private func makeState(
        price: String? = "$66,400",
        loyalty: String? = nil,
        monthly: String? = nil,
        finance: AcquireConfig.UpgradeOffer.OfferFinance? = nil,
        colourIdx: Int = 0,
        tradeInLow: Int? = nil,
        acquire: AcquireConfig? = nil
    ) -> UpgradeStoryState {
        let offer = makeOffer(price: price, loyalty: loyalty, monthly: monthly, finance: finance)
        let state = UpgradeStoryState(offer: offer, acquire: acquire)
        state.trim = UpgradeStoryCatalog.trims[0]       // Sport, priceAdder 0
        state.colour = UpgradeStoryCatalog.colours[colourIdx]
        if let lo = tradeInLow {
            state.tradeInRange = (low: lo, high: lo + 10_000)
        }
        return state
    }

    // MARK: - MUST 1: Full price line set

    func testPriceLinesFullSet() {
        // base "$66,400", loyalty "$3,000", Silver (+500), trade-in low 40,000
        let state = makeState(loyalty: "$3,000", colourIdx: 1, tradeInLow: 40_000)
        let lines = UpgradeStoryReviewScreen.priceLines(state)

        XCTAssertEqual(lines.map(\.label),
                       ["MSRP", "Options", "Loyalty credit", "Your price",
                        "Trade-in estimate", "After trade-in"])
        XCTAssertEqual(lines.map(\.value),
                       ["$66,400", "$500", "−$3,000", "$63,900",
                        "−$40,000", "$23,900"])
        XCTAssertEqual(lines.map(\.emphasised),
                       [false, false, false, true, false, true])
    }

    // MARK: - MUST 2: Conditional lines

    func testPriceLinesNoTradeIn() {
        let state = makeState(loyalty: "$3,000", colourIdx: 1)
        let lines = UpgradeStoryReviewScreen.priceLines(state)
        let labels = lines.map(\.label)
        XCTAssertFalse(labels.contains("Trade-in estimate"), "No trade-in → no trade-in row")
        XCTAssertFalse(labels.contains("After trade-in"),   "No trade-in → no after-trade-in row")
    }

    func testPriceLinesNoOptions() {
        // White colour (price 0), no accessories, no trade-in
        let state = makeState(loyalty: "$3,000", colourIdx: 0)
        let lines = UpgradeStoryReviewScreen.priceLines(state)
        XCTAssertFalse(lines.map(\.label).contains("Options"), "Zero options → no Options row")
    }

    func testPriceLinesNilPrice() {
        // No tenant price → yourPrice is nil → empty
        let state = makeState(price: nil)
        XCTAssertTrue(UpgradeStoryReviewScreen.priceLines(state).isEmpty,
                      "Nil price → empty lines")
    }

    // MARK: - Helper: minimal AcquireConfig

    /// Minimal `AcquireConfig` with only `existingFinance.outstanding` set.
    private func makeAcquire(outstanding: String? = nil) -> AcquireConfig {
        AcquireConfig(
            catalogVersion: nil,
            currency: nil,
            currencySymbol: nil,
            vehicleCategoryLabel: nil,
            plants: nil,
            deliveryCadence: nil,
            financePartners: nil,
            assetBaseUrl: nil,
            discover: nil,
            upgradeOffers: nil,
            existingFinance: outstanding.map {
                AcquireConfig.ExistingFinance(
                    lender: nil,
                    originalAmount: nil,
                    rate: nil,
                    monthly: nil,
                    termMonths: nil,
                    monthsRemaining: nil,
                    outstanding: $0,
                    onTimePayments: nil,
                    note: nil
                )
            }
        )
    }

    // MARK: - MUST 1: financed and monthly — default state

    func testFinancedAndMonthlyDefaultState() {
        // base "$66,400", loyalty "$3,000", Alpine White, Classic, no accessories,
        // trade-in low 40,000, outstanding "$34,600", 4.6% APR, 72 months.
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: 72, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 0, tradeInLow: 40_000,
                              acquire: makeAcquire(outstanding: "$34,600"))
        XCTAssertEqual(UpgradeStoryReviewScreen.financed(state), 58_000,
                       "financed = afterTradeIn(23,400) + outstanding(34,600) = 58,000")
        XCTAssertEqual(UpgradeStoryReviewScreen.estimatedMonthly(state), 923,
                       "monthly for $58,000 at 4.6%/12 over 72 months ≈ 923")
    }

    // MARK: - MUST 2: financed and monthly — Silver (+$500), price-card agreement

    func testFinancedAndMonthlySilverPriceLinesAgree() {
        // Same as MUST 1 but Silver colour (+$500).
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: 72, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 1, tradeInLow: 40_000,
                              acquire: makeAcquire(outstanding: "$34,600"))
        XCTAssertEqual(UpgradeStoryReviewScreen.financed(state), 58_500,
                       "financed = afterTradeIn(23,900) + outstanding(34,600) = 58,500")
        XCTAssertEqual(UpgradeStoryReviewScreen.estimatedMonthly(state), 931,
                       "monthly for $58,500 at 4.6%/12 over 72 months ≈ 931")

        // Price card and finance card agree: afterTradeIn + outstanding == financed.
        let lines = UpgradeStoryReviewScreen.priceLines(state)
        let afterTradeInValue = lines.first(where: { $0.label == "After trade-in" })?.value
        XCTAssertEqual(afterTradeInValue, "$23,900")
        let outstanding = UpgradeStoryCatalog.dollars("$34,600") ?? 0
        let afterTradeIn = UpgradeStoryCatalog.dollars("$23,900") ?? 0
        XCTAssertEqual(afterTradeIn + outstanding,
                       UpgradeStoryReviewScreen.financed(state) ?? 0,
                       "price-card afterTradeIn + outstanding must equal financed")
    }

    // MARK: - Default path: review figures (prompt 65 docs review S6; kiosk order 2026-12-08)

    /// The presenter's default path ("See the top match", no other choice) through the
    /// find screen's own `select`, with staging `meridian` 1.3.0's offer (price $66,400,
    /// loyalty $3,000, 4.6% APR, 72 months, tenant loan balance $34,600) and the trade-in
    /// range Marcus's car gets on staging (score 86 on the $44,200 base: $40,000–$45,500).
    /// The top card is black (+$500): $63,900, $931/mo. `UpgradeStoryState.defaultPath`
    /// (which the offer sheet uses) must give the same figures.
    func testDefaultPathReviewFiguresMatchDefaultPathState() throws {
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: 72, monthly: "$923", loyaltyRateBenefit: nil)
        let offer = makeOffer(price: "$66,400", loyalty: "$3,000", monthly: "$923", finance: finance)
        let acquire = makeAcquire(outstanding: "$34,600")
        let walked = UpgradeStoryState(offer: offer, acquire: acquire)
        let top = try XCTUnwrap(UpgradeStoryFindScreen.listOrder().first)
        UpgradeStoryFindScreen.select(top, in: walked)
        walked.tradeInRange = (low: 40_000, high: 45_500)

        XCTAssertEqual(walked.yourPrice, 63_900)
        XCTAssertEqual(UpgradeStoryReviewScreen.estimatedMonthly(walked), 931)

        let basis = UpgradeStoryState.defaultPath(offer: offer, acquire: acquire,
                                                  tradeInRange: (low: 40_000, high: 45_500))
        XCTAssertEqual(basis.colour, walked.colour)
        XCTAssertEqual(basis.trim, walked.trim)
        XCTAssertEqual(UpgradeStoryReviewScreen.estimatedMonthly(basis),
                       UpgradeStoryReviewScreen.estimatedMonthly(walked))

        // Any further priced choice moves the review's monthly away from the default.
        walked.accessoryIds = ["tow-package"]
        XCTAssertNotEqual(UpgradeStoryReviewScreen.estimatedMonthly(walked), 931)
    }

    // MARK: - Demo label on the review (prompt 65 docs review W4)

    func testReviewDemoFootnoteNamesItsDemoFigures() {
        let text = UpgradeStoryReviewScreen.demoFootnote
        XCTAssertTrue(text.contains("demo"), text)
        XCTAssertTrue(text.contains("Trim and option prices"), text)
        XCTAssertTrue(text.contains("current loan"), text)
    }

    // MARK: - MUST 3: no trade-in / no outstanding

    func testFinancedNoTradeIn() {
        // No trade-in → financed = yourPrice + outstanding.
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: 72, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 0, tradeInLow: nil,
                              acquire: makeAcquire(outstanding: "$34,600"))
        // yourPrice = 66400 - 3000 = 63400; outstanding = 34600; financed = 98000
        XCTAssertEqual(UpgradeStoryReviewScreen.financed(state), 98_000,
                       "No trade-in: financed = yourPrice(63,400) + outstanding(34,600) = 98,000")
    }

    func testMonthlyBasisOmitsLoanClauseWhenNoOutstanding() {
        // No outstanding → basis text must NOT contain "current loan".
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: 72, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 0, tradeInLow: 40_000,
                              acquire: nil)
        let basis = UpgradeStoryReviewScreen.monthlyBasis(state)
        XCTAssertNotNil(basis)
        XCTAssertFalse(basis?.contains("current loan") ?? false,
                       "No outstanding → loan clause must be absent from the basis")
        XCTAssertTrue(basis?.hasPrefix("Worked out on this phone:") ?? false)
    }

    // MARK: - MUST 4: missing rate or termMonths → nil

    func testEstimatedMonthlyNilWhenRateMissing() {
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: nil, termMonths: 72, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 0, tradeInLow: 40_000,
                              acquire: makeAcquire(outstanding: "$34,600"))
        XCTAssertNil(UpgradeStoryReviewScreen.estimatedMonthly(state),
                     "No rate → estimatedMonthly must be nil")
    }

    func testEstimatedMonthlyNilWhenTermMonthsMissing() {
        let finance = AcquireConfig.UpgradeOffer.OfferFinance(
            rate: "4.6% APR", termMonths: nil, monthly: nil, loyaltyRateBenefit: nil)
        let state = makeState(loyalty: "$3,000", finance: finance,
                              colourIdx: 0, tradeInLow: 40_000,
                              acquire: makeAcquire(outstanding: "$34,600"))
        XCTAssertNil(UpgradeStoryReviewScreen.estimatedMonthly(state),
                     "No termMonths → estimatedMonthly must be nil")
    }

    // MARK: - MUST 5: aprPercent

    func testAprPercentParsesLeadingNumber() {
        XCTAssertEqual(UpgradeStoryReviewScreen.aprPercent("4.6% APR"), 4.6)
    }

    func testAprPercentNilWhenNoLeadingNumber() {
        XCTAssertNil(UpgradeStoryReviewScreen.aprPercent("APR TBD"))
    }

    // MARK: - MUST 4: Place reservation → order number + tracking stages

    func testPlaceReservationSetsOrderNumber() throws {
        let state = makeState()
        state.placeReservation()

        let number = try XCTUnwrap(state.orderNumber)
        let rx = try NSRegularExpression(pattern: #"^ORD-\d{4}-\d{2}-\d{4}$"#)
        let range = NSRange(number.startIndex..., in: number)
        XCTAssertEqual(rx.numberOfMatches(in: number, range: range), 1,
                       "Order number must match ORD-yyyy-MM-NNNN: \(number)")
    }

    func testTrackingStagesAfterPlacement() {
        let state = makeState()
        state.placeReservation()

        let stages = UpgradeStoryTrackingScreen.stages(for: state)
        XCTAssertFalse(stages.isEmpty, "Must have at least one stage after placement")
        XCTAssertTrue(stages.first!.done,  "First stage must be done")
        XCTAssertTrue(stages.dropFirst().allSatisfy { !$0.done },
                      "All subsequent stages must be not-done after placement")
    }

    // MARK: - MUST 5: estimateLabel

    func testEstimateLabelDecember14() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let components = DateComponents(year: 2026, month: 12, day: 14, hour: 12, minute: 0)
        let date = cal.date(from: components)!
        XCTAssertEqual(UpgradeStoryTrackingScreen.estimateLabel(date), "Dec 14")
    }

    // MARK: - MUST 1: Stage IDs per availability

    func testInStockTrackingStageIds() {
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!   // inStock
        state.placeReservation()
        let ids = state.trackingStages().map(\.id)
        XCTAssertEqual(ids, ["placed", "payment", "dealer-prep", "ready"],
                       "in-stock path must have exactly these four stage ids")
        XCTAssertFalse(ids.contains("plant"),        "no plant stage for in-stock")
        XCTAssertFalse(ids.contains("sub-assembly"), "no sub-assembly stage for in-stock")
        XCTAssertFalse(ids.contains("paint"),        "no paint stage for in-stock")
    }

    func testFinalAssemblyTrackingStageIds() {
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!     // finalAssembly
        state.placeReservation()
        let ids = state.trackingStages().map(\.id)
        XCTAssertEqual(ids,
                       ["placed", "payment", "final-assembly", "quality", "shipped", "at-dealer", "ready"],
                       "final-assembly path must have exactly these seven stage ids")
        XCTAssertFalse(ids.contains("plant"),        "no plant stage for final-assembly path")
        XCTAssertFalse(ids.contains("sub-assembly"), "no sub-assembly stage for final-assembly path")
        XCTAssertFalse(ids.contains("paint"),        "no paint stage for final-assembly path")
    }

    // MARK: - MUST 2: Last stage at delivery-window midpoint; dates strictly increase

    func testTrackingLastStageAtWindowMidpointNilCadence() {
        let now = Date(timeIntervalSince1970: 1_800_000_000)

        // inStock trim, nil cadence
        let stateIS = makeState()
        stateIS.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!
        stateIS.placeReservation(now: now, suffix: 1)
        let stagesIS = stateIS.trackingStages()
        let midIS = Double(stateIS.deliveryWeeks.lowerBound + stateIS.deliveryWeeks.upperBound) / 2 * 7 * 24 * 3600
        XCTAssertEqual(stagesIS.last!.estimate.timeIntervalSince(now), midIS, accuracy: 1,
                       "in-stock last stage must land on the middle of deliveryWeeks")
        XCTAssertEqual(stagesIS.map(\.estimate), stagesIS.map(\.estimate).sorted(),
                       "in-stock stage dates must be strictly non-decreasing")

        // finalAssembly trim, nil cadence
        let stateFA = makeState()
        stateFA.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        stateFA.placeReservation(now: now, suffix: 1)
        let stagesFA = stateFA.trackingStages()
        let midFA = Double(stateFA.deliveryWeeks.lowerBound + stateFA.deliveryWeeks.upperBound) / 2 * 7 * 24 * 3600
        XCTAssertEqual(stagesFA.last!.estimate.timeIntervalSince(now), midFA, accuracy: 1,
                       "final-assembly last stage must land on the middle of deliveryWeeks")
        XCTAssertEqual(stagesFA.map(\.estimate), stagesFA.map(\.estimate).sorted(),
                       "final-assembly stage dates must be strictly non-decreasing")
    }

    func testTrackingLastStageAtWindowMidpointWithCadence() throws {
        let json = """
        {"deliveryCadence": {"orderPlacedToPayment": {"minHours": 24, "maxHours": 48},
                             "atDealerToReadyForDelivery": {"minHours": 36, "maxHours": 60}}}
        """.data(using: .utf8)!
        let acquire = try JSONDecoder().decode(AcquireConfig.self, from: json)
        let now = Date(timeIntervalSince1970: 1_800_000_000)

        // inStock with cadence
        let stateIS = makeState(acquire: acquire)
        stateIS.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!
        stateIS.placeReservation(now: now, suffix: 1)
        let stagesIS = stateIS.trackingStages()
        let midIS = Double(stateIS.deliveryWeeks.lowerBound + stateIS.deliveryWeeks.upperBound) / 2 * 7 * 24 * 3600
        XCTAssertEqual(stagesIS.last!.estimate.timeIntervalSince(now), midIS, accuracy: 1,
                       "in-stock + cadence: last stage at window midpoint")
        XCTAssertEqual(stagesIS.map(\.estimate), stagesIS.map(\.estimate).sorted(),
                       "in-stock + cadence: dates must increase")

        // finalAssembly with cadence
        let stateFA = makeState(acquire: acquire)
        stateFA.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        stateFA.placeReservation(now: now, suffix: 1)
        let stagesFA = stateFA.trackingStages()
        let midFA = Double(stateFA.deliveryWeeks.lowerBound + stateFA.deliveryWeeks.upperBound) / 2 * 7 * 24 * 3600
        XCTAssertEqual(stagesFA.last!.estimate.timeIntervalSince(now), midFA, accuracy: 1,
                       "final-assembly + cadence: last stage at window midpoint")
        XCTAssertEqual(stagesFA.map(\.estimate), stagesFA.map(\.estimate).sorted(),
                       "final-assembly + cadence: dates must increase")
    }

    // MARK: - MUST 3: Footnote strings

    func testFootnoteNilCadence() {
        XCTAssertEqual(
            UpgradeStoryTrackingScreen.footnote(cadence: nil),
            "Stage dates are demo estimates on this device.",
            "nil cadence must produce the demo-estimate sentence"
        )
    }

    func testFootnoteCadencePresent() throws {
        let json = """
        {"deliveryCadence": {"orderPlacedToPayment": {"minHours": 24, "maxHours": 48}}}
        """.data(using: .utf8)!
        let acquire = try JSONDecoder().decode(AcquireConfig.self, from: json)
        XCTAssertEqual(
            UpgradeStoryTrackingScreen.footnote(cadence: acquire.deliveryCadence),
            "Stage dates are demo estimates on this device, spread in the proportions of Meridian's delivery cadence.",
            "non-nil cadence must produce the demo cadence-proportions sentence"
        )
    }

    // MARK: - MUST 4: Placed screen captions

    func testPlacedCaptionInStock() {
        XCTAssertEqual(
            UpgradeStoryPlacedScreen.caption(for: .inStock),
            "You can follow it as your dealer gets it ready."
        )
    }

    func testPlacedCaptionFinalAssembly() {
        XCTAssertEqual(
            UpgradeStoryPlacedScreen.caption(for: .finalAssembly),
            "You can follow it from final assembly to your dealer."
        )
    }

    // MARK: - F1.7b MUST 1: existingFinanceLine adds /mo and never doubles it

    func testExistingFinanceLineAddsSlashMo() {
        // Tenant fixture: lender "Meridian Financial Services", "$1,032" (no "/"), 36 months.
        let ef = AcquireConfig.ExistingFinance(
            lender: "Meridian Financial Services",
            originalAmount: nil,
            rate: nil,
            monthly: "$1,032",
            termMonths: nil,
            monthsRemaining: 36,
            outstanding: nil,
            onTimePayments: nil,
            note: nil
        )
        let line = UpgradeStoryReviewScreen.existingFinanceLine(ef)
        XCTAssertEqual(line, "Meridian Financial Services · $1,032/mo · 36 months left")
    }

    func testExistingFinanceLineNoDoubleSlashMo() {
        // Monthly already carries "/mo" — no second "/mo" appended.
        let ef = AcquireConfig.ExistingFinance(
            lender: "Meridian Financial Services",
            originalAmount: nil,
            rate: nil,
            monthly: "$1,032/mo",
            termMonths: nil,
            monthsRemaining: 36,
            outstanding: nil,
            onTimePayments: nil,
            note: nil
        )
        let line = UpgradeStoryReviewScreen.existingFinanceLine(ef)
        XCTAssertEqual(line, "Meridian Financial Services · $1,032/mo · 36 months left")
    }
}

// MARK: - K8a: Review Order & Delivery (spec 2026-12-07-ios-upgrade-flow-kiosk-parity)

extension UpgradeStoryReviewPlacedTrackingTests {

    // MARK: MUST 5 — CTA title is "Confirm order" (guards M4)

    func testCtaTitleIsConfirmOrder() {
        // M4 mutant: changing ctaTitle to the old value must trip this.
        XCTAssertEqual(UpgradeStoryReviewScreen.ctaTitle, "Confirm order",
                       "CTA must be 'Confirm order' (kiosk); was 'Place reservation' before K8a")
    }

    // MARK: MUST 2 — summaryRows labels and values

    func testSummaryRowsLabelsAreKioskOrder() {
        let state = makeState()
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.map(\.label),
                       ["Model", "Trim", "Color", "Interior", "Accessories", "Pickup"])
    }

    func testSummaryRowsModelIsFullModelName() {
        let state = makeState()
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Model" })?.value,
                       UpgradeStoryCatalog.fullModelName)
    }

    func testSummaryRowsTrimStripsPrefixToShortName() {
        // "Trailwind Sport" → "Sport"
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Trim" })?.value, "Sport",
                       "Trim row must drop 'Trailwind ' prefix")
    }

    func testSummaryRowsColorUsesColourName() {
        let state = makeState(colourIdx: 1) // Silver Metallic
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Color" })?.value, "Silver Metallic")
    }

    func testSummaryRowsAccessoriesNoneWhenEmpty() {
        let state = makeState()
        state.accessoryIds = []
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Accessories" })?.value, "None")
    }

    func testSummaryRowsAccessoriesListedWhenPresent() {
        let state = makeState()
        state.accessoryIds = ["tow-package"]
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Accessories" })?.value, "Tow Package")
    }

    // MUST 2, M1 guard: Pickup must be "Home delivery" when deliveryMethod is .home
    func testSummaryRowsPickupHomDelivery() {
        let state = makeState()
        state.deliveryMethod = .home
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Pickup" })?.value, "Home delivery",
                       "M1: Pickup must reflect home delivery — not dealer name")
    }

    func testSummaryRowsPickupDealerName() {
        let state = makeState()
        state.deliveryMethod = .dealer
        state.dealerName = "Meridian of Portland"
        let rows = UpgradeStoryReviewScreen.summaryRows(state)
        XCTAssertEqual(rows.first(where: { $0.label == "Pickup" })?.value, "Meridian of Portland")
    }

    // MARK: MUST 3 — deliveryRows parts and total

    func testDeliveryRowsDefaultPath() {
        // Sport (finalAssembly 4–6w) + Classic (0w) + no accessories + dealer
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")! // finalAssembly
        state.interior = UpgradeStoryCatalog.interiors[0]           // Classic, 0w
        state.accessoryIds = []
        state.deliveryMethod = .dealer

        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertEqual(rows.map(\.label), ["Final assembly and transport", "Total"],
                       "Default path: only availability row + Total")
        XCTAssertEqual(rows.last?.value, "4–6 weeks",
                       "Default path Total must be 4–6 weeks (Sport finalAssembly base)")
    }

    func testDeliveryRowsInStockUseDealerPreparationLabel() {
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")! // inStock
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertTrue(rows.contains(where: { $0.label == "Dealer preparation" }),
                      "inStock trim must use 'Dealer preparation' label")
        XCTAssertFalse(rows.contains(where: { $0.label == "Final assembly and transport" }),
                       "inStock trim must not show 'Final assembly and transport'")
    }

    func testDeliveryRowsSportInteriorAddsRow() {
        let state = makeState()
        state.interior = UpgradeStoryCatalog.interiors[1] // Sport, 6–10w
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertTrue(rows.contains(where: { $0.label == "Sport interior" }),
                      "Sport interior must appear when addedWeeks > 0")
        XCTAssertEqual(rows.first(where: { $0.label == "Sport interior" })?.value, "6–10 weeks")
    }

    // M2 guard: "Dealer fitting" row must appear when accessories are chosen
    func testDeliveryRowsDealerFittingAppearsWithAccessories() {
        let state = makeState()
        state.accessoryIds = ["tow-package"]
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertTrue(rows.contains(where: { $0.label == "Dealer fitting" }),
                      "M2: 'Dealer fitting' row must appear when accessories are chosen")
        XCTAssertEqual(rows.first(where: { $0.label == "Dealer fitting" })?.value, "3 weeks")
    }

    // M3 guard: Total row value must equal state.deliveryWeeks formatted as a range
    func testDeliveryRowsTotalMatchesStateDeliveryWeeks() {
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!   // finalAssembly 4–6
        state.interior = UpgradeStoryCatalog.interiors[0]             // Classic 0w
        state.accessoryIds = []
        state.deliveryMethod = .dealer
        // deliveryWeeks = 4...6
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        let totalRow = rows.first(where: { $0.label == "Total" })
        XCTAssertNotNil(totalRow, "Must have a Total row")
        let lo = state.deliveryWeeks.lowerBound, hi = state.deliveryWeeks.upperBound
        let expected = lo == hi ? (lo == 1 ? "1 week" : "\(lo) weeks") : "\(lo)–\(hi) weeks"
        XCTAssertEqual(totalRow?.value, expected,
                       "M3: Total value must equal state.deliveryWeeks formatted as weeks")
    }

    /// Parts sum equals Total for the default path and for Sport + 2 accessories + home.
    func testDeliveryRowsPartsSumEqualsTotal() {
        // — Default path —
        let defState = makeState()
        defState.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!
        defState.interior = UpgradeStoryCatalog.interiors[0]
        defState.accessoryIds = []
        defState.deliveryMethod = .dealer
        // parts: 4...6 → total 4...6
        let defRows = UpgradeStoryReviewScreen.deliveryRows(defState)
        XCTAssertEqual(defRows.last?.value, "4–6 weeks", "Default: Total must be 4–6 weeks")

        // — Sport + 2 accessories + home —
        let sportState = makeState()
        sportState.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!   // finalAssembly 4–6w
        sportState.interior = UpgradeStoryCatalog.interiors[1]             // Sport 6–10w
        sportState.accessoryIds = ["tow-package", "all-terrain-wheels"]   // fitting 3–3w
        sportState.deliveryMethod = .home                                   // +1w
        // 4+6+3+1 ... 6+10+3+1 = 14...20
        XCTAssertEqual(sportState.deliveryWeeks, 14...20,
                       "Sport + 2 acc + home: deliveryWeeks must be 14...20")
        let sportRows = UpgradeStoryReviewScreen.deliveryRows(sportState)
        XCTAssertEqual(sportRows.last?.value, "14–20 weeks",
                       "Sport + 2 acc + home: Total must be 14–20 weeks (sum of parts)")
        XCTAssertTrue(sportRows.contains(where: { $0.label == "Sport interior" }))
        XCTAssertTrue(sportRows.contains(where: { $0.label == "Dealer fitting" }))
        XCTAssertTrue(sportRows.contains(where: { $0.label == "Home delivery" }))
    }

    func testDeliveryRowsHomeDeliveryRowAppearsWhenChosen() {
        let state = makeState()
        state.deliveryMethod = .home
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertTrue(rows.contains(where: { $0.label == "Home delivery" && $0.value == "1 week" }),
                      "'Home delivery' row must appear with value '1 week' when home is chosen")
    }

    func testDeliveryRowsNoHomeRowWhenDealer() {
        let state = makeState()
        state.deliveryMethod = .dealer
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertFalse(rows.contains(where: { $0.label == "Home delivery" }),
                       "'Home delivery' row must not appear when dealer pickup is chosen")
    }

    func testDeliveryRowsAlwaysEndsWithTotal() {
        let state = makeState()
        let rows = UpgradeStoryReviewScreen.deliveryRows(state)
        XCTAssertEqual(rows.last?.label, "Total", "deliveryRows must always end with 'Total'")
    }
}

// MARK: - K8b: Order placed and tracking in kiosk's order-card layout

extension UpgradeStoryReviewPlacedTrackingTests {

    // MARK: MUST 1 — orderLabel includes "#" (guards M1)

    func testOrderLabelIncludesHash() {
        // M1 mutant: removing "#" must trip this test.
        let label = UpgradeStoryPlacedScreen.orderLabel("ORD-2026-12-9499")
        XCTAssertTrue(label.contains("#"),
                      "M1: orderLabel must contain '#': \(label)")
        XCTAssertEqual(label, "Order #ORD-2026-12-9499")
    }

    // MARK: MUST 1 — body(for:) for both availabilities (guards M2)

    func testBodyFinalAssemblyMentionsAssemblyAndDelivery() {
        let body = UpgradeStoryPlacedScreen.body(for: .finalAssembly)
        XCTAssertTrue(body.contains("final assembly"),
                      "finalAssembly body must mention 'final assembly': \(body)")
        XCTAssertTrue(body.contains("delivery"),
                      "finalAssembly body must mention 'delivery': \(body)")
    }

    func testBodyInStockDoesNotMentionFinalAssembly() {
        // M2: in-stock body must not bleed final-assembly language.
        let body = UpgradeStoryPlacedScreen.body(for: .inStock)
        XCTAssertFalse(body.lowercased().contains("final assembly"),
                       "M2: in-stock body must not mention 'final assembly': \(body)")
        XCTAssertFalse(body.lowercased().contains("manufacturing"),
                       "M2: in-stock body must not mention 'manufacturing': \(body)")
    }

    func testBodyInStockMentionsDealerPrepares() {
        XCTAssertEqual(UpgradeStoryPlacedScreen.body(for: .inStock),
                       "You can track your car as your dealer prepares it.")
    }

    // MARK: MUST 2 — status chip text is "Reservation placed" (guards M4)

    func testStatusChipTextIsReservationPlaced() {
        // M4 mutant: changing statusChipText to "Order Placed" must trip this.
        XCTAssertEqual(UpgradeStoryTrackingScreen.statusChipText, "Reservation placed",
                       "M4: status chip must read 'Reservation placed', not 'Order Placed'")
    }

    // MARK: MUST 3 — every stage id from trackingStages() has a non-empty description (guards M3)

    func testEveryInStockStageIdHasNonEmptyDescription() {
        // in-stock path: placed, payment, dealer-prep, ready
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport-s")!   // inStock
        state.placeReservation()
        for stage in state.trackingStages() {
            let desc = UpgradeStoryTrackingScreen.stageDescription(id: stage.id)
            XCTAssertFalse(desc.isEmpty,
                           "M3: stage '\(stage.id)' (in-stock path) must have a non-empty description")
        }
    }

    func testEveryFinalAssemblyStageIdHasNonEmptyDescription() {
        // final-assembly path: placed, payment, final-assembly, quality, shipped, at-dealer, ready
        let state = makeState()
        state.trim = UpgradeStoryCatalog.trim(id: "trailwind-sport")!     // finalAssembly
        state.placeReservation()
        for stage in state.trackingStages() {
            let desc = UpgradeStoryTrackingScreen.stageDescription(id: stage.id)
            XCTAssertFalse(desc.isEmpty,
                           "M3: stage '\(stage.id)' (final-assembly path) must have a non-empty description")
        }
    }

    func testKnownStageDescriptions() {
        // Spot-check each id the brief specifies.
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "placed"),
                       "Kept on this phone. Nothing is sent to a dealer.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "payment"),
                       "Deposit and paperwork with your dealer.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "final-assembly"),
                       "Final systems are fitted and checked.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "quality"),
                       "Inspection before the car ships.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "shipped"),
                       "On its way to your dealer.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "at-dealer"),
                       "Your dealer prepares it for handover.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "dealer-prep"),
                       "Your dealer prepares it for handover.")
        XCTAssertEqual(UpgradeStoryTrackingScreen.stageDescription(id: "ready"),
                       "Ready to pick up.")
    }
}
