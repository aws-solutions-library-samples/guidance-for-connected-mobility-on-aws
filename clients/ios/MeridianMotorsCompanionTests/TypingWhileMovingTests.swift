//
//  TypingWhileMovingTests.swift
//  MeridianMotorsCompanionTests
//
//  AVX spec 2026-11-10-oem-owner-assistant Task 5.2: in an owner session the typed
//  field, the send path and the photo button are off while the car's live speed is
//  above 3 mph, with "Use voice while driving"; on at rest.
//
//  Live speed is km/h (CMS convention). 3 mph = 4.828032 km/h.
//

import XCTest
@testable import MeridianMotorsCompanion

final class TypingWhileMovingTests: XCTestCase {

    private func locked(_ kmh: Double?, owner: Bool = true, connected: Bool = true) -> Bool {
        OwnerAssistantPolicy.isTypingLocked(isOwnerSession: owner, speedKmh: kmh,
                                            isConnected: connected)
    }

    func testThresholdAndMessage() {
        XCTAssertEqual(OwnerAssistantPolicy.typingLockSpeedMph, 3.0)
        XCTAssertEqual(OwnerAssistantPolicy.typingLockMessage, "Use voice while driving")
    }

    func testAtRestTypingIsOn() {
        XCTAssertFalse(locked(0))
        XCTAssertFalse(locked(nil), "No speed reading → not known to be moving.")
    }

    func testBandEdgeInMph() {
        // 3 mph exactly is not "above 3 mph".
        XCTAssertFalse(locked(3.0 * SpeedUnits.kmPerMile))
        XCTAssertTrue(locked(3.0 * SpeedUnits.kmPerMile + 0.01))
        // 4 km/h is 2.49 mph: on. Reading km/h as mph would lock it.
        XCTAssertFalse(locked(4.0))
        // 5 km/h is 3.11 mph: off. Reading mph as km/h (×1.609) would not change this,
        // but 4.9 km/h (3.04 mph) catches a threshold compared in km/h.
        XCTAssertTrue(locked(4.9))
        XCTAssertTrue(locked(100))
    }

    func testOnlyOwnerSessionsAreLocked() {
        XCTAssertFalse(locked(100, owner: false))
    }

    func testDisconnectedCarIsNotLocked() {
        // A parked car's last reading before it went quiet must not lock the field.
        XCTAssertFalse(locked(100, connected: false))
    }

    func testNonFiniteSpeedIsNotLocked() {
        XCTAssertFalse(locked(.nan))
        XCTAssertFalse(locked(.infinity))
    }

    // The view wiring, pinned by source: the field, the send path and the photo
    // button all read `isTypingLocked`.
    func testDiscoverTypedChatIsLockedToo() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/Acquire/DiscoverFlow.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains(".onSubmit { sendTyped() }\n                    .disabled(isTypingLocked)"),
            "The Discover TextField must be disabled while locked.")
        XCTAssertTrue(view.contains("guard !text.isEmpty, !model.isSending, !isTypingLocked else { return }"),
            "Discover's send must refuse while locked.")
        XCTAssertTrue(view.contains("isOwnerSession: OwnerAssistantPolicy.isOwnerUser(\n                idToken: token, tenantSegment: session.tenantConfig?.segment),"),
            "Discover decides the owner with the same rule as the Assistant tab.")
    }

    func testViewGatesFieldSendAndPhoto() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/AssistantTabView.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains(".disabled(!isSignedIn || isTalking || isTypingLocked)"),
            "The TextField must be disabled while locked.")
        XCTAssertTrue(view.contains("guard !isTypingLocked else { return false }"),
            "hasSendableInput must be false while locked, so the button never shows send.")
        XCTAssertTrue(view.contains("guard !isTypingLocked else { return }"),
            "performAction(.send) must refuse while locked (keyboard submit path).")
        XCTAssertTrue(view.contains("disabled: isTypingLocked || photoQuestionInFlight"),
            "The photo button must be disabled while locked.")
        XCTAssertTrue(view.contains("speedKmh: session.liveState?.speed"),
            "The lock must read the live-state speed.")
    }
}

/// Owner Home (prompt 413, from video o3's takes on 11-11): an owner sees no fleet-driver fields,
/// and Home's charge rounds like the assistant's.
final class OwnerHomeFormatTests: XCTestCase {

    func testOwnerSeesOnlyWhereTheyAreBased() {
        XCTAssertEqual(HomeFormat.identitySubtext(homeBase: "Portland", licenseClass: "C",
                                                  yearsExperience: 6, isOwner: true), "Portland")
        XCTAssertEqual(HomeFormat.identitySubtext(homeBase: nil, licenseClass: "C",
                                                  yearsExperience: 6, isOwner: true), "")
    }

    func testFleetDriverLineIsUnchanged() {
        XCTAssertEqual(HomeFormat.identitySubtext(homeBase: "Atlanta", licenseClass: "C",
                                                  yearsExperience: 6, isOwner: false), "Atlanta · C · 6 yrs")
        XCTAssertEqual(HomeFormat.identitySubtext(homeBase: nil, licenseClass: "CDL-A",
                                                  yearsExperience: nil, isOwner: false), "CDL-A")
    }

    func testChargeRoundsHalfUpLikeTheAssistant() {
        // The assistant's resolve_charge rounds half up; Home used to truncate (22 % beside 23 %).
        XCTAssertEqual(HomeFormat.percent(22.6), "23%")
        XCTAssertEqual(HomeFormat.percent(22.5), "23%")
        XCTAssertEqual(HomeFormat.percent(22.4999), "22%")
        XCTAssertEqual(HomeFormat.percent(77.0), "77%")
        XCTAssertEqual(HomeFormat.percent(0.4), "0%")
    }

    func testHomeUsesTheRulesWithTheOwnerFlag() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/HomeTabView.swift"), encoding: .utf8)
        XCTAssertTrue(view.contains("yearsExperience: d.yearsExperience, isOwner: isOwnerUser)"),
            "The identity line passes the signed-in owner flag.")
        XCTAssertTrue(view.contains("return OwnerAssistantPolicy.isOwnerUser(idToken: token,"))
        XCTAssertTrue(view.contains("statCell(\"Battery\", value: fuel.map(HomeFormat.percent)"))
        XCTAssertFalse(view.contains("fuel.map { \"\\(Int($0))%\" }"), "No truncated charge on Home.")
        XCTAssertTrue(view.contains("if !identitySubtext.isEmpty {"), "No blank line for an owner with no city.")
    }

    func testVehicleTabUsesTheSameChargeRule() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/VehicleTabView.swift"), encoding: .utf8)
        XCTAssertEqual(view.components(separatedBy: "value: energyValue.map(HomeFormat.percent)").count - 1, 2,
            "Battery and Fuel rows on the Vehicle tab round like Home and the assistant.")
        XCTAssertFalse(view.contains("energyValue.map { \"\\(Int($0))%\" }"))
    }
}
