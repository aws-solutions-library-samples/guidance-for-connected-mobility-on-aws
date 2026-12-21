import SwiftUI

/// Block 8 of the upgrade story — delivery (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Dark card "Delivery method": car image, two side-by-side `StoryChoiceTile`s (dealer
/// and home), and a "Calculate delivery" primary button.
/// The delivery estimate is shown by the planning and review screens, not here (K7 MUST 4).
struct UpgradeStoryDeliveryScreen: View {
    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    @Environment(AppSession.self) private var session

    // MARK: - K7: Display constants

    /// Card heading — matches the kiosk's title for this step.
    static let cardTitle = "Delivery method"

    /// CTA label — matches the kiosk.
    static let ctaTitle = "Calculate delivery"

    /// Home tile heading — kiosk casing ("Home Delivery", capital D).
    static let homeTileTitle = "Home Delivery"

    /// Home tile detail — kiosk wording, true for this app:
    /// home delivery originates from the dealer and adds a week.
    static let homeTileDetail = "Delivery to your address after arriving at the dealer"

    /// False — the delivery estimate is NOT shown on this screen.
    /// The kiosk shows the date only after the planning step;
    /// our planning and review screens carry it. (K7 MUST 4)
    static let showsDeliveryEstimate = false

    // MARK: - Testable: dealer resolution

    /// Resolves the dealer name and address for the delivery tile, without inventing data.
    ///
    /// Priority:
    ///  1. `preferred` — the driver's stored preferred dealer.
    ///  2. The `provider` on the newest record in `completed` that carries one.
    ///  3. `nil` — no dealer on record (the tile shows a generic fallback).
    static func dealer(
        preferred: PreferredDealer.Stored?,
        completed: [ServiceRecord]
    ) -> (name: String, detail: String?)? {
        if let p = preferred {
            return (name: p.name, detail: p.address)
        }
        let withProvider = completed
            .filter { !($0.provider ?? "").isEmpty }
            .sorted { $0.serviceDate > $1.serviceDate }
        if let r = withProvider.first, let name = r.provider {
            return (name: name, detail: "Where your car is serviced")
        }
        return nil
    }

    /// Detail string for the dealer tile.
    ///
    /// - Returns the preferred dealer's street address when one is on file
    ///   (preferred dealers always store an address); "Where your car is serviced"
    ///   when the driver is known only through service history (which carries name but
    ///   no address).
    static func dealerDetail(
        preferred: PreferredDealer.Stored?,
        completed: [ServiceRecord]
    ) -> String {
        if let p = preferred {
            return p.address
        }
        return "Where your car is serviced"
    }

    // MARK: - View

    var body: some View {
        let preferred = PreferredDealer.current(for: session.effectiveDriverId)
        let dealerResult = Self.dealer(
            preferred: preferred,
            completed: session.completedService
        )

        ZStack(alignment: .bottom) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    StoryCard {
                        Text(Self.cardTitle)
                            .font(StoryFont.title)
                            .accessibilityIdentifier("upgrade-story.delivery.heading")

                        StoryCarImage(colour: state.colour.id, angle: .side)
                            .frame(maxHeight: 160)

                        HStack(spacing: 10) {
                            StoryChoiceTile(
                                title: dealerResult?.name ?? "Your dealer",
                                detail: dealerResult != nil
                                    ? Self.dealerDetail(preferred: preferred, completed: session.completedService)
                                    : "Pick up at a Meridian dealer",
                                systemImage: "mappin.and.ellipse",
                                selected: state.deliveryMethod == .dealer
                            ) {
                                state.deliveryMethod = .dealer
                            }
                            .accessibilityIdentifier("upgrade-story.delivery.dealer")

                            StoryChoiceTile(
                                title: Self.homeTileTitle,
                                detail: Self.homeTileDetail,
                                systemImage: "house",
                                selected: state.deliveryMethod == .home
                            ) {
                                state.deliveryMethod = .home
                            }
                            .accessibilityIdentifier("upgrade-story.delivery.home")
                        }
                        // Delivery estimate intentionally absent — kiosk shows the date
                        // after "Calculate delivery"; planning and review screens carry it.
                    }

                    StoryFootnote(text: UpgradeStoryCatalog.demoInventoryFootnote)
                        .padding(.bottom, 80)
                }
                .padding(16)
            }

            StoryPrimaryButton(title: Self.ctaTitle, action: onContinue)
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
                .background(StoryPalette.page.ignoresSafeArea(edges: .bottom))
        }
        .onAppear {
            let resolved = Self.dealer(
                preferred: PreferredDealer.current(for: session.effectiveDriverId),
                completed: session.completedService
            )
            state.dealerName = resolved?.name
        }
    }
}
