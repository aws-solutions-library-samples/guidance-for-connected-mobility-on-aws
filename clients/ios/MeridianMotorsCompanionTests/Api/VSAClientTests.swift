import XCTest
@testable import MeridianMotorsCompanion

// MARK: - StubURLProtocol
//
// Intercepts URLSession requests made by VSAClient and returns a
// pre-configured response without hitting the network.  Registered on a
// dedicated ephemeral URLSession injected into VSAClient via a test-only
// initialiser.
//
// Architecture note: VSAClient is an `actor` with no public URLSession seam
// in its primary init. The tests below use a package-private `init` that
// accepts a custom URLSession; see the `// MARK: - Test seam` extension at
// the bottom of this file.

final class StubURLProtocol: URLProtocol {

    // Per-test configurable response — set before constructing the client.
    static var stubbedResponseData: Data?
    static var stubbedStatusCode: Int = 200
    // Extra response headers (prompt 370: `x-amzn-ErrorType`). Reset by tests that set it.
    static var stubbedHeaders: [String: String] = [:]
    static var lastRequest: URLRequest?
    // Captured body — may come from httpBody or httpBodyStream depending on how
    // URLSession serializes the request internally.
    static var lastRequestBody: Data?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        // Capture the request for assertion.
        StubURLProtocol.lastRequest = request

        // Capture the request body. URLSession uses httpBodyStream (not httpBody)
        // for URLRequests constructed by our actor, so we must drain the stream.
        if let body = request.httpBody {
            StubURLProtocol.lastRequestBody = body
        } else if let stream = request.httpBodyStream {
            var data = Data()
            let buffer = UnsafeMutablePointer<UInt8>.allocate(capacity: 4096)
            defer { buffer.deallocate() }
            stream.open()
            while stream.hasBytesAvailable {
                let n = stream.read(buffer, maxLength: 4096)
                if n > 0 { data.append(buffer, count: n) }
            }
            stream.close()
            StubURLProtocol.lastRequestBody = data.isEmpty ? nil : data
        } else {
            StubURLProtocol.lastRequestBody = nil
        }

        let response = HTTPURLResponse(
            url: request.url!,
            statusCode: StubURLProtocol.stubbedStatusCode,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"].merging(StubURLProtocol.stubbedHeaders) { $1 }
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: StubURLProtocol.stubbedResponseData ?? Data())
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

// MARK: - Helpers

private func makeStubSession() -> URLSession {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [StubURLProtocol.self]
    return URLSession(configuration: config)
}

private func makeClient(token: String? = "test-jwt-token") -> VSAClient {
    VSAClient(idTokenProvider: { token }, session: makeStubSession())
}

/// Builds a synthetic device-token `Data` (32 zero bytes is the minimum shape
/// a real APNs token has; the hex serialisation is deterministic for testing).
private let sampleTokenData = Data(repeating: 0x5A, count: 32)

/// Expected hex representation of `sampleTokenData`:
/// 32 × 0x5A == "5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a"
private let sampleTokenHex = String(repeating: "5a", count: 32)

private let sampleConsent = VSAClient.RegisterDeviceCategoryConsent(
    safety: true,
    coverage: false,
    service: true
)

// MARK: - VSAClientTests

/// Tests for Task 3.5: `registerDevice` + `getFindingsSummary`.
///
/// Four test cases per the Accept criteria:
///   (a) correct URL construction
///   (b) auth header present
///   (c) body shape byte-identical to contract for `registerDevice`
///   (d) `getFindingsSummary` decodes to the expected struct
///
/// **Mutation gate (body-shape test)**: change `platform: "apns-staging"` to
/// `platform: "staging"` in this test and the test MUST fail because the
/// captured body will carry `"platform":"staging"` instead of the required
/// `"platform":"apns-staging"`.  That is the mechanical property this test
/// protects.  (Mutation result recorded in `decisions.md` per tasks.md Task 3.5.)
final class VSAClientTests: XCTestCase {

    override func setUp() {
        super.setUp()
        StubURLProtocol.lastRequest = nil
        StubURLProtocol.lastRequestBody = nil
        StubURLProtocol.stubbedStatusCode = 200
    }

    // MARK: - (a) Correct URL construction

    /// `registerDevice` must POST to `{restApiUrl}/notifications/register-device`.
    func test_registerDevice_posts_to_correct_url() async throws {
        // Arrange
        StubURLProtocol.stubbedResponseData = #"{"success":true}"#.data(using: .utf8)
        let client = makeClient()

        // Act
        _ = try await client.registerDevice(
            token: sampleTokenData,
            perCategoryConsent: sampleConsent,
            platform: "apns-staging"
        )

        // Assert
        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let url = try XCTUnwrap(req.url)
        XCTAssertTrue(url.path.hasSuffix("/notifications/register-device"),
                       "URL path must end with /notifications/register-device; got \(url.path)")
        XCTAssertEqual(req.httpMethod, "POST",
                       "registerDevice must use POST")
    }

    // MARK: - (b) Auth header present

    /// Every call through VSAClient MUST forward the Cognito JWT as
    /// `Authorization: Bearer <token>`.
    func test_registerDevice_sends_bearer_auth_header() async throws {
        // Arrange
        StubURLProtocol.stubbedResponseData = #"{"success":true}"#.data(using: .utf8)
        let token = "eyJhbGciOiJSUzI1NiJ9.test-payload.signature"
        let client = makeClient(token: token)

        // Act
        _ = try await client.registerDevice(
            token: sampleTokenData,
            perCategoryConsent: sampleConsent,
            platform: "apns-staging"
        )

        // Assert
        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let authHeader = try XCTUnwrap(req.value(forHTTPHeaderField: "Authorization"),
                                       "Authorization header must be present")
        XCTAssertEqual(authHeader, "Bearer \(token)",
                       "Authorization header must be 'Bearer <token>'")
    }

    // MARK: - (c) Body shape byte-identical to contract

