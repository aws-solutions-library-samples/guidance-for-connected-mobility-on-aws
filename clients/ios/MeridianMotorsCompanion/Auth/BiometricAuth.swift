import Foundation
import LocalAuthentication
import Security

/// Thin wrapper around LocalAuthentication that powers the "Sign in with
/// Face ID" affordance on SignInView. After a successful password sign-in
/// with *Remember me* on (the default), the email and password are saved
/// (`RememberedCredentials`); on later sign-in screens Face ID or Touch ID
/// unlocks them.
///
/// Design notes
/// ------------
/// - We evaluate with `.deviceOwnerAuthenticationWithBiometrics`: biometrics
///   only, never the device passcode (the saved password's keychain item
///   would refuse a passcode-only context anyway). The fallback button is
///   hidden; a failed match leaves the password fields, which are always
///   shown.
/// - Error surfacing is intentionally soft — if biometric auth fails or
///   isn't available, SignInView falls back to the email/password fields
///   (they're always rendered). No red error text unless the user
///   explicitly tried biometric and the attempt failed for a non-cancel
///   reason.
/// - The remembered password is a keychain item bound to the CURRENT
///   biometry set (`.biometryCurrentSet`): enrolling a new face or finger
///   makes it unreadable, and it is read with the LAContext this enum
///   evaluated, so the user sees one prompt. Sign-out and turning
///   *Remember me* off delete it (`RememberedCredentials`).
enum BiometricAuth {

    /// The biometric flavour available on the current device.
    enum Biometry {
        case faceID
        case touchID
        case opticID
        case none

        var displayName: String {
            switch self {
            case .faceID:   return "Face ID"
            case .touchID:  return "Touch ID"
            case .opticID:  return "Optic ID"
            case .none:     return "Biometrics"
            }
        }

        /// SF Symbol for buttons/banners. `none` falls back to a generic
        /// lock so callers don't crash if they ignore the availability
        /// check — the button just looks generic instead of missing.
        var systemImage: String {
            switch self {
            case .faceID:   return "faceid"
            case .touchID:  return "touchid"
            case .opticID:  return "opticid"
            case .none:     return "lock"
            }
        }
    }

    /// Probe what biometric modality is enrolled on the device. Returns
    /// `.none` when biometrics aren't enrolled, unavailable, or blocked
    /// by policy (e.g. simulator without Face ID simulation).
    static func available() -> Biometry {
        let ctx = LAContext()
        var error: NSError?
        guard ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &error) else {
            return .none
        }
        switch ctx.biometryType {
        case .faceID:   return .faceID
        case .touchID:  return .touchID
        case .opticID:  return .opticID
        @unknown default: return .none
        }
    }

    /// Outcome of a biometric challenge. `.cancelled` is callsite-ignored
    /// (user dismissed the prompt); `.failed(reason)` should be shown.
    enum Result {
        /// The evaluated context. Pass it to `RememberedCredentials.load(using:)`
        /// so the keychain read reuses this check instead of prompting again.
        case success(LAContext)
        case cancelled
        case failed(String)
    }

    /// Prompt the user to confirm identity with Face ID / Touch ID.
    /// The reason string shows as the secondary label under the biometric
    /// prompt; callers should phrase it as a user-facing goal, not a
    /// technical assertion.
    static func authenticate(reason: String) async -> Result {
        let ctx = LAContext()
        // Empty hides the fallback button: this policy has no passcode path.
        ctx.localizedFallbackTitle = ""
        var error: NSError?
        guard ctx.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: &error) else {
            return .failed(error?.localizedDescription ?? "Biometrics unavailable")
        }
        do {
            try await ctx.evaluatePolicy(
                .deviceOwnerAuthenticationWithBiometrics,
                localizedReason: reason
            )
            return .success(ctx)
        } catch let laError as LAError {
            switch laError.code {
            case .userCancel, .systemCancel, .appCancel, .userFallback:
                return .cancelled
            default:
                return .failed(laError.localizedDescription)
            }
        } catch {
            return .failed(error.localizedDescription)
        }
    }
}

