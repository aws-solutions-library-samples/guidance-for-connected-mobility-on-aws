// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, § F / § D).
// Owner repair price (spec 2026-11-13-owner-repair-price, § E).
import Foundation

// MARK: - § F estimate disclosure (verbatim constant; tests pin this text)

/// The required disclosure text. The estimate is shown ONLY when `estimate_disclosure`
/// in the finding equals this string exactly (spec § E MUST #1 / § F "disclosure").
/// Wrong type or any deviation → no estimate shown; never makes the recommendation nil.
private let requiredEstimateDisclosure =
    "This is an estimate. Your dealer confirms the price when you check in."

// MARK: - § D coverage sentences (verbatim constants; tests pin this text)

private let coverageSentenceApproved =
    "This repair is likely covered by your Meridian warranty. Your dealer will confirm it at the visit."
private let coverageSentenceRequiresReview =
    "Your dealer will check whether your Meridian warranty covers this repair."
private let coverageSentenceDenied =
    "This repair may not be covered by your Meridian warranty. Your dealer can tell you the cost before any work starts."
private let coverageSentenceUnknown =
    "Your dealer will confirm whether your warranty covers this repair."

private let allCoverageSentences: [String] = [
    coverageSentenceApproved,
    coverageSentenceRequiresReview,
    coverageSentenceDenied,
    coverageSentenceUnknown,
]

// MARK: - Booking result types

/// Result of `VSAClient.bookRecommendation(findingId:)`.
enum BookRecommendationResult: Equatable {
    case booked(roId: String, requestNumber: String, dealerName: String, slot: String, replayed: Bool)
    case refused(BookRecommendationRefusal)
    case unavailable
}

/// Reason code on a 409 from `POST /book/recommendation`. The route answers
/// `{"error": "<code>"}` with no message (AVX `lambdas/api-book/book_recommendation.py`),
/// so the owner-facing words live here.
enum BookRecommendationRefusal: String, Equatable {
    case expired
    case slotPast = "slot_past"
    case slotMissing = "slot_missing"
    case repairMissing = "repair_missing"
    case cardClosed = "card_closed"
    /// A 409 reason this build doesn't recognise.
    case other

    init(code: String) { self = BookRecommendationRefusal(rawValue: code) ?? .other }

    var message: String {
        switch self {
        case .expired:
            return "This recommendation has expired. Check Home for the latest one."
        case .slotPast:
            return "That appointment time has passed. Ask the assistant for a new time."
        case .slotMissing, .repairMissing:
            return "This recommendation is missing booking details. Ask the assistant to book it."
        case .cardClosed:
            return "This recommendation is already closed."
        case .other:
            return "We couldn't book this visit. Try again later."
        }
    }
}

// MARK: - ServiceRecommendation

/// A decoded, pre-validated view over an `AvxFinding` of kind `concierge.service`.
///
/// Construction goes through `from(_:now:)` which enforces the kind / agent / expiry /
/// evidence guards described in spec § F.  The client never modifies or re-derives
/// any field — it renders what the Tier 2 artifact carried.
struct ServiceRecommendation: Equatable, Identifiable {
    let findingId: String
    let headline: String
    let detail: String
    let dealerSentence: String
    let narration: String
    /// The one § D coverage sentence contained verbatim in `narration`, or `nil`
    /// when none of the four sentences appears.
    let coverageSentence: String?
    let dealerName: String
    let slotLabel: String
    let repairWords: String
    let computedAt: String
    let expiresAt: String

    // MARK: - Estimate fields (spec 2026-11-13-owner-repair-price, § E)

    /// The estimate sentence from `owner_service.sentences.estimate_sentence`, or
    /// `nil` when absent, empty, or wrong type.
    ///
    /// The estimate is shown ONLY when this AND `estimateDisclosure` are both
    /// non-nil — the disclosure check is the correctness gate (MUST #1).
    let estimateSentence: String?

    /// The disclosure text, present only when it equals `requiredEstimateDisclosure`
    /// exactly. Never shown without `estimateSentence` also being non-nil.
    let estimateDisclosure: String?

    /// Pre-validated itemised breakdown lines, or `nil` when: the estimate is hidden,
    /// the field is absent or null, or any element is not a string (non-string items
    /// drop the whole list, MUST #1).
    let estimateItemised: [String]?

    /// `Identifiable` conformance — maps to `findingId`.
    var id: String { findingId }

    // MARK: - Factory