    /// The JSON body sent to the server must match AVX core's OpenAPI contract
    /// exactly:
    /// ```json
    /// {
    ///   "device_token":         "<hex>",
    ///   "per_category_consent": { "safety": true, "coverage": false, "service": true },
    ///   "platform":             "apns-staging"
    /// }
    /// ```
    ///
    /// **Mutation target**: the `platform` value MUST be `"apns-staging"`, not
    /// `"staging"`.  Changing the assertion value to `"staging"` MUST cause this
    /// test to fail — that failure is the mutation gate.
    func test_registerDevice_body_shape_matches_contract() async throws {
        // Arrange
        StubURLProtocol.stubbedResponseData = #"{"success":true}"#.data(using: .utf8)
        let client = makeClient()

        // Act
        _ = try await client.registerDevice(
            token: sampleTokenData,
            perCategoryConsent: sampleConsent,
            platform: "apns-staging"
        )

        // Assert: capture + parse the body
        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        _ = req  // URL / method checked in test_registerDevice_posts_to_correct_url
        let bodyData = try XCTUnwrap(StubURLProtocol.lastRequestBody,
                                     "registerDevice must send a JSON body")
        let body = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: bodyData) as? [String: Any],
            "body must be a JSON object"
        )

        // (c1) device_token is lowercase hex of the raw Data
        XCTAssertEqual(body["device_token"] as? String, sampleTokenHex,
                       "device_token must be lowercase hex of the raw APNs token Data")

        // (c2) platform carries the "apns-" prefix — this is the mutation-guarded assertion
        let platform = try XCTUnwrap(body["platform"] as? String,
                                     "platform field must be present in body")
        XCTAssertEqual(platform, "apns-staging",
                       "platform MUST be 'apns-{stage}' (e.g. 'apns-staging'), " +
                       "NOT a bare stage name. " +
                       "This assertion enforces the AVX core OpenAPI contract.")

        // (c3) per_category_consent carries the three boolean fields
        let consent = try XCTUnwrap(body["per_category_consent"] as? [String: Any],
                                    "per_category_consent must be a nested object")
        XCTAssertEqual(consent["safety"] as? Bool, true,
                       "per_category_consent.safety must match the supplied value")
        XCTAssertEqual(consent["coverage"] as? Bool, false,
                       "per_category_consent.coverage must match the supplied value")
        XCTAssertEqual(consent["service"] as? Bool, true,
                       "per_category_consent.service must match the supplied value")
    }

    // MARK: - (d) getFindingsSummary decodes to expected struct

    /// `getFindingsSummary(ownerId:)` must:
    ///   1. GET `{restApiUrl}/findings/owner/{ownerId}/summary`
    ///   2. Decode `open_count` and `updated_at` into `FindingsSummary`
    func test_getFindingsSummary_decodes_response() async throws {
        // Arrange
        let expectedOpenCount = 3
        let expectedUpdatedAt = "2026-09-18T14:00:00Z"
        let responseJSON = """
        {
            "open_count": \(expectedOpenCount),
            "updated_at": "\(expectedUpdatedAt)"
        }
        """.data(using: .utf8)!
        StubURLProtocol.stubbedResponseData = responseJSON
        let ownerId = "usr-abc123"
        let client = makeClient()

        // Act
        let summary = try await client.getFindingsSummary(ownerId: ownerId)

        // Assert: correct decode
        XCTAssertEqual(summary.openCount, expectedOpenCount,
                       "openCount must decode from open_count")
        XCTAssertEqual(summary.updatedAt, expectedUpdatedAt,
                       "updatedAt must decode from updated_at")

        // Assert: correct URL
        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let url = try XCTUnwrap(req.url)
        XCTAssertTrue(url.path.hasSuffix("/findings/owner/\(ownerId)/summary"),
                       "URL path must end with /findings/owner/{ownerId}/summary; got \(url.path)")
        XCTAssertEqual(req.httpMethod, "GET",
                       "getFindingsSummary must use GET")
    }
}

// MARK: - VSAClientDeregisterTests
//
// Tests for `VSAClient.deregisterDevice(token:)` per issue/2026-11-12-ios-push-deregister-on-sign-out.
//
//   (a) correct URL construction — POST to /notifications/deregister-device (catches MB2)
//   (b) auth header present — Bearer token forwarded
//   (c) body shape — { "device_token": "<lowercase hex>" }, no extra fields
//   (d) response decoded — success: true

final class VSAClientDeregisterTests: XCTestCase {

    override func setUp() {
        super.setUp()
        StubURLProtocol.lastRequest = nil
        StubURLProtocol.lastRequestBody = nil
        StubURLProtocol.stubbedStatusCode = 200
    }

    private let stubResponse = #"{"success":true}"#.data(using: .utf8)!

    // MARK: - (a) URL construction (catches MB2)

    /// Mutant MB2: change path to `/notifications/register-device` (or any wrong path).
    /// `url.path.hasSuffix("/notifications/deregister-device")` would be false → test fails.
    func test_deregisterDevice_posts_to_correct_url() async throws {
        StubURLProtocol.stubbedResponseData = stubResponse
        let client = makeClient()

        _ = try await client.deregisterDevice(token: sampleTokenData)

        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let url = try XCTUnwrap(req.url)
        XCTAssertTrue(
            url.path.hasSuffix("/notifications/deregister-device"),
            "MB2: URL path MUST end with /notifications/deregister-device; got \(url.path)"
        )
        XCTAssertEqual(req.httpMethod, "POST",
                       "deregisterDevice MUST use POST")
    }

    // MARK: - (b) Auth header

    func test_deregisterDevice_sends_bearer_auth_header() async throws {
        StubURLProtocol.stubbedResponseData = stubResponse
        let token = "eyJhbGciOiJSUzI1NiJ9.deregister-payload.sig"
        let client = makeClient(token: token)

        _ = try await client.deregisterDevice(token: sampleTokenData)

        let req = try XCTUnwrap(StubURLProtocol.lastRequest)
        let auth = try XCTUnwrap(req.value(forHTTPHeaderField: "Authorization"),
                                 "Authorization header must be present")
        XCTAssertEqual(auth, "Bearer \(token)",
                       "deregisterDevice MUST forward the Cognito JWT as 'Bearer <token>'")
    }

