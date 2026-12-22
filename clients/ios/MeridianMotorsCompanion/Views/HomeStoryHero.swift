import SwiftUI

/// Home's vehicle hero in the upgrade-story kiosk style (spec block H1).
///
/// Rendered only for OEM-segment tenants whose vehicle has bundled still art —
/// see `applies(segment:make:)`. Fleet and rental keep the standard sweep card.
///
/// ## Layout
/// Full-width car image on a white background, then a "Your Car" eyebrow,
/// vehicle title with optional connection status, then a kiosk-style stat grid:
/// Odometer spanning the full left column, Battery · Speed in the top-right pair,
/// Battery health · Trips in the bottom-right pair.
struct HomeStoryHero: View {

    // MARK: - Tile

    struct Tile: Identifiable {
        /// Stable identity derived from the label (labels are unique within one row).
        var id: String { label }
        let label: String
        let value: String
        /// True for exactly one tile: the fuel or battery level tile.
        var isAccent: Bool = false
        /// For the speed tile: 0…1 fraction on the 0–100 mph scale. Nil for other tiles.
        var gaugeFraction: Double? = nil
        /// For the condition tile: 0…1 fraction from the raw percent. Nil when no
        /// meaningful percentage is available (e.g. Engine °F on an ICE vehicle).
        var barFraction: Double? = nil
    }

    // MARK: - Inputs

    let image: UIImage
    let displayTitle: String
    /// When non-nil shows "Connected" (green `StoryPalette.live` dot) or "Offline".
    /// Omitted entirely when nil.
    var isConnected: Bool? = nil
    let tiles: [Tile]

    // MARK: - View

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Image(uiImage: image)
                .resizable()
                .scaledToFit()
                // Fade the bottom 15 % to soften the floor shadow edge.
                // Mask must come first so the gradient clips the image in its own layer;
                // multiply is applied after so it blends against the page, not transparent pixels.
                .mask(LinearGradient(stops: [.init(color: .black, location: 0),
                                             .init(color: .black, location: 0.85),
                                             .init(color: .clear, location: 1)],
                                     startPoint: .top, endPoint: .bottom))
                // Multiply drops the JPEG white background into the page.
                .blendMode(.multiply)
                .frame(maxWidth: .infinity)
                .frame(maxHeight: 200)

            VStack(alignment: .leading, spacing: 4) {
                // "Your Car" — not uppercased, matching the kiosk label exactly.
                Text("Your Car")
                    .font(StoryFont.eyebrow)
                    .foregroundStyle(StoryPalette.label)

                HStack(alignment: .center) {
                    Text(displayTitle)
                        .font(StoryFont.section)
                        .foregroundStyle(StoryPalette.inkOnCream)
                    Spacer()
                    if let connected = isConnected {
                        HStack(spacing: 4) {
                            Circle()
                                .fill(connected ? StoryPalette.live : StoryPalette.label)
                                .frame(width: 7, height: 7)
                            Text(connected ? "Connected" : "Offline")
                                .font(StoryFont.caption)
                                .foregroundStyle(StoryPalette.label)
                        }
                    }
                }
            }
            .padding(.top, 12)
            .padding(.bottom, 10)

            tileGrid
        }
        .accessibilityIdentifier("home.story-hero")
    }

    // MARK: - Kiosk tile grid

    /// Three-column kiosk layout:
    ///
    ///     ┌─────────────┬──────────┬──────────┐
    ///     │  Odometer   │ Battery  │  Speed   │
    ///     │  (tall)     ├──────────┼──────────┤
    ///     │             │ Bat Hlth │  Trips   │
    ///     └─────────────┴──────────┴──────────┘
    ///
    /// tiles[0] = Odometer, [1] = Battery/Fuel, [2] = Condition, [3] = Speed, [4] = Trips.
    @ViewBuilder
    private var tileGrid: some View {
        if tiles.count == 5 {
            HStack(alignment: .top, spacing: 8) {
                // Col 1: Odometer spanning both rows
                OdometerTileCell(tile: tiles[0])
                    .frame(maxWidth: .infinity, maxHeight: .infinity)

                // Col 2: Battery/Fuel (top) + Condition (bottom)
                VStack(spacing: 8) {
                    HeroTileCell(tile: tiles[1])
                    BarTileCell(tile: tiles[2])
                }
                .frame(maxWidth: .infinity)

                // Col 3: Speed gauge (top) + Trips (bottom)
                VStack(spacing: 8) {
                    SpeedGaugeTileCell(tile: tiles[3])
                    HeroTileCell(tile: tiles[4])
                }
                .frame(maxWidth: .infinity)
            }
        }
    }
}

