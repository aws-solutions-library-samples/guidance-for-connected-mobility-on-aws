import SwiftUI

/// Block 6 of the upgrade story — vehicle match (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Cream hero card: trim name on two lines ("2027 Meridian" / trim.name), match ring
/// top-right, the car in the state colour, an EV features table (Drive, Range, Charging,
/// Roof rails), and the availability line. The priorities breakdown follows below,
/// explaining the score rule ("a fixed rule, no AI").
struct UpgradeStoryMatchScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    var body: some View {
        let trim = state.trim
        let matchScore = UpgradeStoryCatalog.matchScore(trim)
        let rows = Self.rows(for: trim)
        let features = Self.featureRows(trim)
        return ZStack(alignment: .bottom) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    // Hero card: cream, two-line title, match ring, car, features, availability
                    StoryCard(background: StoryPalette.cream, foreground: StoryPalette.inkOnCream) {
                        HStack(alignment: .top) {
                            VStack(alignment: .leading, spacing: 2) {
                                // Two-line title: "2027 Meridian" then "Trailwind Sport"
                                Text(Self.makeLine())
                                    .font(StoryFont.eyebrow)
                                    .foregroundStyle(StoryPalette.warmGrey)
                                Text(trim.name)
                                    .font(StoryFont.title)
                                    .foregroundStyle(StoryPalette.inkOnCream)
                            }
                            Spacer(minLength: 8)
                            VStack(alignment: .center, spacing: 2) {
                                Text("Match")
                                    .font(StoryFont.eyebrow)
                                    .foregroundStyle(StoryPalette.warmGrey)
                                StoryScoreRing(
                                    value: matchScore,
                                    suffix: "%",
                                    size: 56,
                                    textColor: StoryPalette.inkOnCream
                                )
                            }
                        }

                        StoryCarImage(colour: state.colour.id, angle: .side)
                            .frame(height: 180)
                            .accessibilityIdentifier("upgrade-story.vehicle-match.car-image")

                        // EV features table (Drive, Range, Charging, Roof rails)
                        Text("Features")
                            .font(StoryFont.eyebrow)
                            .foregroundStyle(StoryPalette.warmGrey)

                        ForEach(features.indices, id: \.self) { idx in
                            let row = features[idx]
                            HStack {
                                Text(row.label)
                                    .font(StoryFont.body)
                                    .foregroundStyle(StoryPalette.warmGrey)
                                Spacer(minLength: 8)
                                Text(row.value)
                                    .font(StoryFont.body.weight(.semibold))
                                    .foregroundStyle(StoryPalette.inkOnCream)
                            }
                            .accessibilityElement(children: .combine)
                            .accessibilityLabel("\(row.label): \(row.value)")
                            if idx < features.count - 1 {
                                Divider().background(StoryPalette.warmGrey.opacity(0.3))
                            }
                        }

                        Text(trim.availability.label)
                            .font(StoryFont.caption)
                            .foregroundStyle(StoryPalette.warmGrey)
                    }
                    .accessibilityIdentifier("upgrade-story.vehicle-match.hero")

                    // Priorities card on cream
                    StoryCard(background: StoryPalette.cream, foreground: StoryPalette.inkOnCream) {
                        Text("Your priorities")
                            .font(StoryFont.eyebrow)
                            .foregroundStyle(StoryPalette.warmGrey)

                        Text(Self.summary(for: trim))
                            .font(StoryFont.section)
                            .foregroundStyle(StoryPalette.inkOnCream)

                        ForEach(rows.indices, id: \.self) { idx in
                            priorityRow(rows[idx])
                            if idx < rows.count - 1 {
                                Divider().background(StoryPalette.warmGrey.opacity(0.3))
                            }
                        }

                        Text("How the score works: must-haves count double. A fixed rule on this phone, no model scoring.")
                            .font(StoryFont.caption)
                            .foregroundStyle(StoryPalette.warmGrey)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .accessibilityIdentifier("upgrade-story.vehicle-match.priorities")

                    StoryFootnote(text: "Demo inventory and example priorities for this demo.")
                        .padding(.bottom, 80)
                }
                .padding(16)
            }

            // "Select Vehicle" — kiosk casing (capital V)
            StoryPrimaryButton(title: "Select Vehicle", action: onContinue)
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
                .background(StoryPalette.page.ignoresSafeArea(edges: .bottom))
        }
    }

    // MARK: - Row view

    private func priorityRow(_ row: MatchRow) -> some View {
        HStack(spacing: 10) {
            Image(systemName: row.has ? "checkmark.circle.fill" : "xmark.circle")
                .foregroundStyle(row.has ? StoryPalette.accent : StoryPalette.warmGrey)
                .accessibilityHidden(true)
            Text(row.name)
                .font(StoryFont.body)
                .foregroundStyle(StoryPalette.inkOnCream)
            Spacer(minLength: 4)
            if row.mustHave {
                Text("Must-have")
                    .font(StoryFont.eyebrow)
                    .foregroundStyle(StoryPalette.accent)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .overlay(Capsule().stroke(StoryPalette.accent, lineWidth: 1))
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(row.name), \(row.has ? "included" : "not included")\(row.mustHave ? ", must-have" : "")")
    }

    // MARK: - Testable: strings, rows, and feature table

    /// "2027 Meridian" — year + brand (first word of `modelName`).
    static func makeLine() -> String {
        let make = UpgradeStoryCatalog.modelName.components(separatedBy: " ").first ?? ""
        return "\(UpgradeStoryCatalog.modelYear) \(make)"
    }

    /// One-line subtitle for the match card: "YYYY Meridian TrimName".
    static func cardSubtitle(for trim: UpgradeStoryCatalog.Trim) -> String {
        "\(UpgradeStoryCatalog.fullModelName) \(trim.name)"
    }

    /// "Has N of your M priorities" summary line above the row list.
    static func summary(for trim: UpgradeStoryCatalog.Trim) -> String {
        let bd = UpgradeStoryCatalog.breakdown(trim)
        return "Has \(bd.has.count) of your \(UpgradeStoryCatalog.priorities.count) priorities"
    }

    /// EV feature rows for the trim card: Drive, Range, Charging, Roof rails.
    /// All four rows always present; values are derived from the trim's features.
    static func featureRows(_ trim: UpgradeStoryCatalog.Trim) -> [(label: String, value: String)] {
        [
            ("Drive",      trim.features.contains(.allWheelDrive) ? "All-wheel drive" : "Rear-wheel drive"),
            ("Range",      "\(trim.rangeMiles) mi"),
            ("Charging",   trim.features.contains(.fastCharging)  ? "250 kW fast charging" : "Standard charging"),
            ("Roof rails", trim.features.contains(.roofRack)      ? "Yes" : "No"),
        ]
    }

    // MARK: - MatchRow

    struct MatchRow: Identifiable {
        let id: String
        let name: String
        let has: Bool
        let mustHave: Bool
    }

    /// One `MatchRow` per priority, in priority order.
    /// The first `UpgradeStoryCatalog.mustHaveCount` rows are flagged `mustHave`.
    static func rows(for trim: UpgradeStoryCatalog.Trim) -> [MatchRow] {
        UpgradeStoryCatalog.priorities.enumerated().map { idx, feature in
            MatchRow(
                id: feature.id,
                name: feature.displayName,
                has: trim.features.contains(feature),
                mustHave: idx < UpgradeStoryCatalog.mustHaveCount
            )
        }
    }
}
