import XCTest
@testable import MeridianMotorsCompanion

// CMS issue 2026-12-16-ios-auth-logs-identifiers-and-sign-out-keeps-refresh-token
// (prompt 367): sign-in logs carry no email, password, token, Session or
// response/error body, and sign-out revokes the refresh token at Cognito
// after clearing local state, without waiting on the network.

/// Answers each Cognito call by `X-Amz-Target` suffix. A route can hang until
/// `release()` is called, to prove sign-out doesn't wait on the request.
final class CognitoStub: URLProtocol {
    enum Route { case json(Int, String), fail(URLError.Code), hang }

    nonisolated(unsafe) static var routes: [String: Route] = [:]
    nonisolated(unsafe) static var requests: [(target: String, body: [String: Any])] = []
    /// Runs when a request arrives, before it is answered.
    nonisolated(unsafe) static var onRequest: ((String) -> Void)?
    nonisolated(unsafe) private static var hanging: [CognitoStub] = []
    private static let lock = NSLock()

    static func reset() {
        lock.lock(); defer { lock.unlock() }
        routes = [:]; requests = []; onRequest = nil; hanging = []
    }

    static func release() {
        lock.lock(); let held = hanging; hanging = []; lock.unlock()
        for stub in held { stub.client?.urlProtocol(stub, didFailWithError: URLError(.notConnectedToInternet)) }
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let target = (request.value(forHTTPHeaderField: "X-Amz-Target") ?? "")
            .split(separator: ".").last.map(String.init) ?? ""
        var data = request.httpBody ?? Data()
        if data.isEmpty, let stream = request.httpBodyStream {
            stream.open()
            let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: 4096)
            defer { buf.deallocate() }
            while stream.hasBytesAvailable {
                let n = stream.read(buf, maxLength: 4096)
                if n > 0 { data.append(buf, count: n) } else { break }
            }
            stream.close()
        }
        let body = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
        Self.lock.lock()
        Self.requests.append((target, body))
        let route = Self.routes[target]
        let hook = Self.onRequest
        Self.lock.unlock()
        hook?(target)

        switch route {
        case .json(let status, let text)?:
            let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(text.utf8))
            client?.urlProtocolDidFinishLoading(self)
        case .fail(let code)?:
            client?.urlProtocol(self, didFailWithError: URLError(code))
        case .hang?:
            Self.lock.lock(); Self.hanging.append(self); Self.lock.unlock()
        case nil:
            let response = HTTPURLResponse(url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    override func stopLoading() {}
}

final class AuthServiceTests: XCTestCase {
    // Canaries: none may reach a log line or an error's description.
    let email = "canary.owner@example.com"
    let password = "Canary-Pw-9!"
    let idToken = "eyJID.CANARYIDTOKEN.sig"
    let accessToken = "eyJACCESS.CANARYACCESS.sig"
    let refreshToken = "CANARYREFRESHTOKEN-abc123"
    let session = "CANARYSESSIONVALUE-xyz"
    let serviceMessage = "User canary.owner@example.com does not exist (CANARYMESSAGE)."

    let keychainService = "com.aws.meridianmotors.companion.tokens.tests"
    var logLines: [String] = []
    private var savedSink: ((String) -> Void)!
    private let logLock = NSLock()

    override func setUp() {
        super.setUp()
        CognitoStub.reset()
        KeychainStore(service: keychainService).delete(key: "id")
        KeychainStore(service: keychainService).delete(key: "refresh")
        savedSink = AuthLog.sink
        AuthLog.sink = { [weak self] line in
            guard let self else { return }
            self.logLock.lock(); self.logLines.append(line); self.logLock.unlock()
        }
    }

    override func tearDown() {
        CognitoStub.release()
        AuthLog.sink = savedSink
        KeychainStore(service: keychainService).delete(key: "id")
        KeychainStore(service: keychainService).delete(key: "refresh")
        CognitoStub.reset()
        super.tearDown()
    }

    private func makeService() -> AuthService {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [CognitoStub.self]
        return AuthService(keychainService: keychainService, urlSession: URLSession(configuration: config))
    }

    private var tokensJSON: String {
        #"{"AuthenticationResult":{"IdToken":"\#(idToken)","AccessToken":"\#(accessToken)","RefreshToken":"\#(refreshToken)","ExpiresIn":3600,"TokenType":"Bearer"},"ChallengeParameters":{}}"#
    }

