import UIKit
import UserNotifications
import os.log

// MARK: - AppDelegate
//
// Bridges SwiftUI's App lifecycle to UIApplicationDelegate for APNs callbacks.
// Wired into MeridianMotorsCompanionApp via `@UIApplicationDelegateAdaptor(AppDelegate.self)`.
//
// Task 3.1 (WAVE A): Scaffold — log-only bodies + breadcrumbs on AppSession.
// Task 3.4 (WAVE B, CONTRACT-COUPLED): Full behavioural wiring.
//
// ## Accept criteria (Task 3.4)
// 1. didRegisterForRemoteNotificationsWithDeviceToken — converts Data → hex, calls
//    VSAClient.registerDevice LIVE (Task 3.2 outcome: TOKEN_RECEIVED_ONLY_WITH_ENTITLEMENT).
// 2. didReceiveRemoteNotification (silent push, content-available == 1) — calls
//    BadgeService.refresh() and calls completionHandler(.newData) within ~30s.
// 3. willPresent (foreground) — presents banner ONLY when the notification's category
//    matches an ENABLED NotificationConsentService category (defence-in-depth mirror of
//    AVX core's server-side broker gate). Category-disabled: completionHandler([]).
// 4. didReceive (tap) — extracts finding_id from userInfo, calls
//    AVXDeepLinkRouter.shared.open(findingId:) to route into the AVX Cards tab.
//
// ## Platform string for registerDevice
// "apns-staging" (Debug/Staging.xcconfig: APS_ENVIRONMENT=development) or
// "apns-prod"    (Release/Release.xcconfig: APS_ENVIRONMENT=production).
// The "apns-" prefix is REQUIRED by the AVX core OpenAPI contract (enforced by
// VSAClientTests.test_registerDevice_body_shape_matches_contract).

private let apnsLog = OSLog(subsystem: "com.aws.meridianmotors.companion", category: "APNs")

// MARK: - ApnsClientProtocol
//
// Thin protocol over VSAClient's registerDevice / deregisterDevice methods.
// Allows AppDelegateTests to inject a stub without a URLSession.
protocol ApnsClientProtocol: AnyObject {
    func registerDevice(
        token: Data,
        perCategoryConsent: VSAClient.RegisterDeviceCategoryConsent,
        platform: String
    ) async throws -> VSAClient.RegisterDeviceResponse

    func deregisterDevice(token: Data) async throws -> VSAClient.DeregisterDeviceResponse
}

extension VSAClient: ApnsClientProtocol {}

// MARK: - PushDeregistrar
//
// Protocol so AppSession can call deregisterOnSignOut without a direct
// AppDelegate reference.  AppDelegate conforms; tests inject a lightweight stub.
// The property on AppSession is `weak` so the reference does not create a
// retain cycle between the App's root session and the AppDelegate.
protocol PushDeregistrar: AnyObject {
    @MainActor func deregisterOnSignOut() async
}

// MARK: - RemoteNotificationRegistrar
//
// Thin protocol over UIApplication.registerForRemoteNotifications() so unit tests
// can inject a stub and avoid calling the real UIKit method (which requires a running
// app with APNs entitlement).
protocol RemoteNotificationRegistrar {
    @MainActor func registerForRemoteNotifications()
}

extension UIApplication: RemoteNotificationRegistrar {}

final class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {

    // MARK: - Dependencies (injectable for tests)

    /// VSAClient used for registerDevice / deregisterDevice. Defaults to `nil`; populated by
    /// `configure(client:consentService:badgeService:router:)` after the App
    /// creates its `VSAClient` instance. When nil (unit-test path), calls are
    /// skipped.
    var vsaClient: ApnsClientProtocol?

    /// Latest raw APNs device token from `didRegisterForRemoteNotificationsWithDeviceToken`.
    /// Written on the main thread (UIApplicationDelegate guarantee); read from
    /// `deregisterOnSignOut` which is `@MainActor`, so no data race.
    /// Cleared by `deregisterOnSignOut` after the deregister call and by
    /// `clearClientOnSignOut` as a defence-in-depth fallback.
    var latestToken: Data?

