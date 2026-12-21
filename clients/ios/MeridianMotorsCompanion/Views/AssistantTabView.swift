import SwiftUI

/// Assistant tab view. Session lifecycle is now tab-scoped:
/// - `.onAppear` (or rather `.task`) opens the WebSocket session.
/// - `.onDisappear` closes it.
/// - The mic button is a push-to-talk toggle, orthogonal to the session.
/// - The text field is always enabled while signed in. Messages typed
///   before the session is ready are queued and flushed automatically.
struct AssistantTabView: View {
    @Environment(AppSession.self) private var session
    /// Read by `pinsRecommendationCard`: a pinned card can't scroll, so it is pinned only
    /// where it leaves room for the conversation (review cycle 1 W1).
    @Environment(\.verticalSizeClass) private var verticalSizeClass
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    let theme: TenantTheme
    /// Optional dismiss callback. When non-nil, the nav bar renders a
    /// close (X) button in the top-trailing slot that invokes this.
    /// MainTabView passes this in when presenting via `.fullScreenCover`
    /// (the floating-mic flow, 2026-05-06). Tab-based entry points pass
    /// nil so the button doesn't appear when the Assistant is being
    /// used inline. Default nil keeps old call sites compiling.
    var onClose: (() -> Void)? = nil
    var onNavigateToService: (() -> Void)? = nil

    /// Optional text seed sent to Nova as soon as the voice session is
    /// `.ready`. When the Service/Dealer tab's "Book Service" CTA
    /// presents this view, it passes "I'd like to book a service
    /// appointment" so the conversation starts on-topic without
    /// requiring the driver to speak the priming utterance themselves.
    /// `nil` is the existing FAB-tap path: opens an empty assistant
    /// and waits for the driver to talk.
    var initialMessage: String? = nil

    /// Optional Discover-context session ID. When non-nil, the voice
    /// session targets this runtimeSessionId so the assistant continues
    /// an in-flight Discover conversation rather than starting a fresh
    /// Service-triage turn. Set by DiscoverFlow when the user taps the
    /// in-flow voice button (spec `2026-08-04-cvx-oem-discover-order-meridian`
    /// Group 4 Task 1). Default nil is the existing path.
    var discoverSessionId: String? = nil

    /// Optional focused model ID from an in-flight Discover session.
    /// When set alongside `discoverSessionId`, the assistant receives
    /// extra context so it can continue discussing the focused model.
    var discoverFocusedModelId: String? = nil

    // MARK: - AVX drill-down pre-seeding (Task 4.1 wired; Task 4.2 BLOCKED)
    //
    /// Optional AVX Finding ID to pre-seed this assistant session.
    ///
    /// **Wired end-to-end (Task 4.1):** when the user taps "Ask assistant"
    /// on an `AVXFindingCard`, `MainTabView` sets this property, bumps
    /// `assistantPresentationToken`, and presents this view as a
    /// `.fullScreenCover`. The property is cleared on cover dismiss so a
    /// subsequent FAB tap opens with a clean slate.
    ///
    /// **Single-shot consume semantics:** the view reads `initialFindingId`
    /// exactly once via `consumedInitialFindingId` — a `@State` variable that
    /// latches the value on first appearance and is never written again within
    /// the same presentation lifecycle. This prevents a body re-render from
    /// re-reading a stale seed if the parent updates the binding.
    ///
    /// **TRANSMISSION TO SERVER IS NOT YET IMPLEMENTED AND IS BLOCKED (Task 4.2).**
    /// This client uses a bidi WebSocket (`VSABidiClient`), not a `POST /assistant/chat`
    /// HTTP endpoint. There is no structured-context seam in the current `connect(…)`
    /// or `sendText(_:)` API surface to carry `avx_finding_id` to the server without
    /// encoding it as a user-visible narration turn — which is the wrong seam per
    /// `~/.kiro/steering/agentic-tiers.md`. Until AVX core makes a protocol decision
    /// (e.g. a `avx_finding_id` slot in `connect(…)`, or an out-of-band REST pre-seed
    /// route), this property is stored on the client only. No future reader should
    /// mistake this for a working end-to-end path. See `tasks.md` Task 4.2 `[!]` block.
    var initialFindingId: String? = nil

    /// Open reason from a P0 push notification tap (e.g. `"p0_push"`).
    ///
    /// When non-nil, `pendingOpenReason` is set on the VM immediately before
    /// `connect()` — same lifecycle as `pendingAvxFindingId`. If the VM is
    /// already in an active state (`.ready`, `.talking`, etc.) and the reason
    /// is `"p0_push"`, the session is restarted (disconnect then connect) so
    /// the reason reaches the server on the AgentCore path. Plain opens (nil
    /// or other values) never restart an active session.
    var openReason: String? = nil

    /// When `true`, the view calls `talkStart()` once after connecting — used by the
    /// wake-word path so the microphone opens automatically after "Hey Meridian".
    /// Default `false` preserves the existing FAB and other call-site behaviour.
    var startListening: Bool = false
    /// Bumped by MainTabView when Siri asks this open Assistant to listen (PRD M5).
    var listenToken: UUID? = nil

    @State private var viewModel: VoiceSessionViewModel?
    @State private var typedMessage: String = ""
    /// Owner assistant (spec 2026-11-10-oem-owner-assistant Tasks 5.3, 5.4).
    @State private var pendingPhoto: UIImage?
    @State private var photoQuestionInFlight = false
    @State private var answerFeedback = AnswerFeedbackStore()
    @State private var isReasoningTrayPresented: Bool = false
    @State private var lastSeenInteractionCount: Int = 0
    /// Flipped true the instant the user taps the mic button, cleared
    /// when viewmodel transitions to .talking. Spinner shows during the
    /// connect+priming wait (~2-4s).
    @State private var micActionPending: Bool = false
    /// One-shot guard so a re-render of this view (state changes ripple)
    /// doesn't re-send the priming message to Nova. We only inject it
    /// once per presentation lifecycle.
    @State private var didSendInitialMessage: Bool = false

    /// One-shot guard so the wake-word auto-talkStart fires only once per presentation.
    @State private var didStartListeningForWakeWord: Bool = false

    /// The P0 event (`observedAt`) the vehicle context was last force-reloaded
    /// for, so each P0 event reloads once (`EscalationRecommendation.contextReloadKey`).
    @State private var contextReloadedForP0At: Date?

    /// Single-shot consume latch for `initialFindingId` (Task 4.1).
    /// Latched from `initialFindingId` on first `.task` execution and
    /// never overwritten, so subsequent body re-renders cannot read a
    /// stale value. Cleared to nil after the first read so it is
    /// definitively "consumed once". See the `initialFindingId` doc
    /// comment for the transmission-blocked rationale (Task 4.2 [!]).
    ///
    /// Accessibility: `internal` (not `private`) so `DrillDownRoutingTests`
    /// can assert the latch via `@testable import`. Never write to this
    /// from outside the view — the single-shot invariant is maintained
    /// by the `.task` handler.
    @State var consumedInitialFindingId: String? = nil

    /// Whether the demo phrases drawer is expanded. Default false so
    /// the assistant looks normal during real use; flipping the
    /// header chevron toggles it. Persists for the lifetime of the
    /// presentation only — re-entering the assistant collapses it.
    @State private var isDemoDrawerExpanded: Bool = false

