import SwiftUI

// MARK: - AVXCardsTab

/// AVX Findings + Actions card list, hosted by `AlertsTabView` (Task 1.2 decision:
/// absorb into `.alerts` rather than add a 7th tab).
///
/// Scaffolding (Task 2.2): rendered a placeholder section header + stub text.
/// Task 2.4 replaced that stub with real card rendering — findings via
/// `AVXFindingCard` (drill-down + approve wired), actions via the read-only
/// `AVXActionCard`. Owner approve/decline (`AVXIosOwnerActionCard`) is the
/// remaining piece; see the note at the call site for why it is not wired yet.
///
/// Integration note (Task 2.6): `AlertsTabView` will embed this view in a new
/// section below its existing DTC / Safety-event sections. `AVXCardsTab` is
/// self-contained — it manages its own ViewModel and refresh lifecycle.
struct AVXCardsTab: View {
    @Environment(AppSession.self) private var session
    let theme: TenantTheme

    /// Optional drill-down callback. Threaded from `MainTabView` via
    /// `AlertsTabView` to `AVXFindingCard.onDrillDown`. When the user
    /// taps "Ask assistant" on a card, this callback receives the
    /// `finding_id`; `MainTabView` responds by presenting `AssistantTabView`
    /// with `initialFindingId` pre-set. nil hides the drill-down button
    /// (preview / read-only path).
    var onDrillDown: ((String) -> Void)? = nil