    /// NotificationConsentService — per-category consent gate for willPresent.
    var consentService: NotificationConsentService = .shared

    /// BadgeService — called on silent push.
    var badgeService: BadgeService = .shared

    /// AVXDeepLinkRouter — receives finding_id on notification tap.
    var router: AVXDeepLinkRouter = .shared

    // MARK: - Application lifecycle

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
    ) -> Bool {
        // Register as the UNUserNotificationCenter delegate so willPresent/didReceive
        // fire on this object. Must be set before the app finishes launching to avoid
        // a window where notifications arrive without a delegate set.
        UNUserNotificationCenter.current().delegate = self
        os_log("🔔 APNs: application didFinishLaunching — delegate set", log: apnsLog, type: .info)
        return true
    }

    // MARK: - Remote notification registration

    /// Called when `UIApplication.shared.registerForRemoteNotifications()` succeeds.
    ///
    /// Task 3.2 outcome: TOKEN_RECEIVED_ONLY_WITH_ENTITLEMENT — a synthetic Simulator
    /// token IS delivered (~230ms) when the aps-environment entitlement is present.
    /// This handler therefore takes the LIVE path: converts Data → hex and calls
    /// VSAClient.registerDevice. The fallback (nil vsaClient) is exercised only in
    /// unit tests where no real URLSession is wired.
    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        // Convert the opaque Data to a hex string.
        // Per Apple docs, the token's length is variable — do NOT hard-code a size.
        let tokenHex = deviceToken.map { String(format: "%02.2hhx", $0) }.joined()
        // SECURITY (security review Cycle 2, Warning): the token is logged at
        // `%{private}s`, NOT `%{public}s`. `os_log`'s default redaction is disabled by
        // `%{public}`, which would place the device token in the unified log in the clear
        // on a Release-reachable path — readable via sysdiagnose, MDM log collection, or
        // the device console. The byte count is logged publicly instead so the handler
        // stays debuggable without emitting the identifier itself.
        // Guarded by `test_device_token_is_never_logged_at_public_privacy`.
        os_log(
            "🔔 APNs: didRegisterForRemoteNotificationsWithDeviceToken — tokenBytes=%{public}d token=%{private}s",
            log: apnsLog,
            type: .info,
            deviceToken.count,
            tokenHex
        )

        // Keep the latest token so deregisterOnSignOut() can send it on sign-out.
        // Store here (before the guard) so the token is available even on the first
        // registration when vsaClient may not yet be configured.
        latestToken = deviceToken

        guard let client = vsaClient else {
            os_log(
                "🔔 APNs: didRegisterForRemoteNotificationsWithDeviceToken — vsaClient not configured, skipping registerDevice",
                log: apnsLog, type: .info
            )
            return
        }

        // Build per-category consent for the register-device body.
        let consent = VSAClient.RegisterDeviceCategoryConsent(
            safety:   consentService.safetyEnabled,
            coverage: consentService.coverageEnabled,
            service:  consentService.serviceEnabled
        )

        // Platform is "apns-{stage}". APS_ENVIRONMENT build setting drives the
        // stage portion: "development" → "staging"; "production" → "prod".
        let apsEnv = Bundle.main.object(forInfoDictionaryKey: "APS_ENVIRONMENT") as? String ?? "development"
        let stage = apsEnv == "production" ? "prod" : "staging"
        let platform = "apns-\(stage)"

        Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let response = try await client.registerDevice(
                    token: deviceToken,
                    perCategoryConsent: consent,
                    platform: platform
                )
                os_log(
                    "🔔 APNs: registerDevice succeeded — platform=%{public}s success=%{public}s",
                    log: apnsLog, type: .info,
                    platform,
                    response.success ? "true" : "false"
                )
            } catch {
                os_log(
                    "🔔 APNs: registerDevice failed — error=%{public}s",
                    log: apnsLog, type: .error,
                    error.localizedDescription
                )
            }
        }
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        // Reachable on Simulator when aps-environment entitlement is absent
        // (Task 3.2 Variant B outcome: "no valid aps-environment entitlement string found").
        os_log(
            "🔔 APNs: didFailToRegisterForRemoteNotificationsWithError — error=%{public}s",
            log: apnsLog,
            type: .error,
            error.localizedDescription
        )
        // No retry logic here — the Simulator returns this deterministically when
        // the entitlement is absent. Task 3.2 records both paths empirically.
    }

    // MARK: - Silent push (background fetch)

    /// Called on `content-available == 1` (silent push).
    ///
    /// iOS background-execution budget: ~30 seconds (Apple docs; cited in tech.md §(d)).
    /// This method MUST call completionHandler before that window closes.
    ///
    /// Accept #2: Calls BadgeService.refresh(ownerId:) then completionHandler(.newData).
    func application(
        _ application: UIApplication,
        didReceiveRemoteNotification userInfo: [AnyHashable: Any],
        fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void
    ) {
        let aps = userInfo["aps"] as? [String: Any]
        let contentAvailable = aps?["content-available"] as? Int ?? 0

        os_log(
            "🔔 APNs: didReceiveRemoteNotification — content-available=%{public}d",
            log: apnsLog,
            type: .info,
            contentAvailable
        )

        guard contentAvailable == 1 else {
            // Not a silent push — nothing to refresh.
            completionHandler(.noData)
            return
        }

        // Refresh the badge count from the server.
        // BadgeService.refresh swallows errors (Accept #4c in Task 3.6), so we always
        // complete with .newData on content-available == 1 to signal that the push was
        // processed, even if the badge update fails.
        Task { @MainActor [badgeService] in
            // AppSession.currentOwnerId is not directly accessible from AppDelegate
            // (it is in the SwiftUI environment). We resolve the owner via the
            // shared AVXCardsViewModel / AppSession by reading it off
            // AVXDeepLinkRouter's associated session reference.
            //
            // Practical path: read ownerId from NotificationConsentService's associated
            // session, or fall back to BadgeService's configured client ownerId.
            // BadgeService.refresh(ownerId:) is a noop when ownerId is nil/empty.
            //
            // Note: The proper ownerId source (AppSession.currentOwnerId) is injected
            // via configure(ownerId:) from the App level; until then, refresh is a noop.
            let ownerId = self.currentOwnerId
            await badgeService.refresh(ownerId: ownerId)
            completionHandler(.newData)
        }
    }

    // MARK: - Foreground presentation (testable core of willPresent)

    /// App notification posted when a consented service-recommendation push is presented in the
    /// foreground, so Home and the Alerts tab reload their cards (CMS issue
    /// 2026-11-13-service-push-foreground-no-card; o4 note F4).
    static let serviceRecommendationPushed = Notification.Name("AVXServiceRecommendationPushed")

    /// Where `foregroundPresentation` posts `serviceRecommendationPushed`. Tests inject their own.
    var appNotificationCenter: NotificationCenter = .default

    /// The options `willPresent` hands back, decided from the per-category consent: banner, sound
    /// and badge when the category is enabled, nothing (a silent drop) when it isn't. A presented
    /// `AVX_SERVICE` push also posts `serviceRecommendationPushed`; a dropped one, or any other
    /// category (safety, coverage), posts nothing.
    ///
    /// `UNNotification` has no public initialiser, so the tests drive this method; a source check
    /// in `AppDelegateTests` pins that `willPresent` returns its result.
    func foregroundPresentation(categoryIdentifier categoryId: String,
                                findingId: String?) -> UNNotificationPresentationOptions {
        let fid = findingId ?? "<none>"
        // Client-side consent gate (defence-in-depth).
        // Per spec.md § Deterministic-narration guards: the server-side broker is the
        // authoritative gate; this is a defence-in-depth mirror only. Do NOT describe
        // this as the control.
        guard consentService.isEnabled(categoryIdentifier: categoryId) else {
            os_log(
                "🔔 APNs: category %{public}s is disabled — dropping notification silently",
                log: apnsLog, type: .info,
                categoryId
            )
            return []
        }
        os_log(
            "🔔 APNs: presenting banner for finding_id=%{public}s category=%{public}s",
            log: apnsLog, type: .info,
            fid, categoryId
        )
        if categoryId == AVXNotificationCategory.service.rawValue {
            os_log("🔔 APNs: service push in the foreground — asking Home and Alerts to reload",
                   log: apnsLog, type: .info)
            appNotificationCenter.post(name: AppDelegate.serviceRecommendationPushed, object: nil)
        }
        return [.banner, .sound, .badge]
    }

    // MARK: - UNUserNotificationCenterDelegate (foreground)

    /// Accept #3: Displays banner+sound+badge ONLY when the notification's category
    /// matches an ENABLED consent category (defence-in-depth mirror of the server-side
    /// broker gate — the server remains authoritative; this is not described as a control).
    ///
    /// Category-disabled notifications are dropped silently (completionHandler([])).
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        let content = notification.request.content
        completionHandler(foregroundPresentation(
            categoryIdentifier: content.categoryIdentifier,
            findingId: content.userInfo["finding_id"] as? String
        ))
    }

    // MARK: - UNUserNotificationCenterDelegate (tap)

    /// Accept #4: Extracts `finding_id` from userInfo; if present, invokes
    /// `AVXDeepLinkRouter.shared.open(findingId:)` to switch to the AVX Cards tab
    /// and highlight the matching card.
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let userInfo = response.notification.request.content.userInfo
        let findingId = userInfo["finding_id"] as? String

        os_log(
            "🔔 APNs: didReceive (tap) — finding_id=%{public}s",
            log: apnsLog,
            type: .info,
            findingId ?? "<none>"
        )

        // Route the tap through the router — routing decision lives in
        // AVXDeepLinkRouter.route(notification:actionIdentifier:) so it is testable
        // and not duplicated here. P0/assistant taps call openAssistant; service
        // recommendation taps call openAssistant or openServiceBooking depending on
        // the action; others call open(findingId:).
        // (Spec 2026-11-05-avx-proactive-p0-alert § I; 2026-11-12-owner-proactive-service § F.)
        Task { @MainActor [router] in
            router.route(notification: userInfo, actionIdentifier: response.actionIdentifier)
        }

        completionHandler()
    }

    // MARK: - Owner ID (injected from App level)

    /// Set by `MeridianMotorsCompanionApp` after sign-in via `configure(ownerId:)`.
    /// Used by the silent-push badge refresh path.
    var currentOwnerId: String? = nil

    /// Configure the AppDelegate with the services it needs to call.
    /// Called from `MeridianMotorsCompanionApp` (or from a test) once the App's
    /// shared state is available.
    ///
    /// - Parameters:
    ///   - client: The VSAClient instance to use for registerDevice calls.
    ///   - consentService: Per-category consent gate.
    ///   - badgeService: Badge refresh service.
    ///   - router: Deep-link router.
    ///   - ownerId: Cognito `sub` claim for the signed-in user.
    func configure(
        client: ApnsClientProtocol,
        consentService: NotificationConsentService = .shared,
        badgeService: BadgeService = .shared,
        router: AVXDeepLinkRouter = .shared,
        ownerId: String? = nil
    ) {
        self.vsaClient = client
        self.consentService = consentService
        self.badgeService = badgeService
        self.router = router
        self.currentOwnerId = ownerId
    }
}

