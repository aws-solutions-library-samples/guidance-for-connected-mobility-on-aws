import Foundation

/// The owner assistant's client-side rules (AVX spec `2026-11-10-oem-owner-assistant`
/// § A and § F, Group 5). Pure functions, so each rule has a unit test.
enum OwnerAssistantPolicy {

    // MARK: - Persona header (Task 5.1)

    /// Short name of the persona custom header. `AgentCoreSigner` prefixes it, so the
    /// server reads `x-amzn-bedrock-agentcore-runtime-custom-persona-id`
    /// (AVX `agents/supervisor/bidi_app.py` `PERSONA_ID_HEADER`). The staging bidi
    /// runtime's `requestHeaderAllowlist` lists exactly
    /// `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Persona-Id`; AgentCore drops an
    /// unlisted header with no error, so a different casing here degrades silently to
    /// `fleet_driver`. Pinned by `VSABidiClientPersonaHeaderTests`.
    static let personaHeaderName = "Persona-Id"

    /// The persona the owner assistant runs as (AVX `persona_definitions.py`).
    static let vehicleOwnerPersona = "vehicle_owner"

    /// The Cognito group the server requires before it honours the header
    /// (AVX `bidi_app.py` `_GROUP_GATED_PERSONAS`).
    static let vehicleOwnerGroup = "vehicle-owner"

    /// The `Persona-Id` value to send, or nil to send no header.
    ///
    /// `vehicle_owner` for an owner user (`isOwnerUser`), and only once
    /// `headerEnabled` (default `OwnerAssistantFeatures.ownerPersonaHeaderEnabled`): a
    /// bidi runtime without the group gate and the owner persona of this spec would
    /// serve the old `vehicle_owner` persona, which carries the Acquire tools
    /// (lead capture, offers).
    static func personaHeaderValue(
        idToken: String?, tenantSegment: String?,
        headerEnabled: Bool = OwnerAssistantFeatures.ownerPersonaHeaderEnabled
    ) -> String? {
        guard headerEnabled, isOwnerUser(idToken: idToken, tenantSegment: tenantSegment)
        else { return nil }
        return vehicleOwnerPersona
    }

    /// True for a private owner: the ID token carries the `vehicle-owner` group AND the
    /// tenant segment is `oem` or not loaded yet. Drives the persona header, the typing
    /// lock and the customer care name. Why not "segment is oem" alone, as the spec's
    /// task text says:
    /// - Every shipping tenant (`meridian`) is segment `oem`, so a segment-only rule
    ///   would treat every fleet driver as an owner too.
    /// - The voice session is pre-warmed at sign-in (`SignInView`), before
    ///   `MainTabView` loads the tenant config, so a segment-only rule would open the
    ///   owner's first session as `fleet_driver` for its whole life.
    /// The server's group check is the authority for the persona; this only decides
    /// when asking is worthwhile.
    static func isOwnerUser(idToken: String?, tenantSegment: String?) -> Bool {
        guard let idToken, cognitoGroups(fromIdToken: idToken).contains(vehicleOwnerGroup)
        else { return false }
        if let tenantSegment, LayoutSegment.from(tenantSegment) != .oem { return false }
        return true
    }

