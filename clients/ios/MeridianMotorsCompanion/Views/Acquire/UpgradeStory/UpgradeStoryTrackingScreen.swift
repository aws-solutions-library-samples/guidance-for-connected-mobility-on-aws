import SwiftUI

/// Block 12 of the upgrade story — order tracking in a kiosk-style cream order card
/// (spec `2026-12-07-ios-upgrade-flow-kiosk-parity`).
///
/// Shows the order number, a "Reservation placed" status chip with a live-green dot,
/// the chosen car (side view), and a vertical stage list from `state.trackingStages()`.
/// Each stage has a one-line description; future stages show an estimated date.
/// Dates are computed from the tenant's delivery cadence, not from live order data —
/// the footnote says so.
struct UpgradeStoryTrackingScreen: View {

    @Bindable var state: UpgradeStoryState
    let onContinue: () -> Void

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                orderCard
                StoryFootnote(text: Self.footnote(cadence: state.acquire?.deliveryCadence))
                Spacer(minLength: 0)
                StoryPrimaryButton(title: "Done", action: onContinue)
            }
            .padding(16)
        }
        .accessibilityIdentifier("upgrade-story.tracking")
    }

    // MARK: - Cream order card

    private var orderCard: some View {
        StoryCard(background: StoryPalette.cream, foreground: StoryPalette.inkOnCream) {
            orderHeader
            statusChipView
                .padding(.top, 4)
            StoryCarImage(colour: state.colour.id, angle: .side)
                .frame(maxHeight: 180)
                .padding(.vertical, 8)
            modelLabel
            Divider().overlay(StoryPalette.divider)
                .padding(.vertical, 8)
            stageList
        }
        .accessibilityIdentifier("upgrade-story.tracking.order-card")
    }

    private var orderHeader: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Order")
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.warmGrey)
            if let number = state.orderNumber {
                Text("#\(number)")
                    .font(StoryFont.section)
                    .foregroundStyle(StoryPalette.inkOnCream)
                    .accessibilityIdentifier("upgrade-story.tracking.order-number")
            }
        }
    }

    private var statusChipView: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(StoryPalette.live)
                .frame(width: 8, height: 8)
            Text(Self.statusChipText)
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.inkOnCream)
        }
        .padding(.horizontal, 10).padding(.vertical, 4)
        .overlay(Capsule().stroke(StoryPalette.divider, lineWidth: 1))
        .accessibilityIdentifier("upgrade-story.tracking.status-chip")
    }

    private var modelLabel: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(verbatim: "\(UpgradeStoryCatalog.modelYear) Meridian")  // verbatim: a LocalizedStringKey groups Ints ("2,027")
                .font(StoryFont.body)
                .foregroundStyle(StoryPalette.warmGrey)
            Text(state.trim.name)
                .font(StoryFont.section)
                .foregroundStyle(StoryPalette.inkOnCream)
        }
    }

    private var stageList: some View {
        let allStages = Self.stages(for: state)
        return VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(allStages.enumerated()), id: \.element.id) { index, stage in
                HStack(alignment: .top, spacing: 12) {
                    stageCircle(stage)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(stage.name)
                            .font(stage.done ? StoryFont.section : StoryFont.body)
                            .foregroundStyle(stage.done ? StoryPalette.inkOnCream : StoryPalette.warmGrey)
                        Text(Self.stageDescription(id: stage.id))
                            .font(StoryFont.caption)
                            .foregroundStyle(StoryPalette.label)
                            .lineLimit(1)
                        if !stage.done {
                            Text("Est. \(Self.estimateLabel(stage.estimate))")
                                .font(StoryFont.caption)
                                .foregroundStyle(StoryPalette.label)
                        }
                    }
                    .padding(.top, 2)
                    Spacer(minLength: 0)
                }
                .accessibilityIdentifier("upgrade-story.tracking.stage-\(stage.id)")
                .accessibilityElement(children: .combine)
                // Connector line between stages
                if index < allStages.count - 1 {
                    HStack(spacing: 0) {
                        Spacer().frame(width: 11)   // centres on the 24-pt circle
                        Rectangle()
                            .fill(StoryPalette.divider.opacity(0.6))
                            .frame(width: 2, height: 22)
                        Spacer()
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func stageCircle(_ stage: UpgradeStoryState.TrackingStage) -> some View {
        if stage.done {
            ZStack {
                Circle().fill(StoryPalette.accent)
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundStyle(.white)
            }
            .frame(width: 24, height: 24)
        } else {
            Circle()
                .strokeBorder(StoryPalette.divider, lineWidth: 2)
                .frame(width: 24, height: 24)
        }
    }

    // MARK: - Static helpers (testable)

    /// Text shown in the status chip. Must read "Reservation placed" (guards M4:
    /// the kiosk says "Order Placed" — we keep the reservation framing).
    static let statusChipText = "Reservation placed"

    /// Wrapper so tests can verify only the first stage is done.
    static func stages(for state: UpgradeStoryState) -> [UpgradeStoryState.TrackingStage] {
        state.trackingStages()
    }

    /// Date label in en_US short month + day, e.g. "Dec 14".
    static func estimateLabel(_ date: Date) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US")
        f.dateFormat = "MMM d"
        return f.string(from: date)
    }

    /// One-line description for each stage id. True of this app: the reservation is
    /// on-device; payment and delivery are arranged with the dealer at pickup time.
    static func stageDescription(id: String) -> String {
        switch id {
        case "placed":          return "Kept on this phone. Nothing is sent to a dealer."
        case "payment":         return "Deposit and paperwork with your dealer."
        case "final-assembly":  return "Final systems are fitted and checked."
        case "quality":         return "Inspection before the car ships."
        case "shipped":         return "On its way to your dealer."
        case "at-dealer":       return "Your dealer prepares it for handover."
        case "dealer-prep":     return "Your dealer prepares it for handover."
        case "ready":           return "Ready to pick up."
        default:                return ""
        }
    }

    /// Footnote text that explains the stage dates. Both are demo estimates worked out on
    /// this device from the reservation time (no order system reports progress). With a
    /// cadence the dates follow its proportions; without one (the `meridian` tenant today)
    /// the app's fixed hours set them.
    static func footnote(cadence: AcquireConfig.DeliveryCadence?) -> String {
        cadence != nil
            ? "Stage dates are demo estimates on this device, spread in the proportions of Meridian's delivery cadence."
            : "Stage dates are demo estimates on this device."
    }
}
