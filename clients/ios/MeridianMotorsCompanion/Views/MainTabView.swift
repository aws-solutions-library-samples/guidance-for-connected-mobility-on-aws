import SwiftUI

// MARK: - WakeWordPresentation

/// What `MainTabView` does with a pending "open the Assistant listening" request. MainTabView
/// calls `handle` and acts on the result, so the tests exercise the shipped decision.
enum WakeWordPresentation {
    enum Action: Equatable {
        /// Nothing pending (or it was stale and dropped).
        case none
        /// Open the Assistant cover, as the floating mic button does, then start listening.
        case present
        /// Siri asked while the Assistant is on screen: the open Assistant starts listening on
        /// its own session if that session is idle and wasn't opened by a P0 alert (PRD M5).
        /// Nothing is rebuilt, so no seed message or anchor is replayed.
        case listenInOpenAssistant
        /// A wake while the Assistant is up (listening pauses then, so only a race): ignored (PRD M4).
        case drop
    }

    /// Consumes the router's pending request and decides. Signed out, it leaves the request
    /// alone and does nothing (security review cycle 1 S1; MainTabView only shows signed in).
    @MainActor
    static func handle(router: WakeWordRouter, signedIn: Bool, assistantPresented: Bool) -> Action {
        guard signedIn else { return .none }
        guard let request = router.consume() else { return .none }
        guard assistantPresented else { return .present }
        return request.source == .siri ? .listenInOpenAssistant : .drop
    }
}

// MARK: - MainTabView

struct MainTabView: View {
    @Environment(AppSession.self) private var session
    @Environment(\.scenePhase) private var scenePhase
    @State private var telemetry = MockTelemetryClient()
    @State private var currentFrame = TelemetryFrame.green
    @State private var coordinator: TriageCoordinator?
    /// Presents Account as a sheet from the Home tab's toolbar, since it is no
    /// longer a tab. See the note where the Account tab used to be declared.
    @State private var showAccount = false

    // Controls which tab is currently active. Driven by TabView
    // .selection below so any view can programmatically jump to a
    // different tab (e.g. HomeTabView's critical-DTC banner tapping
    // into .alerts). Added 2026-05-04 to support the home-to-alerts
    // tap affordance.
    @State private var selectedTab: AppTab = .home

    // MARK: - Discover context state (spec 2026-08-04-cvx-oem-discover-order-meridian Group 4)
    //
    // Lifted to MainTabView so AssistantTabView receives them on every
    // open, regardless of which call site triggered the cover. Previously
    // the onOpenAssistant handler in buyFlowCover discarded these with
    // `_ = discoverSessionId` / `_ = focusedModelId`, so Discover context
    // never reached the assistant even though AssistantTabView declares
    // the props. Fixed here.
    @State private var assistantDiscoverSessionId: String? = nil
    @State private var assistantDiscoverFocusedModelId: String? = nil

    /// Identifiers for each tab so we can switch programmatically
    /// without relying on tag indices (which break if tabs reorder).
    ///
    /// 2026-05-06: Assistant was removed from the tab bar in favour of a
    /// floating mic button (see `AssistantFAB` below) that presents
    /// `AssistantTabView` as a full-screen cover. This matches the web
    /// CMS UI's floating-assistant pattern and frees the 6th tab slot so
    /// Account can stay on the bar instead of spilling into "More".
    ///
    /// 2026-07-28: 6th Buy tab added (spec `2026-07-28-cvx-discover-ios`).
    /// Conditionally included based on `session.layoutSegment.showsBuyTab`.
    /// Tenants with `showsBuyTab == false` (e.g. `.rental`) keep the 5-tab layout.
    enum AppTab: Hashable {
        case home, vehicle, alerts, service, account, buy
    }


    // MARK: - Buy-tab cover content

    /// DiscoverFlow, with the ConfiguratorFlow cover nested ON it rather than
    /// chained as a sibling on the TabView (see the Buy tab comment above for
    /// why). DiscoverFlow is a different view from the TabView, so it may own
    /// its own presentation modifier without conflicting.
    ///
    /// Buy tab body.
    ///
    /// Was DiscoverFlow directly, which dropped a prospective customer into an
    /// empty chat with no indication of what was on offer. Now a landing screen
    /// states what is available — offers, trade-in, the range, a test ride — and
    /// routes into the same conversation with the topic already framed.
    /// DiscoverFlow remains the only path to ConfiguratorFlow (spec constraint);
    /// BuyLandingView reaches it by presenting DiscoverFlow, not by bypassing it.
    private var buyFlowCover: some View {
        BuyLandingView(
            theme: theme,
            onConverge: { handoff in
                pendingHandoff = handoff
                showsConfiguratorFlow = true
            },
            onLeadCaptured: { _ in
                // Lead captured via Save/Info CTA — no navigation. DiscoverFlow
                // shows its own toast.
            },
            onOpenAssistant: { discoverSessionId, focusedModelId in
                assistantInitialMessage = nil
                assistantDiscoverSessionId = discoverSessionId
                assistantDiscoverFocusedModelId = focusedModelId
                assistantPresentationToken = UUID()
                assistantStartListening = false
                isAssistantPresented = true
            }
        ,
                // Read BEFORE `.onAppear` clears the badge. Evaluated at construction,
                // so there is no ordering dependency between this and the clear; the
                // view latches it on first appearance.
                arrivedWithRecommendation: session.buyBadgeCount > 0
            )
        // Clear the Buy badge when the content actually appears, NOT from
        // `.onChange(of: selectedTab)`. That binding does not fire for a tab
        // inside UIKit's "More" list — the documented cause of the 2026-07-28
        // blank-screen bug a few lines below. The tab bar is 5 items today so Buy
        // is visible, but tying badge-clearing to appearance means a future 6th
        // tab cannot silently strand the badge on forever.
        .onAppear { session.hasVisitedBuyTab = true }
        .fullScreenCover(isPresented: $showsConfiguratorFlow, onDismiss: {
            showsBuyFlow = false
            pendingHandoff = nil
        }) {
            ConfiguratorFlow(
                theme: theme,
                handoff: pendingHandoff,
                onAskAssistant: { primedMessage in
                    // Step 1 / Step 3 primed-prompt chips → open assistant
                    // with a focused seed message. Mirrors onAskAboutDtc /
                    // onBookService; does NOT duplicate assistant plumbing.
                    NSLog("🛒 CFG: onAskAssistant primedLen=%d", primedMessage.count)
                    assistantInitialMessage = primedMessage
                    assistantDiscoverSessionId = nil
                    assistantDiscoverFocusedModelId = nil
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                }
            )
        }
    }