    /// Returns a `ServiceRecommendation` from `f`, or `nil` when any guard fails:
    ///
    /// - `findingKind != .conciergeService`
    /// - `agentId != .agent4LiteConcierge`
    /// - `expires_at ≤ now`
    /// - `owner_service.sentences` or `owner_service.recommendation` evidence absent,
    ///   or any required string field within is missing or empty
    static func from(_ f: AvxFinding, now: Date) -> ServiceRecommendation? {
        // 1. Kind + agent guard
        guard f.findingKind == .conciergeService,
              f.agentId == .agent4LiteConcierge else { return nil }

        // 2. Expiry guard — expires_at ≤ now → nil
        let formatter = ISO8601DateFormatter()
        guard let expiresDate = formatter.date(from: f.expiresAt),
              expiresDate > now else { return nil }

        // 3. Extract owner_service.sentences evidence
        guard let sentEvidence = f.evidence.first(where: { $0.kind == "owner_service.sentences" }),
              case .object(let sent) = sentEvidence.value,
              case .string(let headline)      = sent["headline"],      !headline.isEmpty,
              case .string(let narration)     = sent["narration"],     !narration.isEmpty,
              case .string(let dealerSentence) = sent["dealer_sentence"], !dealerSentence.isEmpty,
              case .string(let detail)        = sent["detail"],        !detail.isEmpty
        else { return nil }

        // 4. Extract owner_service.recommendation evidence
        guard let recEvidence = f.evidence.first(where: { $0.kind == "owner_service.recommendation" }),
              case .object(let rec) = recEvidence.value,
              case .string(let dealerName)  = rec["dealer_name"],  !dealerName.isEmpty,
              case .string(let slotLabel)   = rec["slot_label"],   !slotLabel.isEmpty,
              case .string(let repairWords) = rec["repair_words"], !repairWords.isEmpty
        else { return nil }

        // 5. coverageSentence: first § D sentence contained verbatim in narration
        let coverageSentence = allCoverageSentences.first { narration.contains($0) }

        // 6. Estimate fields (spec 2026-11-13-owner-repair-price, § E / MUST #1)
        //    Wrong types in any of these fields MUST NOT make the recommendation nil.
        let (estimateSentence, estimateDisclosure, estimateItemised) = extractEstimate(from: sent)

        return ServiceRecommendation(
            findingId: f.findingId,
            headline: headline,
            detail: detail,
            dealerSentence: dealerSentence,
            narration: narration,
            coverageSentence: coverageSentence,
            dealerName: dealerName,
            slotLabel: slotLabel,
            repairWords: repairWords,
            computedAt: f.computedAt,
            expiresAt: f.expiresAt,
            estimateSentence: estimateSentence,
            estimateDisclosure: estimateDisclosure,
            estimateItemised: estimateItemised
        )
    }

    // MARK: - extractEstimate

    /// Extracts the three estimate fields from the `owner_service.sentences` evidence object.
    ///
    /// Rules (spec § E MUST #1):
    /// - `estimate_sentence` must be a non-empty string; otherwise all three are nil.
    /// - `estimate_disclosure` must equal `requiredEstimateDisclosure` exactly (not just
    ///   a prefix or substring); otherwise all three are nil. Never a price without the
    ///   disclosure.
    /// - `estimate_itemised` is extracted only when the estimate is shown; a non-string
    ///   element drops the whole list (not just that element).
    /// - Wrong types in any field NEVER make the recommendation itself nil — only the
    ///   estimate fields are suppressed.
    private static func extractEstimate(
        from sent: [String: AvxJSONValue]
    ) -> (sentence: String?, disclosure: String?, itemised: [String]?) {
        // estimate_sentence must be a non-empty string
        guard case .string(let sentence) = sent["estimate_sentence"],
              !sentence.isEmpty else {
            return (nil, nil, nil)
        }
        // estimate_disclosure must equal the required text exactly (MUST: never a price
        // without the disclosure; M1 guard: drop this → estimate shown without disclosure;
        // M2 guard: prefix match → accepts wrong disclosure text).
        guard case .string(let disclosure) = sent["estimate_disclosure"],
              disclosure == requiredEstimateDisclosure else {
            return (nil, nil, nil)
        }
        // estimate_itemised: only when estimate is shown; non-string items drop the
        // whole list (M3 guard: show itemised even when estimate hidden → test fails).
        var itemised: [String]? = nil
        if case .array(let arr) = sent["estimate_itemised"] {
            var allStrings = true
            var strs: [String] = []
            for item in arr {
                if case .string(let s) = item {
                    strs.append(s)
                } else {
                    allStrings = false
                    break
                }
            }
            if allStrings {
                itemised = strs
            }
        }
        return (sentence, disclosure, itemised)
    }

    // MARK: - newest

    /// Returns the `ServiceRecommendation` with the latest `computed_at` among the
    /// valid `concierge.service` findings in `findings`, or `nil` when none qualify.
    static func newest(in findings: [AvxFinding], now: Date) -> ServiceRecommendation? {
        let formatter = ISO8601DateFormatter()
        return findings
            .compactMap { f -> (ServiceRecommendation, Date)? in
                guard let rec = from(f, now: now),
                      let d = formatter.date(from: f.computedAt) else { return nil }
                return (rec, d)
            }
            .max(by: { $0.1 < $1.1 })
            .map { $0.0 }
    }
}