    private var canaries: [String] {
        [email, "canary.owner", password, idToken, "CANARYIDTOKEN", accessToken, "CANARYACCESS",
         refreshToken, "CANARYREFRESHTOKEN", session, "CANARYSESSIONVALUE", "CANARYMESSAGE"]
    }

    private func assertClean(_ text: String, _ what: String, file: StaticString = #filePath, line: UInt = #line) {
        for canary in canaries where text.contains(canary) {
            XCTFail("\(what) contains \"\(canary)\": \(text)", file: file, line: line)
        }
    }

    private func assertLogClean(file: StaticString = #filePath, line: UInt = #line) {
        logLock.lock(); let lines = logLines; logLock.unlock()
        XCTAssertFalse(lines.isEmpty, "expected at least one auth log line", file: file, line: line)
        for l in lines { assertClean(l, "log line", file: file, line: line) }
    }

    private func assertErrorClean(_ error: Error, file: StaticString = #filePath, line: UInt = #line) {
        assertClean(String(describing: error), "String(describing: error)", file: file, line: line)
        assertClean(String(reflecting: error), "String(reflecting: error)", file: file, line: line)
        assertClean("\(error)", "interpolated error", file: file, line: line)
        assertClean(error.localizedDescription, "localizedDescription", file: file, line: line)
        assertClean(AuthLog.describe(error), "AuthLog.describe", file: file, line: line)
    }

    // MARK: - Logs

    func testSuccessfulSignInLogsNoEmailPasswordOrToken() async throws {
        CognitoStub.routes["InitiateAuth"] = .json(200, tokensJSON)
        let token = try await makeService().signIn(email: email, password: password)
        XCTAssertEqual(token, idToken)
        assertLogClean()
    }

