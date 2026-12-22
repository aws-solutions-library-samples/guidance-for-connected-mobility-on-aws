//
//  OwnerHandoffWordingTests.swift
//  MeridianMotorsCompanionTests
//
//  Prompt 430 (from video o3's P8 take, 2026-11-11): after an owner taps Request roadside,
//  the hand-off banner read "Connected to fleet support / Priority zero chat is live."
//  An owner sees who they are connected to ("Meridian Customer Care") and plain words for
//  the urgency; a fleet session keeps its text, word for word.
//  Issue: issues/2026-11-11-ios-owner-handoff-fleet-wording/.
//

import XCTest
@testable import MeridianMotorsCompanion

final class OwnerHandoffWordingTests: XCTestCase {

    private typealias Copy = OwnerAssistantPolicy.HandoffBannerCopy

    private func connecting(_ severity: String, owner: Bool) -> Copy {
        OwnerAssistantPolicy.handoffConnectingCopy(severity: severity, isOwnerSession: owner)
    }

    private func connected(_ severity: String, agent: String? = nil, owner: Bool) -> Copy {
        OwnerAssistantPolicy.handoffConnectedCopy(severity: severity, agentName: agent,
                                                  isOwnerSession: owner)
    }

    // MARK: Fleet text is unchanged

    func testFleetConnectingTextIsUnchanged() {
        XCTAssertEqual(connecting("P0", owner: false),
                       Copy(title: "Connecting you to a human agent…",
                            subtitle: "Priority zero — hang tight."))
        XCTAssertEqual(connecting("P1", owner: false).subtitle, "Priority one — hang tight.")
        XCTAssertEqual(connecting("P2", owner: false).subtitle, "Priority two — hang tight.")
        XCTAssertEqual(connecting("P3", owner: false).subtitle, "Priority three — hang tight.")
        XCTAssertEqual(connecting("X9", owner: false).subtitle, "Priority X9 — hang tight.")
    }

    func testFleetConnectedTextIsUnchanged() {
        XCTAssertEqual(connected("P0", owner: false),
                       Copy(title: "Connected to fleet support",
                            subtitle: "Priority zero chat is live."))
        XCTAssertEqual(connected("P1", agent: "Kevin", owner: false),
                       Copy(title: "Connected to Kevin", subtitle: "Priority one chat is live."))
    }

    // MARK: Owner text

    func testOwnerConnectingNamesCustomerCareAndPlainUrgency() {
        XCTAssertEqual(connecting("P0", owner: true),
                       Copy(title: "Connecting you to Meridian Customer Care…",
                            subtitle: "Urgent — hang tight."))
        XCTAssertEqual(connecting("P1", owner: true).subtitle, "High priority — hang tight.")
        XCTAssertEqual(connecting("p0 ", owner: true).subtitle, "Urgent — hang tight.")
        for level in ["P2", "P3", "", "X9"] {
            XCTAssertEqual(connecting(level, owner: true).subtitle, "Hang tight.", level)
        }
    }

    func testOwnerConnectedNamesCustomerCareUntilAnAgentJoins() {
        XCTAssertEqual(connected("P0", owner: true),
                       Copy(title: "Connected to Meridian Customer Care",
                            subtitle: "Your chat is live and marked urgent."))
        XCTAssertEqual(connected("P0", agent: "  ", owner: true).title,
                       "Connected to Meridian Customer Care")
        XCTAssertEqual(connected("P0", agent: "Kevin", owner: true).title, "Connected to Kevin")
        XCTAssertEqual(connected("P1", owner: true).subtitle,
                       "Your chat is live and marked high priority.")
        for level in ["P2", "P3", "", "X9"] {
            XCTAssertEqual(connected(level, owner: true).subtitle, "Your chat is live.", level)
        }
    }

    /// Whatever level arrives, the owner's banner carries no fleet desk and no P-level.
    func testOwnerBannerNeverShowsFleetOrTriageTerms() {
        let banned = ["fleet", "priority zero", "priority one", "priority two", "priority three",
                      "p0", "p1", "p2", "p3", "human agent", "vsa", "triage"]
        for level in ["P0", "P1", "P2", "P3", "p0", "", "X9"] {
            for copy in [connecting(level, owner: true), connected(level, owner: true)] {
                let text = (copy.title + " " + copy.subtitle).lowercased()
                for word in banned {
                    XCTAssertFalse(text.contains(word), "\(level): '\(text)' contains '\(word)'")
                }
            }
        }
    }

    func testCustomerCareNameIsTheCallBackOne() {
        // One name for the owner's line on both banners.
        XCTAssertTrue(connecting("P0", owner: true).title
            .contains(OwnerAssistantPolicy.callbackCallerName(serverName: nil, isOwnerSession: true)))
    }

    // MARK: Diagnosis bubble label

    func testDiagnosisBubbleLabel() {
        XCTAssertEqual(OwnerAssistantPolicy.diagnosisBubbleSender, "VSA")
        XCTAssertEqual(OwnerAssistantPolicy.systemBubbleLabel(displayName: "VSA", isOwnerSession: true),
                       "Assistant")
        XCTAssertEqual(OwnerAssistantPolicy.systemBubbleLabel(displayName: "VSA", isOwnerSession: false),
                       "VSA")
        XCTAssertEqual(OwnerAssistantPolicy.systemBubbleLabel(displayName: "Kevin", isOwnerSession: true),
                       "Kevin")
        XCTAssertNil(OwnerAssistantPolicy.systemBubbleLabel(displayName: nil, isOwnerSession: true))
    }

    // MARK: View wiring, pinned by source

    func testViewUsesThePolicyWithTheOwnerFlag() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        let view = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Views/AssistantTabView.swift"), encoding: .utf8)
        let connectingCall = "OwnerAssistantPolicy.handoffConnectingCopy(\n"
            + "                severity: severity, isOwnerSession: isOwnerSession)"
        XCTAssertEqual(view.components(separatedBy: connectingCall).count - 1, 2,
            "Both .initiated and .connecting must take their copy from the policy.")
        XCTAssertTrue(view.contains("OwnerAssistantPolicy.handoffConnectedCopy(\n"
            + "                severity: severity, agentName: agentName, isOwnerSession: isOwnerSession)"),
            ".connected must take its copy from the policy.")
        XCTAssertTrue(view.contains("OwnerAssistantPolicy.systemBubbleLabel(\n"
            + "                        displayName: message.displayName, isOwnerSession: isOwnerSession)"),
            "The SYSTEM bubble's label must go through the policy.")
        for stale in ["\"fleet support\"", "chat is live.\"", "hang tight.\"", "severityLabel("] {
            XCTAssertFalse(view.contains(stale), "Banner copy must live only in the policy: \(stale)")
        }

        let model = try String(contentsOf: root.appendingPathComponent(
            "MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift"), encoding: .utf8)
        XCTAssertTrue(model.contains("displayName: OwnerAssistantPolicy.diagnosisBubbleSender,"),
            "The diagnosis bubble's sender must be the constant the label rule matches.")
        XCTAssertFalse(model.contains("displayName: \"VSA\""))
    }
}
