import LocalAuthentication
import Security
import XCTest
@testable import MeridianMotorsCompanion

/// The saved *Remember me* sign-in (CMS issue
/// `2026-12-15-ios-saved-sign-in-outlives-sign-out`): deleted on sign-out and when
/// *Remember me* is off, and the password item is bound to the current biometry set.
@MainActor
final class SavedSignInTests: XCTestCase {

    /// Records every call so a test can check when the pair is saved or cleared.
    final class FakeBackend: RememberedCredentialBackend {
        var saved: (email: String, password: String)?
        var saveCalls = 0
        var clearCalls = 0

        @discardableResult
        func save(email: String, password: String) -> Bool {
            saveCalls += 1
            saved = (email, password)
            return true
        }
        func load(using context: LAContext) -> RememberedCredentialLoad {
            saved.map { .ok(email: $0.email, password: $0.password) } ?? .unavailable
        }
        func exists() -> Bool { saved != nil }
        func clear() {
            clearCalls += 1
            saved = nil
        }
    }

    private var original: RememberedCredentialBackend!
    private var fake: FakeBackend!

    override func setUp() async throws {
        original = RememberedCredentials.backend
        fake = FakeBackend()
        RememberedCredentials.backend = fake
    }

    override func tearDown() async throws {
        RememberedCredentials.backend = original
    }

    // MARK: - Fix 1: cleared on sign-out and on Remember me off

    func testSignOutDeletesTheSavedSignIn() async {
        fake.save(email: "a@example.com", password: "pw-1")
        let session = AppSession()
        session.authState = .signedIn(idToken: "test-token", email: "a@example.com")
        await session.signOut()
        XCTAssertFalse(RememberedCredentials.hasAny, "the saved sign-in survived sign-out")
        XCTAssertGreaterThanOrEqual(fake.clearCalls, 1)
        XCTAssertEqual(session.authState, .signedOut)
    }

    func testSignInWithRememberMeOffDeletesAnEarlierPair() {
        fake.save(email: "a@example.com", password: "pw-1")
        RememberedCredentials.recordSignIn(rememberMe: false, email: "b@example.com", password: "pw-2")
        XCTAssertNil(fake.saved, "Remember me off kept the earlier pair")
        XCTAssertEqual(fake.saveCalls, 1, "Remember me off must not save")
    }

    func testSignInWithRememberMeOnSavesThePair() {
        RememberedCredentials.recordSignIn(rememberMe: true, email: "b@example.com", password: "pw-2")
        XCTAssertEqual(fake.saved?.email, "b@example.com")
        XCTAssertEqual(fake.saved?.password, "pw-2")
        XCTAssertEqual(fake.clearCalls, 0)
    }

    func testTurningRememberMeOffDeletesAtOnce() {
        fake.save(email: "a@example.com", password: "pw-1")
        RememberedCredentials.rememberMeChanged(to: false)
        XCTAssertFalse(RememberedCredentials.hasAny)
    }

    func testTurningRememberMeOnKeepsThePair() {
        fake.save(email: "a@example.com", password: "pw-1")
        RememberedCredentials.rememberMeChanged(to: true)
        XCTAssertTrue(RememberedCredentials.hasAny)
        XCTAssertEqual(fake.clearCalls, 0)
    }

