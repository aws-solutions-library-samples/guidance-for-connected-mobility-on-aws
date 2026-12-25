import SwiftUI

/// Block 11 of the upgrade story — order placed
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Confirms the device-local reservation: a large accent checkmark, the headline,
/// the order number, the car image, a caption and a demo footnote.
/// Nothing is transmitted; the footnote says so.
struct UpgradeStoryPlacedScreen: View {

    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    var body: some View {
        ScrollView {
            VStack(spacing: 24) {
                checkmarkCircle
                    .accessibilityIdentifier("upgrade-story.order-placed.checkmark")
                Text("Your reservation is placed")
                    .font(StoryFont.hero)
                    .multilineTextAlignment(.center)
                    .foregroundStyle(StoryPalette.inkOnCream)
                if let number = state.orderNumber {
                    Text(Self.orderLabel(number))
                        .font(StoryFont.section)
                        .foregroundStyle(StoryPalette.accent)
                        .accessibilityIdentifier("upgrade-story.order-placed.order-number")
                }
                StoryCarImage(colour: state.colour.id, angle: .angled)
                    .frame(maxHeight: 200)
                Text(Self.body(for: state.trim.availability))
                    .font(StoryFont.body)
                    .multilineTextAlignment(.center)
                    .foregroundStyle(StoryPalette.inkOnCream)
                StoryFootnote(text: "Demo reservation, kept on this phone. Nothing is sent to a dealer.")
                    .multilineTextAlignment(.center)
                Spacer(minLength: 0)
                StoryPrimaryButton(title: "Track your order", action: onContinue)
            }
            .padding(16)
        }
        .accessibilityIdentifier("upgrade-story.order-placed")
    }

    // MARK: - Checkmark circle

    private var checkmarkCircle: some View {
        ZStack {
            Circle()
                .fill(StoryPalette.accent)
                .frame(width: 80, height: 80)
                .shadow(color: StoryPalette.accent.opacity(0.45), radius: 18)
            Image(systemName: "checkmark")
                .font(.system(size: 36, weight: .bold))
                .foregroundStyle(.white)
        }
    }

    // MARK: - Static helpers (testable)

    /// Order label shown below the headline: "Order #ORD-…" (kiosk's "#" format).
    static func orderLabel(_ number: String) -> String { "Order #\(number)" }

    /// Body text telling the owner what they can follow, based on where the car is now.
    /// True of this app: nothing is sent to a dealer until payment is arranged at pickup.
    static func body(for availability: UpgradeStoryCatalog.Availability) -> String {
        switch availability {
        case .inStock:       return "You can track your car as your dealer prepares it."
        case .finalAssembly: return "You can track your car as it moves through final assembly and delivery."
        }
    }

    /// Caption describing what the owner can follow, based on where the car is now.
    static func caption(for availability: UpgradeStoryCatalog.Availability) -> String {
        switch availability {
        case .inStock:       return "You can follow it as your dealer gets it ready."
        case .finalAssembly: return "You can follow it from final assembly to your dealer."
        }
    }
}