// MARK: - Push registration trigger (called from MeridianMotorsCompanionApp on sign-in)

extension AppDelegate {

    /// Builds a token-provider closure that reads the CURRENT idToken from an AppSession
    /// on every call.  Must NOT capture the token string as a constant — the
    /// session may refresh the token after the VSAClient is created.
    ///
    /// **Mutation guard**: changing this to `let t = ...` and returning `{ t }` would
    /// pass a stale token after a token refresh; the test
    /// `test_makeSessionTokenProvider_reads_current_token_not_snapshot` catches that.
    static func makeSessionTokenProvider(_ session: AppSession) -> () -> String? {
        { [weak session] in
            guard case .signedIn(let t, _) = session?.authState else { return nil }
            return t
        }
    }

    /// Called by `MeridianMotorsCompanionApp` when `authState` transitions to `.signedIn`
    /// (fresh sign-in or restored session).
    ///
    /// Steps:
    /// 1. `configure(client:ownerId:)` — wires the VSAClient and ownerId for
    ///    `didRegisterForRemoteNotificationsWithDeviceToken`.
    /// 2. `NotificationConsentService.requestAuthorizationIfNeeded()` — shows the OS
    ///    permission prompt on first call; subsequent calls return cached decision silently.
    /// 3. Only when authorization is granted: calls
    ///    `UIApplication.shared.registerForRemoteNotifications()`.
    ///
    /// **Idempotent once-per-sign-in guard**: if `vsaClient` is already set this is a
    /// no-op, so view re-renders cannot trigger a second prompt or registration.
    /// `clearClientOnSignOut()` resets `vsaClient`, re-arming this for the next sign-in.
    ///
    /// **Mutation guards** (each covered by a test):
    /// - Register even when denied → `guard consentService.authorizationGranted` catches it.
    /// - Skip configure → `vsaClient` stays nil, `didRegisterFor...` returns early.
    /// - Capture token string instead of a provider → `makeSessionTokenProvider` test fails.
    /// - Don't clear on sign-out → `clearClientOnSignOut` test fails.
    @MainActor
    func startPushRegistration(
        client: ApnsClientProtocol,
        ownerId: String?,
        consentService: NotificationConsentService = .shared,
        registrar: any RemoteNotificationRegistrar = UIApplication.shared
    ) async {
        // Once-per-sign-in guard: skip if already configured.
        // clearClientOnSignOut() resets vsaClient so the next sign-in re-arms this.
        guard vsaClient == nil else {
            os_log(
                "🔔 APNs: startPushRegistration — already configured, skipping (once-per-sign-in guard)",
                log: apnsLog, type: .debug
            )
            return
        }
        configure(client: client, ownerId: ownerId)
        await consentService.requestAuthorizationIfNeeded()
        guard consentService.authorizationGranted else {
            os_log(
                "🔔 APNs: startPushRegistration — authorization denied, skipping registerForRemoteNotifications",
                log: apnsLog, type: .info
            )
            return
        }
        os_log(
            "🔔 APNs: startPushRegistration — authorization granted, calling registerForRemoteNotifications",
            log: apnsLog, type: .info
        )
        registrar.registerForRemoteNotifications()
    }