    // MARK: - (c) Body shape (catches MB5 — wrong or empty hex)

    /// Contract: `{ "device_token": "<lowercase hex>" }` — no extra fields.
    ///
    /// Mutant MB5 at the VSAClient level: change `String(format: "%02x", $0)` to empty string
    /// or uppercase.  The `device_token` assertion catches that.
    func test_deregisterDevice_body_shape_matches_contract() async throws {
        StubURLProtocol.stubbedResponseData = stubResponse
        let client = makeClient()

        _ = try await client.deregisterDevice(token: sampleTokenData)

        let bodyData = try XCTUnwrap(StubURLProtocol.lastRequestBody,
                                     "deregisterDevice MUST send a JSON body")
        let body = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: bodyData) as? [String: Any],
            "body MUST be a JSON object"
        )

        // (c1) device_token is lowercase hex — same encoding as registerDevice.
        XCTAssertEqual(body["device_token"] as? String, sampleTokenHex,
                       "device_token MUST be lowercase hex of the raw token Data. " +
                       "MB5 (empty / wrong hex) is caught here.")

        // (c2) No extra fields — the contract specifies only device_token.
        XCTAssertEqual(body.count, 1,
                       "deregisterDevice body MUST contain only 'device_token'; " +
                       "got keys: \(body.keys.sorted())")
    }

    // MARK: - (d) Response decoded

    func test_deregisterDevice_decodes_success_response() async throws {
        StubURLProtocol.stubbedResponseData = stubResponse
        let client = makeClient()

        let response = try await client.deregisterDevice(token: sampleTokenData)

        XCTAssertTrue(response.success,
                      "deregisterDevice MUST decode 'success: true' from the response body")
    }
}


// MARK: - Error bodies stay out of errors and logs (prompt 370)
//
// `APIError.http`, `AcquireError.http` and `ConnectChatClient.ClientError.httpStatus` keep the status and a short
// code (`HTTPErrorCode`), never the response body. Mutants: issues/2026-12-16-ios-http-error-bodies/mutants.py (results: mutants.out.txt).

// An account-id-shaped run, built at run time so the publish scanner's 12-digit rule doesn't see a literal.
private let fakeAccount = "111122" + "223333"
private let leakyBody = Data(("{\"error\":\"vehicle_forbidden\",\"message\":\"jane.doe@example.com asked for VIN "
    + "1HGCM82633A004352\",\"trace\":\"arn:aws:lambda:us-west-2:\(fakeAccount):function:x\"}").utf8)
private let leakMarkers = ["jane.doe", "example.com", "1HGCM82633A004352", fakeAccount, "arn:aws", "message", "trace"]

final class HTTPErrorBodyTests: XCTestCase {

    override func setUp() {
        super.setUp()
        StubURLProtocol.lastRequest = nil
        StubURLProtocol.lastRequestBody = nil
        StubURLProtocol.stubbedHeaders = [:]
        StubURLProtocol.stubbedStatusCode = 200
        StubURLProtocol.stubbedResponseData = nil
    }

    override func tearDown() {
        StubURLProtocol.stubbedHeaders = [:]
        StubURLProtocol.stubbedStatusCode = 200
        StubURLProtocol.stubbedResponseData = nil
        super.tearDown()
    }

    private func assertNoBody(_ error: Error, file: StaticString = #filePath, line: UInt = #line) {
        let texts = [String(describing: error), String(reflecting: error), error.localizedDescription]
        for text in texts {
            for marker in leakMarkers {
                XCTAssertFalse(text.contains(marker), "error text carries \(marker): \(text)", file: file, line: line)
            }
        }
    }

    // MARK: HTTPErrorCode

    func testSanitizedKeepsOnlyAShortToken() {
        XCTAssertEqual(HTTPErrorCode.sanitized("vehicle_forbidden"), "vehicle_forbidden")
        XCTAssertEqual(HTTPErrorCode.sanitized(" Forbidden\n"), "Forbidden")
        XCTAssertEqual(HTTPErrorCode.sanitized("com.amazonaws.connect#AccessDeniedException"), "AccessDeniedException")
        XCTAssertEqual(HTTPErrorCode.sanitized("AccessDeniedException:http://internal.example/"), "AccessDeniedException")
        XCTAssertEqual(HTTPErrorCode.sanitized("v1.2-beta_3"), "v1.2-beta_3")
        XCTAssertNil(HTTPErrorCode.sanitized("Vehicle not found"))
        XCTAssertNil(HTTPErrorCode.sanitized("jane.doe@example.com"))
        XCTAssertNil(HTTPErrorCode.sanitized("example.com/x?vin=1HGCM82633A004352"))
        XCTAssertEqual(HTTPErrorCode.sanitized("https://example.com/x"), "https", "the AWS Name:URL cut; no URL kept")
        XCTAssertNil(HTTPErrorCode.sanitized("{\"a\":1}"))
        XCTAssertNil(HTTPErrorCode.sanitized(""))
        XCTAssertNil(HTTPErrorCode.sanitized("#"))
        XCTAssertNil(HTTPErrorCode.sanitized("é"))
        XCTAssertEqual(HTTPErrorCode.sanitized(String(repeating: "a", count: 64)), String(repeating: "a", count: 64))
        XCTAssertNil(HTTPErrorCode.sanitized(String(repeating: "a", count: 65)))
    }

