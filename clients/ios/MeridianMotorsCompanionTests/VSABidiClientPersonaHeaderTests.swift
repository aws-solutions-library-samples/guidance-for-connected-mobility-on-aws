//
//  VSABidiClientPersonaHeaderTests.swift
//  MeridianMotorsCompanionTests
//
//  AVX spec 2026-11-10-oem-owner-assistant Task 5.1: the owner session asks the bidi
//  runtime for persona `vehicle_owner` with the `Persona-Id` custom header, and the
//  call-back banner names the maker's customer care in that session.
//
//  The wire names are duplicated here ON PURPOSE (not read from the production
//  constants), so a rename on the client fails a test. Server half: AVX
//  `agents/supervisor/bidi_app.py` `PERSONA_ID_HEADER` and `_gate_persona`; the staging
//  allowlist lists `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Persona-Id`.
//
//  NOT covered: `connect()` itself (opens a real WebSocket). The source check below
//  pins that `connect()` passes the persona into `applyPinnedHeaders`, and that the VM
//  hands its decision to `connect`.
//

import XCTest
@testable import MeridianMotorsCompanion

/// A JWT-shaped string with the given payload (signature not checked by the client).
func makeTestIdToken(_ payload: [String: Any]) -> String {
    let data = try! JSONSerialization.data(withJSONObject: payload)
    let b64 = data.base64EncodedString()
        .replacingOccurrences(of: "+", with: "-")
        .replacingOccurrences(of: "/", with: "_")
        .replacingOccurrences(of: "=", with: "")
    return "eyJhbGciOiJSUzI1NiJ9.\(b64).c2ln"
}

final class VSABidiClientPersonaHeaderTests: XCTestCase {

    private let expectedQueryParam = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Persona-Id"
    private let ownerToken = makeTestIdToken(["sub": "u1", "cognito:groups": ["vehicle-owner"]])
    private let driverToken = makeTestIdToken(["sub": "u2", "cognito:groups": ["fleet-driver"]])

    // MARK: Wire contract

    func testHeaderNameAndValueMatchTheServerContract() {
        XCTAssertEqual(OwnerAssistantPolicy.personaHeaderName, "Persona-Id",
            "The server reads x-amzn-bedrock-agentcore-runtime-custom-persona-id and the "
            + "staging allowlist lists ...-Custom-Persona-Id exactly.")
        XCTAssertEqual(OwnerAssistantPolicy.vehicleOwnerPersona, "vehicle_owner")
        XCTAssertEqual(OwnerAssistantPolicy.vehicleOwnerGroup, "vehicle-owner")
    }

    func testApplyPinnedHeadersAddsPersonaOnlyWhenGiven() {
        var with: [String: String] = [:]
        VSABidiClient.applyPinnedHeaders(to: &with, avxFindingId: nil, openReason: nil,
                                         personaId: "vehicle_owner")
        XCTAssertEqual(with, ["Persona-Id": "vehicle_owner"])

        var without: [String: String] = [:]
        VSABidiClient.applyPinnedHeaders(to: &without, avxFindingId: nil, openReason: nil,
                                         personaId: nil)
        XCTAssertTrue(without.isEmpty, "No persona → no header (old behaviour).")

        var empty: [String: String] = [:]
        VSABidiClient.applyPinnedHeaders(to: &empty, avxFindingId: nil, openReason: nil,
                                         personaId: "")
        XCTAssertTrue(empty.isEmpty)
    }

    func testSignedUrlCarriesTheAllowlistedQueryParam() throws {
        var headers: [String: String] = ["Tenant-Id": "meridian"]
        VSABidiClient.applyPinnedHeaders(to: &headers, avxFindingId: nil, openReason: nil,
                                         personaId: "vehicle_owner")
        let url = try AgentCoreSigner.sign(.init(
            credentials: .init(accessKeyId: "TESTONLY0123456789AB", secretKey: "test-secret",
                               sessionToken: "FAKE-SESSION-TOKEN-FOR-TEST",
                               expiration: Date().addingTimeInterval(600)),
            region: "us-west-2",
            runtimeArn: "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/vsa_supervisor_bidi_staging-TESTONLY",
            sessionId: "vsa-ios-00000000-0000-0000-0000-000000000000",
            customHeaders: headers,
            expiresInSeconds: 300))
        let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        XCTAssertEqual(items.first { $0.name == expectedQueryParam }?.value, "vehicle_owner")
    }

    func testConnectPassesThePersonaThroughThePinnedHeaders() throws {
        let client = try source("MeridianMotorsCompanion/Voice/VSABidiClient.swift")
        XCTAssertTrue(client.contains("personaId: personaId\n"),
            "connect() must hand its personaId to applyPinnedHeaders.")
        let vm = try source("MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift")
        XCTAssertTrue(vm.contains("personaId: personaForSession,"),
            "VoiceSessionViewModel.connect() must pass the persona it decided to client.connect.")
    }

