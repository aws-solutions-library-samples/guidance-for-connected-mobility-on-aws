import Foundation

// MARK: - AVX contract models
//
// Derived field-by-field from the byte-identical vendored schemas at
// `MeridianMotorsCompanionTests/Fixtures/avx/{finding,action}.schema.json`.
//
// These types are **owned by AVX core** (CVX repo `agents/tier2/schemas/`) and are
// inherited here by reference. Do NOT add a field, rename one, or widen an enum
// without a corresponding change in AVX core — `FixtureHashesTests` pins the schema
// bytes and will fail on drift. The one client-side widening is each enum's
// `.unknown` fallback, which is never sent to AVX; see "MARK: - Enums" below.
// If iOS needs a shape AVX core did not ship, that is an `[!]` and a PO
// conversation, per `spec.md` § Constraints.
//
// Naming: Swift properties are camelCase with an explicit `CodingKeys` mapping to the
// contract's snake_case. `CodingKeys` is written out rather than relying on
// `.convertFromSnakeCase` deliberately — the mapping is part of the contract surface,
// and a key-strategy change elsewhere in the app must not be able to silently
// re-map these.

// MARK: - Lossless arbitrary JSON

/// Represents the contract's genuinely untyped fields without losing information.
///
/// Two fields are schema-typed as free-form: `evidence[].value` (no `type` at all)
/// and `Action.parameters` (`type: object`, no declared properties). Modelling either
/// as `[String: String]` would decode today's fixtures and silently corrupt anything
/// nested or numeric; modelling them as `[String: Any]` is not `Codable`.
///
/// `integer` is a separate case from `number` on purpose: JSON `1124` must re-encode
/// as `1124`, not `1124.0`. Collapsing both into `Double` passes a decode test and
/// then fails a byte- or semantic-equality round-trip, which is exactly what Task
/// 1.4's round-trip assertion is for.
public enum AvxJSONValue: Codable, Equatable, Sendable {
    case string(String)
    case integer(Int)
    case number(Double)
    case bool(Bool)
    case object([String: AvxJSONValue])
    case array([AvxJSONValue])
    case null

    public init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() {
            self = .null
            return
        }
        // Bool before Int: `JSONDecoder` will happily decode `true` as `1` on some
        // platforms, which would round-trip a boolean out as a number.
        if let v = try? c.decode(Bool.self) {
            self = .bool(v)
        } else if let v = try? c.decode(Int.self) {
            self = .integer(v)
        } else if let v = try? c.decode(Double.self) {
            self = .number(v)
        } else if let v = try? c.decode(String.self) {
            self = .string(v)
        } else if let v = try? c.decode([AvxJSONValue].self) {
            self = .array(v)
        } else if let v = try? c.decode([String: AvxJSONValue].self) {
            self = .object(v)
        } else {
            throw DecodingError.dataCorruptedError(
                in: c, debugDescription: "Unrepresentable JSON value in AVX payload"
            )
        }
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .null: try c.encodeNil()
        case .bool(let v): try c.encode(v)
        case .integer(let v): try c.encode(v)
        case .number(let v): try c.encode(v)
        case .string(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .object(let v): try c.encode(v)
        }
    }
}

// MARK: - Enums (all pinned by FixtureHashesTests)
//
// Every enum below decodes a raw value this build doesn't know to its own `.unknown`
// case instead of throwing (issue `2026-10-02-ios-crash-on-unknown-record-values`).
// Without that, one record carrying a value added by a later AVX contract revision
// fails the whole response, and the user sees no cards at all, P0s included.
//
// Rules that keep `.unknown` safe:
// - `.unknown` is its own case with its own label. It never stands in for a known
//   value, so nothing is mislabelled.
// - The client never sends `.unknown` to AVX: `VSAClient.ApproveFindingRequest`
//   refuses to encode it.
// - A card whose record carries `.unknown` in a field that says what the record is
//   (agent, kind, severity, target, status) offers no Approve, Dismiss or Decline.
//   The phone can't describe what it would be agreeing to.
// - The contract's values are `allCases` minus `.unknown`. The schema pins in
//   `FixtureHashesTests` are unchanged: `.unknown` is client-side only.

/// `Action.status` — eight contract values, per AVX core addenda D4 (`dismissed`) and
/// D5 (`declined`, `failed`), plus the client-side `.unknown`.
///
/// The UI contract is that all eight render distinctly (`dismissed` is not
/// `cancelled`; `failed` is not `declined`). Decoding used to be strict so that an
/// unrecognised status could never be shown as one of the eight. `.unknown` keeps that
/// property, because it has its own label ("Unknown status") and never collapses into
/// a known status, and it stops one record with a new status hiding every other card.
public enum AvxActionStatus: String, Codable, CaseIterable, Sendable {
    case pendingExecution = "pending_execution"
    case executed
    case inProgress = "in_progress"
    case completed
    case cancelled
    case declined
    case dismissed
    case failed
    /// A status this build doesn't know. Client-side only; see the section note.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxActionStatus(rawValue: raw) ?? .unknown
    }
}

