import SwiftUI
import UIKit

/// Look of the upgrade story (`UpgradeStoryFlow`), matched to the marketing kiosk's
/// "Vehicle Trade-In & Upgrade" station: dark cards on a white page, heavy white
/// headlines, one orange accent, colour tiles for the reasons, a white capsule button
/// with an orange glow.
///
/// Uses the system font on purpose: the kiosk's typeface is not licensed for this
/// repository.
enum StoryPalette {
    static let card = Color(storyHex: 0x181619)
    static let accent = Color(storyHex: 0xFF6200)
    static let cream = Color(storyHex: 0xF5F3EF)
    static let page = Color.white
    static let inkOnCream = Color(storyHex: 0x292D32)
    static let label = Color(storyHex: 0x787878)
    static let warmGrey = Color(storyHex: 0x7E7A72)
    static let pink = Color(storyHex: 0xFF4D8B)
    static let yellow = Color(storyHex: 0xF3C300)
    static let purple = Color(storyHex: 0x97529B)
    static let divider = Color(storyHex: 0xC4C4C4)
    static let live = Color(storyHex: 0x1BEA29)
    /// Light text on dark cards.
    static let ink = Color(storyHex: 0xF5F3EF)
}

enum StoryFont {
    static let hero = Font.system(size: 38, weight: .heavy)
    static let title = Font.system(size: 28, weight: .heavy)
    static let section = Font.system(size: 17, weight: .bold)
    static let figure = Font.system(size: 30, weight: .heavy)
    static let tileNumber = Font.system(size: 56, weight: .heavy)
    static let body = Font.system(size: 15, weight: .regular)
    static let caption = Font.system(size: 12, weight: .regular)
    static let eyebrow = Font.system(size: 11, weight: .semibold)
}

extension Color {
    /// 0xRRGGBB.
    init(storyHex hex: UInt32) {
        self.init(red: Double((hex >> 16) & 0xFF) / 255,
                  green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255)
    }
}

// MARK: - Car images (kiosk artwork, webp data assets)

enum StoryCarColour: String, CaseIterable, Identifiable {
    case white, silver, gray, black
    var id: String { rawValue }
}

enum StoryCarAngle: String, CaseIterable {
    case side, angled
}

enum StoryCarImages {
    /// Asset name, e.g. `UpgradeStoryCarWhiteSide`.
    static func assetName(_ colour: StoryCarColour, _ angle: StoryCarAngle) -> String {
        "UpgradeStoryCar\(colour.rawValue.capitalized)\(angle.rawValue.capitalized)"
    }

    private static let cache = NSCache<NSString, UIImage>()

    /// Decoded image, or nil if the data asset is missing or undecodable.
    static func uiImage(_ colour: StoryCarColour, _ angle: StoryCarAngle) -> UIImage? {
        let name = assetName(colour, angle)
        if let hit = cache.object(forKey: name as NSString) { return hit }
        guard let data = NSDataAsset(name: name)?.data, let image = UIImage(data: data) else { return nil }
        cache.setObject(image, forKey: name as NSString)
        return image
    }
}

struct StoryCarImage: View {
    var colour: StoryCarColour = .black
    var angle: StoryCarAngle = .side

    var body: some View {
        if let image = StoryCarImages.uiImage(colour, angle) {
            Image(uiImage: image)
                .resizable()
                .scaledToFit()
                .accessibilityLabel("Meridian Trailwind, \(colour.rawValue)")
        } else {
            Image(systemName: "car.side.fill")
                .resizable()
                .scaledToFit()
                .foregroundStyle(StoryPalette.warmGrey)
                .padding(24)
                .accessibilityHidden(true)
        }
    }
}

// MARK: - Building blocks

/// Full-width dark card with large corners.
struct StoryCard<Content: View>: View {
    var background: Color = StoryPalette.card
    var foreground: Color = StoryPalette.ink
    @ViewBuilder var content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 14) { content }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(20)
            .foregroundStyle(foreground)
            .background(background, in: RoundedRectangle(cornerRadius: 28, style: .continuous))
    }
}