    /// Source-scan: `sessionOpenReason = openReasonForSession` must sit immediately after
    /// `pendingOpenReason = nil` inside `connect()` so the P0 guard fires for every session.
    ///
    /// Mutation mut-9 (review cycle 2 W4): deleting that assignment means every session
    /// starts with `sessionOpenReason == nil`, so `prepareConnect`'s p0_push restart guard
    /// and the transcript-shortcut guard both see nil — a P0 session can be cut by a
    /// later service_rec again.  The assignment has no test-visible side effect in unit
    /// tests (all fakes seed `sessionOpenReason` directly), so the mutant survived 148
    /// tests green.  A source-scan is the right pin.
    ///
    /// Mutation evidence: delete the `sessionOpenReason = openReasonForSession` line from
    /// `VoiceSessionViewModel.swift:919` → this test fails because the two-line sequence
    /// `pendingOpenReason = nil\n            sessionOpenReason = openReasonForSession`
    /// is no longer present.  Restore the line → test passes again.
    func testConnectPinsSessionOpenReasonRightAfterClearingPending() throws {
        let vm = try source("MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift")
        // The two lines appear back-to-back in connect() with identical indentation (12 spaces).
        // Asserting the two-line sequence means: (a) the assignment exists, and (b) it cannot
        // be moved before the nil-clear without also failing this test — both matter for
        // correctness (session sees nil after the clear, then the new reason immediately).
        XCTAssertTrue(
            vm.contains("pendingOpenReason = nil\n            sessionOpenReason = openReasonForSession"),
            "connect() must write sessionOpenReason from pendingOpenReason immediately after "
            + "clearing it — this is the assignment that lets prepareConnect's P0 guard fire. "
            + "Mutation mut-9: deleting the assignment → sessionOpenReason stays nil → guard "
            + "is bypassed → P0 session can be cut by a later service_rec → FAILS here."
        )
    }

    // MARK: When the header is sent