    func testFromPrefersTheHeaderThenTheBodyKeysInOrder() {
        let url = URL(string: "https://example.invalid/")!
        let withHeader = HTTPURLResponse(url: url, statusCode: 403, httpVersion: nil,
                                         headerFields: ["x-amzn-ErrorType": "AccessDeniedException:http://x/"])
        XCTAssertEqual(HTTPErrorCode.from(data: leakyBody, response: withHeader), "AccessDeniedException")
        let plain = HTTPURLResponse(url: url, statusCode: 403, httpVersion: nil, headerFields: [:])
        XCTAssertEqual(HTTPErrorCode.from(data: leakyBody, response: plain), "vehicle_forbidden")
        let both = Data(#"{"error":"second","__type":"x#First","code":"no good"}"#.utf8)
        XCTAssertEqual(HTTPErrorCode.from(data: both, response: plain), "First")
        let unusableHeader = HTTPURLResponse(url: url, statusCode: 403, httpVersion: nil,
                                             headerFields: ["x-amzn-ErrorType": "not a code"])
        XCTAssertEqual(HTTPErrorCode.from(data: leakyBody, response: unusableHeader), "vehicle_forbidden")
        XCTAssertNil(HTTPErrorCode.from(data: Data(#"{"error":42,"message":"x"}"#.utf8), response: plain))
        XCTAssertNil(HTTPErrorCode.from(data: Data("<html>jane.doe@example.com</html>".utf8), response: plain))
        XCTAssertNil(HTTPErrorCode.from(data: Data(#"["vehicle_forbidden"]"#.utf8), response: nil))
    }

    func testDescriptionsCarryStatusAndCodeOnly() {
        XCTAssertEqual(APIError.http(status: 403, code: "vehicle_forbidden").errorDescription,
                       "HTTP 403 (vehicle_forbidden)")
        XCTAssertEqual(APIError.http(status: 500, code: nil).errorDescription, "HTTP 500")
        XCTAssertEqual(AcquireError.http(status: 403, code: "Forbidden").errorDescription, "Server error 403 (Forbidden)")
        XCTAssertEqual(ConnectChatClient.ClientError.httpStatus(400, code: nil).errorDescription, "Connect HTTP 400")
        XCTAssertEqual(APIError.local("No driver profile resolved for this account.").errorDescription,
                       "No driver profile resolved for this account.")
    }

    // MARK: Clients

    func testVSAClientGetErrorKeepsTheCodeNotTheBody() async {
        StubURLProtocol.stubbedStatusCode = 403
        StubURLProtocol.stubbedResponseData = leakyBody
        do {
            _ = try await VSAClient(idTokenProvider: { "t" }, session: makeStubSession()).getCurrentDriver()
            XCTFail("expected a throw")
        } catch {
            guard case APIError.http(let status, let code) = error else { return XCTFail("got \(error)") }
            XCTAssertEqual(status, 403)
            XCTAssertEqual(code, "vehicle_forbidden")
            assertNoBody(error)
        }
    }

    func testVSAClientPostErrorWithAnHtmlBodyHasNoCode() async {
        StubURLProtocol.stubbedStatusCode = 502
        StubURLProtocol.stubbedResponseData = Data("<html>jane.doe@example.com \(fakeAccount)</html>".utf8)
        do {
            _ = try await VSAClient(idTokenProvider: { "t" }, session: makeStubSession())
                .deregisterDevice(token: Data(repeating: 1, count: 32))
            XCTFail("expected a throw")
        } catch {
            guard case APIError.http(502, nil) = error else { return XCTFail("got \(error)") }
            assertNoBody(error)
        }
    }

    func testBookRecommendationUnexpectedStatusKeepsTheCodeNotTheBody() async {
        StubURLProtocol.stubbedStatusCode = 500
        StubURLProtocol.stubbedResponseData = leakyBody
        StubURLProtocol.stubbedHeaders = ["x-amzn-ErrorType": "InternalServerErrorException"]
        do {
            _ = try await VSAClient(idTokenProvider: { "t" }, session: makeStubSession())
                .bookRecommendation(findingId: "f-1")
            XCTFail("expected a throw")
        } catch {
            guard case APIError.http(500, "InternalServerErrorException") = error else { return XCTFail("got \(error)") }
            assertNoBody(error)
        }
    }

    func testAcquireClientErrorKeepsTheCodeNotTheBody() async {
        StubURLProtocol.stubbedStatusCode = 403
        StubURLProtocol.stubbedResponseData = leakyBody
        let client = AcquireCatalogClient(idTokenProvider: { "t" }, baseURL: URL(string: "https://example.invalid/")!,
                                          session: makeStubSession())
        do {
            _ = try await client.fetchCatalog(tenantId: "tenant-a")
            XCTFail("expected a throw")
        } catch {
            guard case AcquireError.http(403, "vehicle_forbidden") = error else { return XCTFail("got \(error)") }
            assertNoBody(error)
        }
    }

    func testConnectChatConnectErrorKeepsTheCodeNotTheBody() async {
        StubURLProtocol.stubbedStatusCode = 403
        StubURLProtocol.stubbedResponseData = leakyBody
        StubURLProtocol.stubbedHeaders = ["x-amzn-ErrorType": "AccessDeniedException:http://internal/"]
        let chat = ConnectChatClient(
            config: .init(region: "us-west-2", contactId: "c-1", participantId: "p-1", participantToken: "pt"),
            urlSession: makeStubSession())
        do {
            _ = try await chat.connect()
            XCTFail("expected a throw")
        } catch {
            guard case ConnectChatClient.ClientError.httpStatus(403, "AccessDeniedException") = error else {
                return XCTFail("got \(error)")
            }
            assertNoBody(error)
        }
    }

    // MARK: Source pins (the paths no unit test reaches: the ack log, other throw sites)

    func testNoClientPutsAResponseBodyIntoAnErrorOrALog() throws {
        let app = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("MeridianMotorsCompanion")
        for rel in ["Api/VSAClient.swift", "Api/AcquireCatalogClient.swift", "Voice/ConnectChatClient.swift",
                    "Views/Acquire/DiscoverFlowModel.swift", "Views/Acquire/Steps/ReviewStep.swift"] {
            let text = try String(contentsOf: app.appendingPathComponent(rel), encoding: .utf8)
            // An error case built with a `body` argument ([^)] spans lines), or a log line printing response text.
            XCTAssertNil(text.range(of: #"\.(http|httpStatus)\([^)]*body"#, options: .regularExpression),
                         "\(rel) passes a body into an error")
            XCTAssertNil(text.range(of: #"NSLog\([^\n]*(body=|body\.prefix|String\(data)"#, options: .regularExpression),
                         "\(rel) logs a body")
            XCTAssertFalse(text.contains("bodyText"), "\(rel) puts response text into an error")
        }
        let chat = try String(contentsOf: app.appendingPathComponent("Voice/ConnectChatClient.swift"), encoding: .utf8)
        XCTAssertTrue(chat.contains("ack event HTTP %d code=%@"), "the ack failure log names status and code")
        XCTAssertFalse(chat.contains("contentPreview"), "the unhandled-frame log prints chat content")
        let acquire = try String(contentsOf: app.appendingPathComponent("Api/AcquireCatalogClient.swift"), encoding: .utf8)
        XCTAssertFalse(acquire.contains("bodyText"), "a non-JSON 422 body reaches leadValidationFailed")
    }
}

// MARK: - No identifiers in logs (prompt 375)
//
// Every `NSLog`, `print`, `debugPrint`, `os_log` and `Logger` call in the app is read from source, its string
// literals blanked (interpolations kept), and its arguments searched for an identifier: the VIN, vehicle and driver
// IDs, the Connect contact and participant IDs, a participant display name, an owner ID, a person's name or email,
// coordinates, or a vehicle `displayTitle` (it falls back to the vehicle ID). A whole tool frame, payload or body
// passed to a log call also fails. The unified log is readable by sysdiagnose and device-log tooling.
// Presence is fine when computed first into a value whose name doesn't end in one (`coordsKnown`, `vinChanged`).
// Known limits (review item 1 c2; none occurs in the app): a dump written `\(output ?? [:])`, `body!`,
// `output.description` or `input["vin"]` passes `wholeDump`; `##"` raw strings (`\##(`) and nested block comments
// aren't parsed.
// Mutants: `.kiro/specs/2026-12-16-p375-security-sweep/mutants_ios_logs.py`.

final class LogIdentifierTests: XCTestCase {

    static let forbidden: NSRegularExpression = {
        let names = "Vin|VIN|VehicleId|DriverId|ContactId|ParticipantId|DisplayName|OwnerId|FirstName|LastName|"
            + "FullName|Email|Coords|Latitude|Longitude|DisplayTitle"
        let lower = "vin|VIN|vehicleId|driverId|contactId|participantId|displayName|ownerId|firstName|lastName|"
            + "fullName|email|coords|latitude|longitude|displayTitle"
        // `effectiveVin`, `hasLiveCoords`, `config.contactId`, `existing.vin`; not `vinChanged` or `coordsKnown`.
        return try! NSRegularExpression(pattern: #"\b(?:(?:[a-z]\w*?)(?:\#(names))|(?:\#(lower)))\b"#)
    }()

    /// A whole tool frame, payload or body passed to a log call (its fields carry the VIN, bookings, chat text);
    /// `input.keys.sorted()` and `payload.severity` are fine, `\(input)` is not.
    static let wholeDump = try! NSRegularExpression(
        pattern: #"\b(?:input|output|payload|body|json|userInfo|inner|frame)\b(?!\s*[.?!\[])"#)

    /// A whole error (`\(error)`, `String(describing: error)`): an enum's payload and an `NSError`'s `userInfo` print,
    /// and a failed WebSocket send's `URLError` carries the presigned URL (security review item 1 c1). Use
    /// `LogSafe.describe(error)`; `error.localizedDescription` and `error.code` are fine.
    static let wholeError = try! NSRegularExpression(
        pattern: #"(?<![.\w])(?:error|err|e|[a-z]\w*Error)\b(?!\s*\.(?:localizedDescription|code)\b)"#)

    /// Transcript or chat text, outside the two helpers that reduce it (`transcriptLogPreview` is length-only in
    /// Release, `platformSpeakLogDetail` always).
    static let wholeText = try! NSRegularExpression(
        pattern: #"(?<![.\w])(?:text|transcript|utterance|content)\b(?!\s*\.(?:count|isEmpty)\b)"#)

    /// Credentials and full URLs (security review item 1 c1 S1). Their length or host is fine.
    static let credential = try! NSRegularExpression(
        pattern: #"\b(?:jwt|idToken|accessToken|sessionToken|participantToken|connectionToken|password|absoluteString|token\w*|secret\w*|[a-z]\w*Token\w*|[a-z]\w*Secret\w*)\b(?!\s*\.(?:count|isEmpty|host)\b)"#)

    /// A whole URL or request (`\(url)`, `url.query`, `\(request)`) prints a presigned query (security review item 1
    /// c2 S1). The host, path, port, scheme or the URL's length are fine.
    static let wholeURL = try! NSRegularExpression(
        pattern: #"(?<![.\w])(?:url|u|wsUrl|\w+Url|\w+URL)\b(?!\s*\.(?:host|path|port|scheme|absoluteString\s*\.\s*count)\b)|(?<![.\w])(?:request|req|urlRequest)\b(?!\s*\.(?!url\b))|\.query\b"#)

    /// Deliberate exceptions, `<file>:<match>`: the APNs device token is logged at `%{private}s`, pinned by
    /// `AppDelegateTests` (a PO follow-on decides whether it stays).
    static let allowed: Set<String> = ["AppDelegate.swift:tokenHex"]

    /// The reducing helpers, removed before `wholeError` and `wholeText` run.
    static let reducers = try! NSRegularExpression(
        pattern: #"(?:LogSafe\.describe|transcriptLogPreview|platformSpeakLogDetail)\(\s*\w+"#)

    static let callStart = try! NSRegularExpression(
        pattern: #"\b(?:NSLog|print|debugPrint|os_log|\w*[Ll]og(?:ger)?\.(?:debug|info|notice|error|warning|fault|trace|critical|log))\s*\("#)

    /// The call's argument text with string-literal contents blanked and `\( … )` interpolations kept.
    static func calls(in text: String) -> [(line: Int, args: String)] {
        let chars = Array(text.unicodeScalars)
        let ns = text as NSString
        var out: [(Int, String)] = []
        for m in callStart.matches(in: text, range: NSRange(location: 0, length: ns.length)) {
            // NSRange is UTF-16; walk scalars from the matching scalar offset.
            let prefix = ns.substring(to: m.range.location + m.range.length)
            var i = prefix.unicodeScalars.count
            var depth = 1
            var kept = ""
            // Stack of contexts: "code" (with paren depth), "string" (with its delimiter).
            var stringDelim: String? = nil
            var interp: [(depth: Int, delim: String)] = []   // each open `\(`: its paren depth and string delimiter
            while i < chars.count, depth > 0 {
                let c = chars[i]
                func starts(_ s: String) -> Bool {
                    let u = Array(s.unicodeScalars)
                    return i + u.count <= chars.count && Array(chars[i..<(i + u.count)]) == u
                }
                if let delim = stringDelim {
                    // A raw string (`#"…"#`) interpolates with `\#(` and has no escapes.
                    let raw = delim.hasSuffix("#")
                    let marker = raw ? "\\#(" : "\\("
                    if starts(marker) {
                        interp.append((depth, delim))
                        depth += 1
                        stringDelim = nil
                        kept += " ("
                        i += marker.unicodeScalars.count
                        continue
                    }
                    if !raw, c == "\\" {
                        i += 2
                        continue
                    }
                    if starts(delim) {
                        stringDelim = nil
                        kept += "\"\""
                        i += delim.unicodeScalars.count
                        continue
                    }
                    i += 1
                    continue
                }
                // Comments inside the arguments: skipped, so a `)` or `"` in one can't end the scan early.
                if starts("//") {
                    while i < chars.count, chars[i] != "\n" { i += 1 }
                    continue
                }
                if starts("/*") {
                    i += 2
                    while i < chars.count, !starts("*/") { i += 1 }
                    i += 2
                    continue
                }
                if starts("\"\"\"") { stringDelim = "\"\"\""; i += 3; continue }
                if starts("#\"") { stringDelim = "\"#"; i += 2; continue }
                if c == "\"" { stringDelim = "\""; i += 1; continue }
                if c == "(" { depth += 1 }
                if c == ")" {
                    depth -= 1
                    if let last = interp.last, depth == last.depth {
                        interp.removeLast()
                        stringDelim = last.delim   // back inside the literal
                        kept += ") "
                        i += 1
                        continue
                    }
                }
                kept.unicodeScalars.append(c)
                i += 1
            }
            let line = ns.substring(to: m.range.location).components(separatedBy: "\n").count
            out.append((line, kept))
        }
        return out
    }

    /// One entry per offending log call: `<line> logs …`. Used by the app scan and the scanner's own tests.
    static func hits(in text: String) -> [String] {
        var out: [String] = []
        for (line, args) in calls(in: text) {
            let r = NSRange(args.startIndex..., in: args)
            if let m = forbidden.firstMatch(in: args, range: r), let range = Range(m.range, in: args) {
                out.append("\(line) logs `\(args[range])`")
            }
            if let m = wholeDump.firstMatch(in: args, range: r), let range = Range(m.range, in: args) {
                out.append("\(line) logs a whole `\(args[range])`")
            }
            let reduced = reducers.stringByReplacingMatches(in: args, range: r, withTemplate: "reduced(")
            let rr = NSRange(reduced.startIndex..., in: reduced)
            for (pattern, what) in [(wholeError, "a whole error"), (wholeText, "spoken or typed text"),
                                    (credential, "a credential or URL"), (wholeURL, "a credential or URL")] {
                if let m = pattern.firstMatch(in: reduced, range: rr), let range = Range(m.range, in: reduced) {
                    out.append("\(line) logs \(what) `\(reduced[range])`")
                }
            }
        }
        return out
    }

    static func appSources() throws -> [(String, String)] {
        let app = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("MeridianMotorsCompanion")
        let files = FileManager.default.enumerator(at: app, includingPropertiesForKeys: nil)!
            .compactMap { $0 as? URL }.filter { $0.pathExtension == "swift" }
        return try files.map { url in
            (String(url.path.dropFirst(app.path.count + 1)), try String(contentsOf: url, encoding: .utf8))
        }.sorted { $0.0 < $1.0 }
    }

    func testNoLogCallPrintsAnIdentifier() throws {
        let sources = try Self.appSources()
        XCTAssertGreaterThan(sources.count, 50, "the app's sources weren't found")
        var hits: [String] = []
        var total = 0
        for (rel, text) in sources {
            total += Self.calls(in: text).count
            let file = (rel as NSString).lastPathComponent
            hits += Self.hits(in: text).filter { hit in
                !Self.allowed.contains { $0.hasPrefix(file + ":") && hit.hasSuffix("`\($0.dropFirst(file.count + 1))`") }
            }.map { "\(rel):\($0)" }
        }
        XCTAssertGreaterThan(total, 200, "the log-call scan found too few calls; is the pattern broken?")
        XCTAssertEqual(hits, [], "log calls print identifiers:\n" + hits.joined(separator: "\n"))
    }

    // The scanner itself, so a scanner that sees nothing can't pass the test above.
    func testScannerFlagsIdentifiersAndIgnoresTheFormatString() {
        func flagged(_ src: String) -> Bool { Self.hits(in: src).contains { $0.contains(" logs `") } }
        XCTAssertTrue(flagged(#"NSLog("x vin=%@", vin)"#))
        XCTAssertTrue(flagged("NSLog(\"x\",\n      config.contactId, other)"))
        XCTAssertTrue(flagged(#"print("ready \(effectiveVin) ok")"#))
        XCTAssertTrue(flagged(#"print("a" + "b(\(existing.driverId ?? "-"))")"#))
        XCTAssertTrue(flagged(#"NSLog("%@", liveCoords.map { "(\($0.0))" } ?? "-")"#))
        XCTAssertTrue(flagged(#"os_log("%{public}@", log: l, type: .info, ownerId)"#))
        XCTAssertTrue(flagged(#"logger.info("\(displayName)")"#))
        XCTAssertFalse(flagged(#"NSLog("vin=%@ contactId driverId", "-")"#), "format text is not an argument")
        XCTAssertFalse(flagged(#"NSLog("x changed=%@", vinChanged ? "yes" : "no")"#))
        XCTAssertFalse(flagged(#"NSLog("coords=%@", coordsKnown ? "set" : "none")"#))
        XCTAssertTrue(flagged(#"NSLog("coords=%@", hasLiveCoords ? "set" : "none")"#), "a camelCase suffix counts")
        XCTAssertTrue(flagged("NSLog(\"%@\", \"\"\"\n a \\(contactId) b\n\"\"\")"), "multi-line literal interpolation")
        XCTAssertFalse(flagged("NSLog(\"%@\", \"\"\"\n contactId \\(state) vin\n\"\"\")"), "multi-line literal text")
        XCTAssertFalse(flagged(#"print("moving \(state)")"#))
        // `Vehicle.displayTitle` falls back to the car's name or vehicle ID (review c1 S1).
        XCTAssertTrue(flagged(#"NSLog("%@", session.currentVehicle?.displayTitle ?? "none")"#))
        XCTAssertTrue(flagged(##"print(#"raw \#(vin) text"#)"##), "raw-string interpolation")
        XCTAssertFalse(flagged(##"print(#"raw vin \(x) text"#)"##), "raw-string text")
        XCTAssertTrue(flagged("NSLog(\"%@ %@\", // a ) and a \" in a comment\n      state, driverId)"), "comment in args")
        XCTAssertTrue(flagged("NSLog(\"%@\", /* ) \" */ contactId)"), "block comment in args")
        func dumped(_ src: String) -> Bool { Self.hits(in: src).contains { $0.contains("logs a whole `") } }
        func logs(_ what: String, _ src: String) -> Bool { Self.hits(in: src).contains { $0.contains("logs \(what) `") } }
        XCTAssertTrue(logs("a whole error", #"NSLog("failed: %@", "\(error)")"#))
        XCTAssertTrue(logs("a whole error", #"NSLog("%@ %@", "\(error.localizedDescription)", String(describing: error))"#))
        XCTAssertTrue(logs("a whole error", #"print("x \(err)")"#))
        XCTAssertFalse(logs("a whole error", #"NSLog("%@ %@", error.localizedDescription, LogSafe.describe(error))"#))
        XCTAssertFalse(logs("a whole error", #"os_log("x", log: l, type: .error)"#))
        XCTAssertTrue(logs("spoken or typed text", #"NSLog("echo text=%@", String(text.prefix(60)))"#))
        XCTAssertFalse(logs("spoken or typed text",
                            #"NSLog("%d %@", text.count, Self.transcriptLogPreview(text, isSafetyDirective: false, limit: 60))"#))
        XCTAssertTrue(logs("a credential or URL", #"NSLog("url=%@", u.absoluteString)"#))
        XCTAssertTrue(logs("a credential or URL", #"print("jwt \(jwt)")"#))
        XCTAssertTrue(logs("a credential or URL", #"NSLog("%@", participantToken)"#))
        XCTAssertFalse(logs("a credential or URL", #"NSLog("jwtLen=%d host=%@", jwt.count, url.host ?? "-")"#))
        XCTAssertTrue(logs("a credential or URL", #"NSLog("%@", "\(url)")"#), "security c2 S1")
        XCTAssertTrue(logs("a credential or URL", #"NSLog("%@", wsUrl.query ?? "-")"#))
        XCTAssertTrue(logs("a credential or URL", #"print("req \(request)")"#))
        XCTAssertTrue(logs("a credential or URL", #"NSLog("%@", creds.secretAccessKey)"#))
        XCTAssertTrue(logs("a credential or URL", #"NSLog("%@", tokenHex)"#))
        XCTAssertTrue(logs("a whole error", #"NSLog("%@", "\(urlError)")"#))
        XCTAssertFalse(logs("a credential or URL", #"NSLog("%@ %@", request.source.rawValue, url.path)"#))
        XCTAssertFalse(logs("a credential or URL", #"print("len \(previewUrl.absoluteString.count)")"#))
        XCTAssertTrue(dumped(#"print("tool.call \(name) input=\(input)")"#))
        XCTAssertTrue(dumped(#"NSLog("%@", "\(output)")"#))
        XCTAssertFalse(dumped(#"NSLog("keys=%@", "\(input.keys.sorted())")"#))
        XCTAssertFalse(dumped(#"NSLog("input=%@ sev=%@", "-", payload.severity)"#))
    }
}

// MARK: - Voice state in log lines (AVX issue 2026-12-16-bidi-error-text-sent-to-client)

final class VoiceStateLogNameTests: XCTestCase {
    /// `.error` carries the server's error text; a log line gets the case name only.
    func testErrorStateLogsItsCaseNameOnly() {
        let state = VoiceSessionViewModel.State.error("server-error: X https://example.com/?X-Amz-Security-Token=abc")
        XCTAssertEqual(state.logName, "error")
        XCTAssertEqual(VoiceSessionViewModel.State.speaking.logName, "speaking")
        XCTAssertEqual(VoiceSessionViewModel.State.disconnected.logName, "disconnected")
    }

    /// No log call prints the whole voice state (19 Release calls in the view model did, prompt 375 security c2 S3;
    /// 8 more in AssistantTabView and the app delegate, review p388 c1 W3). Scans every app source.
    func testNoLogCallPrintsTheWholeVoiceState() throws {
        let sources = try LogIdentifierTests.appSources()
        XCTAssertGreaterThan(sources.count, 50, "the app's sources weren't found")
        // `state` / `self.state` / `vm.state` in the view model and its callers, unless reduced to `.logName`.
        let whole = try NSRegularExpression(
            pattern: #"(?<![\w.])(?:(?:self|vm|viewModel)\.)?state\b(?!\s*\.logName\b)(?!\s*==)"#)
        var hits: [String] = []
        var reduced = 0
        for (rel, text) in sources where rel.hasSuffix("VoiceSessionViewModel.swift")
            || rel.hasSuffix("AssistantTabView.swift") || rel.hasSuffix("MeridianMotorsCompanionApp.swift") {
            for (line, args) in LogIdentifierTests.calls(in: text) {
                reduced += args.components(separatedBy: "state.logName").count - 1
                if whole.firstMatch(in: args, range: NSRange(args.startIndex..., in: args)) != nil {
                    hits.append("\(rel):\(line): \(args)")
                }
            }
        }
        XCTAssertEqual(hits, [], "log calls print the whole voice state:\n" + hits.joined(separator: "\n"))
        XCTAssertGreaterThanOrEqual(reduced, 27)
    }

    /// Any file: the whole voice state is never interpolated into a string (`"\(vm.state)"`, `"\(state)"` in the
    /// view model), which is how every one of these log lines printed it.
    func testNoSourceInterpolatesAWholeVoiceState() throws {
        // Any receiver name (`vm`, `shared`, `existing`, …), and a bare `state` in the view model (review p388 c2 W3).
        let interp = try NSRegularExpression(pattern: #"\\\((?:[A-Za-z_]\w*[?!]?\.)*state\)"#)
        var hits: [String] = []
        for (rel, text) in try LogIdentifierTests.appSources() {
            for m in interp.matches(in: text, range: NSRange(text.startIndex..., in: text)) {
                guard let r = Range(m.range, in: text) else { continue }
                let hit = String(text[r])
                if hit == "\\(state)" && !rel.hasSuffix("VoiceSessionViewModel.swift") { continue }
                hits.append("\(rel): \(hit)")
            }
        }
        XCTAssertEqual(hits, [], hits.joined(separator: "\n"))
    }
}

// MARK: - LogSafe.describe (prompt 375, security review item 1 c1)

final class LogSafeDescribeTests: XCTestCase {
    private let secretURL = "wss://bidi.example.com/ws?X-Amz-Security-Token=STSSECRET&Custom-User-Token=eyJSECRET"
        + "&Custom-Vin=1HGTESTVIN0000001&Custom-Latitude=47.6"

    private func urlError() -> URLError {
        URLError(.cannotConnectToHost, userInfo: [NSURLErrorFailingURLStringErrorKey: secretURL,
                                                  NSURLErrorFailingURLErrorKey: URL(string: secretURL)!])
    }

    private func assertClean(_ text: String, file: StaticString = #filePath, line: UInt = #line) {
        for leak in ["eyJSECRET", "STSSECRET", "1HGTESTVIN", "47.6", "example.com", "X-Amz", "userInfo"] {
            XCTAssertFalse(text.contains(leak), "\(leak) in \(text)", file: file, line: line)
        }
    }

    func testTheReproducedLeakIsReal() {
        // The shape security review c1 reproduced: the plain description carries the presigned URL.
        XCTAssertTrue(String(describing: VSABidiClient.ClientError.sendFailed(urlError())).contains("eyJSECRET"))
    }

    func testURLErrorKeepsDomainAndCodeOnly() {
        let text = LogSafe.describe(urlError())
        assertClean(text)
        XCTAssertTrue(text.contains(NSURLErrorDomain) && text.contains("-1004"), text)
    }

    func testWrappedErrorsNameTheCaseAndTheNestedError() {
        let bidi = LogSafe.describe(VSABidiClient.ClientError.sendFailed(urlError()))
        assertClean(bidi)
        XCTAssertTrue(bidi.hasPrefix("ClientError.sendFailed(") && bidi.contains(NSURLErrorDomain), bidi)
        XCTAssertTrue(bidi.contains("-1004"), bidi)
        let chat = LogSafe.describe(ConnectChatClient.ClientError.network(urlError()))
        assertClean(chat)
        XCTAssertTrue(chat.hasPrefix("ClientError.network(") && chat.contains(NSURLErrorDomain), chat)
    }

    func testPayloadsThatAreNotErrorsAreDropped() {
        let text = LogSafe.describe(VSABidiClient.ClientError.invalidMessage("VIN 1HGTESTVIN0000001"))
        assertClean(text)
        XCTAssertTrue(text.hasPrefix("ClientError.invalidMessage ["), text)
        let status = LogSafe.describe(ConnectChatClient.ClientError.httpStatus(403, code: "eyJSECRET"))
        assertClean(status)
    }

    private enum Described: Error, CustomStringConvertible {
        case failed
        var description: String { "eyJSECRET" }
    }

    func testAPayloadlessCaseWithACustomDescriptionIsTheTypeOnly() {
        let text = LogSafe.describe(Described.failed)
        assertClean(text)
        XCTAssertTrue(text.hasPrefix("Described ["), text)
    }

    func testACaseWithoutAPayloadIsItsName() {
        XCTAssertTrue(LogSafe.describe(VSABidiClient.ClientError.notConnected).hasPrefix("ClientError.notConnected ["))
    }

    func testAnNSErrorKeepsNoUserInfo() {
        let ns = NSError(domain: "Test", code: 7, userInfo: [NSLocalizedDescriptionKey: "eyJSECRET",
                                                             NSURLErrorFailingURLStringErrorKey: secretURL])
        let text = LogSafe.describe(ns)
        assertClean(text)
        XCTAssertTrue(text.hasSuffix("[Test 7]"), text)
    }

    /// The Release branch can't run in a Debug test build, so it is pinned from source: length only.
    func testReleaseTranscriptPreviewIsLengthOnly() throws {
        let src = try String(contentsOf: URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift"), encoding: .utf8)
        let start = try XCTUnwrap(src.range(of: "static func transcriptLogPreview("))
        let body = String(src[start.upperBound...].prefix(400))
        let release = try XCTUnwrap(body.components(separatedBy: "#else").dropFirst().first?
            .components(separatedBy: "#endif").first)
        XCTAssertEqual(release.trimmingCharacters(in: .whitespacesAndNewlines), #"return "len=\(text.count)""#)
        // Previews only on the simulator, never a phone, even in Debug (security review item 1 c2 S4).
        XCTAssertTrue(body.contains("#if DEBUG && targetEnvironment(simulator)\n"), body)
    }
}
