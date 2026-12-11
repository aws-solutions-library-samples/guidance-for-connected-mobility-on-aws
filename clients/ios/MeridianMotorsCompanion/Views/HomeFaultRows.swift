// HomeFaultRows.swift
// MeridianMotorsCompanion
//
// Home-tab banner: individual fault rows derived from active DTCs.
// Owner proactive service (AVX spec 2026-11-12-owner-proactive-service, Group 8).

import Foundation

/// Maps the sorted `activeDtcs` array into compact banner rows for the Home tab.
///
/// Rules (each guarded by a mutant test):
///   M1 — ACTIVE status only (case-insensitive).
///   M2 — CRITICAL / HIGH / MEDIUM only (AppSession.severityRank ≤ 2).
///   M3 — Never codes that start with RECALL (they have their own row).
///   M4 — Decoder-form descriptions ("DTC X reported via UDS 0x19 on Y") are
///         replaced with the plain-words fallback.
enum HomeFaultRows {

    struct Row: Equatable, Identifiable {
        let id: String        // dtc.id — stable across renders
        let code: String
        let words: String     // human-readable description or fallback
        let severity: String  // original severity string from the DTC
    }

    // MARK: - Public API

    /// Returns one `Row` per distinct fault code, filtered and ordered.
    ///
    /// Input `dtcs` must already be sorted (severity then newest) —
    /// `AppSession.activeDtcs` satisfies this.
    static func rows(from dtcs: [ActiveDtc]) -> [Row] {
        var seen = Set<String>()
        var result: [Row] = []
        for dtc in dtcs {
            // M1: ACTIVE status only (case-insensitive)
            guard dtc.status.uppercased() == "ACTIVE" else { continue }
            // M2: CRITICAL / HIGH / MEDIUM only (rank ≤ 2)
            guard AppSession.severityRank(dtc.severity) <= 2 else { continue }
            // M3: never RECALL-prefixed codes
            guard !dtc.code.uppercased().hasPrefix("RECALL") else { continue }
            // One row per code — first occurrence keeps the highest-severity entry
            guard seen.insert(dtc.code).inserted else { continue }
            result.append(Row(
                id: dtc.id,
                code: dtc.code,
                words: description(for: dtc),
                severity: dtc.severity ?? ""
            ))
        }
        return result
    }

    // MARK: - Helpers

    private static func description(for dtc: ActiveDtc) -> String {
        // D7: an EVT_ entry always shows its event text, whatever description the
        // server sent, so neither the code nor fault language reaches the driver.
        if dtc.code.uppercased().hasPrefix("EVT_") {
            return eventText(for: dtc.code)
        }
        let desc = (dtc.description ?? "").trimmingCharacters(in: .whitespaces)
        // M4: empty OR decoder-form → fallback
        if desc.isEmpty || isDecoderText(desc) {
            return "A fault was reported (\(dtc.code))"
        }
        return desc
    }

    /// Returns `true` when `desc` matches the raw UDS decoder form:
    ///   "DTC <code> reported via UDS 0x19 on <signal>"
    private static func isDecoderText(_ desc: String) -> Bool {
        desc.hasPrefix("DTC ") && desc.contains("reported via UDS 0x19 on ")
    }

    // MARK: - EVT_ event text (spec 2026-12-08-critical-events-engine D7)

    /// Human-readable display text for a critical-event alert code.
    ///
    /// Used as the banner row description when no server-supplied text is present,
    /// and as the header label in `AlertsTabView` and `VehicleTabView` so that the
    /// raw `EVT_` code string never reaches the driver (D7).
    static func eventText(for code: String) -> String {
        switch code.uppercased() {
        case "EVT_TIRE_FAST_LEAK":        return "Rapid tire pressure loss"
        case "EVT_ENGINE_OVERHEAT_FAST":  return "Engine overheating fast"
        case "EVT_TIRE_OVERHEAT":         return "Tire running hot"
        default:                           return "Vehicle event detected"
        }
    }
}