    // MARK: - Buy / Discover / Configurator flow state
    // (spec 2026-07-28-cvx-discover-ios, Group 3 Task 3 + Acquire Group 3 Task 5)

    /// Controls the Buy-tab full-screen cover which opens DiscoverFlow.
    /// The tab item tap drives `selectedTab = .buy`; the cover is
    /// presented separately so it can be dismissed without changing tabs.
    @State private var showsBuyFlow: Bool = false

    /// Handoff from DiscoverFlow → ConfiguratorFlow. Non-nil when the
    /// user has tapped "Let's build this" and DiscoverFlow fired onConverge.
    @State private var pendingHandoff: DiscoverHandoff? = nil

    /// Controls the nested ConfiguratorFlow cover. Presented on top of
    /// DiscoverFlow (via the outer .fullScreenCover chain) when the user
    /// converges from Discover.
    ///
    /// Architecture note: we use a separate Bool + DiscoverHandoff pair
    /// rather than `Binding<DiscoverHandoff?>` because iOS 16+
    /// `.fullScreenCover(item:)` tears down the sheet on nil which
    /// adds an unwanted animation gap between Discover and Configurator.
    /// Using a stable Bool keeps the transition seamless.
    @State private var showsConfiguratorFlow: Bool = false

    /// Presented full-screen when the user taps the floating mic. Bound
    /// to `.fullScreenCover` below; the cover hosts the existing
    /// `AssistantTabView` unchanged so its lifecycle, reasoning drawer,
    /// and chat card keep working.
    @State private var isAssistantPresented: Bool = false
    /// Owner proactive service: the booking sheet a service push opened (spec § F).
    @State private var pushedServiceBookingModel: ServiceBookingSheetModel?

    /// Optional text seed for the next assistant presentation. When the
    /// Book Service CTA on Service/Dealer tab opens the assistant, it
    /// stashes a primed prompt here ("I'd like to book a service
    /// appointment") so Nova starts the conversation as if the driver
    /// had spoken it. Cleared after the cover dismisses so a subsequent
    /// FAB tap opens with a clean slate.
    @State private var assistantInitialMessage: String? = nil

    /// Optional AVX Finding ID pre-seed for the next assistant presentation.
    /// Set when the user taps "Ask assistant" on an `AVXFindingCard` via
    /// the onDrillDown chain: AVXFindingCard → AVXCardsTab → AlertsTabView →
    /// MainTabView. Cleared on cover dismiss so a subsequent FAB tap opens
    /// with a clean slate. See `AssistantTabView.initialFindingId` for the
    /// transmission-blocked context (Task 4.2 [!]).
    @State private var assistantInitialFindingId: String? = nil

    /// Open reason from a P0 push notification tap. Set when
    /// `AVXDeepLinkRouter.shared.openAssistantReason` fires; passed to
    /// `AssistantTabView` as `openReason`. Cleared on cover dismiss.
    @State private var assistantOpenReason: String? = nil

    /// Bumped every time the assistant cover is presented. Applied as
    /// `.id(...)` on `AssistantTabView` so SwiftUI tears down and
    /// rebuilds the view from scratch on each open instead of reusing
    /// the cached body. Without this, closing the cover (X button)
    /// and reopening retained stale state (transcript, scroll
    /// position, in-flight tool drawer state, primed initialMessage
    /// echoing into the new session). Bumping the id triggers a
    /// fresh init → AssistantTabView's own .task / @State / scroll
    /// containers all reset cleanly.
    @State private var assistantPresentationToken: UUID = UUID()

    // MARK: - Wake word (Task 3.1)

    /// The app's one controller (created once, not per MainTabView init).
    private var wakeWordController: WakeWordController { WakeWordController.shared }

    /// True from the moment the Assistant cover starts closing until its voice session has
    /// been torn down and re-warmed. That teardown deactivates the shared audio session,
    /// which would silently stop a listener started during it, so the wake word counts the
    /// Assistant as still open until then.
    @State private var assistantClosing = false
    /// Bumped to let one close's timer or teardown clear only its own hold.
    @State private var assistantCloseGeneration = 0
    /// Bumped when Siri asks an already-open Assistant to listen (it calls talkStart in place).
    @State private var assistantListenToken: UUID?

    /// Set `true` when the cover is opened via a wake-word listen request so
    /// `AssistantTabView` knows to call `talkStart()` once after connecting.
    /// Cleared in the cover's `onDismiss`.
    @State private var assistantStartListening: Bool = false