    var body: some View {
        NavigationStack {
            ScrollViewReader { proxy in
                VStack(spacing: 0) {
                    // A critical (P0) card stays above the scrolling transcript, so a new
                    // message never scrolls Request roadside off screen while the car may be
                    // moving (issue 2026-12-10-critical-card-scrolls-away). Below P0 the card
                    // scrolls with the session as before.
                    if pinsRecommendationCard {
                        escalationRecommendationCard
                            .padding([.horizontal, .top])
                    }
                    ScrollView {
                        VStack(alignment: .leading, spacing: 16) {
                            header
                            unresponsiveBanner
                            if !pinsRecommendationCard {
                                escalationRecommendationCard
                            }
                            callbackRingingBanner
                            handoffBanner
                            rsaStrip
                            statusCard
                            demoPhrasesDrawer
                            transcriptCard(proxy: proxy)
                            chatCard(proxy: proxy)
                            errorCard
                        }
                        .padding()
                    }
                }
            }
            .safeAreaInset(edge: .bottom) {
                controlBar
                    .padding()
                    .background(.ultraThinMaterial)
            }
            .navigationTitle("Assistant")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if let onClose {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button(action: onClose) {
                            Image(systemName: "xmark")
                                .font(.system(size: 14, weight: .semibold))
                        }
                        .accessibilityLabel("Close Assistant")
                    }
                }
            }
            .background(Color(.systemGroupedBackground).ignoresSafeArea())
            // Keep the Vehicle tab's copy of the recommendation current. The
            // voice session (and this view's verdict) ends when the cover is
            // dismissed; the fault does not. `applyEscalationEvaluation` leaves
            // the stored copy untouched for an absent/unrecognised source.
            .onChange(of: viewModel?.escalationEvaluation) { _, evaluation in
                if let evaluation, let vm = viewModel {
                    session.applyEscalationEvaluation(evaluation, vin: vm.vin)
                }
                // The classification event carries no fault code: reload the
                // vehicle context once per P0 event so a just-raised crash code
                // reaches `leadsWithEmergency` (review 911 cycle 1 W2).
                if let evaluation,
                   let key = EscalationRecommendation.contextReloadKey(
                       for: evaluation, lastReloadedFor: contextReloadedForP0At),
                   case .signedIn(let token, _) = session.authState {
                    contextReloadedForP0At = key
                    let client = VSAClient(idTokenProvider: { token })
                    Task { await session.loadVehicleContext(client: client, force: true) }
                }
            }
            .sheet(isPresented: $isReasoningTrayPresented, onDismiss: {
                if let vm = viewModel {
                    lastSeenInteractionCount = vm.toolInteractions.count
                }
            }) {
                if let vm = viewModel {
                    VoiceReasoningDrawer(
                        interactions: vm.toolInteractions,
                        classification: vm.latestClassification,
                        classificationSource: vm.latestClassificationSource,
                        classificationCategory: vm.latestClassificationCategory,
                        theme: theme,
                        hazardReportStands: vm.hazardReportStands
                    )
                    .presentationDetents([.medium, .large])
                    .presentationDragIndicator(.visible)
                }
            }
            .task {
                // Latch initialFindingId exactly once at task start (single-shot consume).
                // See the initialFindingId doc comment for the consume semantics.
                // consumedInitialFindingId is readable by any logic in this task;
                // once captured it is cleared to nil so a re-run of the task
                // (cover re-open) starts fresh.
                //
                // Task 4.2 UNBLOCKED 2026-09-23: the server contract now exists.
                // CVX Fix Group 18 reads the `AvxFindingId` custom header at bidi
                // session establishment and hydrates the pre-seed marker that
                // ChatDrillDownExecutor writes. The anchor is handed to the view
                // model below, immediately before connect(), rather than being
                // sent from here — see pendingAvxFindingId for why a property and
                // not an init parameter.
                if consumedInitialFindingId == nil, let fid = initialFindingId {
                    consumedInitialFindingId = fid
                    NSLog("🎤 ATV: latched initialFindingId=%@ (will anchor the next connect)", fid)
                }
                // Diagnostic prefix `🎤 ATV:` (AssistantTabView). Filter the
                // simulator's unified log via:
                //   xcrun simctl spawn booted log stream --predicate \
                //     'eventMessage CONTAINS "🎤"' --style compact
                // Added 2026-05-27 while diagnosing Bug A
                // (cvx/issues/2026-05-27-ios-bidi-websocket-not-connected).
                NSLog("🎤 ATV: task fired vmExists=%@ sharedExists=%@ initialMessageLen=%d",
                      viewModel == nil ? "no" : "yes",
                      session.voiceSession == nil ? "no" : "yes",
                      initialMessage?.count ?? 0)
                // Prefer the app-level pre-warmed voice session (created at
                // sign-in so the mic is instantly responsive when the user
                // reaches this tab). Fall back to creating one lazily if the
                // pre-warm hasn't run yet — same behavior as before.
                if viewModel == nil {
                    if let shared = session.voiceSession {
                        NSLog("🎤 ATV: using shared session.voiceSession state=%@",
                              shared.state.logName)
                        viewModel = shared
                    } else {
                        NSLog("🎤 ATV: session.voiceSession nil — creating fresh VM lazily")
                        viewModel = VoiceSessionViewModel(
                            tenantId: session.activeTenantId,
                            vin: session.effectiveVin,
                            vehicleId: session.effectiveVehicleId,
                            driverId: session.effectiveDriverId,
                            jwtProvider: { [weak session] in
                                guard let session else { return nil }
                                if case .signedIn(let token, _) = session.authState {
                                    return token
                                }
                                return nil
                            },
                            locationProvider: { [weak session] in
                                guard let session,
                                      let lat = session.liveState?.latitude,
                                      let lng = session.liveState?.longitude
                                else { return nil }
                                return (lat, lng)
                            },
                            tenantSegmentProvider: { [weak session] in
                                session?.tenantConfig?.segment
                            }
                        )
                    }
                }
                // Bug A defense: if the shared VM is in `.error` from a
                // prior failed warm/connect attempt, fully tear it down
                // first so the subsequent `connect()` runs from a clean
                // `.disconnected` slate. `connect()` itself accepts
                // `.error` as an entry state, but a failed connect
                // leaves stale `client`/`capture`/`player` references
                // on the shared VM and a fresh `await disconnect()`
                // is the cleanest way to reset everything.
                if let vm = viewModel, case .error(let msg) = vm.state {
                    NSLog("🎤 ATV: viewModel in .error(%@) on entry — forcing disconnect+reset before reconnect",
                          msg)
                    await vm.disconnect()
                }
                // Safe to call repeatedly; no-op if already connected.
                if let vm = viewModel {
                    let preState = vm.state.logName
                    NSLog("🎤 ATV: pre-connect state=%@", preState)
                    // p0_push: wait (≤15 s) for any in-flight connect() to return,
                    // then restart a live session so the reconnect carries the
                    // reason, and set pendingAvxFindingId / pendingOpenReason
                    // immediately before connect(). Extracted so
                    // ProactiveP0PrepareConnectTests can drive it. (Review cycle 3
                    // W5, cycle 4 W3/S5/S6.)
                    await AssistantTabView.prepareConnect(
                        vm: vm,
                        openReason: openReason,
                        findingId: consumedInitialFindingId
                    )
                    await vm.connect()
                    NSLog("🎤 ATV: post-connect state=%@ (was=%@)",
                          vm.state.logName, preState)
                }
                // Inject the priming message exactly once per presentation.
                // VoiceSessionViewModel.sendText queues if the session isn't
                // .ready yet, so we don't have to wait — it'll flush as soon
                // as the WebSocket handshake completes. Guarded by
                // didSendInitialMessage so a body re-render doesn't re-send.
                if let seed = initialMessage,
                   !didSendInitialMessage,
                   let vm = viewModel {
                    NSLog("🎤 ATV: sending initial seed message len=%d state=%@",
                          seed.count, vm.state.logName)
                    didSendInitialMessage = true
                    await vm.sendText(seed)
                    NSLog("🎤 ATV: post-seed state=%@", vm.state.logName)
                }
                // Wake word: auto-start listening once if requested (PRD M1).
                // `shouldStartListening` is a pure helper so the two-call invariant
                // is test-enforced in WakeWordPresentationTests.
                if AssistantTabView.shouldStartListening(
                    startListening: startListening,
                    openReason: openReason,
                    alreadyStarted: didStartListeningForWakeWord
                ), let vm = viewModel {
                    didStartListeningForWakeWord = true
                    NSLog("🎤 ATV: wake word talkStart state=%@", vm.state.logName)
                    await vm.talkStart()
                }
                // Fetch vehicle + driver nameplate data in parallel (fire-and-forget).
                if case .signedIn(let token, _) = session.authState {
                    let client = VSAClient(idTokenProvider: { token })
                    await session.loadVehicleContext(client: client)
                }
            }
            .onChange(of: listenToken) { _, token in
                guard token != nil, let vm = viewModel,
                      AssistantTabView.shouldListenNow(openReason: openReason, state: vm.state,
                                                       isTalking: vm.isTalking, handoffActive: vm.handoffIsActive,
                                                       callbackRinging: vm.isCallbackRinging)
                else {
                    NSLog("🎤 ATV: Siri listen request ignored — no idle session here (busy, P0, or not connected)")
                    return
                }
                NSLog("🎤 ATV: Siri listen request — talkStart on the open session")
                Task { await vm.talkStart() }
            }
            .onDisappear {
                // Don't disconnect on disappear — SwiftUI may fire this
                // spuriously on re-renders or brief background transitions.
                // Session cleanup happens on sign-out via AppSession.
            }
        }
    }

    // MARK: - Subviews

    // MARK: - Pre-connect state helper

    // MARK: - Wake word auto-listen helper (Task 3.1)

    /// Siri asked this open Assistant to listen: only on its own idle session (`.ready`, and
    /// not busy by the wake word's own rule: talking, a chat, a ringing callback), and never on
    /// a P0 presentation (talkStart's barge-in would cut the directive).
    static func shouldListenNow(openReason: String?, state: VoiceSessionViewModel.State,
                                isTalking: Bool, handoffActive: Bool, callbackRinging: Bool) -> Bool {
        openReason == nil && state == .ready
            && !WakeWordGate.isSessionBusy(state: state, isTalking: isTalking,
                                           handoffActive: handoffActive, callbackRinging: callbackRinging)
    }

    /// Pure helper: returns `true` when a wake-word talkStart is needed and hasn't fired yet.
    ///
    /// Extracted from the `.task` body so `WakeWordPresentationTests` can assert the
    /// two-call invariant without rendering any SwiftUI view.
    static func shouldStartListening(startListening: Bool, openReason: String?, alreadyStarted: Bool) -> Bool {
        // A P0 presentation never opens the microphone by itself: talkStart's barge-in would
        // flush the player and cut the verbatim directive (PRD M4). MainTabView also clears
        // `startListening` when a P0 push re-presents; this is the second guard.
        startListening && openReason == nil && !alreadyStarted
    }

    // MARK: - P0 push restart decision

    /// How the p0_push wait for an in-flight `connect()` ended.
    enum ConnectWaitOutcome: Equatable {
        case notNeeded   // no connect() was in flight
        case settled     // the in-flight connect() returned
        case expired     // the deadline passed with a connect() still in flight
        case cancelled   // the calling task was cancelled during the wait
    }

    /// Wait until no `connect()` is in flight, up to `timeout`.
    ///
    /// Ends on `isConnectInFlight`, not on `state`: a failing connect sets
    /// `.error` before its `tearDownActors()` finishes, so ending on `state`
    /// lets the caller start connect #2 while #1's teardown can still disconnect
    /// #2's client and nil its actors (review cycle 4 W3). Stops on task
    /// cancellation, where `try? await Task.sleep` returns at once and the loop
    /// would otherwise spin to the deadline (cycle 4 S6).
    ///
    /// Mutation MW3: looping on `vm.state == .connecting` returns while the
    /// failed connect is still tearing down —
    /// `test_wait_ends_on_connect_completion_not_state` fails.
    @MainActor
    internal static func waitForConnectToSettle(
        vm: some ConnectPreparable,
        timeout: TimeInterval = 15,
        pollNanoseconds: UInt64 = 100_000_000,
        now: () -> Date = { Date() },
        sleep: (UInt64) async -> Void = { try? await Task.sleep(nanoseconds: $0) }
    ) async -> ConnectWaitOutcome {
        guard vm.isConnectInFlight else { return .notNeeded }
        let deadline = now().addingTimeInterval(timeout)
        while vm.isConnectInFlight {
            if Task.isCancelled { return .cancelled }
            if now() >= deadline { return .expired }
            await sleep(pollNanoseconds)
        }
        return .settled
    }

    /// Everything the `.task` does between "a VM exists" and `vm.connect()`.
    ///
    /// For `openReason == "p0_push"`: wait for an in-flight connect to return,
    /// then disconnect a live session so the reconnect carries the reason. If the
    /// wait expires or is cancelled, the in-flight connect has already consumed
    /// `pendingOpenReason`, and the `connect()` that follows returns early, so
    /// setting the reason now would leave it pending for an unrelated later
    /// connect (for example `handleUnexpectedDisconnect`'s auto-reconnect). The
    /// reason is cleared instead and the loss is logged (cycle 4 S5).
    ///
    /// For `openReason == "service_rec"`: no wait. For `.disconnected` or `.error`
    /// the reason is applied directly (connect carries it). For `.ready` (the
    /// pre-warmed idle session — no conversation, not a P0 session, synthesizer silent)
    /// the session is disconnected and the reason applied so the reconnect carries it.
    /// For any live session state (`.connecting`, `.talking`, `.thinking`, `.speaking`),
    /// for a `.ready` session with a non-empty transcript, a P0 open reason, or an
    /// active synthesizer, the reason is dropped and logged —
    /// never cut a live conversation, a P0 alert, or a callback.
    ///
    /// Every other open reason: no wait, no restart, pre-connect state applied.
    @MainActor
    @discardableResult
    internal static func prepareConnect(
        vm: some ConnectPreparable,
        openReason: String?,
        findingId: String?,
        timeout: TimeInterval = 15,
        pollNanoseconds: UInt64 = 100_000_000,
        now: () -> Date = { Date() },
        sleep: (UInt64) async -> Void = { try? await Task.sleep(nanoseconds: $0) }
    ) async -> ConnectWaitOutcome {
        guard openReason == "p0_push" else {
            if openReason == "service_rec" {
                // service_rec: apply directly for idle states; disconnect+apply for the
                // pre-warmed .ready session; drop silently for any live session state.
                switch vm.state {
                case .disconnected, .error:
                    applyPreConnectState(vm: vm, openReason: openReason, findingId: findingId)
                case .ready:
                    // Restart only the pre-warmed idle session: not busy, no conversation,
                    // not a P0 session, and the speech synthesizer is silent.
                    let isPrewarmedIdle = !WakeWordGate.isSessionBusy(
                        state: vm.state, isTalking: vm.isTalking,
                        handoffActive: vm.handoffIsActive, callbackRinging: vm.isCallbackRinging)
                        && vm.transcript.isEmpty
                        && vm.sessionOpenReason != "p0_push"
                        && !vm.synthesizerIsSpeaking
                        // review cycle 2 Suggestion 1: also refuse the restart when a P0 was
                        // surfaced by the in-session watcher (the cover was closed, the AVX
                        // bidi watcher raised P0, `platform.speak` fired, the cover closed —
                        // leaving the transcript empty and sessionOpenReason nil but
                        // latestClassification == "P0").
                        && vm.latestClassification != "P0"
                    if isPrewarmedIdle {
                        NSLog("🎤 ATV: service_rec — disconnecting pre-warmed session to carry openReason")
                        await vm.disconnect()
                        applyPreConnectState(vm: vm, openReason: openReason, findingId: findingId)
                    } else {
                        NSLog("🎤 ATV: service_rec — openReason dropped: .ready session is live "
                              + "(transcript=%d p0=%@ speaking=%@); never cut a live session",
                              vm.transcript.count,
                              vm.sessionOpenReason ?? "-",
                              "\(vm.synthesizerIsSpeaking)")
                        applyPreConnectState(vm: vm, openReason: nil, findingId: findingId)
                    }
                default:
                    NSLog("🎤 ATV: service_rec — openReason dropped: session is live (state=%@); "
                          + "never cut a live session", vm.state.logName)
                    applyPreConnectState(vm: vm, openReason: nil, findingId: findingId)
                }
                return .notNeeded
            }
            applyPreConnectState(vm: vm, openReason: openReason, findingId: findingId)
            return .notNeeded
        }
        let outcome = await waitForConnectToSettle(
            vm: vm, timeout: timeout, pollNanoseconds: pollNanoseconds,
            now: now, sleep: sleep)
        NSLog("🎤 ATV: p0_push — connect wait outcome=%@ state=%@",
              "\(outcome)", vm.state.logName)
        switch outcome {
        case .expired, .cancelled:
            NSLog("🎤 ATV: p0_push — openReason dropped: a connect() is still in flight "
                  + "(outcome=%@); this session opens without p0_push", "\(outcome)")
            applyPreConnectState(vm: vm, openReason: nil, findingId: findingId)
            return outcome
        case .notNeeded, .settled:
            break
        }
        switch p0PushAction(for: vm.state) {
        case .restart:
            NSLog("🎤 ATV: p0_push — restarting active session to carry openReason")
            await vm.disconnect()
        case .connect:
            break  // idle — connect() carries the reason
        }
        applyPreConnectState(vm: vm, openReason: openReason, findingId: findingId)
        return outcome
    }

    /// Action the p0_push restart takes after the settled state is known.
    /// Extracted so `ProactiveP0RestartTests` can drive it without SwiftUI.
    enum P0PushAction: Equatable {
        case restart   // disconnect() first, then connect() — session was live
        case connect   // connect() directly — session was already idle
    }

    /// State-in → action-out for the p0_push restart.
    ///
    /// The caller MUST first wait until no `connect()` is in flight
    /// (`waitForConnectToSettle`); `prepareConnect` does not call this when the
    /// wait expired. A `.connecting` argument maps to `.connect`.
    ///
    /// Mutation M_restart: returning `.connect` for `.ready` loses the reason
    ///     (the existing session keeps running without the openReason header).
    /// Mutation M_connect: returning `.restart` for `.disconnected` adds an
    ///     unnecessary disconnect() call before connect().
    /// Mutation M_inflight: returning `.restart` for `.connecting` races
    ///     connect #1 — may leave two live server sessions.
    @MainActor
    internal static func p0PushAction(for state: VoiceSessionViewModel.State) -> P0PushAction {
        switch state {
        case .ready, .talking, .thinking, .speaking:
            return .restart
        default:  // .disconnected, .error, .connecting (only from a direct caller)
            return .connect
        }
    }

    /// Sets `vm.pendingAvxFindingId` and `vm.pendingOpenReason` immediately
    /// before `connect()`. Extracted as a `nonisolated static` so
    /// `ProactiveP0OpenReasonTests` can call it and verify the assignments
    /// without running the full `.task` in a SwiftUI environment.
    ///
    /// Mutation M4: removing `vm.pendingOpenReason = openReason` from this
    /// function leaves it nil when connect() reads it, so the reason is never
    /// sent to the server — and `test_applyPreConnectState_sets_pendingOpenReason`
    /// fails.
    @MainActor
    internal static func applyPreConnectState(
        vm: some ConnectPreparable,
        openReason: String?,
        findingId: String?
    ) {
        vm.pendingAvxFindingId = findingId
        if let reason = openReason, !reason.isEmpty {
            vm.pendingOpenReason = reason
            NSLog("🎤 ATV: pendingOpenReason=%@ set before connect()", reason)
        } else {
            // Clearing is intentional: a plain connect() (auto-reconnect, FAB tap) with
            // no openReason MUST NOT silently carry a stale p0_push reason from a prior
            // tap to the server. Unlike `pendingAvxFindingId`, the original code only
            // assigned this property when non-nil, so a stale reason survived into the
            // next unrelated connect(). Assign unconditionally — same as the AVX anchor.
            vm.pendingOpenReason = nil
        }
    }

    /// Tenant override first, then the segment-appropriate default.
    private var assistantTitle: String {
        let override = session.tenantConfig?.assistantTitle?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if let t = override, !t.isEmpty { return t }
        return session.layoutSegment.assistantTitle
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(assistantTitle).font(.title3).bold()
                // The "DEMO MODE" badge was removed for customer demos (spec
                // `2026-12-07-ios-upgrade-flow-kiosk-parity`, readiness item 6): it labelled
                // the product itself as a demo on every screen share.
            }
            Text(theme.greeting).foregroundStyle(.secondary).font(.subheadline)
            // Nameplate: "Stephanie Johnson · 2022 Chevrolet Equinox · 35,031 mi"
            // When no context loaded yet, fall back to the configured VIN so
            // the area isn't empty during the first ~200ms of load.
            nameplate
        }
    }

    @ViewBuilder
    private var nameplate: some View {
        if let ctx = session.vehicleContext {
            HStack(spacing: 6) {
                Image(systemName: "person.fill").font(.caption2)
                    .foregroundStyle(theme.primary.opacity(0.7))
                if let driver = ctx.driver, !driver.fullName.isEmpty {
                    Text(driver.fullName).font(.caption).bold()
                    Text("·").font(.caption).foregroundStyle(.tertiary)
                }
                Image(systemName: "car.fill").font(.caption2)
                    .foregroundStyle(theme.primary.opacity(0.7))
                Text(ctx.vehicle.displayTitle).font(.caption)
                if let odo = ctx.vehicle.odometer ?? ctx.vehicle.mileage {
                    Text("·").font(.caption).foregroundStyle(.tertiary)
                    Text("\(odo) mi").font(.caption2).foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
            }
            .padding(.top, 2)
        } else if session.vehicleContextLoading {
            HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text("Loading vehicle…").font(.caption).foregroundStyle(.secondary)
            }
            .padding(.top, 2)
        } else if let err = session.vehicleContextError {
            Text("Vehicle context unavailable (\(err))")
                .font(.caption2).foregroundStyle(.tertiary).lineLimit(1)
                .padding(.top, 2)
        } else {
            // effectiveVin prefers the signed-in driver's resolved vehicle
            // and falls back to VSAConfig.demoVin only if /drivers/me hasn't
            // loaded yet. Using demoVin directly (as we did before 2026-05-04)
            // showed the wrong VIN for any non-Stephanie driver.
            Text("VIN \(session.effectiveVin)")
                .font(.caption2).foregroundStyle(.tertiary)
                .padding(.top, 2)
        }
    }

    private var statusCard: some View {
        SectionCard(theme: theme) {
            HStack(spacing: 12) {
                statusIcon
                VStack(alignment: .leading, spacing: 2) {
                    Text(statusTitle).font(.subheadline).bold()
                    Text(statusSubtitle).font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                reasoningButton
            }
        }
    }

    @ViewBuilder
    private var reasoningButton: some View {
        if let vm = viewModel, !vm.toolInteractions.isEmpty || vm.latestClassification != nil {
            Button {
                isReasoningTrayPresented = true
            } label: {
                ZStack(alignment: .topTrailing) {
                    Image(systemName: "brain")
                        .font(.title3)
                        .foregroundStyle(theme.primary)
                        .frame(width: 36, height: 36)
                        .background(Circle().fill(theme.primary.opacity(0.1)))

                    let unseen = max(0, vm.toolInteractions.count - lastSeenInteractionCount)
                    if unseen > 0 {
                        Text("\(unseen)")
                            .font(.caption2).bold()
                            .foregroundStyle(.white)
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(Capsule().fill(Color.red))
                            .offset(x: 4, y: -2)
                            .transition(.scale)
                    }
                }
            }
            .accessibilityLabel("Reasoning")
            .accessibilityValue(vm.toolInteractions.isEmpty ? "no tool calls yet"
                                : "\(vm.toolInteractions.count) tool calls")
        }
    }

    /// Collapsible "Demo phrases" drawer that lets demoers run the
    /// full voice flow on the iOS Simulator (no reliable mic access)
    /// or on Zoom screen-sharing. Tapping a pill calls
    /// `vm.playDemoClip(_:)`, which streams a bundled WAV through the
    /// same WebSocket the live mic uses — the rest of the session
    /// can't tell the difference. Phrases are persona-aware
    /// (`DemoClip.script(for:)`); rental gets a shorter list, OEM
    /// drops `findServiceCenter` since OEM flow proposes the dealer
    /// directly.
    ///
    /// The drawer is collapsed by default so a real-use session looks
    /// normal. Tap the header chevron to expand. Hidden entirely
    /// while no viewModel is mounted (pre-connect).
    @ViewBuilder
    private var demoPhrasesDrawer: some View {
        if let vm = viewModel {
            VStack(alignment: .leading, spacing: 0) {
                Button {
                    isDemoDrawerExpanded.toggle()
                } label: {
                    HStack(spacing: 10) {
                        Image(systemName: "play.rectangle.fill")
                            .foregroundStyle(theme.primary)
                        Text("Demo phrases")
                            .font(.subheadline.bold())
                            .foregroundStyle(.primary)
                        Text("for screen-share demos")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer()
                        Image(systemName: isDemoDrawerExpanded ? "chevron.up" : "chevron.down")
                            .foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 12)
                    .padding(.horizontal, 14)
                }
                .buttonStyle(.plain)

                if isDemoDrawerExpanded {
                    Divider()
                    let scenarios = DemoScenario.scenarios(for: session.layoutSegment)
                    VStack(alignment: .leading, spacing: 14) {
                        ForEach(scenarios) { scenario in
                            scenarioCard(scenario, vm: vm)
                        }
                    }
                    .padding(.vertical, 12)
                    .padding(.horizontal, 14)
                }
            }
            .background(
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .fill(Color(.secondarySystemBackground))
                    .overlay(
                        RoundedRectangle(cornerRadius: 14, style: .continuous)
                            .strokeBorder(theme.primary.opacity(0.18), lineWidth: 1)
                    )
            )
        }
    }

    /// Renders one scenario as an expandable card: header (icon +
    /// title + description) and a numbered row of step pills. Tapping
    /// a step plays the matching demo clip; the demoer follows the
    /// numbers in order.
    @ViewBuilder
    private func scenarioCard(_ scenario: DemoScenario, vm: VoiceSessionViewModel) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Image(systemName: scenario.symbolName)
                    .foregroundStyle(theme.primary)
                    .font(.subheadline.bold())
                VStack(alignment: .leading, spacing: 2) {
                    Text(scenario.name)
                        .font(.subheadline.bold())
                        .foregroundStyle(.primary)
                    Text(scenario.description)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }
            }
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(Array(scenario.steps.enumerated()), id: \.offset) { idx, clip in
                        Button {
                            // Collapse the demo drawer on tap so the
                            // Nova Sonic conversation/transcript is
                            // immediately visible instead of leaving the
                            // drawer covering it for the user to close.
                            withAnimation(.easeInOut(duration: 0.25)) {
                                isDemoDrawerExpanded = false
                            }
                            Task {
                                await vm.playDemoClip(
                                    named: clip.fileName(for: session.layoutSegment),
                                    transcriptText: clip.transcriptText
                                )
                            }
                        } label: {
                            HStack(spacing: 6) {
                                // Step number badge — small monospaced
                                // numeral so demoers can find their
                                // place at a glance.
                                Text("\(idx + 1)")
                                    .font(.caption2.bold().monospacedDigit())
                                    .foregroundStyle(.white)
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(Capsule().fill(theme.primary))
                                Image(systemName: clip.symbolName)
                                    .font(.caption.bold())
                                Text(clip.label).font(.caption.bold())
                            }
                            .padding(.vertical, 8)
                            .padding(.horizontal, 10)
                            .foregroundStyle(theme.primary)
                            .background(
                                Capsule().fill(theme.primary.opacity(0.12))
                            )
                            .overlay(
                                Capsule()
                                    .strokeBorder(theme.primary.opacity(0.3), lineWidth: 1)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
        }
        .padding(10)
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Color(.tertiarySystemBackground))
        )
    }

    private var statusIcon: some View {
        let (icon, color, pulse) = statusIconSpec
        return ZStack {
            Circle().fill(color.opacity(0.12)).frame(width: 44, height: 44)
            Image(systemName: icon).foregroundStyle(color)
        }
        .modifier(PulseIfActive(active: pulse, color: color))
    }

    @ViewBuilder
    private func transcriptCard(proxy: ScrollViewProxy) -> some View {
        if let vm = viewModel, !vm.transcript.isEmpty {
            SectionCard("Live session", theme: theme) {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(vm.transcript) { entry in
                        // Cycle 3 defense (issues/2026-05-28-ios-chat-thinking-indicator-persists):
                        // The thinking indicator is now the
                        // sticky `thinkingIndicatorRow` below — NOT a
                        // transcript entry. If a stale build inserted
                        // an isThinking entry (shouldn't happen post-cycle-3),
                        // skip it to prevent dot duplication.
                        if entry.isThinking {
                            EmptyView()
                        } else if let booking = entry.booking {
                            bookingCard(booking: booking)
                                .id(entry.id)
                        } else if let info = entry.infoCard {
                            infoCard(info: info)
                                .id(entry.id)
                        } else {
                            VStack(alignment: entry.role == "user" ? .trailing : .leading,
                                   spacing: 4) {
                                if entry.hasPhoto {
                                    Label("Photo", systemImage: "photo")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                        .frame(maxWidth: .infinity, alignment: .trailing)
                                }
                                bubble(role: entry.role, text: entry.text,
                                       isFinal: entry.isFinal, isPending: entry.isPending,
                                       isThinking: false)
                                if answerFeedbackAvailable, entry.role == "assistant",
                                   entry.isFinal, !entry.text.isEmpty,
                                   vm.feedbackSessionId(for: entry.id) != nil {
                                    AnswerThumbsRow(
                                        status: answerFeedback.status[entry.id],
                                        canRate: answerFeedback.canRate(entry.id)
                                    ) { rating in
                                        rateAnswer(entry.id, rating)
                                    }
                                }
                            }
                            .id(entry.id)
                        }
                    }
                    // Sticky thinking indicator. ONE place it shows.
                    // Driven by the view-model's derived
                    // `isServerThinking` property — server-side
                    // processing state, not local heuristic — or a photo
                    // question waiting on `/assistant/chat`.
                    if vm.isServerThinking || photoQuestionInFlight {
                        thinkingIndicatorRow
                            .id("thinking-indicator")
                    }
                }
                .onChange(of: vm.transcript.count) { _, _ in
                    if let last = vm.transcript.last {
                        withAnimation(.easeOut(duration: 0.2)) {
                            proxy.scrollTo(last.id, anchor: .bottom)
                        }
                    }
                }
                .onChange(of: vm.isServerThinking) { _, newValue in
                    // Scroll to the indicator when it appears so the
                    // user sees the dots even if the transcript is
                    // long.
                    if newValue {
                        withAnimation(.easeOut(duration: 0.2)) {
                            proxy.scrollTo("thinking-indicator", anchor: .bottom)
                        }
                    }
                }
            }
        }
    }

    /// Sticky "Nova is thinking" row rendered when
    /// `vm.isServerThinking == true`. Visually identical to the old
    /// transcript-entry dots bubble; behaviorally distinct because
    /// it has zero state of its own — pure derived render.
    @ViewBuilder
    private var thinkingIndicatorRow: some View {
        HStack {
            HStack(spacing: 4) {
                ForEach(0..<3, id: \.self) { i in
                    Circle()
                        .fill(theme.primary.opacity(0.6))
                        .frame(width: 8, height: 8)
                        .scaleEffect(1.0)
                        .animation(
                            .easeInOut(duration: 0.6)
                            .repeatForever(autoreverses: true)
                            .delay(Double(i) * 0.2),
                            value: true
                        )
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 12)
            .background(
                RoundedRectangle(cornerRadius: 14)
                    .fill(Color(.tertiarySystemGroupedBackground))
            )
            Spacer(minLength: 32)
        }
    }

    // MARK: - Escalation recommendation (CVX spec 2026-09-23, Task 3.1)

    /// Whether the recommendation card is pinned above the scrolling session. True only
    /// for a critical (P0) card: its Request roadside is the P0's main action, and on
    /// staging each new transcript message scrolled it off
    /// screen. A P1 card, and no card, scroll with the session.
    ///
    /// A pinned card can't scroll and has no height limit, so it stays in the scroll stack
    /// in compact height (landscape) and at accessibility text sizes, where it could push
    /// the conversation, or its own buttons, out of view (review cycle 1 W1). There the
    /// driver scrolls back to it as before.
    static func pinsRecommendationCard(
        _ snapshot: EscalationRecommendation.Snapshot?,
        compactHeight: Bool,
        accessibilityTextSize: Bool
    ) -> Bool {
        snapshot?.isCritical == true && !compactHeight && !accessibilityTextSize
    }

    private var pinsRecommendationCard: Bool {
        Self.pinsRecommendationCard(
            viewModel?.escalationRecommendation,
            compactHeight: verticalSizeClass == .compact,
            accessibilityTextSize: dynamicTypeSize.isAccessibilitySize
        )
    }

    /// "Critical fault detected — we recommend speaking with an agent."
    /// Rendered only from `vm.escalationRecommendation`, which is nil for an
    /// absent or unrecognised classification `source`, for P2/P3, and once the
    /// driver dismisses it. Stays visible alongside an open chat; its buttons
    /// stand down while one is open.
    @ViewBuilder
    private var escalationRecommendationCard: some View {
        if let vm = viewModel, let rec = vm.escalationRecommendation {
            EscalationRecommendationCard(
                snapshot: rec,
                surface: .assistant(
                    chatOpen: vm.handoffIsActive,
                    requestInFlight: vm.escalationRequestInFlight
                ),
                leadsWithRoadside: EscalationRecommendation.leadsWithRoadside(
                    rec, activeDtcs: session.activeDtcs
                ),
                leadsWithEmergency: EscalationRecommendation.leadsWithEmergency(
                    rec, activeDtcs: session.activeDtcs
                ),
                onTalkToAgent: { Task { await vm.requestEscalation(.human) } },
                onRequestRoadside: { Task { await vm.requestEscalation(.roadside) } },
                onDismiss: { vm.dismissEscalationRecommendation() }
            )
        }
    }

    // MARK: - P0 callback ringing banner (spec 2026-11-05-avx-proactive-p0-alert § I / CB)

    /// Full-width in-session banner shown while a P0 callback placed by `api-escalate`
    /// is ringing. Driven exclusively by `platform.callback.ringing`; shown at no other
    /// time. The line is `OwnerAssistantPolicy.callbackNotice`: for a fleet session
    /// exactly "Meridian fleet support is calling you now"; an owner session names
    /// the maker's customer care. Masked number beneath.
    @ViewBuilder
    private var callbackRingingBanner: some View {
        if let vm = viewModel, vm.isCallbackRinging {
            VStack(spacing: 4) {
                HStack(spacing: 10) {
                    Image(systemName: "phone.fill")
                        .font(.title3)
                        .foregroundStyle(Color.green)
                        .frame(width: 28)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(OwnerAssistantPolicy.callbackNotice(
                            callerName: OwnerAssistantPolicy.callbackCallerName(
                                serverName: vm.callbackCallerName,
                                isOwnerSession: isOwnerSession)))
                            .font(.subheadline).bold()
                            .accessibilityIdentifier("callbackRingingNoticeText")
                        if let masked = vm.callbackMaskedNumber, !masked.isEmpty {
                            Text(masked)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .accessibilityIdentifier("callbackRingingMaskedNumber")
                        }
                    }
                    Spacer()
                }
                .padding(12)
                .frame(maxWidth: .infinity)
                .background(
                    RoundedRectangle(cornerRadius: 12)
                        .fill(Color.green.opacity(0.12))
                        .overlay(
                            RoundedRectangle(cornerRadius: 12)
                                .strokeBorder(Color.green.opacity(0.35), lineWidth: 1)
                        )
                )
            }
            .accessibilityIdentifier("callbackRingingBanner")
        }
    }

    // MARK: - Handoff UI

    /// Top-of-screen banner that appears whenever a handoff is active.
    /// Color + copy track the HandoffState progression:
    /// initiated/connecting = amber ("Connecting you…"), connected = green
    /// ("Connected to {agent}"), ended/failed = grey.
    @ViewBuilder
    private var handoffBanner: some View {
        if let vm = viewModel, vm.handoffState != .none {
            handoffBannerContent(state: vm.handoffState)
        }
    }

    @ViewBuilder
    private func handoffBannerContent(state: VoiceSessionViewModel.HandoffState) -> some View {
        let spec = handoffBannerSpec(state: state)
        HStack(spacing: 12) {
            Image(systemName: spec.icon)
                .font(.title3)
                .foregroundStyle(spec.accent)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(spec.title).font(.subheadline).bold()
                Text(spec.subtitle).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            // For ended / failed states, offer a quick dismiss so the
            // banner doesn't linger forever once the chat is over.
            if case .ended = state {
                dismissHandoffButton
            } else if case .failed = state {
                dismissHandoffButton
            }
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 12)
                .fill(spec.accent.opacity(0.12))
                .overlay(
                    RoundedRectangle(cornerRadius: 12)
                        .strokeBorder(spec.accent.opacity(0.35), lineWidth: 1)
                )
        )
    }

    /// Small roadside strip shown once the /escalate Lambda recorded a
    /// roadside request (`rsaDispatched`). Separate from the main banner
    /// because it carries different information. Sits directly under the
    /// banner so the visual grouping reads as "this whole cluster is about
    /// the current incident".
    ///
    /// Wording is deliberately NOT "dispatched to your location": the dispatch
    /// behind it is simulated and may still fail after the request is recorded
    /// (CVX RSA spec `2026-09-23-cvx-rsa-stub-dispatch` Task 4.1). The copy lives
    /// in `EscalationRecommendation` so it is test-pinned.
    @ViewBuilder
    private var rsaStrip: some View {
        if let vm = viewModel, handoffHasRsa(vm.handoffState) {
            rsaStripRow(
                text: EscalationRecommendation.roadsideRequestedNotice,
                icon: "car.fill",
                fill: Color.orange.opacity(0.85)
            )
        } else if let vm = viewModel,
                  vm.lastEscalationIntent == .roadside,
                  vm.handoffIsActive {
            // The driver asked for roadside and the chat opened, but the
            // request was not recorded. Say so rather than stay silent.
            rsaStripRow(
                text: EscalationRecommendation.roadsideNotRecordedNotice,
                icon: "exclamationmark.triangle",
                fill: Color.gray.opacity(0.85)
            )
        }
    }

    private func rsaStripRow(text: String, icon: String, fill: Color) -> some View {
        HStack(spacing: 8) {
            Image(systemName: icon).foregroundStyle(.white)
            Text(text)
                .font(.caption).bold()
                .foregroundStyle(.white)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
        .background(
            RoundedRectangle(cornerRadius: 10)
                .fill(fill)
        )
        .accessibilityElement(children: .combine)
    }

    /// Chat bubbles for the Connect-agent conversation. Only rendered
    /// once we're actually connected (so the strip doesn't flash during
    /// the 2-3s of "Connecting…").
    @ViewBuilder
    private func chatCard(proxy: ScrollViewProxy) -> some View {
        if let vm = viewModel, handoffIsChatActive(vm.handoffState) {
            SectionCard(chatCardTitle(state: vm.handoffState), theme: theme) {
                if vm.chatMessages.isEmpty {
                    Text("Say hi — your support agent can see this conversation.")
                        .font(.caption).foregroundStyle(.secondary)
                        .padding(.vertical, 6)
                } else {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(vm.chatMessages) { msg in
                            chatBubble(msg)
                                .id("chat-\(msg.id)")
                        }
                    }
                    .onChange(of: vm.chatMessages.count) { _, _ in
                        if let last = vm.chatMessages.last {
                            withAnimation(.easeOut(duration: 0.2)) {
                                proxy.scrollTo("chat-\(last.id)", anchor: .bottom)
                            }
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func chatBubble(_ message: VoiceSessionViewModel.ChatMessage) -> some View {
        if message.role == "SYSTEM" {
            // Supervisor-provided fault diagnosis. Rendered inline in
            // the chat thread but visually distinct from driver/agent
            // bubbles — full-width, outlined, tinted panel with an
            // info icon. Not pinned: the message participates in the
            // scroll flow so Kevin's follow-ups naturally land below
            // it. Added 2026-05-11.
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "info.circle.fill")
                    .foregroundStyle(.orange)
                    .font(.body)
                    .padding(.top, 2)
                VStack(alignment: .leading, spacing: 4) {
                    if let name = OwnerAssistantPolicy.systemBubbleLabel(
                        displayName: message.displayName, isOwnerSession: isOwnerSession),
                       !name.isEmpty {
                        Text(name)
                            .font(.caption2).bold()
                            .foregroundStyle(.secondary)
                    }
                    Text(message.text)
                        .font(.subheadline)
                        .foregroundStyle(.primary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
            .background(
                RoundedRectangle(cornerRadius: 12)
                    .fill(Color.orange.opacity(0.08))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 12)
                    .stroke(Color.orange.opacity(0.35), lineWidth: 1)
            )
        } else {
            HStack {
                if message.isFromDriver { Spacer(minLength: 32) }
                VStack(alignment: .leading, spacing: 2) {
                    if !message.isFromDriver, let name = message.displayName, !name.isEmpty {
                        Text(name).font(.caption2).bold()
                            .foregroundStyle(.secondary)
                    }
                    Text(message.text)
                        .font(.subheadline)
                        .foregroundStyle(message.isFromDriver ? .white : .primary)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(
                    RoundedRectangle(cornerRadius: 14)
                        .fill(message.isFromDriver
                              ? theme.primary
                              : Color(.tertiarySystemGroupedBackground))
                )
                if !message.isFromDriver { Spacer(minLength: 32) }
            }
        }
    }

    @ViewBuilder
    private var dismissHandoffButton: some View {
        Button {
            Task { await viewModel?.endHandoff() }
        } label: {
            Image(systemName: "xmark.circle.fill")
                .font(.title3).foregroundStyle(.secondary)
        }
        .accessibilityLabel("Dismiss")
    }

    // MARK: - Handoff helpers (pure)

    private struct HandoffBannerSpec {
        let icon: String
        let title: String
        let subtitle: String
        let accent: Color
    }

    private func handoffBannerSpec(
        state: VoiceSessionViewModel.HandoffState
    ) -> HandoffBannerSpec {
        switch state {
        case .none:
            // Caller guards against this; return a neutral spec just in case.
            return .init(icon: "person.fill", title: "", subtitle: "", accent: .gray)
        case .initiated(let severity, _):
            let copy = OwnerAssistantPolicy.handoffConnectingCopy(
                severity: severity, isOwnerSession: isOwnerSession)
            return .init(
                icon: "person.wave.2.fill",
                title: copy.title,
                subtitle: copy.subtitle,
                accent: .orange
            )
        case .connecting(let severity, _, _):
            let copy = OwnerAssistantPolicy.handoffConnectingCopy(
                severity: severity, isOwnerSession: isOwnerSession)
            return .init(
                icon: "person.wave.2.fill",
                title: copy.title,
                subtitle: copy.subtitle,
                accent: .orange
            )
        case .connected(let severity, _, _, let agentName):
            let copy = OwnerAssistantPolicy.handoffConnectedCopy(
                severity: severity, agentName: agentName, isOwnerSession: isOwnerSession)
            return .init(
                icon: "person.fill.checkmark",
                title: copy.title,
                subtitle: copy.subtitle,
                accent: .green
            )
        case .ended(let reason):
            return .init(
                icon: "person.fill.xmark",
                title: "Chat ended",
                subtitle: reasonCopy(reason),
                accent: .gray
            )
        case .failed(let message):
            return .init(
                icon: "exclamationmark.triangle.fill",
                title: "Couldn't connect you to an agent",
                subtitle: message,
                accent: .red
            )
        }
    }

    private func reasonCopy(_ raw: String) -> String {
        switch raw {
        case "driver-ended": return "You ended the chat."
        case "chat-ended-by-agent": return "Your agent closed the chat."
        default: return raw.isEmpty ? "Chat closed." : raw
        }
    }

    private func handoffHasRsa(_ state: VoiceSessionViewModel.HandoffState) -> Bool {
        switch state {
        case .initiated(_, let rsa),
             .connecting(_, let rsa, _),
             .connected(_, let rsa, _, _):
            return rsa
        default: return false
        }
    }

    private func handoffIsChatActive(_ state: VoiceSessionViewModel.HandoffState) -> Bool {
        switch state {
        case .connecting, .connected: return true
        default: return false
        }
    }

    private func chatCardTitle(state: VoiceSessionViewModel.HandoffState) -> String {
        if case .connected(_, _, _, let agentName) = state, let name = agentName {
            return "Chat with \(name)"
        }
        return "Support chat"
    }

    /// Surfaces `VoiceSessionViewModel.novaUnresponsive` — the state the silence
    /// watchdog sets when Nova stops responding after a tool result.
    ///
    /// **This banner did not exist until 2026-08-19, and its absence is why the
    /// failure looked like a crash.** `handleNovaUnresponsive()` sets the flag and its
    /// own comment states "the UI banner (driven by `novaUnresponsive`) is the
    /// actionable element" — but nothing outside the view model read the property, so
    /// the only user-visible signal was one transcript line in a voice-first UI. From
    /// the outside that is indistinguishable from the app dying.
    ///
    /// Observed cause when it fires: Nova's bidi loop assumes tool calls return in
    /// ~1 s (see `~/.kiro/steering/agentic-tiers.md`), and a slow or long tool chain
    /// breaks its post-tool speech — on 2026-08-19 `triage` alone took 2385 ms. The
    /// latency is not fixable from here; making the outcome legible and recoverable is.
    @ViewBuilder
    private var unresponsiveBanner: some View {
        if let vm = viewModel, vm.novaUnresponsive {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "exclamationmark.bubble")
                    .foregroundStyle(Color(.systemOrange))
                VStack(alignment: .leading, spacing: 3) {
                    Text("The assistant stopped responding")
                        .font(.subheadline.weight(.semibold))
                    Text("It was still working when the reply timed out. Your session "
                         + "is still connected — ask again, or tap the mic.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 0)
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10)
                .fill(Color(.systemOrange).opacity(0.12)))
            .accessibilityElement(children: .combine)
            .accessibilityLabel("The assistant stopped responding. It was still "
                + "working when the reply timed out. Your session is still connected. "
                + "Ask again, or tap the mic.")
        }
    }

    @ViewBuilder
    private var errorCard: some View {
        if let vm = viewModel, case .error(let message) = vm.state {
            SectionCard(theme: theme) {
                HStack(spacing: 12) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange).font(.title3)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Session error").font(.subheadline).bold()
                        Text(message).font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("Retry") {
                        Task { await vm.connect() }
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                }
            }
        }
    }

    private var controlBar: some View {
        VStack(alignment: .leading, spacing: 6) {
            if isTypingLocked {
                Label(OwnerAssistantPolicy.typingLockMessage, systemImage: "car.fill")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("typingLockedNotice")
            }
            if let photo = pendingPhoto, photoQuestionsAvailable {
                PendingPhotoChip(image: photo) { pendingPhoto = nil }
            }
            HStack(spacing: 12) {
                if photoQuestionsAvailable {
                    OwnerPhotoAttachButton(pendingPhoto: $pendingPhoto,
                                           disabled: isTypingLocked || photoQuestionInFlight,
                                           tint: theme.primary)
                }
                TextField(textFieldPlaceholder, text: $typedMessage)
                    .textFieldStyle(.roundedBorder)
                    .disabled(!isSignedIn || isTalking || isTypingLocked)
                    .onSubmit(submitTypedMessage)

                actionButton
            }
        }
    }

    // MARK: - Owner assistant (spec 2026-11-10-oem-owner-assistant Group 5)

    /// The signed-in user is a private owner (`OwnerAssistantPolicy.isOwnerUser`: the
    /// `vehicle-owner` group, segment `oem` or not loaded). Read from the current token,
    /// not the voice session, so the typing lock holds while a session reconnects and
    /// ends at sign-out.
    private var isOwnerSession: Bool {
        var token: String?
        if case .signedIn(let t, _) = session.authState { token = t }
        return OwnerAssistantPolicy.isOwnerUser(idToken: token,
                                                tenantSegment: session.tenantConfig?.segment)
    }

    /// Typed input and photo off while an owner's car moves (Task 5.2).
    private var isTypingLocked: Bool {
        OwnerAssistantPolicy.isTypingLocked(
            isOwnerSession: isOwnerSession,
            speedKmh: session.liveState?.speed,
            isConnected: session.liveState?.isConnected == true)
    }

    /// Photo questions (Task 5.3): owner session, feature on, not in a Connect chat.
    private var photoQuestionsAvailable: Bool {
        OwnerAssistantFeatures.photoQuestionsEnabled && isOwnerSession && isSignedIn
            && !isChatActive
    }

    /// Thumbs under assistant answers (Task 5.4).
    private var answerFeedbackAvailable: Bool {
        OwnerAssistantFeatures.answerFeedbackEnabled && isOwnerSession && isSignedIn
    }

    private var hasTypedText: Bool {
        !typedMessage.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// Something to send by the send button: typed text, or a photo when photo
    /// questions are available. Never while the typing lock is on.
    private var hasSendableInput: Bool {
        guard !isTypingLocked else { return false }
        return hasTypedText || (pendingPhoto != nil && photoQuestionsAvailable)
    }

    private func askPhotoQuestion(text: String, photo: UIImage) async {
        guard let vm = viewModel, case .signedIn(let token, _) = session.authState else { return }
        let question = OwnerPhotoQuestionClient.question(from: text)
        vm.appendPhotoQuestion(question)
        photoQuestionInFlight = true
        defer { photoQuestionInFlight = false }
        let photoSessionId = OwnerPhotoQuestionClient.newSessionId()
        do {
            // Resize and encode off the main actor: a 12 MP photo may be JPEG-encoded
            // up to four times before it fits.
            let jpeg = try await Task.detached(priority: .userInitiated) {
                try OwnerPhotoPrep.jpegData(from: photo)
            }.value
            let answer = try await OwnerPhotoQuestionClient().ask(
                question: question, jpeg: jpeg, idToken: token,
                sessionId: photoSessionId,
                tenantId: session.activeTenantId,
                tenantSegment: session.tenantConfig?.segment,
                vehicleId: session.effectiveVehicleId,
                tenantDisplayName: session.tenantConfig?.displayName,
                distanceUnit: session.tenantConfig?.distanceUnit)
            NSLog("📷 PHOTO: answer received len=%d", answer.count)
            vm.appendPhotoAnswer(answer, sessionId: photoSessionId)
        } catch {
            NSLog("📷 PHOTO: question failed: %@", LogSafe.describe(error))
            vm.appendPhotoAnswer(OwnerPhotoQuestionClient.failureLine, sessionId: nil)
        }
    }

    /// Mode-switching button:
    /// - text field has content → up-arrow (send typed message)
    /// - empty + session .ready → mic (start talking)
    /// - session .talking → stop (end talking)
    /// - all other states → disabled gray mic
    @ViewBuilder
    private var actionButton: some View {
        let mode = currentActionMode
        Button {
            if mode == .startTalking {
                micActionPending = true
            }
            Task {
                await performAction(for: mode)
                // Keep spinner visible until state transitions to .talking.
                if mode == .startTalking {
                    let deadline = Date().addingTimeInterval(8.0)
                    while Date() < deadline {
                        if viewModel?.isTalking == true { break }
                        if let vm = viewModel, case .error = vm.state { break }
                        try? await Task.sleep(nanoseconds: 50_000_000)
                    }
                }
                micActionPending = false
            }
        } label: {
            Group {
                if micActionPending && mode == .startTalking {
                    ProgressView()
                        .tint(.white)
                        .controlSize(.small)
                } else {
                    Image(systemName: mode.icon)
                        .foregroundStyle(.white)
                }
            }
            .frame(width: 44, height: 44)
            .background(Circle().fill(mode.color(theme: theme)))
        }
        .accessibilityLabel(mode.accessibilityLabel)
        .disabled(mode == .disabled || micActionPending)
    }

    private enum ActionMode: Equatable {
        case send, startTalking, stopTalking, disabled

        var icon: String {
            switch self {
            case .send: return "arrow.up"
            case .startTalking: return "mic.fill"
            case .stopTalking: return "waveform"  // live listening indicator
            case .disabled: return "mic.slash.fill"
            }
        }

        func color(theme: TenantTheme) -> Color {
            switch self {
            case .send, .startTalking: return theme.primary
            case .stopTalking: return .green  // green = live mic
            case .disabled: return .gray
            }
        }

        var accessibilityLabel: String {
            switch self {
            case .send: return "Send message"
            case .startTalking: return "Start talking"
            case .stopTalking: return "Listening — tap to cancel"
            case .disabled: return "Unavailable"
            }
        }
    }

    private var currentActionMode: ActionMode {
        guard isSignedIn else { return .disabled }
        // Chat handover: once Connect is connecting or live, we're in
        // text-with-agent mode. Hide the mic entirely — Nova Sonic
        // shouldn't be interrupting Kevin mid-chat. Send button stays
        // (text → Connect), otherwise disabled.
        //
        // Driver can still end the chat via the handoff banner's end
        // button, which tears down the Connect chat and flips the
        // session back to the voice-assistant path.
        if isChatActive {
            if hasSendableInput {
                return .send
            }
            return .disabled
        }
        if isTalking { return .stopTalking }
        if hasSendableInput {
            return .send
        }
        // Mic available in .ready, .connecting, .speaking (barge-in to
        // interrupt the assistant), and .thinking (user wants to change
        // mind). The viewmodel's talkStart() handles the state transition
        // in all these cases. Tap-during-connect will no-op at the
        // viewmodel layer if the WebSocket isn't open yet — connect is
        // usually <1s so the user doesn't notice. This avoids the
        // "I tapped mic and nothing happened" frustration when the
        // assistant is mid-response.
        if let vm = viewModel,
           vm.state == .ready
            || vm.state == .connecting
            || vm.state == .speaking
            || vm.state == .thinking {
            return .startTalking
        }
        return .disabled
    }

    private func performAction(for mode: ActionMode) async {
        guard let vm = viewModel else { return }
        switch mode {
        case .send:
            // The car may have started moving since the button showed send.
            guard !isTypingLocked else { return }
            let text = typedMessage
            typedMessage = ""
            if !isChatActive, photoQuestionsAvailable, let photo = pendingPhoto {
                pendingPhoto = nil
                await askPhotoQuestion(text: text, photo: photo)
                return
            }
            // Route text into the Connect chat while a handoff is live.
            // Kevin sees the driver's typed messages appear in his CCP
            // instead of Nova Sonic getting them. The voice session
            // stays up so Nova can keep narrating context.
            if isChatActive {
                await vm.sendChatMessage(text)
            } else {
                await vm.sendText(text)
            }
        case .startTalking:
            await vm.talkStart()
        case .stopTalking:
            await vm.talkStop()
        case .disabled:
            break
        }
    }

    private var textFieldPlaceholder: String {
        if isTypingLocked { return OwnerAssistantPolicy.typingLockMessage }
        if isTalking { return "Listening…" }
        if isChatActive {
            return isOwnerSession ? "Message customer care…" : "Message fleet support…"
        }
        return "Type a message…"
    }

    private var isTalking: Bool {
        viewModel?.isTalking == true
    }

    /// True when a Connect chat handoff is either connecting or connected.
    /// Drives the send button's routing (chat vs voice) and the text-field
    /// placeholder copy.
    private var isChatActive: Bool {
        guard let vm = viewModel else { return false }
        switch vm.handoffState {
        case .connecting, .connected: return true
        default: return false
        }
    }

    @ViewBuilder
    private func bookingCard(booking: VoiceSessionViewModel.BookingConfirmation) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                    Text("Appointment Confirmed")
                        .font(.subheadline.bold())
                }
                Text(booking.centerName)
                    .font(.subheadline)
                Text(booking.requestNumber)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Button(action: {
                    onClose?()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                        onNavigateToService?()
                    }
                }) {
                    HStack(spacing: 4) {
                        Image(systemName: "calendar")
                        Text("View in Service")
                    }
                    .font(.caption.bold())
                    .padding(.horizontal, 10).padding(.vertical, 6)
                    .background(theme.primary)
                    .foregroundStyle(.white)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                }
            }
            .padding(12)
            .background(
                RoundedRectangle(cornerRadius: 14)
                    .fill(Color(.tertiarySystemGroupedBackground))
                    .overlay(
                        RoundedRectangle(cornerRadius: 14)
                            .stroke(Color.green.opacity(0.3), lineWidth: 1)
                    )
            )
            Spacer(minLength: 32)
        }
    }

    @ViewBuilder
    private func infoCard(info: VoiceSessionViewModel.InfoCard) -> some View {
        // Lightweight markdown bubble for sub-agent reference data
        // (e.g. tire pressure spec). SwiftUI's Text(LocalizedStringKey)
        // renders **bold** and _italic_ inline but collapses single
        // newlines into spaces, so we split on newlines and render
        // each line as its own Text. Empty lines become small
        // vertical gaps so the visual structure (title, blank,
        // bullets, blank, italic note) is preserved.
        HStack {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(info.markdown.split(
                    separator: "\n",
                    omittingEmptySubsequences: false
                ).enumerated()), id: \.offset) { _, line in
                    if line.isEmpty {
                        Color.clear.frame(height: 4)
                    } else {
                        Text(LocalizedStringKey(String(line)))
                            .font(.subheadline)
                            .textSelection(.enabled)
                    }
                }
            }
            .padding(12)
            .background(
                RoundedRectangle(cornerRadius: 14)
                    .fill(Color(.tertiarySystemGroupedBackground))
                    .overlay(
                        RoundedRectangle(cornerRadius: 14)
                            .stroke(theme.primary.opacity(0.25), lineWidth: 1)
                    )
            )
            Spacer(minLength: 32)
        }
    }

    @ViewBuilder
    private func bubble(role: String, text: String, isFinal: Bool, isPending: Bool, isThinking: Bool = false) -> some View {
        HStack {
            if role == "user" { Spacer(minLength: 32) }
            if isThinking {
                HStack(spacing: 4) {
                    ForEach(0..<3, id: \.self) { i in
                        Circle()
                            .fill(theme.primary.opacity(0.6))
                            .frame(width: 8, height: 8)
                            .scaleEffect(1.0)
                            .animation(
                                .easeInOut(duration: 0.6)
                                .repeatForever(autoreverses: true)
                                .delay(Double(i) * 0.2),
                                value: true
                            )
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 12)
                .background(
                    RoundedRectangle(cornerRadius: 14)
                        .fill(Color(.tertiarySystemGroupedBackground))
                )
            } else {
                bubbleText(role: role, text: displayText(text, isFinal: isFinal))
                    .font(.subheadline)
                    .italic(isPending)
                    .padding(.horizontal, 12).padding(.vertical, 8)
                    .foregroundStyle(role == "user" ? .white : .primary)
                    .background(
                        RoundedRectangle(cornerRadius: 14)
                            .fill(role == "user"
                                  ? theme.primary.opacity(isPending ? 0.55 : 1.0)
                                  : Color(.tertiarySystemGroupedBackground))
                    )
                    .opacity(isFinal ? 1.0 : 0.7)
            }
            if role == "assistant" { Spacer(minLength: 32) }
        }
    }

    private func displayText(_ text: String, isFinal: Bool) -> String {
        if text.isEmpty { return "…" }
        return isFinal ? text : text + " …"
    }

    /// An assistant answer renders its basic markdown (`AssistantMarkdown`), for owners
    /// and fleet users alike; the user's own words are shown as typed or heard.
    private func bubbleText(role: String, text: String) -> Text {
        role == "assistant" ? Text(AssistantMarkdown.attributed(text)) : Text(verbatim: text)
    }

    // MARK: - State-derived helpers

    private var isSignedIn: Bool {
        if case .signedIn = session.authState { return true }
        return false
    }

    private var statusTitle: String {
        guard let vm = viewModel else { return "Ready" }
        switch vm.state {
        case .disconnected: return "Ready"
        case .connecting: return "Ready"     // connect is async; don't bother the user
        case .ready: return "Ready"
        case .talking: return "Listening"
        case .thinking: return "Thinking…"
        case .speaking: return "Speaking"
        case .error: return "Error"
        }
    }

    private var statusSubtitle: String {
        guard let vm = viewModel else {
            return "Type a message or tap the mic to begin."
        }
        switch vm.state {
        case .disconnected:
            return isSignedIn
                ? "Type a message or tap the mic to begin."
                : "Sign in to begin."
        case .connecting:
            // Same copy as .ready — connection races with the user's first
            // action and if they type/talk during connect, we queue silently.
            return "Type a message or tap the mic to begin."
        case .ready:
            return "Type a message or tap the mic to begin."
        case .talking:
            return "Speak naturally — I'll stop listening when you pause."
        case .thinking:
            return "Got it — one moment."
        case .speaking:
            return "Tap mic to interrupt."
        case .error:
            return "Tap Retry to reconnect."
        }
    }

    private var statusIconSpec: (String, Color, Bool) {
        guard let vm = viewModel else { return ("waveform", theme.primary, false) }
        switch vm.state {
        case .disconnected: return ("waveform", theme.primary, false)
        case .connecting: return ("waveform", theme.primary, false)  // hidden from user
        case .ready: return ("waveform", theme.primary, false)
        case .talking: return ("waveform.and.mic", .green, true)
        case .thinking: return ("brain", theme.primary, true)
        case .speaking: return ("waveform", theme.primary, true)
        case .error: return ("exclamationmark.triangle.fill", .orange, false)
        }
    }

    // MARK: - Actions

    /// Handler for the text field's return/submit key. Routes through
    /// the unified performAction so there's a single send code path.
    private func submitTypedMessage() {
        Task { await performAction(for: .send) }
    }

    /// One thumbs tap (Task 5.4). The store posts at most once per answer.
    private func rateAnswer(_ answerId: UUID, _ rating: AnswerFeedbackStore.Rating) {
        var token: String?
        if case .signedIn(let t, _) = session.authState { token = t }
        let sessionId = viewModel?.feedbackSessionId(for: answerId)
        Task {
            await answerFeedback.rate(answerId, rating, sessionId: sessionId, idToken: token)
        }
    }
}

