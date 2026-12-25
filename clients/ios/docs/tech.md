# iOS Client — SDK & Framework Reference

**Verified against**: iOS SDK 18.0 (deployment target `IPHONEOS_DEPLOYMENT_TARGET = 18.0`),
Xcode 26.4.1, Swift 6.  
All entries below cite live Apple Developer Documentation URLs. Reviewer spot-check policy:
verify at least three URLs resolve with HTTP 200 before closing Task 1.1.

---

## (a) `UNUserNotificationCenter.requestAuthorization(options:)`

**Framework**: `UserNotifications`  
**Source**: https://developer.apple.com/documentation/usernotifications/unusernotificationcenter/requestauthorization(options:completionhandler:)

### Signatures

```swift
// Callback-based (iOS 10+)
func requestAuthorization(
    options: UNAuthorizationOptions = [],
    completionHandler: @escaping @Sendable (Bool, (any Error)?) -> Void
)

// Async/throws (iOS 15+, preferred for Swift concurrency)
func requestAuthorization(
    options: UNAuthorizationOptions = []
) async throws -> Bool
```

### Options set (`UNAuthorizationOptions`)

Source: https://developer.apple.com/documentation/usernotifications/unauthorizationoptions

| Option | Purpose |
|--------|---------|
| `.alert` | Display alert banners |
| `.sound` | Play notification sounds |
| `.badge` | Update the app icon badge number |
| `.carPlay` | Show notifications in CarPlay |
| `.criticalAlert` | Play sounds for critical alerts (requires entitlement) |
| `.providesAppNotificationSettings` | Show an in-app settings button in notification UI |
| `.provisional` | Post non-interrupting notifications without prompting |

**AVX iOS usage**: request `[.alert, .sound, .badge]` on first launch.

### Usage pattern

```swift
let center = UNUserNotificationCenter.current()
do {
    let granted = try await center.requestAuthorization(options: [.badge, .sound, .alert])
    if granted {
        // Request device token
        await UIApplication.shared.registerForRemoteNotifications()
    }
} catch {
    // log error; do not crash
}
```

> **Note**: Call this before scheduling local notifications and before calling
> `UIApplication.shared.registerForRemoteNotifications()`. The first call prompts
> the user; subsequent calls use the cached authorization state without prompting.

---

## (b) `UNNotificationCategory` — per-category consent pattern

**Framework**: `UserNotifications`  
**Source**: https://developer.apple.com/documentation/usernotifications/unnotificationcategory

### Class declaration

```swift
class UNNotificationCategory: NSObject
```

### Role in AVX iOS

Categories are the mechanism for per-topic opt-in/out. Each `UNNotificationCategory` has
an `identifier` string that must match the `category` key in the remote-notification `aps`
dictionary. Three categories for AVX iOS:

| Identifier constant | Human label | Corresponds to AVX severity group |
|--------------------|-------------|----------------------------------|
| `"AVX_SAFETY"` | Safety alerts | P0 / P1 stop-driving findings |
| `"AVX_COVERAGE"` | Coverage alerts | P2 findings |
| `"AVX_SERVICE"` | Service reminders | P3 findings |

### Registration pattern

```swift
func registerNotificationCategories() {
    let safetyCategory = UNNotificationCategory(
        identifier: "AVX_SAFETY",
        actions: [],
        intentIdentifiers: [],
        options: []
    )
    let coverageCategory = UNNotificationCategory(
        identifier: "AVX_COVERAGE",
        actions: [],
        intentIdentifiers: [],
        options: []
    )
    let serviceCategory = UNNotificationCategory(
        identifier: "AVX_SERVICE",
        actions: [],
        intentIdentifiers: [],
        options: []
    )
    UNUserNotificationCenter.current().setNotificationCategories([
        safetyCategory, coverageCategory, serviceCategory
    ])
}
```

### Per-category enable/disable

iOS does **not** provide per-category authorization at the OS level — the OS grants or
denies all notifications for an app. Per-category enable/disable in `NotificationConsentService`
is therefore **client-side state** (persisted in Keychain or `UserDefaults`). The
`willPresent` delegate method checks the notification's `categoryIdentifier` against the
local preference and silently drops notifications for disabled categories
(see § (d) below for the delegate method).

> **Source citation**: The `UNNotificationCategory` docs confirm category identifiers
> link remote payload `category` keys to registered app categories and may attach action
> buttons. Per-category OS-level toggling is not supported; the App Notification Settings
> option (`.providesAppNotificationSettings`) redirects users to an in-app UI, which is the
> correct pattern for this feature.

---

## (c) `application(_:didRegisterForRemoteNotificationsWithDeviceToken:)` — device-token shape

**Framework**: `UIKit`  
**Source**: https://developer.apple.com/documentation/uikit/uiapplicationdelegate/application(_:didregisterforremotenotificationswithdevicetoken:)

### Signature

```swift
optional func application(
    _ application: UIApplication,
    didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
)
```

### Parameters