    /// `cognito:groups` from an ID token's payload. Empty when the token can't be
    /// decoded or has no groups. Reads the claim unverified: the result only chooses
    /// whether to ASK for a persona, and the server verifies the token.
    static func cognitoGroups(fromIdToken token: String) -> [String] {
        let parts = token.components(separatedBy: ".")
        guard parts.count == 3 else { return [] }
        var b64 = parts[1]
            .replacingOccurrences(of: "-", with: "+")
            .replacingOccurrences(of: "_", with: "/")
        let rem = b64.count % 4
        if rem != 0 { b64 += String(repeating: "=", count: 4 - rem) }
        guard let data = Data(base64Encoded: b64),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return [] }
        if let groups = json["cognito:groups"] as? [String] { return groups }
        if let one = json["cognito:groups"] as? String { return [one] }
        return []
    }

    // MARK: - Call-back caller name

    /// What the server sends today for every persona (AVX `bidi_app.py`
    /// `platform.callback.ringing`), and the decoder's default when the key is absent.
    static let fleetSupportCallerName = "Meridian fleet support"

    /// What a private owner sees: the maker's customer care, not a fleet desk.
    static let ownerCustomerCareName = "Meridian Customer Care"

    /// The caller name the call-back banner shows.
    ///
    /// An owner session (the client asked for `vehicle_owner`) replaces the fleet
    /// desk's name with customer care, whether the server sent the fleet name or
    /// nothing. Any other name the server sends is shown as sent, so a server that
    /// later names the line per tenant wins.
    static func callbackCallerName(serverName: String?, isOwnerSession: Bool) -> String {
        let sent = (serverName ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if isOwnerSession && (sent.isEmpty || sent == fleetSupportCallerName) {
            return ownerCustomerCareName
        }
        return sent.isEmpty ? fleetSupportCallerName : sent
    }

    /// The banner's one line. For a fleet session this is exactly
    /// "Meridian fleet support is calling you now" (pinned by `ProactiveP0Tests`).
    static func callbackNotice(callerName: String) -> String {
        "\(callerName) is calling you now"
    }

    // MARK: - Hand-off banner and chat (prompt 430)

    /// The hand-off banner's two lines.
    struct HandoffBannerCopy: Equatable {
        let title: String
        let subtitle: String
    }

    /// The banner while the chat opens (`.initiated`, `.connecting`).
    ///
    /// A fleet session keeps its text: "Connecting you to a human agent…" over
    /// "Priority zero — hang tight." An owner session names customer care and says the
    /// urgency in plain words (`ownerUrgency`): "priority zero" is an internal triage
    /// level, and the owner path already names customer care on the call-back banner.
    static func handoffConnectingCopy(severity: String, isOwnerSession: Bool) -> HandoffBannerCopy {
        guard isOwnerSession else {
            return .init(title: "Connecting you to a human agent…",
                         subtitle: "Priority \(fleetSeverityWord(severity)) — hang tight.")
        }
        let subtitle = ownerUrgency(severity).map { $0.prefix(1).uppercased() + $0.dropFirst() + " — hang tight." }
            ?? "Hang tight."
        return .init(title: "Connecting you to \(ownerCustomerCareName)…", subtitle: subtitle)
    }

    /// The banner once the chat is live (`.connected`).
    ///
    /// A fleet session keeps its text: "Connected to fleet support" (or the agent's name
    /// once one joins) over "Priority zero chat is live." An owner session shows
    /// "Connected to Meridian Customer Care" until an agent joins, then the agent's name,
    /// over "Your chat is live and marked urgent." (no urgency words below P1).
    static func handoffConnectedCopy(
        severity: String, agentName: String?, isOwnerSession: Bool
    ) -> HandoffBannerCopy {
        guard isOwnerSession else {
            return .init(title: "Connected to \(agentName ?? "fleet support")",
                         subtitle: "Priority \(fleetSeverityWord(severity)) chat is live.")
        }
        let agent = (agentName ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let subtitle = ownerUrgency(severity).map { "Your chat is live and marked \($0)." }
            ?? "Your chat is live."
        return .init(title: "Connected to \(agent.isEmpty ? ownerCustomerCareName : agent)",
                     subtitle: subtitle)
    }

    /// Plain words for a hand-off's urgency on the owner path: "urgent" for P0, "high
    /// priority" for P1, nil for anything else, so an owner never sees a P-level.
    static func ownerUrgency(_ severity: String) -> String? {
        switch severity.trimmingCharacters(in: .whitespacesAndNewlines).uppercased() {
        case "P0": return "urgent"
        case "P1": return "high priority"
        default: return nil
        }
    }

    /// The fleet banner's spoken-style level ("P0" → "zero"); any other value as sent.
    static func fleetSeverityWord(_ severity: String) -> String {
        switch severity {
        case "P0": return "zero"
        case "P1": return "one"
        case "P2": return "two"
        case "P3": return "three"
        default: return severity
        }
    }

    /// Sender name of the fault-diagnosis bubble the app puts at the top of the chat
    /// (`VoiceSessionViewModel.handleEscalation`). "VSA" is the platform's internal name.
    static let diagnosisBubbleSender = "VSA"

    /// What an owner sees over that bubble: the tab's title.
    static let ownerDiagnosisBubbleLabel = "Assistant"

    /// The label over a SYSTEM bubble. An owner sees `ownerDiagnosisBubbleLabel` instead
    /// of `diagnosisBubbleSender`; a fleet session keeps "VSA"; any other sender is shown
    /// as sent. The bubble's text comes from the server and is shown as sent.
    static func systemBubbleLabel(displayName: String?, isOwnerSession: Bool) -> String? {
        if isOwnerSession && displayName == diagnosisBubbleSender { return ownerDiagnosisBubbleLabel }
        return displayName
    }

    // MARK: - No typing while the car moves (Task 5.2)

    /// Above this live speed the typed field and the photo button are off.
    static let typingLockSpeedMph = 3.0

    /// Shown in place of the typing prompt while the car moves.
    static let typingLockMessage = "Use voice while driving"

    /// True when typed input must be off: an owner session whose car is connected and
    /// whose live speed is above 3 mph.
    ///
    /// `speedKmh` is the live-state `speed` (km/h, like every CMS speed). A car the
    /// live state doesn't call connected isn't moving as far as the app knows: its last
    /// speed is whatever it reported before it went quiet, and a parked car's stale
    /// reading would lock the field until the next connection. (The WebSocket path marks
    /// the state connected on every message and keeps the last speed when a message has
    /// none, so a car that goes quiet mid-drive stays locked until the next live-state
    /// read: the safe direction.)
    static func isTypingLocked(isOwnerSession: Bool, speedKmh: Double?, isConnected: Bool) -> Bool {
        guard isOwnerSession, isConnected, let speedKmh, speedKmh.isFinite else { return false }
        return SpeedUnits.mph(fromKmh: speedKmh) > typingLockSpeedMph
    }
}

/// Owner assistant switches the deploying window turns on as the backend lands.
/// - `ownerPersonaHeaderEnabled`: on only once the staging bidi runtime carries AVX
///   Group 2 (`_gate_persona` and the rewritten `vehicle_owner` persona); see
///   `personaHeaderValue`.
/// - `photoQuestionsEnabled` / `answerFeedbackEnabled`: on only once prompt 409's routes
///   (`POST /assistant/chat` with an image, `POST /assistant/feedback`) are deployed.
enum OwnerAssistantFeatures {
    static let ownerPersonaHeaderEnabled = true  // bidi v95 has Group 2 (AVX decisions 2026-11-11 02:40Z)
    // Flipped 2026-11-11 (AVX prompt 413): `/assistant/chat` takes photos for `vehicle-owner` and the
    // guardrail checks images (vsa-staging-api 14:45Z, guardrail 14:34Z, text runtime v53 14:48Z);
    // `/assistant/feedback` is live (14:45Z). Live checks 14:50Z: AVX decisions.md.
    static let photoQuestionsEnabled = true
    static let answerFeedbackEnabled = true
}