    @State private var viewModel = AVXCardsViewModel()
    /// Non-nil when the booking sheet should be presented.
    /// Set by the "Book" tap on `ServiceRecommendationCard`; cleared by sheet dismissal.
    @State private var bookingModel: ServiceBookingSheetModel? = nil
    /// Finding ids hidden locally by the owner tapping "Not now" on a service rec card.
    @State private var hiddenServiceRecIds: Set<String> = []

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Image(systemName: "sparkles")
                    .foregroundStyle(theme.primary)
                Text("Agent Findings")
                    .font(.headline)
                Spacer()
            }
            // Task 2.4 — render the real cards. The ViewModel already produces a
            // single `cards` array (findings + actions, sorted descending by
            // updatedAt), so this view only switches on the case.
            //
            // Actions render through the READ-ONLY `AVXActionCard`, including
            // `ios-owner` ones. `AVXIosOwnerActionCard` is deliberately NOT used
            // yet: its Approve/Decline buttons call `onApprove?`/`onDecline?` via
            // optional chaining, so with no handler they would render and silently
            // do nothing — a dead affordance is worse than no affordance. The
            // ViewModel has no owner-action approve operation to wire them to
            // (`approve` is finding-scoped: findingId + target + kind + params).
            // Wiring those two callbacks is the remaining part of Task 2.4.
            //
            // `onDismiss` on a finding is likewise unwired: it hands back a
            // findingId while `viewModel.dismiss` takes an actionId. The card
            // self-hides via its own `isDismissed` state, so the button still
            // responds — it just does not persist.
            if viewModel.isLoading && viewModel.cards.isEmpty {
                ProgressView()
                    .controlSize(.small)
            } else {
                // "Not linked" comes only from an empty `standings`; an empty
                // Findings list with a standing is `noFindings`.
                if let notice = viewModel.notice {
                    Text(Self.text(for: notice))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                // A page cap, or records this build could not decode.
                if viewModel.someItemsHidden {
                    Text("Some agent cards aren't shown.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                ForEach(viewModel.cards) { card in
                    switch card {
                    case .finding(let finding):
                        // concierge.service findings with a valid ServiceRecommendation
                        // render as ServiceRecommendationCard — never AVXFindingCard
                        // (spec § F; routing verified by AVXCardsTab.rendering tests).
                        switch AVXCardsTab.rendering(for: finding, now: Date()) {
                        case .service(let rec):
                            if !hiddenServiceRecIds.contains(rec.findingId) {
                                ServiceRecommendationCard(
                                    rec: rec,
                                    onBook: { [rec] in
                                        guard case .signedIn(let token, _) = session.authState else { return }
                                        let client = session.makeClient({ token })
                                        bookingModel = ServiceBookingSheetModel(rec: rec) { findingId in
                                            try await client.bookRecommendation(findingId: findingId)
                                        }
                                    },
                                    onAsk: {
                                        AVXDeepLinkRouter.shared.openAssistant(openReason: "service_rec")
                                    },
                                    onNotNow: { [rec] in
                                        notNowForRec(rec)
                                    }
                                )
                            }
                        case .nothing:
                            // Expired or incomplete recommendation: show nothing, never the
                            // approve picker (spec § F).
                            EmptyView()
                        case .finding:
                            AVXFindingCard(
                                finding: finding,
                                theme: theme,
                                onDrillDown: onDrillDown,
                                onApprove: { findingId, targetSystem, actionKind, parameters in
                                    Task {
                                        await viewModel.approve(
                                            findingId: findingId,
                                            targetSystem: targetSystem,
                                            actionKind: actionKind,
                                            parameters: parameters
                                        )
                                    }
                                }
                            )
                        }
                    case .action(let action):
                        AVXActionCard(action: action, theme: theme)
                    }
                }
            }
        }
        // Same 16 pt inset as the Alerts tab's other section headers
        // (`.padding(.horizontal)` / `SectionCard`'s `.padding()`). Without it
        // the icon and cards sat flush against the screen edge.
        .padding(.horizontal)
        // Service booking sheet — presented by ServiceRecommendationCard's "Book" button.
        .sheet(item: $bookingModel) { model in
            ServiceBookingSheet(model: model)
        }
        // A service push presented while the app is open: reload the cards (o4 note F4).
        .onReceive(NotificationCenter.default.publisher(for: AppDelegate.serviceRecommendationPushed)) { _ in
            Task { await loadIfNeeded() }
        }
        .task {
            await loadIfNeeded()
            // APNs deep-link router path — card-selection half (Task F2.1):
            // When `AVXDeepLinkRouter.shared.openFindingId` is already set at
            // the time this view's .task fires (e.g. notification tap while the
            // app was backgrounded and `AlertsTabView` just appeared), select
            // the matching card and consume the deep-link token.
            // The `.onChange` below handles the case where `openFindingId`
            // becomes non-nil AFTER this task runs (e.g. notification tap while
            // the app is foregrounded and AlertsTabView is already visible).
            let router = AVXDeepLinkRouter.shared
            if let fid = router.openFindingId {
                viewModel.selectFinding(id: fid)
                router.consumeOpenFindingId()
            }
            // APNs deep-link router path — drill-down (Task 3.4 / Task 4.1):
            // when AVXDeepLinkRouter.shared.drillDownFindingId is set (via
            // AppDelegate → open(findingId:) + openDrillDown(findingId:)),
            // forward to the same onDrillDown callback that card taps use.
            // This ensures the APNs notification-tap path reaches the same
            // code path as a direct card drill-down, satisfying Accept #3.
            if let fid = router.drillDownFindingId {
                router.consumeDrillDownFindingId()
                onDrillDown?(fid)
            }
        }
        .onChange(of: AVXDeepLinkRouter.shared.openFindingId) { _, newId in
            // Navigation-tap path: `MainTabView` observed the same value and
            // switched to `.alerts`; now we are visible and can select the card.
            // Consume the token immediately so back-navigation cannot re-trigger.
            if let fid = newId {
                viewModel.selectFinding(id: fid)
                AVXDeepLinkRouter.shared.consumeOpenFindingId()
            }
        }
        .onChange(of: AVXDeepLinkRouter.shared.drillDownFindingId) { _, newId in
            if let fid = newId {
                AVXDeepLinkRouter.shared.consumeDrillDownFindingId()
                onDrillDown?(fid)
            }
        }
    }

    // MARK: - Service card routing

    /// How a `.finding` card renders in the AVX cards list.
    enum Rendering {
        /// A valid, unexpired `concierge.service` finding — render `ServiceRecommendationCard`.
        case service(ServiceRecommendation)
        /// A `concierge.service` finding that `ServiceRecommendation.from` refuses
        /// (expired or incomplete) — render nothing, never `AVXFindingCard` (spec § F).
        case nothing
        /// Any other finding kind — render `AVXFindingCard`.
        case finding
    }

    /// Returns the rendering decision for `finding`.
    ///
    /// Pure: depends only on `ServiceRecommendation.from(_:now:)` and
    /// `finding.findingKind`.  The body switches on this value so the view
    /// and the tests use the same decision.
    ///
    /// Tested in `ServiceBookingSheetModelTests`:
    /// - owner-service fixture before expiry → `.service`
    /// - same fixture with `expires_at` in the past → `.nothing`, never `.finding`
    /// - fixture with `owner_service.recommendation` evidence removed → `.nothing`
    /// - `finding_kind` changed to `health.brakes` → `.finding`
    static func rendering(for finding: AvxFinding, now: Date) -> Rendering {
        if let rec = ServiceRecommendation.from(finding, now: now) {
            return .service(rec)
        } else if finding.findingKind == .conciergeService {
            return .nothing
        } else {
            return .finding
        }
    }

    /// Returns `true` when `finding` is a valid, unexpired `concierge.service`
    /// Finding that should render as `ServiceRecommendationCard` rather than
    /// `AVXFindingCard`.
    ///
    /// Pure helper: delegates to `rendering(for:now:)`.
    /// Tested in `ServiceBookingSheetModelTests` with the owner-service fixture
    /// (true) and the same Finding with `finding_kind` changed to `health.brakes`
    /// (false).
    static func usesServiceCard(_ finding: AvxFinding, now: Date) -> Bool {
        if case .service = rendering(for: finding, now: now) { return true }
        return false
    }

    // MARK: - Private helpers

    /// Implements spec § Decision 6 for the Alerts tab: reads the action status fresh (as Home
    /// does), then delegates to `ServiceRecommendation.notNow(actionStatus:surface:)`.
    ///
    /// - hide=true  → inserts `rec.findingId` into `hiddenServiceRecIds`
    /// - dismiss=true → sends `POST /actions/{id}/dismiss`
    ///
    /// Card stays visible (no hide) unless the action is already executed/in_progress/completed,
    /// ensuring booking remains available after a stale-status "Not now" sequence.
    private func notNowForRec(_ rec: ServiceRecommendation) {
        guard case .signedIn(let token, _) = session.authState else { return }
        guard let sub = AVXCardsViewModel.actionsOwnerId(for: session) else { return }
        let client = session.makeClient({ token })
        Task {
            // Read actions fresh — same pattern as Home's `dismissServiceRecAction`.
            let action = try? await client.getActionsOwnerResponse(sub).actions
                .first(where: { $0.findingId == rec.findingId })
            let decision = ServiceRecommendation.notNow(
                actionStatus: action?.status.rawValue,
                surface: .alerts
            )
            if decision.hide { hiddenServiceRecIds.insert(rec.findingId) }
            if decision.dismiss, let action {
                await viewModel.dismiss(actionId: action.actionId, client: client)
            }
        }
    }

    // MARK: - Notice copy

    static func text(for notice: AVXCardsViewModel.Notice) -> String {
        switch notice {
        case .loadFailed: return "Couldn't load agent findings."
        case .notLinkedToVehicle: return "This account isn't linked to a vehicle, so there are no agent findings."
        case .noFindings: return "No agent findings right now."
        }
    }

    // MARK: - Private

    private func loadIfNeeded() async {
        guard case .signedIn(let token, _) = session.authState else { return }
        let client = session.makeClient({ token })
        // Findings take no identifier (`GET /findings/me`, standing derived
        // server-side). The Actions route still needs the caller's `sub`.
        guard let sub = AVXCardsViewModel.actionsOwnerId(for: session) else { return }
        await viewModel.refresh(actionsOwnerId: sub, client: client)
    }
}
