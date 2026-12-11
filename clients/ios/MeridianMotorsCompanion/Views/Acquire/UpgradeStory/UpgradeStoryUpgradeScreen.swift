import SwiftUI

/// Block 3 of the upgrade story — upgrade (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Shows the full model name, car image, price lines from tenant config, and a 2-column
/// mosaic of reason tiles built from real session data (trips, service history, ownership)
/// plus two example-signal tiles (website and app activity). A footnote names the example
/// tiles so the demo is honest about what is real versus illustrative.
struct UpgradeStoryUpgradeScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    @Environment(AppSession.self) private var session

    // MARK: - Data structures

    struct ReasonTile: Equatable {
        let label: String
        let value: String
        let caption: String
        var isExample: Bool = false
    }

    // MARK: - Logic helpers

    /// Human-readable duration for the ownership tile.
    ///
    /// - 0 whole years → "Under 1 year"
    /// - 1 whole year  → "1 year"
    /// - N whole years → "N years"
    static func ownershipLabel(_ years: Int) -> String {
        if years < 1 { return "Under 1 year" }
        if years == 1 { return "1 year" }
        return "\(years) years"
    }

    /// Caption for the "History" tile, based on the owner's current vehicle model.
    ///
    /// Returns "You already drive a Trailwind" when `model` contains "Trailwind"
    /// (case-insensitive). Returns "You already drive a Meridian" for any other model
    /// string, including nil.
    ///
    /// M1 mutant target: changing this to always return "You already drive a Meridian"
    /// causes `testHistoryCaptionTrailwind` to fail.
    static func historyCaption(model: String?) -> String {
        guard let model, model.lowercased().contains("trailwind") else {
            return "You already drive a Meridian"
        }
        return "You already drive a Trailwind"
    }

    /// Builds the reason tiles for "Why we think this offer is great for you" from
    /// real vehicle data and two fixed example-signal tiles. The function is static so
    /// tests can call it without a view instance.
    ///
    /// - Parameters:
    ///   - vehicle: The owner's current vehicle, or nil when not yet loaded.
    ///   - completedService: Completed service records (may be empty when not loaded).
    ///   - ownedMake: The make of the owned vehicle, used for the brand tile.
    ///   - now: Reference date; defaults to `Date()`. Pass a fixed value in tests.
    static func reasonTiles(
        vehicle: VehicleInfo?,
        completedService: [ServiceRecord],
        ownedMake: String?,
        now: Date = Date()
    ) -> [ReasonTile] {
        var tiles: [ReasonTile] = []

        // 1. Website activity — always shown; example signal.
        tiles.append(ReasonTile(
            label: "Website activity",
            value: "3",
            caption: "Viewed the Trailwind three times on the Meridian website",
            isExample: true
        ))

        // 2. Ownership — from purchaseDate (ISO or yyyy-MM-dd), else model year.
        //    Omit when neither source is available.
        var ownershipYears: Int? = nil
        if let raw = vehicle?.purchaseDate, !raw.isEmpty {
            var pd: Date? = nil
            let isoFull = ISO8601DateFormatter()
            isoFull.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            pd = isoFull.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
            if pd == nil {
                let df = DateFormatter()
                df.locale = Locale(identifier: "en_US_POSIX")
                df.dateFormat = "yyyy-MM-dd"
                pd = df.date(from: String(raw.prefix(10)))
            }
            if let pd {
                ownershipYears = Calendar.current.dateComponents([.year], from: pd, to: now).year
            }
        }
        if ownershipYears == nil, let modelYear = vehicle?.year {
            let currentYear = Calendar.current.component(.year, from: now)
            ownershipYears = max(0, currentYear - modelYear)
        }
        if let years = ownershipYears, let v = vehicle {
            tiles.append(ReasonTile(
                label: "Ownership Milestone",
                value: "\(years) yr",
                caption: "\(Self.ownershipLabel(years)) with your \(v.displayTitle)",
                isExample: false
            ))
        }

        // 3. Vehicle data — omit when no trips on record.
        //    Average: odometer value (miles) ÷ trips, one decimal.
        if let trips = vehicle?.totalTrips, trips > 0,
           let odo = vehicle?.odometer ?? vehicle?.mileage {
            let avg = Double(odo) / Double(trips)
            let avgStr = String(format: "%.1f", avg)
            tiles.append(ReasonTile(
                label: "Vehicle data",
                value: "\(trips)",
                caption: "\(trips) trips logged, \(avgStr) mi on average",
                isExample: false
            ))
        }

        // 4. Service history — count records whose category is not "scheduled"
        //    (case-insensitive). Nil category counts as an unscheduled visit.
        //    Omit the tile when no service history has been loaded.
        if !completedService.isEmpty {
            let unscheduled = completedService.filter { r in
                r.category?.lowercased() != "scheduled"
            }.count
            tiles.append(ReasonTile(
                label: "Service history",
                value: "\(unscheduled)",
                caption: "unscheduled visits on record",
                isExample: false
            ))
        }

        // 5. History — when the owned make contains "Meridian".
        //    Caption depends on the vehicle's model: Trailwind owners see
        //    "You already drive a Trailwind"; all other Meridian owners see
        //    "You already drive a Meridian".
        //    M2 mutant target: reverting this label to "Brand" causes
        //    testKioskLabelsAndOrder to fail.
        if let make = ownedMake, make.contains("Meridian") {
            tiles.append(ReasonTile(
                label: "History",
                value: "1",
                caption: Self.historyCaption(model: vehicle?.model),
                isExample: false
            ))
        }

        // 6. App activity — always shown; example signal.
        tiles.append(ReasonTile(
            label: "App activity",
            value: "✓",
            caption: "Matches the preferences in your profile",
            isExample: true
        ))

        return tiles
    }

    /// True when any tile in the list is an example signal, meaning the
    /// "Website and app activity are example signals" footnote should appear.
    static func showsExampleFootnote(_ tiles: [ReasonTile]) -> Bool {
        tiles.contains { $0.isExample }
    }

    /// The example-signal footnote text. Extracted as a static constant so
    /// tests can verify the production wording without SwiftUI instantiation.
    ///
    /// M4 mutant target: changing "vehicle data" back to "trips" causes
    /// `testKioskFootnoteText` to fail.
    static let exampleFootnoteText = "Website and app activity are example signals in this demo. Ownership, vehicle data and service come from your car's data."

    /// The "Your price" display string to show on the offer card.
    ///
    /// Precedence: `offer.priceAfterLoyalty` (tenant-supplied verbatim) wins;
    /// then the computed `state.yourPrice` formatted as dollars; then nil when
    /// neither is available.
    static func yourPriceString(
        offer: AcquireConfig.UpgradeOffer,
        state: UpgradeStoryState
    ) -> String? {
        if let pal = offer.priceAfterLoyalty { return pal }
        if let yp = state.yourPrice { return UpgradeStoryCatalog.formatDollars(yp) }
        return nil
    }

    // MARK: - Tile palette (brief order: accent, yellow, pink, cream, warmGrey, purple)

    private static let tilePalette: [(background: Color, foreground: Color)] = [
        (StoryPalette.accent, Color.black),
        (StoryPalette.yellow, Color.black),
        (StoryPalette.pink, Color.black),
        (StoryPalette.cream, Color.black),
        (StoryPalette.warmGrey, StoryPalette.cream),
        (StoryPalette.purple, StoryPalette.cream),
    ]

    // MARK: - View

    var body: some View {
        let tiles = Self.reasonTiles(
            vehicle: session.currentVehicle,
            completedService: session.completedService,
            ownedMake: session.currentVehicle?.make
        )
        ZStack(alignment: .bottom) {
            ScrollView {
                VStack(spacing: 16) {
                    upgradeCard
                    reasonCard(tiles: tiles)
                    Color.clear.frame(height: 100)
                }
                .padding(.horizontal, 16)
                .padding(.top, 16)
            }

            // Pinned "Continue" button with a white fade above it.
            VStack(spacing: 0) {
                LinearGradient(
                    colors: [Color.white.opacity(0), Color.white],
                    startPoint: .top, endPoint: .bottom
                )
                .frame(height: 32)
                .allowsHitTesting(false)
                StoryPrimaryButton(title: "Continue to trade-in", action: onContinue)
                    .padding(.horizontal, 16)
                    .padding(.bottom, 20)
                    .background(Color.white)
            }
        }
        .background(StoryPalette.page)
    }

    // MARK: - Combined hero + offer card (matches kiosk block 3 layout)

    /// One dark card: "Your upgrade" eyebrow → model on two lines (from offer) →
    /// white angled car → rationale blurb → "Your offer" price rows.
    ///
    /// Uses `UpgradeOfferBanner.titleLines(offer.modelName)` so the year and model
    /// name split onto separate lines just as the kiosk renders them.
    private var upgradeCard: some View {
        let lines = UpgradeOfferBanner.titleLines(state.offer.modelName)
        return StoryCard {
            // ---- hero section ----
            Text("Your upgrade")
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.warmGrey)
                .accessibilityIdentifier("upgrade-story.upgrade.eyebrow")
            VStack(alignment: .leading, spacing: 2) {
                ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                    Text(line)
                        .font(StoryFont.hero)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(state.offer.modelName)
            .accessibilityIdentifier("upgrade-story.upgrade.model-name")
            StoryCarImage(colour: .white, angle: .angled)
                .frame(maxHeight: 220)
                .accessibilityIdentifier("upgrade-story.upgrade.car-image")
            if let rationale = state.offer.rationale, !rationale.isEmpty {
                Text(rationale)
                    .font(StoryFont.body)
                    .foregroundStyle(StoryPalette.warmGrey)
                    .fixedSize(horizontal: false, vertical: true)
            }
            // ---- offer section ----
            Text("Your offer")
                .font(StoryFont.section)
                .padding(.top, 4)
                .accessibilityIdentifier("upgrade-story.upgrade.offer-header")
            if let price = state.offer.price {
                StoryLineItem(label: "MSRP", value: price)
            }
            if let discount = state.offer.loyaltyDiscount {
                StoryLineItem(label: "Loyalty credit", value: "\u{2212}\(discount)")
            }
            if let priceStr = Self.yourPriceString(offer: state.offer, state: state) {
                StoryLineItem(label: "Your price", value: priceStr, emphasised: true)
            }
            if let basis = state.offer.loyaltyBasis {
                StoryFootnote(text: basis, onDark: true)
            }
        }
    }

    // MARK: - Card 3: Reason tiles mosaic

    private func reasonCard(tiles: [ReasonTile]) -> some View {
        StoryCard {
            Text("Why we think this offer is great for you")
                .font(StoryFont.section)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("upgrade-story.upgrade.reasons-header")
            let columns = [GridItem(.flexible(), spacing: 8),
                           GridItem(.flexible(), spacing: 8)]
            LazyVGrid(columns: columns, spacing: 8) {
                ForEach(Array(tiles.enumerated()), id: \.offset) { index, tile in
                    let palette = Self.tilePalette[index % Self.tilePalette.count]
                    StoryTile(
                        label: tile.label,
                        value: tile.value,
                        caption: tile.caption,
                        background: palette.background,
                        foreground: palette.foreground
                    )
                    .accessibilityIdentifier("upgrade-story.upgrade.tile.\(tile.label.lowercased().replacingOccurrences(of: " ", with: "-"))")
                }
            }
            if Self.showsExampleFootnote(tiles) {
                StoryFootnote(
                    text: Self.exampleFootnoteText,
                    onDark: true
                )
                .padding(.top, 4)
                .accessibilityIdentifier("upgrade-story.upgrade.example-footnote")
            }
        }
    }
}
