import SwiftUI

/// Block 4 of the upgrade story — trade-in (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Displays the owner's trade-in condition score, the factors that make up the score,
/// and the indicative trade-in range derived from the tenant's base credit. All distance
/// figures are in miles (the model stores km; this view converts before display).
struct UpgradeStoryTradeInScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void
    @Environment(AppSession.self) private var session

    var body: some View {
        let s = tradeScore
        return ZStack(alignment: .bottom) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    heroCard
                    conditionCard(s)
                    factorsCard(s)
                    rangeCard(s)
                    StoryFootnote(
                        text: Self.footnoteText(for: s),
                        onDark: false
                    )
                    .padding(.bottom, 80)
                }
                .padding(16)
            }
            StoryPrimaryButton(title: Self.ctaTitle, action: onContinue)
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
                .background(StoryPalette.page.ignoresSafeArea(edges: .bottom))
        }
        .onAppear { applyRange() }
        .onChange(of: state.offer.tradeInCredit) { _, _ in applyRange() }
    }

    // MARK: - Computed score

    private var tradeScore: TradeInScore {
        Self.score(
            vehicle: session.currentVehicle,
            completedService: session.completedService,
            healthScore: session.homeHealthScore
        )
    }

    // MARK: - Testable: score builder

    /// Builds a `TradeInScore` from connected-vehicle session data, replicating the
    /// logic in `UpgradeFlow.tradeInScore` so it is callable from tests.
    static func score(
        vehicle: VehicleInfo?,
        completedService: [ServiceRecord],
        healthScore: Int?,
        now: Date = Date()
    ) -> TradeInScore {
        let scheduled = completedService.filter {
            ($0.category ?? "").uppercased() == "SCHEDULED"
        }.count
        let repairs = completedService.count - scheduled

        var owned: Date? = nil
        if let raw = vehicle?.purchaseDate, !raw.isEmpty {
            let iso = ISO8601DateFormatter()
            iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            owned = iso.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
            if owned == nil {
                let df = DateFormatter()
                df.dateFormat = "yyyy-MM-dd"
                owned = df.date(from: String(raw.prefix(10)))
            }
        }

        return TradeInScore(
            healthScore: healthScore,
            // Rounded, not truncated: truncation lost up to 0.99 km, and the detail's km→mi
            // conversion then showed 1 mi less than Home for ~22% of readings (review cycle 2 W-a).
            odometerKm: (vehicle?.odometer ?? vehicle?.mileage).map { Int((Double($0) * 1.609344).rounded()) },
            totalTrips: vehicle?.totalTrips,
            ownedSince: owned,
            completedScheduledServices: scheduled,
            completedRepairs: max(repairs, 0),
            now: now
        )
    }

    // MARK: - Testable: miles conversion

    /// Rewrites each "N km" token in a factor detail string to the equivalent miles
    /// figure (×0.621371, thousands separators preserved, same decimal precision).
    /// Strings with no km token are returned unchanged.
    static func milesDetail(_ s: String) -> String {
        guard s.range(of: "km", options: .literal) != nil else { return s }
        let ns = s as NSString
        // Match a formatted number (integer or decimal, with optional comma separators)
        // followed by whitespace and the word "km".
        let pattern = "([\\d,]+(?:\\.\\d+)?)\\s+km\\b"
        guard let rx = try? NSRegularExpression(pattern: pattern) else { return s }
        var result = s
        let full = NSRange(location: 0, length: ns.length)
        for m in rx.matches(in: s, range: full).reversed() {
            guard m.numberOfRanges >= 2,
                  let matchRange = Range(m.range, in: s),
                  let numRange  = Range(m.range(at: 1), in: s) else { continue }
            let raw = String(s[numRange]).replacingOccurrences(of: ",", with: "")
            guard let km = Double(raw) else { continue }
            let miles = km * 0.621371
            let hasDec = String(s[numRange]).contains(".")
            let nf = NumberFormatter()
            nf.numberStyle = .decimal
            nf.maximumFractionDigits = hasDec ? 1 : 0
            nf.minimumFractionDigits = hasDec ? 1 : 0
            let miStr = nf.string(from: NSNumber(value: miles)) ?? String(format: "%.1f", miles)
            result.replaceSubrange(matchRange, with: "\(miStr) mi")
        }
        return result
    }

    // MARK: - Testable: footnote

    /// The text shown in the trade-in screen's disclaimer footnote.
    /// A static wrapper so tests can verify the footnote comes from `TradeInScore.disclaimer`
    /// without rendering the view.
    static func footnoteText(for score: TradeInScore) -> String {
        score.disclaimer
    }

    // MARK: - Testable: CTA title

    /// Primary button title matching the kiosk. The walk harness taps by this exact string.
    static let ctaTitle = "Find / Configure Vehicle"

    // MARK: - Testable: owner image colour

    /// The kiosk `StoryCarColour` for the owner's car, if the catalog has art for it.
    /// Only the Trailwind has kiosk art; returns nil for any other model (the caller
    /// falls back to the bundled vehicle still). Tests: 2023 Trailwind "Attitude Black" → .black;
    /// Azimuth (any colour) → nil.
    static func ownerImageColour(_ v: VehicleInfo?) -> StoryCarColour? {
        guard let v else { return nil }
        return UpgradeStoryCatalog.ownerCarColour(model: v.model, colour: v.color)
    }

    // MARK: - Testable: factor rows

    /// Converts `TradeInScore.factors` into the kiosk's (label, figure, rest) rows, in
    /// kiosk order. `figure` is shown in accent orange; `rest` follows in normal text.
    /// Labels follow kiosk wording: "Usage Pattern" (capital P), both service-record
    /// rows as "Service record". No point chips.
    static func factorRows(_ s: TradeInScore) -> [(label: String, figure: String, rest: String)] {
        var rows: [(label: String, figure: String, rest: String)] = []
        for f in s.factors {
            let detail = milesDetail(f.detail)
            switch f.label {
            case "Vehicle health":
                // "100/100 — ..." → figure: "100", rest: " / 100" (space before slash, kiosk style)
                let n = detail.split(separator: "/").first
                    .map { $0.trimmingCharacters(in: .whitespaces) } ?? detail
                rows.append((label: "Vehicle health", figure: n, rest: " / 100"))
            case "Distance for age":
                // "5,262 mi over 3.6 years — 86% below typical" → split on em dash
                if let r = detail.range(of: " \u{2014} ") {
                    rows.append((label: "Distance for age",
                                 figure: String(detail[..<r.lowerBound]),
                                 rest: " \u{2014} " + String(detail[r.upperBound...])))
                } else {
                    rows.append((label: "Distance for age", figure: detail, rest: ""))
                }
            case "Usage pattern":
                // "7.4 mi average over 443 trips" → figure: "7.4 mi", rest: " average…"
                if let r = detail.range(of: " average") {
                    rows.append((label: "Usage Pattern",
                                 figure: String(detail[..<r.lowerBound]),
                                 rest: String(detail[r.lowerBound...])))
                } else {
                    rows.append((label: "Usage Pattern", figure: detail, rest: ""))
                }
            case "Service record":
                // "1 scheduled services completed …" → figure: "1 scheduled", rest: " services…"
                if let r = detail.range(of: " services") {
                    rows.append((label: "Service record",
                                 figure: String(detail[..<r.lowerBound]),
                                 rest: String(detail[r.lowerBound...])))
                } else {
                    rows.append((label: "Service record", figure: detail, rest: ""))
                }
            case "Repair history":
                // "1 unscheduled repair visit" → figure: "1 unscheduled", rest: " repair visit"
                if let r = detail.range(of: " repair") {
                    rows.append((label: "Service record",
                                 figure: String(detail[..<r.lowerBound]),
                                 rest: String(detail[r.lowerBound...])))
                } else {
                    rows.append((label: "Service record", figure: detail, rest: ""))
                }
            default:
                rows.append((label: f.label, figure: detail, rest: ""))
            }
        }
        return rows
    }

    // MARK: - Testable: range application

    /// Applies the indicative trade-in range to `state.tradeInRange`, or clears it when
    /// the offer carries no trade-in credit. Called on appear and when inputs change.
    static func apply(range score: TradeInScore, to state: UpgradeStoryState) {
        guard let credit = state.offer.tradeInCredit,
              let base = UpgradeStoryCatalog.dollars(credit) else {
            state.tradeInRange = nil
            return
        }
        let r = score.indicativeRange(baseCredit: base)
        state.tradeInRange = (low: r.low, high: r.high)
    }

    private func applyRange() {
        Self.apply(range: tradeScore, to: state)
    }

    // MARK: - Views

    private var heroCard: some View {
        StoryCard {
            Text("Trade-in value")
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.warmGrey)
            if let v = session.currentVehicle {
                Text("We valued your \(v.displayTitle)")
                    .font(StoryFont.title)
            } else {
                Text("We valued your current car")
                    .font(StoryFont.title)
            }
            if let c = Self.ownerImageColour(session.currentVehicle) {
                StoryCarImage(colour: c, angle: .side)
                    .accessibilityLabel(session.currentVehicle?.displayTitle ?? "Your vehicle")
                    .accessibilityIdentifier("upgrade-story.trade-in.kiosk-image")
            } else if let v = session.currentVehicle,
                      let imageName = VehicleSweepView.bundledStaticImageName(
                          make: v.make, model: v.model, year: v.year) {
                Image(imageName)
                    .resizable()
                    .scaledToFit()
                    .accessibilityLabel(v.displayTitle)
                    .accessibilityIdentifier("upgrade-story.trade-in.vehicle-image")
            }
        }
        // `.contain` keeps the image's own id (kiosk vs bundled art) visible to
        // UI tests; without it this card id overrides every child id.
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("upgrade-story.trade-in.hero")
    }

    private func conditionCard(_ score: TradeInScore) -> some View {
        StoryCard {
            Text("Trade-in condition")
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.warmGrey)
            HStack(alignment: .center, spacing: 16) {
                Text(score.band.rawValue)
                    .font(StoryFont.figure)
                    .foregroundStyle(StoryPalette.accent)
                StoryScoreRing(value: score.score)
            }
            // Middle band (fair): fixed caption from the kiosk.
            // Other bands: use the band's own description.
            if score.band == .fair {
                Text("Typical for its age and mileage.")
                    .font(StoryFont.caption)
                    .foregroundStyle(StoryPalette.warmGrey)
            } else {
                Text(score.band.blurb)
                    .font(StoryFont.caption)
                    .foregroundStyle(StoryPalette.warmGrey)
            }
        }
        .accessibilityIdentifier("upgrade-story.trade-in.condition")
    }

    private func factorsCard(_ score: TradeInScore) -> some View {
        let rows = Self.factorRows(score)
        return StoryCard {
            Text("What went into it")
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.warmGrey)
            ForEach(rows.indices, id: \.self) { idx in
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .top, spacing: 12) {
                        Text(rows[idx].label)
                            .font(StoryFont.caption)
                            .foregroundStyle(StoryPalette.warmGrey)
                            .frame(minWidth: 90, alignment: .leading)
                        (Text(rows[idx].figure).foregroundStyle(StoryPalette.accent)
                         + Text(rows[idx].rest).foregroundStyle(StoryPalette.ink))
                            .font(StoryFont.caption)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if idx < rows.count - 1 {
                        Divider()
                            .background(StoryPalette.warmGrey.opacity(0.3))
                    }
                }
            }
        }
        .accessibilityIdentifier("upgrade-story.trade-in.factors")
    }

    @ViewBuilder
    private func rangeCard(_ score: TradeInScore) -> some View {
        if let credit = state.offer.tradeInCredit,
           let base = UpgradeStoryCatalog.dollars(credit) {
            let r = score.indicativeRange(baseCredit: base)
            StoryCard(background: StoryPalette.accent, foreground: .black) {
                Text("Indicative trade-in range")
                    .font(StoryFont.eyebrow)
                Text(
                    "\(UpgradeStoryCatalog.formatDollars(r.low)) – "
                    + "\(UpgradeStoryCatalog.formatDollars(r.high))"
                )
                .font(StoryFont.figure)
                Text(
                    "Condition score applied to a "
                    + "\(UpgradeStoryCatalog.formatDollars(base)) base for this model."
                )
                .font(StoryFont.caption)
            }
            .accessibilityIdentifier("upgrade-story.trade-in.range")
        }
    }
}
