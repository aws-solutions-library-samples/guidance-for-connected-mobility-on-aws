import Foundation

/// On-device catalog for the upgrade story (`UpgradeStoryFlow`): the 2027 Meridian
/// Trailwind trims, the owner's priorities, colours, interiors and accessories, and the
/// fixed rules that rank trims and estimate delivery.
///
/// ## Why on-device
///
/// The live catalog (`GET /acquire/catalog/{tenantId}`) has no ids and placeholder
/// content, and there is no dealer-inventory service. The story needs a stable, true-to-
/// itself catalog for the find / match / configure blocks, so it lives here and every
/// screen that shows it says it is demo inventory (`demoInventoryFootnote`).
///
/// ## Why rules, not a model
///
/// The match score and the delivery window are plain functions of the inputs: same
/// inputs, same answer. The screens can say so ("a fixed rule, no AI") and be right.
enum UpgradeStoryCatalog {

    static let modelYear = 2027
    static let modelName = "Meridian Trailwind"
    static var fullModelName: String { "\(modelYear) \(modelName)" }

    static let demoInventoryFootnote = "Demo inventory for this experience."
    static let planningFootnote = "Planning steps and dates are demo data on this device."

    // MARK: - Features and priorities

    enum Feature: String, CaseIterable, Identifiable {
        case allWheelDrive, fastCharging, roofRack, heatedSeats, premiumAudio, panoramicRoof

        var id: String { rawValue }

        var displayName: String {
            switch self {
            case .allWheelDrive: return "All-wheel drive"
            case .fastCharging:  return "250 kW fast charging"
            case .roofRack:      return "Roof rails for a cargo box"
            case .heatedSeats:   return "Heated front and rear seats"
            case .premiumAudio:  return "Premium audio"
            case .panoramicRoof: return "Panoramic roof"
            }
        }
    }

    /// The owner's priorities, most important first. The first `mustHaveCount` are
    /// must-haves (weighted 2), the rest nice-to-haves (weighted 1).
    static let priorities: [Feature] = [
        .allWheelDrive, .fastCharging, .roofRack, .heatedSeats, .premiumAudio, .panoramicRoof,
    ]
    static let mustHaveCount = 3

    // MARK: - Trims

    enum Availability: Equatable {
        /// On a dealer lot now.
        case inStock
        /// Unsold, in the last stage of production; options still open.
        case finalAssembly

        var label: String {
            switch self {
            case .inStock:       return "Available now"
            case .finalAssembly: return "In final assembly"
            }
        }

        /// Base delivery window in weeks before options and delivery method.
        var baseWeeks: ClosedRange<Int> {
            switch self {
            case .inStock:       return 2...3
            case .finalAssembly: return 4...6
            }
        }
    }

    struct Trim: Identifiable, Equatable {
        let id: String
        let name: String
        let priceAdder: Int
        let features: Set<Feature>
        let availability: Availability
        let rangeMiles: Int
    }

    static let trims: [Trim] = [
        Trim(id: "trailwind-sport", name: "Trailwind Sport", priceAdder: 0,
             features: [.allWheelDrive, .fastCharging, .roofRack, .heatedSeats, .premiumAudio],
             availability: .finalAssembly, rangeMiles: 330),
        Trim(id: "trailwind-sport-s", name: "Trailwind Sport S", priceAdder: 3_200,
             features: [.allWheelDrive, .fastCharging, .heatedSeats, .premiumAudio, .panoramicRoof],
             availability: .inStock, rangeMiles: 310),
        Trim(id: "trailwind-sport-t", name: "Trailwind Sport T", priceAdder: 5_400,
             features: [.allWheelDrive, .roofRack, .heatedSeats, .panoramicRoof],
             availability: .inStock, rangeMiles: 300),
        Trim(id: "trailwind-rwd", name: "Trailwind RWD", priceAdder: -4_800,
             features: [.fastCharging, .heatedSeats],
             availability: .inStock, rangeMiles: 345),
    ]

    static func trim(id: String) -> Trim? { trims.first { $0.id == id } }

    // MARK: - Match rule

    /// Percent of the weighted priorities the trim has (must-haves count double),
    /// rounded to the nearest whole percent.
    static func matchScore(_ trim: Trim) -> Int {
        var total = 0, got = 0
        for (index, feature) in priorities.enumerated() {
            let weight = index < mustHaveCount ? 2 : 1
            total += weight
            if trim.features.contains(feature) { got += weight }
        }
        guard total > 0 else { return 0 }
        return Int((Double(got) * 100 / Double(total)).rounded())
    }

    /// Trims by match score, high to low; ties by lower price, then id.
    static func ranked(_ candidates: [Trim] = trims) -> [Trim] {
        candidates.sorted { a, b in
            let sa = matchScore(a), sb = matchScore(b)
            if sa != sb { return sa > sb }
            if a.priceAdder != b.priceAdder { return a.priceAdder < b.priceAdder }
            return a.id < b.id
        }
    }

    /// Which priorities the trim has and which it misses, in priority order.
    static func breakdown(_ trim: Trim) -> (has: [Feature], missing: [Feature]) {
        (priorities.filter { trim.features.contains($0) },
         priorities.filter { !trim.features.contains($0) })
    }

    // MARK: - Colours, interiors, accessories

    struct Colour: Identifiable, Equatable {
        let id: StoryCarColour
        let name: String
        let price: Int
    }

    static let colours: [Colour] = [
        Colour(id: .white,  name: "Alpine White",    price: 0),
        Colour(id: .silver, name: "Silver Metallic", price: 500),
        Colour(id: .black,  name: "Attitude Black",  price: 500),
        Colour(id: .gray,   name: "Gray Metallic",   price: 500),
    ]

