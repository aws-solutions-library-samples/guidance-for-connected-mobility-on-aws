import XCTest
@testable import MeridianMotorsCompanion

/// The Home tab's Vehicle Health card shows a number only from a successful
/// vehicle-context read for the signed-in user's own vehicle. Never a default.
///
/// CMS issue `2026-10-05-ios-home-health-score-on-failed-read` (backlog row
/// `iOS Home score on failed read`, from the CVX vehicle-context review W1,
/// 2026-10-01). The card rendered `healthScore ?? 100` whenever any context was
/// set, and `loadCurrentDriver` sets a placeholder with no score. Before
/// 2026-09-27 (`80dd36a8`) a driver refresh put that placeholder over a real
/// read with the dashboard up, so 100 reached the screen; since then only the
/// dashboard gate (`hasLoadedInitialDashboard`, success-only) kept it off.
///
/// The tests call `AppSession.refreshHome`, the sequence `HomeTabView.refreshAll`
/// runs, against a stubbed `URLSession`. Mutations run against this file are in the issue's `summary.md`.
@MainActor
final class HomeHealthCardGatingTests: XCTestCase {

    private let vehicleId = "VEH-HOME-0001"
    private let otherVehicleId = "VEH-HOME-0002"

    override func setUp() {
        super.setUp()
        AlertsTabStub.reset()
    }

    override func tearDown() {
        AlertsTabStub.reset()
        super.tearDown()
    }

    // MARK: - The read fails