/// White capsule with an orange glow ring: the kiosk's primary action.
struct StoryPrimaryButton: View {
    let title: String
    var accessibilityId: String? = nil
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(Color.black)
                .frame(maxWidth: .infinity, minHeight: 54)
                .background(Color.white, in: Capsule())
                .overlay(Capsule().stroke(StoryPalette.accent, lineWidth: 3))
                .shadow(color: StoryPalette.accent.opacity(0.55), radius: 12)
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(accessibilityId ?? title)
    }
}

/// Small orange chip, e.g. "Valid till Jan 31".
struct StoryChip: View {
    let text: String
    var body: some View {
        Text(text)
            .font(StoryFont.eyebrow)
            .foregroundStyle(StoryPalette.accent)
            .padding(.horizontal, 10).padding(.vertical, 4)
            .overlay(Capsule().stroke(StoryPalette.accent, lineWidth: 1))
    }
}

/// A "why" tile: label on top, a giant value, a caption.
struct StoryTile: View {
    let label: String
    let value: String
    let caption: String
    var background: Color = StoryPalette.accent
    var foreground: Color = .black

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(label).font(StoryFont.eyebrow)
            Spacer(minLength: 0)
            Text(value)
                .font(StoryFont.tileNumber)
                .minimumScaleFactor(0.4)
                .lineLimit(1)
            Text(caption)
                .font(StoryFont.caption)
                .fixedSize(horizontal: false, vertical: true)
        }
        .foregroundStyle(foreground)
        .frame(maxWidth: .infinity, minHeight: 150, alignment: .leading)
        .padding(12)
        .background(background, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
        .accessibilityElement(children: .combine)
    }
}

/// Orange ring with the number in the middle (trade-in condition, match %).
struct StoryScoreRing: View {
    let value: Int
    var suffix: String = ""
    var size: CGFloat = 64
    var lineWidth: CGFloat = 6
    var textColor: Color = StoryPalette.ink

    var body: some View {
        ZStack {
            Circle().stroke(StoryPalette.warmGrey.opacity(0.35), lineWidth: lineWidth)
            Circle()
                .trim(from: 0, to: CGFloat(min(max(value, 0), 100)) / 100)
                .stroke(StoryPalette.accent, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
                .rotationEffect(.degrees(-90))
            Text("\(value)\(suffix)")
                .font(.system(size: size * 0.32, weight: .heavy))
                .foregroundStyle(textColor)
        }
        .frame(width: size, height: size)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(value)\(suffix)")
    }
}

/// Selectable tile (delivery method, interior). Turns orange when selected.
struct StoryChoiceTile: View {
    let title: String
    let detail: String
    var systemImage: String? = nil
    var trailing: String? = nil
    let selected: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .top) {
                    Text(title).font(StoryFont.section)
                    Spacer(minLength: 4)
                    if let trailing { Text(trailing).font(StoryFont.caption.weight(.semibold)) }
                }
                if let systemImage {
                    Image(systemName: systemImage)
                        .font(.system(size: 30, weight: .regular))
                        .frame(maxWidth: .infinity, minHeight: 56)
                }
                Text(detail).font(StoryFont.caption).fixedSize(horizontal: false, vertical: true)
            }
            .foregroundStyle(selected ? Color.black : StoryPalette.inkOnCream)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(14)
            .background(selected ? StoryPalette.accent : StoryPalette.cream,
                        in: RoundedRectangle(cornerRadius: 6, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }
}

/// Small grey note. Every screen that shows demo data carries one.
struct StoryFootnote: View {
    let text: String
    var onDark = false
    var body: some View {
        Text(text)
            .font(StoryFont.caption)
            .foregroundStyle(onDark ? StoryPalette.warmGrey : StoryPalette.label)
            .fixedSize(horizontal: false, vertical: true)
    }
}

/// Label / value row inside a card ("Your price  $63,400").
struct StoryLineItem: View {
    let label: String
    let value: String
    var emphasised = false
    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label).font(emphasised ? StoryFont.section : StoryFont.body)
            Spacer(minLength: 8)
            Text(value)
                .font(emphasised ? StoryFont.figure : StoryFont.body.weight(.semibold))
                .foregroundStyle(emphasised ? StoryPalette.accent : StoryPalette.ink)
        }
        .accessibilityElement(children: .combine)
    }
}