- `application`: The singleton app object.
- `deviceToken`: A globally unique `Data` value identifying this device to APNs.
  APNs device tokens are of **variable length** — do NOT hard-code their size.

### Data → hex-string conversion

The standard conversion pattern for forwarding the token to a server:

```swift
func application(
    _ application: UIApplication,
    didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
) {
    let tokenHex = deviceToken.map { String(format: "%02.2hhx", $0) }.joined()
    // Forward tokenHex to VSAClient.registerDevice(token:perCategoryConsent:platform:)
    os_log("🔔 APNs: registered token=%{public}s", log: .default, type: .info, tokenHex)
}
```

> **Important from docs**: Never cache the device token locally. APNs issues a new token
> after device restore, reinstall, or OS reinstall. Always request a fresh token at launch
> and forward it to the server.

### Companion failure handler

```swift
optional func application(
    _ application: UIApplication,
    didFailToRegisterForRemoteNotificationsWithError error: Error
)
```

Implement both — APNs registration may fail if the device is offline or if provisioning
entitlements are missing.

---

## (d) `application(_:didReceiveRemoteNotification:fetchCompletionHandler:)` — background execution window

**Framework**: `UIKit`  
**Source**: https://developer.apple.com/documentation/uikit/uiapplicationdelegate/application(_:didreceiveremotenotification:fetchcompletionhandler:)

### Signature

```swift
optional func application(
    _ application: UIApplication,
    didReceiveRemoteNotification userInfo: [AnyHashable: Any],
    fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void
)
```

### **Background-execution budget: 30 seconds (wall-clock)**

From the official documentation (same URL as above):

> *"Your app has up to **30 seconds** of wall-clock time to process the notification and
> call the specified completion handler block. In practice, you should call the handler block
> as soon as you are done processing the notification."*

- **Call `completionHandler` as quickly as possible** — the system tracks elapsed time,
  power usage, and data costs. Apps that use significant power may not be woken early for
  future notifications.
- Pass `.newData`, `.noData`, or `.failed` according to what the fetch produced.
- **Downstream tasks 3.4 and 3.6 assert against this budget.** The `BadgeService.refresh()`
  call from the silent-push handler must complete — or be cancelled by cooperative
  cancellation — well within this window.

### Prerequisites

This method is called (in foreground **and** background) only when:
1. `UIBackgroundModes` in `Info.plist` contains `remote-notification` (see § (i)).
2. The user has not force-quit the app. (Force-quit disables background launch until the
   user relaunches manually.)

### Silent-push (`content-available: 1`) pattern

```swift
func application(
    _ application: UIApplication,
    didReceiveRemoteNotification userInfo: [AnyHashable: Any],
    fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void
) {
    guard let aps = userInfo["aps"] as? [String: Any],
          aps["content-available"] as? Int == 1 else {
        completionHandler(.noData)
        return
    }
    Task {
        do {
            await BadgeService.shared.refresh()
            completionHandler(.newData)
        }
        // Task cooperative cancellation keeps this within the ~30s window
    }
}
```

---

## (e) `@UIApplicationDelegateAdaptor` — SwiftUI bridge to `UIApplicationDelegate`

**Framework**: `SwiftUI`  
**Source**: https://developer.apple.com/documentation/swiftui/uiapplicationdelegateadaptor

### Declaration

```swift
@MainActor @preconcurrency @propertyWrapper
struct UIApplicationDelegateAdaptor<DelegateType>
    where DelegateType: NSObject, DelegateType: UIApplicationDelegate
```

### Usage

```swift
// MeridianMotorsCompanionApp.swift
@main
struct MeridianMotorsCompanionApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        WindowGroup {
            ContentView()
        }
    }
}
```

```swift
// AppDelegate.swift (new file)
class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
    ) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        return true
    }
    // ... other delegate methods
}
```

### Constraints

- Declare the adaptor **only once** inside the `App` struct. Multiple declarations produce
  a runtime error.
- If `AppDelegate` conforms to `ObservableObject`, SwiftUI places it in the `Environment`
  automatically (accessible via `@EnvironmentObject`).
- Apple recommends handling lifecycle events via `ScenePhase` where possible; use the
  delegate adaptor specifically for APNs registration callbacks that have no SwiftUI
  equivalent.

---

## (f) Badge number API — iOS 17 deprecation and replacement

### Deprecated API: `UIApplication.shared.applicationIconBadgeNumber`

**Source**: https://developer.apple.com/documentation/uikit/uiapplication/applicationiconbadgenumber  

```swift
// DEPRECATED as of iOS 17.0
var applicationIconBadgeNumber: Int { get set }
```

**Deprecation note (iOS 17.0+)**:
`applicationIconBadgeNumber` was deprecated in **iOS 17.0**.
Use `UNUserNotificationCenter.setBadgeCount(_:withCompletionHandler:)` instead.

Source confirming the deprecation message verbatim from Xcode:
> `applicationIconBadgeNumber was deprecated in iOS 17.0: Use -[UNUserNotificationCenter setBadgeCount:withCompletionHandler:] instead.`

