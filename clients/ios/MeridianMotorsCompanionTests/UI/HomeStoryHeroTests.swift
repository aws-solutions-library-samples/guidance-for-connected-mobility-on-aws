import XCTest
@testable import MeridianMotorsCompanion

/// Tests for `HomeStoryHero` (H1).
///
/// Only the testable, view-independent logic is verified here: the static
/// helper functions that build data from raw inputs. SwiftUI internals are
/// not tested.
final class HomeStoryHeroTests: XCTestCase {

    // MARK: - 1. Tile labels and values

    /// ICE fixture: 5 262 mi, fuel 62 %, engine 195 °F, 0 mph, 443 trips.
    /// Exactly one accent tile (the Fuel one).
    func testICETilesLabelsAndValues() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: 5262,
            fuelOrBatteryPercent: 62.0,
            isElectric: false,
            batterySoh: nil,
            engineTempF: 195,
            speedMph: 0,
            trips: 443
        )
        XCTAssertEqual(tiles.map(\.label), ["Odometer", "Fuel", "Engine", "Speed", "Trips"])
        // Units uppercase per kiosk style: "MI" and "MPH"
        XCTAssertEqual(tiles.map(\.value), ["5,262 MI", "62%", "195°F", "0 MPH", "443"])

        let accentTiles = tiles.filter(\.isAccent)
        XCTAssertEqual(accentTiles.count, 1, "Exactly one accent tile expected")
        XCTAssertEqual(accentTiles.first?.label, "Fuel")
    }

    /// EV fixture: same odometer/speed/trips, battery soc 62 %, soh 88 %.
    func testEVTilesLabelsAndValues() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: 5262,
            fuelOrBatteryPercent: 62.0,
            isElectric: true,
            batterySoh: 88.0,
            engineTempF: nil,
            speedMph: 0,
            trips: 443
        )
        XCTAssertEqual(tiles.map(\.label),
                       ["Odometer", "Battery", "Battery Health", "Speed", "Trips"])
        XCTAssertEqual(tiles.map(\.value), ["5,262 MI", "62%", "88%", "0 MPH", "443"])

        let accentTiles = tiles.filter(\.isAccent)
        XCTAssertEqual(accentTiles.count, 1, "Exactly one accent tile expected")
        XCTAssertEqual(accentTiles.first?.label, "Battery")
    }

    // MARK: - 2. All-nil inputs → every value "—"

    func testAllNilInputsProduceDashes() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: nil,
            fuelOrBatteryPercent: nil,
            isElectric: false,
            batterySoh: nil,
            engineTempF: nil,
            speedMph: nil,
            trips: nil
        )
        for tile in tiles {
            XCTAssertEqual(tile.value, "—",
                           "Tile '\(tile.label)' should show '—' for a nil input")
        }
    }

    func testAllNilEVInputsProduceDashes() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: nil,
            fuelOrBatteryPercent: nil,
            isElectric: true,
            batterySoh: nil,
            engineTempF: nil,
            speedMph: nil,
            trips: nil
        )
        for tile in tiles {
            XCTAssertEqual(tile.value, "—",
                           "EV tile '\(tile.label)' should show '—' for a nil input")
        }
    }

    // MARK: - 3. stillImage

    func testStillImageNonNilForMeridianAzimuth2023() {
        let image = HomeStoryHero.stillImage(make: "Meridian", model: "Azimuth", year: 2023)
        XCTAssertNotNil(image, "Expected bundled still image for Meridian Azimuth 2023")
    }

    func testStillImageNilForUnknownMake() {
        let image = HomeStoryHero.stillImage(make: "Acme", model: "Sport", year: 2023)
        XCTAssertNil(image, "Expected nil for a make with no bundled art")
    }

    // MARK: - 4. heroImage

    /// 2023 Trailwind "Attitude Black" → the kiosk black side asset (identical reference
    /// because StoryCarImages.uiImage caches via NSCache).
    func testHeroImageKioskArtForTrailwindBlack() {
        let result = HomeStoryHero.heroImage(
            make: "Meridian", model: "Trailwind", year: 2023, colour: "Attitude Black")
        let expected = StoryCarImages.uiImage(.black, .side)
        XCTAssertNotNil(result, "Expected non-nil hero image for black Trailwind")
        XCTAssertNotNil(expected, "StoryCarImages.uiImage should return a cached image")
        // The NSCache in StoryCarImages returns the same UIImage instance on a cache hit.
        XCTAssertTrue(result === expected,
                      "Trailwind + Attitude Black should return the cached kiosk side art")
    }

    /// 2023 Azimuth "Slate Blue Metallic" → its bundled still image (not kiosk art).
    func testHeroImageStillForNonTrailwind() {
        let result = HomeStoryHero.heroImage(
            make: "Meridian", model: "Azimuth", year: 2023, colour: "Slate Blue Metallic")
        XCTAssertNotNil(result, "Expected a still image for Meridian Azimuth")
        // Must NOT return the kiosk side art (which is for Trailwind only).
        let kioskBlack = StoryCarImages.uiImage(.black, .side)
        XCTAssertFalse(result === kioskBlack,
                       "Azimuth should not return kiosk black side art")
    }

    /// nil make / model / colour → ownerCarColour returns nil, stillImage returns nil.
    func testHeroImageNilInputsReturnsNil() {
        let result = HomeStoryHero.heroImage(
            make: nil, model: nil, year: nil, colour: nil)
        // stillImage(nil, nil, nil) has no bundled art → nil is acceptable.
        XCTAssertNil(result, "nil inputs should produce nil when no still art exists")
    }

    // MARK: - 5. applies

    func testAppliesTrueForOEMWithMeridian() {
        XCTAssertTrue(HomeStoryHero.applies(segment: .oem, make: "Meridian"))
    }

    func testAppliesFalseForFleetWithMeridian() {
        // W2 decision: fleet keeps the standard card; applies is false for fleet.
        XCTAssertFalse(HomeStoryHero.applies(segment: .fleet, make: "Meridian"))
    }

    func testAppliesFalseForRentalWithMeridian() {
        // W2 decision: rental keeps the standard card; applies is false for rental.
        XCTAssertFalse(HomeStoryHero.applies(segment: .rental, make: "Meridian"))
    }

    func testAppliesFalseForOEMWithUnknownMake() {
        XCTAssertFalse(HomeStoryHero.applies(segment: .oem, make: "Acme"))
    }

    // MARK: - 6. barFraction

    func testBarFractionNilReturnsZero() {
        XCTAssertEqual(HomeStoryHero.barFraction(nil), 0.0)
    }

    func testBarFractionZeroReturnsZero() {
        XCTAssertEqual(HomeStoryHero.barFraction(0), 0.0)
    }

    func testBarFractionFiftyReturnsHalf() {
        XCTAssertEqual(HomeStoryHero.barFraction(50), 0.5, accuracy: 0.001)
    }

    func testBarFractionHundredReturnsOne() {
        XCTAssertEqual(HomeStoryHero.barFraction(100), 1.0)
    }

    func testBarFractionOverHundredClampsToOne() {
        XCTAssertEqual(HomeStoryHero.barFraction(120), 1.0,
                       "120% must clamp to 1.0, not 1.2")
    }

    func testBarFractionNegativeClampsToZero() {
        XCTAssertEqual(HomeStoryHero.barFraction(-10), 0.0)
    }

    // MARK: - 7. gaugeFraction (0–100 mph scale)

    func testGaugeFractionNilReturnsZero() {
        XCTAssertEqual(HomeStoryHero.gaugeFraction(nil), 0.0)
    }

    func testGaugeFractionZeroMphReturnsZero() {
        XCTAssertEqual(HomeStoryHero.gaugeFraction(0), 0.0)
    }

    func testGaugeFractionFiftyMphReturnsHalf() {
        XCTAssertEqual(HomeStoryHero.gaugeFraction(50), 0.5, accuracy: 0.001)
    }

    func testGaugeFractionHundredMphReturnsOne() {
        XCTAssertEqual(HomeStoryHero.gaugeFraction(100), 1.0)
    }

    func testGaugeFractionOverHundredMphClampsToOne() {
        XCTAssertEqual(HomeStoryHero.gaugeFraction(120), 1.0,
                       "120 mph must clamp to 1.0 on the 0–100 mph scale")
    }

    // MARK: - 8. Formatting edge cases

    func testOdometerGroupingIsEnUS() {
        // Verifies the fixed locale is in effect regardless of device locale.
        let tiles = HomeStoryHero.tiles(
            odometerMiles: 5262,
            fuelOrBatteryPercent: nil,
            isElectric: false,
            batterySoh: nil,
            engineTempF: nil,
            speedMph: nil,
            trips: nil
        )
        XCTAssertEqual(tiles.first?.value, "5,262 MI")
    }

    func testFuelPercentUsesHomeFormatPercent() {
        // HomeFormat.percent rounds half-away-from-zero; 62.4 → 62%, 62.5 → 63%.
        let t1 = HomeStoryHero.tiles(odometerMiles: nil, fuelOrBatteryPercent: 62.4,
                                     isElectric: false, batterySoh: nil,
                                     engineTempF: nil, speedMph: nil, trips: nil)
        XCTAssertEqual(t1[1].value, HomeFormat.percent(62.4))

        let t2 = HomeStoryHero.tiles(odometerMiles: nil, fuelOrBatteryPercent: 62.5,
                                     isElectric: false, batterySoh: nil,
                                     engineTempF: nil, speedMph: nil, trips: nil)
        XCTAssertEqual(t2[1].value, HomeFormat.percent(62.5))
    }

    // MARK: - 9. No subtitle stored property (MUST 2 / M2 guard)

    /// The subtitle input (plate · colour) was removed in H1 kiosk parity.
    /// If it were re-added, Mirror would see a "subtitle" child and this test fails.
    func testNoSubtitleProperty() {
        let image = UIImage()
        let hero = HomeStoryHero(image: image, displayTitle: "2023 Meridian Trailwind",
                                 tiles: [])
        let mirror = Mirror(reflecting: hero)
        let subtitleChild = mirror.children.first(where: { $0.label == "subtitle" })
        XCTAssertNil(subtitleChild,
                     "HomeStoryHero must not expose a 'subtitle' stored property (M2 guard)")
    }

    // MARK: - 10. gaugeFraction populated in tiles()

    func testSpeedTileHasGaugeFraction() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: nil, fuelOrBatteryPercent: nil,
            isElectric: false, batterySoh: nil, engineTempF: nil,
            speedMph: 50, trips: nil)
        let speedTile = tiles.first(where: { $0.label == "Speed" })
        XCTAssertNotNil(speedTile?.gaugeFraction)
        XCTAssertEqual(speedTile?.gaugeFraction ?? 0, 0.5, accuracy: 0.001)
    }

    func testEVConditionTileHasBarFraction() {
        let tiles = HomeStoryHero.tiles(
            odometerMiles: nil, fuelOrBatteryPercent: nil,
            isElectric: true, batterySoh: 80, engineTempF: nil,
            speedMph: nil, trips: nil)
        let condTile = tiles.first(where: { $0.label == "Battery Health" })
        XCTAssertNotNil(condTile?.barFraction)
        XCTAssertEqual(condTile?.barFraction ?? 0, 0.8, accuracy: 0.001)
    }

    func testICEConditionTileHasNoBarFraction() {
        // Engine °F is not a percentage — no bar fraction for ICE.
        let tiles = HomeStoryHero.tiles(
            odometerMiles: nil, fuelOrBatteryPercent: nil,
            isElectric: false, batterySoh: nil, engineTempF: 195,
            speedMph: nil, trips: nil)
        let condTile = tiles.first(where: { $0.label == "Engine" })
        XCTAssertNil(condTile?.barFraction,
                     "Engine °F tile should have no bar fraction")
    }

    // MARK: - K1b: greeting lines, OEM city suppression, segment-agnostic applies

    // 1. MUST 1 — greetingLines: two-line, correct time-of-day
    func testGreetingLinesMorning() {
        let (time, name) = HomeFormat.greetingLines(hour: 8, firstName: "Marcus", lastName: "Reyes")
        XCTAssertEqual(time, "Good morning,")
        XCTAssertEqual(name, "Marcus Reyes")
    }

    func testGreetingLinesAfternoon() {
        let (time, _) = HomeFormat.greetingLines(hour: 14, firstName: "Marcus", lastName: nil)
        XCTAssertEqual(time, "Good afternoon,")
    }

    func testGreetingLinesEvening() {
        let (time, name) = HomeFormat.greetingLines(hour: 20, firstName: "Marcus", lastName: "Reyes")
        XCTAssertEqual(time, "Good evening,")
        XCTAssertEqual(name, "Marcus Reyes")
    }

    func testGreetingLinesNight() {
        let (time, _) = HomeFormat.greetingLines(hour: 2, firstName: "Marcus", lastName: nil)
        XCTAssertEqual(time, "Hello,")
    }

    func testGreetingLinesMissingLastName() {
        let (time, name) = HomeFormat.greetingLines(hour: 10, firstName: "Marcus", lastName: nil)
        XCTAssertEqual(time, "Good morning,")
        XCTAssertEqual(name, "Marcus")   // first name alone when no last name
    }

    func testGreetingLinesMissingBothNames() {
        let (_, name) = HomeFormat.greetingLines(hour: 10, firstName: nil, lastName: nil)
        XCTAssertEqual(name, "Driver")
    }

    func testGreetingLinesMissingFirstNameOnly() {
        // nil firstName → "Driver" regardless of lastName
        let (_, name) = HomeFormat.greetingLines(hour: 10, firstName: nil, lastName: "Reyes")
        XCTAssertEqual(name, "Driver")
    }

    func testGreetingTimeLinesHaveTrailingComma() {
        // All four time-of-day strings end with a comma (kiosk layout: comma on the first line).
        for hour in [0, 6, 13, 19] {
            let (time, _) = HomeFormat.greetingLines(hour: hour, firstName: "X", lastName: nil)
            XCTAssertTrue(time.hasSuffix(","),
                          "Hour \(hour) greeting '\(time)' must end with ','")
        }
    }

    // 2. MUST 2 — identitySubtext suppressed for OEM
    func testIdentitySubtextEmptyForOEM() {
        // OEM segment: no line under the greeting regardless of homeBase data.
        let result = HomeFormat.identitySubtext(
            segment: .oem, homeBase: "Portland", licenseClass: nil, yearsExperience: nil,
            isOwner: true)
        XCTAssertEqual(result, "",
                       "OEM segment must produce empty identitySubtext (kiosk has none)")
    }

    func testIdentitySubtextNonEmptyForFleet() {
        // Fleet keeps the city+class line.
        let result = HomeFormat.identitySubtext(
            segment: .fleet, homeBase: "Chicago", licenseClass: "Class B", yearsExperience: 7,
            isOwner: false)
        XCTAssertFalse(result.isEmpty,
                       "Fleet identitySubtext should not be empty when homeBase is set")
        XCTAssertTrue(result.contains("Chicago"),
                      "Fleet identitySubtext should include homeBase")
    }

    func testIdentitySubtextNonEmptyForRental() {
        let result = HomeFormat.identitySubtext(
            segment: .rental, homeBase: "Austin", licenseClass: nil, yearsExperience: nil,
            isOwner: false)
        XCTAssertTrue(result.contains("Austin"),
                      "Rental identitySubtext should include homeBase city")
    }

    // 3. MUST 3 — applies: OEM + Meridian only (W2); false for unknown make
    func testAppliesOnlyForOEMWithMeridian() {
        // W2 decision: only OEM segment gets the kiosk hero; fleet and rental keep their card.
        XCTAssertTrue(HomeStoryHero.applies(segment: .oem, make: "Meridian"),
                      "applies must be true for OEM + Meridian")
        XCTAssertFalse(HomeStoryHero.applies(segment: .fleet, make: "Meridian"),
                       "applies must be false for fleet + Meridian (keeps standard card)")
        XCTAssertFalse(HomeStoryHero.applies(segment: .rental, make: "Meridian"),
                       "applies must be false for rental + Meridian (keeps standard card)")
    }

    func testAppliesFalseForUnknownMakeAllSegments() {
        for segment in [LayoutSegment.oem, .fleet, .rental] {
            XCTAssertFalse(HomeStoryHero.applies(segment: segment, make: "Chevrolet"),
                           "applies must be false for Chevrolet (no bundled art)")
        }
    }

    func testAppliesFalseForNilMake() {
        XCTAssertFalse(HomeStoryHero.applies(segment: .oem, make: nil))
    }

    // MARK: - kioskColour (Vehicle tab; user 2026-12-08: kiosk image everywhere)

    /// Marcus's staging car after the move: OEM + Meridian + Trailwind "Attitude Black".
    func testKioskColourBlackForOEMMeridianBlackTrailwind() {
        XCTAssertEqual(HomeStoryHero.kioskColour(segment: .oem, make: "Meridian",
                                                 model: "Trailwind", colour: "Attitude Black"),
                       .black)
    }

    /// Fleet and rental keep their own art on the Vehicle tab, as on Home (W2).
    func testKioskColourNilForFleetAndRental() {
        for segment in [LayoutSegment.fleet, .rental] {
            XCTAssertNil(HomeStoryHero.kioskColour(segment: segment, make: "Meridian",
                                                   model: "Trailwind", colour: "Attitude Black"),
                         "\(segment) must keep its own vehicle art")
        }
    }

    /// No kiosk art exists for another model: never draw a Trailwind for it.
    func testKioskColourNilForAzimuth() {
        XCTAssertNil(HomeStoryHero.kioskColour(segment: .oem, make: "Meridian",
                                               model: "Azimuth", colour: "Slate Blue Metallic"))
    }

    func testKioskColourNilForOtherMake() {
        XCTAssertNil(HomeStoryHero.kioskColour(segment: .oem, make: "Acme",
                                               model: "Trailwind", colour: "Black"))
    }

    /// Home and the Vehicle tab draw the same image for the same car.
    func testKioskColourMatchesHomeHeroImage() {
        let c = HomeStoryHero.kioskColour(segment: .oem, make: "Meridian",
                                          model: "Trailwind", colour: "Attitude Black")
        let home = HomeStoryHero.heroImage(make: "Meridian", model: "Trailwind",
                                           year: 2023, colour: "Attitude Black")
        XCTAssertNotNil(c)
        XCTAssertTrue(home === StoryCarImages.uiImage(c!, .side))
    }

    /// The Vehicle tab tries the kiosk still BEFORE the bundled sweep and the other
    /// art, so an OEM Meridian owner's black Trailwind never shows the older 360 sweep.
    /// Source scan (the view's branch order can't be reached from a unit test).
    func testVehicleTabDrawsKioskArtBeforeTheSweep() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()   // UI
            .deletingLastPathComponent()   // MeridianMotorsCompanionTests
            .deletingLastPathComponent()   // clients/ios
            .appendingPathComponent("MeridianMotorsCompanion/Views/VehicleTabView.swift")
        let source = try String(contentsOf: url, encoding: .utf8)
        let start = try XCTUnwrap(source.range(of: "private func vehicleHero("))
        let body = source[start.upperBound...]
        let kiosk = try XCTUnwrap(body.range(of: "HomeStoryHero.kioskColour("))
        for later in ["VehicleSweepView.bundledSweep(", "bundledHeroImage(for:", "Vehicle360View("] {
            let r = try XCTUnwrap(body.range(of: later), later)
            XCTAssertLessThan(kiosk.lowerBound, r.lowerBound,
                              "kiosk art must be tried before \(later)")
        }
        // The gate must use the session's segment: a hard-coded `.oem` would give
        // fleet/rental Trailwinds the kiosk art (decisions 04:15Z).
        let compact = String(body).replacingOccurrences(of: #"\s+"#, with: " ",
                                                        options: .regularExpression)
        XCTAssertTrue(compact.contains("HomeStoryHero.kioskColour(segment: session.layoutSegment,"),
                      "vehicleHero must pass session.layoutSegment to kioskColour")
    }

    /// The sign-in card names the persona's car; it must match the staging car.
    func testSignInPersonaSubtitleNamesTrailwind() {
        let subtitle = VSAConfig.demoPersonas.first { $0.id == "oem" }?.subtitle ?? ""
        XCTAssertTrue(subtitle.hasSuffix("Meridian Trailwind"), subtitle)
        XCTAssertFalse(subtitle.contains("Azimuth"), subtitle)
    }
}