    /// Called by `MeridianMotorsCompanionApp` when `authState` transitions to `.signedOut`.
    /// Nils `vsaClient`, `currentOwnerId`, and `latestToken` so no network call runs with a
    /// stale or absent user, and so the next sign-in re-arms the idempotent guard in
    /// `startPushRegistration`.
    func clearClientOnSignOut() {
        vsaClient = nil
        currentOwnerId = nil
        latestToken = nil  // defence-in-depth: clear any stored token on sign-out
        os_log(
            "🔔 APNs: clearClientOnSignOut — vsaClient, currentOwnerId, and latestToken cleared",
            log: apnsLog, type: .info
        )
    }

    /// Single testable entry point for the auth-state dispatch logic in
    /// `MeridianMotorsCompanionApp.onChange(of:initial:)`.
    ///
    /// Called with `initial: true` so a launch that is already signed in also registers
    /// (the `vsaClient == nil` guard inside `startPushRegistration` keeps repeats safe).
    ///
    /// The `.signedIn` path spawns a guarded Task: before calling `startPushRegistration`
    /// the Task re-reads `session.authState` to detect a sign-out that races the async
    /// start.  If sign-out has already landed, the Task returns early and `vsaClient`
    /// stays nil.
    ///
    /// **Mutation guards** (each covered by a test in AppDelegatePushRegistrationTests):
    /// - Delete the modifier call in the App body → source test fails.
    /// - Handle `.signingIn` instead of `.signedIn` → signedIn test fails.
    /// - Drop the `.signedOut` arm → signedOut test fails.
    /// - Drop the in-Task re-check → sign-out race test fails.
    func handleAuthStateChange(
        _ newState: AuthState,
        session: AppSession,
        registrar: any RemoteNotificationRegistrar = UIApplication.shared,
        consentService: NotificationConsentService = .shared
    ) {
        switch newState {
        case .signedIn:
            let sessionRef = session
            let delegateRef = self
            Task { @MainActor in
                // Re-check: a sign-out that races this Task must not leave vsaClient set
                // while the user is already signed out.
                guard case .signedIn = sessionRef.authState else {
                    os_log(
                        "🔔 APNs: handleAuthStateChange — sign-out landed before Task ran, skipping",
                        log: apnsLog, type: .debug
                    )
                    return
                }
                // Wire the deregistrar so AppSession.signOut() can call back into us
                // while authState is still .signedIn and the token is still valid.
                sessionRef.pushDeregistrar = delegateRef
                let tokenProvider = AppDelegate.makeSessionTokenProvider(sessionRef)
                let client = sessionRef.makeClient(tokenProvider)
                await delegateRef.startPushRegistration(
                    client: client,
                    ownerId: sessionRef.currentOwnerId,
                    consentService: consentService,
                    registrar: registrar
                )
            }
        case .signedOut:
            clearClientOnSignOut()
        case .signingIn, .failed:
            break
        }
    }
}