/// Where the remembered (email, password) pair lives. A protocol so tests can
/// swap in a fake and check WHEN the pair is saved or cleared.
protocol RememberedCredentialBackend {
    /// Replace any saved pair. Returns false when nothing could be saved
    /// (e.g. no biometry enrolled, so the bound item can't be created).
    @discardableResult
    func save(email: String, password: String) -> Bool
    /// Read the pair with a context that already passed a biometric check.
    /// `.unavailable` deletes what's left: the password item is gone or no
    /// longer readable (the enrolled biometry changed).
    func load(using context: LAContext) -> RememberedCredentialLoad
    /// True when a pair is saved. Never prompts.
    func exists() -> Bool
    func clear()
}

/// Result of reading the saved pair after a biometric check.
enum RememberedCredentialLoad: Equatable {
    case ok(email: String, password: String)
    /// The user dismissed a prompt; the pair is kept.
    case cancelled
    /// Nothing usable is saved (gone, or invalidated by a biometry change);
    /// the backend has deleted what was left.
    case unavailable
    /// A transient failure (e.g. the phone locked between the check and the
    /// read); the pair is kept.
    case failed
}

/// Keychain backend. The email is a plain this-device-only item; the
/// password is a separate item whose access control is `.biometryCurrentSet`
/// (so a newly enrolled face or finger invalidates it) and whose
/// accessibility is when-passcode-set, this device only.
struct KeychainRememberedCredentialBackend: RememberedCredentialBackend {
    static let service = "com.aws.meridianmotors.companion.remember"
    static let emailAccount = "email"
    /// New account name for the biometry-bound password. Builds before
    /// 2026-12-15 stored a plain item under `legacyPasswordAccount`; it is
    /// deleted on every `exists()`/`clear()` and never read.
    static let passwordAccount = "password.biometry-current-set"
    static let legacyPasswordAccount = "password"

    /// The binding. `.biometryAny` would let a face or finger enrolled
    /// later read the password; `.userPresence` would also accept the
    /// passcode. Pinned by `SavedSignInTests`.
    static let accessControlFlags: SecAccessControlCreateFlags = .biometryCurrentSet
    static let accessibility: CFString = kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly

    private var emailStore: KeychainStore { KeychainStore(service: Self.service) }

    static func makeAccessControl() -> SecAccessControl? {
        var error: Unmanaged<CFError>?
        let ac = SecAccessControlCreateWithFlags(nil, accessibility, accessControlFlags, &error)
        _ = error?.takeRetainedValue()
        return ac
    }

    /// The SecItemAdd query for the password item. Carries
    /// `kSecAttrAccessControl` and no `kSecAttrAccessible` (the two conflict;
    /// the accessibility is inside the access control).
    static func passwordAddQuery(password: String, accessControl: SecAccessControl) -> [CFString: Any] {
        [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: passwordAccount,
            kSecValueData: Data(password.utf8),
            kSecAttrAccessControl: accessControl,
        ]
    }

    /// The read after a biometric check: data, one item, and the evaluated
    /// context, so the keychain reuses that check instead of prompting again.
    static func passwordReadQuery(context: LAContext) -> [CFString: Any] {
        var q = passwordItemQuery(account: passwordAccount)
        q[kSecReturnData] = true
        q[kSecMatchLimit] = kSecMatchLimitOne
        q[kSecUseAuthenticationContext] = context
        return q
    }

    /// The no-prompt existence check: a context that may not show UI, so a
    /// present ACL item answers `errSecInteractionNotAllowed` instead of
    /// prompting. No data is requested.
    static func passwordExistsQuery() -> [CFString: Any] {
        let ctx = LAContext()
        ctx.interactionNotAllowed = true
        var q = passwordItemQuery(account: passwordAccount)
        q[kSecUseAuthenticationContext] = ctx
        return q
    }

    /// Statuses that mean "present" for `passwordExistsQuery()`.
    static func existsStatusMeansPresent(_ status: OSStatus) -> Bool {
        status == errSecSuccess || status == errSecInteractionNotAllowed
    }

    /// Statuses after which the saved pair is unusable and is deleted.
    /// `errSecAuthFailed` is what an item invalidated by a biometry change
    /// returns; anything else (lock, cancel) keeps the pair.
    static func loadStatusMeansUnusable(_ status: OSStatus) -> Bool {
        status == errSecItemNotFound || status == errSecAuthFailed
    }

    private static func passwordItemQuery(account: String) -> [CFString: Any] {
        [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: account,
        ]
    }

