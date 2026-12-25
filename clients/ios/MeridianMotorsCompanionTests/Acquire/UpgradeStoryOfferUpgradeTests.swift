import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for the upgrade story blocks 2 and 3
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Each MUST in T2.1 gets one test. Static helpers on `UpgradeStoryUpgradeScreen` are
/// called directly — no SwiftUI instantiation needed.
final class UpgradeStoryOfferUpgradeTests: XCTestCase {

    // MARK: - Helpers

    private static func makeVehicle(
        make: String? = nil,
        year: Int? = nil,
        purchaseDate: String? = nil,
        odometer: Int? = nil,
        totalTrips: Int? = nil
    ) -> VehicleInfo {
        VehicleInfo(
            vehicleId: "v-test",
            vin: nil,
            make: make,
            model: "Azimuth",
            year: year,
            color: nil,
            licensePlate: nil,
            vehicleType: nil,
            fuelType: nil,
            odometer: odometer,
            mileage: nil,
            fuelLevel: nil,
            engineTemp: nil,
            batteryVoltage: nil,
            batterySoh: nil,
            batteryCapacityKwh: nil,
            lastSpeed: nil,
            lastLatitude: nil,
            lastLongitude: nil,
            lastSeenAt: nil,
            fleetId: nil,
            status: nil,
            connectionStatus: nil,
            name: nil,
            fleetName: nil,
            enrollmentStatus: nil,
            purchaseDate: purchaseDate,
            purchasePrice: nil,
            totalTrips: totalTrips
        )
    }

    private static func makeService(category: String?) -> ServiceRecord {
        ServiceRecord(
            vehicleId: "v-test",
            serviceDate: "2024-01-01T00:00:00Z",
            status: "COMPLETED",
            category: category,
            serviceType: nil,
            description: nil,
            notes: nil,
            make: nil,
            model: nil,
            mileageAtService: nil,
            cost: nil,
            provider: nil,
            providerType: nil,
            requestNumber: nil,
            triagePriority: nil,
            reportedSymptom: nil,
            scheduledFor: nil,
            source: nil,
            createdVia: nil,
            driverId: nil
        )
    }

    // MARK: - MUST 1: Full tile set with real data

    /// Vehicle: purchaseDate ~3.5 years ago, odometer 5262, 443 trips, make "Meridian".
    /// Service: 3 completed records (1 "SCHEDULED" → 2 unscheduled).
    /// Expects 6 tiles: values "3", "3 yr", "443", "2", "1", "✓"; avg "7.4 mi".
    func testFullTileSetWithRealData() {
        // 3.5 years ago = 42 months; use yyyy-MM-dd format for reliability.
        let pd = Calendar.current.date(byAdding: .month, value: -42, to: Date())!
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd"
        let pdString = df.string(from: pd)

        let vehicle = Self.makeVehicle(
            make: "Meridian",
            year: 2023,
            purchaseDate: pdString,
            odometer: 5262,
            totalTrips: 443
        )
        let service = [
            Self.makeService(category: "SCHEDULED"),
            Self.makeService(category: "REPAIR"),
            Self.makeService(category: "UNSCHEDULED"),
        ]

        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: vehicle,
            completedService: service,
            ownedMake: "Meridian",
            now: Date()
        )

        XCTAssertEqual(tiles.count, 6, "Expected 6 tiles")

        XCTAssertEqual(tiles[0].label, "Website activity")
        XCTAssertEqual(tiles[0].value, "3")

        XCTAssertEqual(tiles[1].label, "Ownership Milestone")
        XCTAssertEqual(tiles[1].value, "3 yr")

        XCTAssertEqual(tiles[2].label, "Vehicle data")
        XCTAssertEqual(tiles[2].value, "443")
        // avg = 5262 / 443 = 11.88 → "11.9" (odometer is miles, no km conversion needed)
        XCTAssertTrue(tiles[2].caption.contains("11.9 mi"),
                      "caption should contain '11.9 mi', got: \(tiles[2].caption)")

        XCTAssertEqual(tiles[3].label, "Service history")
        XCTAssertEqual(tiles[3].value, "2")

        XCTAssertEqual(tiles[4].label, "History")
        XCTAssertEqual(tiles[4].value, "1")