// MARK: - PushDeregistrar conformance

extension AppDelegate: PushDeregistrar {

    /// Upper bound on how long sign-out waits for the deregister request (3 s). Long enough
    /// for a cold Lambda over cellular, short enough that sign-out never feels stuck.
    static let deregisterTimeoutNanoseconds: UInt64 = 3_000_000_000

    /// `PushDeregistrar` conformance — production entry point.
    ///
    /// Calls the internal implementation with the 3-second production timeout.
    /// Tests call `deregisterOnSignOut(timeoutNanoseconds:)` directly to avoid
    /// slow test suites.
    @MainActor
    func deregisterOnSignOut() async {
        await deregisterOnSignOut(timeoutNanoseconds: AppDelegate.deregisterTimeoutNanoseconds)
    }

    /// Testable implementation.  Separated so tests can inject a short timeout
    /// (e.g. 300 ms) and verify the timeout guard without waiting 3 seconds.
    ///
    /// **Mutation guards**:
    /// - MB1: called after `authState = .signedOut` → token provider returns nil → server
    ///   rejects → `test_signOut_deregisters_while_session_token_is_readable` catches it.
    /// - MB3: drop the timeout task → a slow server holds sign-out for its full answer time →
    ///   `test_deregisterOnSignOut_returns_at_timeout_when_server_hangs` catches it.
    @MainActor
    func deregisterOnSignOut(timeoutNanoseconds: UInt64) async {
        guard let client = vsaClient, let token = latestToken else {
            os_log(
                "🔔 APNs: deregisterOnSignOut — no client or no token, skipping",
                log: apnsLog, type: .info
            )
            return
        }
        // Clear before the network call.  If we crash, time out, or are cancelled,
        // the token is gone and will not be re-used for a stale deregister.
        latestToken = nil

        // Race the deregister call against the timeout wall-clock guard.
        // withTaskGroup (non-throwing): each child handles its own errors.
        await withTaskGroup(of: Bool.self) { group in
            group.addTask {
                do {
                    let resp = try await client.deregisterDevice(token: token)
                    os_log(
                        "🔔 APNs: deregisterOnSignOut — succeeded success=%{public}s",
                        log: apnsLog, type: .info,
                        resp.success ? "true" : "false"
                    )
                    return true
                } catch {
                    // Swallow — sign-out must not fail.
                    // Token is intentionally NOT logged here (privacy guard).
                    os_log(
                        "🔔 APNs: deregisterOnSignOut — failed or cancelled: %{public}s",
                        log: apnsLog, type: .info,
                        error.localizedDescription
                    )
                    return false
                }
            }
            group.addTask {
                // Timeout guard — bounded by `timeoutNanoseconds` (3 s production, shorter in tests).
                try? await Task.sleep(nanoseconds: timeoutNanoseconds)
                return false
            }
            // Wait for whichever finishes first; cancel the remaining task.
            _ = await group.next()
            group.cancelAll()
        }
    }
}