    struct Interior: Identifiable, Equatable {
        let id: String
        let name: String
        let detail: String
        let price: Int
        /// Weeks added to the delivery window (build-to-order parts).
        let addedWeeks: ClosedRange<Int>
    }

    static let interiors: [Interior] = [
        Interior(id: "classic", name: "Classic", detail: "Fabric with chrome accents",
                 price: 0, addedWeeks: 0...0),
        Interior(id: "sport", name: "Sport", detail: "Microsuede inserts with contrast stitching",
                 price: 1_200, addedWeeks: 6...10),
    ]

    struct Accessory: Identifiable, Equatable {
        let id: String
        let name: String
        let detail: String
        let price: Int
    }

    /// All accessories offered for the given trim. The roof rack (id `cargo-box`) is
    /// excluded when the trim's features do not include `.roofRack` (roof rails).
    static func accessories(for trim: Trim) -> [Accessory] {
        accessories.filter { acc in
            acc.id != "cargo-box" || trim.features.contains(.roofRack)
        }
    }

    /// The kiosk's three accessories in US units. The dealer fits them before delivery,
    /// which adds `accessoryAddedWeeks` to the date (the kiosk's "This will add … to your
    /// delivery" dialog). The roof rack keeps the id `cargo-box` (F1.7a's roof-rail rule).
    static let accessories: [Accessory] = [
        Accessory(id: "cargo-box", name: "Cargo Roof Rack",
                  detail: "Modular roof rack with a 165 lb load rating.", price: 799),
        Accessory(id: "tow-package", name: "Tow Package",
                  detail: "Integrated tow bar rated to 5,500 lb. Harness included.", price: 1_799),
        Accessory(id: "all-terrain-wheels", name: "All-Terrain Wheel and Tire",
                  detail: "18-inch all-terrain wheel set with underbody protection.", price: 2_399),
    ]

    /// Weeks the dealer's fitting adds when any accessory is chosen (once, not per item).
    static let accessoryAddedWeeks: ClosedRange<Int> = 3...3

    // MARK: - Delivery rule

    enum DeliveryMethod: String, Equatable {
        case dealer, home
        /// Home delivery adds a week for the transfer from the dealer.
        var addedWeeks: ClosedRange<Int> { self == .home ? 1...1 : 0...0 }
    }

    /// Delivery window in weeks: the trim's availability, plus the interior's build
    /// time, plus `accessoryAddedWeeks` when any accessory is chosen, plus a week for
    /// home delivery. Colours don't move it.
    static func deliveryWeeks(trim: Trim, interior: Interior, method: DeliveryMethod,
                              hasAccessories: Bool = false) -> ClosedRange<Int> {
        let acc = hasAccessories ? accessoryAddedWeeks : 0...0
        let lo = trim.availability.baseWeeks.lowerBound + interior.addedWeeks.lowerBound
            + acc.lowerBound + method.addedWeeks.lowerBound
        let hi = trim.availability.baseWeeks.upperBound + interior.addedWeeks.upperBound
            + acc.upperBound + method.addedWeeks.upperBound
        return lo...hi
    }

    // MARK: - Find cards and the owner's car image

    /// Car colour shown on the find card at `index` (ranked order). Kiosk order: the
    /// top match is black, then white, gray, silver. `UpgradeStoryFindScreen.select`
    /// carries the card's colour into the state, so the default path ("See the top
    /// match") is the black top trim.
    static func findCardColour(index: Int) -> StoryCarColour {
        let rotation: [StoryCarColour] = [.black, .white, .gray, .silver]
        return rotation[((index % rotation.count) + rotation.count) % rotation.count]
    }

    /// The kiosk car image for the OWNER's car (Home, trade-in), from the vehicle's
    /// model and colour: only a Trailwind has kiosk art, in the four kiosk colours.
    /// Returns nil for any other model or a colour without art, so callers fall back
    /// to the car's bundled still. Matches whole words, case-insensitively ("Attitude
    /// Black", "Black", "grey" → gray); "Blackberry" is not black.
    static func ownerCarColour(model: String?, colour: String?) -> StoryCarColour? {
        guard let model, model.lowercased().contains("trailwind"), let colour else { return nil }
        let words = Set(colour.lowercased().split(whereSeparator: { !$0.isLetter }).map(String.init))
        if words.contains("black") { return .black }
        if words.contains("white") { return .white }
        if words.contains("silver") { return .silver }
        if words.contains("gray") || words.contains("grey") { return .gray }
        return nil
    }

    // MARK: - Which offers the story covers

    /// The story's catalog, images and copy are for the Trailwind only.
    static func supports(_ offer: AcquireConfig.UpgradeOffer) -> Bool {
        offer.modelName.lowercased().contains("trailwind")
    }

    /// Whole dollars from a tenant display string such as "$66,400" or "−$3,100".
    /// Returns nil when no digits are present. The sign is ignored (credits are
    /// subtracted by the caller).
    static func dollars(_ display: String?) -> Int? {
        guard let display else { return nil }
        let head = display.split(separator: ".").first.map(String.init) ?? display
        let digits = head.filter(\.isNumber)
        return digits.isEmpty ? nil : Int(digits)
    }

    static func formatDollars(_ value: Int) -> String {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 0
        let body = f.string(from: NSNumber(value: abs(value))) ?? "\(abs(value))"
        return value < 0 ? "−$\(body)" : "$\(body)"
    }
}