    /// The view is the only caller of the two hooks; a view edit that drops either one
    /// brings the bug back without failing the behaviour tests above.
    func testSignInViewCallsBothHooks() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("MeridianMotorsCompanion/Views/SignInView.swift")
        let src = try String(contentsOf: url, encoding: .utf8)
        XCTAssertTrue(src.contains("RememberedCredentials.recordSignIn(rememberMe: rememberMe,"),
                      "signIn() must hand the Remember me choice to recordSignIn")
        XCTAssertTrue(src.contains(".onChange(of: rememberMe)"), "the toggle must be observed")
        XCTAssertTrue(src.contains("RememberedCredentials.rememberMeChanged(to: isOn)"),
                      "turning Remember me off must delete the saved pair")
        XCTAssertTrue(src.contains("RememberedCredentials.savedPairSignInFailed(error)"),
                      "a Face ID sign-in the server refuses must delete the saved pair")
        XCTAssertFalse(src.contains("RememberedCredentials.save("),
                       "the view must not save around recordSignIn")
    }

    // MARK: - Fix 2: bound to the current biometry set

    func testPasswordIsBoundToTheCurrentBiometrySet() {
        XCTAssertEqual(KeychainRememberedCredentialBackend.accessControlFlags, .biometryCurrentSet,
                       ".biometryAny lets a later-enrolled face read it; .userPresence accepts the passcode")
        XCTAssertEqual(KeychainRememberedCredentialBackend.accessibility as String,
                       kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly as String)
    }

    func testPasswordAddQueryCarriesTheAccessControl() throws {
        let ac = try XCTUnwrap(KeychainRememberedCredentialBackend.makeAccessControl())
        let q = KeychainRememberedCredentialBackend.passwordAddQuery(password: "pw", accessControl: ac)
        let got = try XCTUnwrap(q[kSecAttrAccessControl])
        XCTAssertTrue(CFEqual(got as CFTypeRef, ac), "the add query must carry the access control")
        XCTAssertNil(q[kSecAttrAccessible], "kSecAttrAccessible conflicts with kSecAttrAccessControl")
        XCTAssertEqual(q[kSecAttrAccount] as? String, KeychainRememberedCredentialBackend.passwordAccount)
        XCTAssertNotEqual(KeychainRememberedCredentialBackend.passwordAccount,
                          KeychainRememberedCredentialBackend.legacyPasswordAccount,
                          "the bound item must not share the pre-fix plain item's account")
    }

    /// Constraint markers in a SecAccessControl's description (checked with
    /// SecAccessControlCreateWithFlags on 2026-12-15): `.biometryCurrentSet` prints
    /// `od(cbio(pbioc()pbioh()))` (pbioh = the enrolled set's hash), `.biometryAny`
    /// `od(cbio(pbioc()))`, `.userPresence` `od(cpo(DeviceOwnerAuthentication))`, and a
    /// plain item's default `cku;dacl(true)`. `akpu` = when-passcode-set, this device only.
    static func assertCurrentSetBound(_ ac: AnyObject, _ what: String,
                                      file: StaticString = #filePath, line: UInt = #line) {
        let desc = String(describing: ac)
        XCTAssertTrue(desc.contains("cbio("), "\(what): no biometry constraint in \(desc)", file: file, line: line)
        XCTAssertTrue(desc.contains("pbioh("), "\(what): not bound to the current set: \(desc)", file: file, line: line)
        XCTAssertTrue(desc.hasPrefix("<SecAccessControlRef: akpu;"),
                      "\(what): expected when-passcode-set accessibility, got \(desc)", file: file, line: line)
    }

    /// Catches a makeAccessControl() that ignores `accessControlFlags` or the accessibility.
    func testBuiltAccessControlIsTheCurrentSetConstraint() throws {
        let ac = try XCTUnwrap(KeychainRememberedCredentialBackend.makeAccessControl())
        Self.assertCurrentSetBound(ac, "makeAccessControl()")
    }

    /// Against the real keychain: the item save() writes carries the current-set access
    /// control, and the pre-fix plain item is deleted. (The simulator's keychain doesn't
    /// enforce biometric ACLs on reads, so this checks the stored attribute, not a denied
    /// read; a device enforces it.)
    func testRealKeychainStoresTheBoundItemAndDropsTheLegacyOne() throws {
        let real = KeychainRememberedCredentialBackend()
        let legacy = KeychainStore(service: KeychainRememberedCredentialBackend.service)
        legacy.write(key: KeychainRememberedCredentialBackend.legacyPasswordAccount, value: "old-plain")
        defer { real.clear() }

        XCTAssertTrue(real.save(email: "a@example.com", password: "pw-real"), "save failed")

        let q: [CFString: Any] = [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: KeychainRememberedCredentialBackend.service,
            kSecAttrAccount: KeychainRememberedCredentialBackend.passwordAccount,
            kSecReturnAttributes: true,
            kSecMatchLimit: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        XCTAssertEqual(SecItemCopyMatching(q as CFDictionary, &item), errSecSuccess)
        let attrs = try XCTUnwrap(item as? [String: Any])
        let ac = try XCTUnwrap(attrs[kSecAttrAccessControl as String] as AnyObject?,
                               "stored password item has no access control")
        Self.assertCurrentSetBound(ac, "stored password item")

        XCTAssertNil(legacy.read(key: KeychainRememberedCredentialBackend.legacyPasswordAccount),
                     "the pre-fix plain password item survived a save")
        XCTAssertTrue(real.exists())
        real.clear()
        XCTAssertFalse(real.exists())
        XCTAssertNil(legacy.read(key: KeychainRememberedCredentialBackend.emailAccount))
    }

    // MARK: - Review cycle 1

    /// W1: an upgraded install whose owner never signs out or saves again still loses the
    /// pre-fix plain password, on the next sign-in screen appearance (`exists()`).
    func testExistsDeletesThePreFixPlainPair() {
        let real = KeychainRememberedCredentialBackend()
        real.clear()
        let store = KeychainStore(service: KeychainRememberedCredentialBackend.service)
        store.write(key: KeychainRememberedCredentialBackend.emailAccount, value: "old@example.com")
        store.write(key: KeychainRememberedCredentialBackend.legacyPasswordAccount, value: "old-plain")
        defer { real.clear() }

        XCTAssertFalse(real.exists(), "a pre-fix plain pair must not offer Face ID")
        XCTAssertNil(store.read(key: KeychainRememberedCredentialBackend.legacyPasswordAccount),
                     "the pre-fix plain password survived exists()")
        XCTAssertNil(store.read(key: KeychainRememberedCredentialBackend.emailAccount),
                     "an email left without a password survived exists()")
    }

    func testReadQueryReusesTheEvaluatedContext() throws {
        let ctx = LAContext()
        let q = KeychainRememberedCredentialBackend.passwordReadQuery(context: ctx)
        let got = try XCTUnwrap(q[kSecUseAuthenticationContext] as? LAContext)
        XCTAssertTrue(got === ctx, "the read must use the context that passed the check (one prompt)")
        XCTAssertEqual(q[kSecReturnData] as? Bool, true)
        XCTAssertEqual(q[kSecAttrAccount] as? String, KeychainRememberedCredentialBackend.passwordAccount)
    }

    func testExistenceCheckNeverPrompts() throws {
        let q = KeychainRememberedCredentialBackend.passwordExistsQuery()
        let ctx = try XCTUnwrap(q[kSecUseAuthenticationContext] as? LAContext)
        XCTAssertTrue(ctx.interactionNotAllowed, "the existence check must not show a prompt")
        XCTAssertNil(q[kSecReturnData], "the existence check must not request the password")
        XCTAssertTrue(KeychainRememberedCredentialBackend.existsStatusMeansPresent(errSecInteractionNotAllowed),
                      "a bound item answers errSecInteractionNotAllowed when present")
        XCTAssertTrue(KeychainRememberedCredentialBackend.existsStatusMeansPresent(errSecSuccess))
        XCTAssertFalse(KeychainRememberedCredentialBackend.existsStatusMeansPresent(errSecItemNotFound))
    }

    func testOnlyGoneOrInvalidatedReadsDeleteThePair() {
        let unusable = KeychainRememberedCredentialBackend.loadStatusMeansUnusable
        XCTAssertTrue(unusable(errSecItemNotFound))
        XCTAssertTrue(unusable(errSecAuthFailed), "biometry changed: the bound item answers errSecAuthFailed")
        XCTAssertFalse(unusable(errSecInteractionNotAllowed), "a lock between check and read keeps the pair")
        XCTAssertFalse(unusable(errSecUserCanceled))
    }

    func testServerRefusalOfTheSavedPairDeletesIt() {
        fake.save(email: "a@example.com", password: "changed-since")
        let refused = AuthError.cognito(status: 400, type: "NotAuthorizedException")
        XCTAssertTrue(RememberedCredentials.savedPairSignInFailed(refused))
        XCTAssertNil(fake.saved)
    }

    func testNetworkErrorKeepsTheSavedPair() {
        fake.save(email: "a@example.com", password: "pw-1")
        XCTAssertFalse(RememberedCredentials.savedPairSignInFailed(AuthError.network("offline")))
        XCTAssertFalse(RememberedCredentials.savedPairSignInFailed(
            AuthError.cognito(status: 400, type: "TooManyRequestsException")))
        XCTAssertNotNil(fake.saved)
    }
}