public enum AvxTargetSystem: String, Codable, CaseIterable, Sendable {
    case dms
    case vehicleCommand = "vehicle-command"
    case retail
    case none
    case chat
    /// Inbound direction: a dealer-originated proposal surfaced to the owner.
    /// Rendered by `AVXIosOwnerActionCard`, not offered in the owner's approve picker.
    case iosOwner = "ios-owner"
    /// A target this build doesn't know. Never offered in the approve picker and never
    /// encoded into a request.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxTargetSystem(rawValue: raw) ?? .unknown
    }
}

public enum AvxActionKind: String, Codable, CaseIterable, Sendable {
    case bookCombinedVisit = "book_combined_visit"
    case scheduleInspection = "schedule_inspection"
    case updateChargingSchedule = "update_charging_schedule"
    case fileWarrantyPre = "file_warranty_pre"
    case surfaceRecall = "surface_recall"
    case acknowledgeOnly = "acknowledge_only"
    /// An action kind this build doesn't know (for example an FI fleet kind from AVX
    /// contract v2.5). Never encoded into a request.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxActionKind(rawValue: raw) ?? .unknown
    }
}

/// Finding severity. `p0` is the safety-critical band whose `headline` and `detail`
/// MUST render verbatim — see `spec.md` § Deterministic-narration guards.
public enum AvxSeverity: String, Codable, CaseIterable, Sendable {
    case p0
    case attention
    case soon
    case routine
    case informational
    /// A severity this build doesn't know. Rendered verbatim, like `p0`, because the
    /// phone can't tell whether a new band is safety-critical.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxSeverity(rawValue: raw) ?? .unknown
    }

    /// True when this finding's narration must not be truncated, ellipsised, or
    /// softened by the client: `p0`, and any severity this build doesn't know.
    public var requiresVerbatimRendering: Bool { self == .p0 || self == .unknown }
}

public enum AvxConfidence: String, Codable, CaseIterable, Sendable {
    case low, medium, high
    /// A confidence value this build doesn't know.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxConfidence(rawValue: raw) ?? .unknown
    }
}

public enum AvxAgentId: String, Codable, CaseIterable, Sendable {
    case agent2VehicleHealth = "agent-2-vehicle-health"
    case agent1LiteEnergy = "agent-1-lite-energy"
    case agent3OwnershipCost = "agent-3-ownership-cost"
    case agent4LiteConcierge = "agent-4-lite-concierge"
    /// An agent this build doesn't know (for example an `agent-fi-*` fleet agent,
    /// which AVX keeps off phone routes but which must not break the list if one
    /// arrives).
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxAgentId(rawValue: raw) ?? .unknown
    }
}

public enum AvxFindingKind: String, Codable, CaseIterable, Sendable {
    case healthTires = "health.tires"
    case healthBrakes = "health.brakes"
    case healthBattery = "health.battery"
    /// Active fault codes outside tires, brakes and battery (spec
    /// `2026-09-25-avx-own-vehicle-findings`). Added at CVX commit 998d1aa.
    case healthDiagnostics = "health.diagnostics"
    case energyCharging = "energy.charging"
    case energyCost = "energy.cost"
    case coverageWarranty = "coverage.warranty"
    case coverageRecall = "coverage.recall"
    case loyaltyPoints = "loyalty.points"
    case loyaltyExpiry = "loyalty.expiry"
    case conciergeAppointment = "concierge.appointment"
    case conciergeService = "concierge.service"
    /// A roadside-only critical-event notice (critical events stage 2, spec
    /// 2026-12-10 D9): stranded, running dry, 12 V low while parked. Sent with
    /// severity `attention`, never P0, and no spoken directive. The card shows
    /// the Finding's own `headline` and `detail` (server-sent, user-signed copy).
    case criticalEventNotice = "critical_event_notice"
    /// Fallback for a `finding_kind` value the client does not yet recognise.
    ///
    /// Decodes to `.unknown` rather than failing the whole Findings list, so a
    /// server-side schema addendum can introduce a new kind without crashing older
    /// clients. The card renders a neutral generic representation (no category-
    /// specific icon, no crash). **Known-value encoding is unchanged**: `.unknown`
    /// never appears as an output from this client because we never write Finding
    /// payloads; if it somehow did, it would encode as the raw string `"unknown"`,
    /// which is not a valid AVX core value — that behaviour is intentional (the
    /// client is the reader, not the writer).
    case unknown

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        let raw = try container.decode(String.self)
        self = AvxFindingKind(rawValue: raw) ?? .unknown
    }
}

