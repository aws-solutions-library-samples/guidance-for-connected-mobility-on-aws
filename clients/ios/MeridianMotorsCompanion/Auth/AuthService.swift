import Foundation

/// Minimal Cognito auth over URLSession using USER_PASSWORD_AUTH.
/// No SRP, no big-int math — one HTTPS POST per sign-in.
/// Password travels over TLS; acceptable for our demo use case.
///
/// Logging: everything goes through `AuthLog`, and only non-identifying
/// facts are written (target, HTTP status, Cognito `__type`, challenge
/// name, lengths). Never the email, password, a token, a `Session`, or a
/// response/error body (CMS issue
/// 2026-12-16-ios-auth-logs-identifiers-and-sign-out-keeps-refresh-token).
actor AuthService {
    static let tokenKeychainService = "com.aws.meridianmotors.companion.tokens"
    /// Revocation is best-effort and runs after local state is cleared. This
    /// is URLRequest's idle timeout (no bytes for 5 s), not a total deadline;
    /// nothing waits on the request either way.
    static let revokeTimeout: TimeInterval = 5

    private let pool: VSAConfig.TenantPool
    private let keychain: KeychainStore
    private let urlSession: URLSession

    private(set) var idToken: String?
    private(set) var refreshToken: String?

    init(pool: VSAConfig.TenantPool = VSAConfig.defaultPool,
         keychainService: String = AuthService.tokenKeychainService,
         urlSession: URLSession = .shared) {
        self.pool = pool
        self.keychain = KeychainStore(service: keychainService)
        self.urlSession = urlSession
        if let id = keychain.read(key: "id"), let r = keychain.read(key: "refresh") {
            self.idToken = id
            self.refreshToken = r
        }
    }

    func currentIdToken() -> String? { idToken }

    func signIn(email: String, password: String) async throws -> String {
        AuthLog.write("signIn start pool=\(pool.userPoolId)")
        let body: [String: Any] = [
            "AuthFlow": "USER_PASSWORD_AUTH",
            "ClientId": pool.clientId,
            "AuthParameters": [
                "USERNAME": email,
                "PASSWORD": password,
            ],
        ]
        let respond = try await cognitoCall(
            target: "AWSCognitoIdentityProviderService.InitiateAuth",
            body: body
        )
        guard let auth = respond["AuthenticationResult"] as? [String: Any],
              let id = auth["IdToken"] as? String,
              let refresh = auth["RefreshToken"] as? String,
              auth["AccessToken"] is String else {
            // A challenge (NEW_PASSWORD_REQUIRED, MFA, ...) or a partial
            // result. Its Session and any tokens stay out of the log and
            // out of the error: only the challenge name, a fixed Cognito
            // enum value, is kept.
            let challenge = CognitoErrorType.sanitize(respond["ChallengeName"] as? String)
            AuthLog.write("signIn no tokens challenge=\(challenge ?? "none")")
            throw AuthError.missingTokens(challenge: challenge)
        }
        AuthLog.write("signIn success")
        // The app never resumes a session from the keychain, so a pair still
        // stored here belongs to an earlier session that wasn't signed out
        // (cold launch, crash, a kill during sign-out). Replacing it would
        // leave that refresh token valid at Cognito; revoke it, best-effort.
        let previous = keychain.read(key: "refresh")
        self.idToken = id
        self.refreshToken = refresh
        keychain.write(key: "id", value: id)
        keychain.write(key: "refresh", value: refresh)
        if let previous, !previous.isEmpty, previous != refresh {
            lastReplacedRevoke = startRevoke(previous)
        }
        return id
    }

    /// The background revoke of the pair a sign-in replaced, for tests.
    private(set) var lastReplacedRevoke: Task<Void, Never>?

    /// Signs out this phone. Local state goes first, so sign-out works
    /// offline and a kill inside this method can't leave tokens behind (a kill
    /// earlier in `AppSession.signOut()` can; the next sign-in revokes that
    /// pair when it replaces it). Then the
    /// refresh token is revoked at Cognito (`RevokeToken`, which also
    /// invalidates the access tokens it issued) in a detached, best-effort
    /// task: failures are logged by code only and never surface. The task
    /// is returned so tests can await it; the app doesn't wait on it.
    ///
    /// `RevokeToken`, not `GlobalSignOut`: it needs only the refresh token
    /// we already store (GlobalSignOut needs the access token, which this
    /// app never keeps), and it ends only this phone's session, where
    /// GlobalSignOut would also sign the shared demo accounts out of every
    /// other phone and the web console.
    @discardableResult
    func signOut() -> Task<Void, Never>? {
        let refresh = refreshToken
        idToken = nil; refreshToken = nil
        keychain.delete(key: "id"); keychain.delete(key: "refresh")
        guard let refresh, !refresh.isEmpty else { return nil }
        return startRevoke(refresh)
    }

    // MARK: - Internals

    private func startRevoke(_ refresh: String) -> Task<Void, Never> {
        let clientId = pool.clientId
        let session = urlSession
        return Task.detached {
            await AuthService.revoke(refreshToken: refresh, clientId: clientId, urlSession: session)
        }
    }

    private static func revoke(refreshToken: String, clientId: String, urlSession: URLSession) async {
        do {
            _ = try await cognitoCall(
                target: "AWSCognitoIdentityProviderService.RevokeToken",
                body: ["Token": refreshToken, "ClientId": clientId],
                urlSession: urlSession,
                timeout: revokeTimeout
            )
            AuthLog.write("revoke ok")
        } catch {
            AuthLog.write("revoke failed \(AuthLog.describe(error))")
        }
    }

    private func cognitoCall(target: String, body: [String: Any]) async throws -> [String: Any] {
        try await Self.cognitoCall(target: target, body: body, urlSession: urlSession, timeout: nil)
    }

    private static func cognitoCall(target: String, body: [String: Any],
                                    urlSession: URLSession, timeout: TimeInterval?) async throws -> [String: Any] {
        let url = URL(string: "https://cognito-idp.\(VSAConfig.awsRegion).amazonaws.com/")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/x-amz-json-1.1", forHTTPHeaderField: "Content-Type")
        req.setValue(target, forHTTPHeaderField: "X-Amz-Target")
        if let timeout { req.timeoutInterval = timeout }
        req.httpBody = try JSONSerialization.data(withJSONObject: body)

        let (data, response) = try await urlSession.data(for: req)
        guard let http = response as? HTTPURLResponse else { throw AuthError.network("not HTTP") }
        let shortTarget = target.split(separator: ".").last.map(String.init) ?? target
        if !(200..<300).contains(http.statusCode) {
            let type_ = CognitoErrorType.parse(data)
            AuthLog.write("Cognito \(shortTarget) -> HTTP \(http.statusCode) type=\(type_ ?? "unknown")")
            throw AuthError.cognito(status: http.statusCode, type: type_)
        }
        // RevokeToken answers 200 with an empty body.
        if data.isEmpty { return [:] }
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw AuthError.decoding("not a JSON object")
        }
        return json
    }
}

