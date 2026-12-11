import Foundation
import Observation

/// Selections and totals for one pass through `UpgradeStoryFlow`.
///
/// Every figure is either a tenant-config value (`offer`, `acquire`) or a fixed rule in
/// `UpgradeStoryCatalog`; nothing here calls a service. The order is placed by the
/// customer's tap on the review screen and recorded on this device only.
@Observable
final class UpgradeStoryState {
    let offer: AcquireConfig.UpgradeOffer
    let acquire: AcquireConfig?

    var trim: UpgradeStoryCatalog.Trim
    var colour: UpgradeStoryCatalog.Colour
    var interior: UpgradeStoryCatalog.Interior
    var accessoryIds: Set<String> = []
    var deliveryMethod: UpgradeStoryCatalog.DeliveryMethod = .dealer
    /// Shown on the delivery tile; nil when the owner has no dealer on record.
    var dealerName: String?
    /// Set by the trade-in screen from `TradeInScore.indicativeRange(baseCredit:)`.
    var tradeInRange: (low: Int, high: Int)?
    private(set) var orderNumber: String?
    private(set) var placedAt: Date?

    init(offer: AcquireConfig.UpgradeOffer, acquire: AcquireConfig?) {
        self.offer = offer
        self.acquire = acquire
        let top = UpgradeStoryCatalog.ranked().first ?? UpgradeStoryCatalog.trims[0]
        self.trim = top
        self.colour = UpgradeStoryCatalog.colours[0]
        self.interior = UpgradeStoryCatalog.interiors[0]
    }

    // MARK: - Price

    /// The offer's list price (tenant `price`) applies to the base trim.
    var basePrice: Int? { UpgradeStoryCatalog.dollars(offer.price) }
    var loyaltyCredit: Int { UpgradeStoryCatalog.dollars(offer.loyaltyDiscount) ?? 0 }
    var trimPrice: Int? { basePrice.map { $0 + trim.priceAdder } }
    var optionsTotal: Int {
        colour.price + interior.price + UpgradeStoryCatalog.accessories
            .filter { accessoryIds.contains($0.id) }
            .reduce(0) { $0 + $1.price }
    }
    /// Trim price plus options, less the loyalty credit.
    var yourPrice: Int? { trimPrice.map { $0 + optionsTotal - loyaltyCredit } }
    /// The low end of the trade-in range: the figure the dealer is least likely to undercut.
    var tradeInEstimate: Int? { tradeInRange?.low }
    var afterTradeIn: Int? {
        guard let p = yourPrice else { return nil }
        return p - (tradeInEstimate ?? 0)
    }

    // MARK: - Delivery

    var deliveryWeeks: ClosedRange<Int> {
        UpgradeStoryCatalog.deliveryWeeks(trim: trim, interior: interior, method: deliveryMethod,
                                          hasAccessories: !accessoryIds.isEmpty)
    }

    // MARK: - Default path

    /// The presenter's default path: the top find card ("See the top match") in that
    /// card's colour, the default interior, no accessories, dealer pickup, and the given
    /// trade-in range. The offer sheet works its terms out from this state and review
    /// from the live one, so on this path the two show the same figures.
    static func defaultPath(offer: AcquireConfig.UpgradeOffer, acquire: AcquireConfig?,
                            tradeInRange: (low: Int, high: Int)?) -> UpgradeStoryState {
        let s = UpgradeStoryState(offer: offer, acquire: acquire)
        let top = UpgradeStoryCatalog.findCardColour(index: 0)
        if let c = UpgradeStoryCatalog.colours.first(where: { $0.id == top }) { s.colour = c }
        s.tradeInRange = tradeInRange
        return s
    }

    // MARK: - Order (device-local)

    /// Records the reservation on this device: a local order number in the app's
    /// existing `ORD-yyyy-MM-NNNN` shape and the time. Nothing is sent anywhere.
    @discardableResult
    func placeReservation(now: Date = Date(), suffix: Int = Int.random(in: 1000...9999)) -> String {
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM"
        let number = "ORD-\(df.string(from: now))-\(String(format: "%04d", suffix % 10_000))"
        orderNumber = number
        placedAt = now
        return number
    }

    // MARK: - Tracking

    struct TrackingStage: Identifiable, Equatable {
        let id: String
        let name: String
        let estimate: Date
        let done: Bool
    }

    /// Stages from order to delivery. The legs depend on `trim.availability`:
    /// - `.inStock`: payment → dealer preparation → ready.
    /// - `.finalAssembly`: payment → final assembly → quality → shipped → at dealer → ready.
    /// Plant, sub-assembly and paint stages are not shown in either path.
    /// The tenant's delivery cadence (midpoint of each dwell range; fixed hours where the
    /// tenant has none) sets each stage's share of the time, and the whole timeline is
    /// stretched or shrunk so the last stage lands on the middle of `deliveryWeeks` —
    /// the same estimate the planning screen shows. Only the first stage is done.
    func trackingStages() -> [TrackingStage] {
        guard let start = placedAt else { return [] }
        let c = acquire?.deliveryCadence
        let legs: [(String, String, AcquireConfig.DwellRange?, Int)]
        switch trim.availability {
        case .inStock:
            legs = [
                ("payment",     "Deposit and paperwork", c?.orderPlacedToPayment,       48),
                ("dealer-prep", "Dealer preparation",    c?.atDealerToReadyForDelivery,  48),
                ("ready",       "Ready for you",         nil,                            24),
            ]
        case .finalAssembly:
            legs = [
                ("payment",        "Deposit and paperwork", c?.orderPlacedToPayment,          48),
                ("final-assembly", "Final assembly",        c?.paintToFinalAssembly,           72),
                ("quality",        "Quality check",         c?.finalAssemblyToQualityControl,  24),
                ("shipped",        "Shipped",               c?.qualityControlToShipped,        48),
                ("at-dealer",      "At your dealer",        c?.shippedToAtDealer,             120),
                ("ready",          "Ready for you",         c?.atDealerToReadyForDelivery,     48),
            ]
        }
        let mids: [Int] = legs.map { leg in
            if let lo = leg.2?.minHours, let hi = leg.2?.maxHours, hi >= lo, lo >= 0 { return (lo + hi) / 2 }
            return leg.3
        }
        let total = mids.reduce(0, +)
        let weeks = deliveryWeeks
        let targetHours = Double(weeks.lowerBound + weeks.upperBound) / 2 * 7 * 24
        let factor = total > 0 ? targetHours / Double(total) : 0
        var stages = [TrackingStage(id: "placed", name: "Reservation placed", estimate: start, done: true)]
        var hours = 0
        for (leg, mid) in zip(legs, mids) {
            hours += mid
            stages.append(TrackingStage(id: leg.0, name: leg.1,
                                        estimate: start.addingTimeInterval(Double(hours) * factor * 3600),
                                        done: false))
        }
        return stages
    }
}