    func testChallengeAnswerKeepsSessionOutOfLogAndError() async {
        CognitoStub.routes["InitiateAuth"] = .json(200,
            #"{"ChallengeName":"NEW_PASSWORD_REQUIRED","Session":"\#(session)","ChallengeParameters":{"USER_ID_FOR_SRP":"\#(email)","userAttributes":"{\"email\":\"\#(email)\"}"}}"#)
        do {
            _ = try await makeService().signIn(email: email, password: password)
            XCTFail("expected missingTokens")
        } catch {
            guard case AuthError.missingTokens(let challenge) = error else { return XCTFail("got \(error)") }
            XCTAssertEqual(challenge, "NEW_PASSWORD_REQUIRED")
            assertErrorClean(error)
        }
        assertLogClean()
    }

    func testPartialResultWithTokensKeepsThemOutOfLogAndError() async {
        // IdToken and RefreshToken present, AccessToken missing.
        CognitoStub.routes["InitiateAuth"] = .json(200,
            #"{"AuthenticationResult":{"IdToken":"\#(idToken)","RefreshToken":"\#(refreshToken)"}}"#)
        do {
            _ = try await makeService().signIn(email: email, password: password)
            XCTFail("expected missingTokens")
        } catch {
            assertErrorClean(error)
        }
        assertLogClean()
    }

    func testCognitoErrorBodyIsNotLoggedOrKept() async {
        CognitoStub.routes["InitiateAuth"] = .json(400,
            #"{"__type":"UserNotFoundException","message":"\#(serviceMessage)"}"#)
        do {
            _ = try await makeService().signIn(email: email, password: password)
            XCTFail("expected cognito error")
        } catch {
            guard case AuthError.cognito(let status, let type_) = error else { return XCTFail("got \(error)") }
            XCTAssertEqual(status, 400)
            XCTAssertEqual(type_, "UserNotFoundException")
            // The user-facing copy and the saved-pair refusal still work off the type alone.
            XCTAssertEqual((error as? AuthError)?.userMessage,
                           "The email or password you entered doesn't match our records.")
            XCTAssertTrue((error as? AuthError)?.rejectsCredentials ?? false)
            assertErrorClean(error)
        }
        assertLogClean()
        XCTAssertTrue(logLines.contains { $0.contains("type=UserNotFoundException") }, "\(logLines)")
    }

    func testAnOddErrorTypeIsDroppedNotLogged() {
        let body = Data(#"{"__type":"Bad \#(email) value","message":"m"}"#.utf8)
        XCTAssertNil(CognitoErrorType.parse(body))
        XCTAssertEqual(CognitoErrorType.parse(Data(#"{"__type":"com.amazonaws#NotAuthorizedException"}"#.utf8)),
                       "NotAuthorizedException")
    }

    func testNoPrintOrRawBodyLoggingLeftInAuthSources() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        func count(_ needle: String, in text: String) -> Int { text.components(separatedBy: needle).count - 1 }
        let logAPIs = ["print(", "debugPrint(", "dump(", "os_log(", "Logger(", "os.Logger", "OSLog(", "FileHandle.standardError"]
        let auth = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Auth/AuthService.swift"), encoding: .utf8)
        // AuthService writes to the unified log only through AuthLog.sink.
        XCTAssertEqual(count("NSLog(", in: auth), 1, "AuthService logs through AuthLog only (the sink's one NSLog)")
        for api in logAPIs { XCTAssertEqual(count(api, in: auth), 0, "AuthService must not call \(api)") }
        XCTAssertFalse(auth.contains("String(data: data"), "AuthService must not turn a response body into text")
        XCTAssertFalse(auth.contains("String(decoding: data"), "AuthService must not turn a response body into text")
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/SignInView.swift"), encoding: .utf8)
        // The sign-in screen has no log call of its own; it uses AuthLog.describe.
        for api in logAPIs + ["NSLog("] { XCTAssertEqual(count(api, in: view), 0, "SignInView must not call \(api)") }
        XCTAssertTrue(view.contains("AuthLog.write(\"sign-in failed \\(AuthLog.describe(error))\")"))
        let creds = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Voice/AwsCredentialProvider.swift"), encoding: .utf8)
        XCTAssertFalse(creds.contains("body=%@"), "Cognito Identity error bodies stay out of the log")
        XCTAssertFalse(creds.contains("String(data: data"))
    }

    func testUserMessagesByCognitoType() {
        let wrong = "The email or password you entered doesn't match our records."
        let generic = "Something went wrong. Please try again."
        let table: [(String?, String)] = [
            ("NotAuthorizedException", wrong),
            ("UserNotFoundException", wrong),
            ("UserNotConfirmedException", "Your account hasn't been verified yet. Check your email for a confirmation link."),
            ("PasswordResetRequiredException", "Your password needs to be reset. Use \"Forgot password?\" below."),
            ("TooManyRequestsException", "Too many sign-in attempts. Please wait a moment and try again."),
            ("LimitExceededException", "Too many sign-in attempts. Please wait a moment and try again."),
            ("UserLambdaValidationException", "Sign-in is temporarily unavailable. Please try again."),
            ("SomethingNewException", generic),
            (nil, generic),
        ]
        for (type_, message) in table {
            XCTAssertEqual(AuthError.cognito(status: 400, type: type_).userMessage, message, "\(type_ ?? "nil")")
        }
        XCTAssertEqual(AuthError.network("x").userMessage, "Check your connection and try again.")
        XCTAssertEqual(AuthError.missingTokens(challenge: "MFA").userMessage, generic)
        XCTAssertEqual(AuthError.decoding("x").userMessage, generic)
    }

    // MARK: - Sign-out

    private func signedInService() async throws -> AuthService {
        CognitoStub.routes["InitiateAuth"] = .json(200, tokensJSON)
        let service = makeService()
        _ = try await service.signIn(email: email, password: password)
        XCTAssertEqual(KeychainStore(service: keychainService).read(key: "refresh"), refreshToken)
        return service
    }

    func testSignOutRevokesTheRefreshTokenAfterClearingLocalState() async throws {
        let service = try await signedInService()
        CognitoStub.routes["RevokeToken"] = .json(200, "")
        let ks = KeychainStore(service: keychainService)
        nonisolated(unsafe) var keychainAtRevoke: (String?, String?) = ("unset", "unset")
        CognitoStub.onRequest = { target in
            if target == "RevokeToken" { keychainAtRevoke = (ks.read(key: "id"), ks.read(key: "refresh")) }
        }

        let task = await service.signOut()
        XCTAssertNotNil(task, "a signed-in sign-out must revoke")
        await task?.value

        let revokes = CognitoStub.requests.filter { $0.target == "RevokeToken" }
        XCTAssertEqual(revokes.count, 1)
        XCTAssertEqual(revokes.first?.body["Token"] as? String, refreshToken)
        XCTAssertEqual(revokes.first?.body["ClientId"] as? String, VSAConfig.defaultPool.clientId)
        XCTAssertNil(keychainAtRevoke.0, "id token still in the keychain when the revoke was sent")
        XCTAssertNil(keychainAtRevoke.1, "refresh token still in the keychain when the revoke was sent")
        let idAfter = await service.idToken
        let refreshAfter = await service.refreshToken
        XCTAssertNil(idAfter); XCTAssertNil(refreshAfter)
        XCTAssertTrue(logLines.contains("revoke ok"), "\(logLines)")
        assertLogClean()
    }

    func testSignOutOfflineStillClearsAndDoesNotThrow() async throws {
        let service = try await signedInService()
        CognitoStub.routes["RevokeToken"] = .fail(.notConnectedToInternet)
        await service.signOut()?.value
        XCTAssertNil(KeychainStore(service: keychainService).read(key: "id"))
        XCTAssertNil(KeychainStore(service: keychainService).read(key: "refresh"))
        XCTAssertTrue(logLines.contains { $0.hasPrefix("revoke failed") }, "\(logLines)")
        assertLogClean()
    }

    func testSignOutDoesNotWaitOnAHangingRevoke() async throws {
        let service = try await signedInService()
        CognitoStub.routes["RevokeToken"] = .hang
        let started = Date()
        let task = await service.signOut()
        XCTAssertLessThan(Date().timeIntervalSince(started), 3.0, "sign-out waited on the revoke (5 s timeout)")
        XCTAssertNil(KeychainStore(service: keychainService).read(key: "refresh"))
        let refreshAfter = await service.refreshToken
        XCTAssertNil(refreshAfter)
        CognitoStub.release()
        await task?.value
    }

    func testRevokeErrorBodyIsNotLogged() async throws {
        let service = try await signedInService()
        CognitoStub.routes["RevokeToken"] = .json(400,
            #"{"__type":"UnsupportedOperationException","message":"\#(serviceMessage) \#(refreshToken)"}"#)
        await service.signOut()?.value
        assertLogClean()
        XCTAssertTrue(logLines.contains { $0.contains("type=UnsupportedOperationException") }, "\(logLines)")
    }

    func testSignOutWithNoTokensSendsNothing() async {
        let task = await makeService().signOut()
        XCTAssertNil(task)
        XCTAssertTrue(CognitoStub.requests.isEmpty)
    }

    // MARK: - A sign-in that replaces an earlier pair (security review c1 W)

    let secondRefresh = "CANARYSECONDREFRESH-def456"

    private func tokensJSONWith(refresh: String) -> String {
        #"{"AuthenticationResult":{"IdToken":"\#(idToken)2","AccessToken":"\#(accessToken)2","RefreshToken":"\#(refresh)"}}"#
    }

    func testSignInRevokesTheRefreshTokenItReplaces() async throws {
        _ = try await signedInService()                     // session N left behind (cold launch, no sign-out)
        CognitoStub.routes["InitiateAuth"] = .json(200, tokensJSONWith(refresh: secondRefresh))
        CognitoStub.routes["RevokeToken"] = .json(200, "")
        let next = makeService()                            // the app makes a fresh AuthService per sign-in
        _ = try await next.signIn(email: email, password: password)
        await next.lastReplacedRevoke?.value

        let revokes = CognitoStub.requests.filter { $0.target == "RevokeToken" }
        XCTAssertEqual(revokes.map { $0.body["Token"] as? String }, [refreshToken], "the replaced token, once")
        XCTAssertEqual(KeychainStore(service: keychainService).read(key: "refresh"), secondRefresh, "new pair kept")
        let current = await next.refreshToken
        XCTAssertEqual(current, secondRefresh)
        for l in logLines { XCTAssertFalse(l.contains("CANARYSECONDREFRESH"), "log line has the new token: \(l)") }
        assertLogClean()
    }

    func testSignInWithTheSameRefreshTokenRevokesNothing() async throws {
        _ = try await signedInService()
        let next = makeService()
        _ = try await next.signIn(email: email, password: password)   // same tokensJSON → same refresh token
        let pending = await next.lastReplacedRevoke
        XCTAssertNil(pending)
        XCTAssertTrue(CognitoStub.requests.filter { $0.target == "RevokeToken" }.isEmpty)
    }

    func testFirstSignInRevokesNothing() async throws {
        let service = try await signedInService()
        let pending = await service.lastReplacedRevoke
        XCTAssertNil(pending)
        XCTAssertTrue(CognitoStub.requests.filter { $0.target == "RevokeToken" }.isEmpty)
    }

    func testFailedSignInKeepsTheEarlierPairAndRevokesNothing() async throws {
        _ = try await signedInService()
        CognitoStub.routes["InitiateAuth"] = .json(400, #"{"__type":"NotAuthorizedException","message":"x"}"#)
        let next = makeService()
        do { _ = try await next.signIn(email: email, password: "wrong"); XCTFail("expected refusal") } catch {}
        let pending = await next.lastReplacedRevoke
        XCTAssertNil(pending)
        XCTAssertTrue(CognitoStub.requests.filter { $0.target == "RevokeToken" }.isEmpty)
        XCTAssertEqual(KeychainStore(service: keychainService).read(key: "refresh"), refreshToken,
                       "the earlier pair stays until a sign-in replaces it or a sign-out revokes it")
    }

    func testAppSessionSignOutDoesNotAwaitTheRevoke() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let app = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/MeridianMotorsCompanionApp.swift"), encoding: .utf8)
        XCTAssertTrue(app.contains("await AuthService().signOut()\n"))
        XCTAssertFalse(app.contains("AuthService().signOut()?.value"), "sign-out must not wait on the network")
        XCTAssertFalse(app.contains("AuthService().signOut().value"))
    }
}

/// Live check against the real staging Cognito pool (opt-in; skipped by default).
/// Run: `TEST_RUNNER_LIVE_TESTS=1 xcodebuild test … -only-testing:MeridianMotorsCompanionTests/AuthServiceLiveTests`
/// and TEST_RUNNER_LIVE_DEMO_PASSWORD set (or a build whose config carries the demo password).
/// Signs in as the primary demo persona, proves the refresh token works, signs
/// out through `AuthService`, then proves Cognito refuses that refresh token.
/// Only the token family this test created is revoked; other sessions of the
/// persona are untouched.
final class AuthServiceLiveTests: XCTestCase {
    func testSignOutRevokesTheRefreshTokenAtCognito() async throws {
        guard ProcessInfo.processInfo.environment["LIVE_TESTS"] == "1" else {
            throw XCTSkip("live test: set TEST_RUNNER_LIVE_TESTS=1")
        }
        let persona = try XCTUnwrap(VSAConfig.primaryPersona)
        // The build's demo password, or LIVE_DEMO_PASSWORD (from Secrets Manager
        // `cms-staging-demo-user-password`, passed as TEST_RUNNER_LIVE_DEMO_PASSWORD).
        let password = ProcessInfo.processInfo.environment["LIVE_DEMO_PASSWORD"] ?? persona.password
        try XCTSkipIf(password.isEmpty || password.hasPrefix("<"), "no demo password in this build or env")
        var lines: [String] = []
        let lock = NSLock()
        let saved = AuthLog.sink
        AuthLog.sink = { l in lock.lock(); lines.append(l); lock.unlock() }
        defer { AuthLog.sink = saved }

        let service = AuthService(keychainService: "com.aws.meridianmotors.companion.tokens.livetests")
        // If the test stops before its own sign-out, still revoke what it created.
        addTeardownBlock { await service.signOut()?.value }
        _ = try await service.signIn(email: persona.email, password: password)
        let maybeRefresh = await service.refreshToken
        let refresh = try XCTUnwrap(maybeRefresh)

        let before = try await refreshAuth(refresh)
        XCTAssertEqual(before.status, 200, "fresh refresh token should work before sign-out")

        await service.signOut()?.value
        lock.lock(); let logged = lines; lock.unlock()
        for l in logged { XCTAssertFalse(l.contains(persona.email) || l.contains(refresh) || l.contains(password), "log leaked a credential") }
        // Line count only: the lines themselves stay out of the xcresult.
        XCTAssertTrue(logged.contains("revoke ok"), "no 'revoke ok' among \(logged.count) auth log lines")

        let after = try await refreshAuth(refresh)
        XCTAssertEqual(after.status, 400)
        XCTAssertEqual(after.type, "NotAuthorizedException")
    }

    private func refreshAuth(_ token: String) async throws -> (status: Int, type: String?) {
        var req = URLRequest(url: URL(string: "https://cognito-idp.\(VSAConfig.awsRegion).amazonaws.com/")!)
        req.httpMethod = "POST"
        req.setValue("application/x-amz-json-1.1", forHTTPHeaderField: "Content-Type")
        req.setValue("AWSCognitoIdentityProviderService.InitiateAuth", forHTTPHeaderField: "X-Amz-Target")
        req.httpBody = try JSONSerialization.data(withJSONObject: [
            "AuthFlow": "REFRESH_TOKEN_AUTH", "ClientId": VSAConfig.defaultPool.clientId,
            "AuthParameters": ["REFRESH_TOKEN": token],
        ])
        let (data, response) = try await URLSession.shared.data(for: req)
        return ((response as? HTTPURLResponse)?.statusCode ?? -1, CognitoErrorType.parse(data))
    }
}
