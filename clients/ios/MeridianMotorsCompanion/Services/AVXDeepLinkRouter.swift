import Foundation
import Observation
import UserNotifications
import os

// MARK: - AVXDeepLinkRouter
//
// Routes APNs tap-to-open notifications into the AVX Cards tab.
//
// **Design**
// `AppDelegate.userNotificationCenter(_:didReceive:withCompletionHandler:)` has no
// access to the SwiftUI `.environment(session)` subtree — it is a UIKit callback
// predating the App lifecycle. Rather than threading `AppSession` through `AppDelegate`,
// `AVXDeepLinkRouter` is an `@Observable` singleton that:
//
//  1. `AppDelegate.didReceive` calls `AVXDeepLinkRouter.shared.open(findingId:)` with
//     the `finding_id` from the notification payload.
//  2. `MainTabView` (or `AlertsTabView`) observes `AVXDeepLinkRouter.shared` and
//     responds to `openFindingId` by switching the active tab to `.alerts` and
//     highlighting the matching card.
//  3. After the navigation fires, the caller clears `openFindingId` via
//     `AVXDeepLinkRouter.shared.consumeOpenFindingId()` so back-navigation does
//     not re-trigger the deep link.
//
// **Group 4 hook (OUT OF SCOPE for Task 3.4)**
// The router also exposes a `drillDownFindingId: String?` property for the
// `AssistantTabView` pre-seeding path (Task 4.1). This property is declared here
// so the interface is visible to `AVXCardsViewModel` and `MainTabView` without
// requiring a later structural change, but it is NOT wired to `AssistantTabView`
// in Task 3.4 per the hard constraint: `Group 4 is OUT OF SCOPE`.
//
// Source: spec.md § Design → APNs client path; tasks.md Task 3.4 Accept #4, #5.

@Observable @MainActor
final class AVXDeepLinkRouter {

    // MARK: Shared instance (production path)
    static let shared = AVXDeepLinkRouter()

    // MARK: Published state

    /// Non-nil when a notification tap should navigate to the given Finding.
    /// Consumers: `AlertsTabView` (switches to `.alerts`, scrolls to card).
    /// Lifecycle: set by `open(findingId:)`, cleared by `consumeOpenFindingId()`.
    private(set) var openFindingId: String? = nil

    /// Hook for `AssistantTabView` pre-seeding (Task 4.1, OUT OF SCOPE for Task 3.4).
    /// Set when the user taps "Drill-down" on an `AVXFindingCard`. Cleared after the
    /// first `POST /assistant/chat` body carries `avx_finding_id` (Task 4.2).
    private(set) var drillDownFindingId: String? = nil

    // MARK: - Assistant open (P0 push path — spec 2026-11-05-avx-proactive-p0-alert § I)

    /// Non-nil when a P0 push notification tap should open the Assistant with the
    /// given open reason (e.g. `"p0_push"`).
    ///
    /// Set by `AppDelegate.userNotificationCenter(_:didReceive:)` when the
    /// notification payload has `severity == "p0"` or `open == "assistant"`.
    /// Observed by `MainTabView` which presents the Assistant cover and wires
    /// `vm.pendingOpenReason` before calling `vm.connect()`.
    ///
    /// Lifecycle: set by `openAssistant(openReason:)`, cleared by
    /// `consumeOpenAssistantReason()`. Pattern mirrors `openFindingId`.
    private(set) var openAssistantReason: String? = nil

    // MARK: - Service booking (spec 2026-11-12-owner-proactive-service § F)

    /// Non-nil when a service recommendation push tap should open the booking sheet
    /// for the given Finding. Set by `openServiceBooking(findingId:)`, cleared by
    /// `consumeOpenServiceBookingFindingId()`. Lifecycle mirrors `openFindingId`.
    private(set) var openServiceBookingFindingId: String? = nil

    // MARK: Private

    private let log = Logger(
        subsystem: "com.aws.meridianmotors.companion",
        category: "AVXDeepLinkRouter"
    )

    // MARK: Init (injectable for tests — not a singleton when injected)
    init() {}

    // MARK: - Open (APNs tap path)

    /// Called from `AppDelegate.userNotificationCenter(_:didReceive:withCompletionHandler:)`
    /// when a notification payload carries a `finding_id`.
    ///
    /// Sets `openFindingId`, which `AlertsTabView` observes. The observer switches the
    /// active tab to `.alerts` and highlights the matching card.
    func open(findingId: String) {
        log.info("🔔 AVXDeepLinkRouter: routing to finding_id=\(findingId, privacy: .public)")
        openFindingId = findingId
    }

    /// Clears `openFindingId` once the navigation has been performed.
    /// Called from the consuming view after it has switched to the AVX Cards tab.
    func consumeOpenFindingId() {
        openFindingId = nil
    }