See also: Apple Developer Forum confirming the deprecation:
https://developer.apple.com/forums/thread/740096

### Replacement API: `UNUserNotificationCenter.setBadgeCount(_:withCompletionHandler:)`

**Source**: https://developer.apple.com/documentation/usernotifications/unusernotificationcenter/setbadgecount(_:withcompletionhandler:)

**Available**: iOS 16.0+ (the replacement was introduced before the old API was deprecated in 17.0)

```swift
// Callback form
func setBadgeCount(
    _ newBadgeCount: Int,
    withCompletionHandler completionHandler: (@Sendable ((any Error)?) -> Void)? = nil
)

// Async/throws form (preferred)
func setBadgeCount(_ newBadgeCount: Int) async throws
```

### Usage in `BadgeService`

```swift
// Correct pattern for iOS 18.0 deployment target
let center = UNUserNotificationCenter.current()
do {
    try await center.setBadgeCount(summary.openCount)
} catch {
    os_log("🔔 APNs: badge update failed: %{public}s", error.localizedDescription)
}
```

### Behavioral difference vs. deprecated API

- `setBadgeCount` updates the badge number **without** removing notifications from
  Notification Center (the old `applicationIconBadgeNumber = 0` cleared both badge
  and all notifications).
- `setBadgeCount` requires `UNAuthorizationOptions.badge` to have been granted.
  Setting it when `.badge` authorization is denied silently no-ops.

> **Project requirement**: Since `IPHONEOS_DEPLOYMENT_TARGET = 18.0`, the deployment
> target is above iOS 17.0. Use `setBadgeCount` exclusively; do not reference the
> deprecated property at all.

---

## (g) `xcrun simctl push` — payload schema

**Source (authoritative)**: WWDC 2020 "Become a Simulator Expert", session 10647  
URL: https://developer.apple.com/videos/play/wwdc2020/10647/  
Timestamps: 12:47 (payload structure), 13:15 (command with explicit bundle ID), 13:43 (bundle ID in payload)

**Source (payload keys)**: https://developer.apple.com/documentation/usernotifications/generating-a-remote-notification

### `Simulator Target Bundle` requirement

When using drag-and-drop onto the Simulator window, the JSON file **must** contain the
`"Simulator Target Bundle"` key with the app's bundle identifier. When using the CLI
command with an explicit bundle ID argument, the key may be omitted from the file (the
CLI argument overrides the file value).

### Alert push payload (alert + badge + sound)

```json
{
  "Simulator Target Bundle": "com.aws.meridianmotors.companion",
  "aps": {
    "alert": {
      "title": "AVX Finding",
      "body": "Battery isolation test marginal — review recommended."
    },
    "badge": 3,
    "sound": "default",
    "category": "AVX_SAFETY"
  },
  "finding_id": "FIND-test-0001"
}
```

### Silent push payload (`content-available: 1`)

```json
{
  "Simulator Target Bundle": "com.aws.meridianmotors.companion",
  "aps": {
    "content-available": 1
  }
}
```

> Per Apple docs on `content-available`: must not include `alert`, `badge`, or `sound`
> keys alongside it when sending a background-only notification.

### CLI commands

```bash
# With bundle ID in payload (drag-and-drop or CLI)
xcrun simctl push booted /tmp/avx-push-test.apns

# With bundle ID on command line (overrides payload value)
xcrun simctl push booted com.aws.meridianmotors.companion /tmp/avx-push-test.apns
```

Returns `Notification sent` on success (exit 0). No output on failure; check exit status.

> **Note from Xcode 12 release notes** (Simulator Known Issues):
> "When simulating a push notification in Simulator with the `content-available` key set,
> the system calls `application(_:didReceiveRemoteNotification:fetchCompletionHandler:)`
> instead of `application(_:didFinishLaunchingWithOptions:)`." (Bug 60426170, 60974170 —
> documented in Xcode 12 release notes, subsequently fixed. Behavior should be correct on
> current Xcode 26.4.1 / iOS 26.4 Simulator.)

---

## (h) `.entitlements` file — `aps-environment` values per build config

**Source**: https://developer.apple.com/documentation/bundleresources/entitlements/aps-environment

### Entitlement key

```
com.apple.developer.aps-environment
```

### Values

| Value | When to use |
|-------|-------------|
| `development` | Debug builds using development provisioning. Also called the "sandbox" environment. |
| `production` | Release / App Store builds using distribution provisioning. |

### xcconfig-driven pattern

Drive the value from a build setting so Debug vs. Release builds automatically use the
correct environment:

**`Staging.xcconfig`** (existing file, add):
```
APS_ENVIRONMENT = development
```

**`Release.xcconfig`** (existing file, add):
```
APS_ENVIRONMENT = production
```

**`MeridianMotorsCompanion.entitlements`** (new file):
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>aps-environment</key>
    <string>$(APS_ENVIRONMENT)</string>