    /// Filter selection for the Alerts tab's DTC section. Lifted to
    /// MainTabView so external nav (Home tab's "X high-severity
    /// alerts" banner) can pick the right filter when jumping over —
    /// without this, tapping a "high-severity" banner landed on
    /// Alerts with the default Critical filter and the user saw
    /// "no alerts" because nothing matched. AlertsTabView consumes
    /// this via @Binding.
    @State private var alertsDtcFilter: DtcFilter = .critical

    /// Keyboard visibility — the FAB hides while the on-screen keyboard
    /// is up so it doesn't sit on top of the suggestion bar or cover
    /// input-adjacent controls. Updated via Notification observers in
    /// `.onReceive` handlers below.
    @State private var isKeyboardVisible: Bool = false

    private var theme: TenantTheme { TenantTheme.from(session.tenantConfig) }

    var body: some View {
        TabView(selection: $selectedTab) {
            HomeTabView(
                frame: currentFrame,
                theme: theme,
                onJumpToAlerts: { filter in
                    // Set the desired filter BEFORE switching tabs so
                    // the Alerts tab renders with the right rows from
                    // the first frame, not after a flicker. The
                    // banner-tap UX promises "see these alerts now",
                    // and Critical-as-default would silently filter
                    // them out otherwise.
                    if let filter { alertsDtcFilter = filter }
                    selectedTab = .alerts
                },
                onOpenBuyTab: {
                    // Selecting .buy is enough — the Buy tab renders
                    // DiscoverFlow as its content directly, so there is
                    // no cover to present here.
                    selectedTab = .buy
                },
                onOpenService: {
                    // Home's hero action row routes here rather than presenting
                    // its own booking flow — the Service tab already owns
                    // appointments and history, and duplicating that surface on
                    // Home is what the 2026-08-19 consolidation removed.
                    selectedTab = .service
                },
                onOpenAccount: { showAccount = true },
                onAskAssistant: { primedMessage in
                    // Same mechanism as ConfiguratorFlow's primed prompts — seeds the
                    // assistant and presents it; does not duplicate assistant plumbing.
                    NSLog("🩺 HOME: health onAskAssistant primedLen=%d", primedMessage.count)
                    assistantInitialMessage = primedMessage
                    assistantDiscoverSessionId = nil
                    assistantDiscoverFocusedModelId = nil
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                }
            )
                .tabItem { Label("Home", systemImage: "house.fill") }
                .tag(AppTab.home)
            VehicleTabView(
                frame: currentFrame,
                theme: theme,
                onAskAssistant: { primedMessage in
                    // Escalation-recommendation card (CVX spec 2026-09-23,
                    // Task 3.1). Opens a fresh assistant session, which is
                    // where a verdict is re-checked and the handoff offered.
                    NSLog("🎤 MTV: vehicle-tab onAskAssistant primedLen=%d",
                          primedMessage?.count ?? 0)
                    assistantInitialMessage = primedMessage
                    assistantInitialFindingId = nil
                    assistantDiscoverSessionId = nil
                    assistantDiscoverFocusedModelId = nil
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                }
            )
                .tabItem { Label("Vehicle", systemImage: "car.fill") }
                .tag(AppTab.vehicle)
            AlertsTabView(
                theme: theme,
                onAskAboutDtc: { primedMessage in
                    // Tapping the (i) button on a DTC row jumps to
                    // the assistant cover with a question pre-armed
                    // about that specific fault — same mechanism the
                    // Service tab's Book Service CTA uses.
                    //
                    // `🎤 MTV:` (MainTabView) is the diagnostic prefix
                    // for cover-presentation events; added 2026-05-27
                    // while diagnosing Bug A
                    // (cvx/issues/2026-05-27-ios-bidi-websocket-not-connected).
                    NSLog("🎤 MTV: onAskAboutDtc primedLen=%d voiceSessionExists=%@",
                          primedMessage.count,
                          session.voiceSession == nil ? "no" : "yes")
                    assistantInitialMessage = primedMessage
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                },
                onDrillDown: { findingId in
                    // "Ask assistant" drill-down from AVXFindingCard.
                    // Same three-step mechanism as the other assistant call sites:
                    //   1. Set the seed property (initialFindingId).
                    //   2. Bump the presentation token so SwiftUI tears down any
                    //      prior AssistantTabView state (transcript, scroll, primed
                    //      message echo from the previous session).
                    //   3. Present the cover.
                    // NOTE: assistantInitialMessage is NOT set here — we are
                    // pre-seeding via initialFindingId only. The initialMessage
                    // text-seed path is reserved for narration priming (DTC ⓘ,
                    // Book Service CTA) and must not be confused with the
                    // structured AVX context field. See Task 4.2 [!].
                    NSLog("🎤 MTV: onDrillDown findingId=%@ voiceSessionExists=%@",
                          findingId,
                          session.voiceSession == nil ? "no" : "yes")
                    assistantInitialFindingId = findingId
                    assistantInitialMessage = nil
                    assistantDiscoverSessionId = nil
                    assistantDiscoverFocusedModelId = nil
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                },
                dtcFilter: $alertsDtcFilter
            )
                .tabItem { Label("Alerts", systemImage: "bell.fill") }
                // Badge = critical DTCs + unreviewed safety events (last 7d).
                // iOS hides the badge automatically when the value is 0, so we
                // don't need to conditionally apply the modifier.
                .badge(session.alertsBadgeCount)
                .tag(AppTab.alerts)
            // Service tab split out of Alerts on 2026-05-06 — upcoming
            // + historical service rows live here so Alerts can focus on
            // real-time driver signals (faults, safety events, triage).
            //
            // Per-persona label: OEM tenants ("OEM Owner Connect", etc.)
            // see this tab as "Dealer" with a building icon, since their
            // drivers are routed to authorized dealerships rather than a
            // generic service center. Fleet/rental keep the original
            // wrench label. Driven by AppSession.layoutSegment, which
            // reads tenantConfig.segment.
            ServiceTabView(
                theme: theme,
                onBookService: { primedMessage in
                    // Service/Dealer tab "Book Service" CTA opens the
                    // assistant with a primed prompt so Nova begins the
                    // conversation as if the driver had spoken it.
                    // The cover handler reads `assistantInitialMessage`
                    // and clears it on dismiss.
                    NSLog("🎤 MTV: onBookService primedLen=%d voiceSessionExists=%@",
                          primedMessage.count,
                          session.voiceSession == nil ? "no" : "yes")
                    assistantInitialMessage = primedMessage
                    assistantPresentationToken = UUID()
                    assistantStartListening = false
                    isAssistantPresented = true
                }
            )
                .tabItem {
                    Label(
                        session.layoutSegment.serviceTabLabel,
                        systemImage: session.layoutSegment.serviceTabSymbol
                    )
                }
                .tag(AppTab.service)
            // MARK: - Buy tab (conditional on layoutSegment)
            //
            // Declared BEFORE Account deliberately. iPhone's tab bar shows at
            // most 5 items; with 6 tabs iOS moves the overflow into a system
            // "More" list. Buy is the primary surface for the Discover/Acquire
            // demo, so it takes a visible slot and Account (secondary) is the
            // one allowed to fall into More.
            //
            // The body renders DiscoverFlow DIRECTLY rather than a transparent
            // placeholder plus a `.fullScreenCover` keyed off `selectedTab`.
            //
            // Fixed 2026-07-28 (second pass): the placeholder+cover approach
            // depended on `.onChange(of: selectedTab)` firing. That never
            // happens for a tab inside the "More" list — UIKit pushes the
            // tab's view onto the More navigation stack instead of updating
            // SwiftUI's selection binding. Result: `Color.clear` was pushed,
            // `showsBuyFlow` stayed false, the cover never presented, and the
            // user got a blank screen with no error and no log line. Rendering
            // real content in the tab body removes the dependency on selection
            // entirely, so the tab works whether it is visible or in More.
            if session.layoutSegment.showsBuyTab {
                buyFlowCover
                    .tabItem {
                        Label(
                            session.layoutSegment.buyTabLabel,
                            systemImage: session.layoutSegment.buyTabSymbol
                        )
                    }
                    // Badge = an unseen recommendation. Same convention as the
                    // Alerts tab: iOS hides a zero badge, so no conditional
                    // modifier is needed. This is deliberately NOT cleared by
                    // dismissing Home's offer card — swiping that off means "not
                    // here", and the badge is what keeps the recommendation
                    // findable rather than lost.
                    .badge(session.buyBadgeCount)
                    .tag(AppTab.buy)
            }

            // Account is NO LONGER a tab (moved 2026-08-18). It is reached from a
            // profile button in the Home tab's toolbar and presented as a sheet —
            // see `showAccount` below.
            //
            // Why it moved: with Account present this TabView declared SIX tabs, and
            // iOS only renders five. UIKit collapsed the overflow into a "More" list,
            // which put the Buy tab — a primary surface — behind an extra tap AND
            // inside the navigation stack that broke selection binding once already
            // (see the long note on the Buy tab above). Dropping to five tabs removes
            // the More list entirely, so that hazard cannot recur.
            //
            // Account is the right one to move: it is visited rarely, holds no
            // time-sensitive content, and a profile button is where iOS users already
            // look for sign-out.
        }
        .tint(theme.primary)
        .sheet(isPresented: $showAccount) {
            AccountTabView(
                telemetry: telemetry,
                theme: theme,
                coordinator: coordinator,
                wakeWordController: wakeWordController,
                onTenantSwitch: { newTenantId in
                    await loadTenantConfig(tenantId: newTenantId)
                }
            )
        }
        // MARK: - Buy tab intercept
        //
        // When the user taps the Buy tab, intercept the selection and
        // immediately open DiscoverFlow as a full-screen cover. The tab's
        // placeholder content (Color.clear) never renders to the user.
        //
        // Path B mock: if `session._pathBActive == true` (set by
        // PresenterControls), the cover opens in warm-start mode — same
        // DiscoverFlow view, different greeting + primed prompts driven by
        // `session._pathBActive` / `session._personaHint`.
        .onChange(of: selectedTab) { newTab in
            if newTab == .buy {
                showsBuyFlow = true
                NSLog("🛒 BUY: tab selected — showsBuyFlow=true segment=%@ label=%@",
                      session.layoutSegment.rawValue,
                      session.layoutSegment.buyTabLabel)
                // Keep tab selection visual on .buy so the tab bar icon
                // stays highlighted while the cover is up. Don't reset to
                // another tab — the user came here deliberately.
            }
        }
        // MARK: - APNs deep-link: tab switch (F2.1)
        //
        // When a notification tap sets `AVXDeepLinkRouter.openFindingId`, this
        // observer switches the active tab to `.alerts` so the user lands on
        // the AVX Cards surface. The card-selection half (highlighting the
        // specific finding) is handled in `AVXCardsTab.onChange(of: openFindingId)`
        // — which consumes the token after selecting the card. This observer
        // does NOT consume `openFindingId` so that `AVXCardsTab` still sees it.
        //
        // Two-step design (must not collapse):
        //   1. `open(findingId:)` → `openFindingId` → tab switch + card highlight
        //      (this block + AVXCardsTab.onChange).
        //   2. User taps drill-down on the highlighted card → `openDrillDown(findingId:)` /
        //      `onDrillDown` callback → `AssistantTabView` with `initialFindingId`.
        // AppDelegate calls `open(findingId:)`, NOT `openDrillDown(findingId:)`.
        // Conflating the two would auto-launch the Assistant on every notification tap.
        .onChange(of: AVXDeepLinkRouter.shared.openFindingId) { _, newId in
            if newId != nil {
                NSLog("🔔 MTV: openFindingId set — switching to .alerts for deep-link navigation")
                selectedTab = .alerts
            }
        }
        // MARK: - Path B persistent toast
        //
        // Visible app-wide (overlay on MainTabView) whenever a presenter has
        // selected `pathBReturningOwnerWarm` in PresenterControls. Reminds
        // the presenter that the warm-start mock is active.
        .overlay(alignment: .top) {
            if session._pathBActive {
                Text("Path B (warm)")
                    .font(.caption.bold())
                    .foregroundStyle(.white)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 6)
                    .background(Capsule().fill(Color.indigo.opacity(0.9)))
                    .padding(.top, 8)
                    .transition(.move(edge: .top).combined(with: .opacity))
                    .accessibilityLabel("Path B warm-start mock is active")
                    .allowsHitTesting(false)
            }
        }
        .animation(.easeInOut(duration: 0.25), value: session._pathBActive)
        // "Hey Meridian" listening indicator (Task 3.1).
        // Visible whenever the wake-word listener is running. Satisfies App Review
        // 2.5.14 (visible indicator required whenever audio listening is active).
        // Floating mic-button overlay. Sits above the tab bar on every
        // signed-in screen so the assistant is always one tap away.
        // Hidden when the keyboard is up (to avoid overlapping the
        // system suggestion bar) and while the full-screen assistant
        // cover is already showing (redundant + distracting).
        .overlay(alignment: .bottomTrailing) {
            if !isKeyboardVisible && !isAssistantPresented {
                AssistantFAB(
                    theme: theme,
                    isActive: assistantSessionActive,
                    onTap: {
                        // Each FAB tap rebuilds the cover from scratch
                        // — see assistantPresentationToken docstring.
                        NSLog("🎤 MTV: FAB onTap voiceSessionExists=%@ alreadyPresented=%@",
                              session.voiceSession == nil ? "no" : "yes",
                              "\(isAssistantPresented)")
                        assistantPresentationToken = UUID()
                        assistantStartListening = false
                        isAssistantPresented = true
                    }
                )
                .padding(.trailing, 20)
                // Clear the tab bar. Standard iOS tab bar height is 49pt
                // + safe-area inset; 80pt total keeps the FAB above it
                // on every device without a hard-coded safe-area math.
                .padding(.bottom, 80)
                .transition(.scale.combined(with: .opacity))
            }
        }
        .animation(.easeInOut(duration: 0.18), value: isKeyboardVisible)
        .animation(.easeInOut(duration: 0.18), value: isAssistantPresented)
        .fullScreenCover(isPresented: $isAssistantPresented, onDismiss: {
            NSLog("🎤 MTV: cover onDismiss voiceSessionExists=%@",
                  session.voiceSession == nil ? "no" : "yes")
            // Clear the seed so the next FAB tap opens a clean session.
            // (Without this, a fresh tap would re-prime the same prompt.)
            assistantInitialMessage = nil
            // Clear AVX drill-down seed so the next FAB tap opens with
            // no pre-seeded finding context. Mirrors assistantInitialMessage
            // clearing above. See AssistantTabView.initialFindingId doc comment
            // for the transmission-blocked context (Task 4.2 [!]).
            assistantInitialFindingId = nil
            // Clear open reason from P0 push so re-open via FAB is plain.
            assistantOpenReason = nil
            // Reset wake-word auto-listen flag so the next FAB open doesn't
            // inherit it and trigger an unexpected talkStart.
            assistantStartListening = false
            // Clear Discover context so a plain FAB tap doesn't carry
            // stale session/model context from a prior Discover flow.
            assistantDiscoverSessionId = nil
            assistantDiscoverFocusedModelId = nil
            // Tear down the live voice session so the next time the
            // user opens the assistant they get a brand-new
            // conversation — fresh transcript, fresh tool history,
            // fresh Nova session.
            //
            // Race-proofing this is fiddly because the user can tap
            // the FAB to re-open the cover at any moment, including
            // while the old session is still tearing down or while
            // a re-warm is in progress. Without care, two
            // VoiceSessionViewModels end up racing for the same
            // AgentCore bidi session and both fail with
            // "Connection X: received failure notification" +
            // "Send failed with error 'Socket is not connected'".
            //
            // Three steps to avoid that:
            //
            //   1. Snap session.voiceSession to nil RIGHT NOW
            //      (synchronously on the main actor) so any racing
            //      FAB tap that opens AssistantTabView sees nil and
            //      falls into the "create my own fresh VM" branch
            //      instead of using the dying VM.
            //   2. Disconnect the old VM in a background Task so
            //      we don't block UI dismissal. iOS'
            //      URLSessionWebSocketTask close handshake completes
            //      on its own thread.
            //   3. After a small grace period for the OS-level
            //      socket cleanup, re-warm a fresh global
            //      voiceSession ONLY IF the user hasn't already
            //      re-opened the cover. If they have, the cover's
            //      own AssistantTabView already owns a fresh VM
            //      and we don't want a second one fighting it.
            let oldVM = session.voiceSession
            session.voiceSession = nil
            let closeGeneration = assistantCloseGeneration
            Task { @MainActor in
                NSLog("🎤 MTV: cover-dismiss tear-down task — disconnecting oldVM")
                await oldVM?.disconnect()
                NSLog("🎤 MTV: cover-dismiss oldVM disconnected, sleeping 300ms")
                // 300ms is empirically enough on simulator + real
                // hardware for the OS to fully release the
                // outgoing TCP socket before we open a new one.
                // Without this, "Connection X failure" pops up
                // because the new WebSocket connects while the
                // old socket is still in TCP CLOSE_WAIT.
                try? await Task.sleep(nanoseconds: 300_000_000)
                if !isAssistantPresented {
                    NSLog("🎤 MTV: cover-dismiss re-warming fresh voice session")
                    await session.warmVoiceSession()
                } else {
                    NSLog("🎤 MTV: cover-dismiss skip re-warm — cover already re-presented")
                }
                // The old session's teardown (which deactivates the audio session) is done:
                // the wake word may listen again (unless a later close owns the hold now).
                if assistantCloseGeneration == closeGeneration {
                    assistantClosing = false
                    pushWakeWordInputs()
                }
            }
        }) {
            // AssistantTabView brings its own NavigationStack + nav
            // title, so we pass an `onClose` callback and let it render
            // the X button in its own toolbar rather than wrapping in
            // another nav stack or overlaying on top of the nav bar.
            AssistantTabView(
                theme: theme,
                onClose: { isAssistantPresented = false },
                onNavigateToService: {
                    selectedTab = .service
                },
                initialMessage: assistantInitialMessage,
                discoverSessionId: assistantDiscoverSessionId,
                discoverFocusedModelId: assistantDiscoverFocusedModelId,
                initialFindingId: assistantInitialFindingId,
                openReason: assistantOpenReason,
                startListening: assistantStartListening,
                listenToken: assistantListenToken
            )
            // Force a fresh init each time the cover opens. SwiftUI
            // would otherwise keep the previous AssistantTabView state
            // (transcript, scroll, drawer, primed message echo) alive
            // across X-close → reopen, which produced "ghost" content
            // appearing in the second session. The token is bumped at
            // every open site (FAB, DTC ⓘ, Service Book CTA).
            .id(assistantPresentationToken)
        }
        .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardWillShowNotification)) { _ in
            isKeyboardVisible = true
        }
        .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardWillHideNotification)) { _ in
            isKeyboardVisible = false
        }
        // P0 push: observe AVXDeepLinkRouter.openAssistantReason and present
        // the Assistant cover with the reason. Consumed immediately (single-shot).
        // `.onAppear` handles cold-launch (reason already set when the view first
        // renders from a push-tap); `.onChange` handles hot-launch (reason set
        // while the app is foregrounded). Both delegate to the same private func.
        .onAppear {
            openAssistantIfReasonSet()
            pushWakeWordInputs()
            handleWakeWordPending()
        }
        .onChange(of: AVXDeepLinkRouter.shared.openAssistantReason) { _, _ in
            openAssistantIfReasonSet()
        }
        // Service push (BOOK action or body tap): open the confirmation sheet for that Finding.
        .onAppear { openServiceBookingIfSet() }
        .onChange(of: AVXDeepLinkRouter.shared.openServiceBookingFindingId) { _, _ in
            openServiceBookingIfSet()
        }
        .sheet(item: $pushedServiceBookingModel) { model in ServiceBookingSheet(model: model) }
        // MARK: - Wake word controller update hooks (Task 3.1)
        .onChange(of: scenePhase) { _, newPhase in
            pushWakeWordInputs()
            if newPhase == .active {
                wakeWordController.sceneBecameActive()
            }
        }
        .onChange(of: isAssistantPresented) { _, presented in
            if !presented {
                assistantClosing = true
                assistantCloseGeneration += 1
                let generation = assistantCloseGeneration
                // Safety net: never hold the wake word off for long if onDismiss misbehaves.
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: 15_000_000_000)
                    if assistantClosing, !isAssistantPresented, assistantCloseGeneration == generation {
                        assistantClosing = false
                        pushWakeWordInputs()
                    }
                }
            }
            pushWakeWordInputs()
        }
        .onChange(of: wakeWordSessionBusy) { _, _ in pushWakeWordInputs() }
        .onChange(of: WakeWordRouter.shared.pending) { _, _ in
            handleWakeWordPending()
        }
        // Signing out removes MainTabView: stop listening before the controller goes away.
        .onDisappear {
            wakeWordController.update { $0.signedIn = false }
        }
        .task {
            await loadTenantConfig(tenantId: session.activeTenantId)
            bootCoordinator()
            for await frame in telemetry.frames {
                await MainActor.run { self.currentFrame = frame }
                if let coordinator {
                    await coordinator.consider(frame: frame)
                }
            }
        }
    }

    /// Present the booking sheet for the Finding a service push named. Consumed at once
    /// (single-shot); a Finding that is gone or expired opens nothing.
    private func openServiceBookingIfSet() {
        guard let findingId = AVXDeepLinkRouter.shared.openServiceBookingFindingId else { return }
        AVXDeepLinkRouter.shared.consumeOpenServiceBookingFindingId()
        guard case .signedIn(let token, _) = session.authState else { return }
        let client = session.makeClient({ token })
        Task { @MainActor in
            guard let rec = await ServiceRecommendation.fetch(findingId: findingId, client: client) else {
                NSLog("🔔 MTV: service push — recommendation gone or expired; no sheet")
                return
            }
            pushedServiceBookingModel = ServiceBookingSheetModel(rec: rec) {
                try await client.bookRecommendation(findingId: $0)
            }
        }
    }

    /// Returns `true` when a `service_rec` open should be silently consumed because
    /// the Assistant cover is already on screen (or closing). Prevents reconnecting
    /// a live session by bumping the presentation token while the cover is up.
    ///
    /// Pure function — no side effects — so it can be unit-tested without spinning
    /// up the full view hierarchy.
    internal static func serviceRecShouldSkipPresent(
        reason: String,
        isPresented: Bool,
        isClosing: Bool
    ) -> Bool {
        // Skip only while the Assistant is on screen.  While `assistantClosing` there
        // is no live session to protect (onDismiss already set session.voiceSession = nil
        // and the old VM is tearing down), so a service_rec open should present normally.
        // review cycle 2 W3: previously `(isPresented || isClosing)` — the `isClosing`
        // half was wrong and dropped taps silently during the ~300 ms close window.
        reason == "service_rec" && isPresented
    }

    /// Present the Assistant cover if `AVXDeepLinkRouter.openAssistantReason` is set.
    /// Called from both `.onAppear` (cold launch — reason already set before the view
    /// first renders) and `.onChange(of: openAssistantReason)` (hot launch — reason
    /// set while the app is foregrounded).  Consumed immediately (single-shot).
    ///
    /// For `service_rec`: if the Assistant is already presented, the reason is consumed
    /// and logged without bumping the presentation token — the live session is not
    /// restarted.  While closing (`assistantClosing`) the session is already torn down
    /// and a service_rec open presents normally.
    private func openAssistantIfReasonSet() {
        guard let reason = AVXDeepLinkRouter.shared.openAssistantReason else { return }
        if MainTabView.serviceRecShouldSkipPresent(
            reason: reason,
            isPresented: isAssistantPresented,
            isClosing: assistantClosing
        ) {
            AVXDeepLinkRouter.shared.consumeOpenAssistantReason()
            NSLog("🎤 MTV: service_rec — assistant already presented; "
                  + "consuming reason without bumping token (C1 fix, cycle-2 W3)")
            return
        }
        assistantOpenReason = reason
        AVXDeepLinkRouter.shared.consumeOpenAssistantReason()
        assistantPresentationToken = UUID()
        assistantStartListening = false
        isAssistantPresented = true
    }

    // MARK: - Wake word helpers (Task 3.1)

    /// True when the voice session counts as "busy" for the gate (pre-warmed idle doesn't).
    private var wakeWordSessionBusy: Bool {
        guard let vm = session.voiceSession else { return false }
        return WakeWordGate.isSessionBusy(
            state: vm.state,
            isTalking: vm.isTalking,
            handoffActive: vm.handoffIsActive,
            callbackRinging: vm.isCallbackRinging
        )
    }

    /// Push the latest inputs into the controller.
    private func pushWakeWordInputs() {
        wakeWordController.update {
            if case .signedIn = session.authState { $0.signedIn = true } else { $0.signedIn = false }
            $0.appActive = scenePhase == .active
            // Still "open" while the closed Assistant's session tears down (see assistantClosing).
            $0.assistantPresented = isAssistantPresented || assistantClosing
            $0.sessionBusy = wakeWordSessionBusy
        }
    }

    /// React to a pending listen request (from the detector or Siri); see
    /// `WakeWordPresentation.handle`. The wake path never sets an open reason, a seed message
    /// or a finding anchor (PRD M4).
    private func handleWakeWordPending() {
        let signedIn: Bool
        if case .signedIn = session.authState { signedIn = true } else { signedIn = false }
        switch WakeWordPresentation.handle(router: WakeWordRouter.shared,
                                           signedIn: signedIn,
                                           assistantPresented: isAssistantPresented) {
        case .none:
            return
        case .present:
            // Second guard on M4: never re-present over an Assistant that is up.
            guard !isAssistantPresented else { return }
            NSLog("👂 WAKE: MTV opening the Assistant listening")
            assistantStartListening = true
            assistantPresentationToken = UUID()
            isAssistantPresented = true
        case .listenInOpenAssistant:
            NSLog("👂 WAKE: MTV asking the open Assistant to listen")
            assistantListenToken = UUID()
        case .drop:
            NSLog("👂 WAKE: MTV dropping listen request — Assistant already up")
        }
    }

    private func bootCoordinator() {
        guard coordinator == nil,
              case .signedIn(let token, _) = session.authState else { return }
        let client = VSAClient(idTokenProvider: { token })
        // Capture the session so the vinSupplier closure always reads the
        // currently-resolved driver's VIN. If the user's vehicle changes
        // mid-session (edge case), the next triage call automatically
        // targets the new VIN.
        let sessionRef = session
        coordinator = TriageCoordinator(
            client: client,
            vinSupplier: { sessionRef.effectiveVin }
        ) { resp in
            await MainActor.run { session.recordTriage(resp) }
        }
        // Backstop: if the app launched with a cached token (no SignInView
        // flow), ensure currentDriver gets resolved. loadCurrentDriver is
        // idempotent via its 5-minute cache so a duplicate call here is a
        // no-op when SignInView already ran it.
        Task { @MainActor in
            await session.loadCurrentDriver(client: client)
            // Pre-warm the voice session on cached-token launches too —
            // same rationale as the SignInView warm call.
            await session.warmVoiceSession()
        }

        // DEBUG-only: run the voice integration test if the compile flag
        // VSA_RUN_INTEGRATION_TEST is set. No-op in release and when the
        // flag isn't set. See Voice/VoiceIntegrationTest.swift for details.
        #if DEBUG
        VoiceIntegrationTestHook.fireAfterSignIn(idTokenProvider: { token })
        #endif
    }

    private func loadTenantConfig(tenantId: String) async {
        guard case .signedIn(let token, _) = session.authState else { return }
        await MainActor.run { session.tenantConfigLoading = true }
        let client = VSAClient(idTokenProvider: { token })
        do {
            let cfg = try await client.getTenantConfig(tenantId)
            await MainActor.run {
                session.tenantConfig = cfg
                session.activeTenantId = tenantId
                session.tenantConfigLoading = false
            }
            NSLog("🏷️ TENANT: loaded tenantId=%@ segment=%@ -> layoutSegment=%@ buyTab=%@",
                  tenantId,
                  cfg.segment ?? "<nil>",
                  LayoutSegment.from(cfg.segment).rawValue,
                  LayoutSegment.from(cfg.segment).showsBuyTab ? "shown" : "hidden")
        } catch {
            await MainActor.run { session.tenantConfigLoading = false }
            // Loud on purpose. A failed lookup leaves `session.tenantConfig`
            // nil, and `AppSession.layoutSegment` then falls back to `.fleet`
            // with no user-visible error — the app just quietly renders the
            // wrong labels and theme. That is exactly how the 2026-07-28
            // demoPersonas defect hid: `tenantId` values were segment NAMES
            // (`"oem"`, `"fleet"`) rather than real tenant ids, so two of
            // three personas missed the lookup and the OEM persona's Buy tab
            // silently rendered as "Sourcing".
            //
            // `print` was insufficient — it does not reach the unified log, so
            // `log show` / `log stream` never surfaced it.
            NSLog("""
                  🏷️ TENANT: ⚠️ LOAD FAILED for tenantId=%@ (%@). \
                  layoutSegment will fall back to .fleet — tab labels and \
                  theming may be wrong with NO other error shown. Verify this \
                  tenantId exists as a primary key in vsa-<stage>-tenant-config; \
                  the config is keyed by TENANT ID (a tenant slug such as the \
                  one seeded for this deployment), not by segment name (oem / \
                  fleet / rental).
                  """,
                  tenantId, error.localizedDescription)
        }
    }

    /// True when there's a live voice session that isn't fully idle. Drives
    /// the pulsing indicator on the FAB so the user can tell at a glance
    /// that the assistant is mid-conversation, even on other tabs. Any
    /// state other than `.disconnected` counts as active (connecting +
    /// ready + talking). If the shape of `VoiceSessionViewModel.State`
    /// grows, this line is the only thing to touch.
    private var assistantSessionActive: Bool {
        guard let vm = session.voiceSession else { return false }
        return vm.state != .disconnected
    }
}