// MARK: - Odometer tile (tall, decorative line, value at bottom)

private struct OdometerTileCell: View {
    let tile: HomeStoryHero.Tile

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(tile.label)  // kiosk casing ("Battery Health"), not upper-cased
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.label)
                .lineLimit(1)
                .minimumScaleFactor(0.8)

            Spacer(minLength: 8)

            // Decorative route line drawn with SwiftUI shapes only.
            OdometerRouteLine()
                .stroke(StoryPalette.warmGrey.opacity(0.45),
                        style: StrokeStyle(lineWidth: 1.5, lineCap: .round, lineJoin: .round))
                .frame(height: 36)

            Spacer(minLength: 8)

            Text(tile.value)
                .font(StoryFont.section)
                .foregroundStyle(StoryPalette.ink)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 10)
        .background(StoryPalette.card, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .accessibilityIdentifier("home.story-hero.tile.\(tile.label.lowercased())")
        .accessibilityElement(children: .combine)
    }
}

/// A simple winding-road path that evokes distance — no image assets required.
private struct OdometerRouteLine: Shape {
    func path(in rect: CGRect) -> Path {
        let w = rect.width, h = rect.height
        var p = Path()
        p.move(to: CGPoint(x: w * 0.05, y: h * 0.75))
        p.addCurve(to: CGPoint(x: w * 0.45, y: h * 0.25),
                   control1: CGPoint(x: w * 0.15, y: h * 0.75),
                   control2: CGPoint(x: w * 0.25, y: h * 0.25))
        p.addCurve(to: CGPoint(x: w * 0.95, y: h * 0.55),
                   control1: CGPoint(x: w * 0.65, y: h * 0.25),
                   control2: CGPoint(x: w * 0.80, y: h * 0.55))
        return p
    }
}

// MARK: - Standard tile cell (accent or plain)

private struct HeroTileCell: View {
    let tile: HomeStoryHero.Tile