</dict>
</plist>
```

Then reference the file via `project.pbxproj`'s `CODE_SIGN_ENTITLEMENTS` build setting
for both Debug and Release configurations.

### Simulator APNs behavior note (empirically uncertain — see Task 3.2)

The `aps-environment` entitlement controls real APNs routing. For Simulator testing via
`xcrun simctl push`, the entitlement file is not functionally required for payload delivery
(simctl bypasses the real APNs path). However, whether `registerForRemoteNotifications()`
returns a Simulator-generated device token on current Xcode/iOS has changed across
versions. Task 3.2 runs the empirical experiment and records the outcome.

> **Xcode 14+ note**: Starting with Xcode 14, the iOS Simulator can communicate with APNs
> sandbox to register for notifications. Source: Apple Developer Forum thread 796868
> (https://developer.apple.com/forums/thread/796868). Task 3.2 verifies actual behavior
> on Xcode 26.4.1 / iOS 26.4 Simulator.

---

## (i) `UIBackgroundModes` — `remote-notification` in `Info.plist`

**Source**: https://developer.apple.com/documentation/bundleresources/information-property-list/uibackgroundmodes

**Supporting source** (background notification enable requirement):
https://developer.apple.com/documentation/usernotifications/pushing-background-updates-to-your-app

### Required key

```xml
<!-- Info.plist addition -->
<key>UIBackgroundModes</key>
<array>
    <string>remote-notification</string>
</array>
```

### Purpose

Without `UIBackgroundModes: [remote-notification]`:
- The app will **not** be launched in the background when a silent push (`content-available: 1`)
  arrives.
- `application(_:didReceiveRemoteNotification:fetchCompletionHandler:)` is only called
  when the app is in the **foreground**.

With the key present:
- The system wakes the app from suspended state on silent push delivery.
- The app gets up to 30 seconds of background execution time (see § (d)).

### How to add in Xcode

In the target's **Signing & Capabilities** tab, add the **Background Modes** capability
and check **Remote notifications**. Xcode writes the plist key automatically.
Alternatively, edit `Info.plist` directly and add the array item above.

### AVX iOS requirement

The `BadgeService.refresh()` call on silent push (Task 3.6) and the device-wakeup path
for badge updates both depend on this key being present.

---

## Additional notes for downstream tasks

### `UNUserNotificationCenterDelegate` — `willPresent` (foreground) + `didReceive` (tap)

Per-category consent gate in `willPresent`:

```swift
func userNotificationCenter(
    _ center: UNUserNotificationCenter,
    willPresent notification: UNNotification,
    withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
) {
    let categoryId = notification.request.content.categoryIdentifier
    let consentService = NotificationConsentService.shared
    let allowed: Bool
    switch categoryId {
    case "AVX_SAFETY":   allowed = consentService.safetyEnabled
    case "AVX_COVERAGE": allowed = consentService.coverageEnabled
    case "AVX_SERVICE":  allowed = consentService.serviceEnabled
    default:             allowed = true
    }
    completionHandler(allowed ? [.banner, .sound, .badge] : [])
}
```

Tap handler in `didReceive`:

```swift
func userNotificationCenter(
    _ center: UNUserNotificationCenter,
    didReceive response: UNNotificationResponse,
    withCompletionHandler completionHandler: @escaping () -> Void
) {
    let userInfo = response.notification.request.content.userInfo
    if let findingId = userInfo["finding_id"] as? String {
        AVXDeepLinkRouter.shared.open(findingId: findingId)
    }
    completionHandler()
}
```

### `UNUserNotificationCenter` mockability for tests

`UNUserNotificationCenter` is a class, not a protocol. For unit testing
`NotificationConsentService`, create a thin protocol wrapper:

```swift
protocol NotificationCenter {
    func requestAuthorization(
        options: UNAuthorizationOptions
    ) async throws -> Bool
    func setBadgeCount(_ count: Int) async throws
}