// MARK: - Floating assistant button

/// Floating mic button. Replaces the Assistant tab (2026-05-06) — same
/// single-tap reach, no tab-bar real estate cost, visible from every
/// screen. When an active voice session is in progress, a small pulsing
/// dot sits on the top-trailing edge of the button so users can tell the
/// session is still live when they've tabbed away.
///
/// Visual: 56×56 filled circle in the tenant primary colour, `mic.fill`
/// glyph, soft shadow, springy press animation. Matches the mobile
/// pattern used by voice-first assistants (ChatGPT, Gemini, Copilot)
/// more than the iOS-stock style, which is fine — the role is a call-to-
/// action, not a system control.
private struct AssistantFAB: View {
    let theme: TenantTheme
    let isActive: Bool
    let onTap: () -> Void

    /// Drives the active-indicator pulse. Slow so it doesn't distract;
    /// fast enough to read as "alive" at a glance.
    @State private var pulse: Bool = false

    var body: some View {
        Button(action: onTap) {
            ZStack(alignment: .topTrailing) {
                Circle()
                    .fill(theme.primary)
                    .frame(width: 56, height: 56)
                    .shadow(color: .black.opacity(0.22), radius: 6, x: 0, y: 3)
                    .overlay(
                        Image(systemName: "mic.fill")
                            .font(.system(size: 22, weight: .semibold))
                            .foregroundStyle(.white)
                    )
                if isActive {
                    Circle()
                        .fill(Color.green)
                        .frame(width: 12, height: 12)
                        .overlay(Circle().stroke(Color.white, lineWidth: 2))
                        .scaleEffect(pulse ? 1.15 : 0.95)
                        .opacity(pulse ? 0.9 : 1.0)
                        .offset(x: 4, y: -4)
                        .onAppear {
                            withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) {
                                pulse.toggle()
                            }
                        }
                }
            }
        }
        .buttonStyle(PressableFABStyle())
        .accessibilityLabel(isActive ? "Open Assistant, session active" : "Open Assistant")
    }
}

/// Small press-animation for the FAB — shrinks slightly on press so the
/// button feels tactile. Keeps the rest of the animation story consistent
/// with the rest of the app (which uses subtle scale/opacity transitions).
private struct PressableFABStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .scaleEffect(configuration.isPressed ? 0.92 : 1.0)
            .animation(.easeInOut(duration: 0.12), value: configuration.isPressed)
    }
}