    @discardableResult
    func save(email: String, password: String) -> Bool {
        clear()
        guard let ac = Self.makeAccessControl() else { return false }
        let status = SecItemAdd(Self.passwordAddQuery(password: password, accessControl: ac) as CFDictionary, nil)
        guard status == errSecSuccess else {
            NSLog("🔐 AUTH: remembered sign-in not saved (status=\(status))")
            return false
        }
        emailStore.write(key: Self.emailAccount, value: email)
        return true
    }

    func load(using context: LAContext) -> RememberedCredentialLoad {
        var item: CFTypeRef?
        let status = SecItemCopyMatching(Self.passwordReadQuery(context: context) as CFDictionary, &item)
        if status == errSecUserCanceled { return .cancelled }
        if status != errSecSuccess {
            if Self.loadStatusMeansUnusable(status) {
                NSLog("🔐 AUTH: remembered sign-in unusable (status=\(status)); cleared")
                clear()
                return .unavailable
            }
            NSLog("🔐 AUTH: remembered sign-in read failed (status=\(status)); kept")
            return .failed
        }
        guard let data = item as? Data,
              let password = String(data: data, encoding: .utf8), !password.isEmpty,
              let email = emailStore.read(key: Self.emailAccount), !email.isEmpty else {
            NSLog("🔐 AUTH: remembered sign-in incomplete; cleared")
            clear()
            return .unavailable
        }
        return .ok(email: email, password: password)
    }

    /// Also the migration step for installs from before 2026-12-15: deletes
    /// the old plain password item, and an email left without a password.
    /// Runs on every sign-in screen appearance (`probeBiometric`).
    func exists() -> Bool {
        SecItemDelete(Self.passwordItemQuery(account: Self.legacyPasswordAccount) as CFDictionary)
        let present = Self.existsStatusMeansPresent(
            SecItemCopyMatching(Self.passwordExistsQuery() as CFDictionary, nil))
        guard present else {
            emailStore.delete(key: Self.emailAccount)
            return false
        }
        guard let email = emailStore.read(key: Self.emailAccount), !email.isEmpty else { return false }
        return true
    }

    func clear() {
        emailStore.delete(key: Self.emailAccount)
        SecItemDelete(Self.passwordItemQuery(account: Self.passwordAccount) as CFDictionary)
        SecItemDelete(Self.passwordItemQuery(account: Self.legacyPasswordAccount) as CFDictionary)
    }
}

/// The *Remember me* pair that powers "Sign in with Face ID". One pair per
/// device; no multi-account remember-me.
///
/// Lifetime (CMS issue `2026-12-15-ios-saved-sign-in-outlives-sign-out`):
/// saved after a successful password sign-in with *Remember me* on; deleted
/// on sign-out (`AppSession.signOut()`), when *Remember me* is turned off,
/// and after a sign-in with *Remember me* off. Enrolling a new face or
/// finger makes the password unreadable (see the keychain backend).
enum RememberedCredentials {
    /// Swapped by tests. Production code never assigns it.
    static var backend: RememberedCredentialBackend = KeychainRememberedCredentialBackend()

    static func load(using context: LAContext) -> RememberedCredentialLoad {
        backend.load(using: context)
    }

    /// Cheap enough for onAppear; never shows a biometric prompt.
    static var hasAny: Bool { backend.exists() }

    static func clear() { backend.clear() }

    /// Call after every successful password sign-in: save the pair when
    /// *Remember me* is on, otherwise delete any pair saved earlier.
    static func recordSignIn(rememberMe: Bool, email: String, password: String) {
        if rememberMe {
            backend.save(email: email, password: password)
        } else {
            backend.clear()
        }
    }

    /// Call when a sign-in with the saved pair fails. Deletes the pair when
    /// the server refused it (so the next tap doesn't fail the same way);
    /// keeps it on a network or other error. Returns true when it deleted.
    @discardableResult
    static func savedPairSignInFailed(_ error: Error) -> Bool {
        guard (error as? AuthError)?.rejectsCredentials == true else { return false }
        backend.clear()
        return true
    }

    /// Call when the *Remember me* toggle changes. Off deletes the saved pair
    /// at once, so the next person at the sign-in screen can't use Face ID
    /// with it.
    static func rememberMeChanged(to isOn: Bool) {
        if !isOn { backend.clear() }
    }
}