    var body: some View {
        let bg: Color = tile.isAccent ? StoryPalette.accent : StoryPalette.card
        let fg: Color = tile.isAccent ? .black : StoryPalette.ink
        VStack(alignment: .leading, spacing: 4) {
            Text(tile.label)  // kiosk casing ("Battery Health"), not upper-cased
                .font(StoryFont.eyebrow)
                .lineLimit(1)
            Text(tile.value)
                .font(StoryFont.section)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, minHeight: 56, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 10)
        .foregroundStyle(fg)
        .background(bg, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .accessibilityIdentifier("home.story-hero.tile.\(tile.label.lowercased())")
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Speed gauge tile (ring gauge around speed value)

private struct SpeedGaugeTileCell: View {
    let tile: HomeStoryHero.Tile

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(tile.label)  // kiosk casing ("Battery Health"), not upper-cased
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.label)
                .lineLimit(1)
                .minimumScaleFactor(0.8)

            HStack {
                ZStack {
                    // Track ring
                    Circle()
                        .stroke(StoryPalette.warmGrey.opacity(0.25),
                                style: StrokeStyle(lineWidth: 3, lineCap: .round))
                    // Progress arc — starts at 12 o'clock, clockwise
                    Circle()
                        .trim(from: 0, to: tile.gaugeFraction ?? 0)
                        .stroke(StoryPalette.ink,
                                style: StrokeStyle(lineWidth: 3, lineCap: .round))
                        .rotationEffect(.degrees(-90))
                    // Value centred inside the ring
                    Text(tile.value)
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(StoryPalette.ink)
                        .multilineTextAlignment(.center)
                        .minimumScaleFactor(0.6)
                        .lineLimit(2)
                        .padding(4)
                }
                .frame(width: 44, height: 44)
                Spacer()
            }
        }
        .frame(maxWidth: .infinity, minHeight: 56, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 10)
        .background(StoryPalette.card, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .accessibilityIdentifier("home.story-hero.tile.\(tile.label.lowercased())")
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Condition tile (horizontal progress bar for percentage)

private struct BarTileCell: View {
    let tile: HomeStoryHero.Tile

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(tile.label)  // kiosk casing ("Battery Health"), not upper-cased
                .font(StoryFont.eyebrow)
                .foregroundStyle(StoryPalette.label)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Text(tile.value)
                .font(StoryFont.section)
                .foregroundStyle(StoryPalette.ink)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            if let fraction = tile.barFraction {
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        RoundedRectangle(cornerRadius: 2, style: .continuous)
                            .fill(StoryPalette.warmGrey.opacity(0.25))
                            .frame(height: 4)
                        RoundedRectangle(cornerRadius: 2, style: .continuous)
                            .fill(StoryPalette.ink)
                            .frame(width: max(0, geo.size.width * fraction), height: 4)
                    }
                }
                .frame(height: 4)
            }
        }
        .frame(maxWidth: .infinity, minHeight: 56, alignment: .leading)
        .padding(.horizontal, 10)
        .padding(.vertical, 10)
        .background(StoryPalette.card, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .accessibilityIdentifier("home.story-hero.tile.\(tile.label.lowercased())")
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Static helpers

extension HomeStoryHero {

    /// en_US locale formatter so odometer grouping is always "5,262 MI", not locale-dependent.
    private static let odometerFormatter: NumberFormatter = {
        let f = NumberFormatter()
        f.locale = Locale(identifier: "en_US")
        f.numberStyle = .decimal
        return f
    }()

    // MARK: Fractions

    /// Maps a 0–100 percent to 0.0–1.0, clamped at both ends.
    /// A nil input returns 0 (empty bar).
    static func barFraction(_ percent: Double?) -> Double {
        guard let p = percent else { return 0 }
        return min(max(p / 100.0, 0), 1)
    }

    /// Maps speed in mph to 0.0–1.0 on a **0–100 mph scale**, clamped at both ends.
    ///
    /// Scale: 0 mph → 0.0, 100 mph → 1.0.
    /// Values above 100 mph clamp to 1.0; negative values clamp to 0.
    /// A nil input returns 0 (empty gauge).
    static func gaugeFraction(_ speedMph: Double?) -> Double {
        guard let s = speedMph else { return 0 }
        return min(max(s / 100.0, 0), 1)
    }

    // MARK: Tile array

    /// Builds the stats tile array from the current vehicle data.
    ///
    /// All inputs mirror `vehicleStatsGrid` values and units:
    /// - `odometerMiles` in miles
    /// - `fuelOrBatteryPercent` on the 0–100 scale (same as `fuelLevel` / `ev_soc`)
    /// - `engineTempF` in °F
    /// - `speedMph` already converted to mph
    ///
    /// Exactly one tile carries `isAccent = true`: the fuel or battery level tile.
    /// Units are uppercase ("5,262 MI", "0 MPH") to match the kiosk.
    static func tiles(
        odometerMiles: Int?,
        fuelOrBatteryPercent: Double?,
        isElectric: Bool,
        batterySoh: Double?,
        engineTempF: Double?,
        speedMph: Double?,
        trips: Int?
    ) -> [Tile] {
        let odoValue: String = odometerMiles.map { miles in
            let formatted = odometerFormatter.string(from: NSNumber(value: miles)) ?? "\(miles)"
            return formatted + " MI"
        } ?? "—"

        let energyLabel = isElectric ? "Battery" : "Fuel"
        let energyValue = fuelOrBatteryPercent.map(HomeFormat.percent) ?? "—"

        let conditionLabel = isElectric ? "Battery Health" : "Engine"
        let conditionValue: String = {
            if isElectric {
                return batterySoh.map { "\(Int($0))%" } ?? "—"
            } else {
                return engineTempF.map { "\(Int($0))°F" } ?? "—"
            }
        }()
        // Bar fraction is defined for EV battery health (a percentage);
        // for Engine (°F on ICE) no meaningful percentage bar is shown.
        let conditionBar: Double? = isElectric ? barFraction(batterySoh) : nil

        let speedValue = speedMph.map { String(format: "%.0f MPH", $0) } ?? "—"
        let tripsValue = trips.map { "\($0)" } ?? "—"

        return [
            Tile(label: "Odometer",     value: odoValue,       isAccent: false),
            Tile(label: energyLabel,    value: energyValue,    isAccent: true),
            Tile(label: conditionLabel, value: conditionValue, isAccent: false,
                 barFraction: conditionBar),
            Tile(label: "Speed",        value: speedValue,     isAccent: false,
                 gaugeFraction: gaugeFraction(speedMph)),
            Tile(label: "Trips",        value: tripsValue,     isAccent: false),
        ]
    }

    // MARK: Images

    /// Chooses the best hero image for the owner's car.
    ///
    /// Returns the kiosk SIDE art when the vehicle is a Trailwind with a known kiosk
    /// colour; otherwise falls back to the bundled still image (sweep frame 1 or
    /// static asset). Returns nil when no bundled art exists for the make/model.
    ///
    /// The call site passes `vehicle.color` as `colour`.
    static func heroImage(make: String?, model: String?, year: Int?, colour: String?) -> UIImage? {
        if let c = UpgradeStoryCatalog.ownerCarColour(model: model, colour: colour) {
            return StoryCarImages.uiImage(c, .side)
        }
        return stillImage(make: make, model: model, year: year)
    }

    /// First frame (`1.jpg`) of the bundled sweep, or the bundled static asset.
    ///
    /// Returns nil when no bundled art exists for this make/model.
    static func stillImage(make: String?, model: String?, year: Int?) -> UIImage? {
        if let sweep = VehicleSweepView.bundledSweep(make: make, model: model, year: year),
           let url = Bundle.main.url(forResource: "1",
                                     withExtension: "jpg",
                                     subdirectory: sweep.subdirectory),
           let data = try? Data(contentsOf: url),
           let img = UIImage(data: data) {
            return img
        }
        if let name = VehicleSweepView.bundledStaticImageName(make: make, model: model, year: year) {
            return UIImage(named: name)
        }
        return nil
    }

    /// Whether the kiosk-style hero should replace the standard sweep card for
    /// this segment and make.
    ///
    /// Returns true only for OEM tenants whose vehicle is a Meridian (case-insensitive).
    /// Fleet and rental segments always return false and keep their standard card,
    /// which preserves the plate subtitle and Fleet stat cell.
    static func applies(segment: LayoutSegment, make: String?) -> Bool {
        guard segment == .oem else { return false }
        return make?.caseInsensitiveCompare("Meridian") == .orderedSame
    }

    /// The kiosk colour to draw for the owner's car on screens outside the story
    /// (the Vehicle tab), or nil to keep that screen's own art.
    ///
    /// Same gate as the Home hero: OEM segment + Meridian make (`applies`), and a
    /// model + colour the kiosk set has art for (`UpgradeStoryCatalog.ownerCarColour`).
    /// So an OEM owner's black Trailwind is the kiosk's `car-black-side` on Home and
    /// on the Vehicle tab, never the older bundled renders or the 360 sweep. The
    /// story's trade-in valuation calls `ownerCarColour` directly (the story opens
    /// from the OEM Home offer). Fleet/rental and other models keep their art.
    static func kioskColour(segment: LayoutSegment, make: String?,
                            model: String?, colour: String?) -> StoryCarColour? {
        guard applies(segment: segment, make: make) else { return nil }
        return UpgradeStoryCatalog.ownerCarColour(model: model, colour: colour)
    }
}
