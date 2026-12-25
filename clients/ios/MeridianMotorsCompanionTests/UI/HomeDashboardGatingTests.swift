import XCTest
@testable import MeridianMotorsCompanion

/// Home says what didn't load, with a retry, instead of a skeleton that only a
/// later success could end. It still shows the dashboard only once every part
/// it reads has loaded, and it no longer waits on trips, which no Home card shows.
///
/// CMS issue `2026-10-05-ios-home-stuck-on-failed-read` (backlog row
/// `iOS Home stuck on failed read`). The tests call `AppSession.refreshHome`, the
/// sequence `HomeTabView.refreshAll` runs, against a stubbed `URLSession`. Mutations
/// are in the issue's `summary.md`.
@MainActor
final class HomeDashboardGatingTests: XCTestCase {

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

    // MARK: - A load fails

    func test_contextReadFails_saysWhatDidntLoad() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(503, Self.contextFailedBody(vehicleId)))
        await refreshAllLikeHome(session)

        XCTAssertFalse(session.hasLoadedInitialDashboard)
        XCTAssertEqual(session.homeDashboardState, .failed(["health and alerts"]))
        XCTAssertEqual(HomeTabView.homeBody(session: session), .failed(["health and alerts"]))
    }

    func test_driverLookupFails_saysYourAccountDidntLoad_andAsksNothingElse() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/drivers/me"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)

        XCTAssertEqual(session.vehicleResolution, .failed)
        XCTAssertEqual(session.homeDashboardState, .failed(["your account"]))
        XCTAssertFalse(AlertsTabStub.requestedURLs.contains { $0.path.contains("/vehicles/") },
                       "requests: \(AlertsTabStub.paths)")
    }

    func test_severalLoadsFail_namesEach_inOrder() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/live-state"] = .json(500, Data("{}".utf8))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/service-history"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)

        XCTAssertEqual(session.homeDashboardState, .failed(["connection status", "service schedule"]))
    }

    /// Each part the dashboard reads holds it back on its own.
    func test_liveStateFailsAlone_saysConnectionStatus() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/live-state"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)
        XCTAssertFalse(session.hasLoadedInitialDashboard)
        XCTAssertEqual(session.homeDashboardState, .failed(["connection status"]))
    }

    func test_serviceHistoryFailsAlone_saysServiceSchedule() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/service-history"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)
        XCTAssertFalse(session.hasLoadedInitialDashboard)
        XCTAssertEqual(session.homeDashboardState, .failed(["service schedule"]))
    }

    /// A part that loaded once and then failed isn't named; only the part that
    /// never loaded is.
    func test_partThatLoadedOnceThenFailed_isNotNamed() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/live-state"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeDashboardState, .failed(["connection status"]))

        AlertsTabStub.routes["/vehicles/\(vehicleId)/context"] = .json(503, Self.contextFailedBody(vehicleId))
        await refreshAllLikeHome(session, force: true)
        XCTAssertNotNil(session.vehicleContextError, "precondition: the context refresh failed")
        XCTAssertEqual(session.homeDashboardState, .failed(["connection status"]))
    }

    /// While another load is still in flight, a failure is not yet the answer.
    func test_failure_whileAnotherLoadIsInFlight_isStillLoading() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(503, Self.contextFailedBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/live-state"] = .hang
        let client = Self.stubClient()
        await session.loadCurrentDriver(client: client)
        await session.loadVehicleContext(client: client, force: true)
        XCTAssertNotNil(session.vehicleContextError, "precondition: the context read failed")

        let live = Task { await session.loadLiveState(client: client, force: true) }
        let inFlight = await waitUntil { session.liveStateLoading }
        XCTAssertTrue(inFlight)
        XCTAssertEqual(session.homeDashboardState, .loading)
        XCTAssertEqual(HomeTabView.homeBody(session: session), .skeleton)
        live.cancel()
        _ = await live.value
    }

    /// Nothing has answered yet: loading, not failed.
    func test_beforeAnyLoad_isLoading() {
        let session = signedInSession()
        XCTAssertEqual(session.homeDashboardState, .loading)
        XCTAssertEqual(HomeTabView.homeBody(session: session), .skeleton)
    }

    // MARK: - Retry and stale data

    func test_failureThenRetrySucceeds_isReady() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(503, Self.contextFailedBody(vehicleId)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeDashboardState, .failed(["health and alerts"]))

        AlertsTabStub.routes["/vehicles/\(vehicleId)/context"] = .json(200, Self.contextBody(vehicleId))
        await refreshAllLikeHome(session, force: true)
        XCTAssertEqual(session.homeDashboardState, .ready)
        XCTAssertEqual(HomeTabView.homeBody(session: session), .dashboard)
    }

    /// A refresh that fails after a success keeps the dashboard and its data.
    func test_failedRefreshAfterASuccess_staysReady() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeDashboardState, .ready)

        AlertsTabStub.routes["/vehicles/\(vehicleId)/context"] = .json(503, Self.contextFailedBody(vehicleId))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/live-state"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session, force: true)
        XCTAssertNotNil(session.vehicleContextError, "precondition: the refresh failed")
        XCTAssertEqual(session.homeDashboardState, .ready)
    }

    /// While a Home refresh runs (Try again, pull to refresh, the tab's `.task`),
    /// the earlier failure is not the answer: no notice mid-retry.
    func test_refreshInFlight_afterAFailure_isLoading() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(503, Self.contextFailedBody(vehicleId)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeDashboardState, .failed(["health and alerts"]))

        session.homeRefreshesInFlight = 1
        XCTAssertEqual(session.homeDashboardState, .loading)
        XCTAssertEqual(HomeTabView.homeBody(session: session), .skeleton)
        session.homeRefreshesInFlight = 0
        XCTAssertEqual(session.homeDashboardState, .failed(["health and alerts"]))
    }

    /// Leaving Home cancels its `.task`; the cancelled requests are recorded as
    /// errors, but they are not failures to report. The next refresh decides.
    func test_cancelledRefresh_isNotReportedAsAFailure() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .hang)
        let client = Self.stubClient()
        let refresh = Task { await session.refreshHome(client: client, force: false) }
        let started = await waitUntil { session.vehicleContextLoading }
        XCTAssertTrue(started)
        XCTAssertEqual(session.homeRefreshesInFlight, 1, "the refresh counts until its loads finish")
        refresh.cancel()
        _ = await refresh.value

        XCTAssertNotNil(session.vehicleContextError, "precondition: the cancellation was recorded")
        XCTAssertTrue(session.homeRefreshWasCancelled)
        XCTAssertEqual(session.homeDashboardState, .loading)

        AlertsTabStub.routes["/vehicles/\(vehicleId)/context"] = .json(200, Self.contextBody(vehicleId))
        await refreshAllLikeHome(session)
        XCTAssertFalse(session.homeRefreshWasCancelled)
        XCTAssertEqual(session.homeDashboardState, .ready)
    }

    /// Another caller's `/drivers/me` is in flight (MainTabView starts one on a
    /// cached-token launch): Home's refresh waits for it rather than ending with
    /// nothing loaded and nothing running.
    func test_refreshWaitsForAnotherCallersDriverLookup() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/drivers/me"] = .hang
        let client = Self.stubClient()
        let other = Task { await session.loadCurrentDriver(client: client) }
        let lookingUp = await waitUntil { session.currentDriverLoading }
        XCTAssertTrue(lookingUp)

        let refresh = Task { await session.refreshHome(client: client, force: false) }
        try? await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(session.homeRefreshesInFlight, 1, "the refresh must wait for the other lookup")
        XCTAssertEqual(session.homeDashboardState, .loading)

        other.cancel()
        _ = await other.value
        _ = await refresh.value
        XCTAssertEqual(session.homeRefreshesInFlight, 0)
    }

    /// Reassigned to a vehicle whose context read fails: the earlier vehicle's
    /// read doesn't open the dashboard.
    func test_reassignedVehicle_whoseReadFails_saysSo() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        await refreshAllLikeHome(session)
        XCTAssertEqual(session.homeDashboardState, .ready)

        AlertsTabStub.routes = homeRoutes(vehicle: otherVehicleId,
                                          context: .json(503, Self.contextFailedBody(otherVehicleId)))
        await refreshAllLikeHome(session, force: true)
        XCTAssertEqual(session.homeDashboardState, .failed(["health and alerts"]))
    }

    // MARK: - Trips

    /// No Home card shows trips, so a failed trips read doesn't hold Home back.
    func test_tripsReadFails_dashboardStillShows() async {
        let session = signedInSession()
        AlertsTabStub.routes = homeRoutes(context: .json(200, Self.contextBody(vehicleId)))
        AlertsTabStub.routes["/vehicles/\(vehicleId)/trips"] = .json(500, Data("{}".utf8))
        await refreshAllLikeHome(session)

        XCTAssertNotNil(session.recentTripsError, "precondition: trips failed")
        XCTAssertTrue(session.hasLoadedInitialDashboard)
        XCTAssertEqual(session.homeDashboardState, .ready)
    }

    func test_noVehicle_isTheClaimView() async {
        let session = signedInSession()
        AlertsTabStub.routes = ["/drivers/me": .json(200, Self.json([
            "email": "home.driver@example.com", "generatedAt": "2026-10-05T12:00:00Z",
            "driver": NSNull(), "vehicle": NSNull(),
        ]))]
        await refreshAllLikeHome(session)
        XCTAssertEqual(HomeTabView.homeBody(session: session), .claim)
    }

    // MARK: - What the notice says

    func test_failedCopy_namesThePartsAndMakesNoClaim() {
        XCTAssertEqual(HomeTabView.failedDetail(["health and alerts"]),
                       "Health and alerts didn't load. Pull down or tap Try again.")
        XCTAssertEqual(HomeTabView.failedDetail(["your account"]),
                       "Your account didn't load. Pull down or tap Try again.")
        XCTAssertEqual(HomeTabView.failedDetail(["connection status", "service schedule"]),
                       "Connection status and service schedule didn't load. Pull down or tap Try again.")
        XCTAssertEqual(HomeTabView.failedDetail(["your account", "health and alerts", "connection status"]),
                       "Your account, health and alerts, and connection status didn't load. Pull down or tap Try again.")
        XCTAssertEqual(HomeTabView.failedTitle, "Couldn't load Home")
        let all = HomeTabView.failedDetail(["your account", "health and alerts", "connection status", "service schedule"])
        for text in [HomeTabView.failedTitle, all] {
            XCTAssertFalse(text.localizedCaseInsensitiveContains("vehicle"), "a claim about the vehicle in \(text)")
            XCTAssertFalse(text.localizedCaseInsensitiveContains("connection and"), "names a cause in \(text)")
            for claim in ["all clear", "no alerts", "connected", "healthy", "no issues"] {
                XCTAssertFalse(text.localizedCaseInsensitiveContains(claim), "\(claim) in \(text)")
            }
        }
    }

    /// The body's only routes to the dashboard and the notice are `homeBody`.
    func test_homeTabView_bodyRendersThroughHomeBody() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()   // UI
            .deletingLastPathComponent()   // MeridianMotorsCompanionTests
            .deletingLastPathComponent()   // clients/ios
            .appendingPathComponent("MeridianMotorsCompanion/Views/HomeTabView.swift")
        let source = try String(contentsOf: url, encoding: .utf8)
        XCTAssertTrue(source.contains("switch Self.homeBody(session: session)"))
        let failedCase = try NSRegularExpression(pattern: #"case \.failed\(let parts\):\s*\n\s*dashboardFailedNotice\(parts\)"#)
        XCTAssertEqual(failedCase.numberOfMatches(in: source, range: NSRange(source.startIndex..., in: source)), 1,
                       "the failed case must render the notice")
        XCTAssertFalse(source.contains("} else if session.hasLoadedInitialDashboard {"),
                       "the old two-way gate is back")
        XCTAssertTrue(source.contains("await session.refreshHome(client: client, force: force)"),
                      "refreshAll must run AppSession.refreshHome, the sequence these tests run")
        // Try again restarts the view's `.task`, which SwiftUI cancels when Home goes
        // away; an unstructured Task would outlive sign-out (security review W1).
        XCTAssertTrue(source.contains(".task(id: retryCount)"), "Home's refresh must be keyed on retryCount")
        XCTAssertFalse(source.contains("Task { await refreshAll("), "a retry must not start its own Task")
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

    private func waitUntil(timeout: TimeInterval = 10, _ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
        return condition()
    }

    private static func stubClient() -> VSAClient {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [AlertsTabStub.self]
        return VSAClient(idTokenProvider: { "t" }, session: URLSession(configuration: config))
    }

    private static func contextFailedBody(_ vehicleId: String) -> Data {
        json(["error": "vehicle faults could not be loaded", "dtcLookup": "failed", "vehicleId": vehicleId])
    }

    private static func contextBody(_ vehicleId: String) -> Data {
        json([
            "vehicleId": vehicleId,
            "vehicle": ["vehicleId": vehicleId],
            "activeDtcs": [],
            "healthScore": 80,
            "healthScoreBreakdown": ["score": 80, "deductions": [], "computedAt": "2026-10-05T12:00:00Z"],
            "generatedAt": "2026-10-05T12:00:00Z",
        ])
    }

    private static func json(_ object: [String: Any]) -> Data {
        try! JSONSerialization.data(withJSONObject: object)
    }
}
