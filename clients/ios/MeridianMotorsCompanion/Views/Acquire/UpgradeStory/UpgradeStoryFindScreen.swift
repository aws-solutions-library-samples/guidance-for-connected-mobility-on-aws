import SwiftUI

/// Block 5 of the upgrade story — find vehicle (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Lists trims in two tabs: "Local Inventory" (`.inStock`) and "Last stage of production"
/// (`.finalAssembly`), both in `UpgradeStoryCatalog.ranked()` order. The initial tab is
/// whichever tab holds the top overall match. Tapping a card sets `state.trim` and
/// advances. The primary button selects the top match.
struct UpgradeStoryFindScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    enum Tab: Equatable { case local, production }

    @State private var selectedTab: Tab = {
        guard let top = UpgradeStoryCatalog.ranked().first else { return .local }
        return top.availability == .finalAssembly ? .production : .local
    }()

    var body: some View {
        let all = UpgradeStoryCatalog.ranked()
        let t = Self.tabs()
        let trims = selectedTab == .local ? t.local : t.production
        return ZStack(alignment: .bottom) {
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    // Dark kiosk card: title only, no ranked-by subtitle
                    StoryCard {
                        Text("Find your new car")
                            .font(StoryFont.title)
                    }
                    .accessibilityIdentifier("upgrade-story.find-vehicle.header")

                    // Tab bar with accent underline on the selected tab
                    HStack(spacing: 0) {
                        tabButton("Local Inventory", tab: .local)
                        tabButton("Last stage of production", tab: .production)
                    }
                    .padding(.top, 4)
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("upgrade-story.find-vehicle.tabs")

                    ForEach(trims) { trim in
                        // Card colour uses the full ranked index, not the per-tab index (M4 guard)
                        let fullIndex = all.firstIndex(where: { $0.id == trim.id }) ?? 0
                        let highlighted = Self.isHighlighted(trim: trim, ranked: all)
                        let colour = Self.cardColour(index: fullIndex)
                        Button {
                            Self.select(trim, in: state)
                            onContinue()
                        } label: {
                            trimCardLabel(trim: trim, colour: colour, highlighted: highlighted)
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("upgrade-story.find-vehicle.card.\(trim.id)")
                    }

                    StoryFootnote(text: "Demo inventory and example priorities for this demo.")
                        .padding(.bottom, 80)
                }
                .padding(16)
            }

            StoryPrimaryButton(title: "See the top match") {
                if let top = Self.listOrder().first {
                    Self.select(top, in: state)
                }
                onContinue()
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 16)
            .background(StoryPalette.page.ignoresSafeArea(edges: .bottom))
        }
    }

    // MARK: - Tab button

    private func tabButton(_ label: String, tab: Tab) -> some View {
        let selected = selectedTab == tab
        return Button {
            selectedTab = tab
        } label: {
            VStack(spacing: 4) {
                Text(label)
                    .font(selected ? StoryFont.body.weight(.semibold) : StoryFont.body)
                    .foregroundStyle(selected ? StoryPalette.inkOnCream : StoryPalette.warmGrey)
                    .multilineTextAlignment(.center)
                // Accent underline when selected; invisible spacer line when not
                Rectangle()
                    .fill(selected ? StoryPalette.accent : Color.clear)
                    .frame(height: 2)
            }
        }
        .buttonStyle(.plain)
        .frame(maxWidth: .infinity)
        .accessibilityAddTraits(selected ? .isSelected : [])
        .accessibilityIdentifier("upgrade-story.find-vehicle.tab.\(tab == .local ? "local" : "production")")
    }

    // MARK: - Card label (pure View, no tappable subviews)

    private func trimCardLabel(
        trim: UpgradeStoryCatalog.Trim,
        colour: StoryCarColour,
        highlighted: Bool
    ) -> some View {
        let matchScore = UpgradeStoryCatalog.matchScore(trim)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 2) {
                    // "2027 Meridian" on first line, trim name on second
                    Text(Self.makeLine())
                        .font(StoryFont.eyebrow)
                        .foregroundStyle(StoryPalette.warmGrey)
                    Text(trim.name)
                        .font(StoryFont.section)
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
                        size: 48,
                        textColor: StoryPalette.inkOnCream
                    )
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 16)

            StoryCarImage(colour: colour, angle: .side)
                .frame(height: 120)
                .padding(.horizontal, 8)

            HStack(alignment: .bottom) {
                Text(trim.availability.label)
                    .font(StoryFont.caption)
                    .foregroundStyle(StoryPalette.warmGrey)
                Spacer(minLength: 8)
                // Black "Details" pill (kiosk style)
                Text("Details")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 6)
                    .background(Color.black, in: Capsule())
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(StoryPalette.cream, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 20, style: .continuous)
                .stroke(highlighted ? StoryPalette.accent : Color.clear, lineWidth: 2)
        )
        .shadow(color: highlighted ? StoryPalette.accent.opacity(0.4) : Color.clear, radius: 10)
    }

    // MARK: - Testable

    /// "2027 Meridian" — year + brand (first word of `modelName`).
    static func makeLine() -> String {
        let make = UpgradeStoryCatalog.modelName.components(separatedBy: " ").first ?? ""
        return "\(UpgradeStoryCatalog.modelYear) \(make)"
    }

    /// The ordered list displayed by the find screen: `ranked()` order, high match first.
    static func listOrder() -> [UpgradeStoryCatalog.Trim] {
        UpgradeStoryCatalog.ranked()
    }

    /// Whether a trim is the highlighted (top-match) card, based on the displayed list.
    static func isHighlighted(trim: UpgradeStoryCatalog.Trim, ranked: [UpgradeStoryCatalog.Trim]) -> Bool {
        ranked.first?.id == trim.id
    }

    /// The car image colour for the card at `index` in the full ranked list (kiosk order,
    /// black first: `UpgradeStoryCatalog.findCardColour`).
    static func cardColour(index: Int) -> StoryCarColour {
        UpgradeStoryCatalog.findCardColour(index: index)
    }

    /// Card colour for a specific trim, using its index in the FULL ranked list,
    /// not the per-tab index. Keeps kiosk colour continuity across tabs (M4 guard).
    static func cardColourForTrim(_ trim: UpgradeStoryCatalog.Trim) -> StoryCarColour {
        let ranked = UpgradeStoryCatalog.ranked()
        let index = ranked.firstIndex(where: { $0.id == trim.id }) ?? 0
        return cardColour(index: index)
    }

    /// Price string shown on the trim card: base + trim's price adder.
    /// Returns nil when `base` is nil (tenant has no price in the offer).
    static func cardPrice(for trim: UpgradeStoryCatalog.Trim, base: Int?) -> String? {
        guard let base = base else { return nil }
        return UpgradeStoryCatalog.formatDollars(base + trim.priceAdder)
    }

    /// Sets `state.trim` to the chosen trim and `state.colour` to the card colour
    /// shown for that trim in the find list (kiosk order: black, white, gray, silver).
    static func select(_ trim: UpgradeStoryCatalog.Trim, in state: UpgradeStoryState) {
        state.trim = trim
        let ranked = UpgradeStoryCatalog.ranked()
        if let index = ranked.firstIndex(where: { $0.id == trim.id }) {
            let storyColour = cardColour(index: index)
            if let catalogColour = UpgradeStoryCatalog.colours.first(where: { $0.id == storyColour }) {
                state.colour = catalogColour
            }
        }
    }

    /// Split ranked list into local (`.inStock`) and production (`.finalAssembly`) tabs,
    /// both retaining `ranked()` order.
    static func tabs() -> (local: [UpgradeStoryCatalog.Trim], production: [UpgradeStoryCatalog.Trim]) {
        let all = UpgradeStoryCatalog.ranked()
        return (
            local:      all.filter { $0.availability == .inStock },
            production: all.filter { $0.availability == .finalAssembly }
        )
    }

    /// Initial tab: the tab holding the top overall match.
    static func initialTab() -> Tab {
        guard let top = UpgradeStoryCatalog.ranked().first else { return .local }
        return top.availability == .finalAssembly ? .production : .local
    }
}