        XCTAssertEqual(tiles[5].label, "App activity")
        XCTAssertEqual(tiles[5].value, "✓")
    }

    // MARK: - MUST 2: No vehicle, no service → two example tiles + footnote true

    func testNoVehicleNoServiceGivesTwoExampleTiles() {
        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: nil,
            completedService: [],
            ownedMake: nil,
            now: Date()
        )
        XCTAssertEqual(tiles.count, 2, "Only the two example tiles when no data")
        XCTAssertTrue(tiles[0].isExample)
        XCTAssertTrue(tiles[1].isExample)
        XCTAssertTrue(UpgradeStoryUpgradeScreen.showsExampleFootnote(tiles))
    }

    // MARK: - MUST 3: Ownership falls back to model year when purchaseDate is nil

    func testOwnershipFallsBackToModelYear() {
        let vehicle = Self.makeVehicle(make: nil, year: 2023, purchaseDate: nil)
        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: vehicle,
            completedService: [],
            ownedMake: nil,
            now: Date()
        )
        let ownershipTile = tiles.first { $0.label == "Ownership Milestone" }
        XCTAssertNotNil(ownershipTile, "Ownership Milestone tile should appear when model year is available")
        XCTAssertTrue(ownershipTile!.value.hasSuffix(" yr"),
                      "Value should be formatted as 'N yr', got: \(ownershipTile!.value)")
    }

    // MARK: - F1.7b MUST 2: ownership label wording

    func testOwnershipLabelWording() {
        // 0.4 fractional years → Calendar.year gives 0 → "Under 1 year"
        XCTAssertEqual(UpgradeStoryUpgradeScreen.ownershipLabel(0), "Under 1 year",
                       "0.4 yr floors to 0 → Under 1 year")
        // 1.0 exact years → 1 → "1 year"
        XCTAssertEqual(UpgradeStoryUpgradeScreen.ownershipLabel(1), "1 year",
                       "1.0 yr → 1 year")
        // 1.6 fractional years → Calendar.year gives 1 → still "1 year"
        XCTAssertEqual(UpgradeStoryUpgradeScreen.ownershipLabel(1), "1 year",
                       "1.6 yr floors to 1 → 1 year")
        // 3.6 fractional years → Calendar.year gives 3 → "3 years"
        XCTAssertEqual(UpgradeStoryUpgradeScreen.ownershipLabel(3), "3 years",
                       "3.6 yr floors to 3 → 3 years")
    }

    // MARK: - MUST 4: Category counting rules

    /// "SCHEDULED" (uppercase) → excluded; "REPAIR", "UNSCHEDULED", nil → counted.
    /// "scheduled" (lowercase) → excluded.
    func testServiceCategoryCounting() {
        let vehicle = Self.makeVehicle(make: nil, year: 2023, totalTrips: nil)
        let service = [
            Self.makeService(category: "SCHEDULED"),    // excluded
            Self.makeService(category: "REPAIR"),       // counted
            Self.makeService(category: "UNSCHEDULED"),  // counted
            Self.makeService(category: nil),            // counted
            Self.makeService(category: "scheduled"),    // excluded (case-insensitive)
        ]

        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: vehicle,
            completedService: service,
            ownedMake: nil,
            now: Date()
        )
        let svcTile = tiles.first { $0.label == "Service history" }
        XCTAssertNotNil(svcTile)
        XCTAssertEqual(svcTile?.value, "3",
                       "REPAIR + UNSCHEDULED + nil = 3; got \(svcTile?.value ?? "nil")")
    }

    // MARK: - MUST 5: "Your price" string precedence

    private func makeOffer(priceAfterLoyalty: String?, msrp: String?, loyaltyDiscount: String?) -> AcquireConfig.UpgradeOffer {
        // Build via JSON round-trip to avoid a mammoth memberwise init.
        var dict: [String: String] = [:]
        dict["modelName"] = "Meridian Trailwind"
        if let p = priceAfterLoyalty { dict["priceAfterLoyalty"] = p }
        if let m = msrp { dict["price"] = m }
        if let l = loyaltyDiscount { dict["loyaltyDiscount"] = l }
        let data = try! JSONSerialization.data(withJSONObject: dict)
        return try! JSONDecoder().decode(AcquireConfig.UpgradeOffer.self, from: data)
    }

    func testYourPriceStringPrecedence() throws {
        // Case A: priceAfterLoyalty wins over computed (they differ intentionally).
        // priceAfterLoyalty = "$60,000"; computed = 66400 − 3000 = $63,400.
        let offerA = makeOffer(priceAfterLoyalty: "$60,000", msrp: "$66,400", loyaltyDiscount: "$3,000")
        let stateA = UpgradeStoryState(offer: offerA, acquire: nil)
        XCTAssertEqual(UpgradeStoryUpgradeScreen.yourPriceString(offer: offerA, state: stateA), "$60,000")

        // Case B: no priceAfterLoyalty → computed from state (basePrice – loyalty).
        let offerB = makeOffer(priceAfterLoyalty: nil, msrp: "$66,400", loyaltyDiscount: "$3,000")
        let stateB = UpgradeStoryState(offer: offerB, acquire: nil)
        // yourPrice = 66400 + 0 options - 3000 loyalty = 63400 → "$63,400"
        let result = UpgradeStoryUpgradeScreen.yourPriceString(offer: offerB, state: stateB)
        XCTAssertNotNil(result, "computed price should be available")
        XCTAssertTrue(result!.contains("63"), "computed price should reflect MSRP minus discount, got: \(result!)")

        // Case C: neither → nil.
        let offerC = makeOffer(priceAfterLoyalty: nil, msrp: nil, loyaltyDiscount: nil)
        let stateC = UpgradeStoryState(offer: offerC, acquire: nil)
        XCTAssertNil(UpgradeStoryUpgradeScreen.yourPriceString(offer: offerC, state: stateC))
    }

    // MARK: - M3 guard: showsExampleFootnote returns false for a non-example list

    func testShowsExampleFootnoteReturnsFalseWhenNoExamplesPresent() {
        let nonExampleTiles = [
            UpgradeStoryUpgradeScreen.ReasonTile(
                label: "Ownership", value: "3 yr",
                caption: "3 years with your 2023 Meridian Azimuth", isExample: false),
            UpgradeStoryUpgradeScreen.ReasonTile(
                label: "Service history", value: "2",
                caption: "unscheduled visits on record", isExample: false),
        ]
        XCTAssertFalse(UpgradeStoryUpgradeScreen.showsExampleFootnote(nonExampleTiles),
                       "No example tiles should give false")
    }

    // MARK: - F1.4 / K2: offer sheet terms (block 2)

    // Helper: build a minimal offer for the terms tests.
    private func makeTermsOffer(
        price: String? = "$66,400",
        loyaltyDiscount: String? = "$3,000",
        tradeInCredit: String? = "$44,200",
        rate: String? = "4.6% APR",
        termMonths: Int? = 72,
        monthly: String? = "$923",
        modelName: String = "2027 Meridian Trailwind"
    ) -> AcquireConfig.UpgradeOffer {
        var dict: [String: Any] = ["modelName": modelName]
        if let p = price            { dict["price"] = p }
        if let l = loyaltyDiscount  { dict["loyaltyDiscount"] = l }
        if let t = tradeInCredit    { dict["tradeInCredit"] = t }
        if let m = monthly          { dict["monthly"] = m }
        if rate != nil || termMonths != nil {
            var fin: [String: Any] = [:]
            if let r = rate         { fin["rate"] = r }
            if let n = termMonths   { fin["termMonths"] = n }
            if let m = monthly      { fin["monthly"] = m }
            dict["finance"] = fin
        }
        let data = try! JSONSerialization.data(withJSONObject: dict)
        return try! JSONDecoder().decode(AcquireConfig.UpgradeOffer.self, from: data)
    }

    private func makeAcquire(outstanding: String = "$34,600") -> AcquireConfig {
        let dict: [String: Any] = [
            "existingFinance": ["outstanding": outstanding]
        ]
        let data = try! JSONSerialization.data(withJSONObject: dict)
        return try! JSONDecoder().decode(AcquireConfig.self, from: data)
    }

    /// Builds a TradeInScore that gives score 86, used for the agreement test.
    /// health=100 (pts +15), distance (pts +8, ratio=0.6), usage (pts +6, avg 18 km),
    /// 1 scheduled service (pts +2), 0 repairs. Baseline 55 → total 86.
    private func makeScore86(now: Date) -> TradeInScore {
        let ownedSince = now.addingTimeInterval(-2 * 365.25 * 24 * 3600) // exactly 2 years
        return TradeInScore(
            healthScore: 100,
            odometerKm: 21_600,   // 21600 / (18000 * 2) = 0.6 → pts 8
            totalTrips: 1_200,    // avg = 18 km (<=25) → pts 6
            ownedSince: ownedSince,
            completedScheduledServices: 1,  // pts 2
            completedRepairs: 0,
            now: now
        )
    }

    // MARK: - MUST 2: agreement test (the two figures in sheetTerms match the screens)

    func testSheetTermsAgreementWithStagingFigures() {
        let now = Date()
        let offer = makeTermsOffer()
        let acquire = makeAcquire()
        let score = makeScore86(now: now)

        // The sheetTerms function must produce "Trade-in $40,000 / $931/month".
        XCTAssertEqual(
            UpgradeOfferBanner.sheetTerms(offer: offer, acquire: acquire, tradeInScore: score),
            "Trade-in $40,000 / $931/month",
            "sheetTerms must produce 'Trade-in $40,000 / $931/month' with staging figures"
        )

        // The $40,000 must equal what UpgradeStoryTradeInScreen.apply writes to state.
        let tradeInState = UpgradeStoryState(offer: offer, acquire: acquire)
        UpgradeStoryTradeInScreen.apply(range: score, to: tradeInState)
        XCTAssertEqual(tradeInState.tradeInRange?.low, 40_000,
                       "trade-in screen's low end must be $40,000")

        // The $931 must equal estimatedMonthly after walking through select(listOrder()[0]).
        let reviewState = UpgradeStoryState.defaultPath(
            offer: offer,
            acquire: acquire,
            tradeInRange: tradeInState.tradeInRange
        )
        UpgradeStoryFindScreen.select(UpgradeStoryFindScreen.listOrder()[0], in: reviewState)
        XCTAssertEqual(UpgradeStoryReviewScreen.estimatedMonthly(reviewState), 931,
                       "review monthly must be $931 on the default path")
    }

    // MARK: - MUST 1: sheetTerms fallback when no score or no trade-in credit

    func testSheetTermsNoScoreShowsEstMonthly() {
        let offer = makeTermsOffer()
        let acquire = makeAcquire()
        // No tradeInScore → "Est. $X/month" (computed without trade-in).
        let result = UpgradeOfferBanner.sheetTerms(offer: offer, acquire: acquire, tradeInScore: nil)
        XCTAssertNotNil(result, "sheetTerms must return a string when monthly is computable")
        XCTAssertTrue(result!.hasPrefix("Est. $"),
                      "no-score fallback must start with 'Est. $', got: \(result!)")
        XCTAssertTrue(result!.hasSuffix("/month"),
                      "no-score fallback must end with '/month', got: \(result!)")
        XCTAssertFalse(result!.contains("Trade-in"),
                       "no-score fallback must not show Trade-in prefix")
    }

    func testSheetTermsNoTradeInCreditShowsEstMonthly() {
        let offer = makeTermsOffer(tradeInCredit: nil)
        let acquire = makeAcquire()
        let score = makeScore86(now: Date())
        let result = UpgradeOfferBanner.sheetTerms(offer: offer, acquire: acquire, tradeInScore: score)
        XCTAssertNotNil(result)
        XCTAssertTrue(result!.hasPrefix("Est. $"),
                      "no-tradeInCredit fallback must start with 'Est. $', got: \(result!)")
    }

    func testSheetTermsNilWhenNoMonthlyComputable() {
        // Offer with no finance terms → estimatedMonthly returns nil → sheetTerms nil.
        let offer = makeTermsOffer(rate: nil, termMonths: nil, monthly: nil)
        XCTAssertNil(UpgradeOfferBanner.sheetTerms(offer: offer, acquire: nil, tradeInScore: nil),
                     "sheetTerms must be nil when monthly cannot be computed")
    }

    func testSheetTermsUnsupportedOfferDelegatesToSheetCaption() {
        // An unsupported offer (not Trailwind) uses the old sheetCaption behavior.
        let offer = makeTermsOffer(modelName: "Meridian Summit")
        let result = UpgradeOfferBanner.sheetTerms(offer: offer, acquire: nil, tradeInScore: nil)
        XCTAssertEqual(result, UpgradeOfferBanner.sheetCaption(offer),
                       "unsupported offers must delegate to sheetCaption")
    }

    // MARK: - MUST 3: titleLines splits a leading year

    func testTitleLinesSplitsLeadingFourDigitYear() {
        XCTAssertEqual(UpgradeOfferBanner.titleLines("2027 Meridian Trailwind"),
                       ["2027", "Meridian Trailwind"])
        XCTAssertEqual(UpgradeOfferBanner.titleLines("2026 Meridian Trailwind"),
                       ["2026", "Meridian Trailwind"])
    }

    func testTitleLinesNoYearReturnsOneElement() {
        XCTAssertEqual(UpgradeOfferBanner.titleLines("Meridian Trailwind"),
                       ["Meridian Trailwind"])
    }

    func testTitleLinesThreeDigitPrefixIsNotSplit() {
        XCTAssertEqual(UpgradeOfferBanner.titleLines("202 Short"), ["202 Short"])
    }

    func testTitleLinesFourDigitsWithNoTrailingNameReturnsSingleElement() {
        // "2027" alone: no rest → 1 element
        XCTAssertEqual(UpgradeOfferBanner.titleLines("2027"), ["2027"])
    }

    // MARK: - M4 guard: close fires onClose, not onDecline

    func testCloseFiresOnClose() {
        var closeCalled = false
        var declineCalled = false
        let offer = makeTermsOffer()
        let action = UpgradeOfferBanner.closeButtonAction(
            onClose: { closeCalled = true },
            onDecline: { _ in declineCalled = true },
            offer: offer
        )
        action()
        XCTAssertTrue(closeCalled, "close must call onClose (not-now dismissal) — M4 guard")
        XCTAssertFalse(declineCalled, "close must NOT call onDecline (permanent dismissal) — M4 guard")
    }

    // MARK: - K3

    // K3 MUSTs: kiosk labels/order, historyCaption, footnote text.
    //
    // Mutants exercised:
    //   M1 — historyCaption always returns "Meridian" → testHistoryCaptionTrailwind fails.
    //   M2 — labels reverted to "Ownership"/"Your trips"/"Brand" → testKioskLabelsAndOrder fails.
    //   M3 — tile order swapped (Ownership↔Vehicle data) → testKioskLabelsAndOrder fails.
    //   M4 — footnote still says "trips" → testKioskFootnoteText fails.

    /// M1 guard: "Trailwind" model → "You already drive a Trailwind".
    func testHistoryCaptionTrailwind() {
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: "Trailwind"),
            "You already drive a Trailwind",
            "model 'Trailwind' must produce Trailwind caption"
        )
        // Case-insensitive
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: "meridian trailwind"),
            "You already drive a Trailwind",
            "case-insensitive match"
        )
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: "TRAILWIND"),
            "You already drive a Trailwind",
            "uppercase Trailwind must still match"
        )
    }

    /// Non-Trailwind models (including the current staging value "Azimuth") yield
    /// "You already drive a Meridian". nil also yields the Meridian fallback.
    func testHistoryCaptionNonTrailwind() {
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: "Azimuth"),
            "You already drive a Meridian",
            "Azimuth (current staging model) must produce Meridian caption"
        )
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: "Summit"),
            "You already drive a Meridian"
        )
    }

    func testHistoryCaptionNil() {
        XCTAssertEqual(
            UpgradeStoryUpgradeScreen.historyCaption(model: nil),
            "You already drive a Meridian",
            "nil model must produce Meridian fallback"
        )
    }

    /// M2 + M3 guard: all 6 tile labels in kiosk order.
    func testKioskLabelsAndOrder() {
        // Provide enough data for all 6 tiles to appear.
        let pd = Calendar.current.date(byAdding: .year, value: -3, to: Date())!
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd"
        let vehicle = Self.makeVehicle(
            make: "Meridian",
            year: 2023,
            purchaseDate: df.string(from: pd),
            odometer: 15_000,
            totalTrips: 500
        )
        let service = [Self.makeService(category: "REPAIR")]
        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: vehicle,
            completedService: service,
            ownedMake: "Meridian",
            now: Date()
        )
        XCTAssertEqual(tiles.count, 6, "All 6 tiles expected")
        // M2: labels must be the kiosk names (not "Ownership"/"Your trips"/"Brand")
        XCTAssertEqual(tiles[0].label, "Website activity")
        XCTAssertEqual(tiles[1].label, "Ownership Milestone",
                       "M2 guard: label must be 'Ownership Milestone', not 'Ownership'")
        XCTAssertEqual(tiles[2].label, "Vehicle data",
                       "M2 guard: label must be 'Vehicle data', not 'Your trips'")
        XCTAssertEqual(tiles[3].label, "Service history")
        XCTAssertEqual(tiles[4].label, "History",
                       "M2 guard: label must be 'History', not 'Brand'")
        XCTAssertEqual(tiles[5].label, "App activity")
        // M3: order must be Website→OwnershipMilestone→VehicleData→Service→History→App
        let labels = tiles.map(\.label)
        let expected = ["Website activity", "Ownership Milestone", "Vehicle data",
                        "Service history", "History", "App activity"]
        XCTAssertEqual(labels, expected, "M3 guard: tile order must match kiosk order")
    }

    /// M4 guard: footnote must say "vehicle data", not "trips".
    func testKioskFootnoteText() {
        // Two example tiles present → showsExampleFootnote is true → footnote shown.
        let tiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: nil,
            completedService: [],
            ownedMake: nil,
            now: Date()
        )
        XCTAssertTrue(UpgradeStoryUpgradeScreen.showsExampleFootnote(tiles),
                      "example tiles present, footnote must show")
        // Read from the production constant so this test fails when the
        // constant is mutated (e.g. "vehicle data" → "trips").
        let footnote = UpgradeStoryUpgradeScreen.exampleFootnoteText
        XCTAssertFalse(footnote.contains("trips"),
                       "M4 guard: footnote must NOT say 'trips', got: \(footnote)")
        XCTAssertTrue(footnote.contains("vehicle data"),
                      "M4 guard: footnote must say 'vehicle data'")
        XCTAssertTrue(footnote.contains("Ownership") && footnote.contains("service"),
                      "footnote must mention Ownership and service")
    }

    /// History tile caption uses historyCaption(model:), so an Azimuth owner
    /// (current staging) sees "Meridian" and a future Trailwind owner sees "Trailwind".
    func testHistoryTileCaptionUsesOwnersModel() {
        let azimuthVehicle = Self.makeVehicle(make: "Meridian", year: 2023)
        let azimuthTiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: azimuthVehicle,
            completedService: [],
            ownedMake: "Meridian",
            now: Date()
        )
        let azimuthHistory = azimuthTiles.first { $0.label == "History" }
        XCTAssertNotNil(azimuthHistory, "History tile must appear for Meridian make")
        XCTAssertEqual(azimuthHistory?.caption, "You already drive a Meridian",
                       "Azimuth model → 'You already drive a Meridian'")

        // Tuesday's staging car: 2023 Meridian Trailwind
        var trailwindVehicle = Self.makeVehicle(make: "Meridian", year: 2023)
        // VehicleInfo.model is "Azimuth" in makeVehicle; we need a Trailwind fixture.
        // Build via JSON round-trip to override the model field.
        let dict: [String: Any] = [
            "vehicleId": "v-trailwind", "make": "Meridian", "model": "Trailwind", "year": 2023
        ]
        let data = try! JSONSerialization.data(withJSONObject: dict)
        let trailwindInfo = try! JSONDecoder().decode(VehicleInfo.self, from: data)

        let trailwindTiles = UpgradeStoryUpgradeScreen.reasonTiles(
            vehicle: trailwindInfo,
            completedService: [],
            ownedMake: "Meridian",
            now: Date()
        )
        let trailwindHistory = trailwindTiles.first { $0.label == "History" }
        XCTAssertNotNil(trailwindHistory, "History tile must appear for Trailwind model")
        XCTAssertEqual(trailwindHistory?.caption, "You already drive a Trailwind",
                       "Trailwind model → 'You already drive a Trailwind'")
    }
}
