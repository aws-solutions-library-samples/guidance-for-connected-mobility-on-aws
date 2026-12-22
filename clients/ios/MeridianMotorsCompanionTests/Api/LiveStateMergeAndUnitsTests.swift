import XCTest
@testable import MeridianMotorsCompanion

/// CMS issue 2026-10-19-ios-websocket-wipes-live-state.
///
/// Each WebSocket telemetry message used to REPLACE `liveState` with values read
/// from keys no producer sends (`signals.VehicleSpeed`, `signals.Latitude`), so
/// every field went nil and the Vehicle tab fell back to the vehicle record's
/// stale home location. The fixtures below are shaped like what Flink's
/// FWTelemetryProcessor actually writes to the per-fleet topic.
final class LiveStateMergeAndUnitsTests: XCTestCase {

    /// A FleetWise record as it reaches the app: VSS-keyed `signals` (one of them a
    /// string DTC payload) plus top-level CMS fields.
    private let fweMessage = """
    {"vehicleId":"MRDN0000000000015","vin":"MRDN0000000000015","timestamp":1792431500000,
     "source":"fleetwise","messageType":"TELEMETRY","fleetId":"demo-city-public",
     "signals":{"Vehicle.Speed":72.4,"Vehicle.CurrentLocation.Latitude":33.7489,
                "Vehicle.CurrentLocation.Longitude":-84.3875,
                "Vehicle.ECU1.DTC_INFO":"{\\"DetectedDTCs\\":[]}"},
     "speed":72.4,"lat":33.7489,"lng":-84.3875,"fuelLevel":43.0,"engineTemp":191.9,
     "ignitionOn":true}
    """

    /// A record from a campaign that carries no location or speed.
    private let partialMessage = """
    {"vehicleId":"MRDN0000000000015","timestamp":1792431510000,"source":"fleetwise",
     "signals":{"Vehicle.ECU1.DTC_INFO":"{}"},"fuelLevel":42.0}
    """

    private func decode(_ json: String) throws -> VehicleTelemetryMessage {
        try JSONDecoder().decode(VehicleTelemetryMessage.self, from: Data(json.utf8))
    }

    private let portland = VehicleLiveState(
        vehicleId: "MRDN0000000000015", connectionStatus: "connected", connectionStatusSource: nil,
        lastConnectedAt: nil, lastSeenAgoSeconds: nil, fuelLevel: 69, batteryLevel: 80,
        speed: 10, engineTemp: 190, odometer: 1000, batteryVoltage: 12.6,
        latitude: 45.50415, longitude: -122.66191, heading: 90)

    func testFleetWiseMessageSetsLocationAndSignals() throws {
        let s = VehicleLiveState.applying(try decode(fweMessage), over: portland)
        XCTAssertEqual(s.latitude, 33.7489)
        XCTAssertEqual(s.longitude, -84.3875)
        XCTAssertEqual(s.speed, 72.4)
        XCTAssertEqual(s.fuelLevel, 43.0)
        XCTAssertEqual(s.engineTemp, 191.9)
        XCTAssertEqual(s.connectionStatus, "connected")
    }

    func testPartialMessageKeepsPreviousValues() throws {
        let atlanta = VehicleLiveState.applying(try decode(fweMessage), over: portland)
        let s = VehicleLiveState.applying(try decode(partialMessage), over: atlanta)
        XCTAssertEqual(s.latitude, 33.7489, "a message without a fix must not blank the location")
        XCTAssertEqual(s.longitude, -84.3875)
        XCTAssertEqual(s.speed, 72.4)
        XCTAssertEqual(s.engineTemp, 191.9)
        XCTAssertEqual(s.fuelLevel, 42.0, "a field the message does carry still updates")
        XCTAssertEqual(s.batteryLevel, 80)
    }

    func testHalfAFixKeepsThePreviousPair() throws {
        let json = #"{"vehicleId":"MRDN0000000000015","timestamp":1,"lat":10.0}"#
        let s = VehicleLiveState.applying(try decode(json), over: portland)
        XCTAssertEqual(s.latitude, 45.50415)
        XCTAssertEqual(s.longitude, -122.66191)
        // Every field this message lacks keeps its previous value.
        XCTAssertEqual(s.fuelLevel, 69)
        XCTAssertEqual(s.speed, 10)
        XCTAssertEqual(s.engineTemp, 190)
        XCTAssertEqual(s.odometer, 1000)
        XCTAssertEqual(s.batteryVoltage, 12.6)
        XCTAssertEqual(s.batteryLevel, 80)
        XCTAssertEqual(s.heading, 90)
    }

    func testFirstMessageWithNoPreviousState() throws {
        let s = VehicleLiveState.applying(try decode(partialMessage), over: nil)
        XCTAssertNil(s.latitude)
        XCTAssertEqual(s.vehicleId, "MRDN0000000000015")
        XCTAssertEqual(s.fuelLevel, 42.0)
    }

    func testSpeedAndDistanceConversion() {
        XCTAssertEqual(SpeedUnits.mph(fromKmh: 100), 62.137, accuracy: 0.001)
        XCTAssertEqual(SpeedUnits.miles(fromKm: 4.29), 2.6657, accuracy: 0.0001)
        XCTAssertEqual(SpeedUnits.mph(fromKmh: 0), 0)
    }

    func testTripDurationFallsBackToDurationMs() throws {
        // Shaped like vsa-staging-api-vehicle-trips for a Flink trip: duration null.
        let json = """
        {"tripId":"MRDN0000000000015-1792437114640-de226","distance":4.29,"averageSpeed":46.8,
         "durationMs":270502,"duration":null}
        """
        let trip = try JSONDecoder().decode(TripSummary.self, from: Data(json.utf8))
        XCTAssertEqual(trip.durationMinutes ?? 0, 4.508, accuracy: 0.001)

        let older = #"{"tripId":"t","duration":31.0,"durationMs":999999}"#
        XCTAssertEqual(try JSONDecoder().decode(TripSummary.self, from: Data(older.utf8)).durationMinutes, 31.0)
    }

    // MARK: - Source pins for the display sites (view code these tests can't render)

    private func viewSource(_ name: String) throws -> String {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()   // -> Api
            .deletingLastPathComponent()   // -> MeridianMotorsCompanionTests
            .deletingLastPathComponent()   // -> clients/ios
            .appendingPathComponent("MeridianMotorsCompanion/Views/\(name)")
        return try String(contentsOf: url, encoding: .utf8)
    }

    /// Every CMS speed shown as "mph" goes through SpeedUnits.mph; the raw km/h
    /// value must not be formatted directly.
    func testDisplaySitesConvertKmhAndKm() throws {
        let vehicleTab = try viewSource("VehicleTabView.swift")
        XCTAssertTrue(vehicleTab.contains(".lastSpeed.map(SpeedUnits.mph(fromKmh:))"))
        XCTAssertTrue(vehicleTab.contains(".map(SpeedUnits.mph(fromKmh:)) ?? frame.speedMph"))
        XCTAssertFalse(vehicleTab.contains("lastSpeed ?? frame.speedMph"))

        let home = try viewSource("HomeTabView.swift")
        XCTAssertTrue(home.contains("(live?.speed ?? v.lastSpeed).map(SpeedUnits.mph(fromKmh:))"))

        let trip = try viewSource("VehicleTelemetrySections.swift")
        XCTAssertTrue(trip.contains("SpeedUnits.miles(fromKm: trip.distance"))
        XCTAssertTrue(trip.contains("SpeedUnits.mph(fromKmh: avg)"))
        XCTAssertTrue(trip.contains("trip.durationMinutes"))
    }
}