    /// First load after sign-in: `/drivers/me` names the vehicle, its context read
    /// answers 503 (the CVX route's answer for a failed fault lookup).
    func test_firstContextReadFails_showsNoScore() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(503, Self.contextFailedBody(vehicleId)))

        await refreshAllLikeHome(session)

        XCTAssertNotNil(session.vehicleContextError, "precondition: the read failed")
        XCTAssertNotNil(session.vehicleContext, "precondition: the /drivers/me placeholder is in place")
        XCTAssertNil(session.homeHealthScore)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .unavailable,
                       "a placeholder with no score must not read as a score")
        XCTAssertFalse(session.hasLoadedInitialDashboard, "the dashboard gate is still shut too")
    }

    /// A read that succeeded earlier, then a failed refresh: the earlier real score.
    func test_readSucceedsThenFails_keepsTheEarlierRealScore() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId, score: 58)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .score(58))

        AlertsTabStub.routes["/vehicles/\(vehicleId)/context"] = .json(503, Self.contextFailedBody(vehicleId))
        await refreshAllLikeHome(session, force: true)

        XCTAssertNotNil(session.vehicleContextError, "precondition: the refresh failed")
        XCTAssertEqual(HomeTabView.healthCard(session: session), .score(58))
    }

    // MARK: - The read succeeds

    /// Control: the server's score is shown, a real 100 included.
    func test_contextReadSucceeds_showsTheServerScore() async {
        for score in [58, 100] {
            AlertsTabStub.reset()
            let session = signedInSession()
            AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId, score: score)))
            await refreshAllLikeHome(session)
            XCTAssertTrue(session.hasLoadedInitialDashboard)
            XCTAssertEqual(session.homeHealthScore, score)
            XCTAssertEqual(HomeTabView.healthCard(session: session), .score(score))
        }
    }

    /// A 200 with no `healthScore` (a pre-2026-05-19 route) is no score, not 100.
    /// This is the one case where the dashboard is on screen with no score.
    func test_successfulReadWithoutAScore_isUnavailable() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId, score: nil)))
        await refreshAllLikeHome(session)
        XCTAssertTrue(session.hasLoadedInitialDashboard, "precondition: the dashboard is shown")
        XCTAssertNil(session.homeHealthScore)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .unavailable)
    }

    // MARK: - Whose vehicle

    /// Vehicle A's read says nothing about vehicle B. Sets `currentVehicle`
    /// directly to stand for the real path: `/drivers/me` reassigns the user to B
    /// while A's context read is still in flight, and A's read lands afterwards.
    func test_anotherVehiclesRead_isNotThisVehiclesScore() async throws {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId, score: 58)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeHealthScore, 58)

        session.currentVehicle = try JSONDecoder().decode(
            VehicleInfo.self, from: Data(#"{"vehicleId":"\#(otherVehicleId)"}"#.utf8))
        XCTAssertNil(session.homeHealthScore)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .unavailable)
    }

    /// Reassigned through `/drivers/me`, and B's read fails.
    func test_reassignedVehicle_whoseReadFails_showsNoScore() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId, score: 58)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeHealthScore, 58)

        AlertsTabStub.routes = homeRoutes(vehicle: otherVehicleId,
                                          context: .json(503, Self.contextFailedBody(otherVehicleId)))
        await refreshAllLikeHome(session, force: true)
        XCTAssertNil(session.homeHealthScore)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .unavailable)
    }

    func test_noVehicle_showsNoScore() async {
        let session = signedInSession()
        AlertsTabStub.routes = ["/drivers/me": .json(200, Self.json([
            "email": "home.driver@example.com", "generatedAt": "2026-10-05T12:00:00Z",
            "driver": NSNull(), "vehicle": NSNull(),
        ]))]
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.vehicleResolution, .noVehicle)
        XCTAssertNil(session.homeHealthScore)
        XCTAssertEqual(HomeTabView.healthCard(session: session), .unavailable)
    }

    // MARK: - What the card says

    func test_unavailableCopy_makesNoHealthClaim() {
        let copy = HomeTabView.healthUnavailableTitle + " " + HomeTabView.healthUnavailableDetail
        XCTAssertNil(copy.rangeOfCharacter(from: .decimalDigits), "no number in \(copy)")
        for claim in ["excellent", "good", "healthy", "all clear", "no issues"] {
            XCTAssertFalse(copy.localizedCaseInsensitiveContains(claim), "\(claim) in \(copy)")
        }
        XCTAssertTrue(HomeTabView.healthUnavailableTitle.localizedCaseInsensitiveContains("unavailable"))
    }

    /// The card's only route to a number is `healthCard(session:)`. A view-level
    /// fallback (`healthScore ?? 100`, or reading the context's score directly)
    /// would bypass every test above, so pin it in the source. The trade-in
    /// screen says its health factor is "the same ... score shown on your home
    /// screen", so it must read `homeHealthScore` too.
    func test_scoreSurfaces_readTheScoreOnlyThroughTheGate() throws {
        let views = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()   // UI
            .deletingLastPathComponent()   // MeridianMotorsCompanionTests
            .deletingLastPathComponent()   // clients/ios
            .appendingPathComponent("MeridianMotorsCompanion/Views")
        let home = try String(contentsOf: views.appendingPathComponent("HomeTabView.swift"), encoding: .utf8)
        let upgrade = try String(contentsOf: views.appendingPathComponent("Acquire/UpgradeFlow.swift"),
                                 encoding: .utf8)
        XCTAssertTrue(home.contains("switch Self.healthCard(session: session)"),
                      "vehicleHealthCard must switch on healthCard(session:)")
        XCTAssertTrue(upgrade.contains("healthScore: session.homeHealthScore"),
                      "the trade-in health factor must use homeHealthScore")
        for (name, source) in [("HomeTabView.swift", home), ("UpgradeFlow.swift", upgrade)] {
            for pattern in [#"healthScore\s*\?\?"#, #"vehicleContext\?\.healthScore\b"#] {
                let regex = try NSRegularExpression(pattern: pattern)
                let hits = regex.numberOfMatches(in: source, range: NSRange(source.startIndex..., in: source))
                XCTAssertEqual(hits, 0, "\(pattern) in \(name)")
            }
        }
    }

    // MARK: - Helpers

    /// What `HomeTabView.refreshAll` runs.
    private func refreshAllLikeHome(_ session: AppSession, force: Bool = false) async {
        await session.refreshHome(client: Self.stubClient(), force: force)
    }

    private func homeRoutes(vehicle: String? = nil,
                            context: AlertsTabStub.Route) -> [String: AlertsTabStub.Route] {
        let vehicleId = vehicle ?? self.vehicleId
        return [
            "/drivers/me": .json(200, Self.json([
                "email": "home.driver@example.com",
                "generatedAt": "2026-10-05T12:00:00Z",
                "driver": ["driverId": "DRV-HOME-1", "firstName": "Test"],
                "vehicle": ["vehicleId": vehicleId, "vin": "VINHOME0000000001"],
            ])),
            "/vehicles/\(vehicleId)/context": context,
            "/vehicles/\(vehicleId)/live-state": .json(200, Self.json([
                "vehicleId": vehicleId, "connectionStatus": "connected",
            ])),
            "/vehicles/\(vehicleId)/service-history": .json(200, Self.json([
                "vehicleId": vehicleId, "scheduled": [], "completed": [],
                "generatedAt": "2026-10-05T12:00:00Z",
            ])),
            "/vehicles/\(vehicleId)/trips": .json(200, Self.json([
                "vehicleId": vehicleId, "trips": [], "generatedAt": "2026-10-05T12:00:00Z",
            ])),
        ]
    }

    private func signedInSession() -> AppSession {
        let session = AppSession()
        session.authState = .signedIn(idToken: "t", email: "home.driver@example.com")
        return session
    }

    private static func stubClient() -> VSAClient {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [AlertsTabStub.self]
        return VSAClient(idTokenProvider: { "t" }, session: URLSession(configuration: config))
    }

    /// The CVX route's 503 body for a failed fault lookup (`api-vehicle-context/handler.py`).
    private static func contextFailedBody(_ vehicleId: String) -> Data {
        json(["error": "vehicle faults could not be loaded", "dtcLookup": "failed", "vehicleId": vehicleId])
    }

    private static func contextBody(_ vehicleId: String, score: Int?) -> Data {
        var body: [String: Any] = [
            "vehicleId": vehicleId,
            "vehicle": ["vehicleId": vehicleId],
            "activeDtcs": [],
            "generatedAt": "2026-10-05T12:00:00Z",
        ]
        if let score {
            body["healthScore"] = score
            body["healthScoreBreakdown"] = ["score": score, "deductions": [],
                                            "computedAt": "2026-10-05T12:00:00Z"]
        }
        return json(body)
    }

    private static func json(_ object: [String: Any]) -> Data {
        try! JSONSerialization.data(withJSONObject: object)
    }
}