// MARK: - Animation helpers

private struct PulseIfActive: ViewModifier {
    let active: Bool
    let color: Color
    @State private var pulse = false

    func body(content: Content) -> some View {
        content
            .overlay(
                Group {
                    if active {
                        Circle()
                            .stroke(color.opacity(0.4), lineWidth: 2)
                            .scaleEffect(pulse ? 1.4 : 1.0)
                            .opacity(pulse ? 0.0 : 1.0)
                            .frame(width: 44, height: 44)
                    }
                }
            )
            .onChange(of: active) { _, newValue in
                if newValue {
                    withAnimation(.easeOut(duration: 1.0).repeatForever(autoreverses: false)) {
                        pulse = true
                    }
                } else {
                    pulse = false
                }
            }
    }
}

// MARK: - Connect preparation seam (spec 2026-11-05-avx-proactive-p0-alert, review cycle 4 W3)

/// What `AssistantTabView.prepareConnect` needs from the view model.
/// `VoiceSessionViewModel` conforms; `ProactiveP0PrepareConnectTests` drives a
/// fake whose `state` and `isConnectInFlight` change on a script.
@MainActor
protocol ConnectPreparable: AnyObject {
    var state: VoiceSessionViewModel.State { get }
    var isConnectInFlight: Bool { get }
    var pendingAvxFindingId: String? { get set }
    var pendingOpenReason: String? { get set }
    /// Busy inputs for the service_rec restart rule (`WakeWordGate.isSessionBusy`): a
    /// `.ready` session with a live chat, a ringing callback or the mic held is not cut.
    var isTalking: Bool { get }
    var handoffIsActive: Bool { get }
    var isCallbackRinging: Bool { get }
    /// Conversation content and P0 state for the service_rec restart guard.
    /// A `.ready` session with a non-empty transcript, a P0 open reason, or an
    /// active speech synthesizer is not cut by `service_rec`.
    var transcript: [VoiceSessionViewModel.TranscriptEntry] { get }
    var synthesizerIsSpeaking: Bool { get }
    var sessionOpenReason: String? { get }
    /// P0 classification guard (review cycle 2 Suggestion 1): a session that has
    /// surfaced a P0 via the in-session watcher (not `p0_push`, but the same event
    /// raised while the session was already open) must not be cut by `service_rec`.
    var latestClassification: String? { get }
    func disconnect() async
}

/// Fakes written before the service_rec rule have none of the busy inputs: idle.
/// `VoiceSessionViewModel` supplies its own properties.
extension ConnectPreparable {
    var isTalking: Bool { false }
    var handoffIsActive: Bool { false }
    var isCallbackRinging: Bool { false }
    var transcript: [VoiceSessionViewModel.TranscriptEntry] { [] }
    var synthesizerIsSpeaking: Bool { false }
    var sessionOpenReason: String? { nil }
    var latestClassification: String? { nil }
}

extension VoiceSessionViewModel: ConnectPreparable {}
