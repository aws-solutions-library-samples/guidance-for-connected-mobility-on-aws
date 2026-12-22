import XCTest
import SwiftUI
@testable import MeridianMotorsCompanion

/// The upgrade story's kiosk artwork and palette.
final class UpgradeStoryStyleTests: XCTestCase {

    func testEveryCarImageDecodes() {
        for colour in StoryCarColour.allCases {
            for angle in StoryCarAngle.allCases {
                let image = StoryCarImages.uiImage(colour, angle)
                XCTAssertNotNil(image, StoryCarImages.assetName(colour, angle))
                XCTAssertGreaterThan(image?.size.width ?? 0, 400, StoryCarImages.assetName(colour, angle))
            }
        }
    }

    func testAssetNames() {
        XCTAssertEqual(StoryCarImages.assetName(.white, .side), "UpgradeStoryCarWhiteSide")
        XCTAssertEqual(StoryCarImages.assetName(.gray, .angled), "UpgradeStoryCarGrayAngled")
    }

    func testCatalogColoursHaveImages() {
        XCTAssertEqual(Set(UpgradeStoryCatalog.colours.map(\.id)), Set(StoryCarColour.allCases))
    }

    func testAccentIsKioskOrange() {
        let ui = UIColor(StoryPalette.accent)
        var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
        ui.getRed(&r, green: &g, blue: &b, alpha: &a)
        XCTAssertEqual(Int((r * 255).rounded()), 0xFF)
        XCTAssertEqual(Int((g * 255).rounded()), 0x62)
        XCTAssertEqual(Int((b * 255).rounded()), 0x00)
    }
}