// MARK: - NotNowSurface

/// The surface from which the owner tapped "Not now" on a service recommendation card.
/// Passed to `ServiceRecommendation.notNow(actionStatus:surface:)` to implement spec § Decision 6.
enum NotNowSurface {
    case home
    case alerts
}

// MARK: - Loading (Home card, push-opened sheet)

extension ServiceRecommendation {

    // MARK: - notNow

    /// Returns the hide / dismiss decisions for a "Not now" tap on a service recommendation
    /// card, implementing spec § Decision 6.
    ///
    /// **Home** (`surface == .home`):
    /// - `nil` status (no action): hide=true, dismiss=false (no action to call)
    /// - `executed` / `in_progress` / `completed`: hide=true, dismiss=false (action already
    ///   finished; calling dismiss would corrupt history — server accepts `dismissed` as a
    ///   from-state and writes a second CMS row on the next Book tap)
    /// - any other non-nil status: hide=true, dismiss=true
    ///
    /// **Alerts tab** (`surface == .alerts`):
    /// - `nil` status: hide=false, dismiss=false (no action exists; card stays, booking available)
    /// - `executed` / `in_progress` / `completed`: hide=true, dismiss=false
    ///   (card disappears locally, no network call)
    /// - any other non-nil status: hide=false, dismiss=true (card stays; action dismissed)
    ///
    /// Both views call this helper.  Tested in `ServiceRecommendationTests` for every
    /// status × surface combination (nil, executed, in_progress, completed,
    /// pending_execution, dismissed).
    static func notNow(actionStatus: String?, surface: NotNowSurface) -> (hide: Bool, dismiss: Bool) {
        let isFinished: Bool
        if let status = actionStatus {
            switch status {
            case AvxActionStatus.executed.rawValue,
                 AvxActionStatus.inProgress.rawValue,
                 AvxActionStatus.completed.rawValue:
                isFinished = true
            default:
                isFinished = false
            }
        } else {
            isFinished = false
        }

        switch surface {
        case .home:
            // Home always hides the card; dismisses only when action exists and is not finished.
            let shouldDismiss = actionStatus != nil && !isFinished
            return (hide: true, dismiss: shouldDismiss)
        case .alerts:
            if actionStatus == nil {
                // No action: card stays, nothing sent.
                return (hide: false, dismiss: false)
            } else if isFinished {
                // Action already finished: hide card locally, send nothing.
                return (hide: true, dismiss: false)
            } else {
                // Pending/dismissed: dismiss the action, card stays.
                return (hide: false, dismiss: true)
            }
        }
    }

    // MARK: - Loading

    /// The newest live recommendation for the signed-in owner, or nil (none, or the read failed).
    /// Both successful-empty and network-failure return nil — use `fetchNewestResult` when you
    /// need to distinguish the two.
    static func fetchNewest(client: VSAClient, now: Date = Date()) async -> ServiceRecommendation? {
        guard let mine = try? await client.getMyFindings() else { return nil }
        return newest(in: mine.findings, now: now)
    }

    /// Like `fetchNewest`, but returns a `Result` so callers can distinguish a successful read
    /// that found no live recommendation (`.success(nil)`) from a read that failed (`.failure`).
    ///
    /// Used by `HomeTabView.loadServiceRecommendation` via `HomeTabView.nextServiceRec`.
    static func fetchNewestResult(client: VSAClient, now: Date = Date()) async -> Result<ServiceRecommendation?, Error> {
        do {
            let mine = try await client.getMyFindings()
            return .success(newest(in: mine.findings, now: now))
        } catch {
            return .failure(error)
        }
    }

    /// The live recommendation with this Finding id, or nil (gone, expired, or the read failed).
    static func fetch(findingId: String, client: VSAClient, now: Date = Date()) async -> ServiceRecommendation? {
        guard let mine = try? await client.getMyFindings() else { return nil }
        return matching(findingId: findingId, in: mine.findings, now: now)
    }

    /// Returns the live recommendation whose `findingId` equals `findingId`,
    /// or `nil` when no qualifying finding exists, it has expired, or the id
    /// is unknown.
    ///
    /// Pure: no network.  Tested in `ServiceRecommendationTests` with:
    /// - two live `concierge.service` Findings with different ids (returns the
    ///   requested one in both array orderings — M3 guard: ignoring id returns
    ///   the first element, which is wrong when it's not at index 0)
    /// - the requested id expired while another is live → nil (M4 guard:
    ///   skipping expiry returns non-nil)
    /// - an unknown id → nil
    static func matching(findingId: String, in findings: [AvxFinding], now: Date) -> ServiceRecommendation? {
        findings.lazy.compactMap { from($0, now: now) }.first { $0.findingId == findingId }
    }
}