    func testOwnerTokenInOemTenantAsksForVehicleOwner() {
        XCTAssertEqual(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken,
                                                               tenantSegment: "oem", headerEnabled: true),
                       "vehicle_owner")
    }

    func testOwnerTokenBeforeTenantConfigLoadsStillAsks() {
        // The voice session is pre-warmed at sign-in, before the tenant config loads.
        XCTAssertEqual(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken,
                                                               tenantSegment: nil, headerEnabled: true),
                       "vehicle_owner")
    }

    func testOwnerTokenInFleetOrRentalTenantSendsNothing() {
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken,
                                                             tenantSegment: "fleet", headerEnabled: true))
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken,
                                                             tenantSegment: "rental", headerEnabled: true))
    }

    func testFleetDriverInOemTenantSendsNothing() {
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: driverToken,
                                                             tenantSegment: "oem", headerEnabled: true))
    }

    func testUndecodableOrMissingTokenSendsNothing() {
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: nil, tenantSegment: "oem", headerEnabled: true))
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: "not-a-jwt",
                                                             tenantSegment: "oem", headerEnabled: true))
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(
            idToken: makeTestIdToken(["sub": "u3"]), tenantSegment: "oem", headerEnabled: true))
    }

    func testGroupsDecodeFromBase64UrlPayload() {
        // A payload whose base64 has '+'/'/' only decodes after the url-safe swap.
        let token = makeTestIdToken(["cognito:groups": ["vehicle-owner", "x>>>?"], "pad": "~~~"])
        XCTAssertEqual(OwnerAssistantPolicy.cognitoGroups(fromIdToken: token),
                       ["vehicle-owner", "x>>>?"])
        XCTAssertTrue(OwnerAssistantPolicy.cognitoGroups(fromIdToken: "a.b").isEmpty)
    }

    // MARK: The header switch (security review cycle 1 W1)

    func testHeaderIsOnNowTheOwnerRuntimeIsDeployed() {
        // Flipped 2026-11-11: the staging bidi runtime v95 (02:40Z) carries _gate_persona and the
        // rewritten vehicle_owner persona, and its header allowlist carries the Persona-Id header.
        XCTAssertTrue(OwnerAssistantFeatures.ownerPersonaHeaderEnabled)
        XCTAssertEqual(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken, tenantSegment: "oem"),
                       "vehicle_owner", "Default is the switch: on sends the header for an owner.")
        XCTAssertNil(OwnerAssistantPolicy.personaHeaderValue(idToken: ownerToken, tenantSegment: "oem",
                                                             headerEnabled: false))
    }

    @MainActor
    func testSwitchOffMakesNoOwnerSessionButTheUserIsStillAnOwner() {
        let v = vm(segment: "oem")
        XCTAssertNil(v.preparePersona(jwt: ownerToken, headerEnabled: false))
        XCTAssertFalse(v.isOwnerSession)
        XCTAssertTrue(OwnerAssistantPolicy.isOwnerUser(idToken: ownerToken, tenantSegment: "oem"),
            "The typing lock and the customer care name follow the user, not the header switch.")
    }

    func testIsOwnerUser() {
        XCTAssertTrue(OwnerAssistantPolicy.isOwnerUser(idToken: ownerToken, tenantSegment: "oem"))
        XCTAssertTrue(OwnerAssistantPolicy.isOwnerUser(idToken: ownerToken, tenantSegment: nil))
        XCTAssertFalse(OwnerAssistantPolicy.isOwnerUser(idToken: ownerToken, tenantSegment: "fleet"))
        XCTAssertFalse(OwnerAssistantPolicy.isOwnerUser(idToken: driverToken, tenantSegment: "oem"))
        XCTAssertFalse(OwnerAssistantPolicy.isOwnerUser(idToken: nil, tenantSegment: "oem"))
    }

    // MARK: Call-back caller name

    func testOwnerSessionHearsCustomerCareInsteadOfFleetSupport() {
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: "Meridian fleet support", isOwnerSession: true),
            "Meridian Customer Care")
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: nil, isOwnerSession: true), "Meridian Customer Care")
        XCTAssertEqual(OwnerAssistantPolicy.callbackNotice(
            callerName: OwnerAssistantPolicy.callbackCallerName(
                serverName: "Meridian fleet support", isOwnerSession: true)),
            "Meridian Customer Care is calling you now")
    }

    func testFleetSessionKeepsFleetSupport() {
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: "Meridian fleet support", isOwnerSession: false),
            "Meridian fleet support")
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: nil, isOwnerSession: false), "Meridian fleet support")
    }

    func testAServerNamedLineWinsInBothSessions() {
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: "Meridian owner support", isOwnerSession: true),
            "Meridian owner support")
        XCTAssertEqual(OwnerAssistantPolicy.callbackCallerName(
            serverName: "Support B", isOwnerSession: false), "Support B")
    }

    func testBannerUsesTheOwnerSessionFlag() throws {
        let view = try source("MeridianMotorsCompanion/Views/AssistantTabView.swift")
        XCTAssertTrue(view.contains("isOwnerSession: isOwnerSession)))"),
            "The banner must pass the owner flag to callbackCallerName.")
        XCTAssertTrue(view.contains("return OwnerAssistantPolicy.isOwnerUser(idToken: token,"),
            "The view's owner flag must be the signed-in user's owner rule.")
        XCTAssertTrue(view.contains("isOwnerSession: isOwnerSession,\n            speedKmh:"),
            "The typing lock must get the session's owner flag.")
        let vm = try source("MeridianMotorsCompanion/Voice/VoiceSessionViewModel.swift")
        XCTAssertTrue(vm.contains("let personaForSession = preparePersona(jwt: jwt)"),
            "connect() must decide the persona with preparePersona (which sets the owner flag).")
    }

    // MARK: The owner flag (drives the typing lock, caller name, photo, thumbs)

    @MainActor
    private func vm(segment: String?) -> VoiceSessionViewModel {
        VoiceSessionViewModel(jwtProvider: { nil }, tenantSegmentProvider: { segment })
    }

    @MainActor
    func testNoConnectIsNotAnOwnerSession() {
        XCTAssertFalse(vm(segment: "oem").isOwnerSession)
    }

    @MainActor
    func testOwnerTokenMakesAnOwnerSession() {
        let v = vm(segment: "oem")
        XCTAssertEqual(v.preparePersona(jwt: ownerToken, headerEnabled: true), "vehicle_owner")
        XCTAssertEqual(v.requestedPersonaId, "vehicle_owner")
        XCTAssertTrue(v.isOwnerSession)
    }

    @MainActor
    func testOwnerTokenBeforeConfigLoadsMakesAnOwnerSession() {
        let v = vm(segment: nil)
        XCTAssertEqual(v.preparePersona(jwt: ownerToken, headerEnabled: true), "vehicle_owner")
        XCTAssertTrue(v.isOwnerSession)
    }

    @MainActor
    func testDriverTokenOrFleetTenantIsNotAnOwnerSession() {
        let d = vm(segment: "oem")
        XCTAssertNil(d.preparePersona(jwt: driverToken, headerEnabled: true))
        XCTAssertFalse(d.isOwnerSession)
        let f = vm(segment: "fleet")
        XCTAssertNil(f.preparePersona(jwt: ownerToken, headerEnabled: true))
        XCTAssertFalse(f.isOwnerSession)
    }

    @MainActor
    func testEachConnectDecidesAgain() {
        let v = vm(segment: "oem")
        _ = v.preparePersona(jwt: ownerToken, headerEnabled: true)
        XCTAssertTrue(v.isOwnerSession)
        _ = v.preparePersona(jwt: driverToken, headerEnabled: true)
        XCTAssertFalse(v.isOwnerSession, "A later connect as a driver must clear the owner flag.")
    }

    // MARK: helpers

    private func source(_ relative: String) throws -> String {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
        return try String(contentsOf: root.appendingPathComponent(relative), encoding: .utf8)
    }
}