    // MARK: - Drill-down (Group 4 hook, Task 4.1 — OUT OF SCOPE for Task 3.4)

    /// Called from `AVXFindingCard` when the user taps "Drill-down".
    /// `AssistantTabView` observes this and pre-seeds the next chat POST body.
    ///
    /// - Note: This method exists to expose the interface for Task 4.1 without
    ///   wiring `AssistantTabView` here. AppDelegate does NOT call this method.
    func openDrillDown(findingId: String) {
        log.info("🔔 AVXDeepLinkRouter: drill-down finding_id=\(findingId, privacy: .public)")
        drillDownFindingId = findingId
    }

    /// Clears `drillDownFindingId` after the first pre-seeded chat POST.
    /// Called from `AssistantTabView` (Task 4.2).
    func consumeDrillDownFindingId() {
        drillDownFindingId = nil
    }

    // MARK: - Assistant open (P0 push — spec 2026-11-05-avx-proactive-p0-alert § I)

    /// Called from `AppDelegate.userNotificationCenter(_:didReceive:)` when the
    /// notification payload signals a P0 push tap (`severity == "p0"` or
    /// `open == "assistant"`). `MainTabView` observes `openAssistantReason` and
    /// presents the Assistant cover, wiring `vm.pendingOpenReason` before connect.
    ///
    /// - Parameter openReason: `"p0_push"` for the P0 notification path.
    func openAssistant(openReason: String) {
        log.info("🔔 AVXDeepLinkRouter: opening assistant openReason=\(openReason, privacy: .public)")
        openAssistantReason = openReason
    }

    /// Clears `openAssistantReason` after the Assistant has been presented and the
    /// voice session started. Single-shot lifecycle matching `consumeOpenFindingId()`.
    func consumeOpenAssistantReason() {
        openAssistantReason = nil
    }

    // MARK: - Service booking (spec 2026-11-12-owner-proactive-service § F)

    /// Called when a service recommendation notification tap should open the booking
    /// sheet for the given Finding. `ServiceBookingSheet` observes this via
    /// `HomeTabView` / `AlertsTabView`. Lifecycle mirrors `open(findingId:)`.
    func openServiceBooking(findingId: String) {
        log.info("🔔 AVXDeepLinkRouter: opening service booking finding_id=\(findingId, privacy: .public)")
        openServiceBookingFindingId = findingId
    }

    /// Clears `openServiceBookingFindingId` after the booking sheet has been presented.
    func consumeOpenServiceBookingFindingId() {
        openServiceBookingFindingId = nil
    }

    // MARK: - Unified notification routing

    /// Single routing decision for all notification taps. Called from
    /// `AppDelegate.userNotificationCenter(_:didReceive:)` so the branching
    /// logic lives in one testable function rather than being duplicated in
    /// both the delegate and the tests.
    ///
    /// - `severity == "p0"` or `open == "assistant"` → `openAssistant(openReason: "p0_push")` (any action)
    /// - `open == "service_recommendation"` with non-empty `finding_id`:
    ///     - `actionIdentifier == "ASK"` → `openAssistant(openReason: "service_rec")`
    ///     - `actionIdentifier == "BOOK"` or default tap → `openServiceBooking(findingId:)`
    /// - `finding_id` present → `open(findingId:)`
    /// - Otherwise: no-op.
    ///
    /// - Parameter actionIdentifier: The `UNNotificationResponse.actionIdentifier`.
    ///   Defaults to `UNNotificationDefaultActionIdentifier` (body tap).
    func route(notification userInfo: [AnyHashable: Any],
               actionIdentifier: String = UNNotificationDefaultActionIdentifier) {
        let severity = userInfo["severity"] as? String
        let openDirective = userInfo["open"] as? String
        let findingId = userInfo["finding_id"] as? String

        // P0 branch first — wins for any action identifier.
        if severity == "p0" || openDirective == "assistant" {
            log.info("🔔 AVXDeepLinkRouter.route: P0 push → openAssistant(openReason: 'p0_push')")
            openAssistant(openReason: "p0_push")
            return
        }

        // Service recommendation tap — requires a non-empty finding_id.
        if openDirective == "service_recommendation", let fid = findingId, !fid.isEmpty {
            if actionIdentifier == "ASK" {
                log.info("🔔 AVXDeepLinkRouter.route: service_recommendation ASK → openAssistant(service_rec)")
                openAssistant(openReason: "service_rec")
            } else {
                // BOOK or default tap → open the booking sheet.
                log.info("🔔 AVXDeepLinkRouter.route: service_recommendation BOOK/tap → openServiceBooking")
                openServiceBooking(findingId: fid)
            }
            return
        }

        // Existing finding_id fallback.
        if let fid = findingId, !fid.isEmpty {
            log.info("🔔 AVXDeepLinkRouter.route: finding tap → open(findingId:)")
            open(findingId: fid)
        }
    }
}