extension UNUserNotificationCenter: NotificationCenter {}
```

Inject the protocol in the service initializer; tests can supply a mock.

---

*Document created 2026-09-18 for spec `2026-09-18-avx-ios-cards` Task 1.1.*  
*Verified against Xcode 26.4.1, iOS 26.4 runtime, iOS 18.0 deployment target.*

---

## (j) Owner proactive service (owner-service recommendation, push, booking)

**Specification**: spec `2026-11-12-owner-proactive-service` § F (CMS iOS).

### Service recommendation card (Home tab)

The newest unexpired `concierge.service` Finding from AVX (fetched via `GET /findings/me`) renders as
`ServiceRecommendationCard` on the Home tab, below the fault rows. The card shows a "Service" badge, the
`headline` and the `dealer_sentence` from the `owner_service.sentences` evidence (for example "ABS warning: left front
wheel-speed sensor" and "Meridian of Portland has the part in stock and can see you Saturday Nov 14 at 2:00 PM."), and
three buttons: **Book**, **How urgent is this?** (opens the Assistant) and **Not now** (Home hides the card and dismisses
its card action through `POST /actions/{id}/dismiss` unless the action is already booked). The urgency, safe-to-drive
and coverage sentences are not on the card: the Assistant says them, and `ServiceBookingSheet` shows dealer, time,
service and the coverage sentence when the narration carries one.

Guards (all must pass or the card does not render):
- `finding_kind == concierge.service` (never `AVXFindingCard` on Alerts tab)
- `agent_id == agent-4-lite-concierge`
- `expires_at > now`
- Evidence `owner_service.sentences` present with all required fields (headline, detail, narration, dealer_sentence)
- Evidence `owner_service.recommendation` present with all required fields (dealer_name, slot_label, repair_words)

**Repair estimate** (spec `2026-11-13-owner-repair-price` § E, CMS `89eef99db`): when the
`owner_service.sentences` evidence carries a non-empty `estimate_sentence` and an `estimate_disclosure` equal to
`requiredEstimateDisclosure` in `Api/ServiceRecommendation.swift` ("This is an estimate. Your dealer confirms the price when you check
in."), the card shows both, word for word, below the dealer sentence (for example "Your estimated cost is $0, because
your Meridian warranty is likely to cover this repair."). With any other disclosure, a missing or non-string sentence,
the card shows no estimate and the recommendation still renders. When `estimate_itemised` is a non-empty list of strings,
a **See what's in it** button opens `RepairEstimateBreakdownView` (sheet "What's included", **Done**): the itemised lines
as AVX wrote them, then the disclosure. A list with any non-string item is dropped whole. The app computes no amount:
every number comes from DMS's estimate through the Finding. `ServiceBookingSheet` shows the same sentence and
disclosure below the coverage sentence. Prices are synthetic demo values. Accessibility identifiers:
`service-rec-estimate`, `service-rec-estimate-disclosure`, `service-rec-estimate-breakdown-btn`, `booking-estimate`,
`booking-estimate-disclosure`.
<!-- verify: grep -n 'requiredEstimateDisclosure\|extractEstimate' clients/ios/MeridianMotorsCompanion/Api/ServiceRecommendation.swift; grep -n 'accessibilityIdentifier("service-rec-estimate\|navigationTitle("What' clients/ios/MeridianMotorsCompanion/Views/AVX/ServiceRecommendationCard.swift -->

**Fetch**: Home calls `ServiceRecommendation.fetchNewestResult(client:)` (`GET /findings/me`, the valid recommendation with the latest `computed_at`) and `HomeTabView.nextServiceRec`: a successful read with none clears the card; a failed read keeps a cached card only while it is still live. Reload triggers: initial load on Home view task, notification `AppDelegate.serviceRecommendationPushed` (see § Push foreground presentation below).

### Service booking sheet

Tapping **Book** on the card opens `ServiceBookingSheet` with the Finding details. Body is `findingId` only:
```swift
POST /book/recommendation
{ "findingId": "FIND-..." }
```
Response on success: `{ "roId": "RO-...", "requestNumber": "...", "dealerName": "...", "slot": "...", "replayed": bool }`

On 409 Conflict, the server returns a reason code (`expired`, `slot_past`, `slot_missing`, `repair_missing`, `card_closed`) mapped to a user-facing message in `BookRecommendationRefusal.message` (`card_closed` is the fifth code; an unknown code maps to `.other`).

**Booking route guards** (executed server-side; client cannot bypass):
- caller is in the `vehicle-owner` group (403 otherwise)
- the Finding's `owner_id` equals the caller's `sub`, and the trusted `custom:vehicleId` equals the Finding's VIN
  (403; the claim counts only when AVX's `AVX_VEHICLE_ID_CLAIM_TRUSTED` is `true`)
- the Finding is live (409 `expired`) and its stored slot is not past (409 `slot_past`)
- the card's state allows booking: `pending_execution` or `dismissed` books, an already-booked card replays the
  first answer, any other state is 409 `card_closed`

**Idempotency**: client key derived from Finding ID, so identical taps replay the same repair order.

### AVX_SERVICE push category and actions

**Category identifier**: `"AVX_SERVICE"` (registered in `NotificationConsentService` alongside `AVX_SAFETY` and `AVX_COVERAGE`)

**Actions**:
- `"BOOK"` with `.foreground` option — opens the booking sheet for the Finding
- `"ASK"` with `.foreground` option — opens Assistant with `openReason: "service_rec"`

**Payload structure**:
```json
{
  "aps": {
    "alert": { "title": "Service recommended", "body": "<the Finding's detail sentence>" },
    "sound": "default",
    "category": "AVX_SERVICE"
  },
  "finding_id": "FIND-...",
  "finding_kind": "concierge.service",
  "severity": "soon",
  "open": "service_recommendation"
}
```

### Push foreground presentation and reload

When a service-recommendation push arrives while the app is in the foreground:

1. `AppDelegate.userNotificationCenter(_:willPresent:withCompletionHandler:)` calls `foregroundPresentation(categoryIdentifier:findingId:)`
2. `foregroundPresentation` checks client-side consent for `AVX_SERVICE` (defence-in-depth mirror of server-side broker gate)
3. If allowed, it posts `AppDelegate.serviceRecommendationPushed` notification
4. Home's `loadServiceRecommendation()` and Alerts tab's `loadIfNeeded()` both subscribe to this notification and reload their cards
5. **Known gap**: reloading the cards does NOT reload Home's fault rows (if a new fault occurred at the same time)

**Behavioral detail**: tapping the banner body (not an action button) routes through `AVXDeepLinkRouter.route(notification:actionIdentifier:)` with the default tap path, which calls `openServiceBooking(findingId:)` (same as BOOK action).

### Assistant open reason: `service_rec`

When the user taps "How urgent is this?" on the card or taps the ASK action on a push, the Assistant opens with `openReason: "service_rec"`. The app restarts the session for it only when the session has no conversation yet (empty pre-warmed `.ready`, not a P0 session, nothing being spoken); otherwise the reason is dropped. On AVX's side, every owner voice session with a live recommendation (with or without this open reason):
- gets a tagged, not-spoken note naming the fault system and the recommended visit
- Reads the Finding via `get_service_recommendation()` tool (available only in `vehicle_owner` sessions with a pinned VIN), which returns the urgency, safe-to-drive and coverage sentences and the `computed_at` timestamp

**Tool availability**: vehicle_owner only; VIN from the session context; with no live recommendation the tool answers a fixed "I don't have a service recommendation for your car right now." sentence.

### Alerts tab: concierge.service rendering

`concierge.service` Findings that pass the ServiceRecommendation guards render as `ServiceRecommendationCard` on the Alerts tab (same card as Home, with same actions and behavior). Expired or incomplete `concierge.service` findings render nothing (never `AVXFindingCard`). Other Finding kinds render as `AVXFindingCard`.

---

# Wake word ("Hey Meridian"): detection engine, App Intents, App Review

*Researched 2026-11-12 for spec `2026-11-12-hey-meridian` (prompt 468). Verified against
Xcode 27.0 (27A266a), iPhoneSimulator27.0.sdk, iOS 27.0 and 26.4 simulator runtimes, deployment
target iOS 18.0. "SDK header" means the file under
`Xcode.app/.../iPhoneSimulator27.0.sdk/System/Library/Frameworks/<Framework>.framework/`.
"Probe" means a throwaway simulator app run on 2026-11-12 (not committed); its results are
quoted below.*

## Engine options compared

| Option | Runs on the simulator here | Permission prompts | Network | Third-party runtime | Verdict |
|---|---|---|---|---|---|
| `SFSpeechRecognizer` with `requiresOnDeviceRecognition = true` | **No** (see probe) | Speech Recognition + Microphone | none when on-device is honoured | none | Not usable for this build: can't be live-checked or measured here |
| `SpeechAnalyzer` / `SpeechTranscriber` (iOS 26+) | **No** (see probe) | Speech Recognition + Microphone | asset download | none | Not usable: iOS 26+ only, and unavailable on these simulators |
| Create ML sound classifier (audio feature print) + SoundAnalysis | Yes | Microphone only | none | none | Tried and rejected: far too many false accepts on held-out voices (v1 94.5/h at 0.5 × 1, v2 126/h at 0.9 × 2) <!-- verify: grep -n "Model v1 rejected\|Create ML sound classifier abandoned" .kiro/specs/2026-11-12-hey-meridian/decisions.md --> |
| Keyword CNN trained with PyTorch, exported with coremltools, run with Core ML | Yes | Microphone only | none (Core ML runs locally; the framework has no network path) | none in the app (PyTorch/coremltools are development tools) | **Chosen** |
| openWakeWord | n/a | Microphone | none | ONNX or TFLite runtime | Rejected: code Apache-2.0, but its pre-trained models are CC BY-NC-SA 4.0 (non-commercial), and it needs a third-party runtime |
| sherpa-onnx keyword spotting | n/a | Microphone | none | onnxruntime (tens of MB) | Rejected: third-party runtime; the PRD prefers none |
| Picovoice Porcupine | n/a | Microphone | licence check | proprietary | Rejected: commercial engine (PRD) |

### `SFSpeechRecognizer` (Speech framework, iOS 10+; on-device iOS 13+)

- SDK header `SFSpeechRecognitionRequest.h`: `@property BOOL requiresOnDeviceRecognition API_AVAILABLE(ios(13))`;
  the request "only honors this setting if `supportsOnDeviceRecognition` is also `true`".
  `contextualStrings`, `shouldReportPartialResults`, `addsPunctuation` (iOS 16),
  `customizedLanguageModel` (iOS 17).
- SDK header `SFSpeechRecognizer.h`: "the framework stops speech recognition tasks that last longer
  than one minute"; WWDC 2019 session 256 says those limits don't apply on-device
  ([video](https://developer.apple.com/videos/play/wwdc2019/256/)). Either way a continuous listener
  must restart tasks.
- **Probe, iOS 27.0 simulator**: `isAvailable = true`, `supportsOnDeviceRecognition = true`.
  Authorization starts `.notDetermined`; the system prompt reads *"Speech data from this app will be
  sent to Apple to process your requests"* even though the request asks for on-device only (that
  text is fixed by the system; it would contradict the PRD's "nothing is sent" message).
  `simctl privacy` has no speech-recognition service; seeding the simulator's TCC database
  (`kTCCServiceSpeechRecognition`) authorizes it. Recognition then fails with
  `kLSRErrorDomain 201 "Siri and Dictation are disabled"`; after
  `defaults write com.apple.assistant.support "Dictation Enabled" -bool true` it fails with
  `kLSRErrorDomain 300 "Failed to initialize recognizer"`: the en-US ASR asset in the simulator is a
  cryptex disk image (`UC_SIRI_ASR_ASSISTANT_EN_US_..._Cryptex.dmg`) that `localspeechrecognition`
  can't open (`failed to parse json file .../mini.json: cannot open file`).
- **Probe, iOS 26.4 simulator**: `supportsOnDeviceRecognition = false`, every request
  `kLSRErrorDomain 102 "Failed to access assets"`.
- On a phone the owner must also have Siri/Dictation enabled (error 201 otherwise).

### `SpeechAnalyzer` / `SpeechTranscriber` (iOS 26+)

- Speech `swiftinterface`: `@available(anyAppleOS 26, *) final public actor SpeechAnalyzer`,
  `final public class SpeechTranscriber`, `AssetInventory`, `SpeechDetector` (voice activity only).
  The app's deployment target is 18.0, so it would also need an `SFSpeechRecognizer` fallback.
- **Probe, iOS 27.0 simulator**: `SpeechTranscriber.isAvailable = false`,
  `supportedLocale(equivalentTo: en-US) = nil`, `AssetInventory.status = .unsupported`,
  `assetInstallationRequest` throws `SFSpeechErrorDomain 4`.
  **iOS 26.4 simulator**: supported locale `en_US` but status `.unsupported`, install throws
  "not subscribed to transcription.en".

### Create ML sound classifier + SoundAnalysis (tried first, rejected)

- Create ML (macOS SDK `CreateML.swiftinterface`): `MLSoundClassifier(trainingData: .labeledDirectories(at:), parameters:)`;
  `ModelParameters(validation:maxIterations:overlapFactor:algorithm:featureExtractionTimeWindowSize:)`;
  `algorithm: .transferLearning(featureExtractor: .audioFeaturePrint(type: .sound, revision: 1), classifier: .multilayerPerceptron(layerSizes:))`;
  `write(to:metadata:)` writes the `.mlmodel`.
- SoundAnalysis (SDK headers `SNAnalyzer.h`, `SNClassifySoundRequest.h`, iOS 13+):
  `SNAudioStreamAnalyzer(format:)`, `add(_:withObserver:)`, `analyze(_:atAudioFramePosition:)`,
  `removeAllRequests()`, `completeAnalysis()`; `SNClassifySoundRequest(mlModel:)`, `overlapFactor`,
  `windowDuration` (iOS 15); observers get `SNClassificationResult` (`classifications`, `timeRange`).
  `SNAudioFileAnalyzer(url:)` runs the same request over a file (used by the accuracy check).
- Permissions: microphone only (`NSMicrophoneUsageDescription`, already present). No speech-recognition
  prompt, so the opt-in asks for exactly one permission, and nothing in the path can send audio.
- Measured on held-out voices it accepted far too much ordinary speech (v1: 94.5 false accepts per hour at
  0.5 × 1; v2: 126/h at 0.9 × 2; both rates used padded hours, so per hour of speech they were about twice
  that): the audio feature print is a sound-event embedding and doesn't separate words well. Create ML also
  crashed (stack overflow in NeuralNetworks) training on the 44,984-file window set.
  <!-- verify: grep -n "Model v1 rejected\|Create ML sound classifier abandoned\|Review cycle 3" .kiro/specs/2026-11-12-hey-meridian/decisions.md -->
  <!-- verify (padded hours, v1 and v2): git show 8c3133941:clients/ios/scripts/wakeword/evaluate.swift | grep -n "audioSeconds: Double(input.count)\|convSeconds += s.audioSeconds" -->

### PyTorch keyword model exported to Core ML (chosen)

Verified against the installed packages (`inspect.signature`, 2026-11-12): torch 2.7.1, coremltools 9.0
(warns that 2.7.0 is the newest torch it was tested with), numpy 2.2.6, Python 3.13 (coremltools 9.0 has no
3.14 wheels). Development only: nothing from them ships in the app.

- `coremltools.convert(model, source='auto', inputs=None, outputs=None, classifier_config=None,
  minimum_deployment_target=None, convert_to=None, compute_precision=None, ...)`, with
  `ct.TensorType(name=, shape=, dtype=, default_value=)` for the `audio` input and `scores` output.
  `convert_to="neuralnetwork"` refuses `minimum_deployment_target=ct.target.iOS15` or later ("must be
  'mlprogram'"), so the model targets `ct.target.iOS14` and saves as a single `.mlmodel` file. Its output
  shape is declared unspecified (`[]`), which is why `WakeWordModel` checks the score count with a real
  prediction at load.
- `torch.jit.trace` of the whole model (front end + CNN + softmax). The front end is a fixed convolution
  (Hann-windowed DFT kernels, 400-sample frames, 160 hop), a mel matrix, `log` and a mean subtraction, so
  it converts with ordinary layers and the phone computes the same features as training.
- `torch.backends.mps.is_available()` is true on this Mac; training on MPS takes seconds per epoch, on the CPU
  minutes (depthwise convolutions are slow there).
- In the app: `MLModel(contentsOf:configuration:)` with `computeUnits = .cpuOnly` (same numbers as the Mac
  evaluation; no float16), `MLMultiArray(shape: [1, 15600], dataType: .float32)` input,
  `MLDictionaryFeatureProvider`, output `featureValue(for: "scores")?.multiArrayValue`. Label order comes
  from the model's `creatorDefinedKey` metadata.
- Training data: synthesized with Amazon Polly only (`scripts/wakeword/synth.py`); no recorded or
  third-party speech, so there is no dataset licence to carry. Test voices are held out of training and of
  tuning. The corpus audio is regenerated from `corpus.json`, never committed.

## Power and latency

Apple publishes no power figures for any of these engines. What the design does about it:

- Listening only in the foreground with the screen on (a dash-mounted phone); the display dominates the
  phone's power draw there, and listening stops in the background (see App Review below).
- One small CNN inference per 0.1 s hop over a 0.975 s window, instead of continuous transcription (the
  simulator scored the 2,040 test utterances in 53 s of wall time).
  <!-- verify: grep -n "Simulator: 2,040 utterances" .kiro/specs/2026-11-12-hey-meridian/decisions.md -->
  The measured per-window inference time and the end-of-phrase-to-detection latency are recorded in
  the spec's `decisions.md` (accuracy check).

## Calls and interruptions

- CallKit (SDK headers `CXCallObserver.h`, `CXCall.h`, iOS 10+): `CXCallObserver().calls`,
  `CXCall.hasEnded`, `setDelegate(_:queue:)` with `callObserver(_:callChanged:)`. No entitlement
  needed to observe calls.
- `AVAudioSession.interruptionNotification` (`.began` / `.ended`) also fires when a call or Siri takes
  the audio session.

## App Intents (Siri: "Ask Meridian")

- AppIntents `swiftinterface`: `protocol AppShortcutsProvider { static var appShortcuts: [AppShortcut] }`;
  `AppShortcut(intent:phrases:shortTitle:systemImageName:)` (the init without `shortTitle`/`systemImageName`
  is deprecated since iOS 17). Phrases must contain `\(.applicationName)`; the app's
  `CFBundleDisplayName` is `Meridian`, so "Ask \(.applicationName)" is "Ask Meridian".
- `static var openAppWhenRun: Bool` (iOS 16+) brings the app to the foreground; it is deprecated in
  iOS 26 in favour of `static var supportedModes: IntentModes` (`.foreground`), which is
  `@available(anyAppleOS 26.0, *)`. With an iOS 18 deployment target the intent uses `openAppWhenRun`.
- From the lock screen, an intent that opens the app asks the owner to unlock first.
- Apple developer forum thread 835888 reports that Shortcuts and App Intents don't run on iOS 26/27
  simulators (title read from search results; the page itself refused automated access). So the
  intent's `perform()` is covered by unit tests, and running it by voice needs a phone.

## App Review constraints

[App Review Guidelines](https://developer.apple.com/app-store/review/guidelines/), read 2026-11-12:

- **2.5.4**: background services only for their intended purposes (VoIP, audio playback, location,
  ...). A background microphone kept open to listen for a wake word is not one of them, and
  developer-forum reports describe rejections for it
  ([770556](https://developer.apple.com/forums/thread/770556)). So: foreground only.
- **2.5.14**: apps must request explicit user consent and give a clear visual and/or audible indication
  when recording, including any use of the microphone. So: off by default, an explicit opt-in, an
  on-screen listening indicator whenever it listens (iOS also shows its own orange microphone dot).
- **2.4.2**: no rapid battery drain or excessive heat.
- **2.5.11**: Siri/Shortcuts phrases must relate to the app (the phrase uses the app's own name).

## Webp artwork as data assets (upgrade story, 2026-12-07)

The upgrade story's car images (`Assets.xcassets/UpgradeStoryCar<Colour><Angle>.dataset`) are webp files stored as
data sets, not image sets: asset-catalog image sets don't take webp, and the PNG equivalents are 4.6 MB against
560 KB. Load with `NSDataAsset(name:)?.data` and decode with `UIImage(data:)`, which decodes webp on iOS 14 and
later (Apple: [UIImage](https://developer.apple.com/documentation/uikit/uiimage), supported formats; verified by
`UpgradeStoryStyleTests.testEveryCarImageDecodes` in the iOS 27.0 simulator). `StoryCarImages` caches decoded
images in an `NSCache`.
