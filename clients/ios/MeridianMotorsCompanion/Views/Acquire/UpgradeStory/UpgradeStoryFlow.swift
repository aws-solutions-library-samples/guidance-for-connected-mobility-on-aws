import SwiftUI

/// The upgrade story: the marketing kiosk's "Vehicle Trade-In & Upgrade" blocks, in the
/// kiosk's order and look, opened from the Home offer sheet (spec
/// `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Home (block 1) and the offer sheet (block 2, `UpgradeOfferBanner`) come before this
/// view; it runs blocks 3–12. Each block is one screen file beside this one and takes
/// the shared `UpgradeStoryState` plus a continue callback.
///
/// Opened only for offers `UpgradeStoryCatalog.supports(_:)`; any other offer opens
/// `UpgradeFlow` as before.
struct UpgradeStoryFlow: View {

    enum Block: Int, CaseIterable, Identifiable {
        case upgrade, tradeIn, findVehicle, vehicleMatch, configure, delivery, planning, review, orderPlaced, tracking

        var id: Int { rawValue }

        /// Kiosk block name, used for accessibility ids and the walk harness.
        var name: String {
            switch self {
            case .upgrade:      return "upgrade"
            case .tradeIn:      return "trade-in"
            case .findVehicle:  return "find-vehicle"
            case .vehicleMatch: return "vehicle-match"
            case .configure:    return "configure"
            case .delivery:     return "delivery"
            case .planning:     return "planning"
            case .review:       return "review"
            case .orderPlaced:  return "order-placed"
            case .tracking:     return "tracking"
            }
        }

        var next: Block? { Block(rawValue: rawValue + 1) }

        var previous: Block? {
            // No way back once the reservation is placed.
            switch self {
            case .upgrade, .orderPlaced, .tracking: return nil
            default: return Block(rawValue: rawValue - 1)
            }
        }
    }

    @State private var state: UpgradeStoryState
    @State private var block: Block = .upgrade
    @Environment(\.dismiss) private var dismiss

    init(offer: AcquireConfig.UpgradeOffer, acquire: AcquireConfig?) {
        _state = State(initialValue: UpgradeStoryState(offer: offer, acquire: acquire))
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .id(block)
                .transition(.opacity)
        }
        .background(StoryPalette.page.ignoresSafeArea())
        .preferredColorScheme(.light)
        .accessibilityIdentifier("upgrade-story.\(block.name)")
    }

    private var header: some View {
        HStack(spacing: 12) {
            if let back = block.previous {
                Button { go(to: back) } label: {
                    Image(systemName: "chevron.left").font(.system(size: 17, weight: .semibold))
                }
                .accessibilityLabel("Back")
            }
            progress
            Button { dismiss() } label: {
                Image(systemName: "xmark").font(.system(size: 15, weight: .bold))
                    .frame(width: 32, height: 32)
                    .background(StoryPalette.cream, in: Circle())
            }
            .accessibilityLabel("Close")
        }
        .foregroundStyle(Color.black)
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
    }

    private var progress: some View {
        HStack(spacing: 4) {
            ForEach(Block.allCases) { b in
                Capsule()
                    .fill(b.rawValue <= block.rawValue ? StoryPalette.accent : StoryPalette.divider.opacity(0.6))
                    .frame(height: 4)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Step \(block.rawValue + 1) of \(Block.allCases.count)")
    }

    @ViewBuilder
    private var content: some View {
        let next = { if let n = block.next { go(to: n) } else { dismiss() } }
        switch block {
        case .upgrade:      UpgradeStoryUpgradeScreen(state: state, onContinue: next)
        case .tradeIn:      UpgradeStoryTradeInScreen(state: state, onContinue: next)
        case .findVehicle:  UpgradeStoryFindScreen(state: state, onContinue: next)
        case .vehicleMatch: UpgradeStoryMatchScreen(state: state, onContinue: next)
        case .configure:    UpgradeStoryConfigureScreen(state: state, onContinue: next)
        case .delivery:     UpgradeStoryDeliveryScreen(state: state, onContinue: next)
        case .planning:     UpgradeStoryPlanningScreen(state: state, onContinue: next)
        case .review:       UpgradeStoryReviewScreen(state: state, onContinue: next)
        case .orderPlaced:  UpgradeStoryPlacedScreen(state: state, onContinue: next)
        case .tracking:     UpgradeStoryTrackingScreen(state: state, onContinue: next)
        }
    }

    private func go(to b: Block) {
        withAnimation(.easeInOut(duration: 0.25)) { block = b }
    }
}
