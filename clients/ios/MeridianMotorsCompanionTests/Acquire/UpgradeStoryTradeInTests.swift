import XCTest
@testable import MeridianMotorsCompanion

/// Screen-data tests for the upgrade story trade-in screen
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`, task T2.2).
final class UpgradeStoryTradeInTests: XCTestCase {

    // MARK: - Helpers

    /// Minimal `ServiceRecord` with just the fields the score builder reads.
    private func svc(_ category: String?, date: String = "2024-01-01T00:00:00Z") -> ServiceRecord {
        ServiceRecord(
            vehicleId: "v1", serviceDate: date, status: "COMPLETED",
            category: category, serviceType: nil, description: nil, notes: nil,
            make: nil, model: nil, mileageAtService: nil, cost: nil,
            provider: nil, providerType: nil, requestNumber: nil,
            triagePriority: nil, reportedSymptom: nil, scheduledFor: nil,
            source: nil, createdVia: nil, driverId: nil
        )
    }

    /// Minimal `UpgradeOffer` with only the trade-in credit set.
    private func offer(credit: String? = "$44,200") -> AcquireConfig.UpgradeOffer {
        AcquireConfig.UpgradeOffer(
            offerId: "test-offer", modelName: "Meridian Trailwind",
            rationale: nil, price: nil, imageUrl: nil,
            testRideAvailable: nil, finance: nil, specComparison: nil,
            tradeInCredit: credit,
            loyaltyDiscount: nil, loyaltyBasis: nil, priceAfterLoyalty: nil,
            monthly: nil, validUntil: nil, disclosure: nil, ivePackage: nil
        )
    }

    // MARK: - MUST 1: score splits SCHEDULED vs repairs correctly

    /// Three completed records — one SCHEDULED, two non-scheduled — must produce
    /// completedScheduledServices == 1 and completedRepairs == 2.
    func testScoreSplitsScheduledAndRepairs() {
        let records = [
            svc("SCHEDULED"),  // counts as scheduled
            svc("REPAIR"),     // counts as repair
            svc(nil),          // no category: counts as repair
        ]
        let result = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: records, healthScore: nil, now: Date()
        )

        XCTAssertEqual(result.completedScheduledServices, 1,
                       "SCHEDULED category should count as scheduled")
        XCTAssertEqual(result.completedRepairs, 2,
                       "Non-SCHEDULED records should count as repairs")

        let sf = result.factors.first { $0.label == "Service record" }
        XCTAssertNotNil(sf, "Service record factor must appear for 1 scheduled visit")
        XCTAssertEqual(sf?.points, 2, "1 scheduled visit × 2 = +2 pts")

        let rf = result.factors.first { $0.label == "Repair history" }
        XCTAssertNotNil(rf, "Repair history factor must appear for 2 repair visits")
        XCTAssertEqual(rf?.points, -4, "2 repairs × 2 = -4 pts")
    }

    // MARK: - MUST 2: milesDetail conversion

    func testMilesDetailIntegerKm() {
        XCTAssertEqual(
            UpgradeStoryTradeInScreen.milesDetail("5,262 km over 3.6 years"),
            "3,270 mi over 3.6 years"
        )
    }

    func testMilesDetailNoKmIsUnchanged() {
        XCTAssertEqual(
            UpgradeStoryTradeInScreen.milesDetail("no distance here"),
            "no distance here"
        )
    }

    func testMilesDetailDecimalKm() {
        XCTAssertEqual(
            UpgradeStoryTradeInScreen.milesDetail("11.9 km average"),
            "7.4 mi average"
        )
    }

    // MARK: - MUST 3: range matches indicativeRange(baseCredit:)

    func testRangeMatchesIndicativeRange() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: nil, now: Date()
        )
        let expected = score.indicativeRange(baseCredit: 44200)

        let st = UpgradeStoryState(offer: offer(credit: "$44,200"), acquire: nil)
        UpgradeStoryTradeInScreen.apply(range: score, to: st)

        XCTAssertEqual(st.tradeInRange?.low,  expected.low,
                       "range low must equal indicativeRange(baseCredit: 44200).low")
        XCTAssertEqual(st.tradeInRange?.high, expected.high,
                       "range high must equal indicativeRange(baseCredit: 44200).high")
    }

    func testRangeIsNilWhenNoCreditString() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: nil, now: Date()
        )
        let st = UpgradeStoryState(offer: offer(credit: nil), acquire: nil)
        UpgradeStoryTradeInScreen.apply(range: score, to: st)

        XCTAssertNil(st.tradeInRange, "No credit → tradeInRange must be nil")
    }

    // MARK: - MUST 4: apply(range:to:) sets and clears tradeInRange

    func testApplySetsRangeWhenCreditPresent() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: nil, now: Date()
        )
        let st = UpgradeStoryState(offer: offer(credit: "$44,200"), acquire: nil)
        XCTAssertNil(st.tradeInRange, "Should start nil")

        UpgradeStoryTradeInScreen.apply(range: score, to: st)
        XCTAssertNotNil(st.tradeInRange, "Should be set after apply with credit")
    }

    func testApplyClearsRangeWhenCreditNil() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: nil, now: Date()
        )
        let st = UpgradeStoryState(offer: offer(credit: nil), acquire: nil)
        st.tradeInRange = (low: 1_000, high: 2_000)  // pre-populate

        UpgradeStoryTradeInScreen.apply(range: score, to: st)
        XCTAssertNil(st.tradeInRange, "Must clear tradeInRange when credit is nil")
    }

    // MARK: - MUST 5: Marcus fixture — distance detail is real miles, score and range pinned

    /// Marcus's vehicle: 5262 mi odometer, 443 trips, health 100, 1 repair visit,
    /// purchase date ~42 months ago. After the fix (`odometerKm = miles × 1.609344`):
    /// - distance detail contains "5,262 mi" (not the previously-wrong "3,270")
    /// - score = 86 (unchanged — both before and after the fix clamp distance-for-age to +12)
    /// - range = $40,000–$45,500 at $44,200 base credit (unchanged)
    /// Trade-in's "Distance for age" detail shows the same miles as Home for any reading
    /// (review cycle 2 W-a: truncating the km conversion lost 1 mi for ~22% of values).
    func testDistanceDetailRoundTripsMilesForManyReadings() {
        for miles in [3, 8, 5262, 5263, 12_345, 40_845, 99_999] {
            let vehicle = VehicleInfo(
                vehicleId: "v", vin: nil, make: "Meridian", model: "Azimuth",
                year: 2023, color: nil, licensePlate: nil, vehicleType: nil, fuelType: nil,
                odometer: miles, mileage: nil, fuelLevel: nil, engineTemp: nil,
                batteryVoltage: nil, batterySoh: nil, batteryCapacityKwh: nil,
                lastSpeed: nil, lastLatitude: nil, lastLongitude: nil, lastSeenAt: nil,
                fleetId: nil, status: nil, connectionStatus: nil, name: nil,
                fleetName: nil, enrollmentStatus: nil,
                purchaseDate: "2023-06-01",
                purchasePrice: nil, totalTrips: 443
            )
            let score = UpgradeStoryTradeInScreen.score(
                vehicle: vehicle, completedService: [], healthScore: 100, now: Date()
            )
            guard let f = score.factors.first(where: { $0.label == "Distance for age" }) else {
                return XCTFail("Distance for age factor missing for \(miles) mi")
            }
            let detail = UpgradeStoryTradeInScreen.milesDetail(f.detail)
            let expected = miles.formatted(.number.grouping(.automatic).locale(Locale(identifier: "en_US"))) + " mi"
            XCTAssertTrue(detail.contains(expected), "\(miles) mi: expected '\(expected)' in '\(detail)'")
        }
    }

    func testMarcusFixtureDistanceMilesScoreAndRange() {
        let pd = Calendar.current.date(byAdding: .month, value: -42, to: Date())!
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd"
        let vehicle = VehicleInfo(
            vehicleId: "v-marcus", vin: nil, make: "Meridian", model: "Azimuth",
            year: 2023, color: nil, licensePlate: nil, vehicleType: nil, fuelType: nil,
            odometer: 5262, mileage: nil, fuelLevel: nil, engineTemp: nil,
            batteryVoltage: nil, batterySoh: nil, batteryCapacityKwh: nil,
            lastSpeed: nil, lastLatitude: nil, lastLongitude: nil, lastSeenAt: nil,
            fleetId: nil, status: nil, connectionStatus: nil, name: nil,
            fleetName: nil, enrollmentStatus: nil,
            purchaseDate: df.string(from: pd),
            purchasePrice: nil, totalTrips: 443
        )
        let records = [svc("REPAIR")]   // 1 unscheduled repair: -2 pts → score 86

        let score = UpgradeStoryTradeInScreen.score(
            vehicle: vehicle, completedService: records, healthScore: 100, now: Date()
        )

        // Distance detail must read "5,262 mi", not "3,270"
        let distFactor = score.factors.first { $0.label == "Distance for age" }
        XCTAssertNotNil(distFactor, "Distance for age factor must appear")
        let detail = UpgradeStoryTradeInScreen.milesDetail(distFactor!.detail)
        XCTAssertTrue(detail.contains("5,262 mi"),
                      "detail must contain '5,262 mi' (real miles); got: \(detail)")
        XCTAssertFalse(detail.contains("3,270"),
                       "detail must NOT contain '3,270' (old miles-as-km artefact)")

        // Score unchanged at 86
        XCTAssertEqual(score.score, 86, "score must be 86")

        // Range unchanged at $40,000–$45,500 (base credit $44,200)
        let range = score.indicativeRange(baseCredit: 44200)
        XCTAssertEqual(range.low, 40000, "range low must be $40,000")
        XCTAssertEqual(range.high, 45500, "range high must be $45,500")
    }

    // MARK: - MUST 6: disclaimer footnote comes from TradeInScore.disclaimer

    func testDisclaimerFootnoteMatchesTradeInScoreDisclaimer() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: nil, now: Date()
        )
        XCTAssertEqual(
            UpgradeStoryTradeInScreen.footnoteText(for: score),
            score.disclaimer,
            "footnoteText must return TradeInScore.disclaimer verbatim"
        )
        XCTAssertFalse(score.disclaimer.isEmpty, "disclaimer must be non-empty")
    }

    // MARK: - MUST 5: CTA title matches the kiosk

    func testCtaTitle() {
        XCTAssertEqual(UpgradeStoryTradeInScreen.ctaTitle, "Find / Configure Vehicle",
                       "ctaTitle must match the kiosk button for walk-harness tap-by-title")
    }

    // MARK: - MUST 1: ownerImageColour rule

    private func vehicle(model: String, colour: String?) -> VehicleInfo {
        VehicleInfo(
            vehicleId: "v", vin: nil, make: "Meridian", model: model,
            year: 2023, color: colour, licensePlate: nil, vehicleType: nil, fuelType: nil,
            odometer: nil, mileage: nil, fuelLevel: nil, engineTemp: nil,
            batteryVoltage: nil, batterySoh: nil, batteryCapacityKwh: nil,
            lastSpeed: nil, lastLatitude: nil, lastLongitude: nil, lastSeenAt: nil,
            fleetId: nil, status: nil, connectionStatus: nil, name: nil,
            fleetName: nil, enrollmentStatus: nil,
            purchaseDate: nil, purchasePrice: nil, totalTrips: nil
        )
    }

    func testOwnerImageColourTrailwindAttitudeBlackIsBlack() {
        let v = vehicle(model: "Trailwind", colour: "Attitude Black")
        XCTAssertEqual(UpgradeStoryTradeInScreen.ownerImageColour(v), .black,
                       "2023 Trailwind with Attitude Black must resolve to .black")
    }

    func testOwnerImageColourAzimuthIsNil() {
        let v = vehicle(model: "Azimuth", colour: "Attitude Black")
        XCTAssertNil(UpgradeStoryTradeInScreen.ownerImageColour(v),
                     "Azimuth is not in the kiosk catalog; must return nil")
    }

    func testOwnerImageColourNilVehicleIsNil() {
        XCTAssertNil(UpgradeStoryTradeInScreen.ownerImageColour(nil),
                     "nil vehicle must return nil")
    }

    // MARK: - MUST 2: condition block rating word and caption

    func testConditionBandRatingWordFair() {
        // health 85 → pts Int((85-70)/30 * 15) = Int(7.5) = 7; score 55+7=62 → .fair
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: 85, now: Date()
        )
        XCTAssertEqual(score.band, .fair, "health 85 should produce a fair-band score (62)")
        XCTAssertEqual(score.band.rawValue, "Fair",
                       "condition card shows band.rawValue in orange; must be 'Fair' for fair band")
    }

    func testConditionBandRatingWordGood() {
        // health 100 (pts 15) + 5 scheduled (pts 10) = score 80 → .good
        let services = Array(repeating: svc("SCHEDULED"), count: 5)
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: services, healthScore: 100, now: Date()
        )
        XCTAssertEqual(score.band, .good, "score 80 should be .good")
        XCTAssertEqual(score.band.rawValue, "Good")
    }

    // MARK: - MUST 3: factorRows labels, order and pinned row

    func testFactorRowsLabelsAndOrder() {
        // Fixture with all 5 factors present: health, distance, usage, service, repair.
        let v = VehicleInfo(
            vehicleId: "v-all", vin: nil, make: "Meridian", model: "Trailwind",
            year: 2023, color: "Attitude Black", licensePlate: nil, vehicleType: nil, fuelType: nil,
            odometer: 5262, mileage: nil, fuelLevel: nil, engineTemp: nil,
            batteryVoltage: nil, batterySoh: nil, batteryCapacityKwh: nil,
            lastSpeed: nil, lastLatitude: nil, lastLongitude: nil, lastSeenAt: nil,
            fleetId: nil, status: nil, connectionStatus: nil, name: nil,
            fleetName: nil, enrollmentStatus: nil,
            purchaseDate: "2022-06-01", purchasePrice: nil, totalTrips: 443
        )
        let records = [svc("SCHEDULED"), svc("REPAIR")]
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: v, completedService: records, healthScore: 100, now: Date()
        )
        let rows = UpgradeStoryTradeInScreen.factorRows(score)
        let labels = rows.map(\.label)
        XCTAssertEqual(labels,
                       ["Vehicle health", "Distance for age", "Usage Pattern",
                        "Service record", "Service record"],
                       "kiosk order: health, distance, usage, service (sched), service (repair)")
    }

    func testFactorRowsPinnedRepairRow() {
        // Marcus fixture (1 repair, no scheduled) → last factorRow pinned exactly.
        let pd = Calendar.current.date(byAdding: .month, value: -42, to: Date())!
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd"
        let v = VehicleInfo(
            vehicleId: "v-marcus", vin: nil, make: "Meridian", model: "Azimuth",
            year: 2023, color: nil, licensePlate: nil, vehicleType: nil, fuelType: nil,
            odometer: 5262, mileage: nil, fuelLevel: nil, engineTemp: nil,
            batteryVoltage: nil, batterySoh: nil, batteryCapacityKwh: nil,
            lastSpeed: nil, lastLatitude: nil, lastLongitude: nil, lastSeenAt: nil,
            fleetId: nil, status: nil, connectionStatus: nil, name: nil,
            fleetName: nil, enrollmentStatus: nil,
            purchaseDate: df.string(from: pd), purchasePrice: nil, totalTrips: 443
        )
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: v, completedService: [svc("REPAIR")], healthScore: 100, now: Date()
        )
        let rows = UpgradeStoryTradeInScreen.factorRows(score)
        let last = rows.last
        XCTAssertEqual(last?.label,  "Service record",    "repair row label must be 'Service record'")
        XCTAssertEqual(last?.figure, "1 unscheduled",     "repair row figure must be '1 unscheduled'")
        XCTAssertEqual(last?.rest,   " repair visit",     "repair row rest must be ' repair visit'")
    }

    // MARK: - MUST (W3-S): health row rest pinned to " / 100" (kiosk style, space before slash)

    /// M3 guard: changing rest back to "/ 100" (no leading space) fails this test.
    func testHealthRowRestHasLeadingSpace() {
        let score = UpgradeStoryTradeInScreen.score(
            vehicle: nil, completedService: [], healthScore: 100, now: Date()
        )
        let rows = UpgradeStoryTradeInScreen.factorRows(score)
        let healthRow = rows.first(where: { $0.label == "Vehicle health" })
        XCTAssertNotNil(healthRow, "Vehicle health row must be present when healthScore is set")
        XCTAssertEqual(healthRow?.rest, " / 100",
                       "Health row rest must be ' / 100' (space before slash, kiosk style)")
    }
}
