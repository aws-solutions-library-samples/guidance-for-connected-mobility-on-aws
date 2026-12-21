import SwiftUI

/// Block 7 of the upgrade story — configure (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// One scrolling page: colour swatches (car image swaps with crossfade), interior style
/// (delivery-date effect in tile top right), dealer-fitted accessories, and a pinned dark
/// summary bar showing the live delivery window and price.
///
/// When a choice would move the delivery date, an alert confirms before applying it
/// (kiosk behaviour: "This will add N weeks to your delivery", Cancel / Accept).
struct UpgradeStoryConfigureScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    // MARK: - Swatch fill colours (private; matched to the kiosk's four colours)

    private static let swatchFill: [StoryCarColour: Color] = [
        .white:  Color(storyHex: 0xF4F4F2),
        .silver: Color(storyHex: 0xC9CBCD),
        .black:  Color(storyHex: 0x1A1A1A),
        .gray:   Color(storyHex: 0x6E7073),
    ]

    // MARK: - Dialog state (pending choice while the alert is on screen)

    @State private var pendingInterior: UpgradeStoryCatalog.Interior? = nil
    @State private var pendingAccessory: UpgradeStoryCatalog.Accessory? = nil
    @State private var delayAlertMessage: String = ""
    @State private var showDelayAlert = false

    // MARK: - Section titles (static constants; testable US spelling without SwiftUI)

    static let colourSectionTitle   = "Choose your color"
    static let interiorSectionTitle = "Choose your interior style"
    static let accessorySectionTitle = "Add accessories"

    // MARK: - String helpers (static so tests can call them without SwiftUI)

    /// Colour option price in kiosk style: "$0" for free, "$500" for paid options.
    /// No "+" prefix (colours aren't add-ons; matches the kiosk's "$0" / "$500").
    static func colourPriceLabel(_ price: Int) -> String {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 0
        let body = f.string(from: NSNumber(value: price)) ?? "\(price)"
        return "$\(body)"
    }

    /// Accessory price in kiosk style: "Included" for zero; "+$1,799" with comma grouping otherwise.
    static func priceLabel(_ price: Int) -> String {
        guard price != 0 else { return "Included" }
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 0
        let body = f.string(from: NSNumber(value: price)) ?? "\(price)"
        return "+$\(body)"
    }

    /// Delivery-date effect derived from the interior's `addedWeeks`; never hard-coded.
    /// - `0...0` → "Keeps your date"
    /// - `2...2` → "Adds 2 weeks"
    /// - `6...10` → "Adds 6–10 weeks"
    static func dateEffect(_ interior: UpgradeStoryCatalog.Interior) -> String {
        let lo = interior.addedWeeks.lowerBound
        let hi = interior.addedWeeks.upperBound
        guard lo > 0 || hi > 0 else { return "Keeps your date" }
        if lo == hi { return "Adds \(lo) week\(lo == 1 ? "" : "s")" }
        return "Adds \(lo)–\(hi) weeks"
    }

    /// "4–6 weeks"; "3 weeks" when lo == hi.
    static func deliveryLabel(_ weeks: ClosedRange<Int>) -> String {
        if weeks.lowerBound == weeks.upperBound {
            return "\(weeks.lowerBound) weeks"
        }
        return "\(weeks.lowerBound)–\(weeks.upperBound) weeks"
    }

    // MARK: - Delay-dialog helpers (static so tests can call without SwiftUI)

    /// Returns "This will add N weeks to your delivery" when `after` is later than
    /// `before`; nil when the date doesn't move.  `N` is a range when the lower and
    /// upper bounds shift by different amounts (e.g. Sport interior: lo moves 6, hi 10).
    /// Never hard-codes a specific week count.
    static func delayMessage(before: ClosedRange<Int>, after: ClosedRange<Int>) -> String? {
        let loDiff = after.lowerBound - before.lowerBound
        let hiDiff = after.upperBound - before.upperBound
        guard loDiff > 0 || hiDiff > 0 else { return nil }
        if loDiff == hiDiff {
            return "This will add \(loDiff) week\(loDiff == 1 ? "" : "s") to your delivery"
        }
        return "This will add \(loDiff)–\(hiDiff) weeks to your delivery"
    }

    /// Delivery window that would result from choosing `proposed` interior, without
    /// modifying `state`.  Cancel behaviour: calling this leaves `state.interior` unchanged.
    static func deliveryWeeksAfterInterior(
        _ proposed: UpgradeStoryCatalog.Interior,
        state: UpgradeStoryState
    ) -> ClosedRange<Int> {
        UpgradeStoryCatalog.deliveryWeeks(
            trim: state.trim,
            interior: proposed,
            method: state.deliveryMethod,
            hasAccessories: !state.accessoryIds.isEmpty
        )
    }

    /// Delivery window that would result from adding `acc`, without modifying `state`.
    /// Because `accessoryAddedWeeks` applies at most once, this equals the current window
    /// whenever `state` already has at least one accessory — so a second (or third)
    /// accessory produces no change → `delayMessage` returns nil → no dialog shown.
    static func deliveryWeeksAfterAddingAccessory(
        _ acc: UpgradeStoryCatalog.Accessory,
        state: UpgradeStoryState
    ) -> ClosedRange<Int> {
        UpgradeStoryCatalog.deliveryWeeks(
            trim: state.trim,
            interior: state.interior,
            method: state.deliveryMethod,
            hasAccessories: true
        )
    }

    // MARK: - Accessory toggle helper (static so tests can call it directly)

    static func toggleAccessory(_ acc: UpgradeStoryCatalog.Accessory, in state: UpgradeStoryState) {
        if state.accessoryIds.contains(acc.id) {
            state.accessoryIds.remove(acc.id)
        } else {
            state.accessoryIds.insert(acc.id)
        }
    }

    /// Drops any selected accessory IDs that are not offered for the current trim.
    /// Called on appear so a trim change never leaves a stale selection.
    static func dropUnavailableAccessories(for trim: UpgradeStoryCatalog.Trim, in state: UpgradeStoryState) {
        let offered = Set(UpgradeStoryCatalog.accessories(for: trim).map(\.id))
        state.accessoryIds = state.accessoryIds.filter { offered.contains($0) }
    }

    // MARK: - Model title helper (static so tests can verify two-line format)

    /// The model title split as the kiosk shows it: "2027 Meridian" on line 1,
    /// the trim's display name (e.g. "Trailwind Sport") on line 2.
    static func modelTitleLines(trim: UpgradeStoryCatalog.Trim) -> (line1: String, line2: String) {
        ("\(UpgradeStoryCatalog.modelYear) Meridian", trim.name)
    }

    // MARK: - Accessories note

    /// True to the delivery rule: fitted by the dealer, adds `accessoryAddedWeeks` once.
    static var accessoriesNote: String {
        let w = UpgradeStoryCatalog.accessoryAddedWeeks
        let weeks = w.lowerBound == w.upperBound ? "\(w.lowerBound)" : "\(w.lowerBound)–\(w.upperBound)"
        return "Fitted by your dealer before delivery, which adds \(weeks) weeks to your date."
    }

    // MARK: - Proposal helpers (instance; intercept changes that move the delivery date)

    private func proposeInterior(_ interior: UpgradeStoryCatalog.Interior) {
        let before = state.deliveryWeeks
        let after = Self.deliveryWeeksAfterInterior(interior, state: state)
        if let msg = Self.delayMessage(before: before, after: after) {
            pendingInterior = interior
            delayAlertMessage = msg
            showDelayAlert = true
        } else {
            state.interior = interior
        }
    }

    private func proposeAccessory(_ acc: UpgradeStoryCatalog.Accessory) {
        let before = state.deliveryWeeks
        let after = Self.deliveryWeeksAfterAddingAccessory(acc, state: state)
        if let msg = Self.delayMessage(before: before, after: after) {
            pendingAccessory = acc
            delayAlertMessage = msg
            showDelayAlert = true
        } else {
            state.accessoryIds.insert(acc.id)
        }
    }

    // MARK: - Body

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                carCard
                colourSection
                interiorSection
                accessorySection
                StoryFootnote(text: UpgradeStoryCatalog.demoInventoryFootnote)
                    .padding(.horizontal, 4)
            }
            .padding(16)
            .padding(.bottom, 148)
        }
        .onAppear { Self.dropUnavailableAccessories(for: state.trim, in: state) }
        .overlay(alignment: .bottom) { summaryBar }
        .background(StoryPalette.page.ignoresSafeArea())
        .alert(delayAlertMessage, isPresented: $showDelayAlert) {
            Button("Cancel", role: .cancel) {
                pendingInterior = nil
                pendingAccessory = nil
            }
            Button("Accept") {
                if let interior = pendingInterior {
                    state.interior = interior
                    pendingInterior = nil
                }
                if let acc = pendingAccessory {
                    state.accessoryIds.insert(acc.id)
                    pendingAccessory = nil
                }
            }
        }
    }

    // MARK: - Car card (cream; image crossfades on colour change; model title on two lines)

    private var carCard: some View {
        StoryCard(background: StoryPalette.cream, foreground: StoryPalette.inkOnCream) {
            let lines = Self.modelTitleLines(trim: state.trim)
            VStack(alignment: .leading, spacing: 2) {
                Text(lines.line1)
                    .font(StoryFont.caption.weight(.semibold))
                Text(lines.line2)
                    .font(StoryFont.section)
            }
            StoryCarImage(colour: state.colour.id, angle: .side)
                .id(state.colour.id)
                .transition(.opacity)
                .animation(.easeInOut(duration: 0.35), value: state.colour.id)
                .frame(maxHeight: 180)
        }
    }

    // MARK: - Colour section

    private var colourSection: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(Self.colourSectionTitle)
                .font(StoryFont.section)
            HStack(spacing: 8) {
                ForEach(UpgradeStoryCatalog.colours) { colour in
                    colourSwatch(colour)
                }
            }
        }
    }

    private func colourSwatch(_ colour: UpgradeStoryCatalog.Colour) -> some View {
        let selected = state.colour == colour
        let fill = Self.swatchFill[colour.id] ?? StoryPalette.warmGrey
        return Button {
            withAnimation(.easeInOut(duration: 0.25)) { state.colour = colour }
        } label: {
            VStack(spacing: 6) {
                ZStack {
                    Circle()
                        .stroke(StoryPalette.accent, lineWidth: 3)
                        .frame(width: 52, height: 52)
                        .opacity(selected ? 1 : 0)
                    Circle()
                        .fill(fill)
                        .frame(width: 44, height: 44)
                }
                .frame(width: 56, height: 56)
                Text(colour.name)
                    .font(StoryFont.caption)
                    .multilineTextAlignment(.center)
                    .lineLimit(2)
                Text(Self.colourPriceLabel(colour.price))
                    .font(StoryFont.caption.weight(.semibold))
            }
            .foregroundStyle(StoryPalette.inkOnCream)
        }
        .buttonStyle(.plain)
        .frame(maxWidth: .infinity)
        .accessibilityIdentifier("upgrade-story.configure.colour.\(colour.id.rawValue)")
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    // MARK: - Interior section

    private var interiorSection: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(Self.interiorSectionTitle)
                .font(StoryFont.section)
            HStack(alignment: .top, spacing: 12) {
                ForEach(UpgradeStoryCatalog.interiors) { interior in
                    interiorTile(interior)
                        .frame(maxWidth: .infinity)
                }
            }
        }
    }

    /// Interior tile in the kiosk layout: name, description, and in the tile's top right
    /// both the delivery effect (from `addedWeeks`) and the price.  Triggers the delay
    /// dialog when the choice would move the delivery date.
    private func interiorTile(_ interior: UpgradeStoryCatalog.Interior) -> some View {
        let selected = state.interior == interior
        return Button { proposeInterior(interior) } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .top) {
                    Text(interior.name).font(StoryFont.section)
                    Spacer(minLength: 4)
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(Self.dateEffect(interior))
                            .font(StoryFont.caption.weight(.semibold))
                            .multilineTextAlignment(.trailing)
                        Text(Self.priceLabel(interior.price))
                            .font(StoryFont.caption.weight(.semibold))
                    }
                }
                Text(interior.detail)
                    .font(StoryFont.caption)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .foregroundStyle(selected ? Color.black : StoryPalette.inkOnCream)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(14)
            .background(selected ? StoryPalette.accent : StoryPalette.cream,
                        in: RoundedRectangle(cornerRadius: 6, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("upgrade-story.configure.interior.\(interior.id)")
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    // MARK: - Accessories section

    private var accessorySection: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(Self.accessorySectionTitle)
                .font(StoryFont.section)
            VStack(spacing: 8) {
                ForEach(UpgradeStoryCatalog.accessories(for: state.trim)) { acc in
                    accessoryRow(acc)
                }
            }
            Text(Self.accessoriesNote)
                .font(StoryFont.caption)
                .foregroundStyle(StoryPalette.label)
        }
    }

    private func accessoryRow(_ acc: UpgradeStoryCatalog.Accessory) -> some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(acc.name)
                    .font(StoryFont.body.weight(.semibold))
                    .foregroundStyle(StoryPalette.inkOnCream)
                Text(acc.detail)
                    .font(StoryFont.caption)
                    .foregroundStyle(StoryPalette.label)
                Text(Self.priceLabel(acc.price))
                    .font(StoryFont.caption.weight(.semibold))
                    .foregroundStyle(StoryPalette.accent)
            }
            Spacer(minLength: 8)
            Toggle("", isOn: Binding(
                get: { state.accessoryIds.contains(acc.id) },
                set: { isOn in
                    if isOn {
                        proposeAccessory(acc)
                    } else {
                        state.accessoryIds.remove(acc.id)
                    }
                }
            ))
            .labelsHidden()
            .tint(StoryPalette.accent)
        }
        .padding(12)
        .background(StoryPalette.cream, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityIdentifier("upgrade-story.configure.accessory.\(acc.id)")
    }

    // MARK: - Summary bar (dark, pinned above button)

    private var summaryBar: some View {
        VStack(spacing: 12) {
            HStack {
                Text("Estimated delivery: \(Self.deliveryLabel(state.deliveryWeeks))")
                    .font(StoryFont.caption.weight(.semibold))
                    .foregroundStyle(StoryPalette.ink)
                Spacer(minLength: 8)
                if let price = state.yourPrice {
                    Text("Your price \(UpgradeStoryCatalog.formatDollars(price))")
                        .font(StoryFont.caption.weight(.semibold))
                        .foregroundStyle(StoryPalette.accent)
                }
            }
            .padding(.horizontal, 16)
            .accessibilityIdentifier("upgrade-story.configure.summary-bar")
            StoryPrimaryButton(title: "Choose delivery", action: onContinue)
                .padding(.horizontal, 16)
        }
        .padding(.top, 14)
        .padding(.bottom, 24)
        .background(StoryPalette.card)
    }
}