/// The one place auth code logs. Tests swap `sink` to capture lines.
enum AuthLog {
    nonisolated(unsafe) static var sink: (String) -> Void = { NSLog("🔐 AUTH: %@", $0) }

    static func write(_ line: String) { sink(line) }

    /// A log-safe description of any error: the AuthError case and its
    /// non-identifying fields, or the error's domain and code.
    static func describe(_ error: Error) -> String {
        if let auth = error as? AuthError { return auth.logSummary }
        let ns = error as NSError
        return "\(ns.domain) \(ns.code)"
    }
}

/// Cognito error bodies are `{"__type": "...", "message": "..."}`. Only the
/// `__type` is kept: the message can echo the username or other request
/// values.
enum CognitoErrorType {
    static func parse(_ data: Data) -> String? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return sanitize(json["__type"] as? String)
    }

    /// Cognito types and challenge names are short identifiers; anything
    /// else is dropped rather than logged.
    static func sanitize(_ value: String?) -> String? {
        guard let value, !value.isEmpty, value.count <= 64 else { return nil }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.#:")
        guard value.unicodeScalars.allSatisfy(allowed.contains) else { return nil }
        // "com.amazonaws...#NotAuthorizedException" → "NotAuthorizedException"
        return value.split(separator: "#").last.map(String.init)
    }
}

enum AuthError: Error, LocalizedError {
    case network(String)
    /// `type` is Cognito's `__type` (e.g. "NotAuthorizedException"); the
    /// body's message is never kept.
    case cognito(status: Int, type: String?)
    /// No tokens in a 200 answer; `challenge` is Cognito's `ChallengeName`.
    case missingTokens(challenge: String?)
    case decoding(String)

    var errorDescription: String? { logSummary }

    /// Non-identifying summary, safe for logs and `String(describing:)`.
    var logSummary: String {
        switch self {
        case .network(let m): return "Network: \(m)"
        case .cognito(let s, let t): return "Cognito \(s): \(t ?? "unknown")"
        case .missingTokens(let c): return "Missing tokens: challenge=\(c ?? "none")"
        case .decoding(let m): return "Decode: \(m)"
        }
    }

    /// True when Cognito refused the email/password pair itself (wrong or
    /// changed password, no such user, reset required, or too many attempts,
    /// which Cognito also reports as NotAuthorizedException). A saved
    /// Remember-me pair that gets this answer is deleted; the user types the
    /// password once to save it again.
    var rejectsCredentials: Bool {
        guard case .cognito(_, let type_?) = self else { return false }
        return ["NotAuthorizedException", "UserNotFoundException",
                "PasswordResetRequiredException"].contains(type_)
    }

    /// Human-readable message suitable for showing directly to the user.
    /// Maps known Cognito `__type` values to plain-English copy; falls back
    /// to a generic message for anything unexpected.
    var userMessage: String {
        switch self {
        case .network:
            return "Check your connection and try again."
        case .cognito(_, let type_):
            switch type_ {
            case "NotAuthorizedException":
                return "The email or password you entered doesn't match our records."
            case "UserNotFoundException":
                // Return the same copy as wrong-password — don't confirm whether the account exists.
                return "The email or password you entered doesn't match our records."
            case "UserNotConfirmedException":
                return "Your account hasn't been verified yet. Check your email for a confirmation link."
            case "PasswordResetRequiredException":
                return "Your password needs to be reset. Use \"Forgot password?\" below."
            case "TooManyRequestsException", "LimitExceededException":
                return "Too many sign-in attempts. Please wait a moment and try again."
            case "UserLambdaValidationException":
                return "Sign-in is temporarily unavailable. Please try again."
            default:
                return "Something went wrong. Please try again."
            }
        case .missingTokens, .decoding:
            return "Something went wrong. Please try again."
        }
    }
}

extension AuthError: CustomStringConvertible, CustomDebugStringConvertible {
    var description: String { logSummary }
    var debugDescription: String { logSummary }
}
