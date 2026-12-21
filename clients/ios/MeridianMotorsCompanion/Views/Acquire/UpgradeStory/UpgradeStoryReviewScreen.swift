import SwiftUI

/// Block 10 of the upgrade story — review before placing the reservation
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`, K8a).
///
/// Layout (kiosk "Review Order & Delivery"):
///  1. Dark title card: "Review Order & Delivery"
///  2. Cream "Order summary" card: angled car image + summaryRows
///  3. Dark "Estimated delivery" card: date range + deliveryRows
///  4. Dark price card (priceLines)
///  5. Dark finance card (computed monthly, basis footnote, rate, current loan, disclosure)
///  6. demoFootnote + "Only your tap…"
///  7. Primary button "Confirm order" → state.placeReservation()
///
/// View-independent logic lives in static funcs so unit tests can call them directly.
struct UpgradeStoryReviewScreen: View {

    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    var body: some View {
        ScrollView {
            VStack(spacing: 16) {
                titleCard
                orderSummaryCard
                estimatedDeliveryCard
                if !Self.priceLines(state).isEmpty {
                    priceCard
                }
                financeCardView
                StoryFootnote(text: Self.demoFootnote)
                    .padding(.horizontal, 4)
                StoryFootnote(text: "Only your tap places this reservation.")
                    .padding(.horizontal, 4)
                StoryPrimaryButton(title: Self.ctaTitle) {
                    state.placeReservation()
                    onContinue()
                }
            }
            .padding(16)
        }
        .accessibilityIdentifier("upgrade-story.review")
    }

    // MARK: - Title card (dark)

    private var titleCard: some View {
        StoryCard {
            Text("Review Order & Delivery")
                .font(StoryFont.title)
                .accessibilityIdentifier("upgrade-story.review.title")
        }
    }

    // MARK: - Order summary card (cream)

    private var orderSummaryCard: some View {
        StoryCard(background: StoryPalette.cream, foreground: StoryPalette.inkOnCream) {
            Text("Order summary")
                .font(StoryFont.section)
                .accessibilityIdentifier("upgrade-story.review.summary-heading")
            StoryCarImage(colour: state.colour.id, angle: .angled)
                .frame(maxHeight: 180)
                .frame(maxWidth: .infinity)
                .accessibilityIdentifier("upgrade-story.review.car-image")
            Divider().background(StoryPalette.divider)
            ForEach(Self.summaryRows(state), id: \.label) { row in
                summaryRow(row.label, row.value)
            }
        }
        .accessibilityIdentifier("upgrade-story.review.car-card")
    }

    private func summaryRow(_ label: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label)
                .font(StoryFont.caption)
                .foregroundStyle(StoryPalette.warmGrey)
            Spacer(minLength: 4)
            Text(value)
                .font(StoryFont.caption)
                .multilineTextAlignment(.trailing)
        }
    }

    // MARK: - Estimated delivery card (dark)

    private var estimatedDeliveryCard: some View {
        StoryCard {
            Text("Estimated delivery")
                .font(StoryFont.section)
            Text(Self.dateRange(for: state))
                .font(StoryFont.figure)
                .foregroundStyle(StoryPalette.accent)
                .accessibilityIdentifier("upgrade-story.review.delivery-date")
            Divider().background(StoryPalette.warmGrey.opacity(0.3))
            ForEach(Self.deliveryRows(state), id: \.label) { row in
                StoryLineItem(label: row.label, value: row.value,
                              emphasised: row.label == "Total")
            }
        }
        .accessibilityIdentifier("upgrade-story.review.delivery-card")
    }

    // MARK: - Price card (dark)

    private var priceCard: some View {
        StoryCard {
            ForEach(Array(Self.priceLines(state).enumerated()), id: \.offset) { _, row in
                StoryLineItem(label: row.label, value: row.value, emphasised: row.emphasised)
            }
        }
        .accessibilityIdentifier("upgrade-story.review.price-card")
    }

    // MARK: - Finance card (dark)

    @ViewBuilder
    private var financeCardView: some View {
        let monthly    = Self.estimatedMonthly(state)
        let basis      = Self.monthlyBasis(state)
        let rate       = state.offer.finance?.rate
        let ef         = state.acquire?.existingFinance
        let efLine     = ef.flatMap { Self.existingFinanceLine($0) }
        let disclosure = state.offer.disclosure

        if monthly != nil || rate != nil || efLine != nil {
            StoryCard {
                if let m = monthly {
                    StoryLineItem(label: "Estimated monthly",
                                  value: "\(UpgradeStoryCatalog.formatDollars(m))/mo")
                }
                if let b = basis {
                    StoryFootnote(text: b, onDark: true)
                }
                if let r = rate {
                    StoryLineItem(label: "Rate", value: r)
                }
                if let ef = efLine {
                    StoryLineItem(label: "Your current loan", value: ef)
                }
                if let d = disclosure {
                    StoryFootnote(text: d, onDark: true)
                }
            }
            .accessibilityIdentifier("upgrade-story.review.finance-card")
        }
    }

    // MARK: - Static helpers (testable)

    /// CTA title (kiosk "Confirm order"). The walk harness taps by this title.
    static let ctaTitle = "Confirm order"

    /// Demo label for the review: trim price adders and option prices come from the
    /// on-device demo catalog; "Your current loan" is the tenant's example loan.
    static let demoFootnote =
        "Trim and option prices and your current loan are demo figures for this experience."

    // MARK: K8a — MUST 2: summary rows

    /// Rows for the cream "Order summary" card:
    ///   Model, Trim, Color, Interior, Accessories (names or "None"), Pickup.
    /// No "Edition" row (catalog has none).
    static func summaryRows(
        _ state: UpgradeStoryState
    ) -> [(label: String, value: String)] {
        var rows: [(label: String, value: String)] = []

        // Model: always "2027 Meridian Trailwind"
        rows.append(("Model", UpgradeStoryCatalog.fullModelName))

        // Trim: name without "Trailwind " prefix → "Sport", "Sport S", …
        let prefix = "Trailwind "
        let trimShort = state.trim.name.hasPrefix(prefix)
            ? String(state.trim.name.dropFirst(prefix.count))
            : state.trim.name
        rows.append(("Trim", trimShort))

        rows.append(("Color", state.colour.name))
        rows.append(("Interior", state.interior.name))

        let accNames = UpgradeStoryCatalog.accessories
            .filter { state.accessoryIds.contains($0.id) }
            .map(\.name)
        rows.append(("Accessories", accNames.isEmpty ? "None" : accNames.joined(separator: ", ")))

        let pickup: String
        switch state.deliveryMethod {
        case .dealer: pickup = state.dealerName ?? "Your dealer"
        case .home:   pickup = "Home delivery"
        }
        rows.append(("Pickup", pickup))

        return rows
    }

    // MARK: K8a — MUST 3: delivery rows

    /// Rows for the dark "Estimated delivery" card, built from the catalog rule:
    ///  - "Final assembly and transport" (finalAssembly) or "Dealer preparation" (inStock):
    ///    `trim.availability.baseWeeks`
    ///  - "{interior.name} interior": `interior.addedWeeks` (omitted when zero)
    ///  - "Dealer fitting": `accessoryAddedWeeks` (omitted when no accessories)
    ///  - "Home delivery": `DeliveryMethod.home.addedWeeks` (omitted when dealer pickup)
    ///  - "Total": `state.deliveryWeeks`
    ///
    /// The parts always sum to the Total (same rule as `UpgradeStoryCatalog.deliveryWeeks`).
    static func deliveryRows(
        _ state: UpgradeStoryState
    ) -> [(label: String, value: String)] {
        var rows: [(label: String, value: String)] = []

        // Availability
        let avail = state.trim.availability
        switch avail {
        case .finalAssembly:
            rows.append(("Final assembly and transport", weekRange(avail.baseWeeks)))
        case .inStock:
            rows.append(("Dealer preparation", weekRange(avail.baseWeeks)))
        }

        // Interior (omit when addedWeeks is zero)
        let iw = state.interior.addedWeeks
        if iw.upperBound > 0 {
            rows.append(("\(state.interior.name) interior", weekRange(iw)))
        }

        // Dealer fitting (any accessory chosen)
        if !state.accessoryIds.isEmpty {
            rows.append(("Dealer fitting", weekRange(UpgradeStoryCatalog.accessoryAddedWeeks)))
        }

        // Home delivery (+1 week from dealer)
        if state.deliveryMethod == .home {
            rows.append(("Home delivery", weekRange(UpgradeStoryCatalog.DeliveryMethod.home.addedWeeks)))
        }

        // Total
        rows.append(("Total", weekRange(state.deliveryWeeks)))

        return rows
    }

    /// Date range string from deliveryWeeks, using the planning screen helper (same rule).
    static func dateRange(for state: UpgradeStoryState, from now: Date = Date()) -> String {
        UpgradeStoryPlanningScreen.dateRange(weeks: state.deliveryWeeks, from: now)
    }

    // MARK: - Price rows (unchanged from pre-K8a)

    /// Price rows for the dark card, ordered per the spec.
    ///
    /// Returns an empty array when `state.yourPrice` is nil (tenant config has no price).
    /// Trade-in rows appear only when a trade-in estimate is set.
    static func priceLines(
        _ state: UpgradeStoryState
    ) -> [(label: String, value: String, emphasised: Bool)] {
        guard let yourPrice = state.yourPrice, let trimPrice = state.trimPrice else { return [] }
        var lines: [(label: String, value: String, emphasised: Bool)] = []
        lines.append(("MSRP", UpgradeStoryCatalog.formatDollars(trimPrice), false))
        if state.optionsTotal > 0 {
            lines.append(("Options", UpgradeStoryCatalog.formatDollars(state.optionsTotal), false))
        }
        if state.loyaltyCredit > 0 {
            lines.append(("Loyalty credit", UpgradeStoryCatalog.formatDollars(-state.loyaltyCredit), false))
        }
        lines.append(("Your price", UpgradeStoryCatalog.formatDollars(yourPrice), true))
        if let est = state.tradeInEstimate, let after = state.afterTradeIn {
            lines.append(("Trade-in estimate", UpgradeStoryCatalog.formatDollars(-est), false))
            lines.append(("After trade-in", UpgradeStoryCatalog.formatDollars(after), true))
        }
        return lines
    }

    // MARK: - Finance helpers (unchanged from pre-K8a)

    /// Amount to finance: the after-trade-in figure (or yourPrice when no trade-in), plus
    /// the outstanding balance on the owner's current loan. nil when there is no price.
    static func financed(_ state: UpgradeStoryState) -> Int? {
        guard let base = state.afterTradeIn ?? state.yourPrice else { return nil }
        let outstanding = UpgradeStoryCatalog.dollars(state.acquire?.existingFinance?.outstanding) ?? 0
        return base + outstanding
    }

    /// Extracts the leading decimal from a rate string such as "4.6% APR" → 4.6.
    /// Returns nil when the string doesn't start with a number.
    static func aprPercent(_ s: String?) -> Double? {
        guard let s else { return nil }
        let scanner = Scanner(string: s)
        scanner.charactersToBeSkipped = nil
        return scanner.scanDouble()
    }

    /// Standard amortised monthly payment P·r/(1−(1+r)^−n), rounded to whole dollars.
    ///
    /// P = `financed(_:)`, r = APR/100/12, n = `offer.finance?.termMonths`.
    /// Returns nil when any input is missing — never falls back to the tenant string.
    static func estimatedMonthly(_ state: UpgradeStoryState) -> Int? {
        guard let p = financed(state).map(Double.init),
              let apr = aprPercent(state.offer.finance?.rate),
              let n = state.offer.finance?.termMonths,
              n > 0
        else { return nil }
        let r = apr / 100.0 / 12.0
        guard r > 0 else { return Int((p / Double(n)).rounded()) }
        let payment = p * r / (1.0 - pow(1.0 + r, -Double(n)))
        return Int(payment.rounded())
    }

    /// Human-readable basis for the estimated monthly, shown as a footnote.
    /// "Worked out on this phone: $F over N months at X% APR[, including your current
    /// loan's $O balance]."  Loan clause omitted when outstanding is zero.
    /// Returns nil when inputs are insufficient to show the monthly line at all.
    static func monthlyBasis(_ state: UpgradeStoryState) -> String? {
        guard let p = financed(state),
              let apr = aprPercent(state.offer.finance?.rate),
              let n = state.offer.finance?.termMonths
        else { return nil }
        let outstanding = UpgradeStoryCatalog.dollars(state.acquire?.existingFinance?.outstanding) ?? 0
        let aprStr = apr.truncatingRemainder(dividingBy: 1) == 0
            ? "\(Int(apr))"
            : String(format: "%g", apr)
        var text = "Worked out on this phone: \(UpgradeStoryCatalog.formatDollars(p)) "
            + "over \(n) months at \(aprStr)% APR"
        if outstanding > 0 {
            text += ", including your current loan's "
                + "\(UpgradeStoryCatalog.formatDollars(outstanding)) balance."
        } else {
            text += "."
        }
        return text
    }

    // MARK: - Private helpers

    static func existingFinanceLine(_ ef: AcquireConfig.ExistingFinance) -> String? {
        var parts: [String] = []
        if let l = ef.lender { parts.append(l) }
        if let m = ef.monthly {
            // Append "/mo" only when the value doesn't already carry a "/".
            parts.append(m.contains("/") ? m : "\(m)/mo")
        }
        if let n = ef.monthsRemaining { parts.append("\(n) months left") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// Formats a week range as "2–3 weeks", "1 week", "4 weeks", etc.
    private static func weekRange(_ range: ClosedRange<Int>) -> String {
        let lo = range.lowerBound, hi = range.upperBound
        guard lo != hi else {
            return lo == 1 ? "1 week" : "\(lo) weeks"
        }
        return "\(lo)–\(hi) weeks"
    }
}