/// Evidence provenance. Rendered with a visual distinction per parent PRD § M14 —
/// `mocked` and `absent` must not present as `live`.
public enum AvxProvenance: String, Codable, CaseIterable, Sendable {
    case live, mocked, absent
    /// A provenance value this build doesn't know. Never presented as `live`.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxProvenance(rawValue: raw) ?? .unknown
    }
}

public enum AvxFailureKind: String, Codable, CaseIterable, Sendable {
    case targetRefused = "target_refused"
    case executorExhaustedRetries = "executor_exhausted_retries"
    case executorTerminalError = "executor_terminal_error"
    /// A failure classification this build doesn't know.
    case unknown

    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AvxFailureKind(rawValue: raw) ?? .unknown
    }
}

// MARK: - Shared sub-objects

/// `$defs/evidence_entry`. Shared by both Finding and Action.
public struct AvxEvidence: Codable, Equatable, Sendable {
    public let kind: String
    public let source: String
    public let sourceRef: String
    public let value: AvxJSONValue
    public let computedAt: String
    public let provenance: AvxProvenance
    public let vin: String?

    enum CodingKeys: String, CodingKey {
        case kind
        case source
        case sourceRef = "source_ref"
        case value
        case computedAt = "computed_at"
        case provenance
        case vin
    }
}

/// `$defs/scope` on Finding. Every field is optional in the schema; the schema's own
/// `allOf` constrains which combinations are legal, which `Codable` cannot express —
/// `finding_scope_two_fields_INVALID.json` is the vendored counter-example.
public struct AvxScope: Codable, Equatable, Sendable {
    public let vin: String?
    public let ownerId: String?
    public let fleetId: String?
    public let dealershipId: String?
    public let districtId: String?

    enum CodingKeys: String, CodingKey {
        case vin
        case ownerId = "owner_id"
        case fleetId = "fleet_id"
        case dealershipId = "dealership_id"
        case districtId = "district_id"
    }
}

/// `$defs/finding_audit_entry` — tracks re-computation, so it carries
/// `from_expires_at` / `to_expires_at` rather than a status transition.
public struct AvxFindingAuditEntry: Codable, Equatable, Sendable {
    public let at: String
    public let agentVersion: String
    public let inputsHash: String
    public let fromExpiresAt: String
    public let toExpiresAt: String
    public let note: String?

    enum CodingKeys: String, CodingKey {
        case at
        case agentVersion = "agent_version"
        case inputsHash = "inputs_hash"
        case fromExpiresAt = "from_expires_at"
        case toExpiresAt = "to_expires_at"
        case note
    }
}

/// `$defs/audit_entry` on Action — a status transition, optionally with a failure
/// classification and retry count (addendum D5).
public struct AvxActionAuditEntry: Codable, Equatable, Sendable {
    public let at: String
    public let by: String
    public let fromStatus: AvxActionStatus
    public let toStatus: AvxActionStatus
    public let note: String?
    public let failureKind: AvxFailureKind?
    public let retryCount: Int?

    enum CodingKeys: String, CodingKey {
        case at
        case by
        case fromStatus = "from_status"
        case toStatus = "to_status"
        case note
        case failureKind = "failure_kind"
        case retryCount = "retry_count"
    }
}

// MARK: - Finding

/// A Tier 2 agent's finding. Carries its own evidence and staleness, per the Tier 2
/// artifact contract in `~/.kiro/steering/agentic-tiers.md`.
///
/// The client is inert with respect to this content: it renders what the API returned
/// and never regenerates, summarises, or re-words it.
public struct AvxFinding: Codable, Equatable, Sendable, Identifiable {
    public let findingId: String
    public let findingKey: String
    public let agentId: AvxAgentId
    public let agentVersion: String
    public let scope: AvxScope
    public let severity: AvxSeverity
    public let computedAt: String
    public let expiresAt: String
    public let confidence: AvxConfidence
    public let findingKind: AvxFindingKind
    public let headline: String
    public let detail: String
    public let evidence: [AvxEvidence]
    public let inputsHash: String
    public let tokensUsed: Int
    public let costUsd: Double
    /// Present when the finding carries mandated disclosure text. Rendered verbatim.
    public let disclosureTxt: String?
    public let auditTrail: [AvxFindingAuditEntry]

