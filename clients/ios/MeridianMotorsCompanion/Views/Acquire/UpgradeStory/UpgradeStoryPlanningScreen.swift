import SwiftUI

/// Block 9 of the upgrade story — planning (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Animated checklist that ticks each step after ~0.6 s. Respects Reduce Motion by
/// showing all steps ticked at once. After the last tick, the estimated date range
/// appears in accent and "Review your order" becomes enabled.
struct UpgradeStoryPlanningScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    @State private var tickedCount: Int = 0
    @State private var tickTask: Task<Void, Never>? = nil
    /// Captured on appear so the date range is stable while the animation runs.
    @State private var planningNow: Date = Date()

    private var planningSteps: [String] {
        Self.steps(for: state, now: planningNow)
    }
    private var allDone: Bool { tickedCount >= planningSteps.count }
    private var dateRangeString: String {
        Self.dateRange(weeks: state.deliveryWeeks, from: planningNow)
    }

    // MARK: - Testable: checklist steps

    /// One string per planning step, in display order.
    ///
    /// Steps:
    ///  1. Trim availability (always present)
    ///  2. Interior (always present)
    ///  3. Accessories (omitted when none selected)
    ///  4. Delivery routing (always present)
    ///  5. Estimated delivery date range (always present)
    static func steps(for state: UpgradeStoryState, now: Date = Date()) -> [String] {
        var out: [String] = []

        // 1. Trim / availability
        switch state.trim.availability {
        case .finalAssembly:
            out.append("Found an unsold \(state.trim.name) in final assembly")
        case .inStock:
            out.append("Found a \(state.trim.name) in dealer stock")
        }

        // 2. Interior
        let interior = state.interior
        let lo = interior.addedWeeks.lowerBound
        let hi = interior.addedWeeks.upperBound
        if lo == 0 && hi == 0 {
            out.append("\(interior.name) interior: parts in stock")
        } else {
            out.append("\(interior.name) interior: built to order, adds \(lo)–\(hi) weeks")
        }

        // 3. Accessories (skipped when none)
        let n = state.accessoryIds.count
        if n > 0 {
            let w = UpgradeStoryCatalog.accessoryAddedWeeks
            let weeks = w.lowerBound == w.upperBound ? "\(w.lowerBound)" : "\(w.lowerBound)–\(w.upperBound)"
            out.append("\(n) \(n == 1 ? "accessory" : "accessories") fitted at the dealer, adds \(weeks) weeks")
        }

        // 4. Delivery routing
        let dealerLabel = state.dealerName ?? "your dealer"
        switch state.deliveryMethod {
        case .dealer:
            out.append("Transport booked to \(dealerLabel)")
        case .home:
            out.append("Home delivery from \(dealerLabel)")
        }

        // 5. Estimated delivery date
        out.append("Estimated delivery \(dateRange(weeks: state.deliveryWeeks, from: now))")

        return out
    }

    // MARK: - Testable: date range formatting

    /// Formats a week-count range as "Jan 4 – Jan 18" (en_US).
    /// When the two dates fall in different years, includes both years:
    /// "Dec 28, 2026 – Jan 11, 2027".
    static func dateRange(weeks: ClosedRange<Int>, from: Date) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.locale = Locale(identifier: "en_US")
        guard
            let lo = cal.date(byAdding: .weekOfYear, value: weeks.lowerBound, to: from),
            let hi = cal.date(byAdding: .weekOfYear, value: weeks.upperBound, to: from)
        else { return "" }

        let loYear = cal.component(.year, from: lo)
        let hiYear = cal.component(.year, from: hi)

        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US")

        if loYear != hiYear {
            f.dateFormat = "MMM d, yyyy"
            return "\(f.string(from: lo)) \u{2013} \(f.string(from: hi))"
        } else {
            f.dateFormat = "MMM d"
            return "\(f.string(from: lo)) \u{2013} \(f.string(from: hi))"
        }
    }

    // MARK: - Animation

    /// The count every (re)start of the animation begins at: always 0.
    /// Extracted so tests can assert the restart never resumes from a stale mid-way count.
    static func initialTickCount() -> Int { 0 }

    private func startAnimation() {
        // Cancel any running tick task before resetting, so two tasks never run at once.
        tickTask?.cancel()
        tickTask = nil
        tickedCount = Self.initialTickCount()
        planningNow = Date()
        guard !reduceMotion else {
            tickedCount = planningSteps.count
            return
        }
        let newTask = Task { @MainActor in
            for i in 0..<planningSteps.count {
                if Task.isCancelled { break }
                try? await Task.sleep(nanoseconds: 600_000_000)
                if Task.isCancelled { break }
                tickedCount = i + 1
            }
        }
        tickTask = newTask
    }

    // MARK: - View

    var body: some View {
        ZStack(alignment: .bottom) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    StoryCard {
                        Text("Planning your build")
                            .font(StoryFont.title)

                        VStack(alignment: .leading, spacing: 12) {
                            ForEach(planningSteps.indices, id: \.self) { idx in
                                HStack(alignment: .top, spacing: 10) {
                                    Image(systemName: idx < tickedCount
                                          ? "checkmark.circle.fill" : "circle")
                                        .foregroundStyle(idx < tickedCount
                                                         ? StoryPalette.accent : StoryPalette.warmGrey)
                                        .accessibilityHidden(true)
                                    Text(planningSteps[idx])
                                        .font(StoryFont.body)
                                        .foregroundStyle(StoryPalette.ink)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                                .accessibilityElement(children: .combine)
                                .accessibilityLabel(planningSteps[idx]
                                    + (idx < tickedCount ? ", confirmed" : ""))
                            }
                        }
                        .accessibilityIdentifier("upgrade-story.planning.steps")

                        if allDone {
                            Text(dateRangeString)
                                .font(StoryFont.figure)
                                .foregroundStyle(StoryPalette.accent)
                                .padding(.top, 8)
                                .accessibilityIdentifier("upgrade-story.planning.date-range")
                        }
                    }

                    StoryFootnote(text: UpgradeStoryCatalog.planningFootnote)
                        .padding(.bottom, 80)
                }
                .padding(16)
            }

            StoryPrimaryButton(title: "Review your order", action: onContinue)
                .disabled(!allDone)
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
                .background(StoryPalette.page.ignoresSafeArea(edges: .bottom))
        }
        .onAppear { startAnimation() }
    }
}