    /// `Identifiable` conformance for SwiftUI lists. Maps to the contract's
    /// `finding_id`; it is NOT a rename of that field.
    public var id: String { findingId }

    enum CodingKeys: String, CodingKey {
        case findingId = "finding_id"
        case findingKey = "finding_key"
        case agentId = "agent_id"
        case agentVersion = "agent_version"
        case scope
        case severity
        case computedAt = "computed_at"
        case expiresAt = "expires_at"
        case confidence
        case findingKind = "finding_kind"
        case headline
        case detail
        case evidence
        case inputsHash = "inputs_hash"
        case tokensUsed = "tokens_used"
        case costUsd = "cost_usd"
        case disclosureTxt = "disclosure_txt"
        case auditTrail = "audit_trail"
    }
}

// MARK: - Action

/// An owner- or dealer-originated action derived from a Finding.
public struct AvxAction: Codable, Equatable, Sendable, Identifiable {
    public let actionId: String
    public let findingId: String
    public let createdBy: String
    public let createdAt: String
    public let updatedAt: String
    public let targetSystem: AvxTargetSystem
    /// e.g. a DMS repair-order reference. Absent until the executor returns one.
    public let targetRef: String?
    public let status: AvxActionStatus
    public let actionKind: AvxActionKind
    public let parameters: AvxJSONValue
    public let evidence: [AvxEvidence]
    public let auditTrail: [AvxActionAuditEntry]

    public var id: String { actionId }

    enum CodingKeys: String, CodingKey {
        case actionId = "action_id"
        case findingId = "finding_id"
        case createdBy = "created_by"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case targetSystem = "target_system"
        case targetRef = "target_ref"
        case status
        case actionKind = "action_kind"
        case parameters
        case evidence
        case auditTrail = "audit_trail"
    }
}

// MARK: - AvxAction local-mutation helpers

extension AvxAction {
    /// Returns a copy of this action with a new `status`.
    ///
    /// Used by `AVXCardsViewModel` for optimistic local state transitions
    /// (dismiss → `.dismissed`) before the server response arrives.
    func withStatus(_ newStatus: AvxActionStatus) -> AvxAction {
        AvxAction(
            actionId:     actionId,
            findingId:    findingId,
            createdBy:    createdBy,
            createdAt:    createdAt,
            updatedAt:    ISO8601DateFormatter().string(from: Date()),
            targetSystem: targetSystem,
            targetRef:    targetRef,
            status:       newStatus,
            actionKind:   actionKind,
            parameters:   parameters,
            evidence:     evidence,
            auditTrail:   auditTrail
        )
    }
}

// MARK: - Records carrying values this build doesn't know

extension AvxFinding {
    /// True when a field that says what this Finding is (its agent, kind or severity)
    /// holds a value this build doesn't know. Such a card renders read-only.
    var carriesUnknownIdentity: Bool {
        agentId == .unknown || findingKind == .unknown || severity == .unknown
    }
}

extension AvxAction {
    /// True when a field that says what this Action is or where it stands (its kind,
    /// target or status) holds a value this build doesn't know. Such a card offers no
    /// Approve or Decline.
    var carriesUnknownIdentity: Bool {
        actionKind == .unknown || targetSystem == .unknown || status == .unknown
    }
}

// MARK: - Lossy record lists

/// Decodes a JSON array of records one element at a time and drops the elements that
/// fail, so one malformed record never hides the others.
///
/// Used for the record arrays in AVX list responses (`GET /findings/me`,
/// `GET /actions/owner/{id}`). The enum fallbacks above handle a record with a value
/// this build doesn't know; this handles a record that is malformed some other way,
/// such as a missing required field. A JSON `null` element counts as skipped.
struct AvxLossyRecords<Element: Decodable>: Decodable {
    let records: [Element]
    /// How many elements were dropped. Callers surface this ("some findings aren't
    /// shown") rather than presenting the shorter list as complete.
    let skippedCount: Int

    init(from decoder: Decoder) throws {
        var container = try decoder.unkeyedContainer()
        var records: [Element] = []
        var skipped = 0
        while !container.isAtEnd {
            if try container.decodeNil() {
                skipped += 1
                continue
            }
            do {
                records.append(try container.decode(Element.self))
            } catch {
                // A failed element decode leaves the container on that element, so
                // step over it. `SkippedRecord` reads nothing and cannot fail on a
                // non-null value; if it ever did, the error propagates rather than
                // looping on the same element.
                _ = try container.decode(SkippedRecord.self)
                skipped += 1
            }
        }
        self.records = records
        self.skippedCount = skipped
    }

    private struct SkippedRecord: Decodable {
        init(from decoder: Decoder) throws {}
    }
}
